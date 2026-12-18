"""Integration fixtures: tests run the real API against a real NATS + Valkey.

They wipe task state (purge ANODOX_TASKS, flush the Valkey db) between tests,
so they refuse to run unless ANODOX_TEST_WIPE=1. Never point them at a stack
whose data you care about. See README "Running the tests".
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import httpx
import nats
import pytest
from redis.asyncio import Redis

from anodox.api import app
from anodox.config import SERVICE_NATS_USER, Settings, agent_token, nats_password

if os.environ.get("ANODOX_TEST_WIPE") != "1":
    pytest.exit("integration tests wipe state: set ANODOX_TEST_WIPE=1 against a throwaway stack", returncode=2)


@pytest.fixture
def settings() -> Settings:
    return Settings.from_env()


@asynccontextmanager
async def running_app():
    """Start Anodox (lifespan included). Leaving the block is an Anodox restart."""
    async with app.router.lifespan_context(app):
        yield app


async def _wipe(settings: Settings) -> None:
    r = Redis.from_url(settings.valkey_url, password=settings.valkey_password)
    await r.flushdb()
    await r.aclose()
    nc = await nats.connect(settings.nats_url, user=SERVICE_NATS_USER,
                            password=nats_password(settings.secret, SERVICE_NATS_USER))
    try:
        await nc.jetstream().purge_stream("ANODOX_TASKS")
    except nats.js.errors.NotFoundError:
        pass  # first run: stream not created yet
    await nc.close()


@pytest.fixture
async def anodox(settings):
    await _wipe(settings)
    async with running_app() as a:
        yield a


def client_for(a, token: str, operator: str | None = None) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"}
    if operator:
        headers["X-Anodox-Operator"] = operator
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url="http://anodox", headers=headers,
                             timeout=30)


@pytest.fixture
async def agent(anodox, settings):
    """agent("agent-a") -> HTTP client authenticated as that agent."""
    clients = []

    def make(agent_id: str) -> httpx.AsyncClient:
        c = client_for(anodox, agent_token(settings.secret, agent_id))
        clients.append(c)
        return c

    yield make
    for c in clients:
        await c.aclose()


@pytest.fixture
async def operator(anodox, settings):
    async with client_for(anodox, settings.admin_token, operator="test-human") as c:
        yield c
