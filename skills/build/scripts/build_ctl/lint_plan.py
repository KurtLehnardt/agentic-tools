"""build-ctl lint-plan: mechanical checks on a /build plan.

Every rule here is taken from skills/build/SKILL.md. Finding ids are stable: a
rule keeps its id for the life of the v1 schema, and a new rule gets a new id.
The full catalogue, the input schemas, and the output schema are documented in
skills/build/references/build-ctl.md.

Two check sets exist. The "plan" phase runs on the Phase 1 plan steps before the
architect gate and checks only requirement coverage and dependency order. The
"manifest" phase runs on the Phase 4 task manifests and adds the file-ownership,
tier-floor, turn-budget, and concurrency checks, which only make sense for tasks.
"""

import hashlib
import json
import posixpath
import re

SCHEMA = "build-ctl/lint-plan/v1"
DEFAULT_MAX_CONCURRENT = 4
PHASES = ("plan", "manifest")
DEFAULT_PHASE = "manifest"

COMPLEXITIES = ("S", "M", "L", "XL")
# SKILL.md Phase 4: "Turn budget per worker: S=20, M=35, L=50, XL=70."
TURN_BUDGETS = {"S": 20, "M": 35, "L": 50, "XL": 70}
REQUIREMENT_TYPES = ("BINDING", "GUIDANCE")
REQUIREMENT_SCOPES = ("task", "integration")
FLOOR_TIERS = ("L", "XL")

# SKILL.md Phase 4 override: "anything touching authentication, authorization,
# secrets, payments, PII, or data migration is never below L, regardless of file
# count", plus the rubric's L row (auth, secrets, PII, money, permissions, schema
# migration). This is a keyword heuristic, not an exhaustive classifier. Matching
# is on whole words, or on consecutive words for multi-word terms, after splitting
# paths, punctuation, and camelCase, so "author" never matches "auth".
SENSITIVE_AREAS = (
    ("authentication", (
        "auth", "authn", "authenticate", "authenticated", "authenticating",
        "authentication", "login", "logins", "logout", "sign in", "signin",
        "password", "passwords", "passwd", "session", "sessions", "oauth", "oidc",
        "saml", "sso", "jwt", "jwts", "mfa", "totp")),
    ("authorization", (
        "authz", "authorize", "authorized", "authorizing", "authorization",
        "authorise", "authorised", "authorising", "authorisation", "rbac", "acl",
        "acls", "roles", "permission", "permissions", "privilege", "privileges")),
    ("secrets", (
        "secret", "secrets", "credential", "credentials", "apikey", "apikeys",
        "api key", "api keys", "private key", "access key")),
    ("payments", (
        "payment", "payments", "billing", "stripe", "checkout", "invoice",
        "invoices", "refund", "refunds", "money")),
    ("PII", ("pii", "ssn", "gdpr", "personal data")),
    ("data migration", (
        "migration", "migrations", "migrate", "migrates", "migrating", "alembic",
        "flyway", "liquibase", "schema prisma")),
)

# Rule catalogue: id -> (check, severity, phases). Order here is the report order.
_BOTH = ("plan", "manifest")
_MANIFEST = ("manifest",)
RULES = {
    "LP-COVERAGE-001": ("coverage", "error", _BOTH),        # requirement covered by no task
    "LP-COVERAGE-002": ("coverage", "error", _BOTH),        # task cites an unknown requirement
    "LP-COVERAGE-003": ("coverage", "error", _BOTH),        # task covers no requirement
    "LP-COVERAGE-004": ("coverage", "error", _BOTH),        # scope: task requirement deferred
    "LP-COVERAGE-005": ("coverage", "error", _BOTH),        # requirement both owned and deferred
    "LP-DEPS-001": ("dependencies", "error", _BOTH),        # depends_on names an unknown task
    "LP-DEPS-002": ("dependencies", "error", _BOTH),        # dependency cycle
    "LP-DEPS-003": ("dependencies", "error", _BOTH),        # forward reference
    "LP-OVERLAP-001": ("file-ownership", "error", _MANIFEST),   # EXCLUSIVE in two tasks
    "LP-OVERLAP-002": ("file-ownership", "error", _MANIFEST),   # EXCLUSIVE shared concurrently
    "LP-OVERLAP-003": ("file-ownership", "error", _MANIFEST),   # owned and shared by one task
    "LP-TIER-001": ("tier-floor", "error", _MANIFEST),      # sensitive file/description below L
    "LP-TIER-002": ("tier-floor", "warning", _MANIFEST),    # sensitive ledger text below L
    "LP-BUDGET-001": ("turn-budget", "error", _MANIFEST),   # budget differs from the tier's
    "LP-CONCURRENCY-001": ("concurrency", "warning", _MANIFEST),  # above the concurrency limit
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
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InputError("%s %s is not UTF-8" % (label, path))
    try:
        data = json.loads(text)
    except RecursionError:
        raise InputError("%s %s is nested too deeply to parse" % (label, path))
    except ValueError as exc:
        raise InputError("%s %s is not valid JSON: %s" % (label, path, exc))
    return raw, data


def _string_list(value, where):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise InputError("%s must be a list of non-empty strings" % where)
    return list(value)


def _normalise_path(path, where):
    """Return the repository-relative POSIX form of a manifest file path."""
    if "\\" in path:
        raise InputError("%s: %r uses a backslash; use / separators" % (where, path))
    if path.startswith("/"):
        raise InputError("%s: %r is absolute; use a repository-relative path" % (where, path))
    if ".." in path.split("/"):
        raise InputError("%s: %r contains a .. segment" % (where, path))
    normal = posixpath.normpath(path)
    if normal in (".", ""):
        raise InputError("%s: %r does not name a file" % (where, path))
    return normal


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
        where = "%s (%s)" % (where, tid)
        if row.get("complexity") not in COMPLEXITIES:
            raise InputError('%s "complexity" must be one of %s' % (where, ", ".join(COMPLEXITIES)))
        budget = row.get("turn_budget")
        if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 1):
            raise InputError('%s "turn_budget" must be a positive integer' % where)
        infra = row.get("infra", False)
        if not isinstance(infra, bool):
            raise InputError('%s "infra" must be true or false' % where)
        for key in ("description", "branch"):
            if key in row and not isinstance(row[key], str):
                raise InputError('%s "%s" must be a string' % (where, key))
        task = {
            "index": index,
            "task_id": tid,
            "complexity": row["complexity"],
            "turn_budget": budget,
            "infra": infra,
            "description": row.get("description", ""),
            "branch": row.get("branch", ""),
        }
        for key in ("requirements", "deferred_requirements", "depends_on"):
            task[key] = _string_list(row.get(key), '%s "%s"' % (where, key))
        for key in ("owned_files", "shared_files"):
            paths = _string_list(row.get(key), '%s "%s"' % (where, key))
            task[key] = [_normalise_path(p, '%s "%s"' % (where, key)) for p in paths]
        tasks.append(task)
    return tasks


# ------------------------------------------------------------------------- helpers

def _finding(rule_id, message, task=None, requirement=None, path=None):
    check, severity, _ = RULES[rule_id]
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
    return [w.lower() for w in _WORD_RE.findall(text)]


def _sensitive_area(text):
    """Return (area, term) for the first sensitive term in text, else None."""
    words = _words(text)
    single = set(words)
    joined = " " + " ".join(words) + " "
    for area, terms in SENSITIVE_AREAS:
        for term in terms:
            if (" " in term and (" " + term + " ") in joined) or term in single:
                return area, term
    return None


def _graph(tasks, by_id):
    """Adjacency list: task index -> indices of the known tasks it depends on."""
    return [[by_id[d]["index"] for d in _ordered_unique(t["depends_on"]) if d in by_id]
            for t in tasks]


def _strongly_connected(graph):
    """Tarjan's algorithm, iterative.

    Returns components as sorted index lists. A component is emitted only after
    every component it depends on, so the list is in dependency order.
    """
    index_of, low, on_stack = {}, {}, set()
    stack, components, counter = [], [], [0]

    for root in range(len(graph)):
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


def _is_cycle(component, graph):
    return len(component) > 1 or component[0] in graph[component[0]]


def _reachability(graph, components):
    """reach[i] = bitmask of task indices that task i depends on, transitively."""
    reach = [0] * len(graph)
    comp_of = {}
    for ci, component in enumerate(components):
        for member in component:
            comp_of[member] = ci
    for ci, component in enumerate(components):
        mask = 0
        for member in component:
            for dep in graph[member]:
                if comp_of[dep] != ci:
                    mask |= reach[dep] | (1 << dep)
        if _is_cycle(component, graph):
            for member in component:
                mask |= 1 << member
        for member in component:
            reach[member] = mask
    return reach


def _depends(reach, a, b):
    """True when task a depends on task b, directly or transitively."""
    return (reach[a] >> b) & 1 == 1


def _max_antichain(count, reach):
    """Largest set of mutually independent tasks (Dilworth via Konig).

    Requires an acyclic dependency graph. Iterative throughout, so plan size is
    not limited by the interpreter's recursion limit. Returns sorted indices.
    """
    # Bipartite edge u -> v when v (transitively) depends on u. Built from the set
    # bits of each reach mask, so the cost follows the closure, not count squared.
    succ = [[] for _ in range(count)]
    for v in range(count):
        mask = reach[v]
        while mask:
            low = mask & -mask
            succ[low.bit_length() - 1].append(v)
            mask ^= low
    match_right = [-1] * count
    match_left = [-1] * count

    def augment(root):
        visited = set()
        stack = [[root, 0]]
        via = []  # via[k] is the right vertex chosen by stack[k]
        while stack:
            frame = stack[-1]
            u, i = frame
            advanced = False
            while i < len(succ[u]):
                v = succ[u][i]
                i += 1
                if v in visited:
                    continue
                visited.add(v)
                frame[1] = i
                via.append(v)
                if match_right[v] == -1:
                    for (left, _), right in zip(stack, via):
                        match_right[right] = left
                        match_left[left] = right
                    return True
                stack.append([match_right[v], 0])
                advanced = True
                break
            if not advanced:
                stack.pop()
                if via:
                    via.pop()
        return False

    for u in range(count):
        augment(u)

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

def check_coverage(tasks, requirements, phase):
    findings = []
    rows = {r["id"]: r for r in requirements}
    covered = set()
    for task in tasks:
        tid = task["task_id"]
        owned = _ordered_unique(task["requirements"])
        deferred = _ordered_unique(task["deferred_requirements"])
        covered.update(owned)
        if not owned and not deferred and not (phase == "plan" and task["infra"]):
            if phase == "plan":
                advice = "mark it \"infra\": true if it is infrastructure, else delete it"
            else:
                advice = "fold it into a task that carries the requirement it enables"
            findings.append(_finding(
                "LP-COVERAGE-003",
                "Task %s carries no requirement IDs; %s." % (tid, advice), task=tid))
        for rid in _ordered_unique(owned + deferred):
            if rid not in rows:
                findings.append(_finding(
                    "LP-COVERAGE-002",
                    "Task %s cites %s, which is not in the requirements ledger." % (tid, rid),
                    task=tid, requirement=rid))
        for rid in deferred:
            if rid not in rows:
                continue
            if rid in owned:
                findings.append(_finding(
                    "LP-COVERAGE-005",
                    "Task %s lists %s in both requirements and deferred_requirements; "
                    "keep exactly one." % (tid, rid),
                    task=tid, requirement=rid))
            if rows[rid].get("scope") == "task":
                findings.append(_finding(
                    "LP-COVERAGE-004",
                    "Task %s defers %s, but the ledger gives it scope: task; only "
                    "scope: integration requirements may be deferred." % (tid, rid),
                    task=tid, requirement=rid))
            else:
                covered.add(rid)
    for req in requirements:
        if req["id"] not in covered:
            findings.append(_finding(
                "LP-COVERAGE-001",
                "Requirement %s is not covered by any task (requirements, or "
                "deferred_requirements for a scope: integration requirement)." % req["id"],
                requirement=req["id"]))
    return findings


def check_dependencies(tasks, by_id, graph, components):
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
    for component in components:
        if not _is_cycle(component, graph):
            continue
        names = [tasks[i]["task_id"] for i in component]
        if len(names) == 1:
            message = "Task %s depends on itself." % names[0]
        else:
            message = "Dependency cycle among tasks %s." % ", ".join(names)
        findings.append(_finding("LP-DEPS-002", message, task=names[0]))
    return findings


def check_overlap(tasks, reach):
    findings = []
    owners = {}
    for task in tasks:
        for path in _ordered_unique(task["owned_files"]):
            owners.setdefault(path, []).append(task)
        for path in _ordered_unique(task["shared_files"]):
            if path in task["owned_files"]:
                findings.append(_finding(
                    "LP-OVERLAP-003",
                    "Task %s lists %s in both owned_files and shared_files; keep it in "
                    "exactly one." % (task["task_id"], path),
                    task=task["task_id"], path=path))
    for path, owning in owners.items():
        if len(owning) > 1:
            findings.append(_finding(
                "LP-OVERLAP-001",
                "%s is EXCLUSIVE (owned_files) in more than one task: %s. Merge the "
                "steps that need it into one task."
                % (path, ", ".join(t["task_id"] for t in owning)),
                task=owning[0]["task_id"], path=path))

    def concurrent(a, b):
        return not _depends(reach, a["index"], b["index"]) and not _depends(reach, b["index"], a["index"])

    for task in tasks:
        for path in _ordered_unique(task["shared_files"]):
            for owner in owners.get(path, []):
                if owner is task or not concurrent(owner, task):
                    continue
                findings.append(_finding(
                    "LP-OVERLAP-002",
                    "%s is EXCLUSIVE to %s but listed in shared_files of %s, and the two "
                    "tasks can run concurrently (neither depends on the other). Order "
                    "them with depends_on, or merge them into one task."
                    % (path, owner["task_id"], task["task_id"]),
                    task=task["task_id"], path=path))
    return findings


def _floor_message(task, area, term, text):
    if len(text) > 80:
        text = text[:77] + "..."
    return ("Task %s is %s but touches %s (matched \"%s\" in %r); anything touching "
            "authentication, authorization, secrets, payments, PII, or data migration "
            "is never below L." % (task["task_id"], task["complexity"], area, term, text))


def check_tier_floor(tasks, requirement_rows):
    findings = []
    for task in tasks:
        if task["complexity"] in FLOOR_TIERS:
            continue
        # Errors: what the task itself touches.
        sources = [(task["description"], None), (task["branch"], None)]
        sources += [(p, p) for p in task["owned_files"] + task["shared_files"]]
        hit = None
        for text, path in sources:
            match = _sensitive_area(text)
            if match:
                hit = ("LP-TIER-001", match, text, path)
                break
        # Warnings: the text of the requirements the task implements here. Deferred
        # requirements are implemented at integration, so they are not scanned.
        if hit is None:
            for rid in _ordered_unique(task["requirements"]):
                row = requirement_rows.get(rid)
                if not row:
                    continue
                text = " ".join(str(row.get(k, "")) for k in ("requirement", "criterion"))
                match = _sensitive_area(text)
                if match:
                    hit = ("LP-TIER-002", match, text, None)
                    break
        if hit:
            rule_id, (area, term), text, path = hit
            findings.append(_finding(rule_id, _floor_message(task, area, term, text),
                                     task=task["task_id"], path=path))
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
    shown = ", ".join(names[:12]) + (", ..." if len(names) > 12 else "")
    return [_finding(
        "LP-CONCURRENCY-001",
        "%d tasks can run at the same time (%s), above the limit of %d; the rest wait "
        "for a free slot." % (len(names), shown, max_concurrent))]


# ---------------------------------------------------------------------------- run

def lint(tasks, requirements, max_concurrent=DEFAULT_MAX_CONCURRENT, phase=DEFAULT_PHASE):
    """Run the phase's checks and return the findings in stable report order."""
    if phase not in PHASES:
        raise InputError("phase must be one of %s" % ", ".join(PHASES))
    by_id = {t["task_id"]: t for t in tasks}
    requirement_rows = {r["id"]: r for r in requirements}
    graph = _graph(tasks, by_id)
    components = _strongly_connected(graph)

    findings = []
    findings += check_coverage(tasks, requirements, phase)
    findings += check_dependencies(tasks, by_id, graph, components)
    if phase == "manifest":
        reach = _reachability(graph, components)
        findings += check_overlap(tasks, reach)
        findings += check_tier_floor(tasks, requirement_rows)
        findings += check_turn_budget(tasks)
        if not any(_is_cycle(c, graph) for c in components):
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


def run(plan_path, requirements_path, max_concurrent=DEFAULT_MAX_CONCURRENT, phase=DEFAULT_PHASE):
    """Load both inputs, lint, and return the v1 report. Raises InputError."""
    plan_raw, plan_data = _read_json(plan_path, "plan")
    _, ledger_data = _read_json(requirements_path, "requirements ledger")
    requirements = parse_ledger(ledger_data)
    tasks = parse_plan(plan_data)
    findings = lint(tasks, requirements, max_concurrent=max_concurrent, phase=phase)
    errors = sum(1 for f in findings if f["severity"] == "error")
    return {
        "schema": SCHEMA,
        "phase": phase,
        "plan_sha256": hashlib.sha256(plan_raw).hexdigest(),
        "ok": errors == 0,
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
    scope = "%s phase, %d tasks, %d requirements" % (report["phase"], s["tasks"], s["requirements"])
    if not report["findings"]:
        return "build-ctl lint-plan: clean (%s)\n" % scope
    lines = ["build-ctl lint-plan: %d error(s), %d warning(s) (%s)"
             % (s["errors"], s["warnings"], scope)]
    for f in report["findings"]:
        subject = f["task"] or f["requirement"] or "-"
        lines.append("%-7s %-18s %-8s %s" % (f["severity"].upper(), f["id"], subject, f["message"]))
    return "\n".join(lines) + "\n"
