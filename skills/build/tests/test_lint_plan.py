"""Unit tests for `build-ctl lint-plan`.

Run from the repository root with only the standard library:

    python3 -m unittest discover -s skills/build/tests -v

Each fixture in fixtures/lint-plan/ is a plan that differs from clean.json in
one way, so each test asserts the exact set of finding ids the check produces.
All fixtures share fixtures/lint-plan/ledger.json.
"""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, "..", "scripts"))
FIXTURES = os.path.join(HERE, "fixtures", "lint-plan")
LEDGER = os.path.join(FIXTURES, "ledger.json")
ENTRY = os.path.join(SCRIPTS, "build-ctl")

sys.path.insert(0, SCRIPTS)

from build_ctl import cli, lint_plan  # noqa: E402

FINDING_KEYS = {"id", "severity", "check", "task", "requirement", "message", "path"}


def fixture(name):
    return os.path.join(FIXTURES, name + ".json")


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def lint_json(name, *extra, ledger=LEDGER):
    code, out, err = run_cli("lint-plan", "--plan", fixture(name), "--requirements", ledger,
                             "--json", *extra)
    return code, (json.loads(out) if out else None), err


def ids(report):
    return [(f["id"], f["task"], f["requirement"], f["path"]) for f in report["findings"]]


class ReportShapeMixin(object):
    def assert_v1(self, report, plan_path):
        self.assertEqual(report["schema"], "build-ctl/lint-plan/v1")
        with open(plan_path, "rb") as handle:
            self.assertEqual(report["plan_sha256"], hashlib.sha256(handle.read()).hexdigest())
        self.assertEqual(set(report["summary"]), {"tasks", "requirements", "errors", "warnings"})
        for finding in report["findings"]:
            self.assertEqual(set(finding), FINDING_KEYS)
            self.assertIn(finding["severity"], ("error", "warning"))
            self.assertEqual(finding["check"], lint_plan.RULES[finding["id"]][0])
            self.assertEqual(finding["severity"], lint_plan.RULES[finding["id"]][1])
            self.assertTrue(finding["message"])
        errors = sum(1 for f in report["findings"] if f["severity"] == "error")
        self.assertEqual(report["summary"]["errors"], errors)
        self.assertEqual(report["summary"]["warnings"], len(report["findings"]) - errors)
        self.assertEqual(report["ok"], not report["findings"])


class CleanPlanTest(unittest.TestCase, ReportShapeMixin):
    def test_clean_plan_exits_zero_with_no_findings(self):
        code, report, err = lint_json("clean")
        self.assertEqual(code, 0, err)
        self.assert_v1(report, fixture("clean"))
        self.assertTrue(report["ok"])
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["summary"], {"tasks": 3, "requirements": 3, "errors": 0, "warnings": 0})

    def test_clean_plan_text_output(self):
        code, out, _ = run_cli("lint-plan", "--plan", fixture("clean"), "--requirements", LEDGER)
        self.assertEqual(code, 0)
        self.assertEqual(out, "build-ctl lint-plan: clean (3 tasks, 3 requirements)\n")


class CheckTest(unittest.TestCase, ReportShapeMixin):
    def lint(self, name, *extra):
        code, report, err = lint_json(name, *extra)
        self.assertEqual(code, 1, err)
        self.assert_v1(report, fixture(name))
        self.assertFalse(report["ok"])
        return report

    def test_requirement_without_task(self):
        report = self.lint("coverage-uncovered")
        self.assertEqual(ids(report), [("LP-COVERAGE-001", None, "R-003", None)])

    def test_task_citing_unknown_requirement(self):
        report = self.lint("coverage-unknown-requirement")
        self.assertEqual(ids(report), [("LP-COVERAGE-002", "t02", "R-009", None)])

    def test_task_without_requirements(self):
        report = self.lint("coverage-task-without-requirements")
        self.assertEqual(ids(report), [("LP-COVERAGE-003", "t03", None, None)])

    def test_deferred_requirement_counts_as_coverage(self):
        # clean.json covers R-003 only through t03's deferred_requirements.
        code, report, _ = lint_json("clean")
        self.assertEqual(code, 0)
        self.assertNotIn("LP-COVERAGE-001", [f["id"] for f in report["findings"]])

    def test_dependency_on_unknown_task(self):
        report = self.lint("deps-unknown-task")
        self.assertEqual(ids(report), [("LP-DEPS-001", "t02", None, None)])
        self.assertIn("t07", report["findings"][0]["message"])

    def test_dependency_cycle(self):
        report = self.lint("deps-cycle")
        found = ids(report)
        self.assertIn(("LP-DEPS-002", "t02", None, None), found)
        cycle = [f for f in report["findings"] if f["id"] == "LP-DEPS-002"]
        self.assertEqual(len(cycle), 1)
        self.assertIn("t02, t03", cycle[0]["message"])
        # t02 -> t03 is also a forward reference; nothing else is reported.
        self.assertEqual(sorted(found), sorted([("LP-DEPS-002", "t02", None, None),
                                                ("LP-DEPS-003", "t02", None, None)]))

    def test_self_dependency_is_a_cycle(self):
        tasks = lint_plan.parse_plan({"tasks": [
            {"task_id": "t01", "complexity": "S", "requirements": ["R-001"], "depends_on": ["t01"]}]})
        reqs = lint_plan.parse_ledger({"requirements": [{"id": "R-001"}]})
        findings = lint_plan.lint(tasks, reqs)
        self.assertEqual([f["id"] for f in findings], ["LP-DEPS-002"])
        self.assertIn("depends on itself", findings[0]["message"])

    def test_forward_reference(self):
        report = self.lint("deps-forward-reference")
        self.assertEqual(ids(report), [("LP-DEPS-003", "t02", None, None)])

    def test_exclusive_file_owned_twice(self):
        report = self.lint("overlap-exclusive")
        self.assertEqual(ids(report), [("LP-OVERLAP-001", "t02", None, "src/items/model.ts")])

    def test_exclusive_file_shared_by_concurrent_task(self):
        report = self.lint("overlap-shared-concurrent")
        # model.ts: t02 and t03 are independent -> finding. package.json: t03 depends
        # on its owner t01, so they never run together -> no finding.
        self.assertEqual(ids(report), [("LP-OVERLAP-002", "t03", None, "src/items/model.ts")])

    def test_sensitive_task_below_l(self):
        report = self.lint("tier-floor")
        self.assertEqual(ids(report), [
            ("LP-TIER-001", "t02", None, "src/middleware/requireAuth.ts"),
            ("LP-TIER-001", "t03", None, "db/migrations/002_add_index.sql"),
        ])
        self.assertIn("authentication", report["findings"][0]["message"])
        self.assertIn("data migration", report["findings"][1]["message"])

    def test_tier_floor_reads_ledger_text(self):
        tasks = lint_plan.parse_plan({"tasks": [
            {"task_id": "t01", "complexity": "M", "requirements": ["R-001"],
             "owned_files": ["src/checkout.ts"]}]})
        reqs = lint_plan.parse_ledger({"requirements": [
            {"id": "R-001", "requirement": "Payment integrity", "criterion": "totals match"}]})
        findings = lint_plan.lint(tasks, reqs)
        self.assertEqual([(f["id"], f["path"]) for f in findings], [("LP-TIER-001", None)])
        self.assertIn("payments", findings[0]["message"])

    def test_sensitive_word_matching(self):
        self.assertIsNone(lint_plan._sensitive_area("src/items/author.ts"))
        self.assertIsNone(lint_plan._sensitive_area("Show the authority badge"))
        self.assertEqual(lint_plan._sensitive_area("OAuthCallback.ts")[0], "authentication")
        self.assertEqual(lint_plan._sensitive_area("authz policy")[0], "authorization")
        self.assertEqual(lint_plan._sensitive_area("config/secrets.yaml")[0], "secrets")
        self.assertEqual(lint_plan._sensitive_area("redact PII fields")[0], "PII")

    def test_turn_budget_mismatch(self):
        report = self.lint("turn-budget")
        self.assertEqual(ids(report), [("LP-BUDGET-001", "t02", None, None)])
        self.assertIn("the M budget is 35", report["findings"][0]["message"])

    def test_concurrency_within_limit(self):
        code, report, _ = lint_json("concurrency")
        self.assertEqual(code, 0)
        self.assertEqual(report["findings"], [])

    def test_concurrency_above_limit_warns(self):
        report = self.lint("concurrency", "--max-concurrent", "3")
        self.assertEqual([(f["id"], f["severity"]) for f in report["findings"]],
                         [("LP-CONCURRENCY-001", "warning")])
        self.assertTrue(report["findings"][0]["message"].startswith("4 tasks can run"))
        self.assertEqual(report["summary"]["errors"], 0)
        self.assertEqual(report["summary"]["warnings"], 1)

    def test_max_antichain_beats_level_width(self):
        # Dependency levels are {p, t}, {q, r1}, {r}: no level holds more than two
        # tasks, yet p, q, and r share no dependency path and can all run at once.
        def task(tid, deps):
            return {"task_id": tid, "complexity": "S", "requirements": ["R-001"], "depends_on": deps}
        tasks = lint_plan.parse_plan({"tasks": [
            task("p", []), task("t", []), task("q", ["t"]), task("r1", ["t"]), task("r", ["r1"])]})
        by_id = {t["task_id"]: t for t in tasks}
        reach = lint_plan._reachability(tasks, by_id)
        antichain = lint_plan._max_antichain(len(tasks), reach)
        self.assertEqual(sorted(tasks[i]["task_id"] for i in antichain), ["p", "q", "r"])
        reqs = lint_plan.parse_ledger({"requirements": [{"id": "R-001"}]})
        findings = lint_plan.lint(tasks, reqs, max_concurrent=2)
        self.assertEqual([f["id"] for f in findings], ["LP-CONCURRENCY-001"])
        for i in antichain:
            for j in antichain:
                self.assertFalse(i != j and (i in reach[j] or j in reach[i]))

    def test_text_output_lists_findings(self):
        code, out, _ = run_cli("lint-plan", "--plan", fixture("deps-forward-reference"),
                               "--requirements", LEDGER)
        self.assertEqual(code, 1)
        lines = out.splitlines()
        self.assertEqual(lines[0], "build-ctl lint-plan: 1 error(s), 0 warning(s) (2 tasks, 3 requirements)")
        self.assertTrue(lines[1].startswith("ERROR   LP-DEPS-003"))

    def test_findings_are_deterministic(self):
        first = lint_json("tier-floor")[1]
        second = lint_json("tier-floor")[1]
        self.assertEqual(first, second)


class BadInputTest(unittest.TestCase):
    def write(self, content, suffix=".json"):
        handle = tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False, encoding="utf-8")
        handle.write(content)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def assert_bad(self, plan, ledger=LEDGER, extra=(), needle=None):
        code, out, err = run_cli("lint-plan", "--plan", plan, "--requirements", ledger, "--json", *extra)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        if needle:
            self.assertIn(needle, err)

    def test_missing_plan_file(self):
        self.assert_bad(os.path.join(FIXTURES, "does-not-exist.json"), needle="cannot read plan")

    def test_missing_ledger_file(self):
        self.assert_bad(fixture("clean"), ledger=os.path.join(FIXTURES, "nope.json"),
                        needle="cannot read requirements ledger")

    def test_invalid_json(self):
        self.assert_bad(self.write("{not json"), needle="not valid JSON")

    def test_plan_without_tasks_list(self):
        self.assert_bad(self.write('{"steps": []}'), needle='"tasks" list')

    def test_ledger_without_requirements_list(self):
        self.assert_bad(fixture("clean"), ledger=self.write("[]"), needle='"requirements" list')

    def test_duplicate_task_id(self):
        plan = {"tasks": [{"task_id": "t01", "complexity": "S", "requirements": ["R-001"]},
                          {"task_id": "t01", "complexity": "S", "requirements": ["R-002"]}]}
        self.assert_bad(self.write(json.dumps(plan)), needle="duplicate task_id t01")

    def test_duplicate_requirement_id(self):
        ledger = {"requirements": [{"id": "R-001"}, {"id": "R-001"}]}
        self.assert_bad(fixture("clean"), ledger=self.write(json.dumps(ledger)),
                        needle="duplicate requirement id R-001")

    def test_unknown_complexity(self):
        plan = {"tasks": [{"task_id": "t01", "complexity": "XXL", "requirements": ["R-001"]}]}
        self.assert_bad(self.write(json.dumps(plan)), needle='"complexity"')

    def test_wrong_field_type(self):
        plan = {"tasks": [{"task_id": "t01", "complexity": "S", "requirements": "R-001"}]}
        self.assert_bad(self.write(json.dumps(plan)), needle='"requirements" must be a list')

    def test_bad_turn_budget(self):
        plan = {"tasks": [{"task_id": "t01", "complexity": "S", "requirements": ["R-001"],
                           "turn_budget": "20"}]}
        self.assert_bad(self.write(json.dumps(plan)), needle='"turn_budget"')

    def test_bad_ledger_scope(self):
        ledger = {"requirements": [{"id": "R-001", "scope": "global"}]}
        self.assert_bad(fixture("clean"), ledger=self.write(json.dumps(ledger)), needle='"scope"')

    def test_bad_max_concurrent(self):
        self.assert_bad(fixture("clean"), extra=("--max-concurrent", "0"))

    def test_missing_required_argument(self):
        code, _, _ = run_cli("lint-plan", "--plan", fixture("clean"))
        self.assertEqual(code, 2)


class EntryPointTest(unittest.TestCase):
    """Exercise the real executable so the exit codes are what a shell sees."""

    def run_entry(self, *argv):
        return subprocess.run([sys.executable, ENTRY] + list(argv), capture_output=True, text=True)

    def test_exit_codes(self):
        clean = self.run_entry("lint-plan", "--plan", fixture("clean"), "--requirements", LEDGER)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        findings = self.run_entry("lint-plan", "--plan", fixture("deps-cycle"),
                                  "--requirements", LEDGER, "--json")
        self.assertEqual(findings.returncode, 1, findings.stderr)
        self.assertEqual(json.loads(findings.stdout)["schema"], "build-ctl/lint-plan/v1")
        bad = self.run_entry("lint-plan", "--plan", "/nonexistent/plan.json", "--requirements", LEDGER)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("cannot read plan", bad.stderr)

    def test_module_invocation(self):
        proc = subprocess.run(
            [sys.executable, "-m", "build_ctl", "lint-plan", "--plan", fixture("clean"),
             "--requirements", LEDGER],
            capture_output=True, text=True, cwd=SCRIPTS)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
