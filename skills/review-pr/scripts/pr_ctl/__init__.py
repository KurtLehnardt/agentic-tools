"""pr-ctl: the deterministic, read-only PR control plane for /review-pr and /review-prs.

Subcommands: inventory, preflight, refs, findings filter, ci-gate, merge-method,
diff-pack, and threshold. Every subcommand emits JSON with a ``pr-ctl/<cmd>/v1``
schema id under ``--json`` and exits 0, 1, or 2.

pr-ctl only reads from GitHub through ``gh`` (``gh api graphql`` with a query,
``gh api`` GET requests, ``gh pr view`` and ``gh pr diff``). It never merges,
approves, comments, or edits anything. Standard library only. See
``skills/review-pr/references/pr-ctl.md``.
"""

__version__ = "0.1.0"
