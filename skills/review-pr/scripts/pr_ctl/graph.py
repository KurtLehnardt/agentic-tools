"""Merge order for open PRs: a pure topological sort with cycle detection.

A PR depends on another open PR when:

- base: its base branch is the head branch of that PR (a stacked PR). Only
  same-repository PRs can provide a base, because a fork's head branch is not a
  branch of this repository. A PR that targets the default branch never gets a
  base edge, and a PR whose head is the default branch (a release PR such as
  main -> production) never provides one. This is the rule in review-prs
  Phase 1: "PRs targeting other PR branches must wait".
- declared: its body has a line such as "Depends on #12" or "Blocked by: PR #12,
  #14", or the caller passed ``--depends A:B``. Only PR numbers are extracted
  from the body; no other body text is used.

The order is Kahn's algorithm with ties broken by the lower PR number, so the
same input always gives the same order. PRs in a dependency cycle, and every PR
that depends on one of them, are left out of the order and reported.
"""

import heapq
import re

from pr_ctl.rules import finding

MAX_BODY_SCAN = 65536
_DECLARED_LINE_RE = re.compile(
    r"^[ \t>*_-]*(?:depends[ \t]+on|blocked[ \t]+by)[ \t]*:?[ \t]*(?P<refs>(?:(?:PR[ \t]*)?#[0-9]{1,10}[ \t,]*(?:and[ \t]+)?)+)",
    re.IGNORECASE | re.MULTILINE)
_REF_RE = re.compile(r"#([0-9]{1,10})")


def declared_dependencies(body):
    """PR numbers a body declares as dependencies, in first-seen order."""
    if not isinstance(body, str):
        return []
    out = []
    for match in _DECLARED_LINE_RE.finditer(body[:MAX_BODY_SCAN]):
        for ref in _REF_RE.findall(match.group("refs")):
            number = int(ref)
            if number > 0 and number not in out:
                out.append(number)
    return out


def _strongly_connected(nodes, graph):
    """Iterative Tarjan. Returns a list of components (sorted lists)."""
    index, low, on_stack = {}, {}, set()
    stack, components = [], []
    counter = [0]
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(graph[root]))]
        index[root] = low[root] = counter[0]
        counter[0] += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            node, children = work[-1]
            advanced = False
            for child in children:
                if child not in index:
                    index[child] = low[child] = counter[0]
                    counter[0] += 1
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(graph[child])))
                    advanced = True
                    break
                if child in on_stack:
                    low[node] = min(low[node], index[child])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(sorted(component))
    return components


def merge_order(prs, default_branch, extra_depends=(), complete=True):
    """Compute the merge order.

    ``prs``: list of dicts with number, base, head, cross_repo, declared (list of
    PR numbers). ``extra_depends``: (a, b) pairs meaning PR a depends on PR b.
    ``complete``: False when the inventory could not read every open PR, so a
    dependency on an unknown PR may be on an open PR that was not read.

    Returns a dict with ``order``, ``cycles``, ``blocked_by_cycle``,
    ``depends_on`` (number -> list of {"pr", "kind"}), ``retarget`` (number ->
    {"after_merge_of", "new_base"}: once the providing PR merges, this PR's
    base becomes the providing PR's base), and ``findings``.
    """
    numbers = sorted(p["number"] for p in prs)
    open_set = set(numbers)
    by_number = {p["number"]: p for p in prs}
    edges = {n: {} for n in numbers}  # a -> {b: kind}
    out = []

    heads = {}
    for p in prs:
        if not p.get("cross_repo") and p.get("head") != default_branch:
            heads.setdefault(p.get("head"), []).append(p["number"])

    targeting = {}
    for p in prs:
        targeting[p.get("base")] = targeting.get(p.get("base"), 0) + 1

    retarget = {}
    for n in numbers:
        p = by_number[n]
        if p.get("base") == default_branch:
            continue
        providers = [b for b in heads.get(p.get("base"), []) if b != n]
        for b in providers:
            edges[n][b] = "base"
        if len(providers) == 1 and targeting[p.get("base")] == 1:
            # A short-lived stacked branch: after the providing PR merges, this PR
            # moves to the providing PR's own base (GitHub does this itself when
            # the merged head branch is deleted).
            retarget[n] = {"after_merge_of": providers[0], "new_base": by_number[providers[0]].get("base")}
        elif providers:
            out.append(finding("INV-RETARGET-001", "warning",
                               "PR targets the head of another open PR that is shared with other PRs or "
                               "provided by several PRs, so it is likely long-lived. Do not retarget it; "
                               "ask the user.", pr=n, providers=providers))
        elif p.get("base") != default_branch:
            out.append(finding("INV-BASE-001", "warning",
                               "PR targets a branch that is neither the default branch nor the head of an "
                               "open PR.", pr=n))

    # A stack c -> b -> a -> main lands on main: when b merges it has already
    # moved to a's base, so a dependant moves to the provider's final base.
    def final_base(provider, start):
        seen = {start}
        current = provider
        while current in retarget and current not in seen:
            seen.add(current)
            current = retarget[current]["after_merge_of"]
        # A cycle (current already seen) falls back to the direct provider's base.
        return by_number[current].get("base") if current not in seen else by_number[provider].get("base")

    resolved = {n: final_base(move["after_merge_of"], n) for n, move in retarget.items()}
    for n, base in resolved.items():
        retarget[n]["new_base"] = base

    # Deleting a provider's head branch moves every PR based on it. Never do that silently.
    dependants = {}
    for n in numbers:
        for b, kind in edges[n].items():
            if kind == "base":
                dependants.setdefault(b, []).append(n)
    for b in sorted(dependants):
        out.append(finding("INV-DELETE-001", "warning",
                           "Other open PRs are based on this PR's head branch. Do not merge it with "
                           "--delete-branch without asking the user: deleting the branch moves those PRs "
                           "to this PR's base.", pr=b, dependants=sorted(dependants[b])))

    declared = [(n, d) for n in numbers for d in by_number[n].get("declared", [])]
    for a, b in list(declared) + list(extra_depends):
        if a not in open_set:
            out.append(finding("INV-DEPS-002", "warning",
                               "--depends names a PR that is not open; ignored.", pr=a, depends_on=b))
            continue
        if b not in open_set and not complete:
            out.append(finding("INV-DEPS-003", "warning",
                               "Declared dependency on a PR that was not read (more than 100 PRs are open); "
                               "it may still be open.", pr=a, depends_on=b))
            continue
        if b not in open_set:
            out.append(finding("INV-DEPS-001", "info",
                               "Declared dependency on a PR that is not open (merged, closed, or missing); "
                               "ignored.", pr=a, depends_on=b))
            continue
        edges[a].setdefault(b, "declared")

    graph = {n: sorted(edges[n]) for n in numbers}
    components = _strongly_connected(numbers, graph)
    cycles = [c for c in components if len(c) > 1 or c[0] in edges[c[0]]]
    in_cycle = {n for c in cycles for n in c}
    for c in sorted(cycles):
        out.append(finding("INV-CYCLE-001", "error",
                           "PRs depend on each other in a cycle; none of them can be ordered.", prs=c))

    # Everything that depends, directly or transitively, on a cycle member.
    reverse = {n: [] for n in numbers}
    for a in numbers:
        for b in graph[a]:
            reverse[b].append(a)
    blocked = set(in_cycle)
    frontier = list(in_cycle)
    while frontier:
        node = frontier.pop()
        for dependant in reverse[node]:
            if dependant not in blocked:
                blocked.add(dependant)
                frontier.append(dependant)
    blocked_only = sorted(blocked - in_cycle)
    for n in blocked_only:
        out.append(finding("INV-CYCLE-002", "error",
                           "PR depends on a PR in a dependency cycle and cannot be ordered.", pr=n))

    remaining = {n: sum(1 for b in graph[n] if b not in blocked) for n in numbers if n not in blocked}
    ready = [n for n, count in remaining.items() if count == 0]
    heapq.heapify(ready)
    order = []
    while ready:
        n = heapq.heappop(ready)
        order.append(n)
        for dependant in reverse[n]:
            if dependant in remaining:
                remaining[dependant] -= 1
                if remaining[dependant] == 0:
                    heapq.heappush(ready, dependant)

    depends_on = {n: [{"pr": b, "kind": edges[n][b]} for b in graph[n]] for n in numbers}
    return {"order": order, "cycles": sorted(cycles), "blocked_by_cycle": blocked_only,
            "depends_on": depends_on, "retarget": retarget, "findings": out}
