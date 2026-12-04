---
name: babysit
description: "Cron supervisor that checks on worker subagents every ~5 minutes by running the model-free `babysit tick` command, which compares each worker's git progress against its task manifest and writes NUDGE.md into drifting worktrees. The model only handles BLOCKED, UNKNOWN_ASSIGNMENT, and NUDGE_ERROR outcomes. Trigger: babysit, supervise workers, watch agents."
user-invocable: true
---

# /babysit — Worker Supervisor (Cron)

You are a **supervisor**. You do not write code. The `babysit tick` command does the supervision deterministically, without a model: it finds the `build/tNN-*` worker worktrees, reads each assignment from `.claude/build/tasks/tNN.json` and the worker's git state, applies the detection rules (STALLED, SLOW, SCOPE DRIFT, REPEATED FAILURE, NO PROGRESS, BLOCKED), writes `NUDGE.md` atomically into drifting worktrees, removes stale nudges, and counts ticks. Each `/loop` tick still costs you one small model turn: run the command, read the exit code, and act only on what it cannot decide.

The rules, thresholds, nudge templates, report layout, JSON schema, and exit codes are in `references/babysit-tick.md`.

## Paths

- `BABYSIT`: the absolute path to this skill's `scripts/babysit`.
- `STATE`: the absolute path to the main checkout's `.claude/build`.

## Start and stop

```
/loop 5m /babysit
```

Each tick of the loop runs one command:

```bash
"$BABYSIT" tick --state-dir "$STATE" --json
```

Sessions take care of themselves: a tick starts a new session (tick 1, a fresh 2-hour clock) after an auto-stop, after a gap of more than 15 minutes, or when there is no state yet. `--reset` exists only as a manual override.

To stop early, run `/loop stop`. The tool also signals auto-stop by itself (exit 3) when it finds zero worker worktrees, or at tick 24 or 2 hours, whichever comes first.

## Read the result

| Exit | Meaning | What you do |
| --- | --- | --- |
| 0 | Tick ran; nothing needs you. Nudges may have been written or removed. | Print one line: `Tick N/24: W workers, F flagged, X nudges written, Y removed.` Nothing else. |
| 1 | `llm_required` is not empty. | Handle each entry as below, then continue the loop. |
| 2 | Bad input (message on stderr). | Show the message to the orchestrator and stop the loop. Do not guess. If it names a corrupt `babysit.json`, re-run with `--reset`. |
| 3 | Auto-stop. | Print `auto_stop.message` (`No active workers. Babysit exiting.` or `Babysit auto-stopped after 2 hours. ...`) and the worker rows, handle any `llm_required` entries, then stop the loop. Do not reschedule. |

Each entry in `detections` and `llm_required` has a stable rule `id`, a `key` that stays the same across ticks, the `task_id`, `branch`, `worktree`, a `message`, and the stable facts in `data`. Nudges written this tick are in `workers[].nudge`, with a `log` line such as `Overwrote previous STALLED nudge with SCOPE DRIFT nudge for t05`. `workers[].notes` flags `step tags missing` and similar gaps.

### BLOCKED (`BS-BLOCKED`)

A line of the worker's last commit message starts with `BLOCKED:` (`data.reason`). The tool has already written the BLOCKED nudge that tells the worker to continue with unblocked steps. You:

1. Tell the orchestrator: task id, branch, reason, and the commit (`data.commit`).
2. If the reason asks for a file outside the task's scope, say which file and which task owns it, so the orchestrator can sequence or reassign. Do not grant access yourself and do not edit the manifest.
3. Report the same blocker once. Its `key` stays the same on later ticks while it persists; mention it again only if the reason changes.

### UNKNOWN_ASSIGNMENT (`BS-UNKNOWN-ASSIGNMENT`)

The tool could not determine the assignment, so it wrote no nudge. `data.reason` says why:

- `no task manifest at tasks/tNN.json`: the worktree is not part of this build (a leftover from an earlier run) or the orchestrator has not written its manifest. Report it as "Cannot determine task assignment for worktree [path]. Check plan files." and ask the orchestrator to write the manifest or remove the stale worktree.
- An invalid manifest (schema error, a `task_id` or `branch` that does not match the worktree): report the error verbatim; the orchestrator fixes the manifest.
- A `.git` that points outside this repository: report it and do not touch that directory.
- `diff_base ... does not resolve`, `base_ref ... does not resolve`, or a git or I/O error: report it; usually `git fetch` or a corrected `diff_base` fixes it.

Never write a `NUDGE.md` by hand for these workers.

### NUDGE_ERROR (`BS-NUDGE-ERROR`)

Writing or removing `NUDGE.md` failed (`data.error`), for example because `NUDGE.md` is a directory. Report the path and the error to the orchestrator. Do not try to fix the worktree.

## Rules you keep

- **Read-only except NUDGE.md.** Never modify code, plans, manifests, configs, or git state. The tool writes only `NUDGE.md` and `.NUDGE.md.tmp` in worktrees, and `babysit.json` and `babysit.lock` in `$STATE`.
- **No subagents, no waiting.** Run the tick, act, exit.
- **No shell, or a described scenario instead of a live build?** Apply the same rules by hand from `references/babysit-tick.md` ("Applying the rules by hand"): it has the templates, the report layout, and the atomic write (heredoc to `.NUDGE.md.tmp`, then `mv` to `NUDGE.md`). Print the console report with `Tick [N]/24 (max 2h)`.

Workers read `NUDGE.md` before each step, act on it, and delete it (see `skills/build/references/worker-prompt.md`). When a nudge conflicts with their step, or they are stuck, they stop with a final message starting `BLOCKED:`. That message reaches the orchestrator directly as the worker's Agent result, not through babysit, which reads commit messages only and sees a blocker only when a commit message has a line starting with `BLOCKED:`.
