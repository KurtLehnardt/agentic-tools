"""Command-line interface for pr-ctl.

Exit codes for every subcommand:
    0  ok: the command ran and the answer is "go" (see each command's "ok")
    1  not ok: the command ran and found something that stops or delays the
       caller (an error finding, a refusal, findings left to fix, CI that is not
       green, a BLOCK decision). Read the report.
    2  bad input or internal failure: a usage error, an invalid PR number, SHA,
       or repo slug, an unreadable or malformed file, a gh failure, timeout, or
       output over the read cap, or an unexpected exception. Nothing was judged,
       a message goes to stderr, and stdout is empty.
"""

import argparse
import json
import re
import sys

from pr_ctl import __version__
from pr_ctl import commands, diffpack, gh, rules
from pr_ctl.validate import InputError, depends_pair, pr_number, repo_slug, sha

EXIT_OK = 0
EXIT_NOT_OK = 1
EXIT_BAD_INPUT = 2


def _arg(fn):
    def parse(value):
        try:
            return fn(value)
        except InputError as exc:
            raise argparse.ArgumentTypeError(str(exc))
    parse.__name__ = fn.__name__
    return parse


def _bounded_int(low, high):
    def parse(value):
        if not re.match(r"\A[0-9]{1,12}\Z", value):
            raise argparse.ArgumentTypeError("must be an integer from %d to %d, got %r" % (low, high, value[:40]))
        number = int(value)
        if not low <= number <= high:
            raise argparse.ArgumentTypeError("must be an integer from %d to %d, got %d" % (low, high, number))
        return number
    return parse


def _timeout(value):
    return float(_bounded_int(1, 3600)(value))


def _common(p, needs_repo=True):
    if needs_repo:
        p.add_argument("--repo", type=_arg(repo_slug),
                       help="OWNER/NAME. Default: the repository of the current directory (gh's own lookup).")
        p.add_argument("--timeout", type=_timeout, default=gh.DEFAULT_TIMEOUT,
                       help="Seconds before each gh call is killed (default: %(default).0f).")
    p.add_argument("--json", action="store_true", help="Emit the JSON report.")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="pr-ctl",
        description="Read-only PR control plane for /review-pr and /review-prs. It never merges, approves, "
                    "comments, or edits.")
    parser.add_argument("--version", action="version", version="pr-ctl " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    inv = sub.add_parser("inventory", help="All open PRs and their merge order, in one GraphQL call.")
    _common(inv)
    inv.add_argument("--depends", action="append", default=[], type=_arg(depends_pair), metavar="A:B",
                     help="Declare that PR A depends on PR B. Repeatable.")
    inv.set_defaults(func=_cmd_inventory)

    pf = sub.add_parser("preflight", help="review-pr Step 1 refusal rules for one PR.")
    pf.add_argument("pr", nargs="?", type=_arg(pr_number), help="PR number (default: the current branch's PR).")
    _common(pf)
    pf.set_defaults(func=_cmd_preflight)

    fd = sub.add_parser("findings", help="Critic findings tools.")
    fsub = fd.add_subparsers(dest="findings_command", metavar="<subcommand>")
    fsub.required = True
    ff = fsub.add_parser("filter", help="Validate critic findings and apply the --min severity filter.")
    ff.add_argument("--min", choices=rules.MIN_CHOICES, default=rules.DEFAULT_MIN,
                    help="Lowest severity that must be fixed (default: %(default)s). nit is always skipped.")
    ff.add_argument("file", help="Path to the critic's findings JSON.")
    _common(ff, needs_repo=False)
    ff.set_defaults(func=_cmd_findings_filter)

    ci = sub.add_parser("ci-gate", help="The release CI gate for one commit.")
    ci.add_argument("sha", type=_arg(sha), help="Full commit SHA (40 or 64 hex characters).")
    _common(ci)
    ci.set_defaults(func=_cmd_ci_gate)

    mm = sub.add_parser("merge-method", help="Detect the repository's merge convention.")
    _common(mm)
    mm.set_defaults(func=_cmd_merge_method)

    rf = sub.add_parser("refs", help="A PR's number and base and head SHAs only, safe to put in git commands.")
    rf.add_argument("pr", nargs="?", type=_arg(pr_number), help="PR number (default: the current branch's PR).")
    _common(rf)
    rf.set_defaults(func=_cmd_refs)

    dp = sub.add_parser("diff-pack", help="A PR diff in size-bounded chunks, with no truncation.")
    dp.add_argument("pr", nargs="?", type=_arg(pr_number), help="PR number (default: the current branch's PR).")
    dp.add_argument("--max-chunk-bytes", type=_bounded_int(diffpack.MIN_CHUNK_BYTES, diffpack.MAX_CHUNK_BYTES),
                    default=diffpack.DEFAULT_MAX_CHUNK_BYTES,
                    help="Largest chunk in bytes (default: %(default)s).")
    dp.add_argument("--max-bytes", type=_bounded_int(1, 1024 * 1024 * 1024),
                    default=commands.DEFAULT_MAX_DIFF_BYTES,
                    help="Read cap for the whole diff; a larger diff is an error, never cut (default: %(default)s).")
    dp.add_argument("--out-dir", help="Write chunk-NNNN.diff files to this new or empty directory instead of "
                                      "inlining the content in the report.")
    _common(dp)
    dp.set_defaults(func=_cmd_diff_pack)

    th = sub.add_parser("threshold", help="review-prs Phase 0 threshold resolution and the Phase 2 decision.")
    th.add_argument("--request", help="Threshold the user stated in the request, if any.")
    th.add_argument("--config",
                    help=("Absolute path to the project config. Default: .claude/review-prs/config.json "
                          "under the repository root found above the current directory."))
    th.add_argument("--score", help="A reviewer's 1-10 score to decide MERGE or BLOCK against the threshold.")
    _common(th, needs_repo=False)
    th.set_defaults(func=_cmd_threshold)
    return parser


def _cmd_inventory(args):
    return commands.inventory(args.repo, args.depends, args.timeout)


def _cmd_preflight(args):
    return commands.preflight(args.pr, args.repo, args.timeout)


def _cmd_findings_filter(args):
    return commands.findings_filter(args.file, args.min)


def _cmd_ci_gate(args):
    return commands.ci_gate(args.sha, args.repo, args.timeout)


def _cmd_merge_method(args):
    return commands.merge_method(args.repo, args.timeout)


def _cmd_refs(args):
    return commands.refs(args.pr, args.repo, args.timeout)


def _cmd_diff_pack(args):
    return commands.diff_pack(args.pr, args.repo, args.max_chunk_bytes, args.max_bytes, args.out_dir, args.timeout)


def _cmd_threshold(args):
    return commands.threshold(args.request, args.config, args.score)


# Control characters, the soft hyphen, bidirectional and zero-width marks, invisible
# operators (U+2060-U+2064), the byte order mark, and tag characters (U+E0000-U+E007F).
_CONTROL_RE = re.compile("[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f\\xad\\u061c\\u200b-\\u200f\\u2028\\u2029"
                         "\\u202a-\\u202e\\u2060-\\u2064\\u2066-\\u2069\\ufeff\\U000e0000-\\U000e007f]")


def _escape(match):
    code = ord(match.group(0))
    return "\\u%04x" % code if code <= 0xFFFF else "\\U%08x" % code


def safe(value, limit=200):
    """Render an untrusted value on one terminal line: no control or bidi characters."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = _CONTROL_RE.sub(_escape, text.replace("\n", "\\n"))
    return text if len(text) <= limit else text[:limit] + "..."


def render_text(report):
    lines = ["%s: %s" % (report["schema"], "ok" if report["ok"] else "NOT OK")]
    schema = report["schema"]
    if schema.endswith("/inventory/v1"):
        lines.append("merge order: %s" % (" ".join("#%d" % n for n in report["merge_order"]) or "(none)"))
        for pr in report["prs"]:
            lines.append("  #%d draft=%s mergeable=%s review=%s ci=%s +%s -%s base=%s head=%s title=%s" % (
                pr["number"], pr["draft"], pr["mergeable"], pr["review_decision"], pr["ci_rollup"],
                pr["additions"], pr["deletions"], safe(pr["base"]), safe(pr["head"]), safe(pr["title"], 80)))
    elif schema.endswith("/preflight/v1"):
        lines.append("verdict: %s" % report["verdict"])
    elif schema.endswith("/findings-filter/v1"):
        s = report["summary"]
        lines.append("min=%s kept=%d skipped=%d dropped=%d" % (report["min"], s["kept"], s["skipped"], s["dropped"]))
        for label in ("kept", "skipped", "dropped"):
            for item in report[label]:
                lines.append("  %s %s %s %s" % (label, safe(item["id"], 40), item["severity"],
                                                safe(item.get("location", ""), 120)))
    elif schema.endswith("/ci-gate/v1"):
        lines.append("verdict: %s action: %s" % (report["verdict"], report["action"]))
    elif schema.endswith("/merge-method/v1"):
        lines.append("method: %s (%s)" % (report["method"], report["basis"]))
    elif schema.endswith("/refs/v1"):
        lines.append("pr: %d base: %s head: %s" % (report["pr"], report["base_sha"], report["head_sha"]))
    elif schema.endswith("/diff-pack/v1"):
        s = report["summary"]
        lines.append("files=%d +%d -%d bytes=%d chunks=%d truncated=%s" % (
            s["files"], s["additions"], s["deletions"], s["total_bytes"], s["chunks"],
            "true" if s["truncated"] else "false"))
        for chunk in report["chunks"]:
            lines.append("  chunk %d/%d %d bytes %s" % (chunk["index"], chunk["total"], chunk["size"],
                                                        safe(chunk.get("path", ""))))
    elif schema.endswith("/threshold/v1"):
        line = "threshold: %s (source: %s)" % (report["threshold"], report["source"])
        if "decision" in report:
            line += " score: %s decision: %s" % (report["score"], report["decision"])
        lines.append(line)
    for f in report["findings"]:
        lines.append("%s %s %s" % (f["severity"].upper(), f["id"], f["message"]))
    return "\n".join(lines) + "\n"


def main(argv=None, stdout=None, stderr=None):
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits 2 on usage errors and 0 for --help/--version.
        return exc.code if isinstance(exc.code, int) else EXIT_BAD_INPUT
    try:
        report = args.func(args)
    except InputError as exc:
        stderr.write("pr-ctl %s: %s\n" % (args.command, safe(str(exc), 500)))
        return EXIT_BAD_INPUT
    except Exception as exc:  # noqa: BLE001 - a crash must never look like a verdict
        stderr.write("pr-ctl: internal error: %s: %s\n" % (type(exc).__name__, safe(str(exc), 500)))
        return EXIT_BAD_INPUT
    if args.json:
        stdout.write(json.dumps(report, indent=2, ensure_ascii=True) + "\n")
    else:
        stdout.write(render_text(report))
    return EXIT_OK if report["ok"] else EXIT_NOT_OK
