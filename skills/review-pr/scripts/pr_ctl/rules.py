"""Pure decision functions for pr-ctl. No I/O and no process calls.

Each function takes plain data (already parsed from gh JSON or a findings file)
and returns plain data. The rules are literal ports of the prose they replace:

- preflight:        skills/review-pr/SKILL.md Step 1
- findings filter:  skills/review-pr/SKILL.md Steps 3 and 4
- ci gate:          skills/release/SKILL.md Phase 1 "CI gate"
- merge method:     skills/review-pr/SKILL.md Step 7 and skills/release/SKILL.md Phase 2
- threshold:        skills/review-prs/SKILL.md Phase 0 and Phase 2

Tool finding messages never contain PR-derived text (titles, branch names, check
names, review text). Such values go in their own fields, which the report lists
as untrusted.
"""

import math
import re

from pr_ctl.validate import InputError

# ---------------------------------------------------------------------------
# Shared helpers


def finding(rule_id, severity, message, **context):
    item = {"id": rule_id, "severity": severity, "message": message}
    item.update(context)
    return item


def has_errors(findings):
    return any(f["severity"] == "error" for f in findings)


# ---------------------------------------------------------------------------
# Severities (review-pr: "Severity order, highest first: critical, high, medium,
# low, nit. nit is always below every valid --min value.")

SEVERITIES = ("critical", "high", "medium", "low", "nit")
MIN_CHOICES = ("critical", "high", "medium", "low")
DEFAULT_MIN = "medium"
_RANK = {name: len(SEVERITIES) - i for i, name in enumerate(SEVERITIES)}


def severity_at_or_above(severity, minimum):
    if minimum not in MIN_CHOICES:
        raise InputError("--min must be one of %s, got %r" % (", ".join(MIN_CHOICES), minimum))
    return _RANK[severity] >= _RANK[minimum]


# ---------------------------------------------------------------------------
# findings filter

# Accepted location forms (the file is any non-empty text without a newline):
#   path:41  path:L41  path#L41  path:41-52 (hyphen, en dash, or em dash)
#   path:41,52  path:41:7 (line:col)  path#L41-L52
# The location is normalised to "path:41", the first line.
LOCATION_RE = re.compile(
    "\\A(?P<file>[^\\r\\n]*?\\S)(?::L?|#L)(?P<line>[1-9][0-9]{0,8})"
    "(?:\\s*(?:[-,:\u2013\u2014])\\s*L?[0-9]{1,9})?\\Z")
LINE_RE = re.compile(r"\A[1-9][0-9]{0,8}\Z")
MAX_FINDINGS = 10000
SCENARIO_KEYS = ("scenario", "failure_scenario", "description")


def _location(item):
    """Return "file:line" for a finding, or None when it has no usable location.

    A malformed ``location`` falls back to separate ``file`` and ``line`` fields.
    """
    loc = item.get("location")
    if isinstance(loc, str):
        match = LOCATION_RE.match(loc.strip())
        if match:
            return "%s:%s" % (match.group("file"), match.group("line"))
    path, line = item.get("file"), item.get("line")
    if isinstance(path, str) and path.strip() and "\n" not in path and "\r" not in path:
        if isinstance(line, bool):
            return None
        if isinstance(line, int) and line >= 1:
            return "%s:%d" % (path.strip(), line)
        if isinstance(line, str) and LINE_RE.match(line.strip().lstrip("L")):
            return "%s:%s" % (path.strip(), line.strip().lstrip("L"))
    return None


def _scenario(item):
    """The failure scenario under its own key or an accepted alias, or None."""
    for key in SCENARIO_KEYS:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def parse_findings_document(data):
    """Validate the envelope and each finding's severity. Return the list.

    Raises InputError (exit 2) for a schema violation: the top level is not an
    object with a "findings" list, an entry is not an object, or an entry's
    severity is missing or not one of the five categories. A severity is a
    category, so a numeric score is a schema violation.
    """
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise InputError('findings file must be a JSON object with a "findings" list')
    items = data["findings"]
    if len(items) > MAX_FINDINGS:
        raise InputError("findings file has more than %d findings" % MAX_FINDINGS)
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise InputError("findings[%d] is not an object" % index)
        severity = item.get("severity")
        if not isinstance(severity, str) or severity not in SEVERITIES:
            raise InputError("findings[%d].severity must be one of %s" % (index, ", ".join(SEVERITIES)))
        if "id" in item and not isinstance(item["id"], str):
            raise InputError("findings[%d].id must be a string" % index)
    return items


def filter_findings(items, minimum=DEFAULT_MIN):
    """Split validated findings into kept, skipped, and dropped.

    - dropped: no usable file:line, or no failure scenario ("A finding without a
      failure scenario is discarded."). Dropping wins over the severity filter,
      but a dropped finding at or above --min adds the error FF-DROP-003, so a
      formatting slip can never make the PR look clean.
    - kept: at or above --min. These must be fixed.
    - skipped: below --min. Reported, not fixed.

    Each finding gets a stable id: its own "id" when it has one, else F-<n> from
    its 1-based position in the input.
    """
    if minimum not in MIN_CHOICES:
        raise InputError("--min must be one of %s, got %r" % (", ".join(MIN_CHOICES), minimum))
    kept, skipped, dropped, notes = [], [], [], []
    for index, item in enumerate(items):
        fid = item.get("id") or "F-%03d" % (index + 1)
        out = dict(item)
        out["id"] = fid
        location = _location(item)
        scenario = _scenario(item)
        reasons = []
        if location is None:
            reasons.append("FF-DROP-001")
            notes.append(finding("FF-DROP-001", "warning",
                                 "Finding has no file:line location and was discarded.", finding_id=fid))
        if scenario is None:
            reasons.append("FF-DROP-002")
            notes.append(finding("FF-DROP-002", "warning",
                                 "Finding has no failure scenario and was discarded.", finding_id=fid))
        in_scope = severity_at_or_above(item["severity"], minimum)
        if reasons:
            out["dropped_because"] = reasons
            out["at_or_above_min"] = in_scope
            dropped.append(out)
            if in_scope:
                notes.append(finding("FF-DROP-003", "error",
                                     "A finding at or above --min was discarded for a missing location or "
                                     "scenario. Send it back to the critic to restate; do not treat the PR "
                                     "as clean.", finding_id=fid, severity_of_finding=item["severity"]))
            continue
        if "location" in item:
            # Keep the critic's original text (for example a range) next to the normalised form.
            out["location_raw"] = item["location"]
        out["location"] = location
        out["scenario"] = scenario
        if in_scope:
            kept.append(out)
        else:
            skipped.append(out)
    return {"kept": kept, "skipped": skipped, "dropped": dropped, "findings": notes}


# ---------------------------------------------------------------------------
# preflight (review-pr Step 1)


def _is_bot(login):
    return isinstance(login, str) and login.endswith("[bot]")


def active_changes_requested(reviews):
    """Logins whose latest decisive review is CHANGES_REQUESTED.

    A review is decisive when its state is APPROVED, CHANGES_REQUESTED, or
    DISMISSED. COMMENTED and PENDING reviews do not change a reviewer's
    standing. Reviews are taken in list order (gh returns them oldest first),
    so a later APPROVED or DISMISSED review clears an earlier request. Logins
    ending in "[bot]" are not human.

    Limit: ``gh pr view --json reviews`` gives only the login, and bot apps
    usually appear without the "[bot]" suffix there (for example
    "coderabbitai"). Such a bot's request is therefore treated as human. That
    errs toward refusing, and the user can tell the skill to proceed.
    """
    latest = {}
    for review in reviews or []:
        if not isinstance(review, dict):
            continue
        author = review.get("author") or {}
        login = author.get("login") if isinstance(author, dict) else None
        state = review.get("state")
        if not isinstance(login, str) or _is_bot(login):
            continue
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = state
    return sorted(login for login, state in latest.items() if state == "CHANGES_REQUESTED")


def preflight(pr):
    """Apply review-pr Step 1 to a ``gh pr view --json`` object.

    Errors stop the run: PF-STATE-001 (closed or merged; not overridable),
    PF-DRAFT-001 and PF-REVIEW-001 (refuse unless the user explicitly told you
    to proceed; overridable). Warnings and info do not stop it.
    """
    out = []
    number = pr.get("number")
    state = pr.get("state")
    if state != "OPEN":
        out.append(finding("PF-STATE-001", "error",
                           "PR is not open (state %s). Stop and report." % _enum(state),
                           pr=number, overridable=False))
    if pr.get("isDraft") is True:
        out.append(finding("PF-DRAFT-001", "error",
                           "PR is a draft. Refuse unless the user explicitly said to proceed.",
                           pr=number, overridable=True))
    humans = active_changes_requested(pr.get("reviews"))
    if pr.get("reviewDecision") == "CHANGES_REQUESTED" or humans:
        out.append(finding("PF-REVIEW-001", "error",
                           "A reviewer has an active CHANGES_REQUESTED review. Refuse unless the "
                           "user explicitly said to proceed.",
                           pr=number, overridable=True, reviewers=humans))
    mergeable = pr.get("mergeable")
    if state != "OPEN":
        return out
    if mergeable == "CONFLICTING":
        out.append(finding("PF-MERGEABLE-001", "warning",
                           "PR conflicts with its base. Step 2 must bring the branch up to date.", pr=number))
    elif mergeable != "MERGEABLE":
        out.append(finding("PF-MERGEABLE-002", "info",
                           "GitHub has not computed mergeability yet (%s). Check again after Step 2."
                           % _enum(mergeable), pr=number))
    return out


def _enum(value):
    """Render a GitHub enum for a message, refusing anything that is not one."""
    if isinstance(value, str) and re.match(r"\A[A-Z_]{1,40}\Z", value):
        return value
    return "UNKNOWN"


# ---------------------------------------------------------------------------
# CI gate (release Phase 1)

PASSING_CONCLUSIONS = ("success", "neutral", "skipped")


def ci_gate(check_runs, statuses):
    """Decide the CI gate for one commit from its check runs and commit statuses.

    Rules, literal from release Phase 1:
    1. A completed check run must conclude success, neutral, or skipped. A
       commit status must be success. Anything else fails, reported by name.
    2. A check run that is not completed, or a status that is pending, means
       wait. Pending is neither green nor red.
    3. No check runs and no statuses at all means the commit has no CI: warn.

    A failure wins over pending (rule 1 says any other completed result stops
    the release). Returns (verdict, findings, counts) where verdict is one of
    pass, fail, pending, none.
    """
    failing, pending, passing = [], [], []
    for run in check_runs:
        name = run.get("name")
        status = run.get("status")
        conclusion = run.get("conclusion")
        if status != "completed":
            pending.append({"kind": "check_run", "name": name, "status": status, "conclusion": conclusion})
        elif conclusion in PASSING_CONCLUSIONS:
            passing.append({"kind": "check_run", "name": name, "status": status, "conclusion": conclusion})
        else:
            failing.append({"kind": "check_run", "name": name, "status": status, "conclusion": conclusion})
    for st in statuses:
        name = st.get("context")
        state = st.get("state")
        entry = {"kind": "status", "name": name, "state": state}
        if state == "success":
            passing.append(entry)
        elif state == "pending":
            pending.append(entry)
        else:
            failing.append(entry)

    out = []
    for entry in failing:
        out.append(finding("CI-FAIL-001", "error", "A check did not pass. Stop and report it by name.", check=entry))
    for entry in pending:
        out.append(finding("CI-PENDING-001", "warning",
                           "A check is still running. Wait and poll again.", check=entry))
    if failing:
        verdict = "fail"
    elif pending:
        verdict = "pending"
    elif passing:
        verdict = "pass"
    else:
        verdict = "none"
        out.append(finding("CI-NONE-001", "warning",
                           "The commit has no check runs and no statuses. Nothing gates it: warn the user, "
                           "then run the project's local test command if one exists."))
    counts = {"check_runs": len(check_runs), "statuses": len(statuses),
              "passing": len(passing), "pending": len(pending), "failing": len(failing)}
    return verdict, out, counts


CI_ACTIONS = {"pass": "proceed", "fail": "stop", "pending": "wait", "none": "warn_then_local_tests"}


# ---------------------------------------------------------------------------
# merge method (review-pr Step 7.3, release Phase 2)

METHODS = ("squash", "merge", "rebase")
_SQUASH_SUBJECT_RE = re.compile(r"\(#[1-9][0-9]{0,9}\)\s*\Z")
# GitHub is the committer of every commit its merge button creates.
GITHUB_COMMITTER = ("GitHub", "noreply@github.com")


FIRST_PARENT_LIMIT = 30
# Fewer classified commits than this (for allowed methods) is too little
# evidence to pick between several allowed methods; the result is indeterminate.
MIN_CLASSIFIED = 5


def first_parent_chain(target_oid, nodes, limit=FIRST_PARENT_LIMIT):
    """Walk the first-parent chain from ``target_oid`` through ``nodes``.

    ``nodes`` is GraphQL commit history in git-log order, which also contains
    commits from PR branches reached through a merge commit's second parent.
    Only commits on the first-parent chain were made on the default branch, so
    only they say how PRs were merged. Returns up to ``limit`` nodes, newest
    first, and stops at a commit outside ``nodes`` or at a repeat.
    """
    by_oid = {}
    for node in nodes or []:
        if isinstance(node, dict) and isinstance(node.get("oid"), str):
            by_oid.setdefault(node["oid"], node)
    chain, seen = [], set()
    current = target_oid
    while isinstance(current, str) and current in by_oid and current not in seen and len(chain) < limit:
        seen.add(current)
        node = by_oid[current]
        chain.append(node)
        parents = ((node.get("parents") or {}).get("nodes")) or []
        first = parents[0] if parents and isinstance(parents[0], dict) else {}
        current = first.get("oid")
    return chain


def chain_truncated(target_oid, nodes, chain, limit=FIRST_PARENT_LIMIT):
    """True when the walk stopped because the next commit was outside the fetched window.

    Stopping at a root commit, at the ``limit``, or at a repeat is not truncation.
    """
    if not isinstance(target_oid, str):
        return False
    if not chain:
        return True
    if len(chain) >= limit:
        return False
    known = {n.get("oid") for n in nodes or [] if isinstance(n, dict)}
    parents = ((chain[-1].get("parents") or {}).get("nodes")) or []
    first = parents[0] if parents and isinstance(parents[0], dict) else {}
    nxt = first.get("oid")
    return isinstance(nxt, str) and nxt not in known


def classify_commit(parent_count, subject, committer_name=None, committer_email=None,
                    is_pr_merge_commit=False):
    """Classify one first-parent default-branch commit as merge, squash, rebase, or None.

    Every method needs ``is_pr_merge_commit``: the commit's associated PR
    records this very commit as its merge commit. Rewritten history loses those
    associations, so it gives no signal instead of a misleading one.

    - Two or more parents and the PR's merge commit: a merge commit.
    - One parent that is its PR's merge commit (``is_pr_merge_commit``) and a
      subject ending in "(#N)": a squash merge.
    - One parent that is its PR's merge commit, no "(#N)", and GitHub as the
      committer: a rebase merge.
    - Anything else (a direct push, a commit with no associated PR, a commit
      that is not the PR's recorded merge commit) gives no signal.
    """
    if not is_pr_merge_commit:
        return None
    if parent_count >= 2:
        return "merge"
    if parent_count != 1:
        return None
    if isinstance(subject, str) and _SQUASH_SUBJECT_RE.search(subject):
        return "squash"
    if (committer_name, committer_email) == GITHUB_COMMITTER:
        return "rebase"
    return None


def merge_method(allowed, history):
    """Pick the merge method.

    ``allowed`` maps method -> bool from the repo settings. ``history`` is a
    list of classifications (merge, squash, rebase, or None), newest first.

    - No method allowed: error MM-NONE-001, no method.
    - Exactly one allowed: use it.
    - Several allowed: the allowed method recent history shows most. A tie goes
      to the method of the newest classified commit.
    - Several allowed and fewer than MIN_CLASSIFIED commits classified as an
      allowed method: error MM-INDETERMINATE-001, no method. The skill text does
      not say what to do here, so the tool never guesses; the caller reports it
      and pauses.
    """
    allowed_list = [m for m in METHODS if allowed.get(m) is True]
    counts = {m: 0 for m in METHODS}
    newest = None
    for kind in history:
        if kind in counts:
            counts[kind] += 1
            if newest is None and kind in allowed_list:
                newest = kind
    out = []
    for m in METHODS:
        if counts[m] and m not in allowed_list:
            out.append(finding("MM-HISTORY-002", "info",
                               "Recent history shows a method the repo no longer allows; it was ignored.",
                               method=m))
    if not allowed_list:
        out.append(finding("MM-NONE-001", "error", "The repository allows no merge method."))
        return None, "none_allowed", out, counts
    if len(allowed_list) == 1:
        return allowed_list[0], "only_allowed", out, counts
    best = max(counts[m] for m in allowed_list)
    if sum(counts[m] for m in allowed_list) >= MIN_CLASSIFIED:
        leaders = [m for m in allowed_list if counts[m] == best]
        chosen = leaders[0] if len(leaders) == 1 else newest
        return chosen, "history", out, counts
    out.append(finding("MM-INDETERMINATE-001", "error",
                       "Several merge methods are allowed and recent history shows too few of them "
                       "to decide. "
                       "Report this to the user and pause; do not merge with a guessed method."))
    return None, "indeterminate", out, counts


# ---------------------------------------------------------------------------
# threshold (review-prs Phase 0) and the Phase 2 score decision

DEFAULT_THRESHOLD = 9.0
PERMISSIVE_BELOW = 7.0


def parse_threshold(value, source):
    """Parse a threshold: a number with 1 <= value <= 10. Raise InputError naming it."""
    if isinstance(value, bool):
        raise InputError("invalid threshold %r from %s: not a number between 1 and 10" % (value, source))
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not re.match(r"\A[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z", text):
            raise InputError("invalid threshold %r from %s: not a number between 1 and 10"
                             % (value[:80], source))
        number = float(text)
    else:
        raise InputError("invalid threshold %r from %s: not a number between 1 and 10" % (value, source))
    if not math.isfinite(number) or not 1 <= number <= 10:
        raise InputError("invalid threshold %r from %s: must satisfy 1 <= value <= 10" % (value, source))
    return number


def resolve_threshold(request_value=None, config=None, config_present=False):
    """Resolve the merge threshold in review-prs Phase 0 precedence order.

    1. The request (``request_value`` not None) wins outright.
    2. The project config ``merge_threshold`` when the config file exists and
       has the key.
    3. The documented default 9.0.

    An invalid value from the winning source raises InputError; it never falls
    back. Returns (value, source, findings).
    """
    out = []
    if request_value is not None:
        value, source = parse_threshold(request_value, "request"), "request"
    elif config_present and isinstance(config, dict) and "merge_threshold" in config:
        value, source = parse_threshold(config["merge_threshold"], "config file"), "config"
    else:
        if config_present:
            if not isinstance(config, dict):
                raise InputError("config file must hold a JSON object")
            out.append(finding("TH-CONFIG-001", "info",
                               "Config file has no merge_threshold key; using the default."))
        value, source = DEFAULT_THRESHOLD, "default"
        out.append(finding("TH-DEFAULT-001", "info",
                           "No threshold in the request or config file; using the documented default 9.0."))
    if value < PERMISSIVE_BELOW:
        out.append(finding("TH-PERMISSIVE-001", "warning",
                           "The threshold is below 7.0. Tell the user the bar is permissive before any merge; "
                           "every PR is still reviewed and scored."))
    return value, source, out


def parse_score(value):
    """A reviewer score from 1 to 10."""
    try:
        return parse_threshold(value, "score")
    except InputError:
        raise InputError("invalid score %r: must be a number between 1 and 10" % (str(value)[:80],))


def score_decision(score, threshold):
    """review-prs Phase 2: "If >= <RESOLVED_THRESHOLD>, MERGE." Otherwise BLOCK."""
    return "MERGE" if score >= threshold else "BLOCK"
