# babysit tick

`scripts/babysit` is the deterministic supervisor for `/build` workers. It needs only `python3` (3.8 or later, standard library only) and has no install step. Resolve two absolute paths once:

- `BABYSIT`: the absolute path to this skill's `scripts/babysit`.
- `STATE`: the absolute path to the main checkout's `.claude/build` (the same `STATE` that `/build` passes to `gate-check.sh`).

```bash
"$BABYSIT" tick --state-dir "$STATE" [--json] [--reset] [--repo <path>] [--now <time>]
```

- `--state-dir` (required): the build state dir. The tool reads `tasks/tNN.json` and `config.json` from it and keeps its tick counter in `babysit.json` there.
- `--json`: print the `babysit/tick/v1` result instead of the console report.
- `--reset`: start a new supervision session. This tick becomes tick 1 and the 2-hour clock restarts. Use it on the first tick of every new loop.
- `--repo`: any path inside the repository. The default is the repository that holds `--state-dir`.
- `--now`: evaluate as of this time (epoch seconds, or ISO 8601 with a timezone). For tests and replays only.

## What one tick does

1. **Discover workers.** Every worktree from `git worktree list` on a `build/tNN-*` branch is a worker. `build/assembly-*`, `build/quick-*`, and every other branch are ignored. A worktree whose directory is gone (removed but not yet pruned) is skipped without error.
2. **Read the assignment** from `$STATE/tasks/tNN.json`, the manifest `/build` writes in Phase 4. The fields used are `task_id`, `complexity` (S, M, L or XL), `owned_files`, `shared_files`, `diff_base`, and an optional `steps` list (see below). A missing or invalid manifest makes the worker `UNKNOWN_ASSIGNMENT`.
3. **Read git state** in the worktree, read-only (`GIT_OPTIONAL_LOCKS=0`, so `git status` never rewrites a worker's index):
   - The diff base, exactly as `gate-check.sh` computes it: the manifest's `diff_base` if set, else the merge-base of `config.json` `base_ref` (default `origin/main`) and `HEAD`. If it does not resolve, the worker is `UNKNOWN_ASSIGNMENT`.
   - This task's commits (`diff_base..HEAD`), the files they change, and the uncommitted files (`git status`, staged, unstaged, and untracked). `NUDGE.md` and `.NUDGE.md.tmp` are never counted.
   - When the worktree was created: the modification time of its `.git` file, which `git worktree add` writes.
4. **Apply the rules** below, as pure functions of that snapshot and the time.
5. **Write, keep, or remove `NUDGE.md`** in each worktree (see "Nudges").
6. **Persist the tick counter** in `$STATE/babysit.json` and report.

### Steps

A step is complete when a commit in the task's range has a subject of the form `<type>(tNN): [R-ID]... step N ...`, for example `feat(t03): [R-001] step 2 - token expiry` (the worker-prompt convention). Any conventional-commit type counts; the scope must be this task's id. The total number of steps comes from an optional `steps` array of step descriptions in the manifest. `/build` does not write that field yet, so without it totals show as `?`, a worker is never `COMPLETE`, and nudges point the worker to the "Assigned steps" in its dispatch prompt.

## Detection rules

Rule ids are stable for the life of the `babysit/tick/v1` schema. Rules are evaluated, and problems are listed, in this order.

| Id | Problem | Fires when | Model needed |
| --- | --- | --- | --- |
| `BS-STALLED` | STALLED | The task has at least one commit, the last one is more than 10 minutes old, and there are no uncommitted changes. | no |
| `BS-SLOW` | SLOW | The task has at least one commit and (time since the first commit) / (steps completed) is above the tier threshold. With zero steps completed, the time since the first commit is the pace. | no |
| `BS-SCOPE-DRIFT` | SCOPE DRIFT | A committed or uncommitted file is in neither `owned_files` nor `shared_files` and not matched by `config.json` `scope_ignore` or `.claude/**`. Matching is by exact path, as in `gate-check.sh`. | no |
| `BS-REPEATED-FAILURE` | REPEATED FAILURE | The step named by the latest step-tagged commit has 3 or more step-tagged commits. | no |
| `BS-NO-PROGRESS` | NO PROGRESS | The task has zero commits and the worktree was created 10 or more minutes ago. | no |
| `BS-BLOCKED` | BLOCKED | The last commit's message contains `BLOCKED:`. The reason is the rest of that line. | **yes** |
| `BS-UNKNOWN-ASSIGNMENT` | UNKNOWN_ASSIGNMENT | The manifest is missing, unreadable, or invalid (including a `task_id` that does not match the branch), the diff base does not resolve, or git failed in the worktree. | **yes** |

SLOW thresholds, in minutes per step:

| Complexity | Max time per step |
| --- | --- |
| S | 10 |
| M | 20 |
| L | 30 |
| XL | 40 |

A worker whose `steps` are all committed is `COMPLETE`: STALLED, SLOW, REPEATED FAILURE, and NO PROGRESS do not apply to it. SCOPE DRIFT and BLOCKED still do.

## Nudges

- **One `NUDGE.md` per worktree**, covering every problem the worker has. The `## Status:` line lists them in rule order (for example `STALLED, SCOPE DRIFT`). With one problem, the Action Required section is that problem's template; with several, each template follows a bold heading.
- **Templates are data** in `scripts/babysit_ctl/templates/`: `nudge.md` is the frame, and `stalled.md`, `slow.md`, `scope_drift.md`, `repeated_failure.md`, `no_progress.md`, and `blocked.md` are the per-problem texts.
- **Atomic write.** The tool writes `.NUDGE.md.tmp` in the worktree, fsyncs it, and renames it over `NUDGE.md`. A worker never reads a half-written nudge.
- **Idempotent.** Each nudge ends with `<!-- babysit-fingerprint: ... -->`, a hash of the worker state it was written for: the problems and their stable data, `HEAD`, the steps completed, and whether there are uncommitted changes. It never includes the clock. When a tick computes the fingerprint already in `NUDGE.md`, the file is left untouched (`"action": "unchanged"`). When the state changes, the nudge is overwritten and the report logs `Overwrote previous STALLED nudge with SCOPE DRIFT nudge for t05`.
- **Stale nudges are removed.** When a worker has no problems and its `NUDGE.md` was written by babysit, the file is deleted and the report logs `Stale nudge removed: <path> (worker recovered)`. A `NUDGE.md` babysit did not write is left alone (`keep_foreign`).
- **No nudge without an assignment.** `UNKNOWN_ASSIGNMENT` workers get no `NUDGE.md`, and an existing one is left as it is.
- `NUDGE.md` and `.NUDGE.md.tmp` are the only files the tool writes in a worktree. `/build` lists both in `info/exclude`, so they never show up in a worker's diff.

## Tick counter and auto-stop

`$STATE/babysit.json` holds the session start, the tick number, and the last tick time. It is written atomically after every tick. The hard limit is reached at **tick 24 or 2 hours after the session started**, whichever comes first. The tick that reaches it still runs in full (assessment, nudges, report) and then signals auto-stop with the message `Babysit auto-stopped after 2 hours.` Later ticks keep signalling auto-stop until a tick runs with `--reset`.

Zero worker worktrees also signal auto-stop, with `No active workers. Babysit exiting.` This is the normal shutdown path after Phase 7 cleanup.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | The tick ran and nothing needs the model. Nudges may have been written or removed. |
| 1 | The tick ran and `llm_required` is not empty: at least one `BS-BLOCKED` or `BS-UNKNOWN-ASSIGNMENT` detection. |
| 2 | Bad input or an internal failure: a usage error, a missing state dir, a state dir outside a git repository, an unreadable or invalid `config.json` or `babysit.json`, or an unexpected exception. A message goes to stderr and stdout is empty. On bad input nothing was judged, no nudge was written, and the tick was not counted. |
| 3 | Auto-stop: zero workers, or the hard limit. Stop the loop. `llm_required` may still list outcomes to handle. |

## JSON output (`--json`)

```json
{
  "schema": "babysit/tick/v1",
  "now": "2027-01-15T08:00:00Z",
  "tick": 3, "max_ticks": 24, "max_minutes": 120,
  "session_started_at": "2027-01-15T07:50:00Z", "elapsed_minutes": 10.0,
  "auto_stop": null,
  "workers": [
    {"task_id": "t02", "branch": "build/t02-api", "worktree": "/abs/.claude/worktrees/t02-api",
     "status": "flagged", "complexity": "M", "steps_completed": 1, "steps_total": 3, "commits": 2,
     "last_commit_at": "2027-01-15T07:48:00Z", "last_commit_age_minutes": 12, "uncommitted": false,
     "problems": ["BS-STALLED"],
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
              "steps_completed": 1, "steps_total": 3},
  "repo": "/abs", "state_file": "/abs/.claude/build/babysit.json"
}
```

- `status` is `healthy`, `complete`, `flagged`, or `unknown_assignment`.
- `auto_stop` is null, or `{"reason": "no_workers" | "hard_limit", "message": "..."}`.
- `detections[].id` is the rule id. `detections[].key` (`<rule id>:<branch>`) identifies one detection and stays the same across ticks while it persists. `data` holds the stable facts (files, step numbers, shas, the blocker reason); `metrics` holds time-derived values.
- `llm_required` is the subset of `detections` with `llm_required: true`.
- `nudge.action` is `write`, `overwrite`, `unchanged`, `delete`, `keep_foreign`, `none`, `skip` (unknown assignment), or `worktree_missing` (the worktree vanished during the tick).
- `summary.steps_completed` and `summary.steps_total` count only workers whose manifest has `steps`.

Without `--json` the tool prints the console report: a header with the time and `Tick N/24 (max 2h)`, one row per worker (task, `N/M steps`, last commit age or `COMPLETE`, and `→ NUDGED (problem)`), then `NUDGES WRITTEN`, `STALE NUDGES REMOVED`, `BLOCKERS`, `UNKNOWN ASSIGNMENTS`, an `OVERALL` line, and the auto-stop message when there is one.

## Applying the rules by hand

Use this only when you cannot run the tool, for example when no shell is available or when you are asked about a described scenario rather than a live build. Apply the rules table, thresholds, and nudge rules above to the facts you have, fill the templates from `scripts/babysit_ctl/templates/`, and use the same atomic write the tool uses:

```bash
cat > [WORKTREE_PATH]/.NUDGE.md.tmp << 'EOF'
[nudge contents]
EOF
mv [WORKTREE_PATH]/.NUDGE.md.tmp [WORKTREE_PATH]/NUDGE.md
```

Report in the console layout above, including `Tick [N]/24 (max 2h)`, any `Overwrote previous X nudge with Y nudge for tNN` and `Stale nudge removed: <path> (worker recovered)` lines, and `Babysit auto-stopped after 2 hours.` when the hard limit is reached. Never modify any file other than `NUDGE.md` and its `.tmp`.

## Tests

```bash
python3 -m unittest discover -s skills/babysit/tests -v
```

`test_rules.py`, `test_nudge.py`, and `test_state.py` test the pure rules, nudge rendering and planning, and the tick counter on hand-built snapshots. `test_tick_git.py` runs whole ticks against temporary git repositories.
