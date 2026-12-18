"""HTTP API. Thin: authenticate, validate, call core, map errors.

Run: uvicorn anodox.api:app --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import hmac
import logging
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from anodox.bus import Bus
from anodox.config import NAME_RE, Settings, agent_token
from anodox.core import Anodox, AnodoxError, Principal
from anodox.models import (
    MAX_BODY_BYTES,
    ClaimRequest,
    ContextPut,
    DispatchRequest,
    HeartbeatRequest,
    ReasonRequest,
    ReportRequest,
)
from anodox.store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
OPERATOR_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
STATES = {"pending", "claimed", "running", "done", "failed", "awaiting_approval", "denied"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings.from_env()
    redis = Redis.from_url(settings.valkey_url, password=settings.valkey_password)
    await redis.ping()
    bus = Bus(settings)
    await bus.start()
    app.state.settings = settings
    app.state.redis = redis
    app.state.bus = bus
    app.state.core = Anodox(settings, Store(redis), bus)
    # Token -> agent id, derived from the master secret.
    app.state.tokens = {agent_token(settings.secret, a): a for a in settings.agents}
    yield
    await bus.close()
    await redis.aclose()


app = FastAPI(title="Anodox", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def cap_body_size(request: Request, call_next):
    """Cap request bodies before anything parses them. Bodies must declare their size."""
    if request.method in ("POST", "PUT", "PATCH"):
        length = request.headers.get("content-length")
        if length is None:
            return JSONResponse({"detail": "content-length required"}, status_code=411)
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return JSONResponse({"detail": f"body exceeds {MAX_BODY_BYTES} bytes"}, status_code=413)
    return await call_next(request)


@app.exception_handler(AnodoxError)
async def _anodox_error(_: Request, e: AnodoxError) -> JSONResponse:
    return JSONResponse({"detail": e.detail}, status_code=e.status)


def principal(
    request: Request,
    authorization: Annotated[str, Header()] = "",
    x_anodox_operator: Annotated[str, Header()] = "operator",
) -> Principal:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AnodoxError(401, "missing bearer token")
    if hmac.compare_digest(token.encode(), request.app.state.settings.admin_token.encode()):
        if not OPERATOR_RE.match(x_anodox_operator):
            raise AnodoxError(422, "invalid X-Anodox-Operator header")
        return Principal(f"admin:{x_anodox_operator}", is_admin=True)
    for known, agent_id in request.app.state.tokens.items():
        if hmac.compare_digest(token.encode(), known.encode()):
            return Principal(agent_id, is_admin=False)
    raise AnodoxError(401, "invalid token")


Auth = Annotated[Principal, Depends(principal)]


def core(request: Request) -> Anodox:
    return request.app.state.core


def _uuid(task_id: str) -> str:
    try:
        return str(uuid.UUID(task_id))
    except ValueError:
        raise AnodoxError(404, "task not found") from None


@app.get("/healthz")
async def healthz(request: Request) -> Response:
    ok = request.app.state.bus.connected and await request.app.state.redis.ping()
    return JSONResponse({"ok": bool(ok)}, status_code=200 if ok else 503)


# --- agent verbs ------------------------------------------------------------
@app.post("/v1/heartbeat")
async def heartbeat(body: HeartbeatRequest, p: Auth, request: Request) -> dict[str, Any]:
    return await core(request).heartbeat(p, body.host)


@app.post("/v1/tasks", status_code=201)
async def dispatch(body: DispatchRequest, p: Auth, request: Request) -> dict[str, Any]:
    return await core(request).dispatch(p, body)


@app.post("/v1/claim")
async def claim(body: ClaimRequest, p: Auth, request: Request) -> Response:
    task = await core(request).claim(p, body)
    return Response(status_code=204) if task is None else JSONResponse(task)


@app.post("/v1/tasks/{task_id}/report")
async def report(task_id: str, body: ReportRequest, p: Auth, request: Request) -> dict[str, Any]:
    return await core(request).report(p, _uuid(task_id), body)


@app.post("/v1/tasks/{task_id}/request-approval")
async def request_approval(task_id: str, body: ReasonRequest, p: Auth, request: Request) -> dict[str, Any]:
    return await core(request).request_approval(p, _uuid(task_id), body.reason)


# --- operator ---------------------------------------------------------------
@app.post("/v1/tasks/{task_id}/approve")
async def approve(task_id: str, body: ReasonRequest, p: Auth, request: Request) -> dict[str, Any]:
    return await core(request).decide(p, _uuid(task_id), True, body.reason)


@app.post("/v1/tasks/{task_id}/deny")
async def deny(task_id: str, body: ReasonRequest, p: Auth, request: Request) -> dict[str, Any]:
    return await core(request).decide(p, _uuid(task_id), False, body.reason)


@app.get("/v1/tasks")
async def list_tasks(p: Auth, request: Request, state: str | None = None) -> list[dict[str, Any]]:
    if state is not None and state not in STATES:
        raise AnodoxError(422, f"state must be one of {sorted(STATES)}")
    return await core(request).list_tasks(p, state)


@app.get("/v1/tasks/{task_id}")
async def get_task(task_id: str, p: Auth, request: Request) -> dict[str, Any]:
    return await core(request).get_task(p, _uuid(task_id))


@app.get("/v1/agents")
async def list_agents(p: Auth, request: Request) -> list[dict[str, Any]]:
    return await core(request).list_agents(p)


# --- shared session context -------------------------------------------------
@app.put("/v1/context/{session_id}", status_code=204)
async def put_context(session_id: str, body: ContextPut, p: Auth, request: Request) -> Response:
    if not NAME_RE.match(session_id):
        raise AnodoxError(422, "invalid session id")
    await core(request).store.put_context(session_id, body.value, body.ttl_seconds)
    return Response(status_code=204)


@app.get("/v1/context/{session_id}")
async def get_context(session_id: str, p: Auth, request: Request) -> dict[str, Any]:
    value = await core(request).store.get_context(session_id) if NAME_RE.match(session_id) else None
    if value is None:
        raise AnodoxError(404, "no context for session")
    return {"session_id": session_id, "value": value}


# --- operator dashboard -----------------------------------------------------
# The page, script and stylesheet are static and hold no data or secrets. The
# browser holds the operator token and sends it as a Bearer header; every action
# button calls the same /v1 endpoints the CLI uses.
DASHBOARD_DIR = Path(__file__).parent / "dashboard"
DASHBOARD_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
DASHBOARD_FILES = {
    name: ((DASHBOARD_DIR / name).read_bytes(), media_type)
    for name, media_type in [
        ("index.html", "text/html; charset=utf-8"),
        ("app.js", "text/javascript; charset=utf-8"),
        ("app.css", "text/css; charset=utf-8"),
    ]
}


def _dashboard_file(name: str) -> Response:
    content, media_type = DASHBOARD_FILES[name]
    return Response(content, media_type=media_type, headers=DASHBOARD_HEADERS)


@app.get("/dashboard", include_in_schema=False)
async def dashboard_page() -> Response:
    return _dashboard_file("index.html")


@app.get("/dashboard/app.js", include_in_schema=False)
async def dashboard_js() -> Response:
    return _dashboard_file("app.js")


@app.get("/dashboard/app.css", include_in_schema=False)
async def dashboard_css() -> Response:
    return _dashboard_file("app.css")


@app.get("/dashboard/api/snapshot")
async def dashboard_snapshot(p: Auth, request: Request) -> JSONResponse:
    return JSONResponse(await core(request).dashboard(p), headers={"Cache-Control": "no-store"})
