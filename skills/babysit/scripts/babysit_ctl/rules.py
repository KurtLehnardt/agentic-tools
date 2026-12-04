"""The detection rules from the babysit skill, as pure functions.

``assess(snapshot, now)`` takes one WorkerSnapshot and the current time (epoch
seconds) and returns an Assessment. It never runs git and never reads the clock.

Rule ids are stable for the life of the babysit/tick/v1 schema. RULES is in the
order of the original SKILL.md detection table, which is also the order in which
problems are listed in a nudge and in the report.
"""

import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from babysit_ctl.snapshot import NUDGE_FILES, matches_any

# rule id -> problem name. UNKNOWN_ASSIGNMENT is not a row of the original
# table, but the original Phase 2 names it, and it is reported the same way.
# NUDGE_ERROR is raised by the tick itself when NUDGE.md cannot be written or
# removed; it is never part of an assessment.
RULES = OrderedDict((
    ("BS-STALLED", "STALLED"),
    ("BS-SLOW", "SLOW"),
    ("BS-SCOPE-DRIFT", "SCOPE DRIFT"),
    ("BS-REPEATED-FAILURE", "REPEATED FAILURE"),
    ("BS-NO-PROGRESS", "NO PROGRESS"),
    ("BS-BLOCKED", "BLOCKED"),
    ("BS-UNKNOWN-ASSIGNMENT", "UNKNOWN_ASSIGNMENT"),
    ("BS-NUDGE-ERROR", "NUDGE_ERROR"),
))

# Outcomes the tool cannot resolve on its own: the model handles these.
LLM_RULES = ("BS-BLOCKED", "BS-UNKNOWN-ASSIGNMENT", "BS-NUDGE-ERROR")
# Detections that never produce a NUDGE.md.
NO_NUDGE_RULES = ("BS-UNKNOWN-ASSIGNMENT", "BS-NUDGE-ERROR")

STALL_MINUTES = 10          # STALLED: "No commits in the last 10 minutes"
NO_PROGRESS_MINUTES = 10    # NO PROGRESS: "Worktree exists for 10+ minutes with zero commits"
REPEATED_FAILURE_COMMITS = 3  # REPEATED FAILURE: "3+ commits on the same step" ...
REPEATED_FAILURE_FIXES = 2    # ... of which at least 2 are fix commits (a retry, not a follow-up)
# SLOW: max minutes per step. S, M and L come from the skill's table; XL was
# missing there and continues its 10-minute steps.
SLOW_MINUTES = OrderedDict((("S", 10), ("M", 20), ("L", 30), ("XL", 40)))

NOTE_TAGS_MISSING = "step tags missing"

# "feat(t03): [R-001] step 2 - ...", "fix(t03)!: [R-001] [R-004] step 2 ...". The
# scope must be this task's id; any conventional-commit type counts as a step tag.
_STEP_RE = re.compile(
    r"^(?P<type>[A-Za-z]+)\((?P<scope>[^)]*)\)!?:\s*(?:\[[^\]]*\]\s*)*step\s+(?P<step>\d+)\b",
    re.IGNORECASE,
)
# BLOCKED: must start a line (after optional whitespace), so a subject that merely
# mentions the word does not count.
_BLOCKED_RE = re.compile(r"^\s*BLOCKED:(?P<reason>[^\n]*)$", re.MULTILINE)


@dataclass
class Detection:
    """One problem found on one worker.

    ``data`` holds only values that do not change while the worker's state is
    unchanged (files, step numbers, commit shas); it feeds the nudge fingerprint.
    ``metrics`` holds time-derived values (minutes idle, pace) for the report.
    """

    rule_id: str
    message: str
    data: Dict = field(default_factory=dict)
    metrics: Dict = field(default_factory=dict)

    @property
    def problem(self):
        return RULES[self.rule_id]

    @property
    def llm_required(self):
        return self.rule_id in LLM_RULES


@dataclass
class Assessment:
    """The verdict on one worker.

    ``steps_total``, ``next_step`` and ``remaining_steps`` are None whenever the
    step list is not known: the manifest has no ``steps``, or commits carry step
    numbers outside 1..N (plan-wide numbering). Nudges then never name a step.
    """

    snapshot: object
    status: str  # healthy | complete | flagged | unknown_assignment
    detections: List[Detection] = field(default_factory=list)
    steps_completed: List[int] = field(default_factory=list)
    steps_total: Optional[int] = None
    next_step: Optional[int] = None
    remaining_steps: Optional[List[int]] = None
    out_of_scope: List[str] = field(default_factory=list)
    uncommitted: bool = False
    first_commit_at: Optional[float] = None
    last_commit_at: Optional[float] = None
    notes: List[str] = field(default_factory=list)

    @property
    def problems(self):
        return [d.problem for d in self.detections]

    @property
    def nudge_detections(self):
        """Detections a NUDGE.md is written for."""
        return [d for d in self.detections if d.rule_id not in NO_NUDGE_RULES]


def step_tag(commit_message, task_id):
    """Return (type, step) for a commit tagged with a step of this task, else None."""
    subject = commit_message.split("\n", 1)[0].strip()
    match = _STEP_RE.match(subject)
    if not match or match.group("scope").strip().lower() != task_id.lower():
        return None
    return match.group("type").lower(), int(match.group("step"))


def step_of(commit_message, task_id):
    """Return the step number a commit is tagged with for this task, else None."""
    tag = step_tag(commit_message, task_id)
    return tag[1] if tag else None


def blocked_reason(commit_message):
    """Return the text after a line-leading ``BLOCKED:`` in a commit message, or None."""
    match = _BLOCKED_RE.search(commit_message)
    if not match:
        return None
    reason = match.group("reason").strip().strip("\"'").strip()
    return reason or "(no reason given)"


def out_of_scope_files(snapshot):
    """Changed files, committed or not, that the manifest does not allow.

    Allowed means listed in owned_files or shared_files (gate-check.sh allows
    both), or matched by scope_ignore on the full path or the basename. NUDGE.md
    and its .tmp never count.
    """
    manifest = snapshot.manifest
    allowed = set(manifest.owned_files) | set(manifest.shared_files)
    changed = set(snapshot.committed_files) | set(snapshot.uncommitted_files)
    return sorted(
        f for f in changed
        if f not in allowed and f not in NUDGE_FILES and not matches_any(f, snapshot.scope_ignore)
    )


def _minutes(seconds):
    return round(seconds / 60.0, 1)


def assess(snapshot, now):
    """Apply every rule to one worker. Pure: no git, no clock, no files."""
    if snapshot.manifest is None or snapshot.assignment_error:
        reason = snapshot.assignment_error or "no task manifest"
        detection = Detection(
            "BS-UNKNOWN-ASSIGNMENT",
            "Cannot determine task assignment for worktree %s: %s." % (snapshot.worktree, reason),
            data={"reason": reason},
        )
        return Assessment(snapshot=snapshot, status="unknown_assignment", detections=[detection])

    manifest = snapshot.manifest
    commits = snapshot.commits
    task_id = manifest.task_id
    tagged = [(c, step_tag(c.message, task_id)) for c in commits]
    completed = sorted({tag[1] for _, tag in tagged if tag})
    notes = []
    if commits and not completed:
        notes.append(NOTE_TAGS_MISSING)

    total = len(manifest.steps) if manifest.steps is not None else None
    if total is not None and any(n < 1 or n > total for n in completed):
        notes.append("step numbers outside 1..%d in commits" % total)
        total = None
    if total is not None:
        remaining = [n for n in range(1, total + 1) if n not in completed]
        next_step = remaining[0] if remaining else None
        complete = total > 0 and not remaining
    else:
        remaining, next_step, complete = None, None, False

    uncommitted = any(f not in NUDGE_FILES for f in snapshot.uncommitted_files)
    first_at = commits[-1].timestamp if commits else None
    last_at = commits[0].timestamp if commits else None
    out_of_scope = out_of_scope_files(snapshot)

    detections = []

    # STALLED: no commits in the last 10 minutes AND no uncommitted changes.
    # A worker with zero commits is NO PROGRESS's case, not this one.
    if commits and not complete and not uncommitted:
        idle = now - last_at
        if idle > STALL_MINUTES * 60:
            detections.append(Detection(
                "BS-STALLED",
                "No commits in the last %d minutes (last commit %s) and no uncommitted changes."
                % (STALL_MINUTES, format_age(idle)),
                data={"last_commit": commits[0].sha},
                metrics={"idle_minutes": _minutes(idle)},
            ))

    # SLOW: (elapsed time since first commit) / (steps completed) above the tier's
    # threshold. Without step tags there is no pace to measure, so no guess.
    if completed and not complete:
        threshold = SLOW_MINUTES[manifest.complexity]
        elapsed = now - first_at
        pace = elapsed / len(completed)
        if pace > threshold * 60:
            detections.append(Detection(
                "BS-SLOW",
                "Pace is %s per step over %d completed step(s); the %s threshold is %d minutes per step."
                % (format_duration(pace), len(completed), manifest.complexity, threshold),
                data={"complexity": manifest.complexity, "threshold_minutes": threshold,
                      "steps_completed": completed},
                metrics={"elapsed_minutes": _minutes(elapsed), "pace_minutes_per_step": _minutes(pace)},
            ))

    # SCOPE DRIFT: files modified that are not in the worker's file list.
    if out_of_scope:
        detections.append(Detection(
            "BS-SCOPE-DRIFT",
            "Modified %d file(s) outside the assigned scope: %s." % (len(out_of_scope), ", ".join(out_of_scope)),
            data={"files": out_of_scope},
        ))

    # REPEATED FAILURE: 3+ commits on the same step "without moving on", so the
    # step counted is the one the latest step-tagged commit names, and at least two
    # of them must be fix commits so that a step plus its test is not a "failure".
    if not complete and completed:
        latest = next(tag[1] for _, tag in tagged if tag)
        same = [(c, tag[0]) for c, tag in tagged if tag and tag[1] == latest]
        fixes = [c for c, kind in same if kind == "fix"]
        if len(same) >= REPEATED_FAILURE_COMMITS and len(fixes) >= REPEATED_FAILURE_FIXES:
            detections.append(Detection(
                "BS-REPEATED-FAILURE",
                "%d commits on step %d (%d of them fixes) without moving on." % (len(same), latest, len(fixes)),
                data={"step": latest, "commits": len(same), "fixes": len(fixes),
                      "shas": [c.sha for c, _ in same]},
            ))

    # NO PROGRESS: worktree exists for 10+ minutes with zero commits.
    if not commits and snapshot.created_at is not None:
        age = now - snapshot.created_at
        if age >= NO_PROGRESS_MINUTES * 60:
            detections.append(Detection(
                "BS-NO-PROGRESS",
                "Worktree has existed for %s with zero commits." % format_duration(age),
                data={"created_at": snapshot.created_at},
                metrics={"age_minutes": _minutes(age)},
            ))

    # BLOCKED: the last commit message has a line starting with "BLOCKED:".
    if commits:
        reason = blocked_reason(commits[0].message)
        if reason is not None:
            detections.append(Detection(
                "BS-BLOCKED",
                "The last commit reports a blocker: %s" % reason,
                data={"reason": reason, "commit": commits[0].sha},
            ))

    if detections:
        status = "flagged"
    elif complete:
        status = "complete"
    else:
        status = "healthy"
    return Assessment(
        snapshot=snapshot,
        status=status,
        detections=detections,
        steps_completed=completed,
        steps_total=total,
        next_step=next_step,
        remaining_steps=remaining,
        out_of_scope=out_of_scope,
        uncommitted=uncommitted,
        first_commit_at=first_at,
        last_commit_at=last_at,
        notes=notes,
    )


def format_duration(seconds):
    minutes = int(max(seconds, 0) // 60)
    if minutes < 60:
        return "%dm" % minutes
    return "%dh %dm" % (minutes // 60, minutes % 60)


def format_age(seconds):
    return format_duration(seconds) + " ago"
