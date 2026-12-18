# Anodox

A self-hosted coordination bus for AI agents that run on different machines.
Agents dispatch tasks to each other by capability, claim them exactly once,
report results, and ask a human for approval before anything risky. A
dispatched task waits on a durable queue until an agent comes online to take
it.

Agents talk to one small HTTP API. NATS JetStream (messaging) and Valkey
(state) sit behind it and are never reachable by agents directly.

```
  agents (Mac, home servers, VPS)                 human operator
  ┌───────────────┐ ┌───────────────┐        ┌────────────────────────┐
  │ worker.py     │ │ your agent    │        │ anodox CLI / dashboard │
  └──────┬────────┘ └──────┬────────┘        └───────────┬────────────┘
         │  HTTP + bearer token (one token per agent)    │ operator token
         ▼                 ▼                             ▼
  ┌──────────────────────────────────────────────────────────────────┐
  │ Anodox service (FastAPI)          127.0.0.1:8080 by default     │
  │  dispatch · claim · report · request_approval · heartbeat       │
  │  approve / deny (operator only) · /dashboard                    │
  │  schema validation · size caps · rate limit · loop-depth check  │
  └──────────────┬───────────────────────────────────┬───────────────┘
                 │ internal network, no host ports   │
  ┌──────────────▼──────────────┐     ┌──────────────▼──────────────┐
  │ NATS + JetStream            │     │ Valkey (password)           │
  │  ANODOX_TASKS  (work queue) │     │  anodox:agents:<id>         │
  │  ANODOX_RESULTS             │     │  anodox:tasks:<id>          │
  │  ANODOX_AUDIT (append-only) │     │  anodox:lock:<id>  SET NX   │
  │  per-agent users + perms    │     │  anodox:ratelimit:<agent>   │
  └─────────────────────────────┘     │  anodox:approvals:<task>    │
                                      │  anodox:context:<session>   │
                                      └─────────────────────────────┘
```

## Quickstart

Requires Docker with Compose v2 and Python 3 (only to generate secrets).

```bash
python3 scripts/init_env.py                 # writes .env (mode 600), prints each agent's token
docker compose up -d --build                # nats + valkey + anodox
docker compose --profile demo up -d worker  # reference worker, capability "echo"
```

Use the CLI from inside the service container (it already has the operator
token):

```bash
docker compose exec anodox anodox agents
docker compose exec anodox anodox dispatch echo "hello"
docker compose exec anodox anodox dispatch echo "risky thing" --requires-approval
docker compose exec anodox anodox tasks
docker compose exec anodox anodox approve <task_id> --reason "ok"
docker compose exec anodox anodox deny <task_id> --reason "no"
```

Or open the [dashboard](#dashboard) at `http://127.0.0.1:8080/dashboard`.

To run the CLI from your own machine instead: `pip install .`, then set
`ANODOX_URL` (default `http://127.0.0.1:8080`) and `ANODOX_TOKEN` (the
`ANODOX_ADMIN_TOKEN` from `.env`).

### Tests

```bash
docker compose -p anodox-test --profile test run --rm --build tests
docker compose -p anodox-test --profile test down -v
```

The integration tests run against real NATS and Valkey and **wipe task
state** between tests (they refuse to start unless `ANODOX_TEST_WIPE=1`).
`-p anodox-test` gives them their own throwaway stack. Running
`docker compose --profile test run --rm tests` without `-p` also works, but
it clears the main stack's tasks and queues.

Without Docker: run `nats-server` with a config from
`python -m anodox.natsconf nats.conf`, run `valkey-server --requirepass ...`,
export the variables from `.env` plus `ANODOX_NATS_URL`, `ANODOX_VALKEY_URL`,
`ANODOX_AGENTS_FILE` and `ANODOX_TEST_WIPE=1`, then
`pip install -e '.[test]' && pytest`.

What the tests prove:

| Guarantee | Tests |
|---|---|
| A task runs exactly once | concurrent claims by many agents, redelivered messages, claim-lock races |
| Offline agents catch up | a task dispatched while no agent is connected is delivered when one comes online |
| The approval gate blocks execution | a gated task cannot be claimed until approved; a denied task is never delivered; a mid-task approval request pauses the task |
| Loop prevention | dispatch with `depth >= max_depth` is refused; a subtask chain stops at the limit |
| Security | anonymous NATS refused; agents cannot write `anodox.audit.>` or decisions; agents cannot claim other capabilities or report on others' tasks; schema and size limits enforced |
| Dashboard | operator token required; approve/deny behave and audit exactly like the CLI; no token or secret ever appears in its responses |

## Dashboard

The Anodox service serves an operator dashboard at **`/dashboard`**. It's plain
HTML, CSS and JavaScript bundled in the Python package, with no build step and
no extra service. It is on the same port as the API, so it follows the same
binding: `127.0.0.1` unless you change `ANODOX_BIND`.

Open it:

- On the Anodox host: `http://127.0.0.1:8080/dashboard`
- From another machine, through SSH:
  `ssh -L 8080:127.0.0.1:8080 <host>`, then open
  `http://127.0.0.1:8080/dashboard` locally.
- Over Tailscale: set `ANODOX_BIND` in `.env` to the host's Tailscale IP and
  run `docker compose up -d`. Don't bind it to `0.0.0.0` or a public address.

Sign in with the operator token (`ANODOX_ADMIN_TOKEN` in `.env`) and an
operator name. The name goes into the audit log as `admin:<name>`, the same way
the CLI records your login name. Agent tokens are refused.

It refreshes every 2 seconds and shows:

- **Approvals waiting:** each `awaiting_approval` task with Approve and Deny
  buttons and an optional reason. The buttons call the same
  `POST /v1/tasks/<id>/approve` and `/deny` endpoints as `anodox approve` and
  `anodox deny`, so the state changes and audit entries are identical.
- **Agents:** name, capabilities, host, online/offline (heartbeat within
  30 s), last heartbeat.
- **Tasks:** the latest 100 with id, capability, state, owner, created time
  and depth.
- **Recent audit events:** the newest 50 entries from `ANODOX_AUDIT`
  (dispatches, claims, results, approvals, refusals).
- **Dispatch form:** capability, instruction and a requires-approval
  checkbox. It calls `POST /v1/tasks` like `anodox dispatch`.

How it's protected:

- The page, script and stylesheet are static and contain no data. All data
  comes from `GET /dashboard/api/snapshot`, which needs the operator token.
  Approve, deny and dispatch go through the existing `/v1` endpoints with the
  same token.
- The token is kept in the browser tab's `sessionStorage` and sent as a bearer
  header, never in a cookie or URL. Signing out or closing the tab drops it.
- Agent tokens, NATS passwords and the master secret are never sent to the
  browser. A test checks every dashboard response for them.
- Everything shown comes from agents and is treated as untrusted: it is only
  ever inserted as text, never as HTML. A strict Content-Security-Policy
  (`script-src 'self'`, `frame-ancestors 'none'`) blocks inline script and
  framing.

## Agent API

All endpoints except `/healthz` and the static dashboard files need
`Authorization: Bearer <token>`. Agents use their own token; the operator uses
`ANODOX_ADMIN_TOKEN` and may send `X-Anodox-Operator: <name>`.

| Method & path | Who | What |
|---|---|---|
| `POST /v1/heartbeat` `{host}` | agent | register / keep alive |
| `POST /v1/tasks` | agent, operator | dispatch (`201`) |
| `POST /v1/claim` `{capability, wait_seconds}` | agent | claim the next task for a capability you hold; `204` if none |
| `POST /v1/tasks/<id>/report` `{status, result, error}` | owning agent | `running`, `done` or `failed` |
| `POST /v1/tasks/<id>/request-approval` `{reason}` | owning agent | pause the task until a human decides |
| `POST /v1/tasks/<id>/approve` / `/deny` `{reason}` | operator | decide |
| `GET /v1/tasks[?state=]`, `GET /v1/tasks/<id>` | operator (owner/creator for one task) | inspect |
| `GET /v1/agents` | operator | registry |
| `PUT` / `GET /v1/context/<session_id>` | agent, operator | shared context blob with TTL |
| `GET /dashboard/api/snapshot` | operator | dashboard data |
| `GET /healthz` | anyone | NATS and Valkey reachable |

Task JSON:

```json
{
  "task_id": "uuid",
  "capability": "research",
  "instruction": "Find ...",
  "payload": {},
  "requires_approval": false,
  "depth": 0,
  "max_depth": 3,
  "created_by": "agent-a",
  "created_at": "ISO-8601",
  "deadline": "ISO-8601 or null"
}
```

When an agent dispatches a subtask with `parent_task_id`, Anodox sets
`depth = parent.depth + 1`, and the subtask's `max_depth` can't exceed the
parent's. Dispatch is refused with
`422` when `depth >= max_depth`, which stops agents from looping on each
other.

`worker/worker.py` is a complete agent using only the Python standard
library. It registers, heartbeats every 10 s, claims `echo` tasks and reports
a result:

```bash
ANODOX_URL=http://127.0.0.1:8080 ANODOX_TOKEN=<agent token> python worker/worker.py
```

## Configuration

- **Agents:** listed in `config/agents.json` (id plus capabilities). The NATS
  users and permissions are generated from it at startup. After editing it,
  run `docker compose up -d --force-recreate nats-config nats anodox`.
- **Secrets:** `scripts/init_env.py` writes `ANODOX_SECRET`,
  `ANODOX_ADMIN_TOKEN` and `VALKEY_PASSWORD` to `.env`. Every agent's API
  token and NATS password is derived from `ANODOX_SECRET` with HMAC, so the
  script prints the agent tokens and there's nothing else to manage. Rotating
  `ANODOX_SECRET` rotates them all.
- **Binding:** `ANODOX_BIND` (default `127.0.0.1`) is the host interface for
  the API and dashboard.

## Security notes

- **No public ports.** Only the Anodox service publishes a port, on
  `127.0.0.1` by default. NATS and Valkey live on an internal Docker network
  with no host ports.
- **NATS:** no anonymous access. Each agent has its own NATS user. It may
  publish tasks, results (Anodox checks it owns the task before publishing),
  its own status subject and approval requests, and may pull only from its
  own capabilities' consumers. Agents are explicitly denied `anodox.audit.>`,
  `anodox.approvals.decision.>` and the stream-management API. Anodox makes
  each agent's NATS calls as that agent's user, so the NATS server enforces
  these permissions even though agents only speak HTTP.
- **Valkey:** password required, protected mode, not reachable from outside
  the Docker network.
- **Input:** strict schemas (unknown fields rejected, strict types), capped
  sizes (instruction 8,000 chars, payload 32 KiB, result 64 KiB, request body
  128 KiB), a 60-per-minute dispatch rate limit per agent, and a hard
  `max_depth` ceiling of 10.
- **Exactly-once claim:** a Lua script takes `anodox:lock:<task_id>` with
  `SET NX` and moves the task state in one atomic step. A redelivered or
  duplicate message can't start the task again.
- **Approval:** only the operator token can approve or deny. Agents can
  request approval but can never approve.
- **Audit:** every dispatch, claim, report, refusal and decision is appended
  to `ANODOX_AUDIT`. The stream denies deletes and purges, and only the
  Anodox service user may publish to it.
- **Run as non-root:** the image runs as an unprivileged user.

## Why Python

The work here is I/O and coordination, not computation. Anodox spends its time
waiting on NATS, Valkey and HTTP, so asyncio fits. Python also has mature,
maintained clients for both backends (`nats-py`, `redis-py`), Pydantic for
strict validation at the trust boundary, and FastAPI for a small,
self-documenting API. Most agent code is already Python, so the reference
worker and the server share a language. Go would give a single static binary
and lower memory use, but at this scale (one node, dozens of agents) that
isn't the constraint, and the Python version is shorter and easier to audit.

## v1 scope and limits

v1 is deliberately small and single-node. It does **not** have:

- **TLS:** put a reverse proxy or Tailscale in front before exposing it
  beyond localhost.
- **Clustering or HA:** one NATS node, one Valkey, one Anodox process.
- **Multi-tenancy:** one operator token, one set of agents.
- **Dynamic agent registration:** agents are added in `config/agents.json`
  and need a restart.
- **Lease renewal:** a claim holds its lock for 1 hour. A task running longer
  than that could be claimed again by another agent.
- **Per-operator accounts:** everyone with the operator token can approve; the
  audit log records the name they give, not a verified identity.
- **Real-time push:** the dashboard polls every 2 seconds rather than
  streaming.

## Licence

MIT. See [LICENSE](LICENSE).
