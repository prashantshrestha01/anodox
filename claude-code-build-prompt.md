Build Anodox v1, an agent coordination bus. Follow the design doc exactly
(anodox-design.md in this folder). Summary:

- Docker Compose with three services: NATS with JetStream enabled, Valkey
  (password set, no public ports), and the Anodox service.
- Anodox API: dispatch, claim, report, request_approval, heartbeat.
  Agents talk only to Anodox, never directly to NATS or Valkey.
- NATS subjects: anodox.tasks.<capability>, anodox.results.<task_id>,
  anodox.status.<agent_id>, anodox.approvals.request,
  anodox.approvals.decision.<task_id>, anodox.audit.>
  JetStream streams ANODOX_TASKS, ANODOX_RESULTS, ANODOX_AUDIT with durable
  consumers, explicit acks, and explicit retention limits.
- Valkey keys: anodox:agents:<id> (registry hash), anodox:tasks:<id>
  (state hash), anodox:lock:<id> (SET NX claim lock with TTL),
  anodox:ratelimit:<agent_id>, anodox:approvals:<task_id>,
  anodox:context:<session_id>.
- Task JSON: task_id, capability, instruction, payload,
  requires_approval, depth, max_depth, created_by, created_at, deadline.
  Refuse dispatch when depth >= max_depth (loop prevention).
- Approval gate: requires_approval tasks wait in awaiting_approval until a
  human approves via CLI. Agents can request approval, never self-approve.
- Security: NATS per-agent accounts with subject permissions, no anonymous
  access; Valkey password; validate task schema and cap payload size;
  audit stream append-only, agents cannot publish to anodox.audit.>
- One reference Python worker that registers, heartbeats, claims a task,
  and reports a result.
- CLI: anodox dispatch, anodox agents, anodox tasks, anodox approve <id>,
  anodox deny <id>.
- Tests proving: double-claim prevention, offline agent catch-up via
  JetStream, approval gate blocks execution, loop-depth refusal.
- README with architecture diagram, quickstart (docker compose up),
  security notes, and honest v1 scope. MIT licence.
- Choose Python or Go and justify the choice in the README.
- Do not build a web dashboard, clustering, or multi-tenancy in v1.
- Keep it simple and working end-to-end over feature-complete.
