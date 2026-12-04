"""One babysit tick: discover, assess, nudge, persist the counter, report.

``evaluate`` is pure: it turns snapshots, the tick state, and the time into the
assessments, nudge plans, and the babysit/tick/v1 result. ``run`` wraps it with
the I/O (state file, git adapter, NUDGE.md writes). ``render_text`` prints the
console report.
"""

import os

from babysit_ctl import gitstate, nudge, rules, state as tick_state
from babysit_ctl.rules import format_age
from babysit_ctl.snapshot import WorkerSnapshot

SCHEMA = "babysit/tick/v1"

EXIT_OK = 0
EXIT_LLM_REQUIRED = 1
EXIT_BAD_INPUT = 2
EXIT_AUTO_STOP = 3

NO_WORKERS_MESSAGE = "No active workers. Babysit exiting."
HARD_LIMIT_MESSAGE = ("Babysit auto-stopped after 2 hours. If workers are still running, check them "
                      "manually with /status or re-start with /loop 5m /babysit.")


class InputError(ValueError):
    """Bad command-line input: no state dir, not a git repository, bad config or state file."""


def _display_path(path, repo):
    try:
        rel = os.path.relpath(path, repo)
    except ValueError:
        return path
    return path if rel.startswith("..") else rel


def _detection_json(detection, snap):
    return {
        "id": detection.rule_id,
        "key": "%s:%s" % (detection.rule_id, snap.branch),
        "problem": detection.problem,
        "task_id": snap.task_id,
        "branch": snap.branch,
        "worktree": snap.worktree,
        "llm_required": detection.llm_required,
        "message": detection.message,
        "data": detection.data,
        "metrics": detection.metrics,
    }


def _nudge_log(plan, task_id, repo):
    path = _display_path(plan.path, repo)
    if plan.action == "overwrite" and plan.previous_status and plan.previous_status != plan.status:
        return "Overwrote previous %s nudge with %s nudge for %s" % (plan.previous_status, plan.status, task_id)
    if plan.action == "overwrite":
        return "Updated %s nudge for %s" % (plan.status, task_id)
    if plan.action == "write":
        return "Wrote %s nudge for %s" % (plan.status, task_id)
    if plan.action == "delete":
        return "Stale nudge removed: %s (worker recovered)" % path
    return None


def evaluate(snapshots, tick, now, repo):
    """Assess every worker and plan its nudge. Pure. Returns (assessments, plans, result)."""
    assessments = [rules.assess(s, now) for s in snapshots]
    plans = [nudge.plan_nudge(a, now) for a in assessments]
    workers, detections, llm_required = [], [], []
    for a, plan in zip(assessments, plans):
        snap = a.snapshot
        dets = [_detection_json(d, snap) for d in a.detections]
        detections.extend(dets)
        llm_required.extend(d for d in dets if d["llm_required"])
        manifest = snap.manifest
        workers.append({
            "task_id": snap.task_id,
            "branch": snap.branch,
            "worktree": snap.worktree,
            "status": a.status,
            "complexity": manifest.complexity if manifest else None,
            "steps_completed": len(a.steps_completed) if manifest else None,
            "steps_total": a.steps_total,
            "commits": len(snap.commits),
            "last_commit_at": nudge.iso(a.last_commit_at) if a.last_commit_at is not None else None,
            "last_commit_age_minutes": (int(max(now - a.last_commit_at, 0) // 60)
                                        if a.last_commit_at is not None else None),
            "uncommitted": a.uncommitted,
            "problems": [d.rule_id for d in a.detections],
            "nudge": {
                "action": plan.action,
                "path": plan.path,
                "status": plan.status,
                "previous_status": plan.previous_status,
                "fingerprint": plan.fingerprint,
                "log": _nudge_log(plan, snap.task_id, repo),
            },
        })

    limit = tick_state.limit_reached(tick, now)
    if not snapshots:
        auto_stop = {"reason": "no_workers", "message": NO_WORKERS_MESSAGE}
    elif limit:
        auto_stop = {"reason": "hard_limit", "message": HARD_LIMIT_MESSAGE}
    else:
        auto_stop = None

    known = [a for a in assessments if a.snapshot.manifest is not None and a.steps_total is not None]
    result = {
        "schema": SCHEMA,
        "now": nudge.iso(now),
        "tick": tick["tick"],
        "max_ticks": tick_state.MAX_TICKS,
        "max_minutes": tick_state.MAX_MINUTES,
        "session_started_at": nudge.iso(tick["session_started_at"]),
        "elapsed_minutes": round((now - tick["session_started_at"]) / 60.0, 1),
        "auto_stop": auto_stop,
        "workers": workers,
        "detections": detections,
        "llm_required": llm_required,
        "summary": {
            "workers": len(workers),
            "healthy": sum(1 for w in workers if w["status"] == "healthy"),
            "complete": sum(1 for w in workers if w["status"] == "complete"),
            "flagged": sum(1 for w in workers if w["status"] == "flagged"),
            "unknown_assignment": sum(1 for w in workers if w["status"] == "unknown_assignment"),
            "blockers": sum(1 for d in detections if d["id"] == "BS-BLOCKED"),
            "nudges_written": sum(1 for p in plans if p.action in ("write", "overwrite")),
            "nudges_unchanged": sum(1 for p in plans if p.action == "unchanged"),
            "nudges_removed": sum(1 for p in plans if p.action == "delete"),
            "steps_completed": sum(len(a.steps_completed) for a in known),
            "steps_total": sum(a.steps_total for a in known),
        },
    }
    return assessments, plans, result


def exit_code(result):
    if result["auto_stop"]:
        return EXIT_AUTO_STOP
    if result["llm_required"]:
        return EXIT_LLM_REQUIRED
    return EXIT_OK


def collect_snapshots(state_dir, repo):
    base_ref, scope_ignore = gitstate.load_config(state_dir)
    snapshots = []
    for branch, task_id, path in gitstate.discover_workers(repo):
        try:
            snapshots.append(gitstate.snapshot_worker(state_dir, branch, task_id, path, base_ref, scope_ignore))
        except gitstate.GitError as exc:
            if not os.path.isdir(path):
                continue  # removed between discovery and inspection
            snapshots.append(WorkerSnapshot(branch=branch, task_id=task_id, worktree=path,
                                            assignment_error="git error: %s" % exc))
    return snapshots


def run(state_dir, now, repo=None, reset=False):
    """Run one tick with I/O. Returns (result, exit_code). Raises InputError."""
    if not os.path.isdir(state_dir):
        raise InputError("state dir %s does not exist or is not a directory" % state_dir)
    state_dir = os.path.abspath(state_dir)
    try:
        repo = gitstate.repo_root(repo or state_dir)
    except gitstate.GitError as exc:
        raise InputError("cannot find the git repository: %s" % exc)
    state_path = os.path.join(state_dir, tick_state.STATE_FILE)
    try:
        previous = None if reset else tick_state.load(state_path)
        snapshots = collect_snapshots(state_dir, repo)
    except (tick_state.StateError, ValueError) as exc:
        raise InputError(str(exc))
    tick = tick_state.advance(previous, now, reset=reset)
    _, plans, result = evaluate(snapshots, tick, now, repo)
    for plan, worker in zip(plans, result["workers"]):
        nudge.apply_plan(plan)
        worker["nudge"]["action"] = plan.action
    tick_state.save(state_path, tick)
    result["repo"] = repo
    result["state_file"] = state_path
    return result, exit_code(result)


_MARKS = {"healthy": "✓", "complete": "✓", "unknown_assignment": "?"}
_SEVERE = ("BS-SCOPE-DRIFT", "BS-REPEATED-FAILURE", "BS-BLOCKED")


def render_text(result):
    """The console report, in the layout of the original skill."""
    repo = result.get("repo", "")
    width = 57
    lines = [
        "╔" + "═" * width + "╗",
        "║" + ("BABYSIT CHECK — %s" % result["now"]).center(width) + "║",
        "║" + ("Tick %d/%d (max %dh)" % (result["tick"], result["max_ticks"], result["max_minutes"] // 60)).center(width) + "║",
        "╠" + "═" * width + "╣",
        "",
    ]
    stop = result["auto_stop"]
    if stop and stop["reason"] == "no_workers":
        lines += [stop["message"], "╚" + "═" * width + "╝"]
        return "\n".join(lines) + "\n"

    workers = result["workers"]
    lines.append("WORKERS: %d active" % len(workers))
    lines.append("")
    name_width = max([len(os.path.basename(w["worktree"])) for w in workers] + [10])
    for w in workers:
        if w["status"] == "flagged":
            mark = "✗" if any(p in _SEVERE for p in w["problems"]) else "⚠"
        else:
            mark = _MARKS[w["status"]]
        name = os.path.basename(w["worktree"]).ljust(name_width)
        if w["status"] == "unknown_assignment":
            lines.append("  %s %s  UNKNOWN_ASSIGNMENT" % (mark, name))
            continue
        total = w["steps_total"] if w["steps_total"] is not None else "?"
        steps = ("%d/%s steps" % (w["steps_completed"], total)).ljust(12)
        if w["status"] == "complete":
            tail = "COMPLETE"
        else:
            age = ("%s" % format_age(w["last_commit_age_minutes"] * 60)) if w["last_commit_age_minutes"] is not None else "none"
            tail = "last commit: %s" % age
        problems = [rules.RULES[p] for p in w["problems"]]
        if problems:
            verb = "NUDGED" if w["nudge"]["action"] in ("write", "overwrite", "unchanged") else "FLAGGED"
            tail = tail.ljust(24) + "  → %s (%s)" % (verb, ", ".join(p.lower() for p in problems))
        lines.append("  %s %s  %s  %s" % (mark, name, steps, tail))
    lines.append("")

    written = [w for w in workers if w["nudge"]["action"] in ("write", "overwrite")]
    lines.append("NUDGES WRITTEN: %d" % len(written))
    for w in written:
        note = ""
        prev = w["nudge"]["previous_status"]
        if w["nudge"]["action"] == "overwrite" and prev:
            note = " — overwrote previous %s" % prev
        lines.append("  - %s (%s%s)" % (_display_path(w["nudge"]["path"], repo), w["nudge"]["status"], note))
    for w in written:
        log = w["nudge"]["log"]
        if log and log.startswith("Overwrote"):
            lines.append("  %s" % log)
    unchanged = [w for w in workers if w["nudge"]["action"] == "unchanged"]
    if unchanged:
        lines.append("NUDGES UNCHANGED: %d" % len(unchanged))
        for w in unchanged:
            lines.append("  - %s (%s)" % (_display_path(w["nudge"]["path"], repo), w["nudge"]["status"]))
    lines.append("")

    removed = [w for w in workers if w["nudge"]["action"] == "delete"]
    lines.append("STALE NUDGES REMOVED: %d" % len(removed))
    for w in removed:
        lines.append("  - %s (worker recovered)" % _display_path(w["nudge"]["path"], repo))
    lines.append("")

    blockers = [d for d in result["detections"] if d["id"] == "BS-BLOCKED"]
    lines.append("BLOCKERS: %d" % len(blockers))
    for d in blockers:
        lines.append("  - %s: %s" % (d["task_id"], d["data"]["reason"]))
    unknown = [d for d in result["detections"] if d["id"] == "BS-UNKNOWN-ASSIGNMENT"]
    if unknown:
        lines.append("UNKNOWN ASSIGNMENTS: %d" % len(unknown))
        for d in unknown:
            lines.append("  - %s" % d["message"])
    lines.append("")

    s = result["summary"]
    known = sum(1 for w in workers if w["steps_total"] is not None)
    overall = "OVERALL: %d/%d steps complete across %d workers" % (s["steps_completed"], s["steps_total"], known)
    if known < len(workers):
        overall += " (%d without a recorded step list)" % (len(workers) - known)
    lines.append(overall)
    if stop:
        lines += ["", stop["message"]]
    lines.append("╚" + "═" * width + "╝")
    return "\n".join(lines) + "\n"
