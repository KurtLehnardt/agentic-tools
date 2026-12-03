# Events sidecar (`skills/events`): design, v1

Status: proposed design. This document contains no implementation. The only code in it is schema and format examples.

This document specifies an opt-in event log that runs beside `/build` as a sidecar. It borrows the coordination model from the paper "Coordination Without Orchestration" (EventedAI): members declare the event types they handle and emit, exceptions are events routed to handlers and never dropped, execution forms a causal event tree, retries and revisions add branches instead of overwriting, a static checker proves the declared topology has handlers and exits, gate results are retained per artifact, and explicit limits keep work finite.

Version 1 records and checks. It does not deliver work. `/build`, `/delegate` and `/route` remain orchestrators, and nothing in `/build`'s control flow changes.

## 0. Scope, decisions and vocabulary

### 0.1 Confirmed decisions

These decisions were made before this design and are not reopened here.

| Decision | Consequence in this design |
| --- | --- |
| v1 scope is the event log, the envelope schema, static topology checks, and `/build` emitting events as a sidecar. | `/build` gains emit calls at points it already passes through. Its phases, gates, caps and escalations are unchanged. |
| Delivery beyond a poll helper is out of v1. Moving `/babysit` onto events is out of v1. | Section 6 specifies a reader and a poll helper only. No member is woken by an event in v1. |
| Declarations live in a `handles:` and `emits:` block in each skill's `SKILL.md` frontmatter, and `/contract` documents the format. There is no standalone manifest. | Section 3 defines the frontmatter grammar. The type registry in Section 2 defines what each type means and never says who handles or emits it. |
| Delivery is filesystem only: an append-only `.claude/build/events.jsonl` plus a poll and reader helper. There is no NATS or other broker. | Section 6 specifies locking, append, and read semantics for a local file shared by several worktrees. |
| `/build`, `/delegate` and `/route` stay orchestrators. | Only `/build` declares a topology in v1. `/delegate` and `/route` are untouched. |

### 0.2 What v1 delivers

1. An envelope schema for one event, stored as one JSON line (Section 1).
2. A type registry at `skills/events/registry.json` with a naming convention (Section 2).
3. A frontmatter declaration format, with the full block for `/build` (Section 3).
4. An exception convention that maps `SPEC_CONFLICT`, every `REVISE` verdict, and every gate failure to routed exception types (Section 4).
5. Causal tree rules in which fix cycles and revisions branch (Section 5).
6. Concurrency-safe append semantics across worktrees and processes (Section 6).
7. A retention policy (Section 7).
8. A static topology checker with fixed finding codes, output format and exit codes (Section 8).
9. Runtime validation inside the emit helper, plus a Claude Code hook that keeps the log append-only (Section 9).
10. Finiteness limits reconciled with `/build`'s existing caps (Section 10).
11. The exact list of events `/build` emits in full mode and in `--quickly` mode (Section 11).
12. A task breakdown with file ownership and interfaces (Section 12).
13. Open risks (Section 13).

### 0.3 Non-goals for v1

- No event wakes or dispatches anything. Consumers poll.
- Workers, judges, reviewers and other subagents do not emit events in v1. Only the `/build` orchestrator emits. The append protocol still supports many writers, because the orchestrator can run parallel shell calls and later versions will add emitters.
- No network transport, no cross-machine log, and no shared log on a network filesystem.
- Events never authorize an action. A `human.decision.recorded` event is an audit record of a decision the human gave in the conversation. It is not a way to approve anything.

### 0.4 Opt-in

The sidecar is off unless a run turns it on. `/build --events` (in either mode) writes this key into `.claude/build/config.json` during Phase 0 or Q0:

```json
{
  "events": {"enabled": true, "fsync": false}
}
```

`gate-check.sh` already ignores unknown keys in `config.json`, so adding this key needs no change to the gate. The emit helper refuses to write (exit code 2) when `events.enabled` is not `true`. The static checker and the reader work without the switch, because they only read.

### 0.5 Vocabulary

| Term | Meaning |
| --- | --- |
| Member | A skill that declares `emits:` or `handles:` in its frontmatter, plus the built-in `human` member. |
| Event type | A registered dotted name such as `build.gate.failed`. |
| Event | One JSON line in the log, an instance of a type. |
| Trace | All events of one `/build` run. One trace per active log file. |
| Subject | The artifact an event is about, such as `task:t03` or `plan`. Gate results are retained per subject. |
| Reaction | A type a member may emit in response to a handled type. Reactions are declared per handled type. |
| Spontaneous type | A type a member emits without a parent. Only `user-invocable` members may have one, and only roots use it. |
| Fact | A type that records something that happened. |
| Exception | A type that records something that went wrong or needs a different path. It must have a handler. |
| Terminal type | A type at which a branch may end with no handler. Exceptions are never terminal. |
| Cap | A limit on how many events of a type may occur per subject or per trace. |

## 1. Event envelope

### 1.1 Fields

Every event is one JSON object on one line, terminated by `\n`, encoded as UTF-8. Keys are written in the order below to keep logs diffable, but readers must not rely on key order.

| Field | Type | Required | Set by | Meaning |
| --- | --- | --- | --- | --- |
| `v` | integer | yes | helper | Envelope schema version. Always `1` in v1. |
| `seq` | integer | yes | helper | Position in the log file, starting at 1 and increasing by exactly 1 per appended line. Assigned under the write lock, so it is a total order that does not depend on clocks. |
| `event_id` | string | yes | helper | `ev_` followed by a 26-character ULID in Crockford base32 (48-bit millisecond time, 80 random bits). Globally unique without coordination. |
| `trace_id` | string | yes | helper | `tr_` followed by a ULID. Created by the root event and inherited from the parent for every other event. |
| `parent_id` | string or null | yes | caller, resolved by helper | The `event_id` of the event that caused this one. `null` only for the root event of a trace. |
| `type` | string | yes | caller | A registered type name (Section 2). |
| `ts` | string | yes | helper | UTC wall-clock time with milliseconds, for example `2026-12-03T17:04:05.123Z`. Informational only. Ordering uses `seq`. |
| `subject` | string | yes | caller | The artifact the event is about. Grammar in Section 2.6. |
| `attempt` | integer | yes | helper | 1-based count of events with the same `trace_id`, `subject` and `type`, including this one. Caps count exactly this number. |
| `depth` | integer | yes | helper | `0` for the root, otherwise the parent's depth plus 1. |
| `actor` | string | yes | caller | Who did the work the event describes, for example `orchestrator`, `worker:t03`, `judge:t03`, `human`, `events-validator`. At most 64 characters, pattern `^[a-z][a-z0-9_-]*(:[A-Za-z0-9._-]+)?$`. Informational only. |
| `links` | array | yes | helper and caller | Non-tree references, each `{"rel": "revises" | "joins", "event_id": "..."}`. Empty array when there are none. Section 5 defines both relations. |
| `payload` | object | yes | caller | Type-specific fields, checked against the registry. At most 8 KiB when serialized. |

There is no separate `member` field. The emitting member is always the type's namespace (the first dotted segment), so the two can never disagree.

A serialized line, including the trailing newline, must be at most 16 KiB. Larger content goes into an attachment (Section 7.4), and the payload carries a reference to it.

### 1.2 Example

This is a per-task judge returning `REVISE` on cycle 2 of task `t03`. On disk it is a single line. It is shown pretty-printed here.

```json
{
  "v": 1,
  "seq": 57,
  "event_id": "ev_01M8Z5V088ECQ091QAGXDDA9PW",
  "trace_id": "tr_01M8Z2D4M8KHEAEJTE4YZ1G9EH",
  "parent_id": "ev_01M8Z5TWB8BWF02D7ASRA0WB21",
  "type": "build.judge.revise_requested",
  "ts": "2026-12-03T17:04:05.123Z",
  "subject": "task:t03",
  "attempt": 2,
  "depth": 29,
  "actor": "judge:t03",
  "links": [
    {"rel": "revises", "event_id": "ev_01M8Z5QB2828KFNBJ32HV5GFWT"}
  ],
  "payload": {
    "task_id": "t03",
    "cycle": 2,
    "not_met": ["R-004"],
    "blocking_issues": 1,
    "verdict": {
      "blob": "sha256:0e511061ec8693a53f1794c64aa6bbee1677fc5fa9766cbb2a48786eab1ad831",
      "path": "events/blobs/sha256/0e/0e511061ec8693a53f1794c64aa6bbee1677fc5fa9766cbb2a48786eab1ad831",
      "bytes": 2210,
      "source": "events/scratch/t03-cycle2-verdict.json"
    }
  }
}
```

The parent is the `build.gate.passed` event for cycle 2. The `revises` link points at the cycle-1 judge verdict, which stays in the log unchanged.

### 1.3 Relation to `/observe` spans

`/observe` spans carry `trace_id`, `span_id` and `parent_id`. The envelope keeps `trace_id` and `parent_id` with the same meaning and names its own identifier `event_id`, because an event is a point in time and a span is an interval with latency and cost. An exporter maps `event_id` to `span_id` one to one and emits each event as a zero-duration span. No field needs translation beyond that rename.

## 2. Type registry and naming convention

### 2.1 Location and role

The registry is one file, `skills/events/registry.json`. It defines what each type means: its class, whether it is terminal, its payload schema, and its cap. It deliberately does not list handlers or emitters. Topology lives only in frontmatter (Section 3), as decided.

### 2.2 Format

```json
{
  "version": 1,
  "limits": {
    "max_depth": 128,
    "max_fanout": 64,
    "max_events_per_trace": 10000,
    "default_max_per_subject": 24,
    "max_payload_bytes": 8192,
    "max_line_bytes": 16384,
    "max_blob_bytes": 5242880,
    "workers": {
      "max_open": 4,
      "open_types": ["build.task.dispatched", "build.fix.dispatched"],
      "close_types": ["build.task.completed", "build.fix.completed", "build.task.blocked", "build.spec.conflicted"]
    }
  },
  "types": {
    "build.judge.revise_requested": {
      "class": "exception",
      "terminal": false,
      "family": "judge_verdict",
      "description": "The per-task judge returned REVISE.",
      "payload": {
        "task_id": "string",
        "cycle": "integer",
        "not_met": "array",
        "blocking_issues": "integer",
        "verdict": "blob?"
      },
      "limit": {"per": "subject", "max": 5, "on_exhaust": ["build.task.escalated"]}
    }
  }
}
```

Fields of a type entry:

| Field | Required | Meaning |
| --- | --- | --- |
| `class` | yes | `fact` or `exception`. |
| `terminal` | yes | `true` if a branch may end at this type with no handler. Must be `false` for exceptions. |
| `family` | no | Groups result types for one subject so the helper can add `revises` links automatically (Section 5.4). For example `gate_result` covers `build.gate.passed` and `build.gate.failed`. |
| `description` | yes | One sentence. |
| `payload` | yes | Map of required key to payload type. A trailing `?` makes the key optional and nullable. Keys not listed are allowed and preserved, which keeps payloads forward compatible. |
| `limit` | no | A cap (Section 10.2). `per` is `subject` or `trace`. `max` is at least 1. `on_exhaust` lists the only types allowed as reactions to the event that reaches `max`. An optional `group` names a counter shared by several types. |
| `deprecated` | no | `true` keeps an old type readable while new emits of it are rejected. |

Payload type vocabulary: `string`, `integer`, `number`, `boolean`, `array`, `object`, and `blob`. A `blob` value is the attachment reference object shown in Section 1.2, produced by the helper's `--attach` option (Section 7.4).

### 2.3 Naming convention

A type name has exactly three dotted segments: `<namespace>.<entity>.<event>`.

- Pattern: `^[a-z][a-z0-9-]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$`.
- The namespace is the emitting member's name, which is the skill directory name (hyphens allowed, for example `review-pr`), or one of the reserved namespaces `human` and `events`. No skill may be named `human`.
- The entity is a noun in snake case: `task`, `gate`, `judge`, `integration_gate`, `final_judge`.
- The event is a past-tense verb or participle in snake case: `dispatched`, `completed`, `approved`, `merged`.
- A member emits only types in its own namespace. Collaboration across members happens by handling another member's types, never by emitting them.

Exceptions use a fixed set of final segments so readers can recognize them by name: `failed`, `revise_requested`, `conflicted`, `blocked`, `escalated`, `malformed`, `exceeded`, `rejected`, `dropped`. A type with one of these final segments must be class `exception`, and an exception must use one of them. The checker enforces both directions (code `EV105`).

Two further suffixes carry routing meaning. A type ending in `.escalated` or `.approval_requested` is handled by the built-in `human` member (Section 3.4). An `.approval_requested` type is a fact, not an exception, because asking for sign-off is a normal step.

### 2.4 Reserved and built-in types

| Type | Class | Emitted by | Meaning |
| --- | --- | --- | --- |
| `human.decision.recorded` | fact | the orchestrator, on the human's behalf, with `actor: human` | The human answered a sign-off or an escalation. Its parent is the request it answers. Payload: `decision` (`approve`, `amend`, `retry`, `abandon`, `abort`, `acknowledge`), optional `by`, optional `note` of at most 500 characters. |
| `events.emit.rejected` | exception | the helper only | An emit failed validation. The rejected envelope is quarantined inside the payload (Section 9.3). |
| `events.limit.exceeded` | exception | the helper only | A well-formed event exceeded a cap or a global limit (Section 9.3). |
| `events.exception.dropped` | exception | the helper only | A run ended while an exception event had no child (Section 9.5). |

The helper refuses an `emit` of any `events.*` type from a caller (exit code 2).

### 2.5 Versioning rules

- The meaning of a registered type never changes. A change in meaning gets a new type name, and the old type is marked `deprecated`.
- Payload changes are additive. A new required key is a breaking change and therefore needs a new type.
- `registry.json` `version` increases by 1 whenever a type is added, deprecated, or has its cap changed.
- Envelope field changes bump `v`. Readers must accept every `v` they know and skip lines with a higher `v`, counting them as unknown.

### 2.6 Subject grammar

Pattern: `^[a-z][a-z0-9_-]*(:[A-Za-z0-9._-]{1,64})?$`.

`/build` uses these subjects:

| Subject | Used for |
| --- | --- |
| `run` | Run-level events: start, baseline, escalation, completion, rollback. |
| `ledger` | Ledger sign-off and amendments. |
| `plan` | Planner output and architect and executive verdicts. |
| `tasks` | Decomposition and dispatch approval. |
| `task:tNN` | Everything about one task, including its gate reports and judge verdicts. |
| `assembly` | The assembly branch: swarm start and completion, Phase 7 integration gate, final judge, Phase 7 fixes. |
| `target` | Delivery into the target branch and the post-delivery integration gate. |
| `pr:N` | Quick mode: the pull request, its review, and its fix round. |

## 3. Frontmatter declarations

### 3.1 Grammar

Two optional top-level keys are added to a skill's `SKILL.md` frontmatter, next to the existing `name`, `description` and `user-invocable` keys.

```yaml
emits:
  - <type>
  - <type>
handles:
  - <handled-type> -> <reaction-type>, <reaction-type>
  - <handled-type>
```

Rules:

1. Each key is followed by a block list. Every item is a line of exactly two spaces, a hyphen, a space, and the item text. Flow lists (`[a, b]`), anchors, tags, multi-line scalars and inline comments are not allowed inside these two blocks. Full-line comments starting with `#` and blank lines are allowed.
2. An `emits` item is one type name.
3. A `handles` item is a handled type, optionally followed by ` -> ` and a comma-separated list of reaction types. An item without `->` declares a sink: the member consumes the type and emits nothing in response.
4. A handled type appears at most once per member.
5. Every reaction type must also appear in the same member's `emits` list.
6. A type in `emits` that appears in no reaction list is spontaneous. Only a member with `user-invocable: true` may have spontaneous types, and the helper only accepts a spontaneous type as a root event (Section 9.2).
7. There are no wildcards in skill declarations. The graph the checker sees is exactly what is written.

These items are valid YAML plain scalars, so any YAML parser reads them as lists of strings. The checker does not depend on PyYAML. It reads the frontmatter with a small parser that accepts exactly this grammar and reports anything else as a parse error with the file and line (Section 8.6).

### 3.2 Semantics

A member that handles type `A` with reactions `B, C` is declaring: "when an event of type `A` occurs, I may emit `B` or `C` with that event as the parent." The static checker turns each such line into graph edges `A -> B` and `A -> C`. The runtime validator uses the same lines to check that every event's parent type is one the emitting member handles and that the event's type is a declared reaction to it.

Self-handling is normal for an orchestrator. `/build` handles most of its own types, because in v1 it is the member that reacts to them.

### 3.3 The `/build` declaration block

This is the exact block that task t09 adds to `skills/build/SKILL.md` (Section 12). It covers both full mode and `--quickly` mode. Section 11 lists the same types with their meaning and payloads.

```yaml
---
name: build
description: '...unchanged...'
user-invocable: true
emits:
  - build.run.started
  - build.topology.checked
  - build.ledger.approval_requested
  - build.ledger.approved
  - build.plan.drafted
  - build.architect.approved
  - build.architect.revise_requested
  - build.executive.approved
  - build.executive.revise_requested
  - build.phase.escalated
  - build.spec.conflicted
  - build.tasks.decomposed
  - build.baseline.captured
  - build.dispatch.approval_requested
  - build.swarm.started
  - build.task.dispatched
  - build.task.completed
  - build.task.blocked
  - build.task.superseded
  - build.gate.passed
  - build.gate.failed
  - build.judge.approved
  - build.judge.revise_requested
  - build.judge.blocked
  - build.judge.malformed
  - build.fix.dispatched
  - build.fix.completed
  - build.task.escalated
  - build.task.merged
  - build.merge.conflicted
  - build.resolver.dispatched
  - build.resolver.failed
  - build.integration_gate.passed
  - build.integration_gate.failed
  - build.task.reverted
  - build.task.abandoned
  - build.task.skipped
  - build.swarm.completed
  - build.final_judge.approved
  - build.final_judge.revise_requested
  - build.delivery.merged
  - build.pr.opened
  - build.review.passed
  - build.review.revise_requested
  - build.review.malformed
  - build.run.escalated
  - build.run.completed
  - build.run.rolled_back
  - build.run.aborted
handles:
  - build.run.started -> build.topology.checked, build.ledger.approval_requested, build.baseline.captured, build.tasks.decomposed, build.run.escalated
  - human.decision.recorded -> build.ledger.approval_requested, build.ledger.approved, build.plan.drafted, build.tasks.decomposed, build.swarm.started, build.task.dispatched, build.fix.dispatched, build.task.abandoned, build.run.rolled_back, build.run.aborted
  - build.ledger.approved -> build.plan.drafted, build.task.dispatched, build.spec.conflicted
  - build.plan.drafted -> build.architect.approved, build.architect.revise_requested, build.spec.conflicted, build.run.escalated
  - build.architect.revise_requested -> build.plan.drafted, build.phase.escalated
  - build.architect.approved -> build.executive.approved, build.executive.revise_requested, build.spec.conflicted, build.run.escalated
  - build.executive.revise_requested -> build.plan.drafted, build.phase.escalated
  - build.executive.approved -> build.tasks.decomposed
  - build.spec.conflicted -> build.ledger.approval_requested, build.run.escalated
  - build.tasks.decomposed -> build.baseline.captured, build.dispatch.approval_requested
  - build.baseline.captured -> build.dispatch.approval_requested
  - build.swarm.started -> build.task.dispatched, build.swarm.completed
  - build.task.dispatched -> build.task.completed, build.task.blocked, build.spec.conflicted
  - build.task.blocked -> build.task.dispatched, build.task.superseded, build.task.abandoned, build.task.escalated
  - build.task.superseded -> build.tasks.decomposed, build.run.escalated
  - build.task.completed -> build.gate.passed, build.gate.failed, build.run.escalated
  - build.gate.failed -> build.fix.dispatched, build.task.blocked, build.task.escalated
  - build.gate.passed -> build.judge.approved, build.judge.revise_requested, build.judge.blocked, build.judge.malformed, build.spec.conflicted, build.task.merged, build.merge.conflicted, build.run.escalated
  - build.judge.malformed -> build.judge.approved, build.judge.revise_requested, build.judge.blocked, build.judge.malformed, build.spec.conflicted, build.task.escalated
  - build.judge.revise_requested -> build.fix.dispatched, build.task.escalated
  - build.judge.blocked -> build.task.escalated
  - build.fix.dispatched -> build.task.completed, build.fix.completed, build.task.blocked, build.spec.conflicted
  - build.fix.completed -> build.integration_gate.passed, build.integration_gate.failed
  - build.judge.approved -> build.task.merged, build.merge.conflicted
  - build.merge.conflicted -> build.resolver.dispatched, build.task.escalated
  - build.resolver.dispatched -> build.task.merged, build.resolver.failed
  - build.resolver.failed -> build.resolver.dispatched, build.task.escalated
  - build.task.merged -> build.integration_gate.passed, build.integration_gate.failed
  - build.integration_gate.failed -> build.fix.dispatched, build.task.reverted, build.run.rolled_back, build.pr.opened, build.run.completed
  - build.swarm.completed -> build.integration_gate.passed, build.integration_gate.failed, build.task.skipped
  - build.integration_gate.passed -> build.final_judge.approved, build.final_judge.revise_requested, build.pr.opened, build.run.completed, build.run.escalated
  - build.final_judge.revise_requested -> build.fix.dispatched, build.run.rolled_back
  - build.final_judge.approved -> build.delivery.merged
  - build.delivery.merged -> build.integration_gate.passed, build.integration_gate.failed
  - build.pr.opened -> build.review.passed, build.review.revise_requested, build.review.malformed, build.run.escalated
  - build.review.malformed -> build.review.passed, build.review.revise_requested, build.review.malformed, build.run.escalated
  - build.review.revise_requested -> build.fix.dispatched
  - build.review.passed -> build.run.completed
---
```

Checks this block passes by construction: the only spontaneous type is `build.run.started`, and `/build` is `user-invocable`. Every type that `/build` emits is either handled by `/build`, handled by `human` (the three `.escalated` types and the two `.approval_requested` types), or terminal (`build.topology.checked`, `build.task.reverted`, `build.task.abandoned`, `build.task.skipped`, `build.run.completed`, `build.run.rolled_back`, `build.run.aborted`). Every cycle passes through a capped type or through `human` (Section 10.4).

### 3.4 The built-in `human` member

The checker and the validator add one member that has no `SKILL.md`:

- It handles every registered type whose final segment is `escalated` or `approval_requested`, and every exception type in the `events` namespace.
- Its only reaction to each of them is `human.decision.recorded`.
- It is not user-invocable, and it has no spontaneous types.

Because every escalation path ends at `human`, "exceptions are never dropped" has a concrete meaning: every exception type must be handled by a skill or by `human`, and `human` handles exactly the escalation types.

### 3.5 The `events` skill's own block

`skills/events/SKILL.md` declares the validator-originated exceptions so that they appear in the topology:

```yaml
emits:
  - events.emit.rejected
  - events.limit.exceeded
  - events.exception.dropped
```

It declares no `handles`. These three types are spontaneous for the `events` member, which is user-invocable. They are the one exception to the root rule: the helper emits them with a parent (the event that caused the rejection or the overflow), and the validator exempts the `events` namespace from causality and limit checks (Section 9.2).

### 3.6 Documentation home

Task t10 adds a section named "Event declarations (opt-in)" to `skills/contract/SKILL.md`. It states the grammar and rules from Section 3.1, shows a three-line example, and points to this document and to `events.py check`. `/contract` documents the format because a contract is where a member's obligations are written down. No contract template gains a required events section in v1.

## 4. Exception convention

### 4.1 Definition and routing rule

An exception is an event whose class is `exception`. Three rules apply to every exception type:

1. It has at least one handler: a skill that lists it under `handles`, or the built-in `human` member. The static checker reports a missing handler as error `EV201`.
2. It is never terminal. The registry linter rejects `class: exception` with `terminal: true` (`EV105`).
3. At runtime every exception event gets at least one child before the run ends. A run-terminal event that finds a childless exception triggers `events.exception.dropped` (Section 9.5).

Escalation is the universal exit. A handler that cannot resolve an exception reacts with a `.escalated` type, which only `human` handles.

### 4.2 Mapping of existing `/build` outcomes

| `/build` outcome today | Where it is defined | Exception type | Subject | Handler reaction |
| --- | --- | --- | --- | --- |
| Any agent outputs `SPEC_CONFLICT: R-00X — ...` (planner, architect, executive, worker, or judge) | Phase 0 "Spec conflicts during the build", worker prompt, judge prompt, quick-mode Q2 | `build.spec.conflicted` | `task:tNN`, or `plan` when raised during planning | Full mode: `build.ledger.approval_requested` with the next ledger version, which goes to `human`. Quick mode, or when no amendment can be drafted: `build.run.escalated`. |
| Architect verdict `REVISE` | Phase 2 | `build.architect.revise_requested` | `plan` | `build.plan.drafted` (next attempt), or `build.phase.escalated` on the third failure. |
| Executive verdict `REVISE` about the plan | Phase 3 | `build.executive.revise_requested` | `plan` | `build.plan.drafted`, or `build.phase.escalated` on the third failure. When the blocking issues are spec problems, the orchestrator emits `build.spec.conflicted` instead of this type. |
| Per-task judge verdict `REVISE` | Phase 6 step 2 | `build.judge.revise_requested` | `task:tNN` | `build.fix.dispatched`, or `build.task.escalated` on the fifth `REVISE`. |
| Per-task judge verdict `BLOCKED` without `SPEC_CONFLICT` | Judge prompt, verdict logic | `build.judge.blocked` | `task:tNN` | `build.task.escalated`. |
| Judge verdict malformed or evidence-free | Phase 6 rule 2 | `build.judge.malformed` | `task:tNN` | The re-dispatched judge's verdict, or `build.task.escalated` on the third malformed verdict. |
| Integration judge not approved | Phase 7 | `build.final_judge.revise_requested` | `assembly` | `build.fix.dispatched` (scoped fix), or `build.run.rolled_back` when the shared Phase 7 cap is reached. |
| Quick-mode reviewer `BLOCKERS(n)` | Q4 | `build.review.revise_requested` | `pr:N` | `build.fix.dispatched` (the single Q5 round). |
| Quick-mode review malformed | Q4 | `build.review.malformed` | `pr:N` | The re-dispatched review's verdict, or `build.run.escalated`. |
| `gate-check.sh tNN` exits 1 when run by the orchestrator | Phase 6 step 1, Q2 | `build.gate.failed` | `task:tNN` | Full mode: `build.fix.dispatched` with cause `machine_gate`. Quick mode: `build.task.blocked`. `build.task.escalated` when the cap is reached. |
| `gate-check.sh --integration` exits 1 after an assembly merge | Phase 6 merge | `build.integration_gate.failed`, payload `after: merge` | `task:tNN` | `build.fix.dispatched` (scoped fix loop), or `build.task.reverted`. |
| `gate-check.sh --integration` exits 1 in Phase 7 or Q3 | Phase 7, Q3 | `build.integration_gate.failed`, payload `after: verify` | `assembly` | Full mode: `build.fix.dispatched`, or `build.run.rolled_back`. Quick mode: `build.pr.opened`, with the failure recorded under Known issues. |
| `gate-check.sh --integration` exits 1 on the target after delivery | Phase 7 Deliver | `build.integration_gate.failed`, payload `after: deliver` | `target` | `build.run.rolled_back`. |
| `gate-check.sh` exits 2 (configuration error, nothing judged) | gate-check.sh header | `build.run.escalated`, `reason_kind: gate_config` | `run` | `human`. |
| Worker `BLOCKED: ...`, or no status line | Worker prompt, Error Recovery | `build.task.blocked` | `task:tNN` | First time: `build.task.dispatched` (promoted in full mode, re-dispatched with the gate report in quick mode). Second time: `build.task.superseded` (full mode) or `build.task.abandoned` (quick mode). |
| Merge conflict into the assembly branch | Phase 6 merge, Q2 | `build.merge.conflicted` | `task:tNN` | `build.resolver.dispatched`. |
| Conflict resolver fails | Phase 6 merge, Q2 | `build.resolver.failed` | `task:tNN` | `build.resolver.dispatched` at the next tier, or `build.task.escalated`. |
| Opus tier unavailable, `gh` unauthenticated, push rejected | Model Policy invariant 3, Q4, quick Error Recovery | `build.run.escalated` | `run` | `human`. |

A red baseline is not an exception. `/build` proceeds on delta, so `build.baseline.captured` records the failing checks as a fact.

### 4.3 Untrusted text in exception payloads

`SPEC_CONFLICT` explanations, `BLOCKED` reasons and judge notes are written by agents and may echo content from a spec, a diff or a web page. Payload fields that carry such text are named `explanation`, `reason` or `note`, are capped at 500 characters, and are data. No handler, present or future, may treat them as instructions. This follows `/constitution`: injected intent is quarantined as data and never becomes authority.

## 5. Causal tree rules

### 5.1 Rules

1. Every event except the root has exactly one parent, in the same trace. The parent is the event the emitter was reacting to.
2. Each trace has exactly one root, `build.run.started`, with `parent_id: null`.
3. The log is append-only. An event is never edited, reordered or deleted while its log is active. A correction is a new event.
4. A retry or a revision is a new branch. The new attempt is a child of the exception that triggered it, not a replacement of the earlier attempt. The earlier attempt's events stay where they are.
5. A new result for the same subject carries a `revises` link to the previous result in the same family. The helper adds this link automatically (Section 5.4).
6. When an event logically waits on several others, the parent is the structural cause and the others are `joins` links. A dependent task's `build.task.dispatched` has `build.swarm.started` as its parent and `joins` links to each dependency's `build.task.merged`. `build.swarm.completed` has `build.swarm.started` as its parent and `joins` links to each task's last event. The parent is never the last of the joined events. This keeps the tree shaped like the pipeline and keeps depth bounded by phase structure rather than by dependency chain length.
7. A human decision is a child of the request it answers. `human.decision.recorded` has an `.approval_requested` or `.escalated` event as its parent, and that request may have at most one decision.
8. `attempt` and `depth` are computed by the helper under the write lock. Callers cannot set them.

### 5.2 A fix cycle branches instead of overwriting

Task `t03` fails its machine gate once, then gets `REVISE` from the judge once, then passes. `#n` is `seq`.

```
#41 d22 build.task.dispatched            task:t03 attempt 1
#44 d23 └─ build.task.completed          task:t03 attempt 1
#45 d24    └─ build.gate.failed          task:t03 attempt 1   report blob A
#46 d25       └─ build.fix.dispatched    task:t03 attempt 1   cause machine_gate
#49 d26          └─ build.task.completed task:t03 attempt 2
#50 d27             └─ build.gate.passed task:t03 attempt 1   revises #45, report blob B
#52 d28                └─ build.judge.revise_requested  task:t03 attempt 1  cycle 1
#53 d29                   └─ build.fix.dispatched       task:t03 attempt 2  cause judge
#56 d30                      └─ build.task.completed    task:t03 attempt 3
#57 d31                         └─ build.gate.passed    task:t03 attempt 2  revises #50, report blob C
#58 d32                            └─ build.judge.approved  task:t03 attempt 1  cycle 2, revises #52
#59 d33                               └─ build.task.merged  task:t03 attempt 1
```

Today `gate-check.sh` overwrites `$STATE/gate/t03.json` on every run, so only report C survives on disk. With the sidecar, reports A, B and C are each attached as an immutable blob to the gate event of their cycle. The judge history (#52, #58) is preserved in the same way.

### 5.3 A plan revision branches the same way

```
build.ledger.approved
└─ build.plan.drafted                    plan attempt 1
   └─ build.architect.revise_requested   plan attempt 1   failed_criteria ["A2"]
      └─ build.plan.drafted              plan attempt 2   revises plan attempt 1
         └─ build.architect.approved     plan attempt 1   revises the revise_requested verdict
```

### 5.4 Families and current state

A family groups the result types for one subject. The registry assigns these families:

| Family | Types |
| --- | --- |
| `plan` | `build.plan.drafted` |
| `architect_verdict` | `build.architect.approved`, `build.architect.revise_requested` |
| `executive_verdict` | `build.executive.approved`, `build.executive.revise_requested` |
| `ledger` | `build.ledger.approval_requested`, `build.ledger.approved` |
| `decomposition` | `build.tasks.decomposed` |
| `gate_result` | `build.gate.passed`, `build.gate.failed` |
| `judge_verdict` | `build.judge.approved`, `build.judge.revise_requested`, `build.judge.blocked`, `build.judge.malformed` |
| `integration_gate_result` | `build.integration_gate.passed`, `build.integration_gate.failed` |
| `final_verdict` | `build.final_judge.approved`, `build.final_judge.revise_requested` |
| `review_verdict` | `build.review.passed`, `build.review.revise_requested`, `build.review.malformed` |

When an event of a family type is appended, the helper finds the most recent earlier event with the same trace, subject and family, and adds `{"rel": "revises", "event_id": <that event>}` unless the caller already supplied a `revises` link.

The current state of an artifact is, for each family, the event for that subject that no other event revises. `events.py history <subject>` prints all of them, marking revised ones as superseded and listing each attached report.

## 6. Concurrency-safe append semantics

### 6.1 Where the log lives

The state directory is the main checkout's `.claude/build`, the same directory `gate-check.sh` uses as `$BUILD_STATE_DIR`. The helper resolves it in this order:

1. `--state DIR`, which must be absolute.
2. `$BUILD_STATE_DIR`, which must be absolute (exit code 2 otherwise, matching `gate-check.sh`).
3. The parent of `git rev-parse --path-format=absolute --git-common-dir`, followed by `.claude/build`.

Rule 3 resolves to the main checkout from any linked worktree, because every worktree shares the main repository's common directory. A worker in `.claude/worktrees/t03-*` and the orchestrator in the main checkout therefore write the same file without passing paths around. Bare repositories are not supported.

### 6.2 Write protocol

Only `events.py emit` appends to the log. Each emit performs these steps:

1. Build the candidate envelope from the arguments, without `seq`, `attempt`, `depth` or automatic links.
2. Open `$STATE/events.lock` (created if missing, never renamed or deleted) and take an exclusive `fcntl.flock`. Try non-blocking first, then retry with backoff from 10 ms up to 200 ms, for at most 10 seconds. On timeout, exit with code 4 and write nothing.
3. While holding the lock, read the active log `$STATE/events.jsonl` to build the in-memory index (event ids, types, subjects, depths, child counts, cap counters). This is a full scan. A run produces hundreds to a few thousand events, so a scan costs milliseconds. Section 13 records the point where an index file becomes necessary.
4. Resolve the parent (explicit id or `--parent-latest`), compute `seq` as the last `seq` plus 1, compute `attempt` and `depth`, add automatic `revises` links, and copy attachments into the blob store (Section 7.4).
5. Run validation (Section 9).
6. If the file is non-empty and its last byte is not `\n`, append a single `\n` first. A previous writer crashed mid-line, and this turns its fragment into one corrupt line instead of corrupting the new event.
7. Serialize the event (or the rejection event) as compact JSON with `ensure_ascii=false`, and write it with one `os.write` on a file descriptor opened with `O_WRONLY | O_APPEND | O_CREAT` and mode `0644`. If the call returns fewer bytes than requested, write the remainder in a loop while still holding the lock. Any `OSError` leaves the lock to be released by process exit and returns exit code 5.
8. When `config.json` has `"events": {"fsync": true}`, call `os.fsync` on the log descriptor. The default is `false`, because the log is a sidecar and losing the last few events on power loss is acceptable.
9. Release the lock, print the result line on stdout, and exit.

Why both `O_APPEND` and `flock`: `O_APPEND` alone makes each write land at the end of the file, but it does not make `seq` assignment, parent lookup, cap counting and the short-write retry loop atomic as a group. The lock does. `flock` is tied to the open file descriptor, so a writer that crashes releases the lock automatically and no stale lock file can wedge later writers. The lock file is separate from the log so that archiving the log by rename (Section 7.2) never changes the lock's identity.

### 6.3 Readers

Readers never take the lock.

- A reader reads up to the last `\n`. A final line without a trailing newline is a write in progress. It is ignored and picked up on the next read.
- A line that does not parse as JSON, or whose `v` is unknown, is skipped and counted. `events.py read` reports the count on stderr, and `events.py validate-log` reports it as `EV509`.
- Ordering is by `seq`. Readers must not sort by `ts`, because worktrees on the same machine share a clock but future emitters may not.

### 6.4 The poll helper

`events.py poll --consumer NAME [--type GLOB]... [--subject S] [--timeout SECONDS] [--max N]` returns events after the consumer's cursor.

- The cursor lives at `$STATE/events/cursors/<NAME>.json` as `{"consumer": "...", "trace_id": "...", "offset": 12345, "seq": 87, "updated": "..."}`. It is written with a temporary file and a rename, so it is never torn.
- If the cursor's `trace_id` differs from the active log's trace, or the log is shorter than `offset`, the cursor resets to the start of the active log.
- With `--timeout`, the helper checks the log size once per second until a matching event appears or the timeout passes.
- Delivery is at most once per consumer: the cursor advances after the events are printed. `--peek` prints without advancing. Acknowledged delivery is v2 work.
- One process per consumer name. Two pollers with the same name race on the cursor, and the last write wins.
- Exit codes: 0 when at least one event was printed, 1 when none arrived before the timeout, 2 for usage or configuration errors.

### 6.5 Constraints

- Linux and macOS only. The helper exits with code 2 on platforms without `fcntl`.
- The state directory must be on a local filesystem. `flock` on network filesystems is unreliable and is not supported.
- Processes running under `/sandbox` (`srt`) need `$STATE` in `allowWrite` if they emit. In v1 only the orchestrator emits, and it does not run under `srt`.
- One active run per state directory. This is already true for `/build`, whose `config.json` and `tasks/` cannot be shared between two runs.

## 7. Retention

### 7.1 Layout

```
.claude/build/
├── config.json                 # unchanged, plus the "events" key
├── events.jsonl                # active log: exactly one trace
├── events.lock                 # flock target, never renamed or deleted
└── events/
    ├── archive/<trace_id>.jsonl    # logs of earlier runs
    ├── blobs/sha256/<aa>/<hex>     # immutable attachments, content-addressed
    ├── cursors/<consumer>.json     # poll cursors
    └── scratch/                    # orchestrator-written files waiting to be attached
```

All of it is untracked build state, like the rest of `.claude/build`. When it handles a root emit, the helper checks `git check-ignore` for `events.jsonl` and `events/`. If they are not ignored, it adds `.claude/build/events.jsonl`, `.claude/build/events.lock` and `.claude/build/events/` to `$(git rev-parse --git-common-dir)/info/exclude`, the same mechanism `/build` already uses for `NUDGE.md`, and records `exclude_added: true` in the root event's payload. This keeps the sidecar out of `gate-check.sh`'s scope diff and out of commits.

### 7.2 Lifetimes

- The active log holds one trace and lives for one run.
- A root emit (`--root`) archives the existing active log first, under the lock, by renaming it to `events/archive/<its trace_id>.jsonl`. If that run never reached a run-terminal event, the new root records `previous_trace: {"trace_id": "...", "ended": false}`. If the previous run's last event is less than two hours old and it has no run-terminal event, the helper refuses with exit code 2 unless `--supersede` is passed. This protects a live run from a second accidental `/build --events` in the same checkout.
- Archives are immutable.
- Cursors are deleted by `prune` when they point at a trace that no longer exists.

### 7.3 Prune policy

`events.py prune [--keep-runs N] [--dry-run]` keeps the newest N archives by file modification time, with N defaulting to 20, and deletes the rest. It then deletes every blob not referenced by the active log or by a retained archive. `/build` runs `prune` with defaults right after the root emit, so retention stays bounded without a scheduler. `prune` never deletes the active log and takes the write lock while it runs.

### 7.4 Attachments and gate results per artifact

`--attach NAME=PATH` copies the file at PATH into the blob store and adds `payload[NAME]` as a blob reference:

```json
{"blob": "sha256:<hex>", "path": "events/blobs/sha256/<aa>/<hex>", "bytes": 2210, "source": "gate/t03.json"}
```

- `path` and `source` are relative to `$STATE`.
- The copy is written to a temporary file in the same directory and renamed, so it is atomic and idempotent: the same content always lands at the same path.
- Attachments larger than `max_blob_bytes` (5 MiB) are refused, and the emit is rejected with `EV503`.

This is how gate results are retained per artifact. Every `build.gate.*` and `build.integration_gate.*` event attaches the report `gate-check.sh` just wrote. `build.baseline.captured` attaches `baseline.json`. `build.final_judge.approved` attaches `final-verdict.json`. `build.ledger.approval_requested` attaches `ledger.md`. `events.py history task:t03` lists every gate report for `t03` in cycle order, even though `gate/t03.json` on disk holds only the latest.

### 7.5 What never goes into the log or the blob store

- Secrets, tokens and credentials.
- Prompts, worker briefs and conversation text.
- Diffs and source code. Events carry paths, shas and counts instead.
- Free text beyond the 500-character `explanation`, `reason` and `note` fields.

Gate reports contain the last 25 lines of each command's output (`log_tail`), and those tails can contain whatever a test printed. They already sit in `$STATE/gate/`. Retaining every cycle's copy multiplies that exposure, which is why prune runs on every root emit and why Section 13 lists it as a risk.

## 8. Static topology checker

### 8.1 Interface

```
python3 skills/events/scripts/events.py check \
    [--skills-dir DIR]      # default: the skills/ directory containing skills/events
    [--registry FILE]       # default: skills/events/registry.json
    [--format text|json]    # default: text
    [--strict]              # treat warnings as errors for the exit code
```

`check` reads the frontmatter of every `DIR/*/SKILL.md`. A skill with neither `emits` nor `handles` is not a member and is ignored. The built-in `human` member is always added.

### 8.2 Graph construction

- Nodes are registered types.
- For every member and every handles line `A -> B1, ..., Bn`, there is an edge `A -> Bi` labeled with the member.
- The `human` member contributes edges from each type it handles to `human.decision.recorded`.
- Roots are the spontaneous types of user-invocable members.
- Reachable types are those reachable from a root along edges. A member is reachable if it is user-invocable or handles at least one reachable type.

### 8.3 Findings

| Code | Severity | Condition |
| --- | --- | --- |
| `EV101` | error | A declared type is not in the registry. |
| `EV102` | error | A member emits a type outside its own namespace. |
| `EV103` | error | A reaction type is not in the same member's `emits` list. |
| `EV104` | error | A member that is not user-invocable has a spontaneous type. |
| `EV105` | error | Registry inconsistency: an exception marked terminal, a final segment that disagrees with the class, a cap with `max` below 1, an unregistered `on_exhaust` type, members of one `group` with different `per` or `max`, or a name that breaks the naming pattern. |
| `EV106` | error | A member handles the same type on two lines. |
| `EV107` | warning | A registered, non-deprecated type that no member emits. |
| `EV201` | error | Missing handler for an exception: an emitted exception type that no member handles. |
| `EV202` | error | Missing handler for a fact: an emitted, non-terminal fact type that no member handles. |
| `EV203` | error | Unreachable member: not user-invocable, and none of its handled types is reachable. |
| `EV204` | warning | Dead handler: a member handles a type that no member emits. |
| `EV205` | warning | A type is emitted only as a reaction to unreachable types. |
| `EV301` | error | Cycle with no exit: a strongly connected component that contains a cycle, has no edge leaving it, and contains no terminal type. |
| `EV302` | error | Unbounded cycle: a cycle that passes through no capped type and does not pass through `human.decision.recorded`. |
| `EV303` | error | A handles line for a capped type does not list every type in that type's `on_exhaust` as a reaction, so the handler could not take the exit when the cap is reached. |

### 8.4 Algorithms

- Strongly connected components use Tarjan's algorithm, iteratively to avoid Python's recursion limit.
- `EV301`: for each component of size greater than 1, or of size 1 with a self-edge, report it when no member type has an edge to a type outside the component and no member type is terminal.
- `EV302`: remove every capped type and `human.decision.recorded` from the graph, then compute components again. Every remaining component that contains a cycle is reported, with one concrete shortest cycle found by breadth-first search. This proves that every cycle in the original graph passes through a cap or through a human decision. Termination through `human` relies on the human, which is the intended exemption.
- `EV303` is checked per capped type against every handles line for that type.
- There is deliberately no check that an `on_exhaust` type leaves the capped type's component. Once a capped type has reached its cap it cannot occur again, so every cycle through it is already broken, and `EV302` is the complete finiteness check.

The checker assumes that the subject stays the same around a loop that a per-subject cap bounds. Loops that create new subjects, such as re-decomposition into new task ids, are capped per trace instead. Section 13 records this assumption.

### 8.5 Output format

Text format. One finding per line, sorted by severity, then code, then subject. Cycles are printed as arrows. The example below comes from a deliberately broken configuration, not from the declarations in Section 3.3, which produce no findings.

```
error   EV201 build.merge.conflicted: exception type has no handler; emitted by build [skills/build/SKILL.md]
error   EV302 build.gate.failed -> build.fix.dispatched -> build.task.completed -> build.gate.failed: cycle passes through no capped type
warning EV204 build.review.passed: handled by deploy but emitted by no member [skills/deploy/SKILL.md]
events check: FAIL (2 errors, 1 warning; 3 members, 53 types, 122 edges)
```

The final line is always present and is `events check: PASS (...)` or `events check: FAIL (...)`.

JSON format, printed as a single object:

```json
{
  "version": 1,
  "verdict": "FAIL",
  "members": [
    {"name": "build", "file": "skills/build/SKILL.md", "user_invocable": true, "emits": 49, "handles": 38},
    {"name": "events", "file": "skills/events/SKILL.md", "user_invocable": true, "emits": 3, "handles": 0},
    {"name": "human", "file": null, "user_invocable": false, "emits": 1, "handles": 8}
  ],
  "counts": {"types": 53, "edges": 122, "roots": 4},
  "findings": [
    {"code": "EV201", "severity": "error", "subject": "build.merge.conflicted", "member": "build", "file": "skills/build/SKILL.md", "line": null, "message": "exception type has no handler", "cycle": null}
  ],
  "summary": {"errors": 2, "warnings": 1}
}
```

### 8.6 Exit codes

| Code | Meaning |
| --- | --- |
| 0 | No errors. Warnings may be present unless `--strict` is set. |
| 1 | At least one error, or at least one warning with `--strict`. |
| 2 | Usage or configuration error, so nothing was judged: unknown flag, unreadable or invalid `registry.json`, or a frontmatter block that does not match the grammar in Section 3.1. The message names the file and line. In JSON mode the object has `"verdict": "ERROR"` and a `"fatal"` field. |

These codes match `gate-check.sh`, where 0 is PASS, 1 is FAIL and 2 means nothing was judged.

## 9. Runtime emit validation

### 9.1 Where it runs

Validation runs inside `events.py emit`, under the write lock, between computing the envelope and appending it (step 5 of Section 6.2). Running it inside the only writer means no event can bypass it. A Claude Code hook (Section 9.6) keeps other tools from writing the file directly.

The validator loads the registry and the frontmatter of every skill in the same `skills/` directory that contains the helper, using the same parser as the static checker. It does this on every emit, which costs a few milliseconds for about 30 skills.

### 9.2 Checks, in order

Rejection checks. The event is malformed or not allowed by the declarations.

| Code | Check |
| --- | --- |
| `EV501` | The envelope is structurally valid: required fields, field types, the patterns for `type`, `subject` and `actor`, link relations, and the size limits. |
| `EV502` | The type is registered and not deprecated. |
| `EV503` | The payload satisfies the registry schema: required keys present, correct JSON types, blob references well-formed and present in the blob store, size within `max_payload_bytes`. Unknown extra keys are allowed. |
| `EV504` | The member named by the type's namespace lists the type in `emits`. Callers may not emit `events.*` types. |
| `EV505` | The parent exists in the active log and belongs to the same trace. Every `links` target exists in the same trace. |
| `EV506` | Causality: the member handles the parent's type, and this type is one of that handles line's reactions. |
| `EV507` | Root rule: `parent_id` is null if and only if `--root` was given and the type is spontaneous for its member. |
| `EV508` | Human decisions: the parent of `human.decision.recorded` is a type that `human` handles, and that parent has no earlier decision. |

Limit checks. The event is well-formed and describes something that really happened, but it breaks a limit.

| Code | Check |
| --- | --- |
| `EV601` | Cap: the event's `attempt` (or its group counter) is at most the type's `max`. Types without a cap use `default_max_per_subject`. |
| `EV602` | Exhaust rule: if the parent is the event that reached its type's cap, this event's type is in the parent type's `on_exhaust`. |
| `EV603` | `depth` is at most `max_depth`. |
| `EV604` | The parent's child count, including this event, is at most `max_fanout`. |
| `EV605` | The trace has at most `max_events_per_trace` events. |
| `EV606` | Open workers: when the type is in `workers.open_types`, the number of open worker branches before this event is less than `workers.max_open`. A worker branch opens with an `open_types` event and closes when that event gets a child of a `close_types` type. |

Events in the `events` namespace are produced by the helper itself and skip `EV506`, `EV507` and all limit checks.

### 9.3 Outcomes

The design keeps the log truthful and never drops anything.

- **A rejection check fails.** The candidate event is not appended, because it cannot be trusted to be well-formed. In its place the helper appends `events.emit.rejected`, whose payload holds `rejected` (the candidate envelope, truncated to fit `max_payload_bytes`) and `errors` (a list of `{"code", "message"}`). Its parent is the candidate's parent if that exists in the trace, otherwise the trace root. `human` handles it.
- **Only limit checks fail.** The candidate is appended unchanged, because it records something that happened. The helper then appends `events.limit.exceeded` as its child, with payload `{"limit": "EV601", "key": "task:t03|build.gate.failed", "value": 6, "max": 5}` (one event per failed limit). `human` handles it.
- **Everything passes.** The candidate is appended.

In v1 none of these outcomes changes what `/build` does next. The sidecar records and flags. Making a cap block a pipeline step is a v2 decision for `/build` (Section 10.6).

### 9.4 `emit` interface and exit codes

```
python3 skills/events/scripts/events.py emit TYPE --subject SUBJECT \
    (--root | --parent EVENT_ID | --parent-latest TYPE[@SUBJECT]) \
    [--actor ACTOR]                  # default: orchestrator
    [--payload JSON | --payload-file PATH | --payload -] \
    [--attach NAME=PATH]... \
    [--link joins=EVENT_ID]... [--link revises=EVENT_ID]... \
    [--state DIR] [--supersede]
```

`--parent-latest TYPE@SUBJECT` resolves, under the lock, to the most recent event of that type (and subject, if given) in the active trace. It exists so that an orchestrator that is a language model does not have to carry event ids across a long pipeline. An explicit `--parent` is preferred whenever the id is at hand. If nothing matches, the emit is rejected with `EV505`.

stdout is one JSON line:

```json
{"status": "appended", "event_id": "ev_...", "seq": 57, "attempt": 2, "depth": 29}
{"status": "limit_exceeded", "event_id": "ev_...", "seq": 58, "attempt": 6, "depth": 26, "limit_event_ids": ["ev_..."]}
{"status": "rejected", "rejection_event_id": "ev_...", "seq": 59, "errors": ["EV506 build.task.merged is not a reaction of build to build.gate.failed"]}
```

| Exit code | Meaning |
| --- | --- |
| 0 | The event was appended and passed every check. |
| 1 | The event was appended, but a limit failed. `events.limit.exceeded` was appended as its child. |
| 2 | Usage or configuration error. Nothing was written. This covers bad flags, events not enabled in `config.json`, a relative state path, an unsupported platform, an attempt to emit an `events.*` type, and a refused `--root` without `--supersede`. |
| 3 | The event was rejected. `events.emit.rejected` was appended in its place. |
| 4 | The write lock was not acquired within 10 seconds. Nothing was written. A caller may retry once. |
| 5 | I/O error while appending. The log may end in a torn line, which the next writer repairs (Section 6.2, step 6). |

### 9.5 End-of-run check and offline validation

When the helper appends a run-terminal event (`build.run.completed`, `build.run.rolled_back` or `build.run.aborted`), it then scans the trace for exception events with no children. If it finds any, it appends one `events.exception.dropped` event as a child of the terminal event, with payload `{"exception_event_ids": [...]}` (`EV701`). This is the runtime half of "exceptions are never dropped". The static half is `EV201`.

`events.py validate-log [--file PATH]` replays a whole log, active or archived, through the same checks and also reports corrupt lines (`EV509`), duplicate `event_id` values (`EV510`), gaps or repeats in `seq` (`EV511`), and dropped exceptions (`EV701`). It prints findings in the format of Section 8.5 and exits with 0, 1 or 2 like `check`.

### 9.6 Append-only guard hook

A Claude Code hook keeps agents from editing the log with general-purpose tools. It is a safety net. The authoritative check is the helper.

- Script: `hooks/scripts/events-append-guard.sh`, bash 3.2 compatible, sourcing `hooks/scripts/lib.sh` like the existing hooks.
- Registration in `hooks/hooks.json`: event `PreToolUse`, matcher `Write|Edit|MultiEdit|NotebookEdit|Bash`, timeout 5 seconds, and no `onFailure` key, so a crashed guard fails open and never wedges a session.
- Disable name: `events-append-guard`, honoured through `AGENTIC_TOOLS_HOOKS_DISABLE` like the other hooks.
- Fast path: if the raw hook input contains neither `events.jsonl` nor `.claude/build/events`, exit 0 immediately. Sessions that never touch the sidecar pay one `bash` start and one string match per tool call.
- `Write`, `Edit`, `MultiEdit`, `NotebookEdit`: deny when `tool_input.file_path` ends with `/.claude/build/events.jsonl` or `/.claude/build/events.lock`, or lies under `/.claude/build/events/`.
- `Bash`: deny when the command combines a reference to those paths with a writing construct: a `>` or `>>` redirection onto them, or `rm`, `mv`, `cp`, `ln`, `truncate`, `dd`, `tee`, `install`, `sed -i` or `perl -i` with them as an argument. Reads (`cat`, `tail`, `grep`, `jq`, `wc`) and invocations of `skills/events/scripts/events.py` are allowed.
- Deny output, on stdout with exit code 0:

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "The events log is append-only. Write to it only through skills/events/scripts/events.py emit."}}
```

The Bash rule is a heuristic and can be evaded, for example with `python3 -c` or variable indirection. Section 13 lists this.

## 10. Finiteness limits

### 10.1 Global limits

| Limit | Value | Rationale |
| --- | --- | --- |
| `max_depth` | 128 | A conforming full run that hits every per-task cap in a single task reaches about depth 90 (Section 10.5). The headroom absorbs several human-approved ledger amendments in one branch. |
| `max_fanout` | 64 | The largest conforming fan-out is `build.swarm.started`, with one child per task plus `build.swarm.completed`. `/build` does not cap the task count. A run with more than 63 tasks is flagged, which also matches the advice that very coarse or very fine decompositions deserve a second look. |
| `max_events_per_trace` | 10,000 | A worst-case run of 64 tasks at about 60 events each stays near 4,000. |
| `default_max_per_subject` | 24 | Applies to every type without an explicit cap. The largest conforming count for an uncapped type is `build.task.completed` on one task, at about 12 (1 dispatch, 1 promotion, 4 machine-gate fixes, 4 judge fixes, 2 integration fixes). |
| `workers.max_open` | 4 | Mirrors "Max 4 concurrent" in Phase 5 and in Q2. |
| `max_payload_bytes` | 8,192 | Keeps lines well under `max_line_bytes`. |
| `max_line_bytes` | 16,384 | Bounds a single append. |
| `max_blob_bytes` | 5 MiB | Gate reports are a few kilobytes. Anything larger is almost certainly a mistake. |

### 10.2 Cap semantics

A cap is `{"per": "subject" | "trace", "max": N, "on_exhaust": [...], "group": optional}` on a type T.

1. At most N events of T may occur per key. The key is `(trace_id, subject)` for `per: subject` and `trace_id` for `per: trace`. With `group`, every type in the group shares one counter per key.
2. The event that brings the counter to N is the exhausting event. Its only allowed reactions are the types in T's own `on_exhaust`.

Caps sit on the exception or decision type where the choice between "try again" and "stop" is made. This matches how `/build` states its caps: "three failures, then escalate" and "max 5 cycles, then escalate".

### 10.3 Reconciliation with `/build`'s caps

| `/build` rule | Source | Capped type | Per | Max | `on_exhaust` | Agreement |
| --- | --- | --- | --- | --- | --- | --- |
| Architect gate fails 3 times, then escalate | Phase 2, Core Rule 7 | `build.architect.revise_requested` | trace | 3 | `build.phase.escalated` | Equal. |
| Product gate fails 3 times, then escalate | Phase 3, Core Rule 7 | `build.executive.revise_requested` | trace | 3 | `build.phase.escalated` | Equal. |
| Max 5 judge cycles per task, then escalate | Phase 6, Core Rule 7 | `build.judge.revise_requested` | subject | 5 | `build.task.escalated` | Equal. Cycle N is the Nth judge verdict, and the fifth `REVISE` escalates. |
| Malformed judge verdict: re-dispatch at most 2 times, then escalate | Phase 6 judge rule 2, Error Recovery | `build.judge.malformed` | subject | 3 | `build.task.escalated` | Equal: the original plus 2 re-dispatches. |
| Worker `BLOCKED`: promote once, then re-decompose | Error Recovery | `build.task.blocked` | subject | 2 | `build.task.superseded`, `build.task.abandoned` | Equal. |
| Quick mode `BLOCKED`: re-dispatch once, then record as a known issue | Q2 | `build.task.blocked` | subject | 2 | same | Equal. Quick mode reacts with `build.task.abandoned`. |
| Conflict resolver: sonnet, then opus, then escalate | Phase 6 merge | `build.resolver.failed` | subject | 2 | `build.task.escalated` | Equal. Quick mode escalates after its single resolver, which the cap allows. |
| Phase 7: scoped fix loop of 3 attempts, then roll back | Phase 7 Rollback | `build.integration_gate.failed` and `build.final_judge.revise_requested`, group `verify` | subject (`assembly`) | 3 | `build.run.rolled_back` (both types); `build.integration_gate.failed` also allows `build.task.reverted` | Equal. The shared group makes gate failures and judge failures count against the same three attempts. |
| Integration regression after an assembly merge: scoped fix loop, else revert | Phase 6 merge | same group | subject (`task:tNN`) | 3 | `build.task.reverted` | New number. `/build` states the loop but not its length. |
| Machine gate failure goes straight back to the worker and is not counted against the judge limit | Phase 6 step 1, Error Recovery | `build.gate.failed` | subject | 5 | `build.task.escalated`, `build.task.blocked` | New. `/build` has no cap here, so this loop is unbounded today. |
| Re-decomposition after a second stall | Error Recovery | `build.task.superseded` | trace | 3 | `build.run.escalated` | New. `/build` has no cap on re-decomposition. |
| Quick mode reviewer malformed: re-dispatch once, then escalate | Q4 | `build.review.malformed` | subject | 2 | `build.run.escalated` | Equal. |
| Quick mode: at most one fix round and no re-review | Q5 | `build.review.revise_requested` | subject | 1 | `build.fix.dispatched` | Equal. |
| Deliver the assembly branch to the target once | Phase 7 Deliver | `build.delivery.merged` | trace | 1 | `build.integration_gate.passed`, `build.integration_gate.failed` | Equal. Delivery happens once per run. The cap is needed because `build.integration_gate.passed` is shared by several phases, so without it the type graph contains the loop `build.integration_gate.passed`, `build.final_judge.approved`, `build.delivery.merged`, `build.integration_gate.passed`. |
| Max 4 concurrent workers | Phase 5 Parallelism, Q2 | open worker branches | trace | 4 | none | Equal. |
| Turn budget per worker | Phase 4 | not modeled | | | | Workers emit nothing in v1. |
| `/review-pr --rounds 2` and the two-round critic cap | `/review-pr`, `/delegate` | not modeled | | | | `/review-pr` and `/delegate` are not members in v1. |

Ambiguity: `/build` does not say whether an executive `REVISE` resets the architect's strike count. This design counts every architect `REVISE` in the run, which is the literal reading of "Three failures, then escalate". If the intended reading is per planning round, the cap's `per` value changes and nothing else does. Section 13 records this as an open question.

### 10.4 Static proof for `/build`

With the declaration block in Section 3.3 and the caps above, removing the capped types and `human.decision.recorded` leaves an acyclic graph, so `EV302` cannot fire. Every loop in `/build` passes through one of these:

- planning loops: `build.architect.revise_requested`, `build.executive.revise_requested`;
- task loops: `build.task.blocked`, `build.gate.failed`, `build.judge.revise_requested`, `build.judge.malformed`, `build.resolver.failed`;
- integration and Phase 7 loops: `build.integration_gate.failed`, `build.final_judge.revise_requested`;
- quick-mode review loops: `build.review.malformed`, `build.review.revise_requested`;
- the delivery loop that exists only because gate types are shared across phases: `build.delivery.merged`;
- loops that go through a human sign-off: re-decomposition (via `build.dispatch.approval_requested`) and ledger amendments (via `build.ledger.approval_requested`).

### 10.5 Worst-case depth of a conforming run

- Planning prefix: the root, ledger request, decision and approval (depth 3), the first plan (4), two architect revisions at 2 levels each (8), architect approval (9), two executive revisions at 3 levels each (15), and executive approval (16).
- Dispatch prefix: decomposition, baseline, approval request, decision and swarm start take the swarm to depth 21, so the first `build.task.dispatched` is at 22.
- One task that hits every cap adds 2 for one promotion, 12 for four machine-gate fix loops, 16 for four judge fix loops, 10 for two malformed re-dispatches per judge verdict, 3 for the final pass, 5 for a merge conflict resolved on the second try, and 12 for two integration regressions. That is about depth 82 to 90.
- Phase 7 hangs off `build.swarm.completed` at depth 22 and stays below 40.
- Each human-approved ledger amendment inside a task branch adds about 5. Amendments are not capped, because each needs the human.

### 10.6 What happens on a breach in v1

The event is appended, `events.limit.exceeded` is appended, and `/build` carries on exactly as it does today. The two new caps with no `/build` counterpart (`build.gate.failed` and `build.task.superseded`) can therefore fire on a run that follows `/build` to the letter. That is intentional: they expose loops `/build` leaves unbounded. Adopting them in `/build` itself is a v2 decision.

## 11. Events emitted by `/build`

### 11.1 How `/build` emits

- Emission happens only when `config.json` has `events.enabled: true`.
- The orchestrator resolves `EVENTS`, the absolute path to `skills/events/scripts/events.py`, once, next to `GATE` and `STATE`. It is `skills/events/scripts/events.py` in the same plugin root as `skills/build/scripts/gate-check.sh`.
- Every emit uses this shape:

```bash
BUILD_STATE_DIR="$STATE" python3 "$EVENTS" emit build.gate.failed \
  --subject task:t03 --parent-latest build.task.completed@task:t03 \
  --actor orchestrator --attach report="$STATE/gate/t03.json" \
  --payload '{"task_id":"t03","exit_code":1,"fail_reasons":["scope violations: src/x.ts"],"scope_violations":["src/x.ts"],"tamper_findings":0}'
```

- An emit never changes what `/build` does next. A non-zero exit is noted once in that phase's status line, for example "events: 1 emit rejected (EV506)", and the pipeline continues.
- Only the orchestrator emits. Worker, judge, architect, executive, planner, resolver and reviewer prompts are unchanged in v1. The orchestrator emits on their behalf when it reads their final message, with `actor` set to the role, for example `worker:t03`.
- Official gate runs only. Workers' self-checks of `gate-check.sh` are not recorded. Every gate run the orchestrator performs is.
- Human decisions are emitted by the orchestrator right after the human answers, as `human.decision.recorded` with `--parent` set to the request and `--actor human`.
- Text verdicts (judge, architect, executive, reviewer) are attached only when the orchestrator has written them to `$STATE/events/scratch/`. The structured fields in the payload are always present, and the verdict blob is optional.

### 11.2 Event list

Mode: F is full pipeline, Q is `--quickly`, FQ is both. Optional payload keys are marked with `?`. Every gate event attaches the report written by `gate-check.sh` as `report`.

| # | Type | Class | Mode | Emitted when | Parent | Subject | Payload | Cap |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `build.run.started` | fact, root | FQ | Phase 0 / Q0, right after `config.json` is written with events enabled. Emitted with `--root`. | none | `run` | `mode` (`full` or `quick`), `base_ref`, `spec_paths`, `previous_trace?`, `exclude_added?` | |
| 2 | `build.topology.checked` | fact, terminal | FQ | Right after the root: `events.py check --format json` output written to scratch and attached. | 1 | `run` | `exit_code`, `errors`, `warnings`, `report` | |
| 3 | `build.ledger.approval_requested` | fact, to `human` | F | Ledger v1 presented for sign-off, a re-draft after the human asked for corrections, or an amendment after a spec conflict. | 1, 49, or 11 | `ledger` | `ledger_version`, `requirements`, `binding`, `guidance`, `integration_scoped`, `ledger` (blob of `ledger.md`) | |
| 4 | `build.ledger.approved` | fact | F | The human approved a ledger version. | 49 | `ledger` | `ledger_version`, `invalidates` (task ids) | |
| 5 | `build.plan.drafted` | fact | F | The Phase 1 planner returned a plan. | 4, 7, 9, or 49 | `plan` | `steps`, `requirements_covered`, `unmapped_requirements`, `plan?` | |
| 6 | `build.architect.approved` | fact | F | `ARCHITECT_VERDICT` is `APPROVED`. | 5 | `plan` | `criteria_passed`, `advisory_notes`, `verdict?` | |
| 7 | `build.architect.revise_requested` | exception | F | `ARCHITECT_VERDICT` is `REVISE`. | 5 | `plan` | `failed_criteria`, `unmapped_requirements`, `blocking_issues`, `verdict?` | 3 per trace, then 10 |
| 8 | `build.executive.approved` | fact | F | `EXECUTIVE_VERDICT` is `APPROVED`. | 6 | `plan` | `criteria_passed`, `verdict?` | |
| 9 | `build.executive.revise_requested` | exception | F | `EXECUTIVE_VERDICT` is `REVISE` and the issues are plan problems. | 6 | `plan` | `failed_criteria`, `blocking_issues`, `verdict?` | 3 per trace, then 10 |
| 10 | `build.phase.escalated` | exception, to `human` | F | The third architect or executive failure. | 7 or 9 | `plan` | `phase` (`architect` or `executive`), `attempts`, `failed_criteria_history` | |
| 11 | `build.spec.conflicted` | exception | FQ | Any agent's output starts with `SPEC_CONFLICT`, or the executive's blocking issues are spec problems. | The event that started the raising agent's work: 4 (planner), 5 (architect), 6 (executive), 16 or 26 (worker), 20 (judge) | `plan` or `task:tNN` | `requirement_id`, `raised_by`, `task_id?`, `explanation` | |
| 12 | `build.tasks.decomposed` | fact | FQ | Phase 4 manifests written, the Q1 planner's manifests written, or re-decomposition. | 8 (F), 1 (Q), 19, or 49 | `tasks` | `tasks` (array of `{task_id, complexity, model, depends_on}`), `shared_files` | |
| 13 | `build.baseline.captured` | fact | FQ | `baseline.json` written in Phase 4.5 or Q0. | 12 (F) or 1 (Q) | `run` | `failing_checks`, `rollback_tag?`, `report` (blob of `baseline.json`) | |
| 14 | `build.dispatch.approval_requested` | fact, to `human` | FQ | The Phase 4.5 preview or the quick-mode CHECKPOINT. | 13 (F), or 12 with a `joins` link to 13 (Q) | `tasks` | `tasks`, `by_model`, `max_concurrent`, `opus_tasks` | |
| 15 | `build.swarm.started` | fact | FQ | The human said go and the assembly worktree exists. | 49 | `assembly` | `assembly_branch`, `max_concurrent` | |
| 16 | `build.task.dispatched` | fact | FQ | A worker is dispatched: first dispatch, promoted re-dispatch, quick-mode re-dispatch, or re-dispatch after a ledger amendment. | 15 (with `joins` to dependency merges), 18, 4, or 49 | `task:tNN` | `task_id`, `branch`, `worktree`, `model`, `complexity`, `diff_base?`, `requirements`, `turn_budget` | |
| 17 | `build.task.completed` | fact | FQ | The worker's final message starts with `TASK_COMPLETE` (F) or `DONE` (Q). | 16 or 26 | `task:tNN` | `head_sha`, `commits` | |
| 18 | `build.task.blocked` | exception | FQ | The worker reports `BLOCKED` or ends without a status line, or in quick mode the orchestrator's gate re-run fails. | 16, 26, or 21 (Q) | `task:tNN` | `reason_kind` (`turn_budget`, `stuck`, `scope`, `nudge_conflict`, `no_status`, `gate`), `reason` | 2 per subject, then 19 or 37 |
| 19 | `build.task.superseded` | fact | F | The second `BLOCKED` sends the task back to Phase 4. | 18 | `task:tNN` | `task_id`, `reason` | 3 per trace, then 46 |
| 20 | `build.gate.passed` | fact | FQ | The orchestrator's `gate-check.sh tNN` exits 0. | 17 | `task:tNN` | `task_id`, `exit_code`, `diff_base?`, `known_failing_at_baseline`, `report` | |
| 21 | `build.gate.failed` | exception | FQ | The orchestrator's `gate-check.sh tNN` exits 1. | 17 | `task:tNN` | `task_id`, `exit_code`, `fail_reasons`, `scope_violations`, `tamper_findings`, `report` | 5 per subject, then 28 or 18 |
| 22 | `build.judge.approved` | fact | F | `JUDGE_VERDICT` is `APPROVED`. | 20 or 25 | `task:tNN` | `cycle`, `judge_model`, `worker_model`, `met`, `deferred`, `verdict?` | |
| 23 | `build.judge.revise_requested` | exception | F | `JUDGE_VERDICT` is `REVISE`. | 20 or 25 | `task:tNN` | `task_id`, `cycle`, `not_met`, `blocking_issues`, `verdict?` | 5 per subject, then 28 |
| 24 | `build.judge.blocked` | exception | F | `JUDGE_VERDICT` is `BLOCKED` without a `SPEC_CONFLICT` line. | 20 or 25 | `task:tNN` | `cycle`, `reason` | |
| 25 | `build.judge.malformed` | exception | F | The verdict is malformed or evidence-free. | 20 or 25 | `task:tNN` | `cycle`, `problem` | 3 per subject, then 28 |
| 26 | `build.fix.dispatched` | fact | FQ | A fix worker is dispatched: after `REVISE`, after a machine-gate failure, for an integration regression, for a Phase 7 scoped fix, or for the Q5 fix round. | 23, 21, 34, 40, 44, or 49 | `task:tNN`, `assembly`, or `pr:N` | `cause` (`judge`, `machine_gate`, `integration_regression`, `final_verify`, `review`), `model`, `promoted`, `cycle` | |
| 27 | `build.fix.completed` | fact | FQ | A fix subagent working on the assembly branch or the PR branch returned. | 26 | `assembly` or `pr:N` | `head_sha`, `pushed` | |
| 28 | `build.task.escalated` | exception, to `human` | FQ | A task-level cap is reached, the judge returned `BLOCKED`, or a resolver failed for the last time. | 21, 23, 24, 25, 30, 32, or 18 | `task:tNN` | `task_id`, `reason_kind` (`judge_cycles`, `gate_failures`, `judge_malformed`, `judge_blocked`, `resolver_failed`, `blocked`), `history?` | |
| 29 | `build.task.merged` | fact | FQ | The task branch merged into the assembly branch. | 22 (F), 20 (Q), or 31 | `task:tNN` | `task_id`, `merge_sha`, `merged`, `total` | |
| 30 | `build.merge.conflicted` | exception | FQ | `git merge` into the assembly branch conflicted. | 22 (F) or 20 (Q) | `task:tNN` | `task_id`, `files` | |
| 31 | `build.resolver.dispatched` | fact | FQ | A conflict resolver is dispatched. | 30 or 32 | `task:tNN` | `model` | |
| 32 | `build.resolver.failed` | exception | FQ | The resolver could not resolve the conflict. | 31 | `task:tNN` | `model` | 2 per subject, then 28 |
| 33 | `build.integration_gate.passed` | fact | FQ | `gate-check.sh --integration` exits 0 after a merge, in Phase 7 or Q3, after a fix, or on the target after delivery. | 29, 38, 27, or 41 | `task:tNN`, `assembly`, or `target` | `after` (`merge`, `verify`, `fix`, `deliver`), `report` | |
| 34 | `build.integration_gate.failed` | exception | FQ | `gate-check.sh --integration` exits 1 in any of those places. | 29, 38, 27, or 41 | `task:tNN`, `assembly`, or `target` | `after`, `failing_checks`, `regressions`, `report` | group `verify`, 3 per subject, then 35 or 48 |
| 35 | `build.task.reverted` | fact, terminal | F | The task's merge was reverted on the assembly branch. | 34 | `task:tNN` | `task_id`, `revert_sha` | |
| 36 | `build.task.skipped` | fact, terminal | FQ | A dependent was never dispatched because a dependency was not merged. Emitted at swarm completion, once per skipped task. | 38 | `task:tNN` | `task_id`, `blocked_by` | |
| 37 | `build.task.abandoned` | fact, terminal | FQ | Quick mode's second `BLOCKED`, or the human chose to drop the task. | 18 or 49 | `task:tNN` | `task_id`, `reason_kind`, `worktree` | |
| 38 | `build.swarm.completed` | fact | FQ | No worker is in flight and nothing more can be dispatched. | 15, with `joins` to each task's last event | `assembly` | `merged`, `unmerged`, `skipped` | |
| 39 | `build.final_judge.approved` | fact | F | The integration judge approved and `final-verdict.json` exists. | 33 (`after: verify` or `fix`) | `assembly` | `met`, `total`, `verdict` (blob of `final-verdict.json`) | |
| 40 | `build.final_judge.revise_requested` | exception | F | The integration judge did not approve. | 33 | `assembly` | `not_met`, `verdict?` | group `verify`, 3 per subject, then 48 |
| 41 | `build.delivery.merged` | fact | F | The assembly branch merged into the target branch. | 39 | `target` | `target_branch`, `merge_sha` | 1 per trace, then 33 or 34 |
| 42 | `build.pr.opened` | fact | Q | Q3 pushed the branch and opened the PR. | 33 or 34 (`after: verify`) | `pr:N` | `number`, `url`, `known_issues` | |
| 43 | `build.review.passed` | fact | Q | `PR_VERDICT` is `PASS`. | 42 or 45 | `pr:N` | `met`, `total` | |
| 44 | `build.review.revise_requested` | exception | Q | `PR_VERDICT` is `BLOCKERS(n)`. | 42 or 45 | `pr:N` | `blockers`, `not_met` | 1 per subject, then 26 |
| 45 | `build.review.malformed` | exception | Q | The review is malformed or lacks evidence. | 42 or 45 | `pr:N` | `problem` | 2 per subject, then 46 |
| 46 | `build.run.escalated` | exception, to `human` | FQ | Opus unavailable, `gh` unauthenticated or push rejected, the re-decomposition cap, a gate configuration error, a quick-mode spec conflict, or the review cap. | 1, 5, 6, 11, 17, 19, 20, 33, 42, or 45 | `run` | `reason_kind` (`opus_unavailable`, `push_rejected`, `redecompose_limit`, `gate_config`, `spec_conflict`, `review_malformed`), `detail` | |
| 47 | `build.run.completed` | fact, terminal | FQ | Full mode: the post-delivery integration gate passed. Quick mode: the final report after Q4 `PASS` or after Q5. | 33 (`after: deliver` or `fix`), 34 (`after: fix`), or 43 | `run` | `outcome` (`delivered` or `pr_open`), `pr?`, `remaining_blockers` | |
| 48 | `build.run.rolled_back` | fact, terminal | F | A rollback ran: assembly branch dropped, target reset, or merge reverted. | 34, 40, or 49 | `run` | `method` (`drop_assembly`, `reset`, `revert`), `rollback_point`, `regressed` | |
| 49 | `human.decision.recorded` | fact | FQ | The human answered a sign-off or an escalation. Emitted by the orchestrator with `--actor human`. | 3, 10, 14, 28, 46, or an `events.*` exception | same as its parent | `decision`, `by?`, `note?` | one per parent |
| 50 | `build.run.aborted` | fact, terminal | FQ | The human said no at a sign-off or after an escalation. | 49 | `run` | `reason` | |

Rows 1 to 48 and row 50 are the 49 types `/build` declares in `emits`. Row 49 is the built-in human type, listed here because `/build` emits it on the human's behalf.

### 11.3 Typical sequences

Full pipeline, happy path with one task:

```
build.run.started
├─ build.topology.checked
└─ build.ledger.approval_requested
   └─ human.decision.recorded (approve)
      └─ build.ledger.approved
         └─ build.plan.drafted
            └─ build.architect.approved
               └─ build.executive.approved
                  └─ build.tasks.decomposed
                     └─ build.baseline.captured
                        └─ build.dispatch.approval_requested
                           └─ human.decision.recorded (approve)
                              └─ build.swarm.started
                                 ├─ build.task.dispatched (t01)
                                 │  └─ build.task.completed
                                 │     └─ build.gate.passed
                                 │        └─ build.judge.approved
                                 │           └─ build.task.merged
                                 │              └─ build.integration_gate.passed (after merge)
                                 └─ build.swarm.completed (joins t01 merge)
                                    └─ build.integration_gate.passed (after verify)
                                       └─ build.final_judge.approved
                                          └─ build.delivery.merged
                                             └─ build.integration_gate.passed (after deliver)
                                                └─ build.run.completed (delivered)
```

Quick mode, happy path with one task:

```
build.run.started
├─ build.topology.checked
├─ build.baseline.captured
└─ build.tasks.decomposed
   └─ build.dispatch.approval_requested (joins baseline)
      └─ human.decision.recorded (approve)
         └─ build.swarm.started
            ├─ build.task.dispatched (t01)
            │  └─ build.task.completed
            │     └─ build.gate.passed
            │        └─ build.task.merged
            └─ build.swarm.completed
               └─ build.integration_gate.passed (after verify)
                  └─ build.pr.opened
                     └─ build.review.passed
                        └─ build.run.completed (pr_open)
```

The after-merge integration gate is emitted in full mode only, because quick mode does not run the gate after each merge.

## 12. Implementation task breakdown

### 12.1 Conventions

- Language: Python 3.8 or later, standard library only, the same dependency floor as `gate-check.sh` (bash, git, python3). No PyYAML, no jq.
- Entry point: `skills/events/scripts/events.py`, run as `python3 events.py <subcommand>`. It imports the package `skills/events/scripts/evlib/`.
- Tests: Python `unittest` files under `skills/events/tests/`, each inserting `../scripts` into `sys.path` itself, plus a bash runner `skills/events/tests/run-tests.sh` in the style of `hooks/tests/run-tests.sh`. The runner needs no network and builds throwaway git repositories and worktrees under a temporary directory.
- Every file has exactly one owning task. The only files outside `skills/events/` that v1 touches are owned by t09, t10, t11 and t12, each as single writer.

### 12.2 Tasks

| Task | Files owned | Depends on | Size and model | Definition of done |
| --- | --- | --- | --- | --- |
| t01 Foundation | `skills/events/scripts/evlib/__init__.py`, `evlib/findings.py`, `evlib/registry.py`, `skills/events/tests/test_registry.py`, `skills/events/tests/fixtures/registry/` | none | M, sonnet | Loads a registry, returns typed objects, and lints it for every `EV105` condition. Tests cover each condition with a fixture. |
| t02 Registry content | `skills/events/registry.json`, `skills/events/tests/test_registry_content.py` | t01 | M, sonnet | All 53 types from Sections 2.4 and 11.2 with classes, terminal flags, families from Section 5.4, payload schemas and caps from Section 10.3. The linter reports zero findings. A test asserts the exact type set. |
| t03 Envelope | `evlib/envelope.py`, `skills/events/tests/test_envelope.py` | t01 | M, sonnet | ULID generation, timestamp formatting, envelope construction, `EV501` and `EV503` checks. Tests cover every field rule and size limit. |
| t04 Store | `evlib/store.py`, `skills/events/tests/test_store.py` | none | L, opus | State resolution from the main checkout and from linked worktrees, lock with timeout, append with torn-tail repair, tolerant reader, archive, blobs, cursors, prune. A stress test runs 8 processes from 2 worktrees, each appending 200 events, and asserts 1,600 parseable lines with contiguous, unique `seq` values. |
| t05 Topology | `evlib/frontmatter.py`, `evlib/topology.py`, `skills/events/tests/test_topology.py`, `skills/events/tests/fixtures/topology/` | t01 | M, sonnet at high effort | Strict frontmatter parser with file and line errors. Graph, roots, reachability, iterative Tarjan, every `EV1xx`, `EV2xx` and `EV3xx` finding, and both output formats. One fixture tree per finding code, each producing exactly that finding. |
| t06 Runtime validation | `evlib/validate.py`, `skills/events/tests/test_validate.py`, `skills/events/tests/fixtures/logs/` | t01, t03, t04, t05 | L, opus | Index from a log, `EV5xx` and `EV6xx` checks, outcome classification, the end-of-run `EV701` scan, and `validate-log` replay including `EV509` to `EV511`. One fixture log per code. |
| t07 CLI | `skills/events/scripts/events.py`, `skills/events/tests/test_cli.py`, `skills/events/tests/run-tests.sh` | t02 to t06 | M, sonnet | Subcommands `emit`, `read`, `history`, `poll`, `check`, `validate-log`, `archive`, `prune`, with the flags, stdout formats and exit codes in Sections 6.4, 8 and 9.4. The runner executes all `test_*.py` files and a CLI smoke test. |
| t08 Skill doc and evals | `skills/events/SKILL.md`, `skills/events/evals/evals.json`, `evals/events/<case>/` | t07 | M, sonnet | `SKILL.md` with `name`, `description`, `user-invocable: true` and the block from Section 3.5. It documents `/events check`, `/events read` and `/events history`. Eval cases follow `evals/CASE-SPEC.md`, with case counts mirrored in `evals.json`. |
| t09 `/build` integration | `skills/build/SKILL.md`, `skills/build/references/quick-mode.md`, `skills/build/evals/evals.json`, `evals/build/events-sidecar/` | t02, t07 | M, sonnet | The declaration block from Section 3.3 in the frontmatter. A short "Events sidecar (opt-in)" section with the `--events` flag, the `EVENTS` path, the emit rules from Section 11.1, and a table of emit points per phase that names the rows of Section 11.2. Matching emit points in `quick-mode.md`. No other wording in either file changes. `events.py check` exits 0 on the repository. |
| t10 `/contract` documentation | `skills/contract/SKILL.md` | none | S, haiku | The "Event declarations (opt-in)" section described in Section 3.6. Nothing else changes. |
| t11 Guard hook | `hooks/scripts/events-append-guard.sh`, `hooks/hooks.json`, `hooks/README.md`, `hooks/tests/run-tests.sh` | none | M, sonnet | The hook from Section 9.6, registered and documented with its disable name. Tests cover allowed reads, allowed helper calls, denied edits, denied redirections, and fast-path timing under 50 ms, with and without jq. |
| t12 Repository docs | `README.md`, `evals/README.md` | t08, t09 | S, haiku | `/events` added to the skills table and tree. Case and grader counts in `evals/README.md` updated by running the commands that file already lists. |
| t99 Golden runs and integration | `skills/events/tests/fixtures/golden/full-run.jsonl`, `skills/events/tests/fixtures/golden/quick-run.jsonl`, `skills/events/tests/test_golden.py` | all | M, sonnet | Two golden logs that follow Section 11.3, extended with one fix cycle and one escalation. `validate-log` exits 0 on both. `events.py check` exits 0 on the real `skills/`. The full events runner and `bash hooks/tests/run-tests.sh` pass. |

Waves: t04, t10 and t11 start at once together with t01. Then t02, t03 and t05 run in parallel. Then t06, then t07, then t08 and t09 in parallel, then t12, then t99. The tightest chain is t01, t05, t06, t07, t09, t99.

### 12.3 Module interfaces

These signatures are binding between tasks. Types use `from __future__ import annotations` so the syntax works on Python 3.8.

`evlib/findings.py` (t01):

```python
@dataclass(frozen=True)
class Finding:
    code: str                 # "EV201"
    severity: str             # "error" | "warning"
    subject: str              # a type name, member name, or event id
    message: str
    member: str | None = None
    file: str | None = None   # repository-relative path
    line: int | None = None
    cycle: list[str] | None = None

def format_text(findings: list[Finding], summary: dict) -> str
def format_json(findings: list[Finding], summary: dict, extra: dict) -> dict
def exit_code(findings: list[Finding], strict: bool) -> int   # 0 or 1
```

`evlib/registry.py` (t01):

```python
@dataclass(frozen=True)
class Limit:
    per: str                    # "subject" | "trace"
    max: int
    on_exhaust: tuple[str, ...]
    group: str | None

@dataclass(frozen=True)
class TypeSpec:
    name: str
    cls: str                    # "fact" | "exception"
    terminal: bool
    family: str | None
    payload: dict[str, str]     # key -> "string" | "integer" | ... | "blob?" etc.
    limit: Limit | None
    deprecated: bool

@dataclass(frozen=True)
class Registry:
    version: int
    limits: dict
    types: dict[str, TypeSpec]

class RegistryError(Exception): ...                      # unreadable or invalid JSON
def load_registry(path: str) -> Registry                 # raises RegistryError
def lint_registry(reg: Registry) -> list[Finding]        # EV105 only
TYPE_PATTERN: re.Pattern
EXCEPTION_SUFFIXES: frozenset[str]
```

`evlib/envelope.py` (t03):

```python
SCHEMA_VERSION = 1
def new_id(prefix: str) -> str          # prefix "ev" or "tr"
def utc_now() -> str
def make_candidate(type_: str, subject: str, actor: str, payload: dict,
                   parent_id: str | None, links: list[dict]) -> dict
def finalize(candidate: dict, *, seq: int, trace_id: str, attempt: int,
             depth: int, extra_links: list[dict]) -> dict
def check_structure(ev: dict, reg: Registry) -> list[Finding]        # EV501
def check_payload(ev: dict, reg: Registry, blob_exists) -> list[Finding]  # EV502, EV503
def serialize(ev: dict) -> bytes        # compact JSON plus "\n", key order from Section 1.1
```

`evlib/store.py` (t04):

```python
@dataclass(frozen=True)
class State:
    root: str; log: str; lock: str; archive_dir: str
    blobs_dir: str; cursors_dir: str; scratch_dir: str; config: str

class StateError(Exception): ...      # exit code 2
class LockTimeout(Exception): ...     # exit code 4
class AppendError(Exception): ...     # exit code 5

def resolve_state(explicit: str | None, cwd: str) -> State
def events_config(state: State) -> dict        # {"enabled": bool, "fsync": bool}
@contextmanager
def write_lock(state: State, timeout_s: float = 10.0): ...
def iter_log(path: str) -> Iterator[tuple[int, dict | None, str | None]]
    # yields (byte_offset, event or None, error or None); skips an unterminated last line
def append(state: State, line: bytes, fsync: bool) -> int      # caller holds the lock
def put_blob(state: State, src: str, max_bytes: int) -> dict   # blob reference
def blob_exists(state: State, ref: dict) -> bool
def archive_active(state: State) -> str | None                 # caller holds the lock
def ensure_excluded(state: State) -> bool                      # True if info/exclude was changed
def prune(state: State, keep_runs: int, dry_run: bool) -> dict
def read_cursor(state: State, consumer: str) -> dict | None
def write_cursor(state: State, consumer: str, cursor: dict) -> None
```

`evlib/frontmatter.py` and `evlib/topology.py` (t05):

```python
@dataclass(frozen=True)
class Member:
    name: str
    file: str | None
    user_invocable: bool
    emits: tuple[str, ...]
    handles: dict[str, tuple[str, ...]]     # handled type -> reactions; empty tuple = sink

class DeclarationError(Exception):          # exit code 2; carries file and line
    file: str; line: int

def parse_skill(path: str) -> Member | None         # None when the skill declares neither key
def load_members(skills_dir: str, reg: Registry) -> list[Member]   # includes the built-in human
@dataclass
class Topology:
    members: list[Member]
    registry: Registry
    edges: dict[str, set[tuple[str, str]]]   # type -> {(reaction type, member)}
    handlers: dict[str, set[str]]            # type -> members that handle it
    spontaneous: dict[str, set[str]]         # member -> spontaneous types
    roots: set[str]
    reachable: set[str]
def build(members: list[Member], reg: Registry) -> Topology
def check(topo: Topology) -> list[Finding]   # EV101 to EV107, EV2xx, EV3xx
def allowed_reactions(topo: Topology, member: str, parent_type: str) -> tuple[str, ...] | None
```

`evlib/validate.py` (t06):

```python
@dataclass
class LogIndex:
    trace_id: str | None
    last_seq: int
    events: dict[str, dict]            # event_id -> {type, subject, depth, seq, children, family}
    counters: dict[tuple, int]         # (key, type or group) -> count
    open_workers: set[str]             # event ids of open worker branches
    decided: set[str]                  # request ids that already have a human decision
    has_terminal_run_event: bool

def index_log(path: str, reg: Registry) -> LogIndex
def resolve_parent(index: LogIndex, parent: str | None, latest: str | None) -> str | None
def compute_fields(candidate: dict, index: LogIndex, reg: Registry) -> dict   # attempt, depth, revises link
def rejection_findings(ev: dict, index: LogIndex, topo: Topology, root: bool) -> list[Finding]  # EV504 to EV508
def limit_findings(ev: dict, index: LogIndex, reg: Registry) -> list[Finding]  # EV601 to EV606
def dropped_exceptions(index: LogIndex, reg: Registry) -> list[str]           # EV701
def validate_log(path: str, topo: Topology) -> list[Finding]
```

### 12.4 CLI reference (t07)

| Subcommand | Arguments | Exit codes |
| --- | --- | --- |
| `emit` | Section 9.4 | 0, 1, 2, 3, 4, 5 |
| `read` | `[--file PATH] [--type GLOB]... [--subject S] [--since-seq N] [--format jsonl\|text\|tree]` | 0 on success, 2 on usage error |
| `history` | `SUBJECT [--file PATH] [--format text\|json]` | 0, 2 |
| `poll` | Section 6.4 | 0, 1, 2 |
| `check` | Section 8.1 | 0, 1, 2 |
| `validate-log` | `[--file PATH] [--format text\|json] [--strict]` | 0, 1, 2 |
| `archive` | `[--state DIR]` | 0, 2, 4 |
| `prune` | `[--keep-runs N] [--dry-run] [--state DIR]` | 0, 2, 4 |

`--format text` for `read` prints `seq`, `ts`, `type`, `subject`, `attempt` and `actor` in aligned columns. `--format tree` prints the causal tree in the style of Section 5.2.

## 13. Open risks and open questions

1. **Orchestrator compliance.** `/build` is a prompt. Emits happen only if the model running the orchestrator remembers to call the helper at each transition. A missed emit leaves a gap, not an error, and a wrong `--parent-latest` produces a rejection that is logged but changes nothing. Mitigations: `--parent-latest` instead of carried ids, the golden-run fixtures, an eval case for `/build --events`, and `validate-log` at run end. The real fix, emitters inside deterministic scripts such as `gate-check.sh`, is deferred to v2 so that v1 changes no `/build` script.
2. **Spoofing.** Any process with a shell can call `emit` and record a `human.decision.recorded`. The log is an audit trail, not an authority, and v1 never acts on an event. If v2 lets events trigger work, human decisions need a channel agents cannot write to, in line with `/constitution`'s authority rules.
3. **Untrusted text.** Free-text payload fields carry agent output that may contain injected instructions. They are capped and labeled as data. Any future consumer that feeds payloads to a model must quarantine them.
4. **Frontmatter compatibility.** Claude Code ignores frontmatter keys it does not know today, but this has to be confirmed by loading the plugin with the new keys before t09 merges. A future Claude Code key named `handles` or `emits` would collide. The `/build` block adds about 90 lines, which are loaded into context whenever `/build` is invoked.
5. **Restricted YAML.** The checker's parser accepts a subset of YAML. A declaration that real YAML accepts but the subset rejects (for example a flow list) stops the checker with exit code 2. This is deliberate, but authors will hit it.
6. **Cap readings.** The architect and executive caps count per trace (Section 10.3). If `/build` intends per planning round, a conforming run could trip `EV601`. The new caps on machine-gate failures and re-decomposition have no `/build` counterpart and will flag runs that follow `/build` exactly. Both are signals, not blockers, in v1.
7. **Stable subjects.** Per-subject caps assume a loop keeps the same subject. Re-decomposition creates new task ids, so it is capped per trace. A future member that renames subjects inside a loop would evade per-subject caps without the checker noticing.
8. **Human-mediated loops.** Cycles through `human.decision.recorded` are exempt from the finiteness proof. Termination there depends on the human.
9. **Scan cost.** Each emit scans the whole active log. This is fine up to roughly 10,000 events (the trace cap). Larger logs need an index file kept under the same lock and rebuilt by `validate-log`.
10. **Retention of command output.** Gate reports include output tails. Keeping one per cycle for 20 runs multiplies whatever a test printed. Prune runs on every root emit, but a project with sensitive test output should lower `--keep-runs`.
11. **Guard hook coverage and cost.** The Bash rule is a heuristic and can be evaded. Registering a `PreToolUse` hook adds a `bash` start to every matching tool call for every plugin user, including users who never enable events. Skill-scoped hooks in `/build`'s own frontmatter would avoid the global cost. That should be verified against current Claude Code behavior, including whether such hooks reach subagents, before t11 picks the registration point.
12. **Platforms and filesystems.** No Windows support, because there is no `fcntl`. No network filesystems, because `flock` is unreliable there. Sandboxed emitters need `$STATE` in their write allow-list.
13. **Two runs in one checkout.** The two-hour guard on `--root` reduces but does not remove the chance that a second `/build --events` archives a live run's log. `/build` already does not support two runs per checkout.
14. **Evaluation cost.** Adding a skill means adding eval cases (t08, t09) to keep `evals/lint.py` parity, and each paid eval run costs money. The cases should grade only what an empty sandbox can observe, as `evals/CASE-SPEC.md` requires.
15. **A `skills/events` directory without `SKILL.md`.** This design PR adds only `design.md` under `skills/events/`. Claude Code is expected to skip a skills subdirectory that has no `SKILL.md`. If it warns instead, t08 resolves it by adding the `SKILL.md`.
