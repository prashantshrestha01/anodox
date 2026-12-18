"""Anodox rules: the five agent verbs plus the human-only approval decisions.

Task states:
    pending -> claimed -> [running] -> done | failed
    awaiting_approval -> pending (approved, not yet claimed) | claimed (approved, already owned) | denied
    claimed/running -> awaiting_approval (agent asked for approval mid-task)
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from anodox.bus import Bus
from anodox.config import Settings
from anodox.models import ClaimRequest, DispatchRequest, ReportRequest, Task, now_iso
from anodox.store import ONLINE_WINDOW, Store

log = logging.getLogger("anodox")

DISPATCH_LIMIT = 60  # per agent ...
DISPATCH_WINDOW = 60  # ... per this many seconds
DASHBOARD_AUDIT_EVENTS = 50


class AnodoxError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class Principal:
    id: str  # agent id, or "admin:<operator>"
    is_admin: bool

    @property
    def nats_actor(self) -> str | None:
        """Agents act on NATS as their own user; the operator acts as the service."""
        return None if self.is_admin else self.id


class Anodox:
    def __init__(self, settings: Settings, store: Store, bus: Bus):
        self.settings = settings
        self.store = store
        self.bus = bus

    # --- dispatch ----------------------------------------------------------
    async def dispatch(self, p: Principal, req: DispatchRequest) -> dict[str, Any]:
        if not p.is_admin and not await self.store.within_rate_limit(p.id, DISPATCH_LIMIT, DISPATCH_WINDOW):
            raise AnodoxError(429, f"rate limit: max {DISPATCH_LIMIT} dispatches per {DISPATCH_WINDOW}s")
        if req.capability not in self.settings.capabilities:
            raise AnodoxError(422, f"no agent is configured with capability {req.capability!r}")
        if req.deadline and req.deadline <= datetime.now(UTC):
            raise AnodoxError(422, "deadline is in the past")

        depth, max_depth = req.depth, req.max_depth
        parent_id = str(req.parent_task_id) if req.parent_task_id else None
        if parent_id:
            parent = await self.store.get_task(parent_id)
            if parent is None:
                raise AnodoxError(404, "parent task not found")
            if not p.is_admin and p.id not in (parent["owner"], parent["created_by"]):
                raise AnodoxError(403, "parent task belongs to another agent")
            # A subtask is always deeper than its parent and can never loosen the limit.
            depth = max(depth, parent["depth"] + 1)
            max_depth = min(max_depth, parent["max_depth"])
        if depth >= max_depth:
            await self.bus.audit("task.refused", p.id, None, reason="loop_depth", capability=req.capability,
                                 depth=depth, max_depth=max_depth, parent_task_id=parent_id)
            raise AnodoxError(422, f"loop prevention: depth {depth} >= max_depth {max_depth}")

        task = Task(
            task_id=str(uuid.uuid4()),
            capability=req.capability,
            instruction=req.instruction,
            payload=req.payload,
            requires_approval=req.requires_approval,
            depth=depth,
            max_depth=max_depth,
            created_by=p.id,
            created_at=now_iso(),
            deadline=req.deadline.astimezone(UTC).isoformat(timespec="milliseconds") if req.deadline else None,
            parent_task_id=parent_id,
        )
        if task.requires_approval:
            # Gate: the task is NOT published to any queue until a human approves it.
            await self.store.create_task(task, "awaiting_approval")
            await self._open_approval(p, task.task_id, reason="requires_approval set at dispatch")
        else:
            await self.store.create_task(task, "pending")
            await self._enqueue(p, task, revert_to="failed")
        await self.bus.audit("task.dispatched", p.id, task.task_id, capability=task.capability,
                             depth=depth, requires_approval=task.requires_approval)
        return await self.store.get_task(task.task_id)

    async def _enqueue(self, p: Principal, task: Task, revert_to: str) -> None:
        try:
            await self.bus.publish_task(p.nats_actor, task)
        except Exception as e:
            log.exception("publish failed for task %s", task.task_id)
            await self.store.transition(task.task_id, ["pending"], {"state": revert_to, "error": "enqueue failed"})
            raise AnodoxError(503, "message bus unavailable; task not queued") from e

    # --- claim -------------------------------------------------------------
    async def claim(self, p: Principal, req: ClaimRequest) -> dict[str, Any] | None:
        self._require_agent(p)
        if req.capability not in self.settings.agents[p.id].capabilities:
            raise AnodoxError(403, f"agent {p.id!r} does not have capability {req.capability!r}")
        give_up = time.monotonic() + req.wait_seconds
        while True:
            msg = await self.bus.fetch_task(p.id, req.capability, timeout=max(give_up - time.monotonic(), 0.25))
            if msg is None:
                return None
            try:
                task_id = str(uuid.UUID(json.loads(msg.data)["task_id"]))
            except (ValueError, KeyError, TypeError):
                await msg.term()  # malformed message: never retry it
                continue
            won, state = await self.store.claim(task_id, p.id)
            # Ack either way: if we lost, the task was already claimed (or is no longer
            # claimable), so this delivery is a duplicate that must not run again.
            await msg.ack_sync()
            if not won:
                log.info("dropped duplicate/stale delivery of %s (state=%s)", task_id, state)
                continue
            task = await self.store.get_task(task_id)
            if task["deadline"] and task["deadline"] < now_iso():
                await self.store.transition(task_id, ["claimed"], {"state": "failed", "error": "deadline exceeded",
                                                                    "finished_at": now_iso()})
                await self.bus.audit("task.expired", p.id, task_id)
                continue
            await self.bus.audit("task.claimed", p.id, task_id, capability=req.capability)
            return task

    # --- report ------------------------------------------------------------
    async def report(self, p: Principal, task_id: str, req: ReportRequest) -> dict[str, Any]:
        self._require_agent(p)
        task = await self._get_owned(p, task_id)
        if req.status == "running":
            ok, state = await self.store.transition(task_id, ["claimed"], {"state": "running"}, owner=p.id)
            if not ok:
                raise self._state_conflict(state, "mark running")
            await self.bus.audit("task.running", p.id, task_id)
            return await self.store.get_task(task_id)

        now = now_iso()
        ok, prev = await self.store.transition(
            task_id, ["claimed", "running"],
            {"state": req.status, "error": req.error or "", "finished_at": now}, owner=p.id,
        )
        if not ok:
            raise self._state_conflict(prev, "report")
        body = {"task_id": task_id, "agent_id": p.id, "status": req.status, "result": req.result,
                "error": req.error, "reported_at": now}
        try:
            await self.bus.publish_result(p.id, task_id, body)
        except Exception as e:
            log.exception("result publish failed for %s", task_id)
            await self.store.transition(task_id, [req.status], {"state": prev, "finished_at": ""})
            raise AnodoxError(503, "message bus unavailable; result not recorded, retry") from e
        await self.bus.audit("task.reported", p.id, task_id, status=req.status, capability=task["capability"])
        return await self.store.get_task(task_id)

    # --- approvals ---------------------------------------------------------
    async def request_approval(self, p: Principal, task_id: str, reason: str) -> dict[str, Any]:
        """An agent pauses its own claimed task until a human decides."""
        self._require_agent(p)
        await self._get_owned(p, task_id)
        ok, state = await self.store.transition(task_id, ["claimed", "running"], {"state": "awaiting_approval"},
                                                owner=p.id)
        if not ok:
            raise self._state_conflict(state, "request approval")
        await self._open_approval(p, task_id, reason)
        return await self.store.get_task(task_id)

    async def _open_approval(self, p: Principal, task_id: str, reason: str) -> None:
        now = now_iso()
        await self.store.set_approval(task_id, {"status": "requested", "requested_by": p.id, "requested_at": now,
                                                "reason": reason, "decided_by": "", "decided_at": "",
                                                "decision_reason": ""})
        await self.bus.publish_approval_request(p.nats_actor, {"task_id": task_id, "requested_by": p.id,
                                                               "reason": reason, "at": now})
        await self.bus.audit("approval.requested", p.id, task_id, reason=reason)

    async def decide(self, p: Principal, task_id: str, approve: bool, reason: str) -> dict[str, Any]:
        """Human-only. Agents hold agent tokens and are rejected here, so no self-approval."""
        if not p.is_admin:
            raise AnodoxError(403, "only a human operator can approve or deny")
        task = await self.store.get_task(task_id)
        if task is None:
            raise AnodoxError(404, "task not found")
        owned = bool(task["owner"])
        new_state = ("claimed" if owned else "pending") if approve else "denied"
        fields = {"state": new_state}
        if not approve:
            fields |= {"finished_at": now_iso(), "error": "denied by operator"}
        ok, state = await self.store.transition(task_id, ["awaiting_approval"], fields)
        if not ok:
            raise self._state_conflict(state, "decide")

        decision = "approved" if approve else "denied"
        now = now_iso()
        await self.store.set_approval(task_id, {"status": decision, "decided_by": p.id, "decided_at": now,
                                                "decision_reason": reason})
        if approve and not owned:
            try:
                await self._enqueue(p, Task.model_validate({k: task[k] for k in Task.model_fields}),
                                    revert_to="awaiting_approval")
            except AnodoxError:
                await self.store.set_approval(task_id, {"status": "requested", "decided_by": "", "decided_at": ""})
                raise
        await self.bus.publish_decision(task_id, {"task_id": task_id, "decision": decision, "by": p.id,
                                                  "reason": reason, "at": now})
        await self.bus.audit(f"approval.{decision}", p.id, task_id, reason=reason)
        return await self.store.get_task(task_id)

    # --- heartbeat ---------------------------------------------------------
    async def heartbeat(self, p: Principal, host: str) -> dict[str, Any]:
        self._require_agent(p)
        agent = self.settings.agents[p.id]
        first = await self.store.heartbeat(p.id, agent.capabilities, host)
        await self.bus.publish_status(p.id, {"agent_id": p.id, "host": host, "status": "online", "at": now_iso()})
        if first:
            await self.bus.audit("agent.registered", p.id, None, host=host, capabilities=list(agent.capabilities))
        return {"agent_id": p.id, "capabilities": list(agent.capabilities), "registered": first}

    # --- reads -------------------------------------------------------------
    async def get_task(self, p: Principal, task_id: str) -> dict[str, Any]:
        task = await self.store.get_task(task_id)
        if task is None or not (p.is_admin or p.id in (task["owner"], task["created_by"])):
            raise AnodoxError(404, "task not found")
        task["approval"] = await self.store.get_approval(task_id) or None
        task["result"] = await self.bus.get_result(task_id) if task["state"] in ("done", "failed") else None
        return task

    async def list_tasks(self, p: Principal, state: str | None) -> list[dict[str, Any]]:
        self._require_admin(p)
        return await self.store.list_tasks(state)

    async def list_agents(self, p: Principal) -> list[dict[str, Any]]:
        self._require_admin(p)
        now = datetime.now(UTC)
        out = []
        for agent in self.settings.agents.values():
            reg = await self.store.get_agent(agent.agent_id)
            last = reg.get("last_heartbeat")
            online = bool(last) and (now - datetime.fromisoformat(last)).total_seconds() < ONLINE_WINDOW
            out.append({"agent_id": agent.agent_id, "capabilities": list(agent.capabilities),
                        "host": reg.get("host", ""), "last_heartbeat": last, "online": online})
        return out

    async def dashboard(self, p: Principal) -> dict[str, Any]:
        """Everything the operator dashboard shows, in one admin-only read."""
        self._require_admin(p)
        approvals = await self.store.list_tasks("awaiting_approval")
        for task in approvals:
            task["approval"] = await self.store.get_approval(task["task_id"]) or None
        return {
            "agents": await self.list_agents(p),
            "tasks": await self.store.list_tasks(),
            "approvals": approvals,
            "audit": await self.bus.recent_audit(DASHBOARD_AUDIT_EVENTS),
            "generated_at": now_iso(),
        }

    # --- helpers -----------------------------------------------------------
    async def _get_owned(self, p: Principal, task_id: str) -> dict[str, Any]:
        task = await self.store.get_task(task_id)
        if task is None:
            raise AnodoxError(404, "task not found")
        if task["owner"] != p.id:
            raise AnodoxError(403, "task is not claimed by this agent")
        return task

    @staticmethod
    def _state_conflict(state: str, action: str) -> AnodoxError:
        if state == "awaiting_approval":
            return AnodoxError(409, f"cannot {action}: task is awaiting human approval")
        return AnodoxError(409, f"cannot {action}: task is {state or 'missing'}")

    @staticmethod
    def _require_agent(p: Principal) -> None:
        if p.is_admin:
            raise AnodoxError(403, "this endpoint is for agents")

    @staticmethod
    def _require_admin(p: Principal) -> None:
        if not p.is_admin:
            raise AnodoxError(403, "operator token required")
