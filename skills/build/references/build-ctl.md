# build-ctl

`scripts/build-ctl` is the deterministic control plane for `/build`. It needs only `python3` (3.8 or later, standard library only) and has no install step: run it by absolute path from the skill directory. Stage 1 ships one subcommand, `lint-plan`. Later stages of issue #29 add `baseline`, `worktree`, `merge`, `ready`, `telemetry`, and a tested gate-check module.

## lint-plan

```bash
"$SKILL_DIR/scripts/build-ctl" lint-plan --plan "$STATE/plan.json" --requirements "$STATE/ledger.json" [--json] [--max-concurrent 4]
```

It runs every mechanical plan check so the architect gate does not spend opus tokens on them.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Clean: no findings of any severity. |
| 1 | Findings: at least one error or warning. Read `summary.errors`; when it is 0, only warnings remain and the plan may proceed. |
| 2 | Bad input: a usage error, an unreadable file, invalid JSON, or a document that does not match the schemas below. Nothing was judged, a message goes to stderr, and stdout is empty even with `--json`. |

### Input: ledger.json

The machine-readable copy of the approved Requirements Ledger (`ledger.md`) or the quick-mode checklist. Write it alongside the Markdown ledger with the same rows.

```json
{
  "requirements": [
    {"id": "R-001", "requirement": "Tokens expire after 15 min",
     "criterion": "POST /auth with a token issued >15m ago returns 401 token_expired",
     "source": "spec.md §3.2", "type": "BINDING", "scope": "task",
     "verification": "test: auth/token.spec.ts::rejects expired token"}
  ]
}
```

- `id` (required): a unique non-empty string.
- `requirement`, `criterion` (optional strings): read by the tier-floor check.
- `type` (optional): `BINDING` or `GUIDANCE`. `scope` (optional): `task` or `integration`. Quick mode omits both.
- Other keys, at the top level or in a row, are ignored.

### Input: plan.json

The plan as an ordered list of tasks, each in the task manifest schema from SKILL.md Phase 4 (`tasks/tNN.json`). Array order is the schedule order: a task may only depend on tasks listed before it.

```json
{
  "tasks": [
    {"task_id": "t01", "description": "Scaffold and dependencies", "complexity": "S",
     "requirements": ["R-005"], "owned_files": ["package.json"], "depends_on": []},
    {"task_id": "t03", "description": "Token expiry enforcement", "complexity": "L",
     "turn_budget": 50, "requirements": ["R-001", "R-004"], "deferred_requirements": ["R-002"],
     "owned_files": ["src/auth/token.ts"], "shared_files": ["src/auth/index.ts"], "depends_on": ["t01"]}
  ]
}
```

- `task_id` (required): a unique non-empty string.
- `complexity` (required): `S`, `M`, `L`, or `XL`.
- `requirements`, `deferred_requirements`, `owned_files`, `shared_files`, `depends_on` (optional lists of strings, default empty). `owned_files` are EXCLUSIVE files; `shared_files` are SHARED files.
- `turn_budget` (optional positive integer), `description` and `branch` (optional strings).
- Other manifest keys (`model`, `worktree`, `diff_base`, ...) are ignored.

### Output

Without `--json`, one summary line, then one line per finding. With `--json`:

```json
{
  "schema": "build-ctl/lint-plan/v1",
  "plan_sha256": "<sha256 of the plan file bytes>",
  "ok": false,
  "findings": [
    {"id": "LP-COVERAGE-001", "severity": "error", "check": "coverage", "task": null,
     "requirement": "R-009", "message": "Requirement R-009 is not covered by any task ...", "path": null}
  ],
  "summary": {"tasks": 6, "requirements": 9, "errors": 1, "warnings": 0}
}
```

- `ok` is true exactly when `findings` is empty, which is also when the exit code is 0.
- `task` and `requirement` name the task and requirement a finding is about, or are null.
- `path` is the repository file the finding is about (overlap findings, and tier-floor findings matched on a file path), or null.
- Findings are sorted by rule (the table order below), then plan order, then ledger order, so the same input always yields the same report.

### Finding ids

Ids are stable for the life of the v1 schema. A finding id names a rule, so several findings can share one id.

| Id | Severity | Check | Fires when | Source rule |
| --- | --- | --- | --- | --- |
| `LP-COVERAGE-001` | error | coverage | A ledger requirement appears in no task's `requirements` or `deferred_requirements`. | Phase 1 item 9; architect `unmapped_requirements` must be empty |
| `LP-COVERAGE-002` | error | coverage | A task cites a requirement id that is not in the ledger. | Requirement IDs are stable and come from the ledger |
| `LP-COVERAGE-003` | error | coverage | A task carries no requirement ids at all. | Phase 4 rule 5: "A task covering none doesn't exist." |
| `LP-DEPS-001` | error | dependencies | `depends_on` names a task that is not in the plan. | A8 |
| `LP-DEPS-002` | error | dependencies | Tasks depend on each other in a cycle, or a task depends on itself. One finding per cycle. | A8 |
| `LP-DEPS-003` | error | dependencies | A task depends on a task listed after it in the plan. | A8: "No step depends on a step scheduled after it." |
| `LP-OVERLAP-001` | error | file-ownership | A file is in `owned_files` of more than one task, whether or not they can run concurrently. | Phase 4: EXCLUSIVE means "Only one task needs it." |
| `LP-OVERLAP-002` | error | file-ownership | A file in one task's `owned_files` is in `shared_files` of another task, and neither task depends on the other (directly or transitively), so they can run concurrently. | Phase 4: any other task touching an EXCLUSIVE file is a scope violation |
| `LP-TIER-001` | error | tier-floor | A task below L touches authentication, authorization, secrets, payments, PII, or data migration. | Phase 4 override: "never below L" |
| `LP-BUDGET-001` | error | turn-budget | A task declares a `turn_budget` other than its tier's: S=20, M=35, L=50, XL=70. | Phase 4 turn budgets |
| `LP-CONCURRENCY-001` | warning | concurrency | More tasks can run at the same time than `--max-concurrent` (default 4). Computed as the largest set of tasks with no dependency path between any two of them. Skipped when the plan has a cycle. | Phase 5: "Max 4 concurrent." |

### Tier-floor matching

The check reads a task's `description`, `branch`, `owned_files`, `shared_files`, and the `requirement` and `criterion` text of every ledger row it cites. Text is split into words on punctuation, path separators, and camelCase, then lowercased. A word from this list triggers the floor:

| Area | Words |
| --- | --- |
| authentication | auth, authn, authenticate, authenticated, authenticating, authentication |
| authorization | authz, authorize, authorized, authorizing, authorization, authorise, authorised, authorising, authorisation |
| secrets | secret, secrets |
| payments | payment, payments |
| PII | pii |
| data migration | migration, migrations, migrate, migrates, migrating |

Whole-word matching means `author.ts` and "authority" do not match, while `requireAuth.ts` and `OAuthCallback` do. The check reports the first match per task. A false positive costs one tier of model spend; raise the task to L rather than rewording to dodge the match.

### Tests

```bash
python3 -m unittest discover -s skills/build/tests -v
```

Each fixture under `skills/build/tests/fixtures/lint-plan/` changes `clean.json` in one way and triggers one rule.
