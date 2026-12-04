"""Command-line interface for babysit.

Exit codes for ``babysit tick``:
    0  the tick ran; nothing needs the model (nudges may have been written)
    1  the tick ran; at least one BLOCKED, UNKNOWN_ASSIGNMENT, or NUDGE_ERROR
       outcome needs the model (see "llm_required" in the JSON)
    2  bad input or internal failure: usage error, missing state dir, not a git
       repository, unreadable config.json or babysit.json, or an unexpected
       exception. On bad input nothing was judged, no nudge was written, and the
       tick was not counted.
    3  auto-stop: zero worker worktrees, or the hard limit (tick 24 or 2 hours)
       was reached. Stop the loop. The tick still ran in full, so read the report.
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

from babysit_ctl import __version__
from babysit_ctl import tick as tick_mod

# The clock, as a module attribute so tests can replace it.
_clock = time.time


def _timestamp(value):
    """Parse --now: epoch seconds or an ISO 8601 time with a timezone."""
    try:
        return float(value)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError("must be epoch seconds or ISO 8601, got %r" % value)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("ISO 8601 time must include a timezone, got %r" % value)
    return parsed.astimezone(timezone.utc).timestamp()


def build_parser():
    parser = argparse.ArgumentParser(
        prog="babysit",
        description="Zero-token supervisor for /build worker worktrees.",
    )
    parser.add_argument("--version", action="version", version="babysit " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    tk = sub.add_parser(
        "tick",
        help="Check every build/tNN-* worker once, write or remove NUDGE.md, and report.",
        description=(
            "Discover build/tNN-* worker worktrees, read tasks/tNN.json from the state dir, "
            "apply the detection rules, write NUDGE.md atomically into drifting worktrees, "
            "remove stale nudges, and persist the tick counter in <state-dir>/babysit.json. "
            "Exit 0 ok, 1 model needed (BLOCKED, UNKNOWN_ASSIGNMENT, NUDGE_ERROR), 2 bad input, 3 auto-stop."
        ),
    )
    tk.add_argument("--state-dir", required=True,
                    help="The main checkout's build state dir (.claude/build), holding tasks/ and config.json.")
    tk.add_argument("--repo", help="Any path inside the repository (default: the repository holding --state-dir).")
    tk.add_argument("--json", action="store_true", help="Emit the babysit/tick/v1 JSON result.")
    tk.add_argument("--reset", action="store_true",
                    help=("Manual override: start a new session now. Sessions also start by themselves "
                          "after an auto-stop or a gap of more than 15 minutes."))
    tk.add_argument("--dry-run", action="store_true",
                    help="Report what the tick would do without writing NUDGE.md or the state file.")
    tk.add_argument("--now", type=_timestamp,
                    help=("Evaluate as of this time (epoch seconds or ISO 8601), for replays. "
                          "Implies --dry-run."))
    tk.set_defaults(func=_cmd_tick)
    return parser


def _cmd_tick(args, stdout, stderr):
    now = args.now if args.now is not None else _clock()
    dry_run = args.dry_run or args.now is not None
    try:
        result, code = tick_mod.run(args.state_dir, now, repo=args.repo, reset=args.reset, dry_run=dry_run)
    except tick_mod.InputError as exc:
        stderr.write("babysit tick: %s\n" % exc)
        return tick_mod.EXIT_BAD_INPUT
    if args.json:
        stdout.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    else:
        stdout.write(tick_mod.render_text(result))
    return code


def main(argv=None, stdout=None, stderr=None):
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits 2 on usage errors and 0 for --help/--version.
        return exc.code if isinstance(exc.code, int) else tick_mod.EXIT_BAD_INPUT
    try:
        return args.func(args, stdout, stderr)
    except Exception as exc:  # noqa: BLE001 - a crash must never look like a clean tick
        stderr.write("babysit: internal error: %s: %s\n" % (type(exc).__name__, exc))
        return tick_mod.EXIT_BAD_INPUT
