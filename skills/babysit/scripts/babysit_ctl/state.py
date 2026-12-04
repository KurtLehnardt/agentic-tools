"""The persisted tick counter: <state-dir>/babysit.json.

A babysit session starts at its first tick (or at a tick run with --reset) and
counts ticks from there. The hard limit is reached at tick 24 or two hours after
the session started, whichever comes first. The counter keeps growing after the
limit, so a loop that is not stopped keeps getting the auto-stop exit code until
a tick runs with --reset.

``advance`` and ``limit_reached`` are pure; ``load`` and ``save`` do the I/O.
"""

import json
import os

SCHEMA = "babysit/state/v1"
STATE_FILE = "babysit.json"
MAX_TICKS = 24
MAX_MINUTES = 120


class StateError(ValueError):
    """The state file exists but cannot be read or does not match the schema."""


def advance(previous, now, reset=False):
    """Return the state for the tick that runs at ``now``. Pure."""
    if previous is None or reset:
        return {"schema": SCHEMA, "session_started_at": now, "tick": 1, "last_tick_at": now}
    return {
        "schema": SCHEMA,
        "session_started_at": previous["session_started_at"],
        "tick": previous["tick"] + 1,
        "last_tick_at": now,
    }


def limit_reached(state, now):
    return state["tick"] >= MAX_TICKS or now - state["session_started_at"] >= MAX_MINUTES * 60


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
          and isinstance(doc.get("session_started_at"), (int, float))
          and not isinstance(doc.get("session_started_at"), bool))
    if not ok:
        raise StateError("%s does not match the %s schema (run with --reset to start a new session)"
                         % (path, SCHEMA))
    return doc


def save(path, state):
    """Write the state atomically (temporary file, then rename)."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)
