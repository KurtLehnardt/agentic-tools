"""build-ctl lint-plan: mechanical checks on a /build plan.

Every rule here is taken from skills/build/SKILL.md. Finding ids are stable: a
rule keeps its id for the life of the v1 schema, and a new rule gets a new id.
The full catalogue, the input schemas, and the output schema are documented in
skills/build/references/build-ctl.md.
"""

import hashlib
import json
import re

SCHEMA = "build-ctl/lint-plan/v1"
DEFAULT_MAX_CONCURRENT = 4

COMPLEXITIES = ("S", "M", "L", "XL")
# SKILL.md Phase 4: "Turn budget per worker: S=20, M=35, L=50, XL=70."
TURN_BUDGETS = {"S": 20, "M": 35, "L": 50, "XL": 70}
REQUIREMENT_TYPES = ("BINDING", "GUIDANCE")
REQUIREMENT_SCOPES = ("task", "integration")

# SKILL.md Phase 4 override: "anything touching authentication, authorization,
# secrets, payments, PII, or data migration is never below L, regardless of file
# count." Each area maps to the word forms that name it. Matching is on whole
# words after splitting paths, punctuation, and camelCase, so "author" never
# matches "auth".
SENSITIVE_AREAS = (
    ("authentication", ("auth", "authn", "authenticate", "authenticated",
                        "authenticating", "authentication")),
    ("authorization", ("authz", "authorize", "authorized", "authorizing", "authorization",
                       "authorise", "authorised", "authorising", "authorisation")),
    ("secrets", ("secret", "secrets")),
    ("payments", ("payment", "payments")),
    ("PII", ("pii",)),
    ("data migration", ("migration", "migrations", "migrate", "migrates", "migrating")),
)
FLOOR_TIERS = ("L", "XL")

# Rule catalogue: id -> (check, severity). Order here is the report order.
RULES = {
    "LP-COVERAGE-001": ("coverage", "error"),     # requirement covered by no task
    "LP-COVERAGE-002": ("coverage", "error"),     # task cites an unknown requirement
    "LP-COVERAGE-003": ("coverage", "error"),     # task covers no requirement
    "LP-DEPS-001": ("dependencies", "error"),     # depends_on names an unknown task
    "LP-DEPS-002": ("dependencies", "error"),     # dependency cycle
    "LP-DEPS-003": ("dependencies", "error"),     # forward reference
    "LP-OVERLAP-001": ("file-ownership", "error"),  # file EXCLUSIVE to more than one task
    "LP-OVERLAP-002": ("file-ownership", "error"),  # EXCLUSIVE file shared by a concurrent task
    "LP-TIER-001": ("tier-floor", "error"),       # sensitive task below L
    "LP-BUDGET-001": ("turn-budget", "error"),    # declared budget differs from the tier's
    "LP-CONCURRENCY-001": ("concurrency", "warning"),  # more concurrent tasks than the limit
}
_RULE_ORDER = {rule_id: index for index, rule_id in enumerate(RULES)}


class InputError(Exception):
    """The input cannot be judged. The CLI maps this to exit code 2."""


# --------------------------------------------------------------------------- input

def _read_json(path, label):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise InputError("cannot read %s %s: %s" % (label, path, exc.strerror or exc))
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise InputError("%s %s is not UTF-8" % (label, path))
    except ValueError as exc:
        raise InputError("%s %s is not valid JSON: %s" % (label, path, exc))
    return raw, data


def _string_list(value, where):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise InputError("%s must be a list of non-empty strings" % where)
    return list(value)


def parse_ledger(data):
    """Validate a ledger document and return its requirements, in order."""
    if not isinstance(data, dict) or not isinstance(data.get("requirements"), list):
        raise InputError('ledger must be an object with a "requirements" list')
    requirements = []
    seen = set()
    for index, row in enumerate(data["requirements"]):
        where = "requirements[%d]" % index
        if not isinstance(row, dict):
            raise InputError("%s must be an object" % where)
        rid = row.get("id")
        if not isinstance(rid, str) or not rid:
            raise InputError('%s needs a non-empty string "id"' % where)
        if rid in seen:
            raise InputError("%s: duplicate requirement id %s" % (where, rid))
        seen.add(rid)
        for key in ("requirement", "criterion"):
            if key in row and not isinstance(row[key], str):
                raise InputError('%s "%s" must be a string' % (where, key))
        if "type" in row and row["type"] not in REQUIREMENT_TYPES:
            raise InputError('%s "type" must be one of %s' % (where, ", ".join(REQUIREMENT_TYPES)))
        if "scope" in row and row["scope"] not in REQUIREMENT_SCOPES:
            raise InputError('%s "scope" must be one of %s' % (where, ", ".join(REQUIREMENT_SCOPES)))
        requirements.append(row)
    return requirements


def parse_plan(data):
    """Validate a plan document and return its tasks, in plan order."""
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise InputError('plan must be an object with a "tasks" list')
    tasks = []
    seen = set()
    for index, row in enumerate(data["tasks"]):
        where = "tasks[%d]" % index
        if not isinstance(row, dict):
            raise InputError("%s must be an object" % where)
        tid = row.get("task_id")
        if not isinstance(tid, str) or not tid:
            raise InputError('%s needs a non-empty string "task_id"' % where)
        if tid in seen:
            raise InputError("%s: duplicate task_id %s" % (where, tid))
        seen.add(tid)
        if row.get("complexity") not in COMPLEXITIES:
            raise InputError('%s (%s) "complexity" must be one of %s'
                             % (where, tid, ", ".join(COMPLEXITIES)))
        budget = row.get("turn_budget")
        if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 1):
            raise InputError('%s (%s) "turn_budget" must be a positive integer' % (where, tid))
        for key in ("description", "branch"):
            if key in row and not isinstance(row[key], str):
                raise InputError('%s (%s) "%s" must be a string' % (where, tid, key))
        task = {
            "index": index,
            "task_id": tid,
            "complexity": row["complexity"],
            "turn_budget": budget,
            "description": row.get("description", ""),
            "branch": row.get("branch", ""),
        }
        for key in ("requirements", "deferred_requirements", "owned_files",
                    "shared_files", "depends_on"):
            task[key] = _string_list(row.get(key), '%s (%s) "%s"' % (where, tid, key))
        tasks.append(task)
    return tasks


# ------------------------------------------------------------------------- helpers

def _finding(rule_id, message, task=None, requirement=None, path=None):
    check, severity = RULES[rule_id]
    return {
        "id": rule_id,
        "severity": severity,
        "check": check,
        "task": task,
        "requirement": requirement,
        "message": message,
        "path": path,
    }


def _ordered_unique(items):
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


_WORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")


def _words(text):
    return {w.lower() for w in _WORD_RE.findall(text)}


def _sensitive_area(text):
    words = _words(text)
    for area, forms in SENSITIVE_AREAS:
        for form in forms:
            if form in words:
                return area, form
    return None


def _reachability(tasks, by_id):
    """reach[i] = indices of tasks that task i depends on, transitively."""
    direct = [[by_id[d]["index"] for d in t["depends_on"] if d in by_id] for t in tasks]
    reach = []
    for start in range(len(tasks)):
        seen = set()
        stack = list(direct[start])
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(direct[node])
        reach.append(seen)
    return reach


def _strongly_connected(tasks, by_id):
    """Tarjan's algorithm, iterative. Returns components as lists of indices."""
    graph = [[by_id[d]["index"] for d in t["depends_on"] if d in by_id] for t in tasks]
    index_of, low, on_stack = {}, {}, set()
    stack, components, counter = [], [], [0]

    for root in range(len(tasks)):
        if root in index_of:
            continue
        work = [(root, 0)]
        while work:
            node, child = work.pop()
            if child == 0:
                index_of[node] = low[node] = counter[0]
                counter[0] += 1
                stack.append(node)
                on_stack.add(node)
            recurse = False
            for pos in range(child, len(graph[node])):
                nxt = graph[node][pos]
                if nxt not in index_of:
                    work.append((node, pos + 1))
                    work.append((nxt, 0))
                    recurse = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index_of[nxt])
            if recurse:
                continue
            if low[node] == index_of[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(sorted(component))
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return components


def _max_antichain(count, reach):
    """Largest set of mutually independent tasks (Dilworth via Konig).

    Requires an acyclic dependency graph. Returns sorted task indices.
    """
    # Bipartite edge u -> v when v (transitively) depends on u.
    succ = [[v for v in range(count) if u in reach[v]] for u in range(count)]
    match_right = [-1] * count
    match_left = [-1] * count

    def augment(u, visited):
        for v in succ[u]:
            if v in visited:
                continue
            visited.add(v)
            if match_right[v] == -1 or augment(match_right[v], visited):
                match_right[v] = u
                match_left[u] = v
                return True
        return False

    for u in range(count):
        augment(u, set())

    # Konig: Z = vertices reachable by alternating paths from unmatched left vertices.
    z_left = {u for u in range(count) if match_left[u] == -1}
    z_right = set()
    frontier = list(z_left)
    while frontier:
        u = frontier.pop()
        for v in succ[u]:
            if v in z_right:
                continue
            z_right.add(v)
            w = match_right[v]
            if w != -1 and w not in z_left:
                z_left.add(w)
                frontier.append(w)
    # Minimum vertex cover = (L - Z) + (R & Z); the antichain avoids it on both sides.
    return [x for x in range(count) if x in z_left and x not in z_right]


# -------------------------------------------------------------------------- checks

def check_coverage(tasks, requirements):
    findings = []
    known = {r["id"] for r in requirements}
    covered = set()
    for task in tasks:
        cited = task["requirements"] + task["deferred_requirements"]
        covered.update(cited)
        if not cited:
            findings.append(_finding(
                "LP-COVERAGE-003",
                "Task %s carries no requirement IDs; a task covering none must be merged "
                "into another task or deleted." % task["task_id"],
                task=task["task_id"]))
        for rid in _ordered_unique(cited):
            if rid not in known:
                findings.append(_finding(
                    "LP-COVERAGE-002",
                    "Task %s cites %s, which is not in the requirements ledger."
                    % (task["task_id"], rid),
                    task=task["task_id"], requirement=rid))
    for req in requirements:
        if req["id"] not in covered:
            findings.append(_finding(
                "LP-COVERAGE-001",
                "Requirement %s is not covered by any task (requirements or "
                "deferred_requirements)." % req["id"],
                requirement=req["id"]))
    return findings


def check_dependencies(tasks, by_id):
    findings = []
    for task in tasks:
        for dep in _ordered_unique(task["depends_on"]):
            if dep not in by_id:
                findings.append(_finding(
                    "LP-DEPS-001",
                    "Task %s depends on %s, which is not a task in the plan."
                    % (task["task_id"], dep),
                    task=task["task_id"]))
            elif by_id[dep]["index"] > task["index"]:
                findings.append(_finding(
                    "LP-DEPS-003",
                    "Task %s depends on %s, which is scheduled after it in the plan."
                    % (task["task_id"], dep),
                    task=task["task_id"]))
    for component in _strongly_connected(tasks, by_id):
        first = tasks[component[0]]
        if len(component) == 1 and first["task_id"] not in first["depends_on"]:
            continue
        names = [tasks[i]["task_id"] for i in component]
        if len(names) == 1:
            message = "Task %s depends on itself." % names[0]
        else:
            message = "Dependency cycle among tasks %s." % ", ".join(names)
        findings.append(_finding("LP-DEPS-002", message, task=first["task_id"]))
    return findings


def check_overlap(tasks, reach):
    findings = []
    owners = {}
    for task in tasks:
        for path in _ordered_unique(task["owned_files"]):
            owners.setdefault(path, []).append(task)
    for path, owning in owners.items():
        if len(owning) > 1:
            findings.append(_finding(
                "LP-OVERLAP-001",
                "%s is EXCLUSIVE (owned_files) in more than one task: %s. An EXCLUSIVE "
                "file has exactly one owner; classify it SHARED with a protocol instead."
                % (path, ", ".join(t["task_id"] for t in owning)),
                task=owning[0]["task_id"], path=path))

    def concurrent(a, b):
        return a["index"] not in reach[b["index"]] and b["index"] not in reach[a["index"]]

    for task in tasks:
        for path in _ordered_unique(task["shared_files"]):
            for owner in owners.get(path, []):
                if owner is task or not concurrent(owner, task):
                    continue
                findings.append(_finding(
                    "LP-OVERLAP-002",
                    "%s is EXCLUSIVE to %s but listed in shared_files of %s, and the two "
                    "tasks can run concurrently (neither depends on the other)."
                    % (path, owner["task_id"], task["task_id"]),
                    task=task["task_id"], path=path))
    return findings


def check_tier_floor(tasks, requirement_rows):
    findings = []
    for task in tasks:
        if task["complexity"] in FLOOR_TIERS:
            continue
        sources = [(task["description"], None), (task["branch"], None)]
        sources += [(p, p) for p in task["owned_files"] + task["shared_files"]]
        for rid in task["requirements"] + task["deferred_requirements"]:
            row = requirement_rows.get(rid)
            if row:
                text = " ".join(str(row.get(k, "")) for k in ("requirement", "criterion"))
                sources.append((text, None))
        for text, path in sources:
            hit = _sensitive_area(text)
            if hit:
                area, word = hit
                if len(text) > 80:
                    text = text[:77] + "..."
                findings.append(_finding(
                    "LP-TIER-001",
                    "Task %s is %s but touches %s (matched \"%s\" in %r); anything touching "
                    "authentication, authorization, secrets, payments, PII, or data "
                    "migration is never below L." % (task["task_id"], task["complexity"],
                                                     area, word, text),
                    task=task["task_id"], path=path))
                break
    return findings


def check_turn_budget(tasks):
    findings = []
    for task in tasks:
        expected = TURN_BUDGETS[task["complexity"]]
        if task["turn_budget"] is not None and task["turn_budget"] != expected:
            findings.append(_finding(
                "LP-BUDGET-001",
                "Task %s is %s with turn_budget %d; the %s budget is %d."
                % (task["task_id"], task["complexity"], task["turn_budget"],
                   task["complexity"], expected),
                task=task["task_id"]))
    return findings


def check_concurrency(tasks, reach, max_concurrent):
    antichain = _max_antichain(len(tasks), reach)
    if len(antichain) <= max_concurrent:
        return []
    names = [tasks[i]["task_id"] for i in antichain]
    return [_finding(
        "LP-CONCURRENCY-001",
        "%d tasks can run at the same time (%s), above the limit of %d; the rest wait "
        "for a free slot." % (len(names), ", ".join(names), max_concurrent),
        task=names[0])]


# ---------------------------------------------------------------------------- run

def lint(tasks, requirements, max_concurrent=DEFAULT_MAX_CONCURRENT):
    """Run every check and return the findings in stable report order."""
    by_id = {t["task_id"]: t for t in tasks}
    requirement_rows = {r["id"]: r for r in requirements}
    reach = _reachability(tasks, by_id)

    findings = []
    findings += check_coverage(tasks, requirements)
    deps = check_dependencies(tasks, by_id)
    findings += deps
    findings += check_overlap(tasks, reach)
    findings += check_tier_floor(tasks, requirement_rows)
    findings += check_turn_budget(tasks)
    has_cycle = any(f["id"] == "LP-DEPS-002" for f in deps)
    if not has_cycle:
        # Width is only defined on an acyclic plan; a cycle is already an error.
        findings += check_concurrency(tasks, reach, max_concurrent)

    task_order = {t["task_id"]: t["index"] for t in tasks}
    req_order = {r["id"]: i for i, r in enumerate(requirements)}

    def key(f):
        return (_RULE_ORDER[f["id"]],
                task_order.get(f["task"], -1),
                req_order.get(f["requirement"], len(req_order)),
                f["path"] or "",
                f["message"])

    return sorted(findings, key=key)


def run(plan_path, requirements_path, max_concurrent=DEFAULT_MAX_CONCURRENT):
    """Load both inputs, lint, and return the v1 report. Raises InputError."""
    plan_raw, plan_data = _read_json(plan_path, "plan")
    _, ledger_data = _read_json(requirements_path, "requirements ledger")
    requirements = parse_ledger(ledger_data)
    tasks = parse_plan(plan_data)
    findings = lint(tasks, requirements, max_concurrent=max_concurrent)
    errors = sum(1 for f in findings if f["severity"] == "error")
    return {
        "schema": SCHEMA,
        "plan_sha256": hashlib.sha256(plan_raw).hexdigest(),
        "ok": not findings,
        "findings": findings,
        "summary": {
            "tasks": len(tasks),
            "requirements": len(requirements),
            "errors": errors,
            "warnings": len(findings) - errors,
        },
    }


def render_text(report):
    s = report["summary"]
    scope = "%d tasks, %d requirements" % (s["tasks"], s["requirements"])
    if report["ok"]:
        return "build-ctl lint-plan: clean (%s)\n" % scope
    lines = ["build-ctl lint-plan: %d error(s), %d warning(s) (%s)"
             % (s["errors"], s["warnings"], scope)]
    for f in report["findings"]:
        subject = f["task"] or f["requirement"] or "-"
        lines.append("%-7s %-18s %-8s %s" % (f["severity"].upper(), f["id"], subject, f["message"]))
    return "\n".join(lines) + "\n"
