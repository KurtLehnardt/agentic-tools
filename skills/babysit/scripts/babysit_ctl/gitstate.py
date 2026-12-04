"""Thin git adapter: turns worktrees and task manifests into WorkerSnapshots.

This is the only module that runs git. It never changes git state: every
command is a read, and ``GIT_OPTIONAL_LOCKS=0`` stops ``git status`` from
refreshing a worker's index behind its back. Variables that redirect git to
another repository (GIT_DIR and friends) are removed from the environment, and
revisions from manifests and config.json are passed after ``--end-of-options``.
"""

import json
import os
import stat
import subprocess

from babysit_ctl.snapshot import (
    CONTROL_PLANE_IGNORE,
    NUDGE_FILE,
    NUDGE_FILES,
    Commit,
    ManifestError,
    WorkerSnapshot,
    parse_manifest,
    task_id_for_branch,
)

DEFAULT_BASE_REF = "origin/main"
MAX_NUDGE_BYTES = 64 * 1024
MAX_GITFILE_BYTES = 4096
# Variables that would point git at a different repository, index, or object store.
GIT_REDIRECT_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")


class GitError(RuntimeError):
    pass


def git_env():
    env = {k: v for k, v in os.environ.items() if k not in GIT_REDIRECT_VARS}
    env.update(GIT_OPTIONAL_LOCKS="0", LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    return env


def git(cwd, *args):
    proc = subprocess.run(["git", "-C", cwd] + list(args), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=git_env())
    if proc.returncode != 0:
        raise GitError("git %s failed in %s: %s" % (" ".join(args), cwd,
                                                     proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout.decode("utf-8", "replace")


def repo_root(path):
    return git(path, "rev-parse", "--show-toplevel").strip()


def common_dir(repo):
    path = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return os.path.realpath(path)


def list_worktrees(repo):
    """Parse ``git worktree list --porcelain`` into dicts with path, head, branch.

    The first entry is always the main worktree.
    """
    entries, current = [], {}
    for line in git(repo, "worktree", "list", "--porcelain").splitlines() + [""]:
        if not line:
            if current:
                entries.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current["path"] = value
        elif key == "HEAD":
            current["head"] = value
        elif key == "branch":
            current["branch"] = value[len("refs/heads/"):] if value.startswith("refs/heads/") else value
    return entries


def discover_workers(repo):
    """Return [(branch, task_id, path)] for live build/tNN-* worktrees, by task id.

    The main worktree never counts, even on a build/tNN-* branch: workers always
    run in linked worktrees. A worktree whose directory no longer exists (removed
    during cleanup but not yet pruned) is skipped without error.
    """
    workers = []
    for entry in list_worktrees(repo)[1:]:
        branch = entry.get("branch")
        task_id = task_id_for_branch(branch)
        if task_id and os.path.isdir(entry.get("path", "")):
            workers.append((branch, task_id, entry["path"]))
    return sorted(workers, key=lambda w: (int(w[1][1:]), w[0]))


def load_config(state_dir):
    """Return (base_ref, scope_ignore) from <state-dir>/config.json, if present.

    scope_ignore always ends with the control-plane patterns gate-check.sh adds.
    """
    path = os.path.join(state_dir, "config.json")
    try:
        with open(path, encoding="utf-8-sig") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        return DEFAULT_BASE_REF, CONTROL_PLANE_IGNORE
    if not isinstance(config, dict):
        raise ValueError("%s must be a JSON object" % path)
    base_ref = config.get("base_ref", DEFAULT_BASE_REF)
    ignore = config.get("scope_ignore", [])
    if not isinstance(base_ref, str) or not base_ref or base_ref.startswith("-"):
        raise ValueError("%s: base_ref must be a non-empty string that does not start with '-'" % path)
    if not isinstance(ignore, list) or not all(isinstance(p, str) for p in ignore):
        raise ValueError("%s: scope_ignore must be a list of strings" % path)
    return base_ref, tuple(ignore) + CONTROL_PLANE_IGNORE


def load_manifest(state_dir, task_id):
    path = os.path.join(state_dir, "tasks", task_id + ".json")
    try:
        with open(path, encoding="utf-8-sig") as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        raise ManifestError("no task manifest at tasks/%s.json" % task_id)
    except (OSError, ValueError) as exc:
        raise ManifestError("cannot read tasks/%s.json: %s" % (task_id, exc))
    try:
        return parse_manifest(doc, task_id)
    except ManifestError as exc:
        raise ManifestError("tasks/%s.json: %s" % (task_id, exc))


def check_worktree_link(worktree, repo_common_dir):
    """Raise ManifestError unless <worktree>/.git is a gitfile into this repository.

    Babysit writes into worker worktrees, so it only acts on a directory whose
    .git is a regular file whose ``gitdir:`` points under this repository's
    <common dir>/worktrees/. Returns the .git file's mtime (the creation time).
    """
    gitfile = os.path.join(worktree, ".git")
    try:
        st = os.lstat(gitfile)
    except OSError as exc:
        raise ManifestError("cannot stat %s: %s" % (gitfile, exc.strerror))
    if not stat.S_ISREG(st.st_mode):
        raise ManifestError("%s is not a regular gitfile" % gitfile)
    fd = os.open(gitfile, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        text = handle.read(MAX_GITFILE_BYTES).decode("utf-8", "replace").strip()
    if not text.startswith("gitdir:"):
        raise ManifestError("%s has no gitdir line" % gitfile)
    target = text[len("gitdir:"):].strip()
    if not os.path.isabs(target):
        target = os.path.join(worktree, target)
    target = os.path.realpath(target)
    prefix = os.path.join(repo_common_dir, "worktrees") + os.sep
    if not target.startswith(prefix):
        raise ManifestError("gitdir in %s points outside this repository (%s)" % (gitfile, target))
    return st.st_mtime


def _resolves(worktree, ref):
    try:
        return git(worktree, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}").strip()
    except GitError:
        return None


def resolve_diff_base(worktree, manifest, base_ref):
    """The commit this task's work starts from, as gate-check.sh computes it.

    The manifest's diff_base wins (tasks branched from the assembly branch);
    otherwise the merge-base of base_ref and HEAD.
    """
    if manifest.diff_base:
        sha = _resolves(worktree, manifest.diff_base)
        if not sha:
            raise ManifestError("diff_base %r does not resolve" % manifest.diff_base)
        return sha
    base_sha = _resolves(worktree, base_ref)
    if not base_sha:
        raise ManifestError("base_ref %r does not resolve (run git fetch)" % base_ref)
    return git(worktree, "merge-base", base_sha, "HEAD").strip()


def read_commits(worktree, base):
    out = git(worktree, "log", "-z", "--format=%H%x1f%ct%x1f%B", "--end-of-options", "%s..HEAD" % base)
    commits = []
    for record in out.split("\0"):
        record = record.strip("\n")
        if not record:
            continue
        sha, timestamp, message = record.split("\x1f", 2)
        commits.append(Commit(sha=sha, timestamp=float(timestamp), message=message.strip()))
    return commits


def read_committed_files(worktree, base):
    out = git(worktree, "diff", "--name-only", "-z", "--no-renames", "--end-of-options", base, "HEAD")
    return sorted(f for f in out.split("\0") if f)


def read_uncommitted_files(worktree):
    out = git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
    files = []
    for record in out.split("\0"):
        if len(record) > 3:
            path = record[3:]
            if path not in NUDGE_FILES:
                files.append(path)
    return sorted(files)


def read_nudge(worktree):
    """Return (text, issue) for <worktree>/NUDGE.md.

    Only a regular file is read, without following symlinks or blocking on a
    FIFO, and at most 64 KB of it. Anything else returns (None, reason).
    """
    path = os.path.join(worktree, NUDGE_FILE)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(st.st_mode):
        return None, "NUDGE.md is not a regular file"
    if st.st_size > MAX_NUDGE_BYTES:
        return None, "NUDGE.md is larger than 64 KB"
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        return handle.read(MAX_NUDGE_BYTES).decode("utf-8", "replace"), None


def snapshot_worker(state_dir, branch, task_id, worktree, base_ref, scope_ignore, repo_common_dir):
    """Collect one WorkerSnapshot. Assignment problems become assignment_error.

    Raises GitError or OSError for failures the caller turns into an
    UNKNOWN_ASSIGNMENT outcome.
    """
    snap = WorkerSnapshot(branch=branch, task_id=task_id, worktree=worktree, scope_ignore=scope_ignore)
    try:
        snap.created_at = check_worktree_link(worktree, repo_common_dir)
        snap.manifest = load_manifest(state_dir, task_id)
        if snap.manifest.branch is not None and snap.manifest.branch != branch:
            raise ManifestError("tasks/%s.json names branch %r but the worktree is on %r"
                                % (task_id, snap.manifest.branch, branch))
        base = resolve_diff_base(worktree, snap.manifest, base_ref)
    except ManifestError as exc:
        snap.assignment_error = str(exc)
        return snap
    snap.existing_nudge, snap.nudge_issue = read_nudge(worktree)
    snap.head = git(worktree, "rev-parse", "HEAD").strip()
    snap.commits = read_commits(worktree, base)
    snap.committed_files = read_committed_files(worktree, base)
    snap.uncommitted_files = read_uncommitted_files(worktree)
    return snap
