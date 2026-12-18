"""Operator dashboard: static shell + one admin-only snapshot endpoint.

Its Approve / Deny / Dispatch buttons call the same /v1 endpoints as the CLI, so
these tests drive those endpoints exactly as the dashboard script does.
"""

from __future__ import annotations

import httpx

from anodox.config import SERVICE_NATS_USER, agent_token, nats_password
from conftest import client_for

SNAPSHOT = "/dashboard/api/snapshot"
STATIC = ["/dashboard", "/dashboard/app.js", "/dashboard/app.css"]


def anonymous(a) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url="http://anodox")


async def gated(operator, instruction: str) -> str:
    r = await operator.post("/v1/tasks", json={"capability": "research", "instruction": instruction,
                                               "requires_approval": True})
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "awaiting_approval"
    return r.json()["task_id"]


async def test_dashboard_shell_is_static_and_locked_down(anodox):
    async with anonymous(anodox) as c:
        for path in STATIC:
            r = await c.get(path)
            assert r.status_code == 200, path
            csp = r.headers["content-security-policy"]
            assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
            assert r.headers["x-content-type-options"] == "nosniff"
    js = (await anonymous(anodox).get("/dashboard/app.js")).text
    # The buttons must hit the CLI's endpoints, not a parallel implementation.
    for path in ("/approve`", "/deny`", '"/v1/tasks"'):
        assert path in js


async def test_snapshot_requires_the_operator_token(anodox, agent):
    async with anonymous(anodox) as c:
        assert (await c.get(SNAPSHOT)).status_code == 401
        assert (await c.get(SNAPSHOT, headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await agent("agent-a").get(SNAPSHOT)).status_code == 403


async def test_snapshot_shows_agents_tasks_and_approvals(operator, agent):
    a = agent("agent-a")
    assert (await a.post("/v1/heartbeat", json={"host": "box-a"})).status_code == 200
    task_id = await gated(operator, "needs a human")

    s = (await operator.get(SNAPSHOT)).json()
    agents = {x["agent_id"]: x for x in s["agents"]}
    assert agents["agent-a"]["online"] is True and agents["agent-a"]["host"] == "box-a"
    assert agents["agent-b"]["online"] is False
    assert [t["task_id"] for t in s["approvals"]] == [task_id]
    assert s["approvals"][0]["approval"]["status"] == "requested"
    assert any(t["task_id"] == task_id and t["state"] == "awaiting_approval" for t in s["tasks"])
    assert any(e["event"] == "task.dispatched" and e["task_id"] == task_id for e in s["audit"])


async def test_dashboard_approve_and_deny_match_the_cli(operator, agent):
    yes = await gated(operator, "approve me")
    no = await gated(operator, "deny me")

    r = await operator.post(f"/v1/tasks/{yes}/approve", json={"reason": "looks fine"})
    assert r.status_code == 200 and r.json()["state"] == "pending"
    r = await operator.post(f"/v1/tasks/{no}/deny", json={"reason": "not today"})
    assert r.status_code == 200 and r.json()["state"] == "denied"

    s = (await operator.get(SNAPSHOT)).json()
    assert s["approvals"] == []
    events = {(e["event"], e["task_id"]): e for e in s["audit"]}
    assert events[("approval.approved", yes)]["actor"] == "admin:test-human"
    assert events[("approval.approved", yes)]["detail"] == {"reason": "looks fine"}
    assert events[("approval.denied", no)]["actor"] == "admin:test-human"

    claimed = (await agent("agent-a").post("/v1/claim", json={"capability": "research", "wait_seconds": 2})).json()
    assert claimed["task_id"] == yes  # only the approved task is ever delivered


async def test_agents_cannot_decide_from_the_dashboard_endpoints(operator, agent):
    task_id = await gated(operator, "agents must not approve this")
    r = await agent("agent-a").post(f"/v1/tasks/{task_id}/approve", json={"reason": "self-approve"})
    assert r.status_code == 403
    s = (await operator.get(SNAPSHOT)).json()
    assert [t["task_id"] for t in s["approvals"]] == [task_id]


async def test_no_secret_ever_appears_in_dashboard_responses(anodox, settings, operator, agent):
    secrets = [agent_token(settings.secret, a) for a in settings.agents]
    secrets += [nats_password(settings.secret, u) for u in [*settings.agents, SERVICE_NATS_USER]]
    secrets += [settings.secret, settings.admin_token, settings.valkey_password]

    for agent_id in settings.agents:
        assert (await agent(agent_id).post("/v1/heartbeat", json={"host": "h"})).status_code == 200
    await gated(operator, "something to show")

    bodies = [(await operator.get(SNAPSHOT)).text]
    async with anonymous(anodox) as c:
        bodies += [(await c.get(path)).text for path in STATIC]
    for body in bodies:
        for secret in secrets:
            assert secret not in body
