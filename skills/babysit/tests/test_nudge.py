"""Unit tests for NUDGE.md rendering, idempotence, and the atomic write."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..", "scripts")))

import re  # noqa: E402

from babysit_ctl import nudge, rules  # noqa: E402
from babysit_ctl.snapshot import Commit  # noqa: E402
from test_rules import MIN, NOW, snap  # noqa: E402

REFERENCE = os.path.normpath(os.path.join(HERE, "..", "references", "babysit-tick.md"))
STEP_NUMBER = re.compile(r"\bstep \d", re.IGNORECASE)


def plan_for(snapshot, now=NOW):
    return nudge.plan_nudge(rules.assess(snapshot, now), now)


def stalled(**kw):
    return snap([(12, "feat(t01): [R-001] step 1 - schema")], steps=["schema", "indexes"], complexity="M", **kw)


class RenderTest(unittest.TestCase):
    def render(self, snapshot, now=NOW):
        plan = plan_for(snapshot, now)
        self.assertEqual(plan.action, "write")
        self.assertNotIn("${", plan.content)
        self.assertIn("*This file was written by /babysit. Read it, act on it, then delete it.*", plan.content)
        return plan.content

    def test_stalled_template(self):
        text = self.render(stalled())
        self.assertIn("## Status: STALLED", text)
        self.assertIn("You appear stalled — no commits in the last 10 minutes", text)
        self.assertIn("Your next step is: step 2: indexes", text)
        self.assertIn("- **Task:** t01", text)
        self.assertIn("- **Assigned steps:** step 1: schema; step 2: indexes", text)
        self.assertIn("- Steps completed: 1/2", text)
        self.assertIn("- Last commit: 12m ago (c0)", text)
        self.assertIn("- Uncommitted changes: N", text)
        self.assertTrue(text.startswith("# Supervisor Nudge — 2027-01-15T08:00:00Z\n"))

    def test_scope_drift_template_names_the_file(self):
        s = snap([(1, "feat(t05): step 1")], task_id="t05", owned=["src/payments/charge.ts"],
                 shared=["src/index.ts"], uncommitted=["src/auth/login.ts"])
        text = self.render(s)
        self.assertIn("## Status: SCOPE DRIFT", text)
        self.assertIn("You have modified files outside your assigned scope:\n  - src/auth/login.ts\n", text)
        self.assertIn("Your owned files are ONLY:\n  - src/payments/charge.ts\n"
                      "  - src/index.ts (shared: only inside your build:t05 region)\n", text)
        self.assertIn("Revert changes to files outside your scope.", text)

    def test_repeated_failure_template(self):
        s = snap([(m, "fix(t06): step 2") for m in (1, 2, 3, 4, 5)], task_id="t06", owned=["src/email.ts"])
        text = self.render(s)
        self.assertIn("You have 5 commits attempting step 2 without moving on.", text)
        self.assertIn("1. Try a different approach to this step", text)
        self.assertIn("3. Output BLOCKED: [reason] for orchestrator help", text)

    def test_no_progress_template(self):
        text = self.render(snap([], created_min=25, steps=["a", "b"], complexity="L"))
        self.assertIn("This worktree has been active for 25m with no commits.", text)
        self.assertIn("Your assigned steps are:\n  1. a\n  2. b\n", text)
        self.assertIn("Start with step 1: a.", text)
        self.assertIn("- Last commit: none", text)

    def test_no_progress_without_a_step_list_names_no_step(self):
        text = self.render(snap([], created_min=25))
        self.assertIn("not recorded in tasks/t01.json", text)
        self.assertIn("Start with %s." % nudge.UNKNOWN_FIRST_STEP, text)
        self.assertIsNone(STEP_NUMBER.search(text))

    def test_plan_wide_step_numbers_are_never_renamed(self):
        # The worker numbers its steps 7 and 8 (plan-wide); the manifest has no steps.
        text = self.render(snap([(15, "feat(t01): step 8"), (20, "feat(t01): step 7")], complexity="XL"))
        self.assertIn("Your next step is: %s" % nudge.UNKNOWN_NEXT_STEP, text)
        self.assertIsNone(STEP_NUMBER.search(text))

    def test_plan_wide_numbers_with_a_local_step_list(self):
        s = snap([(15, "feat(t01): step 8"), (20, "feat(t01): step 7")], complexity="XL", steps=["a", "b"])
        text = self.render(s)
        self.assertIn("Your next step is: %s" % nudge.UNKNOWN_NEXT_STEP, text)
        self.assertIn("your step commits use numbers outside 1..2", text)
        self.assertIsNone(STEP_NUMBER.search(text))

    def test_finished_worker_awaiting_the_judge(self):
        # All its steps are committed, but without a step list babysit cannot know that.
        commits = [(15, "feat(t01): step 3"), (16, "feat(t01): step 2"), (17, "feat(t01): step 1")]
        text = self.render(snap(commits, complexity="XL"))
        self.assertIn("## Status: STALLED", text)
        self.assertIn("Your next step is: %s" % nudge.UNKNOWN_NEXT_STEP, text)
        self.assertNotIn("step 4", text)

    def test_slow_template(self):
        s = snap([(1, "feat(t01): step 2"), (100, "feat(t01): step 1")], steps=["a", "b", "c"],
                 complexity="XL", uncommitted=["src/a.ts"])
        text = self.render(s)
        self.assertIn("You've completed 2 of 3 steps\nin 1h 40m. Expected pace for XL tasks: 1 step per\n40 minutes.", text)
        self.assertIn("Remaining steps:\n  3. c\n", text)

    def test_blocked_template(self):
        s = snap([(1, "feat(t01): step 1\n\nBLOCKED: need db access")], steps=["a", "b", "c"])
        text = self.render(s)
        self.assertIn("You reported a blocker: need db access", text)
        self.assertIn("Your remaining non-blocked steps: step 3: c", text)

    def test_several_problems_in_table_order(self):
        s = snap([(15, "fix(t01): step 1"), (16, "fix(t01): step 1"), (17, "feat(t01): step 1")],
                 committed=["other.ts"], complexity="L")
        text = self.render(s)
        self.assertIn("## Status: STALLED, SCOPE DRIFT, REPEATED FAILURE", text)
        self.assertLess(text.index("**STALLED**"), text.index("**SCOPE DRIFT**"))
        self.assertLess(text.index("**SCOPE DRIFT**"), text.index("**REPEATED FAILURE**"))


class TemplatesInReferenceTest(unittest.TestCase):
    def test_by_hand_fallback_carries_every_template_verbatim(self):
        with open(REFERENCE, encoding="utf-8") as handle:
            reference = handle.read()
        for name in sorted(set(nudge.TEMPLATE_FILES.values()) | {"nudge.md"}):
            with self.subTest(template=name):
                with open(os.path.join(nudge.TEMPLATE_DIR, name), encoding="utf-8") as handle:
                    self.assertIn(handle.read().rstrip("\n"), reference)


class FingerprintTest(unittest.TestCase):
    def fp(self, snapshot):
        return nudge.fingerprint(rules.assess(snapshot, NOW))

    def drifting(self, **kw):
        return snap([(1, "feat(t01): step 1")], committed=["other.ts"], **kw)

    def test_fingerprint_ignores_the_clock(self):
        s = self.drifting()
        self.assertEqual(nudge.fingerprint(rules.assess(s, NOW)), nudge.fingerprint(rules.assess(s, NOW + 3 * MIN)))

    def test_fingerprint_follows_head_uncommitted_and_steps(self):
        base = self.fp(self.drifting())
        moved = self.drifting()
        moved.head = "another-head"
        self.assertNotEqual(self.fp(moved), base)
        dirty = self.drifting(uncommitted=["src/a.ts"])
        self.assertNotEqual(self.fp(dirty), base)
        more = self.drifting()
        more.commits = [Commit("c9", NOW - MIN, "feat(t01): step 2")] + more.commits
        self.assertNotEqual(self.fp(more), base)


class PlanTest(unittest.TestCase):
    def test_same_state_later_is_unchanged(self):
        first = plan_for(stalled())
        later = stalled()
        later.existing_nudge = first.content
        plan = plan_for(later, now=NOW + 5 * MIN)
        self.assertEqual((plan.action, plan.content, plan.fingerprint), ("unchanged", None, first.fingerprint))

    def test_changed_state_overwrites_and_logs_the_previous_type(self):
        old = plan_for(stalled(task_id="t05", owned=["src/payments/charge.ts"]))
        self.assertEqual(old.status, "STALLED")
        now_drifting = snap([(12, "feat(t05): step 1")], task_id="t05", owned=["src/payments/charge.ts"],
                            uncommitted=["src/auth/login.ts"], complexity="M")
        now_drifting.existing_nudge = old.content
        plan = plan_for(now_drifting)
        self.assertEqual((plan.action, plan.previous_status, plan.status), ("overwrite", "STALLED", "SCOPE DRIFT"))

    def test_recovered_worker_gets_its_stale_nudge_deleted(self):
        s = snap([(1, "feat(t01): step 2"), (2, "feat(t01): step 1")], steps=["a", "b"])
        s.existing_nudge = "# Supervisor Nudge\n\n## Status: SLOW\n\n" + nudge.FOOTER + "\n"
        plan = plan_for(s)
        self.assertEqual((plan.action, plan.previous_status), ("delete", "SLOW"))

    def test_foreign_nudge_is_kept(self):
        s = snap([(1, "feat(t01): step 1")])
        s.existing_nudge = "hand-written note\n"
        self.assertEqual(plan_for(s).action, "keep_foreign")

    def test_healthy_without_nudge_does_nothing(self):
        self.assertEqual(plan_for(snap([(1, "feat(t01): step 1")])).action, "none")

    def test_unknown_assignment_is_never_nudged(self):
        s = snap([], created_min=60)
        s.manifest, s.assignment_error = None, "no task manifest at tasks/t01.json"
        s.existing_nudge = "## Status: STALLED\n" + nudge.FOOTER
        self.assertEqual(plan_for(s).action, "skip")


class AtomicWriteTest(unittest.TestCase):
    def test_symlinked_tmp_does_not_redirect_the_write(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside)
        victim = os.path.join(outside, "victim.txt")
        with open(victim, "w") as handle:
            handle.write("precious\n")
        os.symlink(victim, os.path.join(self.dir, ".NUDGE.md.tmp"))
        nudge.apply_plan(self.plan())
        with open(victim) as handle:
            self.assertEqual(handle.read(), "precious\n")
        with open(self.path) as handle:
            self.assertEqual(handle.read(), "hello\n")
        self.assertFalse(os.path.islink(self.path))
        self.assertEqual(sorted(os.listdir(self.dir)), ["NUDGE.md"])

    def test_stale_tmp_file_is_replaced(self):
        with open(os.path.join(self.dir, ".NUDGE.md.tmp"), "w") as handle:
            handle.write("half a nudge")
        nudge.apply_plan(self.plan())
        self.assertEqual(sorted(os.listdir(self.dir)), ["NUDGE.md"])

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "NUDGE.md")

    def plan(self, action="write", content="hello\n"):
        return nudge.NudgePlan(action, self.path, status="STALLED", content=content)

    def test_writes_through_the_tmp_file_and_renames(self):
        real_replace = os.replace
        calls = []

        def spy(src, dst):
            calls.append((os.path.basename(src), os.path.basename(dst)))
            with open(src, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "hello\n")
            return real_replace(src, dst)

        with mock.patch("babysit_ctl.nudge.os.replace", side_effect=spy):
            nudge.apply_plan(self.plan())
        self.assertEqual(calls, [(".NUDGE.md.tmp", "NUDGE.md")])
        self.assertEqual(sorted(os.listdir(self.dir)), ["NUDGE.md"])

    def test_failed_write_leaves_no_tmp_and_no_partial_nudge(self):
        with mock.patch("babysit_ctl.nudge.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                nudge.apply_plan(self.plan())
        self.assertEqual(os.listdir(self.dir), [])

    def test_unchanged_does_not_touch_the_file(self):
        with open(self.path, "w") as handle:
            handle.write("old\n")
        os.utime(self.path, (1000, 1000))
        nudge.apply_plan(nudge.NudgePlan("unchanged", self.path))
        self.assertEqual(os.stat(self.path).st_mtime, 1000)

    def test_delete_and_missing_worktree(self):
        with open(self.path, "w") as handle:
            handle.write("old\n")
        nudge.apply_plan(nudge.NudgePlan("delete", self.path))
        self.assertFalse(os.path.exists(self.path))
        nudge.apply_plan(nudge.NudgePlan("delete", self.path))  # already gone: no error
        gone = nudge.NudgePlan("write", os.path.join(self.dir, "nope", "NUDGE.md"), content="x")
        self.assertEqual(nudge.apply_plan(gone).action, "worktree_missing")


if __name__ == "__main__":
    unittest.main()
