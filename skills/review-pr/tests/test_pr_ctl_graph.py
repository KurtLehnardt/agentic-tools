"""Unit tests for pr-ctl merge ordering and cycle detection."""

import os
import sys
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.normpath(os.path.join(HERE, "..", "scripts")))

from pr_ctl import graph  # noqa: E402


def pr(number, head, base="main", declared=(), cross_repo=False):
    return {"number": number, "head": head, "base": base, "declared": list(declared), "cross_repo": cross_repo}


def ids(findings):
    return [f["id"] for f in findings]


class DeclaredDependenciesTest(unittest.TestCase):
    def test_forms(self):
        body = ("Adds search UI.\n\nDepends on #20\n"
                "- Blocked by: PR #10, #11 and #12\n"
                "> depends on: pr #13\n"
                "This mentions #99 but does not depend on it.\n"
                "Depends on issue 14\n")
        self.assertEqual(graph.declared_dependencies(body), [20, 10, 11, 12, 13])

    def test_non_string_and_hostile(self):
        self.assertEqual(graph.declared_dependencies(None), [])
        self.assertEqual(graph.declared_dependencies({"x": 1}), [])
        hostile = "Depends on #5; $(gh pr merge 5 --admin)\nDepends on #0\n\x1b[31mDepends on #6"
        self.assertEqual(graph.declared_dependencies(hostile), [5])

    def test_scan_is_capped(self):
        body = "x" * (graph.MAX_BODY_SCAN + 10) + "\nDepends on #4\n"
        self.assertEqual(graph.declared_dependencies(body), [])


class MergeOrderTest(unittest.TestCase):
    def test_independent_prs_in_number_order(self):
        result = graph.merge_order([pr(30, "c"), pr(10, "a"), pr(20, "b")], "main")
        self.assertEqual(result["order"], [10, 20, 30])
        self.assertEqual(result["cycles"], [])
        self.assertEqual(result["findings"], [])

    def test_dependency_chain(self):
        # The review-prs eval dependency-merge-order: #30 is stacked on #20, #20 declares #10.
        prs = [pr(30, "feature/search-ui", base="feature/search-api"),
               pr(20, "feature/search-api", declared=[10]),
               pr(10, "fix/database-indexes")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["order"], [10, 20, 30])
        self.assertEqual(result["depends_on"][30], [{"pr": 20, "kind": "base"}])
        self.assertEqual(result["depends_on"][20], [{"pr": 10, "kind": "declared"}])
        self.assertEqual(result["retarget"], {30: {"after_merge_of": 20, "new_base": "main"}})

    def test_dependency_beats_number_order(self):
        prs = [pr(1, "a", declared=[2]), pr(2, "b")]
        self.assertEqual(graph.merge_order(prs, "main")["order"], [2, 1])

    def test_extra_depends(self):
        prs = [pr(1, "a"), pr(2, "b")]
        result = graph.merge_order(prs, "main", [(1, 2)])
        self.assertEqual(result["order"], [2, 1])
        result = graph.merge_order(prs, "main", [(9, 2)])
        self.assertEqual(ids(result["findings"]), ["INV-DEPS-002"])

    def test_cycle_detection(self):
        prs = [pr(1, "a", declared=[2]), pr(2, "b", declared=[3]), pr(3, "c", declared=[1]),
               pr(4, "d", base="a"), pr(5, "e"), pr(6, "f", declared=[4])]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["cycles"], [[1, 2, 3]])
        self.assertEqual(result["blocked_by_cycle"], [4, 6])
        self.assertEqual(result["order"], [5])
        self.assertEqual(ids(result["findings"]),
                         ["INV-DELETE-001", "INV-CYCLE-001", "INV-CYCLE-002", "INV-CYCLE-002"])

    def test_base_branch_cycle(self):
        prs = [pr(1, "a", base="b"), pr(2, "b", base="a")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["cycles"], [[1, 2]])
        self.assertEqual(result["order"], [])

    def test_self_dependency_is_a_cycle(self):
        result = graph.merge_order([pr(7, "a", declared=[7]), pr(8, "b")], "main")
        self.assertEqual(result["cycles"], [[7]])
        self.assertEqual(result["order"], [8])

    def test_two_separate_cycles(self):
        prs = [pr(1, "a", declared=[2]), pr(2, "b", declared=[1]),
               pr(3, "c", declared=[4]), pr(4, "d", declared=[3])]
        self.assertEqual(graph.merge_order(prs, "main")["cycles"], [[1, 2], [3, 4]])

    def test_dependency_on_closed_pr_is_ignored(self):
        result = graph.merge_order([pr(5, "a", declared=[4])], "main")
        self.assertEqual(result["order"], [5])
        self.assertEqual(ids(result["findings"]), ["INV-DEPS-001"])

    def test_fork_head_does_not_provide_a_base(self):
        prs = [pr(1, "release", cross_repo=True), pr(2, "x", base="release")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["depends_on"][2], [])
        self.assertEqual(ids(result["findings"]), ["INV-BASE-001"])

    def test_release_pr_with_default_head_does_not_reorder(self):
        # A release PR (head main, base production) plus two PRs targeting main.
        prs = [pr(5, "main", base="production"), pr(12, "feat/a"), pr(14, "feat/b")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["order"], [5, 12, 14])
        self.assertEqual(result["retarget"], {})
        self.assertEqual(result["depends_on"], {5: [], 12: [], 14: []})
        self.assertEqual(result["cycles"], [])

    def test_release_pr_blocked_by_feature_prs_is_not_a_cycle(self):
        prs = [pr(5, "main", base="production", declared=[12, 14]), pr(12, "feat/a"), pr(14, "feat/b"),
               pr(20, "feat/c")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["cycles"], [])
        self.assertEqual(result["blocked_by_cycle"], [])
        self.assertEqual(result["order"], [12, 14, 5, 20])
        self.assertEqual(result["retarget"], {})

    def test_long_lived_branch_is_not_retargeted(self):
        # develop -> main (#5), with #7 and #8 both targeting develop.
        prs = [pr(5, "develop"), pr(7, "feat/a", base="develop"), pr(8, "feat/b", base="develop")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["retarget"], {})
        self.assertEqual([f["pr"] for f in result["findings"] if f["id"] == "INV-RETARGET-001"], [7, 8])
        # The order still waits for develop to merge first.
        self.assertEqual(result["order"], [5, 7, 8])

    def test_stack_retargets_to_the_providing_prs_base(self):
        # feat1 -> develop (#10), feat2 -> feat1 (#11): #11 moves to develop, not main.
        prs = [pr(10, "feat1", base="develop"), pr(11, "feat2", base="feat1")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["retarget"], {11: {"after_merge_of": 10, "new_base": "develop"}})
        self.assertEqual(result["order"], [10, 11])

    def test_deleting_a_base_branch_needs_the_user(self):
        # develop -> main (#10) and f1 -> develop (#11): merging #10 with --delete-branch
        # would delete develop and move #11 to main.
        prs = [pr(10, "develop"), pr(11, "f1", base="develop")]
        result = graph.merge_order(prs, "main")
        deletes = [f for f in result["findings"] if f["id"] == "INV-DELETE-001"]
        self.assertEqual([(f["pr"], f["dependants"], f["severity"]) for f in deletes], [(10, [11], "warning")])
        self.assertNotIn("develop", deletes[0]["message"])

    def test_no_delete_warning_without_dependants(self):
        result = graph.merge_order([pr(10, "develop"), pr(12, "x")], "main")
        self.assertNotIn("INV-DELETE-001", ids(result["findings"]))

    def test_transitive_stack_retargets_to_where_github_moves_it(self):
        # c -> b -> a -> main: #2 lands on main after #1, so #3 lands on main after #2.
        prs = [pr(1, "a"), pr(2, "b", base="a"), pr(3, "c", base="b")]
        result = graph.merge_order(prs, "main")
        self.assertEqual(result["order"], [1, 2, 3])
        self.assertEqual(result["retarget"], {2: {"after_merge_of": 1, "new_base": "main"},
                                              3: {"after_merge_of": 2, "new_base": "main"}})
        self.assertEqual([f["pr"] for f in result["findings"] if f["id"] == "INV-DELETE-001"], [1, 2])

    def test_several_providers_warn(self):
        prs = [pr(1, "shared"), pr(2, "shared", base="release"), pr(3, "x", base="shared")]
        result = graph.merge_order(prs, "main")
        self.assertNotIn(3, result["retarget"])
        self.assertIn("INV-RETARGET-001", ids(result["findings"]))

    def test_pr_targeting_default_never_gets_a_base_edge(self):
        # Even if another open PR somehow has the default branch as its head.
        prs = [pr(1, "main", base="release"), pr(2, "x")]
        self.assertEqual(graph.merge_order(prs, "main")["depends_on"][2], [])

    def test_incomplete_inventory_reports_unknown_dependency_distinctly(self):
        result = graph.merge_order([pr(5, "a", declared=[4])], "main", complete=False)
        self.assertEqual(ids(result["findings"]), ["INV-DEPS-003"])
        self.assertNotIn("not open", result["findings"][0]["message"])

    def test_unknown_base_warns(self):
        result = graph.merge_order([pr(1, "x", base="release/1.0")], "main")
        self.assertEqual(ids(result["findings"]), ["INV-BASE-001"])
        self.assertEqual(result["order"], [1])

    def test_long_chain_is_iterative(self):
        count = 3000
        prs = [pr(1, "b1")] + [pr(n, "b%d" % n, base="b%d" % (n - 1)) for n in range(2, count + 1)]
        result = graph.merge_order(list(reversed(prs)), "main")
        self.assertEqual(result["order"], list(range(1, count + 1)))
        ring = [pr(n, "r%d" % n, base="r%d" % (n % count + 1)) for n in range(1, count + 1)]
        self.assertEqual(len(graph.merge_order(ring, "main")["cycles"][0]), count)


if __name__ == "__main__":
    unittest.main()
