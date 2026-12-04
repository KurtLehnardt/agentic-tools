"""Command-line interface for build-ctl.

Exit codes for every subcommand:
    0  no errors: the command ran and found nothing, or only warnings
    1  errors: the command ran and reported at least one error-severity finding
    2  bad input or internal failure: usage error, unreadable file, invalid JSON,
       a document that does not match its schema, or an unexpected exception
       (nothing was judged)
"""

import argparse
import json
import sys

from build_ctl import __version__
from build_ctl import lint_plan

EXIT_CLEAN = 0
EXIT_ERRORS = 1
EXIT_BAD_INPUT = 2


def _positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer, got %r" % value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer, got %r" % value)
    return number


def build_parser():
    parser = argparse.ArgumentParser(
        prog="build-ctl",
        description="Deterministic control plane for the /build pipeline.",
    )
    parser.add_argument("--version", action="version", version="build-ctl " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    lp = sub.add_parser(
        "lint-plan",
        help="Run the mechanical plan checks before the architect gate.",
        description=(
            "Check a plan against the requirements ledger: coverage in both "
            "directions, dependency cycles and forward references, EXCLUSIVE/SHARED "
            "file overlap, the sensitive-area tier floor, turn budgets, and "
            "concurrency. Exit 0 no errors, 1 errors, 2 bad input."
        ),
    )
    lp.add_argument("--plan", required=True, help="Path to plan.json.")
    lp.add_argument("--requirements", required=True, help="Path to ledger.json.")
    lp.add_argument(
        "--phase",
        choices=lint_plan.PHASES,
        default=lint_plan.DEFAULT_PHASE,
        help=("plan: coverage and dependency checks on Phase 1 steps, before the "
              "architect gate. manifest: every check, on Phase 4 task manifests "
              "(default: %(default)s)."),
    )
    lp.add_argument("--json", action="store_true", help="Emit the build-ctl/lint-plan/v1 JSON report.")
    lp.add_argument(
        "--max-concurrent",
        type=_positive_int,
        default=lint_plan.DEFAULT_MAX_CONCURRENT,
        help="Concurrency limit for the LP-CONCURRENCY-001 warning (default: %(default)s).",
    )
    lp.set_defaults(func=_cmd_lint_plan)
    return parser


def _cmd_lint_plan(args, stdout, stderr):
    try:
        report = lint_plan.run(args.plan, args.requirements,
                               max_concurrent=args.max_concurrent, phase=args.phase)
    except lint_plan.InputError as exc:
        stderr.write("build-ctl lint-plan: %s\n" % exc)
        return EXIT_BAD_INPUT
    if args.json:
        stdout.write(json.dumps(report, indent=2, sort_keys=False) + "\n")
    else:
        stdout.write(lint_plan.render_text(report))
    return EXIT_CLEAN if report["ok"] else EXIT_ERRORS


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
        return args.func(args, stdout, stderr)
    except Exception as exc:  # noqa: BLE001 - a crash must never look like "findings"
        stderr.write("build-ctl: internal error: %s: %s\n" % (type(exc).__name__, exc))
        return EXIT_BAD_INPUT
