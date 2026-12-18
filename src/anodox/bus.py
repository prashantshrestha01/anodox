"""NATS + JetStream messaging plane.

The bus holds one connection as the trusted `anodox` service user (streams,
audit, approval decisions) and one lazily-opened connection per agent, used
whenever it acts on that agent's behalf. Agents never see NATS, but the broker
still enforces each agent's subject permissions, so a bug in the bus cannot let
agent A pull agent B's queue, publish audit events or approve anything.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import nats
from nats.aio.client import Client
from nats.aio.msg import Msg
from nats.errors import TimeoutError as NatsTimeout
from nats.js import JetStreamContext
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy, DiscardPolicy, RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import NotFoundError

from anodox.config import SERVICE_NATS_USER, Settings, nats_password
from anodox.models import Task, now_iso

DAY = 86_400
GiB = 1024**3

# Explicit retention limits on every stream.
STREAMS = [
    StreamConfig(
        name="ANODOX_TASKS",
        subjects=["anodox.tasks.>"],
        retention=RetentionPolicy.WORK_QUEUE,  # a task message is removed once acked
        storage=StorageType.FILE,
        max_age=7 * DAY,
        max_msgs=100_000,
        max_bytes=1 * GiB,
        max_msg_size=128 * 1024,
        discard=DiscardPolicy.NEW,  # when full, refuse new tasks rather than drop queued ones
        duplicate_window=120,  # Nats-Msg-Id = task_id dedupes retried publishes
        num_replicas=1,
    ),
    StreamConfig(
        name="ANODOX_RESULTS",
        subjects=["anodox.results.>"],
        retention=RetentionPolicy.LIMITS,
        storage=StorageType.FILE,
        max_age=30 * DAY,
        max_msgs=1_000_000,
        max_bytes=1 * GiB,
        max_msg_size=256 * 1024,
        max_msgs_per_subject=1,  # one final result per task
        discard=DiscardPolicy.OLD,
        duplicate_window=120,
        num_replicas=1,
    ),
    StreamConfig(
        name="ANODOX_AUDIT",
        subjects=["anodox.audit.>"],
        retention=RetentionPolicy.LIMITS,
        storage=StorageType.FILE,
        max_age=365 * DAY,
        max_msgs=10_000_000,
        max_bytes=2 * GiB,
        max_msg_size=64 * 1024,
        discard=DiscardPolicy.OLD,
        deny_delete=True,  # append-only: no message deletes ...
        deny_purge=True,  # ... and no purges
        num_replicas=1,
    ),
]


def consumer_name(capability: str) -> str:
    return f"cap-{capability}"


class Bus:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.nc: Client | None = None
        self.js: JetStreamContext | None = None
        self._agent_conns: dict[str, tuple[Client, JetStreamContext]] = {}
        self._conn_lock = asyncio.Lock()

    async def start(self) -> None:
        self.nc = await nats.connect(
            self.settings.nats_url,
            user=SERVICE_NATS_USER,
            password=nats_password(self.settings.secret, SERVICE_NATS_USER),
            name="anodox",
            max_reconnect_attempts=-1,
        )
        self.js = self.nc.jetstream()
        await self._ensure_streams()
        for cap in sorted(self.settings.capabilities):
            await self.js.add_consumer(
                "ANODOX_TASKS",
                ConsumerConfig(
                    durable_name=consumer_name(cap),
                    filter_subject=f"anodox.tasks.{cap}",
                    ack_policy=AckPolicy.EXPLICIT,
                    deliver_policy=DeliverPolicy.ALL,
                    ack_wait=30,
                    max_deliver=-1,
                ),
            )

    async def _ensure_streams(self) -> None:
        for cfg in STREAMS:
            try:
                await self.js.stream_info(cfg.name)
                await self.js.update_stream(cfg)
            except NotFoundError:
                await self.js.add_stream(cfg)

    async def close(self) -> None:
        for nc, _ in self._agent_conns.values():
            await nc.drain()
        if self.nc:
            await self.nc.drain()

    @property
    def connected(self) -> bool:
        return bool(self.nc and self.nc.is_connected)

    async def _as(self, actor: str | None) -> tuple[Client, JetStreamContext]:
        """Connection for an actor: the agent's own NATS user, or the service user (actor=None)."""
        if actor is None:
            return self.nc, self.js
        async with self._conn_lock:
            if actor not in self._agent_conns:
                nc = await nats.connect(
                    self.settings.nats_url,
                    user=actor,
                    password=nats_password(self.settings.secret, actor),
                    name=f"anodox-as-{actor}",
                    inbox_prefix=f"_INBOX_{actor}",
                    max_reconnect_attempts=-1,
                )
                self._agent_conns[actor] = (nc, nc.jetstream())
            return self._agent_conns[actor]

    # --- publishing --------------------------------------------------------
    async def publish_task(self, actor: str | None, task: Task) -> None:
        _, js = await self._as(actor)
        await js.publish(
            f"anodox.tasks.{task.capability}",
            task.model_dump_json().encode(),
            headers={"Nats-Msg-Id": task.task_id},
        )

    async def publish_result(self, agent_id: str, task_id: str, body: dict[str, Any]) -> None:
        _, js = await self._as(agent_id)
        await js.publish(
            f"anodox.results.{task_id}", json.dumps(body).encode(), headers={"Nats-Msg-Id": f"result-{task_id}"}
        )

    async def publish_status(self, agent_id: str, body: dict[str, Any]) -> None:
        nc, _ = await self._as(agent_id)
        await nc.publish(f"anodox.status.{agent_id}", json.dumps(body).encode())

    async def publish_approval_request(self, actor: str | None, body: dict[str, Any]) -> None:
        nc, _ = await self._as(actor)
        await nc.publish("anodox.approvals.request", json.dumps(body).encode())

    async def publish_decision(self, task_id: str, body: dict[str, Any]) -> None:
        await self.nc.publish(f"anodox.approvals.decision.{task_id}", json.dumps(body).encode())

    async def audit(self, event: str, actor: str, task_id: str | None = None, **detail: Any) -> None:
        """Append to ANODOX_AUDIT. Only the service user may publish here."""
        body = {"event": event, "actor": actor, "task_id": task_id, "at": now_iso(), "detail": detail}
        await self.js.publish(f"anodox.audit.{event}", json.dumps(body).encode())

    async def recent_audit(self, limit: int) -> list[dict[str, Any]]:
        """The newest `limit` audit entries, newest first. Read-only, by sequence number."""
        state = (await self.js.stream_info("ANODOX_AUDIT")).state
        if not state.messages:
            return []

        async def entry(seq: int) -> dict[str, Any] | None:
            try:
                return json.loads((await self.js.get_msg("ANODOX_AUDIT", seq)).data)
            except NotFoundError:
                return None  # aged out by retention while we were reading

        first = max(state.first_seq, state.last_seq - limit + 1)
        entries = await asyncio.gather(*(entry(s) for s in range(state.last_seq, first - 1, -1)))
        return [e for e in entries if e is not None]

    # --- consuming ---------------------------------------------------------
    async def fetch_task(self, agent_id: str, capability: str, timeout: float) -> Msg | None:
        """Pull the next message from the capability's durable consumer, as the agent."""
        nc, js = await self._as(agent_id)
        psub = await js.pull_subscribe_bind(durable=consumer_name(capability), stream="ANODOX_TASKS")
        try:
            msgs = await psub.fetch(1, timeout=timeout)
            return msgs[0]
        except NatsTimeout:
            return None
        finally:
            await psub.unsubscribe()

    async def get_result(self, task_id: str) -> dict[str, Any] | None:
        try:
            msg = await self.js.get_last_msg("ANODOX_RESULTS", f"anodox.results.{task_id}")
        except NotFoundError:
            return None
        return json.loads(msg.data)
