"""Thin, read-only gh adapter.

This is the only module that runs a process. Every call goes through
``run_gh``, which refuses any argument list that is not one of the read
operations pr-ctl needs:

- ``gh api graphql`` with a ``query`` document (never a ``mutation``),
- ``gh api <endpoint> --method GET`` (no request body, no fields),
- ``gh pr view`` and ``gh pr diff``.

Arguments are passed as a list (never through a shell), stdin is closed, the
output is capped in bytes, and the call has a timeout. gh prompts and pagers
are disabled.
"""

import os
import shutil
import subprocess
import tempfile
import threading

from pr_ctl.validate import InputError

DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_OUTPUT = 16 * 1024 * 1024
MAX_STDERR = 64 * 1024

# Options a GET request may carry. Anything else (fields, --input, -X) is refused.
_API_GET_OPTIONS = {"--method", "--paginate", "--jq", "--hostname"}
_API_GET_OPTIONS_WITH_VALUE = {"--method", "--jq", "--hostname"}
_GRAPHQL_OPTIONS_WITH_VALUE = {"-f", "-F", "--raw-field", "--field", "--hostname"}
_PR_SUBCOMMANDS = {"view", "diff"}


class GhError(InputError):
    """gh failed, timed out, or returned more than the output cap."""


class ReadOnlyViolation(RuntimeError):
    """A caller asked run_gh for something that is not a read. This is a bug."""


def assert_read_only(argv):
    """Raise ReadOnlyViolation unless argv (without the leading "gh") is a read."""
    if not argv or not all(isinstance(a, str) for a in argv):
        raise ReadOnlyViolation("empty or non-string gh argv")
    if argv[0] == "pr":
        if len(argv) < 2 or argv[1] not in _PR_SUBCOMMANDS:
            raise ReadOnlyViolation("only 'gh pr view' and 'gh pr diff' are allowed")
        return
    if argv[0] != "api" or len(argv) < 2:
        raise ReadOnlyViolation("only 'gh api' and 'gh pr view|diff' are allowed")
    if argv[1] == "graphql":
        _check_graphql(argv[2:])
        return
    _check_api_get(argv[1:])


def _check_graphql(rest):
    query_seen = False
    i = 0
    while i < len(rest):
        opt = rest[i]
        if opt not in _GRAPHQL_OPTIONS_WITH_VALUE or i + 1 >= len(rest):
            raise ReadOnlyViolation("graphql option %r is not allowed" % opt)
        value = rest[i + 1]
        key, _, payload = value.partition("=")
        if opt in ("-F", "--field") and payload.startswith("@"):
            raise ReadOnlyViolation("graphql fields may not read files")
        if key == "query":
            if not payload.lstrip().startswith("query"):
                raise ReadOnlyViolation("only graphql query documents are allowed")
            if "mutation" in payload:
                raise ReadOnlyViolation("graphql mutations are not allowed")
            query_seen = True
        i += 2
    if not query_seen:
        raise ReadOnlyViolation("graphql call without a query")


def _check_api_get(rest):
    endpoint = rest[0]
    if endpoint.startswith("-") or "://" in endpoint:
        raise ReadOnlyViolation("api endpoint must be a relative path")
    method = None
    i = 1
    while i < len(rest):
        opt = rest[i]
        if opt not in _API_GET_OPTIONS:
            raise ReadOnlyViolation("api option %r is not allowed" % opt)
        if opt in _API_GET_OPTIONS_WITH_VALUE:
            if i + 1 >= len(rest):
                raise ReadOnlyViolation("api option %r needs a value" % opt)
            if opt == "--method":
                method = rest[i + 1]
            i += 2
        else:
            i += 1
    if method != "GET":
        raise ReadOnlyViolation("api calls must say --method GET")


# Variables that would make gh write colour codes or TTY formatting into output
# that pr-ctl parses.
_DROPPED_ENV = ("CLICOLOR_FORCE", "GH_FORCE_TTY", "FORCE_COLOR")


def gh_env():
    env = {k: v for k, v in os.environ.items() if k not in _DROPPED_ENV}
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_PAGER="cat",
               PAGER="cat", NO_COLOR="1", CLICOLOR="0", GH_SPINNER_DISABLED="1")
    return env


def run_gh(argv, timeout=DEFAULT_TIMEOUT, max_output=DEFAULT_MAX_OUTPUT):
    """Run ``gh <argv>`` and return stdout as bytes.

    Raises GhError when gh is missing, exits non-zero, times out, or writes more
    than ``max_output`` bytes. Output over the cap is an error, never a partial
    result.
    """
    assert_read_only(argv)
    exe = shutil.which("gh")
    if exe is None:
        raise GhError("gh is not installed or not on PATH")
    timed_out = []

    with tempfile.TemporaryFile() as errfile:
        proc = subprocess.Popen([exe] + list(argv), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=errfile, env=gh_env())

        def kill():
            timed_out.append(True)
            proc.kill()

        timer = threading.Timer(timeout, kill)
        timer.start()
        buf = bytearray()
        over = False
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > max_output:
                    over = True
                    proc.kill()
                    break
        finally:
            proc.stdout.close()
            code = proc.wait()
            timer.cancel()
        errfile.seek(0)
        err = errfile.read(MAX_STDERR).decode("utf-8", "replace").strip()

    label = "gh " + " ".join(argv[:2])
    if over:
        raise GhError("%s returned more than the %d byte read cap; nothing was used" % (label, max_output))
    if timed_out:
        raise GhError("%s timed out after %.0f seconds" % (label, timeout))
    if code != 0:
        raise GhError("%s failed (exit %d): %s" % (label, code, err or "no message"))
    return bytes(buf)
