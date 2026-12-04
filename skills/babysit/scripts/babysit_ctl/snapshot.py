"""Plain data for one tick: task manifests and per-worker git snapshots.

Nothing in this module runs git or touches the clock. The git adapter
(gitstate.py) fills these structures, and the rules (rules.py) read them, so the
rules can be tested on hand-built snapshots without a repository.
"""

import posixpath
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

COMPLEXITIES = ("S", "M", "L", "XL")

# Only worker branches count. The assembly branch (build/assembly-<slug>) and
# quick mode's build/quick-<slug> never match, so they never keep babysit alive.
WORKER_BRANCH_RE = re.compile(r"^build/(t\d+)-.+$")

# The supervisor's own files. They are never scope drift and never "uncommitted work".
NUDGE_FILE = "NUDGE.md"
NUDGE_TMP_FILE = ".NUDGE.md.tmp"
NUDGE_FILES = (NUDGE_FILE, NUDGE_TMP_FILE)

# gate-check.sh exempts the pipeline's control plane from the scope diff
# unconditionally, on top of config.json "scope_ignore". Babysit mirrors that so
# it never nudges a worker for a file the gate would accept.
CONTROL_PLANE_IGNORE = (".claude/**",)


class ManifestError(ValueError):
    """A task manifest is missing, unreadable, or does not match the schema."""


@dataclass(frozen=True)
class Manifest:
    """The fields of .claude/build/tasks/tNN.json that babysit uses."""

    task_id: str
    complexity: str
    owned_files: Tuple[str, ...] = ()
    shared_files: Tuple[str, ...] = ()
    requirements: Tuple[str, ...] = ()
    steps: Optional[Tuple[str, ...]] = None
    diff_base: Optional[str] = None
    branch: Optional[str] = None


@dataclass(frozen=True)
class Commit:
    sha: str
    timestamp: float
    message: str

    @property
    def subject(self):
        return self.message.split("\n", 1)[0].strip()


@dataclass
class WorkerSnapshot:
    """Everything the rules need to know about one worker worktree.

    ``commits`` is newest first, as ``git log`` prints it, and holds only this
    task's commits (diff base .. HEAD). ``committed_files`` are the files changed
    in that range; ``uncommitted_files`` are staged, unstaged, and untracked files.
    ``created_at`` is when the worktree was created (epoch seconds) or None if it
    is not known. ``existing_nudge`` is the current NUDGE.md text, if it is a
    regular file; ``nudge_issue`` says why an existing NUDGE.md was not read
    (a directory, FIFO, symlink, or a file too large).

    ``assignment_error`` is set when the assignment cannot be determined (no or
    invalid manifest, or a diff base that does not resolve); ``manifest`` is then
    None or unusable and the worker is reported as UNKNOWN_ASSIGNMENT.
    """

    branch: str
    task_id: str
    worktree: str
    manifest: Optional[Manifest] = None
    assignment_error: Optional[str] = None
    created_at: Optional[float] = None
    head: Optional[str] = None
    commits: List[Commit] = field(default_factory=list)
    committed_files: List[str] = field(default_factory=list)
    uncommitted_files: List[str] = field(default_factory=list)
    scope_ignore: Tuple[str, ...] = CONTROL_PLANE_IGNORE
    existing_nudge: Optional[str] = None
    nudge_issue: Optional[str] = None


def task_id_for_branch(branch):
    """Return ``tNN`` for a ``build/tNN-*`` branch, else None."""
    match = WORKER_BRANCH_RE.match(branch or "")
    return match.group(1) if match else None


def normalise_path(path):
    """Normalise a repository-relative path the way build-ctl lint-plan does."""
    norm = posixpath.normpath(path)
    return norm[2:] if norm.startswith("./") else norm


def _string_list(doc, key, required=False):
    value = doc.get(key)
    if value is None:
        if required:
            raise ManifestError("%s is required" % key)
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ManifestError("%s must be a list of non-empty strings" % key)
    return tuple(value)


def parse_manifest(doc, expected_task_id):
    """Validate a decoded tasks/tNN.json document and return a Manifest.

    Raises ManifestError with a one-line reason on any schema problem. Unknown
    keys (model, worktree, deferred_requirements, ...) are ignored, as in
    build-ctl lint-plan.
    """
    if not isinstance(doc, dict):
        raise ManifestError("manifest must be a JSON object")
    task_id = doc.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ManifestError("task_id must be a non-empty string")
    if task_id != expected_task_id:
        raise ManifestError("task_id is %r but the branch names %r" % (task_id, expected_task_id))
    complexity = doc.get("complexity")
    if complexity not in COMPLEXITIES:
        raise ManifestError("complexity must be one of %s, got %r" % ("/".join(COMPLEXITIES), complexity))
    steps = doc.get("steps")
    if steps is not None:
        steps = _string_list(doc, "steps")
    diff_base = doc.get("diff_base")
    if diff_base is not None and (not isinstance(diff_base, str) or not diff_base.strip()
                                  or diff_base.startswith("-")):
        raise ManifestError("diff_base must be null or a non-empty string that does not start with '-'")
    branch = doc.get("branch")
    if branch is not None and not isinstance(branch, str):
        raise ManifestError("branch must be a string")
    return Manifest(
        task_id=task_id,
        complexity=complexity,
        owned_files=tuple(normalise_path(p) for p in _string_list(doc, "owned_files")),
        shared_files=tuple(normalise_path(p) for p in _string_list(doc, "shared_files")),
        requirements=_string_list(doc, "requirements"),
        steps=steps,
        diff_base=diff_base,
        branch=branch,
    )


def glob_to_re(pattern):
    """Translate a scope_ignore glob the same way gate-check.sh does.

    ``**`` matches across directories, ``*`` and ``?`` stay within one path
    segment, and the pattern is anchored at both ends. A copy of the function in
    skills/build/scripts/gate-check.sh; test_rules.py checks that they agree.
    """
    i, n, out = 0, len(pattern), ["^"]
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                out.append(".*")
                i += 2
                if i < n and pattern[i] == "/":
                    i += 1
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    out.append("$")
    return re.compile("".join(out))


def matches_any(path, patterns):
    """True when any pattern matches the full path or its basename, as in gate-check.sh."""
    base = posixpath.basename(path)
    for pattern in patterns:
        regex = glob_to_re(pattern)
        if regex.match(path) or regex.match(base):
            return True
    return False
