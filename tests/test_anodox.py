"""The four guarantees v1 must prove, plus the security boundaries around them."""

from __future__ import annotations

import asyncio
import json

import nats
import pytest

from anodox.config import agent_token, nats_password
from conftest import client_for, running_app


async def dispatch(c, **body) -> dict:
    body = {"capability": "research", "instruction": "summarise the thing"} | body
    r = await c.post("/v1/tasks", json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def claim(c, capability: str = "research", wait: float = 1) -> dict | None:
    r = await c.post("/v1/claim", json={"capability": capability, "wait_seconds": wait})
    assert r.status_code in (200, 204), r.text
    return r.json() if r.status_code == 200 else None


# --- 1. double-claim prevention ---------------------------------------------
async def test_concurrent_claims_execute_a_task_exactly_once(operator, agent):
    a, b = agent("agent-a"), agent("agent-b")
    task = await dispatch(operator)

    got = await asyncio.gather(claim(a), claim(b))

    winners = [t for t in got if t]
    assert len(winners) == 1 and winners[0]["task_id"] == task["task_id"]
    r = await operator.get(f"/v1/tasks/{task['task_id']}")
    assert r.json()["state"] == "claimed"
    assert r.json()["owner"] in ("agent-a", "agent-b")


async def test_redelivered_message_is_not_claimed_twice(anodox, operator, agent):
    """JetStream is at-least-once. A duplicate delivery of an already-claimed task
    must be dropped by the Valkey claim lock, not executed again."""
    a, b = agent("agent-a"), agent("agent-b")
    task = await dispatch(operator)
    first = await claim(a)
    assert first["task_id"] == task["task_id"]

    # Force a second copy of the same task onto the queue (fresh Msg-Id defeats dedupe).
    await anodox.state.bus.js.publish("anodox.tasks.research", json.dumps(first).encode())
    assert await claim(b) is None

    r = await operator.get(f"/v1/tasks/{task['task_id']}")
    assert r.json()["owner"] == "agent-a"


async def test_claim_lock_race_has_one_winner(anodox, operator):
    task = await dispatch(operator)
    store = anodox.state.core.store
    results = await asyncio.gather(*(store.claim(task["task_id"], f"agent-{i}") for i in range(25)))
    assert sum(won for won, _ in results) == 1
    assert await store.lock_holder(task["task_id"]) is not None


# --- 2. offline agent catch-up via JetStream --------------------------------
async def test_task_dispatched_while_agent_offline_is_delivered_later(settings):
    """Dispatch with no agent online, restart Anodox (new NATS connections, empty
    process memory), then the agent comes online and still receives the task."""
    from conftest import _wipe

    await _wipe(settings)
    async with running_app() as app1:
        async with client_for(app1, settings.admin_token, operator="test-human") as op:
            task = await dispatch(op)
        info = await app1.state.bus.js.stream_info("ANODOX_TASKS")
        assert info.state.messages == 1  # persisted in JetStream, nobody has consumed it

    async with running_app() as app2:  # Anodox restarted; agent-b connects for the first time
        async with client_for(app2, agent_token(settings.secret, "agent-b")) as b:
            reg = await b.post("/v1/heartbeat", json={"host": "laptop"})
            assert reg.json()["registered"] is True
            got = await claim(b)
            assert got and got["task_id"] == task["task_id"]
            r = await b.post(f"/v1/tasks/{task['task_id']}/report", json={"status": "done", "result": {"ok": 1}})
            assert r.json()["state"] == "done"
        info = await app2.state.bus.js.stream_info("ANODOX_TASKS")
        assert info.state.messages == 0  # acked -> removed from the work queue


# --- 3. approval gate blocks execution ---------------------------------------
async def test_approval_gate_blocks_until_human_approves(operator, agent):
    a = agent("agent-a")
    task = await dispatch(operator, requires_approval=True)
    tid = task["task_id"]
    assert task["state"] == "awaiting_approval"

    assert await claim(a) is None  # not on any queue yet

    r = await a.post(f"/v1/tasks/{tid}/approve", json={})
    assert r.status_code == 403  # agents can never approve, including their own requests

    r = await operator.post(f"/v1/tasks/{tid}/approve", json={"reason": "looks fine"})
    assert r.status_code == 200 and r.json()["state"] == "pending"

    got = await claim(a)
    assert got["task_id"] == tid
    r = await operator.get(f"/v1/tasks/{tid}")
    assert r.json()["approval"]["decided_by"] == "admin:test-human"


async def test_denied_task_is_never_delivered(operator, agent):
    a = agent("agent-a")
    task = await dispatch(operator, requires_approval=True)
    r = await operator.post(f"/v1/tasks/{task['task_id']}/deny", json={"reason": "no"})
    assert r.json()["state"] == "denied"
    assert await claim(a) is None
    r = await operator.post(f"/v1/tasks/{task['task_id']}/approve", json={})
    assert r.status_code == 409  # a decision is final


async def test_agent_requested_approval_pauses_its_own_task(operator, agent):
    a = agent("agent-a")
    await dispatch(operator)
    tid = (await claim(a))["task_id"]

    r = await a.post(f"/v1/tasks/{tid}/request-approval", json={"reason": "about to send an email"})
    assert r.json()["state"] == "awaiting_approval"

    r = await a.post(f"/v1/tasks/{tid}/report", json={"status": "done", "result": {}})
    assert r.status_code == 409  # cannot finish while waiting on a human
    assert (await a.post(f"/v1/tasks/{tid}/approve", json={})).status_code == 403

    r = await operator.post(f"/v1/tasks/{tid}/approve", json={})
    assert r.json()["state"] == "claimed" and r.json()["owner"] == "agent-a"
    r = await a.post(f"/v1/tasks/{tid}/report", json={"status": "done", "result": {"sent": True}})
    assert r.json()["state"] == "done"


# --- 4. loop-depth refusal ---------------------------------------------------
async def test_dispatch_refused_at_max_depth(operator):
    r = await operator.post("/v1/tasks", json={"capability": "research", "instruction": "x",
                                               "depth": 3, "max_depth": 3})
    assert r.status_code == 422 and "loop prevention" in r.json()["detail"]


async def test_subtask_chain_stops_at_max_depth(operator, agent):
    """Agents spawning subtasks cannot reset depth or raise max_depth."""
    a = agent("agent-a")
    await dispatch(operator, max_depth=3)
    depths = []
    for _ in range(5):
        parent = await claim(a)
        depths.append(parent["depth"])
        r = await a.post("/v1/tasks", json={"capability": "research", "instruction": "go deeper",
                                            "parent_task_id": parent["task_id"], "depth": 0, "max_depth": 10})
        if r.status_code != 201:
            break
    assert depths == [0, 1, 2]
    assert r.status_code == 422 and "depth 3 >= max_depth 3" in r.json()["detail"]


# --- security boundaries -----------------------------------------------------
async def test_agent_nats_user_cannot_write_audit_or_decide(anodox, settings):
    """Even with its own NATS credentials, an agent cannot forge audit entries or decisions."""
    js = anodox.state.bus.js
    before = (await js.stream_info("ANODOX_AUDIT")).state.messages
    errors = []

    async def on_error(e):
        errors.append(str(e))

    nc = await nats.connect(settings.nats_url, user="agent-a", password=nats_password(settings.secret, "agent-a"),
                            inbox_prefix="_INBOX_agent-a", error_cb=on_error)
    with pytest.raises(Exception):
        await nc.jetstream().publish("anodox.audit.forged", b"{}", timeout=1)
    await nc.publish("anodox.approvals.decision.x", b"approved")
    await nc.flush()
    await asyncio.sleep(0.3)
    await nc.close()

    assert sum("permissions violation" in e.lower() for e in errors) >= 2, errors
    assert (await js.stream_info("ANODOX_AUDIT")).state.messages == before


async def test_anonymous_nats_connection_is_refused(settings):
    with pytest.raises(Exception):
        await nats.connect(settings.nats_url, allow_reconnect=False, max_reconnect_attempts=0, connect_timeout=2)


async def test_agent_cannot_claim_foreign_capability_or_report_foreign_task(operator, agent):
    a, w = agent("agent-a"), agent("worker-1")
    r = await w.post("/v1/claim", json={"capability": "research"})
    assert r.status_code == 403
    await dispatch(operator)
    tid = (await claim(a))["task_id"]
    r = await w.post(f"/v1/tasks/{tid}/report", json={"status": "done"})
    assert r.status_code == 403


@pytest.mark.parametrize("body,code", [
    ({"capability": "research", "instruction": "x", "payload": {"blob": "a" * 40_000}}, 422),  # payload cap
    ({"capability": "research", "instruction": "x", "surprise": 1}, 422),  # unknown field
    ({"capability": "anodox.>", "instruction": "x"}, 422),  # subject injection
    ({"capability": "nobody-has-this", "instruction": "x"}, 422),
    ({"capability": "research", "instruction": "x", "depth": "0"}, 422),  # strict types
])
async def test_dispatch_schema_is_enforced(operator, body, code):
    r = await operator.post("/v1/tasks", json=body)
    assert r.status_code == code, r.text


async def test_oversized_body_is_rejected_before_parsing(operator):
    r = await operator.post("/v1/tasks", content=b"{" + b" " * 200_000 + b"}",
                            headers={"Content-Type": "application/json"})
    assert r.status_code == 413


async def test_unauthenticated_requests_are_rejected(anodox):
    async with client_for(anodox, "not-a-token") as c:
        assert (await c.get("/v1/tasks")).status_code == 401
