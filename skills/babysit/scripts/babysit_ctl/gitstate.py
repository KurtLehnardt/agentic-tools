"""Thin git adapter: turns worktrees and task manifests into WorkerSnapshots.

This is the only module that runs git. It never changes git state: every
command is a read, and ``GIT_OPTIONAL_LOCKS=0`` stops ``git status`` from
refreshing a worker's index behind its back.
"""

import json
import os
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


class GitError(RuntimeError):
    pass


def git(cwd, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(["git", "-C", cwd] + list(args), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env)
    if proc.returncode != 0:
        raise GitError("git %s failed in %s: %s" % (" ".join(args), cwd,
                                                     proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout.decode("utf-8", "replace")


def repo_root(path):
    return git(path, "rev-parse", "--show-toplevel").strip()


def list_worktrees(repo):
    """Parse ``git worktree list --porcelain`` into dicts with path, head, branch."""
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

    A worktree whose directory no longer exists (removed during cleanup but not
    yet pruned) is skipped without error.
    """
    workers = []
    for entry in list_worktrees(repo):
        branch = entry.get("branch")
        task_id = task_id_for_branch(branch)
        if task_id and os.path.isdir(entry.get("path", "")):
            workers.append((branch, task_id, entry["path"]))
    return sorted(workers, key=lambda w: (int(w[1][1:]), w[0]))


def load_config(state_dir):
    """Return (base_ref, scope_ignore) from <state-dir>/config.json, if present."""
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
    if not isinstance(base_ref, str) or not base_ref:
        raise ValueError("%s: base_ref must be a non-empty string" % path)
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


def _resolves(worktree, ref):
    try:
        return git(worktree, "rev-parse", "--verify", "--quiet", ref + "^{commit}").strip()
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
    if not _resolves(worktree, base_ref):
        raise ManifestError("base_ref %r does not resolve (run git fetch)" % base_ref)
    return git(worktree, "merge-base", base_ref, "HEAD").strip()


def read_commits(worktree, base):
    out = git(worktree, "log", "-z", "--format=%H%x1f%ct%x1f%B", "%s..HEAD" % base)
    commits = []
    for record in out.split("\0"):
        record = record.strip("\n")
        if not record:
            continue
        sha, timestamp, message = record.split("\x1f", 2)
        commits.append(Commit(sha=sha, timestamp=float(timestamp), message=message.strip()))
    return commits


def read_committed_files(worktree, base):
    out = git(worktree, "diff", "--name-only", "-z", "--no-renames", base, "HEAD")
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


def created_at(worktree):
    """When the worktree was created: the mtime of its .git file, written by worktree add."""
    try:
        return os.stat(os.path.join(worktree, ".git")).st_mtime
    except OSError:
        return None


def read_nudge(worktree):
    try:
        with open(os.path.join(worktree, NUDGE_FILE), encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def snapshot_worker(state_dir, branch, task_id, worktree, base_ref, scope_ignore):
    """Collect one WorkerSnapshot. Assignment problems become assignment_error."""
    snap = WorkerSnapshot(branch=branch, task_id=task_id, worktree=worktree,
                          scope_ignore=scope_ignore, created_at=created_at(worktree),
                          existing_nudge=read_nudge(worktree))
    try:
        snap.manifest = load_manifest(state_dir, task_id)
        base = resolve_diff_base(worktree, snap.manifest, base_ref)
    except ManifestError as exc:
        snap.assignment_error = str(exc)
        return snap
    snap.head = git(worktree, "rev-parse", "HEAD").strip()
    snap.commits = read_commits(worktree, base)
    snap.committed_files = read_committed_files(worktree, base)
    snap.uncommitted_files = read_uncommitted_files(worktree)
    return snap
