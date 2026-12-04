# babysit tick

`scripts/babysit` is the deterministic supervisor for `/build` workers. A tick runs no model: it reads git state and task manifests, applies fixed rules, and writes files. It needs only `python3` (3.8 or later, standard library only) and has no install step. Resolve two absolute paths once:

- `BABYSIT`: the absolute path to this skill's `scripts/babysit`.
- `STATE`: the absolute path to the main checkout's `.claude/build` (the same `STATE` that `/build` passes to `gate-check.sh`).

```bash
"$BABYSIT" tick --state-dir "$STATE" [--json] [--dry-run] [--reset] [--repo <path>] [--now <time>]
```

- `--state-dir` (required): the build state dir. The tool reads `tasks/tNN.json` and `config.json` from it, and keeps its tick counter in `babysit.json` and its lock in `babysit.lock` there.
- `--json`: print the `babysit/tick/v1` result instead of the console report.
- `--dry-run`: report what the tick would do without writing or removing any `NUDGE.md` and without touching `babysit.json`.
- `--reset`: a manual override that starts a new session now. Sessions also start by themselves (see "Sessions and auto-stop"), so a normal loop never needs it.
- `--repo`: any path inside the repository. The default is the repository that holds `--state-dir`.
- `--now`: evaluate as of this time (epoch seconds, or ISO 8601 with a timezone), for replays. It implies `--dry-run`, so a replay never writes real nudges or state.

## What one tick does

1. **Lock.** The tick holds an exclusive `flock` on `$STATE/babysit.lock`, so two ticks at once run one after the other.
2. **Discover workers.** Every linked worktree from `git worktree list` on a `build/tNN-*` branch is a worker. The main checkout never counts, and `build/assembly-*`, `build/quick-*`, and every other branch are ignored. A worktree whose directory is gone (removed but not yet pruned) is skipped without error.
3. **Check the worktree.** Babysit acts on a worktree only if its `.git` is a regular file whose `gitdir:` points under this repository's `<common dir>/worktrees/`. Anything else is `UNKNOWN_ASSIGNMENT`, and no file in it is read or written.
4. **Read the assignment** from `$STATE/tasks/tNN.json`, the manifest `/build` writes in Phase 4. The fields used are `task_id`, `complexity` (S, M, L or XL), `owned_files`, `shared_files`, `diff_base`, `branch`, and the optional `steps` list. A missing or invalid manifest, or a `branch` that differs from the worktree's branch, makes the worker `UNKNOWN_ASSIGNMENT`.
5. **Read git state** in the worktree, read-only. `GIT_OPTIONAL_LOCKS=0` keeps `git status` from rewriting a worker's index, `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE` and similar variables are removed from git's environment, and revisions from the manifest and `config.json` are passed after `--end-of-options`.
   - The diff base, as `gate-check.sh` computes it: the manifest's `diff_base` if set, else the merge-base of `config.json` `base_ref` (default `origin/main`) and `HEAD`. If it does not resolve, the worker is `UNKNOWN_ASSIGNMENT`.
   - This task's commits (`diff_base..HEAD`), the files they change, and the uncommitted files (`git status`: staged, unstaged, and untracked). `NUDGE.md` and `.NUDGE.md.tmp` are never counted.
   - When the worktree was created: the modification time of its `.git` file, which `git worktree add` writes.
   - The current `NUDGE.md`, only if it is a regular file of at most 64 KB, opened without following symlinks or blocking. A directory, FIFO, symlink, or larger file is not read, and the worker row gets a note.
6. **Apply the rules** below, as pure functions of that snapshot and the time.
7. **Write, keep, or remove `NUDGE.md`** in each worktree (see "Nudges"). A failure on one worktree becomes a `BS-NUDGE-ERROR` detection and never aborts the tick.
8. **Persist the tick counter** in `$STATE/babysit.json` (a unique temporary file, fsync, rename) and report.

### Steps

A step is complete when a commit in the task's range has a subject of the form `<type>(tNN): [R-ID]... step N ...`, for example `feat(t03): [R-001] step 2 - token expiry`. Any conventional-commit type counts as a step tag; the scope must be this task's id.

The optional `steps` array in `tasks/tNN.json` lists the task's assigned steps in order, and step numbers are **local**: `step N` in a commit means the Nth entry of `steps` (1..N), not the step's number in the full plan.

The tool names a step in a nudge only when it knows the step list:

- Without `steps` (current `/build` manifests may not have it), totals show as `?`, a worker is never `COMPLETE`, and nudges say "your next uncompleted step from Assigned steps in your dispatch prompt" instead of a number.
- When commits carry step numbers outside 1..N (plan-wide numbering), the step list is treated as unknown in the same way, and the worker row gets the note `step numbers outside 1..N in commits`.
- When the task has commits but none carries a step tag, SLOW and REPEATED FAILURE are skipped rather than guessed, and the worker row gets the note `step tags missing`.

## Detection rules

Rule ids are stable for the life of the `babysit/tick/v1` schema. Rules are evaluated, and problems are listed, in this order.

| Id | Problem | Fires when | Model needed |
| --- | --- | --- | --- |
| `BS-STALLED` | STALLED | The task has at least one commit, the last one is more than 10 minutes old, and there are no uncommitted changes. | no |
| `BS-SLOW` | SLOW | At least one step tag exists, and (time since the first commit) / (steps completed) is above the tier threshold. | no |
| `BS-SCOPE-DRIFT` | SCOPE DRIFT | A committed or uncommitted file is in neither `owned_files` nor `shared_files`, and no `config.json` `scope_ignore` pattern or `.claude/**` matches its full path or its basename. File lists match by exact path and globs match exactly as in `gate-check.sh` (a test checks this). | no |
| `BS-REPEATED-FAILURE` | REPEATED FAILURE | The step named by the latest step-tagged commit has 3 or more step-tagged commits, and at least 2 of them are `fix` commits. A step, its test, and one fix is normal work, not a failure. | no |
| `BS-NO-PROGRESS` | NO PROGRESS | The task has zero commits and the worktree was created 10 or more minutes ago. | no |
| `BS-BLOCKED` | BLOCKED | A line of the last commit's message starts with `BLOCKED:` (leading whitespace allowed). The reason is the rest of that line. A subject that merely mentions the word does not count. | **yes** |
| `BS-UNKNOWN-ASSIGNMENT` | UNKNOWN_ASSIGNMENT | The manifest is missing, unreadable, or invalid (including a `task_id` or `branch` that does not match the worktree), the worktree's `.git` does not point into this repository, the diff base does not resolve, or git or the filesystem failed in the worktree. | **yes** |
| `BS-NUDGE-ERROR` | NUDGE_ERROR | Writing or removing `NUDGE.md` failed (for example, `NUDGE.md` is a directory). The rest of the tick still runs and the counter is saved. | **yes** |

SLOW thresholds, in minutes per step:

| Complexity | Max time per step |
| --- | --- |
| S | 10 |
| M | 20 |
| L | 30 |
| XL | 40 |

A worker whose `steps` are all committed is `COMPLETE`: STALLED, SLOW, REPEATED FAILURE, and NO PROGRESS do not apply to it. SCOPE DRIFT and BLOCKED still do.

The tool sees commit messages only. A worker that stops with a final message starting `BLOCKED:` reports to the orchestrator directly, as its Agent result; babysit learns of it only if a commit message also has a line starting with `BLOCKED:`.

## Nudges

- **One `NUDGE.md` per worktree**, covering every problem the worker has. The `## Status:` line lists them in rule order (for example `STALLED, SCOPE DRIFT`). With one problem, the Action Required section is that problem's template; with several, each template follows a bold heading.
- **Templates are data** in `scripts/babysit_ctl/templates/`, reproduced below.
- **Atomic and safe write.** The tool unlinks whatever is at `.NUDGE.md.tmp` (a stale file or a planted symlink), creates it with `O_CREAT|O_EXCL|O_NOFOLLOW`, writes and fsyncs it, and renames it over `NUDGE.md`. A worker never reads a half-written nudge, and a symlink cannot redirect the write outside the worktree.
- **Idempotent.** Each nudge ends with `<!-- babysit-fingerprint: ... -->`, a hash of the worker state it was written for: the problems and their stable data, `HEAD`, the steps completed, and whether there are uncommitted changes. It never includes the clock. When a tick computes the fingerprint already in `NUDGE.md`, the file is left untouched (`"action": "unchanged"`). When the state changes, the nudge is overwritten and the report logs `Overwrote previous STALLED nudge with SCOPE DRIFT nudge for t05`.
- **Stale nudges are removed.** When a worker has no problems and its `NUDGE.md` was written by babysit, the file is deleted and the report logs `Stale nudge removed: <path> (worker recovered)`. A `NUDGE.md` babysit did not write is left alone (`keep_foreign`).
- **No nudge without an assignment.** `UNKNOWN_ASSIGNMENT` workers get no `NUDGE.md`, and an existing one is left as it is.
- `NUDGE.md` and `.NUDGE.md.tmp` are the only files the tool writes in a worktree. `/build` lists both in `info/exclude`, so they never show up in a worker's diff.

## Sessions and auto-stop

`$STATE/babysit.json` holds the session start, the tick number, the last tick time, and `ended` (null, `no_workers`, or `hard_limit`). A tick **starts a new session** (tick 1, a fresh 2-hour clock) when:

- there is no `babysit.json` yet,
- the previous tick ended the session with an auto-stop (`ended` is set),
- the previous tick is more than 15 minutes old, for example a `babysit.json` left from an earlier build, or
- `--reset` is given.

The JSON reports why in `new_session` (`first`, `ended`, `gap`, `reset`, or null when the session continues).

The **hard limit** is reached at tick 24 or 2 hours after the session started, whichever comes first. The tick that reaches it still runs in full (assessment, nudges, report), then ends the session and exits 3 with `Babysit auto-stopped after 2 hours.` A loop that keeps running after that starts a new session on its next tick, so stop the loop on exit 3.

**Zero worker worktrees** also end the session and exit 3, with `No active workers. Babysit exiting.` This is the normal shutdown path after Phase 7 cleanup.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | The tick ran and nothing needs the model. Nudges may have been written or removed. |
| 1 | The tick ran and `llm_required` is not empty: at least one `BS-BLOCKED`, `BS-UNKNOWN-ASSIGNMENT`, or `BS-NUDGE-ERROR` detection. |
| 2 | Bad input or an internal failure: a usage error, a missing state dir, a state dir outside a git repository, an unreadable or invalid `config.json` or `babysit.json`, or an unexpected exception. A message goes to stderr and stdout is empty. On bad input nothing was judged, no nudge was written, and the tick was not counted. |
| 3 | Auto-stop: zero workers, or the hard limit. Stop the loop. It takes precedence over 1, so `llm_required` may still list outcomes to handle. |

## JSON output (`--json`)

```json
{
  "schema": "babysit/tick/v1",
  "now": "2027-01-15T08:00:00Z",
  "dry_run": false,
  "tick": 3, "max_ticks": 24, "max_minutes": 120,
  "session_started_at": "2027-01-15T07:50:00Z", "new_session": null, "elapsed_minutes": 10.0,
  "auto_stop": null,
  "workers": [
    {"task_id": "t02", "branch": "build/t02-api", "worktree": "/abs/.claude/worktrees/t02-api",
     "status": "flagged", "complexity": "M", "steps_completed": 1, "steps_total": 3, "commits": 2,
     "last_commit_at": "2027-01-15T07:48:00Z", "last_commit_age_minutes": 12, "uncommitted": false,
     "problems": ["BS-STALLED"], "notes": [],
     "nudge": {"action": "write", "path": "/abs/.claude/worktrees/t02-api/NUDGE.md", "status": "STALLED",
               "previous_status": null, "fingerprint": "f392b7602656ddd2", "log": "Wrote STALLED nudge for t02"}}
  ],
  "detections": [
    {"id": "BS-STALLED", "key": "BS-STALLED:build/t02-api", "problem": "STALLED", "task_id": "t02",
     "branch": "build/t02-api", "worktree": "/abs/.claude/worktrees/t02-api", "llm_required": false,
     "message": "No commits in the last 10 minutes (last commit 12m ago) and no uncommitted changes.",
     "data": {"last_commit": "<sha>"}, "metrics": {"idle_minutes": 12.0}}
  ],
  "llm_required": [],
  "summary": {"workers": 1, "healthy": 0, "complete": 0, "flagged": 1, "unknown_assignment": 0,
              "blockers": 0, "nudges_written": 1, "nudges_unchanged": 0, "nudges_removed": 0,
              "nudge_errors": 0, "steps_completed": 1, "steps_total": 3},
  "repo": "/abs", "state_file": "/abs/.claude/build/babysit.json"
}
```

- `status` is `healthy`, `complete`, `flagged`, or `unknown_assignment`.
- `auto_stop` is null, or `{"reason": "no_workers" | "hard_limit", "message": "..."}`.
- `detections[].id` is the rule id. `detections[].key` (`<rule id>:<branch>`) identifies one detection and stays the same across ticks while it persists. `data` holds the stable facts (files, step numbers, shas, the blocker reason); `metrics` holds time-derived values.
- `llm_required` is the subset of `detections` with `llm_required: true`.
- `notes` holds `step tags missing`, `step numbers outside 1..N in commits`, and NUDGE.md file problems.
- `nudge.action` is what happened (or, with `dry_run`, what would happen): `write`, `overwrite`, `unchanged`, `delete`, `keep_foreign`, `none`, `skip` (unknown assignment), `worktree_missing` (the worktree vanished during the tick), or `error`. `nudge.log` is set only for a write, overwrite, or delete that took place. `summary.nudges_written` counts only `write` and `overwrite`.
- `summary.steps_completed` and `summary.steps_total` count only workers whose step list is known.

## Console report

Without `--json` the tool prints the report in this layout (a STALLED worker, a healthy one, a recovered one whose stale nudge was removed, and one without a manifest):

```
╔═════════════════════════════════════════════════════════╗
║           BABYSIT CHECK — 2027-01-15T08:00:00Z          ║
║                    Tick 3/24 (max 2h)                   ║
╠═════════════════════════════════════════════════════════╣

WORKERS: 4 active

  ⚠ t01-database  2/3 steps     last commit: 12m ago      → NUDGED (stalled)
  ✓ t02-api       1/4 steps     last commit: 2m ago
  ✓ t03-auth      3/3 steps     COMPLETE
  ? t04-frontend  UNKNOWN_ASSIGNMENT

NUDGES WRITTEN: 1
  - .claude/worktrees/t01-database/NUDGE.md (STALLED)

STALE NUDGES REMOVED: 1
  - Stale nudge removed: .claude/worktrees/t03-auth/NUDGE.md (worker recovered)

BLOCKERS: 0
UNKNOWN ASSIGNMENTS: 1
  - Cannot determine task assignment for worktree /abs/.claude/worktrees/t04-frontend: no task manifest at tasks/t04.json.

OVERALL: 6/10 steps complete across 3 workers (1 without a recorded step list)
╚═════════════════════════════════════════════════════════╝
```

Marks: `✓` healthy or complete, `⚠` STALLED, SLOW, or NO PROGRESS, `✗` SCOPE DRIFT, REPEATED FAILURE, or BLOCKED, `?` unknown assignment. An overwrite adds a line such as `Overwrote previous STALLED nudge with SCOPE DRIFT nudge for t05` under NUDGES WRITTEN. On auto-stop the message (`No active workers. Babysit exiting.` or `Babysit auto-stopped after 2 hours. ...`) closes the report.

## Applying the rules by hand

Use this only when you cannot run the tool, for example when no shell is available or when you are asked about a described scenario rather than a live build. Apply the rules table, thresholds, and nudge rules above to the facts you have, without carrying over state from an earlier check. For each flagged worker, fill the frame and the matching templates below, and write the nudge with the same atomic pattern the tool uses:

```bash
rm -f [WORKTREE_PATH]/.NUDGE.md.tmp
cat > [WORKTREE_PATH]/.NUDGE.md.tmp << 'EOF'
[nudge contents]
EOF
mv [WORKTREE_PATH]/.NUDGE.md.tmp [WORKTREE_PATH]/NUDGE.md
```

Report in the console layout above, including `Tick [N]/24 (max 2h)`, any `Overwrote previous X nudge with Y nudge for tNN` and `Stale nudge removed: <path> (worker recovered)` lines, and `Babysit auto-stopped after 2 hours.` when the hard limit is reached. Never modify any file other than `NUDGE.md` and its `.tmp`. When the step list is not known, never name a step number; write "your next uncompleted step from Assigned steps in your dispatch prompt".

### Frame (`nudge.md`)

```markdown
# Supervisor Nudge — ${timestamp}

## Status: ${status}

### Your Original Assignment
- **Task:** ${task_id}
- **Assigned steps:** ${step_list}
- **Files you own:** ${file_list}

### Current Progress
- Steps completed: ${progress}
- Last commit: ${last_commit}
- Uncommitted changes: ${uncommitted}

### Issue Detected
${issues}

### Action Required
${actions}

---
*This file was written by /babysit. Read it, act on it, then delete it.*
<!-- babysit-fingerprint: ${fingerprint} -->
```

### STALLED (`stalled.md`)

```
You appear stalled — no commits in the last 10 minutes and no uncommitted
changes detected. You don't appear to be actively working.
If you're stuck, output BLOCKED: [reason] so the orchestrator can help.
If you're thinking through a complex step, commit a WIP and continue.
Your next step is: ${next_step}
```

### SLOW (`slow.md`)

```
Progress is behind expected pace. You've completed ${completed} of ${total} steps
in ${duration}. Expected pace for ${complexity} tasks: 1 step per
${threshold} minutes.

Remaining steps:
${remaining_step_list}

Focus on completing one step at a time. Don't over-engineer — implement
what the plan says, validate, commit, move on.
```

### SCOPE DRIFT (`scope_drift.md`)

```
You have modified files outside your assigned scope:
${out_of_scope_files}

Your owned files are ONLY:
${owned_files}

Revert changes to files outside your scope. If you genuinely need to modify
them, output BLOCKED: "need access to [file] for [reason]" and the
orchestrator will reassign.
```

### REPEATED FAILURE (`repeated_failure.md`)

```
You have ${attempts} commits attempting step ${step} without moving on.
This suggests the step may be blocked or the approach needs to change.

Options:
1. Try a different approach to this step
2. Skip this step with a reason and move to the next one
3. Output BLOCKED: [reason] for orchestrator help

Do not continue retrying the same approach.
```

### NO PROGRESS (`no_progress.md`)

```
This worktree has been active for ${duration} with no commits.
Your assigned steps are:
${full_step_list}

Start with ${first_step}. Read the target file, implement the change,
validate, and commit. One step at a time.
```

### BLOCKED (`blocked.md`)

```
You reported a blocker: ${blocked_reason}
The orchestrator has been notified. In the meantime:
- If you can work on other assigned steps, do so now
- If all remaining steps depend on the blocked one, wait
Your remaining non-blocked steps: ${remaining_steps}
```

## Tests

```bash
python3 -m unittest discover -s skills/babysit/tests -v
```

`test_rules.py`, `test_nudge.py`, and `test_state.py` test the pure rules (including parity with `gate-check.sh` glob matching), nudge rendering, planning and the safe write, and the session counter, on hand-built snapshots. `test_tick_git.py` runs whole ticks against temporary git repositories, including hostile worktree contents and concurrent ticks. A test also checks that every template file appears verbatim in this document.
