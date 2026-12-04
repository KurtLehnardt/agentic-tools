"""NUDGE.md: rendering, the idempotence fingerprint, and the atomic write.

``plan_nudge`` is pure: it decides what to do with a worker's NUDGE.md from its
Assessment and returns the new content. ``apply_plan`` is the only function here
that touches the filesystem, and NUDGE.md and .NUDGE.md.tmp are the only files it
ever writes or removes.

Idempotence: every nudge carries a fingerprint of the worker state it was
written for (problems and their stable data, HEAD, steps completed, uncommitted
flag), never of the clock. A tick that computes the same fingerprint as the one
in the existing NUDGE.md leaves the file untouched, so repeated ticks on an
unchanged worker do not rewrite it.
"""

import errno
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from string import Template
from typing import Optional

from babysit_ctl.rules import format_age, format_duration
from babysit_ctl.snapshot import NUDGE_FILE, NUDGE_TMP_FILE

TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
# rule id -> template file. The frame is nudge.md.
TEMPLATE_FILES = {
    "BS-STALLED": "stalled.md",
    "BS-SLOW": "slow.md",
    "BS-SCOPE-DRIFT": "scope_drift.md",
    "BS-REPEATED-FAILURE": "repeated_failure.md",
    "BS-NO-PROGRESS": "no_progress.md",
    "BS-BLOCKED": "blocked.md",
}
FOOTER = "*This file was written by /babysit. Read it, act on it, then delete it.*"
_STATUS_RE = re.compile(r"^## Status: (?P<status>.+?)\s*$", re.MULTILINE)
_FINGERPRINT_RE = re.compile(r"<!-- babysit-fingerprint: (?P<fp>[0-9a-f]+) -->")

_templates = {}


def load_template(name):
    if name not in _templates:
        with open(os.path.join(TEMPLATE_DIR, name), encoding="utf-8") as handle:
            _templates[name] = Template(handle.read())
    return _templates[name]


@dataclass
class NudgePlan:
    """What to do with one worker's NUDGE.md.

    action: ``write`` (no nudge yet), ``overwrite`` (a different nudge exists),
    ``unchanged`` (an identical nudge exists), ``delete`` (a stale babysit nudge
    on a worker with no problems), ``keep_foreign`` (a NUDGE.md babysit did not
    write; left alone), ``none`` (nothing to do), or ``skip`` (UNKNOWN_ASSIGNMENT:
    no nudge is written without an assignment). ``apply_plan`` may turn a write
    into ``worktree_missing`` if the worktree vanished mid-tick.
    """

    action: str
    path: str
    status: Optional[str] = None
    previous_status: Optional[str] = None
    content: Optional[str] = None
    fingerprint: Optional[str] = None


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_existing(text):
    """Return (status, fingerprint, written_by_babysit) for a NUDGE.md text."""
    if text is None:
        return None, None, False
    status = _STATUS_RE.search(text)
    fingerprint = _FINGERPRINT_RE.search(text)
    ours = bool(fingerprint) or FOOTER in text
    return (status.group("status") if status else None,
            fingerprint.group("fp") if fingerprint else None,
            ours)


def fingerprint(assessment):
    snap = assessment.snapshot
    payload = {
        "task_id": snap.manifest.task_id,
        "branch": snap.branch,
        "head": snap.head,
        "steps_completed": assessment.steps_completed,
        "uncommitted": assessment.uncommitted,
        "problems": [[d.rule_id, d.data] for d in assessment.nudge_detections],
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# Without a known step list the tool never names a step number: the worker's own
# numbering (local or plan-wide) is not knowable from the manifest.
UNKNOWN_NEXT_STEP = "your next uncompleted step from Assigned steps in your dispatch prompt"
UNKNOWN_FIRST_STEP = "your first step from Assigned steps in your dispatch prompt"


def _step_label(manifest, number):
    return "step %d: %s" % (number, manifest.steps[number - 1])


def _unrecorded(manifest):
    if manifest.steps is not None:
        return ("your step commits use numbers outside 1..%d, the steps in tasks/%s.json; "
                "see Assigned steps in your dispatch prompt" % (len(manifest.steps), manifest.task_id))
    return "not recorded in tasks/%s.json; see Assigned steps in your dispatch prompt" % manifest.task_id


def _step_list_lines(manifest, numbers):
    if numbers is None:
        return "  (%s)" % _unrecorded(manifest)
    if not numbers:
        return "  (none)"
    return "\n".join("  %d. %s" % (n, manifest.steps[n - 1]) for n in numbers)


def _file_lines(manifest):
    lines = ["  - %s" % f for f in manifest.owned_files]
    lines += ["  - %s (shared: only inside your build:%s region)" % (f, manifest.task_id)
              for f in manifest.shared_files]
    return "\n".join(lines) if lines else "  (none listed in tasks/%s.json)" % manifest.task_id


def _file_inline(manifest):
    parts = ["`%s`" % f for f in manifest.owned_files]
    parts += ["`%s` (shared)" % f for f in manifest.shared_files]
    return ", ".join(parts) if parts else "(none listed in tasks/%s.json)" % manifest.task_id


def _template_values(assessment, detection, now):
    manifest = assessment.snapshot.manifest
    total = assessment.steps_total
    all_steps = list(range(1, total + 1)) if total is not None else None
    next_step = assessment.next_step
    if next_step is not None:
        next_label = first_label = _step_label(manifest, next_step)
    elif assessment.remaining_steps == []:
        next_label = first_label = "none: all assigned steps have commits"
    else:
        next_label, first_label = UNKNOWN_NEXT_STEP, UNKNOWN_FIRST_STEP
    values = {
        "next_step": next_label,
        "out_of_scope_files": "\n".join("  - %s" % f for f in assessment.out_of_scope),
        "owned_files": _file_lines(manifest),
        "full_step_list": _step_list_lines(manifest, all_steps),
        "first_step": first_label,
        "completed": str(len(assessment.steps_completed)),
        "total": str(total) if total is not None else "?",
        "complexity": manifest.complexity,
        "remaining_step_list": _step_list_lines(manifest, assessment.remaining_steps),
    }
    if detection.rule_id == "BS-NO-PROGRESS":
        values["duration"] = format_duration(now - assessment.snapshot.created_at)
    elif detection.rule_id == "BS-SLOW":
        values["duration"] = format_duration(now - assessment.first_commit_at)
        values["threshold"] = str(detection.data["threshold_minutes"])
    elif detection.rule_id == "BS-REPEATED-FAILURE":
        values["attempts"] = str(detection.data["commits"])
        values["step"] = str(detection.data["step"])
    elif detection.rule_id == "BS-BLOCKED":
        values["blocked_reason"] = detection.data["reason"]
        if assessment.remaining_steps is None:
            values["remaining_steps"] = "unknown (%s)" % _unrecorded(manifest)
        else:
            # The worker is taken to be blocked on its next uncompleted step.
            others = [n for n in assessment.remaining_steps if n != next_step]
            values["remaining_steps"] = ", ".join(_step_label(manifest, n) for n in others) or "none"
    return values


def render(assessment, now, fp=None):
    """Render the full NUDGE.md text for a flagged worker."""
    manifest = assessment.snapshot.manifest
    detections = assessment.nudge_detections
    actions = []
    for detection in detections:
        body = load_template(TEMPLATE_FILES[detection.rule_id]).substitute(
            _template_values(assessment, detection, now)).rstrip("\n")
        actions.append(body if len(detections) == 1 else "**%s**\n\n%s" % (detection.problem, body))
    total = assessment.steps_total
    if total is not None:
        step_list = "; ".join(_step_label(manifest, n) for n in range(1, total + 1)) or "(none)"
    else:
        step_list = _unrecorded(manifest)
    if assessment.last_commit_at is not None:
        last_commit = "%s (%s)" % (format_age(now - assessment.last_commit_at), assessment.snapshot.commits[0].sha[:7])
    else:
        last_commit = "none"
    return load_template("nudge.md").substitute({
        "timestamp": iso(now),
        "status": status_line(assessment),
        "task_id": manifest.task_id,
        "step_list": step_list,
        "file_list": _file_inline(manifest),
        "progress": "%d/%s" % (len(assessment.steps_completed), total if total is not None else "?"),
        "last_commit": last_commit,
        "uncommitted": "Y" if assessment.uncommitted else "N",
        "issues": "\n".join("- **%s:** %s" % (d.problem, d.message) for d in detections),
        "actions": "\n\n".join(actions),
        "fingerprint": fp or fingerprint(assessment),
    })


def status_line(assessment):
    return ", ".join(d.problem for d in assessment.nudge_detections)


def plan_nudge(assessment, now):
    """Decide what to do with this worker's NUDGE.md. Pure."""
    snap = assessment.snapshot
    path = os.path.join(snap.worktree, NUDGE_FILE)
    previous_status, previous_fp, ours = parse_existing(snap.existing_nudge)
    if assessment.status == "unknown_assignment":
        return NudgePlan("skip", path, previous_status=previous_status)
    if assessment.nudge_detections:
        fp = fingerprint(assessment)
        status = status_line(assessment)
        if snap.existing_nudge is not None and previous_fp == fp:
            return NudgePlan("unchanged", path, status=status, previous_status=previous_status, fingerprint=fp)
        action = "overwrite" if snap.existing_nudge is not None else "write"
        return NudgePlan(action, path, status=status, previous_status=previous_status,
                         content=render(assessment, now, fp), fingerprint=fp)
    if snap.existing_nudge is not None:
        return NudgePlan("delete" if ours else "keep_foreign", path, previous_status=previous_status)
    return NudgePlan("none", path)


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            raise


def atomic_write(path, content):
    """Write ``content`` to ``path`` through .NUDGE.md.tmp and an atomic rename.

    The worktree belongs to a worker, so the temporary path is never trusted:
    whatever is there (a stale file, or a symlink pointing elsewhere) is unlinked
    first, and the new file is created with O_EXCL and O_NOFOLLOW so a symlink
    planted in between makes the write fail instead of following it. The name
    stays .NUDGE.md.tmp because /build lists it in info/exclude; concurrent
    ticks are serialised by the tick lock.
    """
    tmp = os.path.join(os.path.dirname(path), NUDGE_TMP_FILE)
    _unlink_quiet(tmp)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            _unlink_quiet(tmp)
        except OSError:
            pass
        raise


def apply_plan(plan):
    """Carry out a NudgePlan. Returns the plan, with action updated if the worktree vanished."""
    worktree = os.path.dirname(plan.path)
    if plan.action in ("write", "overwrite"):
        if not os.path.isdir(worktree):
            plan.action = "worktree_missing"
            return plan
        atomic_write(plan.path, plan.content)
    elif plan.action == "delete":
        try:
            os.remove(plan.path)
        except FileNotFoundError:
            pass
    return plan
