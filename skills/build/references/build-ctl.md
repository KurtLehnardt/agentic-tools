# build-ctl

`scripts/build-ctl` is the deterministic control plane for `/build`. It needs only `python3` (3.8 or later, standard library only) and has no install step. Resolve one absolute path once, the same way `GATE` is resolved in SKILL.md "Gate invocation":

- `CTL`: the absolute path to this skill's `scripts/build-ctl`.

Stage 1 ships one subcommand, `lint-plan`. Later stages of issue #29 add `baseline`, `worktree`, `merge`, `ready`, `telemetry`, and a tested gate-check module.

## lint-plan

```bash
"$CTL" lint-plan --phase plan|manifest --plan .claude/build/plan.json --requirements .claude/build/ledger.json [--json] [--max-concurrent 4]
```

It runs the mechanical plan checks so that no model spends tokens on them.

### Phases

| Phase | When | Input | Checks |
| --- | --- | --- | --- |
| `plan` | Phase 1, before the architect gate | The planner's steps | Coverage (`LP-COVERAGE-*`) and dependencies (`LP-DEPS-*`) |
| `manifest` (default) | Phase 4, after decomposition; quick mode Q1 | The task manifests | Every rule in the table below |

File ownership, the tier floor, turn budgets, and concurrency are properties of tasks, not of plan steps, so they run only in the `manifest` phase.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | No errors. There may be warnings, so read `findings`. |
| 1 | At least one finding has severity `error`. |
| 2 | Bad input or an internal failure: a usage error, an unreadable file, invalid or too deeply nested JSON, a document that does not match the schemas below, or an unexpected exception. Nothing was judged, a message goes to stderr, and stdout is empty even with `--json`. |

### Input: ledger.json

The machine-readable copy of the approved Requirements Ledger (`ledger.md`) or the quick-mode checklist. The orchestrator writes it with the same rows, and regenerates it on every ledger amendment.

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
- Other keys, at the top level or in a row, are ignored. Files may start with a UTF-8 byte order mark.

### Input: plan.json

An ordered list of tasks in the task manifest schema from SKILL.md Phase 4 (`tasks/tNN.json`). In the `plan` phase each plan step is one entry. The orchestrator writes this file from the planner's output, because the planner may not have a Write tool. Array order is the schedule order: a task may only depend on tasks listed before it.

```json
{
  "tasks": [
    {"task_id": "t01", "description": "Scaffold and dependencies", "complexity": "S",
     "requirements": ["R-005"], "owned_files": ["package.json"], "depends_on": []},
    {"task_id": "t03", "description": "Token expiry enforcement", "complexity": "L",
     "requirements": ["R-001", "R-004"], "deferred_requirements": ["R-002"],
     "owned_files": ["src/auth/token.ts"], "shared_files": ["src/auth/index.ts"], "depends_on": ["t01"]}
  ]
}
```

- `task_id` (required): a unique non-empty string.
- `complexity` (required): `S`, `M`, `L`, or `XL`.
- `requirements`, `deferred_requirements`, `owned_files`, `shared_files`, `depends_on` (optional lists of strings, default empty). `owned_files` are EXCLUSIVE files; `shared_files` are SHARED files.
- File paths are repository-relative with `/` separators. They are normalised (`./src/a.ts` and `src//a.ts` both become `src/a.ts`) before comparison. An absolute path, a `..` segment, or a backslash is bad input.
- `infra` (optional boolean): marks a Phase 1 INFRA step. It exempts the step from `LP-COVERAGE-003` in the `plan` phase only. In the `manifest` phase every task must carry a requirement id.
- `turn_budget` (optional positive integer), `description` and `branch` (optional strings).
- Other manifest keys (`model`, `worktree`, `diff_base`, `steps`, ...) are ignored.

### Output

Without `--json`, one summary line, then one line per finding. With `--json`:

```json
{
  "schema": "build-ctl/lint-plan/v1",
  "phase": "plan",
  "plan_sha256": "<sha256 of the plan file bytes>",
  "ok": false,
  "findings": [
    {"id": "LP-COVERAGE-001", "severity": "error", "check": "coverage", "task": null,
     "requirement": "R-009", "message": "Requirement R-009 is not covered by any task ...", "path": null}
  ],
  "summary": {"tasks": 6, "requirements": 9, "errors": 1, "warnings": 0}
}
```

- `ok` is true exactly when there are no error findings, which is also when the exit code is 0. Warnings do not change it.
- `phase` records which check set ran. It is an addition to the key list in issue #29.
- `task` and `requirement` name the task and requirement a finding is about, or are null. Plan-wide findings (`LP-CONCURRENCY-001`) have a null `task`.
- `path` is the normalised repository file the finding is about (overlap findings, and tier-floor findings matched on a file path), or null. It is not a JSON pointer.
- Findings are sorted by rule (the table order below), then plan order, then ledger order, so the same input always yields the same report.

### Finding ids

Ids are stable for the life of the v1 schema. A finding id names a rule, so several findings can share one id.

| Id | Severity | Phases | Fires when | Source rule |
| --- | --- | --- | --- | --- |
| `LP-COVERAGE-001` | error | both | A ledger requirement is covered by no task. A requirement is covered when a task lists it in `requirements`, or lists it in `deferred_requirements` and the ledger gives it `scope: integration` or no scope. | Phase 1 item 9; architect `unmapped_requirements` must be empty |
| `LP-COVERAGE-002` | error | both | A task cites a requirement id that is not in the ledger. | Requirement IDs come from the ledger |
| `LP-COVERAGE-003` | error | both | A task carries no requirement ids. In the `plan` phase, `"infra": true` exempts it. | Phase 1 item 1 (INFRA); Phase 4 rule 5: "A task covering none doesn't exist." |
| `LP-COVERAGE-004` | error | both | A task defers a requirement whose ledger scope is `task`. | Phase 0: only `scope: integration` is deferred to Phase 7 |
| `LP-COVERAGE-005` | error | both | A task lists the same requirement in both `requirements` and `deferred_requirements`. | Manifest consistency |
| `LP-DEPS-001` | error | both | `depends_on` names a task that is not in the plan. | A8 |
| `LP-DEPS-002` | error | both | Tasks depend on each other in a cycle, or a task depends on itself. One finding per cycle. | A8 |
| `LP-DEPS-003` | error | both | A task depends on a task listed after it in the plan. | A8: "No step depends on a step scheduled after it." |
| `LP-OVERLAP-001` | error | manifest | A file is in `owned_files` of more than one task, whether or not they can run concurrently. The fix is to merge those steps into one task. | Phase 4: EXCLUSIVE means "Only one task needs it." |
| `LP-OVERLAP-002` | error | manifest | A file in one task's `owned_files` is in `shared_files` of another task, and neither task depends on the other (directly or transitively), so they can run concurrently. | Phase 4: any other task touching an EXCLUSIVE file is a scope violation |
| `LP-OVERLAP-003` | error | manifest | A task lists the same file in both `owned_files` and `shared_files`. | Manifest consistency |
| `LP-TIER-001` | error | manifest | A task below L has a sensitive term in its `description`, `branch`, or a file path. | Phase 4 override: "never below L" |
| `LP-TIER-002` | warning | manifest | A task below L has no such match, but the text of a requirement it implements (not one it defers) has one. | Same rule; ledger text is weaker evidence |
| `LP-BUDGET-001` | error | manifest | A task declares a `turn_budget` other than its tier's: S=20, M=35, L=50, XL=70. | Phase 4 turn budgets |
| `LP-CONCURRENCY-001` | warning | manifest | More tasks can run at the same time than `--max-concurrent` (default 4). Computed as the largest set of tasks with no dependency path between any two of them. Skipped when the plan has a cycle. | Phase 5: "Max 4 concurrent." |

Do not fix an `LP-OVERLAP-001` finding by moving the file to `shared_files`. `gate-check.sh` lets a task write every file in its `shared_files`, so that would weaken scope enforcement instead of resolving the overlap.

### Tier-floor matching

This is a keyword heuristic, not an exhaustive classifier. It catches the common cases cheaply. The architect and the judge still own the question of whether a task is security-sensitive.

Text is split into words on punctuation, path separators, and camelCase, then lowercased. A single-word term must equal a whole word, and a multi-word term must match consecutive words, so `author.ts`, "authority", and "keyboard" never match, while `requireAuth.ts`, `OAuthCallback`, `API_KEY`, and `schema.prisma` do. The list covers the six areas the override names plus the terms on the rubric's L row (money, permissions, schema migration):

| Area | Terms |
| --- | --- |
| authentication | auth, authn, authenticate, authenticated, authenticating, authentication, login, logins, logout, sign in, signin, password, passwords, passwd, session, sessions, oauth, oidc, saml, sso, jwt, jwts, mfa, totp |
| authorization | authz, authorize, authorized, authorizing, authorization, authorise, authorised, authorising, authorisation, rbac, acl, acls, roles, permission, permissions, privilege, privileges |
| secrets | secret, secrets, credential, credentials, apikey, apikeys, api key, api keys, private key, access key |
| payments | payment, payments, billing, stripe, checkout, invoice, invoices, refund, refunds, money |
| PII | pii, ssn, gdpr, personal data |
| data migration | migration, migrations, migrate, migrates, migrating, alembic, flyway, liquibase, schema prisma |

The check reports the first match per task. L and XL tasks are exempt. A false positive costs one tier of model spend, so raise the task to L rather than rewording to dodge the match. In quick mode M and L both run on sonnet, so raising a flagged task costs nothing there.

### Tests

```bash
python3 -m unittest discover -s skills/build/tests -v
```

Each fixture under `skills/build/tests/fixtures/lint-plan/` changes `clean.json` in one way and triggers one rule.
