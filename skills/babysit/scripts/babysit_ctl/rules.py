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
RULES = OrderedDict((
    ("BS-STALLED", "STALLED"),
    ("BS-SLOW", "SLOW"),
    ("BS-SCOPE-DRIFT", "SCOPE DRIFT"),
    ("BS-REPEATED-FAILURE", "REPEATED FAILURE"),
    ("BS-NO-PROGRESS", "NO PROGRESS"),
    ("BS-BLOCKED", "BLOCKED"),
    ("BS-UNKNOWN-ASSIGNMENT", "UNKNOWN_ASSIGNMENT"),
))
PROBLEM_TO_RULE = {problem: rule for rule, problem in RULES.items()}

# Outcomes the tool cannot resolve on its own: the model handles these.
LLM_RULES = ("BS-BLOCKED", "BS-UNKNOWN-ASSIGNMENT")

STALL_MINUTES = 10          # STALLED: "No commits in the last 10 minutes"
NO_PROGRESS_MINUTES = 10    # NO PROGRESS: "Worktree exists for 10+ minutes with zero commits"
REPEATED_FAILURE_COMMITS = 3  # REPEATED FAILURE: "3+ commits on the same step"
# SLOW: max minutes per step. S, M and L come from the skill's table; XL was
# missing there and continues its 10-minute steps.
SLOW_MINUTES = OrderedDict((("S", 10), ("M", 20), ("L", 30), ("XL", 40)))

# "feat(t03): step 2 - ...", "fix(t03)!: [R-001] [R-004] step 2 ...". The scope
# must be this task's id; any conventional-commit type counts.
_STEP_RE = re.compile(
    r"^[A-Za-z]+\((?P<scope>[^)]*)\)!?:\s*(?:\[[^\]]*\]\s*)*step\s+(?P<step>\d+)\b",
    re.IGNORECASE,
)
_BLOCKED_RE = re.compile(r"BLOCKED:(?P<reason>[^\n]*)")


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

    @property
    def problems(self):
        return [d.problem for d in self.detections]

    @property
    def nudge_detections(self):
        """Detections a NUDGE.md is written for (all except UNKNOWN_ASSIGNMENT)."""
        return [d for d in self.detections if d.rule_id != "BS-UNKNOWN-ASSIGNMENT"]


def step_of(commit_message, task_id):
    """Return the step number a commit is tagged with for this task, else None."""
    subject = commit_message.split("\n", 1)[0].strip()
    match = _STEP_RE.match(subject)
    if not match or match.group("scope").strip().lower() != task_id.lower():
        return None
    return int(match.group("step"))


def blocked_reason(commit_message):
    """Return the text after ``BLOCKED:`` in a commit message, or None."""
    match = _BLOCKED_RE.search(commit_message)
    if not match:
        return None
    reason = match.group("reason").strip().strip("\"'").strip()
    return reason or "(no reason given)"


def out_of_scope_files(snapshot):
    """Changed files, committed or not, that the manifest does not allow.

    Allowed means listed in owned_files or shared_files (gate-check.sh allows
    both), or matched by scope_ignore. NUDGE.md and its .tmp never count.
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
    tagged = [(c, step_of(c.message, task_id)) for c in commits]
    completed = sorted({step for _, step in tagged if step is not None})
    total = len(manifest.steps) if manifest.steps is not None else None
    complete = bool(total) and set(range(1, total + 1)).issubset(completed)

    if total is not None:
        remaining = [n for n in range(1, total + 1) if n not in completed]
        next_step = remaining[0] if remaining else None
    else:
        remaining = None
        gaps = [n for n in range(1, (max(completed) if completed else 0) + 2) if n not in completed]
        next_step = gaps[0]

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
    # threshold. With zero steps completed the elapsed time itself is the pace.
    if commits and not complete:
        threshold = SLOW_MINUTES[manifest.complexity]
        elapsed = now - first_at
        pace = elapsed / len(completed) if completed else elapsed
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
    # step counted is the one the latest step-tagged commit names.
    if not complete:
        latest = next((step for _, step in tagged if step is not None), None)
        if latest is not None:
            attempts = [c.sha for c, step in tagged if step == latest]
            if len(attempts) >= REPEATED_FAILURE_COMMITS:
                detections.append(Detection(
                    "BS-REPEATED-FAILURE",
                    "%d commits on step %d without moving on." % (len(attempts), latest),
                    data={"step": latest, "commits": len(attempts), "shas": attempts},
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

    # BLOCKED: the last commit message contains "BLOCKED:".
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
    )


def format_duration(seconds):
    minutes = int(max(seconds, 0) // 60)
    if minutes < 60:
        return "%dm" % minutes
    return "%dh %dm" % (minutes // 60, minutes % 60)


def format_age(seconds):
    return format_duration(seconds) + " ago"
