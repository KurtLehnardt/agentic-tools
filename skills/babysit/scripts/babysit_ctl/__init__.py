"""babysit: the zero-token supervisor for /build worker worktrees.

One subcommand, ``tick``, discovers the ``build/tNN-*`` worker worktrees, reads
each task manifest from ``<state-dir>/tasks/tNN.json``, reads git state, applies
the detection rules, writes or removes NUDGE.md, persists the tick counter, and
reports. The model is needed only for BLOCKED and UNKNOWN_ASSIGNMENT outcomes.

Standard library only. See ``skills/babysit/references/babysit-tick.md``.
"""

__version__ = "0.1.0"
