"""build-ctl: the deterministic control plane for the /build pipeline.

Stage 1 ships one subcommand, ``lint-plan``, which runs the mechanical plan
checks (requirement coverage, dependency order, file-ownership overlap, tier
floor, turn budgets, concurrency) so the architect gate reviews design only.

Standard library only. See ``skills/build/references/build-ctl.md``.
"""

__version__ = "0.1.0"
