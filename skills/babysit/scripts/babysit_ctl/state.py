"""The persisted tick counter: <state-dir>/babysit.json, and the tick lock.

A babysit session is a run of ticks with no gap longer than SESSION_GAP_MINUTES.
A tick starts a new session (tick 1, fresh 2-hour clock) when there is no saved
state, when the previous tick ended the session with an auto-stop (zero workers
or the hard limit), when the previous tick is more than 15 minutes old (a stale
babysit.json from an earlier build or loop), or when --reset is given. So the
model never has to remember a flag to start a session correctly; --reset is only
a manual override.

The hard limit is reached at tick 24 or two hours after the session started,
whichever comes first. The tick that reaches it ends the session.

``advance`` and ``limit_reached`` are pure; ``load``, ``save`` and ``tick_lock``
do the I/O.
"""

import contextlib
import json
import os
import tempfile

SCHEMA = "babysit/state/v1"
STATE_FILE = "babysit.json"
LOCK_FILE = "babysit.lock"
MAX_TICKS = 24
MAX_MINUTES = 120
SESSION_GAP_MINUTES = 15
END_REASONS = ("no_workers", "hard_limit")


class StateError(ValueError):
    """The state file exists but cannot be read or does not match the schema."""


def new_session_reason(previous, now, reset=False):
    """Why the tick at ``now`` starts a new session, or None if it continues one. Pure."""
    if reset:
        return "reset"
    if previous is None:
        return "first"
    if previous.get("ended"):
        return "ended"
    if now - previous["last_tick_at"] > SESSION_GAP_MINUTES * 60:
        return "gap"
    return None


def advance(previous, now, reset=False):
    """Return the state for the tick that runs at ``now``. Pure."""
    reason = new_session_reason(previous, now, reset)
    if reason:
        return {"schema": SCHEMA, "session_started_at": now, "tick": 1, "last_tick_at": now,
                "ended": None, "new_session": reason}
    return {
        "schema": SCHEMA,
        "session_started_at": previous["session_started_at"],
        "tick": previous["tick"] + 1,
        "last_tick_at": now,
        "ended": None,
        "new_session": None,
    }


def limit_reached(state, now):
    return state["tick"] >= MAX_TICKS or now - state["session_started_at"] >= MAX_MINUTES * 60


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load(path):
    """Return the saved state, or None if there is none. Raises StateError."""
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise StateError("cannot read %s: %s (run with --reset to start a new session)" % (path, exc))
    ok = (isinstance(doc, dict) and doc.get("schema") == SCHEMA
          and isinstance(doc.get("tick"), int) and not isinstance(doc.get("tick"), bool) and doc["tick"] >= 1
          and _is_number(doc.get("session_started_at")) and _is_number(doc.get("last_tick_at"))
          and doc.get("ended") in (None,) + END_REASONS)
    if not ok:
        raise StateError("%s does not match the %s schema (run with --reset to start a new session)"
                         % (path, SCHEMA))
    return doc


def save(path, state):
    """Write the state atomically: a unique temporary file, fsync, then rename."""
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".babysit.json.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def tick_lock(state_dir):
    """Hold an exclusive flock on <state-dir>/babysit.lock for one tick.

    Two ticks at once (an overlapping loop, a manual run) then run one after the
    other instead of racing on babysit.json and NUDGE.md.
    """
    import fcntl  # POSIX only; imported here so the pure functions work anywhere

    fd = os.open(os.path.join(state_dir, LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
