"""babysit: the model-free supervisor for /build worker worktrees.

One subcommand, ``tick``, discovers the ``build/tNN-*`` worker worktrees, reads
each task manifest from ``<state-dir>/tasks/tNN.json``, reads git state, applies
the detection rules, writes or removes NUDGE.md, persists the tick counter, and
reports. A tick runs no model; the model is needed only for BLOCKED,
UNKNOWN_ASSIGNMENT, and NUDGE_ERROR outcomes.

Standard library only. See ``skills/babysit/references/babysit-tick.md``.
"""

__version__ = "0.1.0"
