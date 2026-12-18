"""Valkey state plane. Owns every key under anodox:* and makes each state
transition atomic (Lua), so concurrent claims/reports/approvals cannot race."""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis

from anodox.models import Task, now_iso

TASK_TTL = 30 * 86_400  # task + approval records are kept 30 days
LOCK_TTL = 3_600  # claim lease
ONLINE_WINDOW = 30  # seconds since last heartbeat to count as online

# Claim = state must be 'pending' AND the SET NX lock must be won, atomically.
_CLAIM = """
local cur = redis.call('HGET', KEYS[1], 'state')
if cur ~= 'pending' then return {0, cur or ''} end
if not redis.call('SET', KEYS[2], ARGV[1], 'NX', 'EX', ARGV[2]) then return {0, 'locked'} end
redis.call('HSET', KEYS[1], 'state', 'claimed', 'owner', ARGV[1], 'claimed_at', ARGV[3], 'updated_at', ARGV[3])
return {1, cur}
"""

# Compare-and-set on task state (optionally also on owner).
_TRANSITION = """
local cur = redis.call('HGET', KEYS[1], 'state')
if not cur then return {0, ''} end
local ok = false
for _, s in ipairs(cjson.decode(ARGV[1])) do if s == cur then ok = true end end
if ok and ARGV[2] ~= '' and redis.call('HGET', KEYS[1], 'owner') ~= ARGV[2] then ok = false end
if not ok then return {0, cur} end
for k, v in pairs(cjson.decode(ARGV[3])) do redis.call('HSET', KEYS[1], k, v) end
return {1, cur}
"""


def _task_key(task_id: str) -> str:
    return f"anodox:tasks:{task_id}"


class Store:
    def __init__(self, redis: Redis):
        self.r = redis
        self._claim = redis.register_script(_CLAIM)
        self._transition = redis.register_script(_TRANSITION)

    # --- tasks -------------------------------------------------------------
    async def create_task(self, task: Task, state: str) -> None:
        key = _task_key(task.task_id)
        async with self.r.pipeline(transaction=True) as p:
            p.hset(key, mapping={
                "task": task.model_dump_json(),
                "state": state,
                "owner": "",
                "error": "",
                "created_at": task.created_at,
                "updated_at": task.created_at,
            })
            p.expire(key, TASK_TTL)
            await p.execute()

    async def claim(self, task_id: str, agent_id: str) -> tuple[bool, str]:
        ok, cur = await self._claim(
            keys=[_task_key(task_id), f"anodox:lock:{task_id}"], args=[agent_id, LOCK_TTL, now_iso()]
        )
        return bool(ok), _s(cur)

    async def transition(
        self, task_id: str, from_states: list[str], fields: dict[str, str], owner: str = ""
    ) -> tuple[bool, str]:
        """Set fields iff the task's state is in from_states (and owner matches, if given).
        Returns (applied, state_before)."""
        fields = {**fields, "updated_at": now_iso()}
        ok, cur = await self._transition(
            keys=[_task_key(task_id)], args=[json.dumps(from_states), owner, json.dumps(fields)]
        )
        return bool(ok), _s(cur)

    async def get_task(self, task_id: str) -> dict[str, Any] | None:
        return _task_view(await self.r.hgetall(_task_key(task_id)))

    async def list_tasks(self, state: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        keys = [k async for k in self.r.scan_iter(match="anodox:tasks:*", count=500)]
        async with self.r.pipeline(transaction=False) as p:
            for k in keys:
                p.hgetall(k)
            rows = await p.execute()
        tasks = [t for t in map(_task_view, rows) if t and (state is None or t["state"] == state)]
        tasks.sort(key=lambda t: t["created_at"], reverse=True)
        return tasks[:limit]

    async def lock_holder(self, task_id: str) -> str | None:
        v = await self.r.get(f"anodox:lock:{task_id}")
        return _s(v) if v is not None else None

    # --- approvals ---------------------------------------------------------
    async def set_approval(self, task_id: str, fields: dict[str, str]) -> None:
        key = f"anodox:approvals:{task_id}"
        async with self.r.pipeline(transaction=True) as p:
            p.hset(key, mapping=fields)
            p.expire(key, TASK_TTL)
            await p.execute()

    async def get_approval(self, task_id: str) -> dict[str, str]:
        return _decode(await self.r.hgetall(f"anodox:approvals:{task_id}"))

    # --- agents ------------------------------------------------------------
    async def heartbeat(self, agent_id: str, capabilities: tuple[str, ...], host: str) -> bool:
        """Upsert the registry entry. Returns True on first registration."""
        key = f"anodox:agents:{agent_id}"
        now = now_iso()
        async with self.r.pipeline(transaction=True) as p:
            p.hsetnx(key, "registered_at", now)
            p.hset(key, mapping={
                "agent_id": agent_id,
                "capabilities": json.dumps(list(capabilities)),
                "host": host,
                "last_heartbeat": now,
            })
            first, _ = await p.execute()
        return bool(first)

    async def get_agent(self, agent_id: str) -> dict[str, str]:
        return _decode(await self.r.hgetall(f"anodox:agents:{agent_id}"))

    # --- rate limit & context ----------------------------------------------
    async def within_rate_limit(self, agent_id: str, limit: int, window: int) -> bool:
        key = f"anodox:ratelimit:{agent_id}"
        async with self.r.pipeline(transaction=True) as p:
            p.incr(key)
            p.expire(key, window, nx=True)
            count, _ = await p.execute()
        return count <= limit

    async def put_context(self, session_id: str, value: str, ttl: int) -> None:
        await self.r.set(f"anodox:context:{session_id}", value, ex=ttl)

    async def get_context(self, session_id: str) -> str | None:
        v = await self.r.get(f"anodox:context:{session_id}")
        return None if v is None else _s(v)


def _s(v: Any) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


def _decode(h: dict) -> dict[str, str]:
    return {_s(k): _s(v) for k, v in h.items()}


def _task_view(raw: dict) -> dict[str, Any] | None:
    if not raw:
        return None
    h = _decode(raw)
    view: dict[str, Any] = json.loads(h.pop("task"))
    view.update(h)
    return view
