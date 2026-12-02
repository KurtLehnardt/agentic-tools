"""Unit tests for `build-ctl lint-plan`.

Run from the repository root with only the standard library:

    python3 -m unittest discover -s skills/build/tests -v

Each fixture in fixtures/lint-plan/ is a plan that differs from clean.json in
one way, so each test asserts the exact set of findings the check produces.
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
from unittest import mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, "..", "scripts"))
FIXTURES = os.path.join(HERE, "fixtures", "lint-plan")
LEDGER = os.path.join(FIXTURES, "ledger.json")
ENTRY = os.path.join(SCRIPTS, "build-ctl")

sys.path.insert(0, SCRIPTS)

from build_ctl import cli, lint_plan  # noqa: E402

FINDING_KEYS = {"id", "severity", "check", "task", "requirement", "message", "path"}
REPORT_KEYS = {"schema", "phase", "plan_sha256", "ok", "findings", "summary"}


def fixture(name):
    return os.path.join(FIXTURES, name + ".json")


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def lint_json(name, *extra, ledger=LEDGER):
    plan = name if os.path.isabs(name) else fixture(name)
    code, out, err = run_cli("lint-plan", "--plan", plan, "--requirements", ledger, "--json", *extra)
    return code, (json.loads(out) if out else None), err


def ids(report):
    return [(f["id"], f["task"], f["requirement"], f["path"]) for f in report["findings"]]


def task(tid, complexity="S", reqs=("R-001",), **extra):
    row = {"task_id": tid, "complexity": complexity, "requirements": list(reqs)}
    row.update(extra)
    return row


def lint_inline(tasks, requirements=({"id": "R-001"},), **kwargs):
    parsed = lint_plan.parse_plan({"tasks": list(tasks)})
    reqs = lint_plan.parse_ledger({"requirements": list(requirements)})
    return lint_plan.lint(parsed, reqs, **kwargs)


def ordering(tasks):
    parsed = lint_plan.parse_plan({"tasks": tasks})
    by_id = {t["task_id"]: t for t in parsed}
    graph = lint_plan._graph(parsed, by_id)
    reach = lint_plan._reachability(graph, lint_plan._strongly_connected(graph))
    return parsed, reach


class TempFiles(object):
    def write(self, content, mode="w"):
        handle = tempfile.NamedTemporaryFile(mode, suffix=".json", delete=False,
                                             **({} if "b" in mode else {"encoding": "utf-8"}))
        handle.write(content)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name


class ReportShapeMixin(object):
    def assert_v1(self, report, plan_path, phase="manifest"):
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertEqual(report["schema"], "build-ctl/lint-plan/v1")
        self.assertEqual(report["phase"], phase)
        with open(plan_path, "rb") as handle:
            self.assertEqual(report["plan_sha256"], hashlib.sha256(handle.read()).hexdigest())
        self.assertEqual(set(report["summary"]), {"tasks", "requirements", "errors", "warnings"})
        for finding in report["findings"]:
            self.assertEqual(set(finding), FINDING_KEYS)
            check, severity, phases = lint_plan.RULES[finding["id"]]
            self.assertEqual(finding["check"], check)
            self.assertEqual(finding["severity"], severity)
            self.assertIn(phase, phases)
            self.assertTrue(finding["message"])
        errors = sum(1 for f in report["findings"] if f["severity"] == "error")
        self.assertEqual(report["summary"]["errors"], errors)
        self.assertEqual(report["summary"]["warnings"], len(report["findings"]) - errors)
        self.assertEqual(report["ok"], errors == 0)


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
        self.assertEqual(out, "build-ctl lint-plan: clean (manifest phase, 3 tasks, 3 requirements)\n")

    def test_clean_plan_in_plan_phase(self):
        code, report, err = lint_json("clean", "--phase", "plan")
        self.assertEqual(code, 0, err)
        self.assert_v1(report, fixture("clean"), phase="plan")


class CoverageTest(unittest.TestCase, ReportShapeMixin):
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

    def test_deferring_a_task_scope_requirement(self):
        report = self.lint("coverage-deferred-task-scope")
        # R-002 is scope: task, so deferring it is LP-COVERAGE-004 and leaves it
        # uncovered. R-003 is scope: integration, so its deferral covers it.
        self.assertEqual(ids(report), [("LP-COVERAGE-001", None, "R-002", None),
                                       ("LP-COVERAGE-004", "t02", "R-002", None)])

    def test_deferral_covers_integration_or_unscoped_requirement(self):
        reqs = [{"id": "R-001"}, {"id": "R-002", "scope": "integration"}, {"id": "R-003"}]
        findings = lint_inline([task("t01", reqs=["R-001"], deferred_requirements=["R-002", "R-003"])],
                               requirements=reqs)
        self.assertEqual(findings, [])

    def test_requirement_both_owned_and_deferred(self):
        reqs = [{"id": "R-001", "scope": "integration"}]
        findings = lint_inline([task("t01", deferred_requirements=["R-001"])], requirements=reqs)
        self.assertEqual([(f["id"], f["requirement"]) for f in findings], [("LP-COVERAGE-005", "R-001")])

    def test_infra_exempts_coverage_003_in_plan_phase_only(self):
        tasks = [task("s1"), task("s2", reqs=(), infra=True)]
        self.assertEqual(lint_inline(tasks, phase="plan"), [])
        manifest = lint_inline(tasks, phase="manifest")
        self.assertEqual([f["id"] for f in manifest], ["LP-COVERAGE-003"])
        self.assertIn("fold it into a task", manifest[0]["message"])
        plan = lint_inline([task("s1"), task("s2", reqs=())], phase="plan")
        self.assertIn('"infra": true', plan[0]["message"])


class DependencyTest(unittest.TestCase, ReportShapeMixin):
    def lint(self, name, *extra):
        code, report, err = lint_json(name, *extra)
        self.assertEqual(code, 1, err)
        self.assert_v1(report, fixture(name))
        return report

    def test_dependency_on_unknown_task(self):
        report = self.lint("deps-unknown-task")
        self.assertEqual(ids(report), [("LP-DEPS-001", "t02", None, None)])
        self.assertIn("t07", report["findings"][0]["message"])

    def test_dependency_cycle(self):
        report = self.lint("deps-cycle")
        cycle = [f for f in report["findings"] if f["id"] == "LP-DEPS-002"]
        self.assertEqual(len(cycle), 1)
        self.assertIn("t02, t03", cycle[0]["message"])
        # t02 -> t03 is also a forward reference; nothing else is reported.
        self.assertEqual(sorted(ids(report)), sorted([("LP-DEPS-002", "t02", None, None),
                                                      ("LP-DEPS-003", "t02", None, None)]))

    def test_self_dependency_is_a_cycle(self):
        findings = lint_inline([task("t01", depends_on=["t01"])])
        self.assertEqual([f["id"] for f in findings], ["LP-DEPS-002"])
        self.assertIn("depends on itself", findings[0]["message"])

    def test_forward_reference(self):
        report = self.lint("deps-forward-reference")
        self.assertEqual(ids(report), [("LP-DEPS-003", "t02", None, None)])

    def test_dependency_checks_run_in_plan_phase(self):
        code, report, _ = lint_json("deps-forward-reference", "--phase", "plan")
        self.assertEqual(code, 1)
        self.assertEqual(ids(report), [("LP-DEPS-003", "t02", None, None)])


class OverlapTest(unittest.TestCase, ReportShapeMixin):
    def lint(self, name, *extra):
        code, report, err = lint_json(name, *extra)
        self.assertEqual(code, 1, err)
        self.assert_v1(report, fixture(name))
        return report

    def test_exclusive_file_owned_twice(self):
        report = self.lint("overlap-exclusive")
        self.assertEqual(ids(report), [("LP-OVERLAP-001", "t02", None, "src/items/model.ts")])
        message = report["findings"][0]["message"]
        self.assertIn("Merge the steps that need it into one task", message)
        self.assertNotIn("SHARED", message)

    def test_exclusive_file_shared_by_concurrent_task(self):
        report = self.lint("overlap-shared-concurrent")
        # model.ts: t02 and t03 are independent -> finding. package.json: t03 depends
        # on its owner t01, so they never run together -> no finding.
        self.assertEqual(ids(report), [("LP-OVERLAP-002", "t03", None, "src/items/model.ts")])

    def test_transitive_dependency_orders_shared_access(self):
        report = self.lint("overlap-transitive")
        # t03 reaches the owner t01 only through t02, so it is ordered; t04 has no
        # path to t01 and is reported.
        self.assertEqual(ids(report), [("LP-OVERLAP-002", "t04", None, "src/items/model.ts")])

    def test_file_both_owned_and_shared_by_one_task(self):
        findings = lint_inline([task("t01", owned_files=["src/a.ts"], shared_files=["src/a.ts"])])
        self.assertEqual([(f["id"], f["path"]) for f in findings], [("LP-OVERLAP-003", "src/a.ts")])

    def test_paths_are_normalised_before_comparison(self):
        findings = lint_inline([task("t01", owned_files=["./src/a.ts"]),
                                task("t02", owned_files=["src//a.ts"], depends_on=["t01"])])
        self.assertEqual([(f["id"], f["path"]) for f in findings], [("LP-OVERLAP-001", "src/a.ts")])

    def test_file_checks_do_not_run_in_plan_phase(self):
        for name in ("overlap-exclusive", "overlap-shared-concurrent", "tier-floor", "turn-budget"):
            code, report, err = lint_json(name, "--phase", "plan")
            self.assertEqual((name, code, report["findings"]), (name, 0, []), err)


class TierFloorTest(unittest.TestCase, ReportShapeMixin):
    def test_sensitive_task_below_l(self):
        code, report, _ = lint_json("tier-floor")
        self.assertEqual(code, 1)
        self.assert_v1(report, fixture("tier-floor"))
        self.assertEqual(ids(report), [
            ("LP-TIER-001", "t02", None, "src/middleware/requireAuth.ts"),
            ("LP-TIER-001", "t03", None, "db/migrations/002_add_index.sql"),
        ])
        self.assertIn("authentication", report["findings"][0]["message"])
        self.assertIn("data migration", report["findings"][1]["message"])

    def test_description_match_is_an_error(self):
        findings = lint_inline([task("t01", "M", description="Rotate login cookies")])
        self.assertEqual([(f["id"], f["path"]) for f in findings], [("LP-TIER-001", None)])

    def test_ledger_text_match_is_a_warning(self):
        reqs = [{"id": "R-001", "requirement": "Payment integrity", "criterion": "totals match"}]
        findings = lint_inline([task("t01", "M", owned_files=["src/totals.ts"])], requirements=reqs)
        self.assertEqual([(f["id"], f["severity"], f["path"]) for f in findings],
                         [("LP-TIER-002", "warning", None)])
        self.assertIn("payments", findings[0]["message"])

    def test_deferred_requirement_text_is_not_scanned(self):
        reqs = [{"id": "R-001"},
                {"id": "R-002", "scope": "integration", "requirement": "Billing totals reconcile"}]
        findings = lint_inline([task("t01", "S", deferred_requirements=["R-002"])], requirements=reqs)
        self.assertEqual(findings, [])

    def test_l_and_xl_are_exempt(self):
        for tier in ("L", "XL"):
            findings = lint_inline([task("t01", tier, owned_files=["src/auth/token.ts"],
                                         description="Password reset")])
            self.assertEqual(findings, [], tier)

    def test_sensitive_word_matching(self):
        area = lambda text: (lint_plan._sensitive_area(text) or (None,))[0]  # noqa: E731
        self.assertIsNone(area("src/items/author.ts"))
        self.assertIsNone(area("Show the authority badge"))
        self.assertIsNone(area("Render the keyboard api docs"))
        self.assertEqual(area("OAuthCallback.ts"), "authentication")
        self.assertEqual(area("src/session/store.ts"), "authentication")
        self.assertEqual(area("authz policy"), "authorization")
        self.assertEqual(area("user roles table"), "authorization")
        self.assertEqual(area("config/secrets.yaml"), "secrets")
        self.assertEqual(area("load API_KEY from env"), "secrets")
        self.assertEqual(area("src/billing/invoice.ts"), "payments")
        self.assertEqual(area("redact PII fields"), "PII")
        self.assertEqual(area("prisma/schema.prisma"), "data migration")
        self.assertEqual(area("alembic/env.py"), "data migration")


class BudgetAndConcurrencyTest(unittest.TestCase, ReportShapeMixin):
    def test_turn_budget_mismatch(self):
        code, report, _ = lint_json("turn-budget")
        self.assertEqual(code, 1)
        self.assertEqual(ids(report), [("LP-BUDGET-001", "t02", None, None)])
        self.assertIn("the M budget is 35", report["findings"][0]["message"])

    def test_turn_budget_per_tier(self):
        for tier, good, bad in (("S", 20, 35), ("M", 35, 20), ("L", 50, 70), ("XL", 70, 50)):
            self.assertEqual(lint_inline([task("t01", tier, turn_budget=good)]), [], tier)
            findings = lint_inline([task("t01", tier, turn_budget=bad)])
            self.assertEqual([f["id"] for f in findings], ["LP-BUDGET-001"], tier)

    def test_concurrency_within_limit(self):
        code, report, _ = lint_json("concurrency")
        self.assertEqual(code, 0)
        self.assertEqual(report["findings"], [])

    def test_concurrency_above_limit_warns_and_exits_zero(self):
        code, report, err = lint_json("concurrency", "--max-concurrent", "3")
        self.assertEqual(code, 0, err)
        self.assert_v1(report, fixture("concurrency"))
        self.assertTrue(report["ok"])
        self.assertEqual(ids(report), [("LP-CONCURRENCY-001", None, None, None)])
        self.assertEqual(report["findings"][0]["severity"], "warning")
        self.assertTrue(report["findings"][0]["message"].startswith("4 tasks can run"))
        self.assertEqual(report["summary"]["warnings"], 1)

    def test_warning_only_text_output(self):
        code, out, _ = run_cli("lint-plan", "--plan", fixture("concurrency"), "--requirements", LEDGER,
                               "--max-concurrent", "3")
        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[1].startswith("WARNING LP-CONCURRENCY-001"))

    def test_max_antichain_beats_level_width(self):
        # Dependency levels are {p, t}, {q, r1}, {r}: no level holds more than two
        # tasks, yet p, q, and r share no dependency path and can all run at once.
        tasks = [task("p", depends_on=[]), task("t", depends_on=[]), task("q", depends_on=["t"]),
                 task("r1", depends_on=["t"]), task("r", depends_on=["r1"])]
        parsed, reach = ordering(tasks)
        antichain = lint_plan._max_antichain(len(parsed), reach)
        self.assertEqual(sorted(parsed[i]["task_id"] for i in antichain), ["p", "q", "r"])
        findings = lint_inline(tasks, max_concurrent=2)
        self.assertEqual([f["id"] for f in findings], ["LP-CONCURRENCY-001"])

    def test_reachability_is_transitive(self):
        parsed, reach = ordering([task("a"), task("b", depends_on=["a"]), task("c", depends_on=["b"])])
        self.assertTrue(lint_plan._depends(reach, 2, 0))
        self.assertFalse(lint_plan._depends(reach, 0, 2))


class ScaleTest(unittest.TestCase, TempFiles):
    def test_long_zigzag_plan_does_not_hit_the_recursion_limit(self):
        # a_i takes b_i first; x arrives last and can only take b_0, which forces an
        # augmenting path a_0 -> b_1 -> a_1 -> ... -> b_(k+1) of length k.
        k = 1500
        tasks = [task("a%d" % i) for i in range(k + 1)]
        for i in range(k + 2):
            deps = (["a%d" % (i - 1)] if i >= 1 else []) + (["a%d" % i] if i <= k else [])
            if i == 0:
                deps.append("x")
            tasks.append(task("b%d" % i, depends_on=deps))
        tasks.append(task("x"))
        plan = self.write(json.dumps({"tasks": tasks}))
        ledger = self.write(json.dumps({"requirements": [{"id": "R-001"}]}))
        code, report, err = lint_json(plan, ledger=ledger)
        self.assertEqual(code, 1, err)  # b0 -> x is a forward reference
        self.assertEqual(report["summary"]["tasks"], 2 * k + 4)
        warn = [f for f in report["findings"] if f["id"] == "LP-CONCURRENCY-001"]
        self.assertEqual(len(warn), 1)
        self.assertTrue(warn[0]["message"].startswith("%d tasks can run" % (k + 2)))

    def test_deeply_nested_json_is_bad_input(self):
        plan = self.write("[" * 200000 + "]" * 200000)
        code, out, err = run_cli("lint-plan", "--plan", plan, "--requirements", LEDGER, "--json")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("nested too deeply", err)


class BadInputTest(unittest.TestCase, TempFiles):
    def assert_bad(self, plan, ledger=LEDGER, extra=(), needle=None):
        code, out, err = run_cli("lint-plan", "--plan", plan, "--requirements", ledger, "--json", *extra)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        if needle:
            self.assertIn(needle, err)

    def plan_with(self, **fields):
        return self.write(json.dumps({"tasks": [task("t01", **fields)]}))

    def test_missing_plan_file(self):
        self.assert_bad(os.path.join(FIXTURES, "does-not-exist.json"), needle="cannot read plan")

    def test_missing_ledger_file(self):
        self.assert_bad(fixture("clean"), ledger=os.path.join(FIXTURES, "nope.json"),
                        needle="cannot read requirements ledger")

    def test_invalid_json(self):
        self.assert_bad(self.write("{not json"), needle="not valid JSON")

    def test_non_utf8_input(self):
        self.assert_bad(self.write(b'{"tasks": ["\xff"]}', mode="wb"), needle="not UTF-8")

    def test_utf8_bom_is_accepted(self):
        with open(fixture("clean"), "rb") as handle:
            plan = self.write(b"\xef\xbb\xbf" + handle.read(), mode="wb")
        code, out, err = run_cli("lint-plan", "--plan", plan, "--requirements", LEDGER, "--json")
        self.assertEqual(code, 0, err)

    def test_plan_without_tasks_list(self):
        self.assert_bad(self.write('{"steps": []}'), needle='"tasks" list')

    def test_ledger_without_requirements_list(self):
        self.assert_bad(fixture("clean"), ledger=self.write("[]"), needle='"requirements" list')

    def test_duplicate_task_id(self):
        plan = {"tasks": [task("t01"), task("t01", reqs=["R-002"])]}
        self.assert_bad(self.write(json.dumps(plan)), needle="duplicate task_id t01")

    def test_duplicate_requirement_id(self):
        ledger = {"requirements": [{"id": "R-001"}, {"id": "R-001"}]}
        self.assert_bad(fixture("clean"), ledger=self.write(json.dumps(ledger)),
                        needle="duplicate requirement id R-001")

    def test_unknown_complexity(self):
        self.assert_bad(self.write(json.dumps({"tasks": [task("t01", "XXL")]})), needle='"complexity"')

    def test_wrong_field_type(self):
        plan = {"tasks": [{"task_id": "t01", "complexity": "S", "requirements": "R-001"}]}
        self.assert_bad(self.write(json.dumps(plan)), needle='"requirements" must be a list')

    def test_bad_turn_budget(self):
        self.assert_bad(self.plan_with(turn_budget="20"), needle='"turn_budget"')

    def test_bad_infra_flag(self):
        self.assert_bad(self.plan_with(infra="yes"), needle='"infra"')

    def test_bad_file_paths(self):
        for path, needle in (("/etc/passwd", "absolute"), ("src/../x.ts", ".. segment"),
                             ("src\\x.ts", "backslash"), ("./", "does not name a file")):
            self.assert_bad(self.plan_with(owned_files=[path]), needle=needle)

    def test_bad_ledger_scope(self):
        ledger = {"requirements": [{"id": "R-001", "scope": "global"}]}
        self.assert_bad(fixture("clean"), ledger=self.write(json.dumps(ledger)), needle='"scope"')

    def test_bad_max_concurrent(self):
        self.assert_bad(fixture("clean"), extra=("--max-concurrent", "0"))

    def test_bad_phase(self):
        self.assert_bad(fixture("clean"), extra=("--phase", "design"))

    def test_missing_required_argument(self):
        code, _, _ = run_cli("lint-plan", "--plan", fixture("clean"))
        self.assertEqual(code, 2)

    def test_internal_error_exits_two(self):
        with mock.patch.object(lint_plan, "run", side_effect=RuntimeError("boom")):
            code, out, err = run_cli("lint-plan", "--plan", fixture("clean"), "--requirements", LEDGER)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("internal error: RuntimeError: boom", err)


class EntryPointTest(unittest.TestCase):
    """Exercise the real executable so the exit codes are what a shell sees."""

    def run_entry(self, *argv, **env):
        full_env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", **env)
        return subprocess.run([sys.executable, ENTRY] + list(argv), capture_output=True,
                              text=True, env=full_env)

    def test_exit_codes(self):
        clean = self.run_entry("lint-plan", "--plan", fixture("clean"), "--requirements", LEDGER)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        warn = self.run_entry("lint-plan", "--plan", fixture("concurrency"), "--requirements", LEDGER,
                              "--max-concurrent", "3")
        self.assertEqual(warn.returncode, 0, warn.stderr)
        errors = self.run_entry("lint-plan", "--plan", fixture("deps-cycle"), "--requirements", LEDGER,
                                "--json")
        self.assertEqual(errors.returncode, 1, errors.stderr)
        self.assertEqual(json.loads(errors.stdout)["schema"], "build-ctl/lint-plan/v1")
        bad = self.run_entry("lint-plan", "--plan", "/nonexistent/plan.json", "--requirements", LEDGER)
        self.assertEqual(bad.returncode, 2)
        self.assertIn("cannot read plan", bad.stderr)

    def test_output_is_identical_across_fresh_processes(self):
        argv = ("lint-plan", "--plan", fixture("tier-floor"), "--requirements", LEDGER, "--json")
        first = self.run_entry(*argv, PYTHONHASHSEED="1")
        second = self.run_entry(*argv, PYTHONHASHSEED="2")
        self.assertEqual(first.returncode, 1)
        self.assertEqual(first.stdout, second.stdout)

    def test_module_invocation(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "build_ctl", "lint-plan", "--plan", fixture("clean"),
             "--requirements", LEDGER],
            capture_output=True, text=True, cwd=SCRIPTS)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
