"""Strict validation of every value that reaches a gh argument list.

PR numbers, commit SHAs, and repository slugs are checked against anchored
regular expressions before they are used. A value that starts with "-" can never
match, so it can never be read as an option. Values are only ever placed in argv
lists, never in a shell string.
"""

import re


class InputError(Exception):
    """Bad input: nothing was judged. The CLI maps it to exit code 2."""


PR_NUMBER_RE = re.compile(r"\A[1-9][0-9]{0,9}\Z")
# A full commit id: SHA-1 (40 hex) or SHA-256 (64 hex). Short ids are refused
# because they can become ambiguous.
SHA_RE = re.compile(r"\A(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
OWNER_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\Z")
REPO_NAME_RE = re.compile(r"\A[A-Za-z0-9._][A-Za-z0-9._-]{0,99}\Z")
DEPENDS_RE = re.compile(r"\A([1-9][0-9]{0,9}):([1-9][0-9]{0,9})\Z")


def pr_number(value):
    """Return the PR number as an int, or raise InputError."""
    text = value if isinstance(value, str) else str(value)
    if not PR_NUMBER_RE.match(text):
        raise InputError("PR must be a positive decimal number, got %r" % _short(text))
    return int(text)


def sha(value):
    if not isinstance(value, str) or not SHA_RE.match(value):
        raise InputError("SHA must be a full 40 or 64 character hex commit id, got %r" % _short(value))
    return value.lower()


def repo_slug(value):
    """Return (owner, name) for an OWNER/NAME slug, or raise InputError."""
    if not isinstance(value, str) or value.count("/") != 1:
        raise InputError("repo must be OWNER/NAME, got %r" % _short(value))
    owner, name = value.split("/")
    if not OWNER_RE.match(owner) or not REPO_NAME_RE.match(name) or name in (".", ".."):
        raise InputError("repo must be OWNER/NAME, got %r" % _short(value))
    return owner, name


def depends_pair(value):
    """Parse "A:B" (PR A depends on PR B) into (A, B)."""
    match = DEPENDS_RE.match(value) if isinstance(value, str) else None
    if not match:
        raise InputError("--depends must be A:B with two PR numbers, got %r" % _short(value))
    return int(match.group(1)), int(match.group(2))


def _short(value, limit=80):
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + "..."
