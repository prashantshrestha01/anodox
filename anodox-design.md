# Anodox — Agent Coordination Bus

**Anodox** is a self-hosted coordination bus for AI agents running on different
machines. It combines **NATS + JetStream** (messaging plane) with **Valkey**
(state plane) behind one small API, so agents dispatch tasks, claim work,
report results, and request human approval without a human copy-pasting
between sessions.

Built by Prashant Shrestha. Named after anodox.me.

## Why

Agents live in separate places (Mac, home servers, VPS). Today the human is
the messenger. Anodox replaces that with a durable bus:

- Tasks survive agent restarts (JetStream durable consumers + Valkey state).
- No task runs twice (claim locks + acknowledgements).
- Dangerous actions stop at an approval gate a human controls.
- Every dispatch, claim, result, and approval is audit-logged.

## Architecture

```
                 ┌────────────────────────────────────────────┐
                 │                ANODOX BUS                   │
                 │  (thin service: API + rules + audit)        │
                 │                                            │
   dispatch ───► │   NATS + JetStream        Valkey           │
   claim    ◄─── │   - subjects              - agent registry │
   report   ───► │   - durable streams       - task state     │
   approve  ◄─── │   - request/reply         - claim locks    │
                 │                           - rate limits    │
                 └────────────────────────────────────────────┘
        ▲              ▲                ▲               ▲
   Claude Code      Rakazo         FounderOS       Worker agents
     (Mac)          (Dell)        (orchestrator)    (server 2)
```

- **Messaging plane — NATS + JetStream:** live task dispatch, results,
  status events, approval requests. Durable streams so offline agents
  catch up; acknowledgements so nothing is processed twice.
- **State plane — Valkey:** agent registry, task state, claim locks,
  rate limits, session/context cache. Everything that is not a message.
- **Anodox layer:** one API (`dispatch`, `claim`, `report`,
  `request_approval`), per-agent permissions, loop prevention, audit log.
  Agents talk to Anodox, never directly to NATS or Valkey.

## NATS subjects

| Subject | Purpose |
|---|---|
| `anodox.tasks.<capability>` | Task dispatch by capability (e.g. `anodox.tasks.research`) |
| `anodox.results.<task_id>` | Result reporting |
| `anodox.status.<agent_id>` | Heartbeats / online state |
| `anodox.approvals.request` | Agent requests human approval |
| `anodox.approvals.decision.<task_id>` | Human decision (approve / deny) |
| `anodox.audit.>` | Audit event stream (append-only) |

JetStream streams: `ANODOX_TASKS`, `ANODOX_RESULTS`, `ANODOX_AUDIT`
(durable, explicit ack, retention limits set explicitly).

## Valkey key schema

| Key | Type | Purpose |
|---|---|---|
| `anodox:agents:<agent_id>` | hash | Registry: capabilities, host, last heartbeat |
| `anodox:tasks:<task_id>` | hash | State: pending/claimed/running/done/failed, owner, timestamps |
| `anodox:lock:<task_id>` | string + TTL | Claim lock (SET NX) — prevents double execution |
| `anodox:ratelimit:<agent_id>` | counter + TTL | Per-agent dispatch rate limit |
| `anodox:approvals:<task_id>` | hash | Approval state: requested/approved/denied, by whom, when |
| `anodox:context:<session_id>` | string | Cached shared context |

## Task format (JSON)

```json
{
  "task_id": "uuid",
  "capability": "research",
  "instruction": "…",
  "payload": {},
  "requires_approval": false,
  "max_depth": 3,
  "depth": 0,
  "created_by": "founderos",
  "created_at": "ISO-8601",
  "deadline": "ISO-8601"
}
```

`depth`/`max_depth` = loop prevention: an agent-spawned subtask increments
depth; at max_depth the bus refuses dispatch.

## Approval flow

1. Agent calls `request_approval(task)` → bus publishes to
   `anodox.approvals.request`, task state = `awaiting_approval`.
2. Human approves/denies (CLI first; dashboard later).
3. Bus publishes decision on `anodox.approvals.decision.<task_id>`.
4. Only then may the agent execute. Agents can request, never self-approve.
5. Every step lands in the audit stream.

## Security

- NATS accounts per agent, subject permissions scoped to that agent's
  capabilities. No anonymous access (NATS default is open — must disable).
- Valkey password + bind to Tailscale interface only. Never public.
- All bus traffic over Tailscale. No public ports.
- Message payloads are untrusted input (prompt-injection surface):
  validate schema, cap payload size, never execute payload content as code.
- Audit log is append-only; agents cannot publish to `anodox.audit.>`.

## v1 scope (build this, nothing more)

1. Docker Compose: NATS (JetStream on) + Valkey + Anodox service.
2. Anodox API: `dispatch`, `claim`, `report`, `request_approval`,
   `heartbeat` (HTTP or NATS request/reply — builder's choice, justify it).
3. One reference worker agent (Python) that claims a task and reports.
4. CLI: `anodox dispatch`, `anodox agents`, `anodox tasks`,
   `anodox approve <task_id>`, `anodox deny <task_id>`.
5. Tests: double-claim prevention, offline catch-up, approval gate,
   loop-depth refusal.
6. README: architecture diagram, quickstart, security notes, honest scope.

Out of scope for v1: web dashboard, multi-tenancy, clustering/HA,
public hosting.

## Repo

- GitHub: `prashantshrestha01/anodox` (main account, builder-professional)
- Licence: MIT
- Language: Python or Go (builder's choice; Go matches NATS, Python matches
  existing agent tooling — justify in README)
