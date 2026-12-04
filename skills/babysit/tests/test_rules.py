"""Unit tests for the babysit detection rules, on hand-built snapshots (no git).

Run from the repository root with only the standard library:

    python3 -m unittest discover -s skills/babysit/tests -v
"""

import os
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..", "scripts")))

from babysit_ctl import rules  # noqa: E402
from babysit_ctl.snapshot import (  # noqa: E402
    Commit, Manifest, ManifestError, WorkerSnapshot, glob_to_re, matches_any, normalise_path,
    parse_manifest, task_id_for_branch,
)

NOW = 1_800_000_000.0
MIN = 60.0


def manifest(task_id="t01", complexity="S", owned=("src/a.ts",), shared=(), steps=None, **extra):
    return Manifest(task_id=task_id, complexity=complexity, owned_files=tuple(owned),
                    shared_files=tuple(shared), steps=tuple(steps) if steps is not None else None, **extra)


def snap(commits=(), created_min=30, committed=(), uncommitted=(), task_id="t01", **mkw):
    """commits: (minutes_ago, message) pairs, newest first."""
    return WorkerSnapshot(
        branch="build/%s-x" % task_id,
        task_id=task_id,
        worktree="/repo/.claude/worktrees/%s-x" % task_id,
        manifest=manifest(task_id=task_id, **mkw),
        created_at=None if created_min is None else NOW - created_min * MIN,
        head="h%d" % len(commits),
        commits=[Commit(sha="c%d" % i, timestamp=NOW - ago * MIN, message=msg)
                 for i, (ago, msg) in enumerate(commits)],
        committed_files=list(committed),
        uncommitted_files=list(uncommitted),
    )


def rule_ids(snapshot, now=NOW):
    return [d.rule_id for d in rules.assess(snapshot, now).detections]


class StalledTest(unittest.TestCase):
    def test_idle_twelve_minutes_with_no_uncommitted_work_is_stalled(self):
        # Eval detect-stalled-no-progress-skip-healthy, t01: Medium, 12 mins idle, 3 commits.
        s = snap([(12, "feat(t01): step 3"), (20, "feat(t01): step 2"), (25, "feat(t01): step 1")],
                 complexity="M")
        a = rules.assess(s, NOW)
        self.assertEqual([d.rule_id for d in a.detections], ["BS-STALLED"])
        self.assertEqual(a.status, "flagged")
        self.assertEqual(a.detections[0].metrics["idle_minutes"], 12.0)

    def test_recent_commit_is_not_stalled(self):
        # Eval t02: 8 mins since last commit, 5 commits, Small task, files in scope.
        s = snap([(8, "feat(t01): step 5"), (9, "feat(t01): step 4"), (12, "feat(t01): step 3"),
                  (15, "feat(t01): step 2"), (18, "feat(t01): step 1")], committed=["src/a.ts"])
        a = rules.assess(s, NOW)
        self.assertEqual(a.detections, [])
        self.assertEqual(a.status, "healthy")

    def test_uncommitted_work_is_not_stalled(self):
        s = snap([(30, "feat(t01): step 1")], uncommitted=["src/a.ts"], complexity="XL")
        self.assertNotIn("BS-STALLED", rule_ids(s))

    def test_boundary_is_exclusive(self):
        s = snap([(10, "feat(t01): step 1")], complexity="L")
        self.assertNotIn("BS-STALLED", rule_ids(s))
        self.assertIn("BS-STALLED", rule_ids(s, now=NOW + 1))

    def test_zero_commits_is_never_stalled(self):
        self.assertNotIn("BS-STALLED", rule_ids(snap([], created_min=25)))

    def test_nudge_file_alone_is_not_uncommitted_work(self):
        s = snap([(15, "feat(t01): step 1")], uncommitted=["NUDGE.md", ".NUDGE.md.tmp"], complexity="L")
        self.assertIn("BS-STALLED", rule_ids(s))


class SlowTest(unittest.TestCase):
    def slow(self, complexity, minutes_since_first, steps_done):
        commits = [(1, "feat(t01): step %d" % n) for n in range(steps_done, 0, -1)]
        if commits:
            commits[-1] = (minutes_since_first, commits[-1][1])
        else:
            commits = [(minutes_since_first, "wip(t01): scaffolding")]
        return "BS-SLOW" in rule_ids(snap(commits, complexity=complexity, uncommitted=["src/a.ts"]))

    def test_thresholds_per_tier_including_xl(self):
        self.assertEqual(rules.SLOW_MINUTES, {"S": 10, "M": 20, "L": 30, "XL": 40})
        for tier, limit in rules.SLOW_MINUTES.items():
            with self.subTest(tier=tier):
                self.assertFalse(self.slow(tier, limit, 1), "pace equal to the threshold is not SLOW")
                self.assertTrue(self.slow(tier, limit + 1, 1))
                self.assertFalse(self.slow(tier, 2 * limit, 2))
                self.assertTrue(self.slow(tier, 2 * limit + 1, 2))

    def test_xl_task_is_not_slow_at_the_l_threshold(self):
        self.assertTrue(self.slow("L", 35, 1))
        self.assertFalse(self.slow("XL", 35, 1))
        self.assertTrue(self.slow("XL", 41, 1))

    def test_no_step_tags_means_no_pace_and_a_note(self):
        # N6: commits exist but none carries a step tag: no guess, a note instead.
        self.assertFalse(self.slow("S", 500, 0))
        commits = [(m, "fix(t01): retry the migration") for m in (1, 2, 3, 4)]
        a = rules.assess(snap(commits, uncommitted=["src/a.ts"]), NOW)
        self.assertEqual(a.detections, [])
        self.assertEqual(a.notes, [rules.NOTE_TAGS_MISSING])

    def test_no_commits_is_never_slow(self):
        self.assertNotIn("BS-SLOW", rule_ids(snap([], created_min=500)))

    def test_detection_data(self):
        s = snap([(1, "feat(t01): step 2"), (50, "feat(t01): step 1")], complexity="M",
                 uncommitted=["src/a.ts"])
        (d,) = [d for d in rules.assess(s, NOW).detections if d.rule_id == "BS-SLOW"]
        self.assertEqual(d.data, {"complexity": "M", "threshold_minutes": 20, "steps_completed": [1, 2]})
        self.assertEqual(d.metrics, {"elapsed_minutes": 50.0, "pace_minutes_per_step": 25.0})


class ScopeDriftTest(unittest.TestCase):
    def test_committed_file_outside_scope(self):
        # Eval scope-drift-repeated-failure-overwrite-nudge, t05.
        s = snap([(1, "feat(t05): step 1")], task_id="t05", owned=["src/payments/charge.ts"],
                 committed=["src/payments/charge.ts", "src/auth/login.ts"])
        a = rules.assess(s, NOW)
        self.assertEqual([d.rule_id for d in a.detections], ["BS-SCOPE-DRIFT"])
        self.assertEqual(a.detections[0].data, {"files": ["src/auth/login.ts"]})
        self.assertEqual(a.out_of_scope, ["src/auth/login.ts"])

    def test_uncommitted_and_untracked_files_count(self):
        s = snap([(1, "feat(t01): step 1")], uncommitted=["src/b.ts", "notes.txt"])
        self.assertEqual(rules.assess(s, NOW).out_of_scope, ["notes.txt", "src/b.ts"])

    def test_shared_files_are_in_scope(self):
        s = snap([(1, "feat(t01): step 1")], shared=["src/index.ts"], committed=["src/a.ts", "src/index.ts"])
        self.assertEqual(rule_ids(s), [])

    def test_scope_ignore_and_control_plane_and_nudge_files(self):
        s = snap([(1, "feat(t01): step 1")], committed=["package-lock.json", "dist/x/y.js", ".claude/build/t.json"],
                 uncommitted=["NUDGE.md", ".NUDGE.md.tmp"])
        s.scope_ignore = ("*.json", "dist/**", ".claude/**")
        self.assertEqual(rule_ids(s), [])

    def test_scope_ignore_matches_the_basename_too(self):
        # gate-check.sh matches scope_ignore on the full path OR the basename.
        s = snap([(1, "feat(t01): step 1")], committed=["packages/a/yarn.lock", "src/__snapshots__/x.snap"])
        s.scope_ignore = ("*.lock", "*.snap")
        self.assertEqual(rule_ids(s), [])

    def test_exact_match_only(self):
        # gate-check.sh matches owned files by exact string, so babysit does too.
        s = snap([(1, "feat(t01): step 1")], owned=["src/payments/*"], committed=["src/payments/a.ts"])
        self.assertEqual(rule_ids(s), ["BS-SCOPE-DRIFT"])


class RepeatedFailureTest(unittest.TestCase):
    def test_five_commits_on_the_same_step(self):
        # Eval t06: 5 commits all named 'fix(t06): step 2'.
        commits = [(m, "fix(t06): step 2") for m in (1, 2, 3, 4, 5)] + [(6, "feat(t06): step 1")]
        a = rules.assess(snap(commits, task_id="t06", owned=["src/email.ts"]), NOW)
        self.assertEqual([d.rule_id for d in a.detections], ["BS-REPEATED-FAILURE"])
        self.assertEqual(a.detections[0].data["step"], 2)
        self.assertEqual(a.detections[0].data["commits"], 5)

    def test_three_commits_with_two_fixes_is_the_threshold(self):
        two = [(1, "fix(t01): step 2"), (2, "feat(t01): step 2")]
        self.assertNotIn("BS-REPEATED-FAILURE", rule_ids(snap(two)))
        three = [(1, "fix(t01): step 2")] + two
        self.assertIn("BS-REPEATED-FAILURE", rule_ids(snap(three)))

    def test_a_step_with_its_test_and_one_fix_is_not_a_failure(self):
        self.assertNotIn("BS-REPEATED-FAILURE", rule_ids(snap([(1, "fix(t01): step 2"), (2, "test(t01): step 2")])))
        commits = [(1, "fix(t01): step 2"), (2, "test(t01): step 2"), (3, "feat(t01): step 2")]
        self.assertNotIn("BS-REPEATED-FAILURE", rule_ids(snap(commits)))

    def test_not_flagged_once_every_step_is_committed(self):
        commits = [(m, "fix(t01): step 2") for m in (1, 2, 3)] + [(4, "feat(t01): step 1")]
        a = rules.assess(snap(commits, steps=["a", "b"]), NOW)
        self.assertEqual((a.status, a.detections), ("complete", []))

    def test_moving_on_clears_it(self):
        commits = [(1, "feat(t01): step 3")] + [(m, "fix(t01): step 2") for m in (2, 3, 4)]
        self.assertNotIn("BS-REPEATED-FAILURE", rule_ids(snap(commits)))

    def test_other_tasks_and_untagged_commits_do_not_count(self):
        commits = [(1, "fix(t02): step 2"), (2, "fix(t02): step 2"), (3, "fix: step 2"), (4, "feat(t01): step 2")]
        self.assertNotIn("BS-REPEATED-FAILURE", rule_ids(snap(commits)))


class NoProgressTest(unittest.TestCase):
    def test_old_worktree_without_commits(self):
        # Eval t03: Large task, no commits yet, started 25 mins ago.
        a = rules.assess(snap([], created_min=25, complexity="L"), NOW)
        self.assertEqual([d.rule_id for d in a.detections], ["BS-NO-PROGRESS"])
        self.assertEqual(a.detections[0].metrics, {"age_minutes": 25.0})

    def test_threshold_is_inclusive(self):
        self.assertEqual(rule_ids(snap([], created_min=10)), ["BS-NO-PROGRESS"])
        self.assertEqual(rule_ids(snap([], created_min=9.9)), [])

    def test_uncommitted_work_does_not_excuse_zero_commits(self):
        self.assertEqual(rule_ids(snap([], created_min=15, uncommitted=["src/a.ts"])), ["BS-NO-PROGRESS"])

    def test_unknown_creation_time(self):
        self.assertEqual(rule_ids(snap([], created_min=None)), [])


class BlockedTest(unittest.TestCase):
    def test_last_commit_reports_blocker(self):
        s = snap([(1, 'wip(t01): step 2\n\nBLOCKED: "need access to src/db.ts for the schema"')])
        (d,) = rules.assess(s, NOW).detections
        self.assertEqual(d.rule_id, "BS-BLOCKED")
        self.assertTrue(d.llm_required)
        self.assertEqual(d.data["reason"], "need access to src/db.ts for the schema")

    def test_only_the_last_commit_counts(self):
        s = snap([(1, "feat(t01): step 2"), (2, "wip(t01): step 1 BLOCKED: x")])
        self.assertNotIn("BS-BLOCKED", rule_ids(s))

    def test_blocked_must_start_a_line(self):
        self.assertIsNone(rules.blocked_reason("fix(t01): handle the BLOCKED: state in the queue"))
        self.assertEqual(rules.blocked_reason("wip(t01): step 2\n\n  BLOCKED: need db"), "need db")
        self.assertEqual(rules.blocked_reason("BLOCKED: turn budget exhausted"), "turn budget exhausted")

    def test_empty_reason(self):
        self.assertEqual(rules.blocked_reason("BLOCKED:"), "(no reason given)")
        self.assertIsNone(rules.blocked_reason("blocked: lowercase is not the marker"))


class UnknownAssignmentTest(unittest.TestCase):
    def test_missing_manifest(self):
        s = WorkerSnapshot(branch="build/t09-x", task_id="t09", worktree="/w",
                           assignment_error="no task manifest at tasks/t09.json")
        a = rules.assess(s, NOW)
        self.assertEqual(a.status, "unknown_assignment")
        (d,) = a.detections
        self.assertEqual((d.rule_id, d.problem, d.llm_required), ("BS-UNKNOWN-ASSIGNMENT", "UNKNOWN_ASSIGNMENT", True))
        self.assertIn("Cannot determine task assignment for worktree /w", d.message)


class CompleteTest(unittest.TestCase):
    def test_all_steps_committed_suppresses_pace_rules(self):
        # Eval delete-stale-nudge-recovered-worker, t01: 4/4 steps, last commit 11 minutes ago.
        commits = [(11, "feat(t01): step 4"), (12, "feat(t01): step 3"), (40, "feat(t01): step 2"),
                   (60, "feat(t01): step 1")]
        a = rules.assess(snap(commits, steps=["a", "b", "c", "d"]), NOW)
        self.assertEqual(a.status, "complete")
        self.assertEqual(a.detections, [])
        self.assertEqual((a.steps_completed, a.steps_total, a.remaining_steps), ([1, 2, 3, 4], 4, []))

    def test_complete_worker_is_still_checked_for_scope(self):
        a = rules.assess(snap([(11, "feat(t01): step 1")], steps=["a"], committed=["x.ts"]), NOW)
        self.assertEqual([d.rule_id for d in a.detections], ["BS-SCOPE-DRIFT"])

    def test_healthy_partial_progress(self):
        # Eval t02-rate-limiter: 2/3 steps, last commit 7 mins ago, Small task.
        a = rules.assess(snap([(7, "feat(t01): step 2"), (15, "feat(t01): step 1")], steps=["a", "b", "c"]), NOW)
        self.assertEqual((a.status, a.next_step, a.remaining_steps), ("healthy", 3, [3]))

    def test_no_next_step_without_a_step_list(self):
        a = rules.assess(snap([(1, "feat(t01): step 3"), (2, "feat(t01): step 1")]), NOW)
        self.assertEqual((a.steps_total, a.remaining_steps, a.next_step), (None, None, None))

    def test_complete_needs_every_step_covered_not_a_count(self):
        commits = [(1, "feat(t01): step 7"), (2, "feat(t01): step 2"), (3, "feat(t01): step 1")]
        a = rules.assess(snap(commits, steps=["a", "b", "c"]), NOW)
        self.assertEqual(a.status, "healthy")
        self.assertEqual((a.steps_total, a.next_step, a.remaining_steps), (None, None, None))
        self.assertEqual(a.notes, ["step numbers outside 1..3 in commits"])
        a = rules.assess(snap([(1, "feat(t01): step 1"), (2, "feat(t01): step 1")], steps=["a", "b"]), NOW)
        self.assertEqual((a.status, a.remaining_steps), ("healthy", [2]))


class StepParsingTest(unittest.TestCase):
    def test_variants(self):
        cases = {
            "feat(t03): step 2": 2,
            "feat(t03): [R-001] step 2 - token expiry": 2,
            "fix(T03)!: [R-001] [R-004] Step 12 retry": 12,
            "test(t03): step 1": 1,
            "feat(t04): step 2": None,
            "feat(t03): steps 2": None,
            "feat: step 2": None,
            "feat(t03): add step 2": None,
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(rules.step_of(message, "t03"), expected)


class ManifestTest(unittest.TestCase):
    GOOD = {"task_id": "t03", "branch": "build/t03-token", "worktree": ".claude/worktrees/t03-token",
            "complexity": "XL", "model": "opus", "requirements": ["R-001"],
            "deferred_requirements": ["R-002"], "owned_files": ["./src//a.ts"],
            "shared_files": ["src/index.ts"], "depends_on": ["t01"], "diff_base": None}

    def test_valid_manifest_in_the_build_schema(self):
        m = parse_manifest(dict(self.GOOD), "t03")
        self.assertEqual((m.task_id, m.complexity, m.owned_files, m.shared_files, m.steps, m.diff_base),
                         ("t03", "XL", ("src/a.ts",), ("src/index.ts",), None, None))

    def test_optional_steps(self):
        m = parse_manifest(dict(self.GOOD, steps=["one", "two"]), "t03")
        self.assertEqual(m.steps, ("one", "two"))

    def test_bad_manifests(self):
        bad = [
            ([], "JSON object"),
            ({k: v for k, v in self.GOOD.items() if k != "task_id"}, "task_id"),
            (dict(self.GOOD, task_id="t04"), "branch names"),
            (dict(self.GOOD, complexity="XXL"), "complexity"),
            ({k: v for k, v in self.GOOD.items() if k != "complexity"}, "complexity"),
            (dict(self.GOOD, owned_files="src/a.ts"), "owned_files"),
            (dict(self.GOOD, shared_files=[""]), "shared_files"),
            (dict(self.GOOD, steps="one"), "steps"),
            (dict(self.GOOD, diff_base=""), "diff_base"),
            (dict(self.GOOD, diff_base=5), "diff_base"),
            (dict(self.GOOD, diff_base="--output=/tmp/x"), "diff_base"),
            (dict(self.GOOD, branch=1), "branch"),
        ]
        for doc, needle in bad:
            with self.subTest(needle=needle):
                with self.assertRaises(ManifestError) as ctx:
                    parse_manifest(doc, "t03")
                self.assertIn(needle, str(ctx.exception))


GATE_CHECK = os.path.normpath(os.path.join(HERE, "..", "..", "build", "scripts", "gate-check.sh"))


def gate_check_matcher():
    """Load glob_to_re and match_any from the Python embedded in gate-check.sh."""
    with open(GATE_CHECK, encoding="utf-8") as handle:
        text = handle.read()
    start = text.index("def glob_to_re(")
    end = text.index("# ---- 1 & 2")
    namespace = {}
    exec("import os, re\n" + text[start:end], namespace)  # noqa: S102 - the repository's own script
    return namespace["match_any"]


class GateCheckParityTest(unittest.TestCase):
    PATHS = ("yarn.lock", "packages/a/yarn.lock", "src/__snapshots__/a.test.ts.snap", "README.md",
             "docs/guide/intro.md", "dist/a/b.js", "src/dist/x.js", ".claude/build/config.json",
             "src/a.ts", "a/b/c/d.py", "Makefile")
    PATTERNS = ("*.lock", "*.snap", "*.md", "dist/**", "**/dist/**", ".claude/**", "src/*.ts",
                "a/**/d.py", "?akefile", "**", "docs/*.md")

    def test_scope_ignore_matching_agrees_with_gate_check(self):
        gate_match = gate_check_matcher()
        for pattern in self.PATTERNS:
            for path in self.PATHS:
                with self.subTest(pattern=pattern, path=path):
                    self.assertEqual(matches_any(path, (pattern,)), gate_match(path, [pattern]))


class HelpersTest(unittest.TestCase):
    def test_worker_branches(self):
        self.assertEqual(task_id_for_branch("build/t01-database"), "t01")
        self.assertEqual(task_id_for_branch("build/t12-a-b"), "t12")
        for branch in ("build/assembly-x", "build/quick-x", "build/t01", "feat/t01-x", None):
            self.assertIsNone(task_id_for_branch(branch))

    def test_glob_like_gate_check(self):
        self.assertTrue(glob_to_re("dist/**").match("dist/a/b.js"))
        self.assertTrue(glob_to_re("**/*.lock").match("a/b/c.lock"))
        self.assertTrue(glob_to_re("*.lock").match("yarn.lock"))
        self.assertFalse(glob_to_re("*.lock").match("a/yarn.lock"))

    def test_normalise_path(self):
        self.assertEqual(normalise_path("./src//a.ts"), "src/a.ts")

    def test_rule_table_order(self):
        self.assertEqual(list(rules.RULES.values()), [
            "STALLED", "SLOW", "SCOPE DRIFT", "REPEATED FAILURE", "NO PROGRESS", "BLOCKED", "UNKNOWN_ASSIGNMENT",
            "NUDGE_ERROR"])
        self.assertEqual(rules.LLM_RULES, ("BS-BLOCKED", "BS-UNKNOWN-ASSIGNMENT", "BS-NUDGE-ERROR"))


if __name__ == "__main__":
    unittest.main()
