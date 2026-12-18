"""Configuration and credential derivation. Standard library only, so the
setup script can import it without installing dependencies.

One master secret (ANODOX_SECRET) derives every per-agent credential with
HMAC-SHA256, so nothing per-agent has to be stored:
  - the agent's HTTP API token
  - the NATS password the bus uses when acting on that agent's behalf
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

# Identifiers end up inside NATS subjects and Valkey keys: no dots, no wildcards.
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SERVICE_NATS_USER = "anodox"
MIN_SECRET_LEN = 32


@dataclass(frozen=True)
class Agent:
    agent_id: str
    capabilities: tuple[str, ...]


def derive(secret: str, purpose: str, name: str) -> str:
    return hmac.new(secret.encode(), f"{purpose}:{name}".encode(), hashlib.sha256).hexdigest()


def agent_token(secret: str, agent_id: str) -> str:
    return derive(secret, "api-token", agent_id)


def nats_password(secret: str, user: str) -> str:
    return derive(secret, "nats-password", user)


def load_agents(path: str | Path) -> dict[str, Agent]:
    data = json.loads(Path(path).read_text())
    agents: dict[str, Agent] = {}
    for entry in data["agents"]:
        agent_id = entry["id"]
        caps = tuple(entry["capabilities"])
        if not NAME_RE.match(agent_id) or agent_id == SERVICE_NATS_USER:
            raise ValueError(f"invalid agent id: {agent_id!r}")
        if agent_id in agents:
            raise ValueError(f"duplicate agent id: {agent_id!r}")
        if not caps or not all(NAME_RE.match(c) for c in caps):
            raise ValueError(f"agent {agent_id!r}: capabilities must be non-empty and match {NAME_RE.pattern}")
        agents[agent_id] = Agent(agent_id, caps)
    return agents


def require_env(name: str, min_len: int = 1) -> str:
    value = os.environ.get(name, "")
    if len(value) < min_len:
        raise SystemExit(f"{name} must be set (at least {min_len} characters)")
    return value


@dataclass(frozen=True)
class Settings:
    secret: str
    admin_token: str
    nats_url: str
    valkey_url: str
    valkey_password: str
    agents: dict[str, Agent]

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            secret=require_env("ANODOX_SECRET", MIN_SECRET_LEN),
            admin_token=require_env("ANODOX_ADMIN_TOKEN", MIN_SECRET_LEN),
            nats_url=os.environ.get("ANODOX_NATS_URL", "nats://nats:4222"),
            valkey_url=os.environ.get("ANODOX_VALKEY_URL", "redis://valkey:6379/0"),
            valkey_password=require_env("VALKEY_PASSWORD", MIN_SECRET_LEN),
            agents=load_agents(os.environ.get("ANODOX_AGENTS_FILE", "/app/config/agents.json")),
        )

    @property
    def capabilities(self) -> set[str]:
        return {c for a in self.agents.values() for c in a.capabilities}
