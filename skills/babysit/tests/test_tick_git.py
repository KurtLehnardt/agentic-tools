"""End-to-end tests for `babysit tick` against temporary real git repositories.

Each test builds a throwaway repository with a main checkout, a build state dir
(.claude/build with config.json and tasks/tNN.json), and worker worktrees on
build/tNN-* branches, then runs the CLI in-process with a fixed --now.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, "..", "scripts"))
ENTRY = os.path.join(SCRIPTS, "babysit")
sys.path.insert(0, SCRIPTS)

from babysit_ctl import cli  # noqa: E402

T = 1_800_000_000  # 2027-01-15T08:00:00Z
MIN = 60

GIT_ENV = dict(
    os.environ,
    GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid",
    GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
)


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


class GitRepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="babysit-test-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        self.git(self.repo, "init", "-q", "-b", "main")
        self.write(self.repo, "README.md", "base\n")
        self.commit(self.repo, "chore: base", T - 120 * MIN)
        with open(os.path.join(self.repo, ".git", "info", "exclude"), "a") as handle:
            handle.write(".claude/\n")
        self.state = os.path.join(self.repo, ".claude", "build")
        os.makedirs(os.path.join(self.state, "tasks"))
        self.dump(os.path.join(self.state, "config.json"), {"base_ref": "main", "scope_ignore": ["*.lock"]})

    # -- helpers -------------------------------------------------------------
    def git(self, cwd, *args, env=None):
        proc = subprocess.run(["git", "-C", cwd] + list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env or GIT_ENV)
        if proc.returncode != 0:
            raise AssertionError("git %s: %s" % (" ".join(args), proc.stderr.decode()))
        return proc.stdout.decode()

    def write(self, root, rel, text):
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)

    def dump(self, path, doc):
        with open(path, "w") as handle:
            json.dump(doc, handle)

    def commit(self, cwd, message, when):
        env = dict(GIT_ENV, GIT_AUTHOR_DATE="@%d +0000" % when, GIT_COMMITTER_DATE="@%d +0000" % when)
        self.git(cwd, "add", "-A", env=env)
        self.git(cwd, "commit", "-q", "--allow-empty", "-m", message, env=env)

    def worktree(self, name, base="main", created=T - 30 * MIN):
        path = os.path.join(self.repo, ".claude", "worktrees", name)
        self.git(self.repo, "worktree", "add", "-q", "-b", "build/" + name, path, base)
        os.utime(os.path.join(path, ".git"), (created, created))
        return path

    def manifest(self, task_id, **fields):
        doc = {"task_id": task_id, "complexity": "M", "owned_files": [], "shared_files": [],
               "requirements": ["R-001"], "depends_on": [], "diff_base": None}
        doc.update(fields)
        self.dump(os.path.join(self.state, "tasks", task_id + ".json"), doc)

    def tick(self, now, *extra):
        code, out, err = run_cli("tick", "--state-dir", self.state, "--json", "--now", str(now), *extra)
        return code, (json.loads(out) if out else None), err

    def worker(self, result, task_id):
        (w,) = [w for w in result["workers"] if w["task_id"] == task_id]
        return w

    def read(self, path):
        with open(path) as handle:
            return handle.read()


class StalledIdempotenceTest(GitRepoCase):
    def test_stalled_nudge_is_written_once_and_the_tick_persists(self):
        wt = self.worktree("t01-schema")
        self.manifest("t01", complexity="L", owned_files=["src/schema.sql"], steps=["schema", "indexes"])
        self.write(wt, "src/schema.sql", "create table t();\n")
        self.commit(wt, "feat(t01): [R-001] step 1 - schema", T - 12 * MIN)
        head = self.git(wt, "rev-parse", "HEAD")

        code, result, err = self.tick(T)
        self.assertEqual(code, 0, err)
        self.assertEqual(result["schema"], "babysit/tick/v1")
        self.assertEqual(result["tick"], 1)
        w = self.worker(result, "t01")
        self.assertEqual((w["status"], w["problems"], w["nudge"]["action"]), ("flagged", ["BS-STALLED"], "write"))
        self.assertEqual((w["steps_completed"], w["steps_total"], w["commits"]), (1, 2, 1))
        (det,) = result["detections"]
        self.assertEqual((det["id"], det["key"], det["llm_required"]),
                         ("BS-STALLED", "BS-STALLED:build/t01-schema", False))
        self.assertEqual(result["llm_required"], [])
        nudge_path = os.path.join(wt, "NUDGE.md")
        first = self.read(nudge_path)
        self.assertIn("## Status: STALLED", first)
        self.assertIn("Your next step is: step 2: indexes", first)
        self.assertFalse(os.path.exists(os.path.join(wt, ".NUDGE.md.tmp")))
        os.utime(nudge_path, (1000, 1000))

        # Same worker state five minutes later: identical nudge, file untouched.
        code, out, err = run_cli("tick", "--state-dir", self.state, "--now", str(T + 5 * MIN))
        self.assertEqual(code, 0, err)
        self.assertIn("Tick 2/24 (max 2h)", out)
        self.assertIn("NUDGES UNCHANGED: 1", out)
        self.assertEqual(self.read(nudge_path), first)
        self.assertEqual(os.stat(nudge_path).st_mtime, 1000)

        code, result, _ = self.tick(T + 10 * MIN)
        self.assertEqual(result["tick"], 3)
        self.assertEqual(self.worker(result, "t01")["nudge"]["action"], "unchanged")
        with open(os.path.join(self.state, "babysit.json")) as handle:
            self.assertEqual(json.load(handle)["tick"], 3)

        # Read-only: HEAD unchanged, and NUDGE.md is the only new file in the worktree.
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(wt, "status", "--porcelain"), "?? NUDGE.md\n")


class ScopeDriftRecoveryTest(GitRepoCase):
    def test_drift_is_nudged_then_the_stale_nudge_is_removed(self):
        wt = self.worktree("t02-api")
        self.manifest("t02", owned_files=["src/api.ts"], shared_files=["src/index.ts"], steps=["a", "b"])
        self.write(wt, "src/api.ts", "x\n")
        self.write(wt, "src/index.ts", "// build:t02 start\n")
        self.write(wt, "yarn.lock", "lock\n")
        self.commit(wt, "feat(t02): step 1", T - 2 * MIN)
        self.write(wt, "src/auth/login.ts", "oops\n")

        code, result, err = self.tick(T)
        self.assertEqual(code, 0, err)
        w = self.worker(result, "t02")
        self.assertEqual(w["problems"], ["BS-SCOPE-DRIFT"])
        self.assertTrue(w["uncommitted"])
        self.assertEqual(result["detections"][0]["data"], {"files": ["src/auth/login.ts"]})
        self.assertIn("  - src/auth/login.ts\n", self.read(os.path.join(wt, "NUDGE.md")))

        os.remove(os.path.join(wt, "src", "auth", "login.ts"))
        self.write(wt, "src/api.ts", "y\n")
        self.commit(wt, "feat(t02): step 2", T + 4 * MIN)
        code, out, err = run_cli("tick", "--state-dir", self.state, "--now", str(T + 5 * MIN))
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(os.path.join(wt, "NUDGE.md")))
        self.assertIn("STALE NUDGES REMOVED: 1", out)
        self.assertIn(".claude/worktrees/t02-api/NUDGE.md (worker recovered)", out)
        self.assertIn("2/2 steps", out)
        self.assertIn("COMPLETE", out)

    def test_overwrite_logs_the_previous_problem_type(self):
        wt = self.worktree("t05-payments")
        self.manifest("t05", owned_files=["src/payments/charge.ts"])
        self.write(wt, "src/payments/charge.ts", "x\n")
        self.commit(wt, "feat(t05): step 1", T - 12 * MIN)
        code, result, _ = self.tick(T)
        self.assertEqual(self.worker(result, "t05")["nudge"]["status"], "STALLED")
        self.write(wt, "src/auth/login.ts", "oops\n")
        code, result, _ = self.tick(T + 5 * MIN)
        nudge = self.worker(result, "t05")["nudge"]
        self.assertEqual((nudge["action"], nudge["previous_status"], nudge["status"]),
                         ("overwrite", "STALLED", "SCOPE DRIFT"))
        self.assertEqual(nudge["log"], "Overwrote previous STALLED nudge with SCOPE DRIFT nudge for t05")


class LlmOutcomeTest(GitRepoCase):
    def test_unknown_assignment_needs_the_model_and_gets_no_nudge(self):
        wt = self.worktree("t03-triggers")
        self.worktree("assembly-demo")
        self.worktree("quick-demo")
        code, result, err = self.tick(T)
        self.assertEqual(code, 1, err)
        self.assertEqual([w["branch"] for w in result["workers"]], ["build/t03-triggers"])
        (det,) = result["llm_required"]
        self.assertEqual(det["id"], "BS-UNKNOWN-ASSIGNMENT")
        self.assertIn("no task manifest at tasks/t03.json", det["message"])
        self.assertFalse(os.path.exists(os.path.join(wt, "NUDGE.md")))

    def test_blocked_commit_needs_the_model(self):
        wt = self.worktree("t04-db")
        self.manifest("t04", owned_files=["src/db.ts"])
        self.write(wt, "src/db.ts", "x\n")
        self.commit(wt, 'wip(t04): step 1\n\nBLOCKED: "need access to src/schema.ts for the migration"', T - MIN)
        code, result, err = self.tick(T)
        self.assertEqual(code, 1, err)
        (det,) = result["llm_required"]
        self.assertEqual((det["id"], det["data"]["reason"]),
                         ("BS-BLOCKED", "need access to src/schema.ts for the migration"))
        self.assertIn("You reported a blocker", self.read(os.path.join(wt, "NUDGE.md")))
        self.assertEqual(result["summary"]["blockers"], 1)

    def test_unresolvable_diff_base_is_an_unknown_assignment(self):
        self.worktree("t06-x")
        self.manifest("t06", diff_base="0" * 40)
        code, result, _ = self.tick(T)
        self.assertEqual(code, 1)
        self.assertIn("does not resolve", result["llm_required"][0]["message"])


class NoProgressTest(GitRepoCase):
    def test_worktree_age_comes_from_its_git_file(self):
        wt = self.worktree("t07-x", created=T - 25 * MIN)
        self.manifest("t07", complexity="L")
        code, result, _ = self.tick(T)
        self.assertEqual(code, 0)
        self.assertEqual(self.worker(result, "t07")["problems"], ["BS-NO-PROGRESS"])
        self.assertIn("This worktree has been active for 25m with no commits.", self.read(os.path.join(wt, "NUDGE.md")))


class DiffBaseTest(GitRepoCase):
    def test_tasks_branched_from_assembly_use_the_manifest_diff_base(self):
        asm = self.worktree("assembly-demo")
        self.write(asm, "src/dep.ts", "dep\n")
        self.commit(asm, "feat(t01): merged dependency", T - 20 * MIN)
        base_sha = self.git(asm, "rev-parse", "HEAD").strip()
        wt = self.worktree("t08-consumer", base="build/assembly-demo")
        self.write(wt, "src/consumer.ts", "x\n")
        self.commit(wt, "feat(t08): step 1", T - MIN)

        self.manifest("t08", owned_files=["src/consumer.ts"], diff_base=base_sha, depends_on=["t01"])
        code, result, _ = self.tick(T)
        w = self.worker(result, "t08")
        self.assertEqual((w["problems"], w["commits"]), ([], 1))

        # Without diff_base the dependency's commit and file would count as this task's.
        self.manifest("t08", owned_files=["src/consumer.ts"], diff_base=None)
        code, result, _ = self.tick(T)
        w = self.worker(result, "t08")
        self.assertEqual((w["problems"], w["commits"]), (["BS-SCOPE-DRIFT"], 2))


class AutoStopTest(GitRepoCase):
    def test_zero_workers_auto_stops(self):
        self.worktree("assembly-demo")
        code, result, _ = self.tick(T)
        self.assertEqual(code, 3)
        self.assertEqual(result["auto_stop"]["reason"], "no_workers")
        code, out, _ = run_cli("tick", "--state-dir", self.state, "--now", str(T))
        self.assertEqual(code, 3)
        self.assertIn("No active workers. Babysit exiting.", out)

    def test_removed_worktree_directory_is_skipped(self):
        wt = self.worktree("t09-x")
        self.manifest("t09")
        shutil.rmtree(wt)
        code, result, err = self.tick(T)
        self.assertEqual((code, result["workers"]), (3, []), err)

    def test_tick_24_is_final_and_still_reports_and_nudges(self):
        wt = self.worktree("t10-x")
        self.manifest("t10", owned_files=["a.ts"])
        self.write(wt, "a.ts", "x\n")
        self.commit(wt, "feat(t10): step 1", T - 12 * MIN)
        self.dump(os.path.join(self.state, "babysit.json"),
                  {"schema": "babysit/state/v1", "session_started_at": T - 115 * MIN, "tick": 23,
                   "last_tick_at": T - 5 * MIN})
        code, out, err = run_cli("tick", "--state-dir", self.state, "--now", str(T))
        self.assertEqual(code, 3, err)
        self.assertIn("Tick 24/24", out)
        self.assertIn("Babysit auto-stopped after 2 hours.", out)
        self.assertIn("t10-x", out)
        self.assertIn("NUDGES WRITTEN: 1", out)
        self.assertTrue(os.path.exists(os.path.join(wt, "NUDGE.md")))

        code, result, _ = self.tick(T + 5 * MIN)
        self.assertEqual((code, result["tick"], result["auto_stop"]["reason"]), (3, 25, "hard_limit"))

        code, result, _ = self.tick(T + 10 * MIN, "--reset")
        self.assertEqual((code, result["tick"], result["auto_stop"]), (0, 1, None))

    def test_two_hours_elapsed_stops_before_tick_24(self):
        self.worktree("t11-x")
        self.manifest("t11")
        self.tick(T)
        code, result, _ = self.tick(T + 120 * MIN)
        self.assertEqual((code, result["tick"], result["auto_stop"]["reason"]), (3, 2, "hard_limit"))


class BadInputTest(GitRepoCase):
    def test_missing_state_dir(self):
        code, out, err = run_cli("tick", "--state-dir", os.path.join(self.tmp, "nope"), "--json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("does not exist", err)

    def test_state_dir_outside_a_repository(self):
        outside = os.path.join(self.tmp, "plain")
        os.makedirs(outside)
        code, out, err = run_cli("tick", "--state-dir", outside, "--json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("git repository", err)

    def test_corrupt_state_file_is_not_overwritten(self):
        path = os.path.join(self.state, "babysit.json")
        with open(path, "w") as handle:
            handle.write("{oops")
        code, out, err = run_cli("tick", "--state-dir", self.state, "--json", "--now", str(T))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--reset", err)
        self.assertEqual(self.read(path), "{oops")
        code, result, _ = self.tick(T, "--reset")
        self.assertEqual(result["tick"], 1)

    def test_bad_config(self):
        self.dump(os.path.join(self.state, "config.json"), {"base_ref": "main", "scope_ignore": "*.lock"})
        code, out, err = run_cli("tick", "--state-dir", self.state, "--json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("scope_ignore", err)

    def test_bad_arguments(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.check_bad_arguments()

    def check_bad_arguments(self):
        self.assertEqual(run_cli("tick", "--state-dir", self.state, "--now", "yesterday")[0], 2)
        self.assertEqual(run_cli("tick", "--state-dir", self.state, "--now", "2027-01-15T08:00:00")[0], 2)
        self.assertEqual(run_cli("tick")[0], 2)
        self.assertEqual(run_cli()[0], 2)

    def test_iso_now_is_accepted(self):
        self.worktree("t12-x")
        self.manifest("t12")
        code, result, _ = self.tick("2027-01-15T08:00:00Z")
        self.assertEqual((code, result["now"]), (0, "2027-01-15T08:00:00Z"))


class EntryPointTest(GitRepoCase):
    def test_entry_script_runs_and_leaves_no_bytecode(self):
        self.worktree("t13-x")
        self.manifest("t13")
        proc = subprocess.run([sys.executable, ENTRY, "tick", "--state-dir", self.state, "--json",
                               "--now", str(T)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["workers"][0]["task_id"], "t13")
        for root, dirs, _ in os.walk(SCRIPTS):
            self.assertNotIn("__pycache__", dirs, root)


if __name__ == "__main__":
    unittest.main()
