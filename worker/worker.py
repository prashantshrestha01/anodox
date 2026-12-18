"""Reference Anodox worker. Standard library only: an agent needs nothing but HTTP.

It registers (first heartbeat), keeps heart-beating, claims tasks for its
capabilities, does the work, and reports a result.

    ANODOX_URL=http://127.0.0.1:8080 ANODOX_TOKEN=<agent token> python worker.py

Task content is untrusted input. This worker treats `instruction` and
`payload` strictly as data; it never evaluates or executes them.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import threading
import urllib.error
import urllib.request
from typing import Any

URL = os.environ.get("ANODOX_URL", "http://127.0.0.1:8080").rstrip("/")
TOKEN = os.environ["ANODOX_TOKEN"]
HEARTBEAT_SECONDS = 10
CLAIM_WAIT_SECONDS = 10

log = logging.getLogger("worker")
stop = threading.Event()


class ApiError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status = status


def call(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(URL + path, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=CLAIM_WAIT_SECONDS + 20) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode(errors="replace")) from None


# --- capability handlers: pure functions over data --------------------------
def echo(task: dict[str, Any]) -> dict[str, Any]:
    return {"echo": task["instruction"], "payload_keys": sorted(task["payload"]),
            "handled_by": socket.gethostname()}


HANDLERS = {"echo": echo}


def heartbeat_loop() -> None:
    while not stop.wait(HEARTBEAT_SECONDS):
        try:
            call("POST", "/v1/heartbeat", {"host": socket.gethostname()})
        except (ApiError, OSError) as e:
            log.warning("heartbeat failed: %s", e)


def work_once(capability: str) -> None:
    task = call("POST", "/v1/claim", {"capability": capability, "wait_seconds": CLAIM_WAIT_SECONDS})
    if task is None:
        return
    task_id = task["task_id"]
    log.info("claimed %s (%s): %.80s", task_id, capability, task["instruction"])
    try:
        result = HANDLERS[capability](task)
        call("POST", f"/v1/tasks/{task_id}/report", {"status": "done", "result": result})
        log.info("done %s", task_id)
    except ApiError:
        raise
    except Exception as e:  # handler failure is a task failure, not a worker crash
        call("POST", f"/v1/tasks/{task_id}/report", {"status": "failed", "error": str(e)[:2000]})
        log.warning("failed %s: %s", task_id, e)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())

    reg = call("POST", "/v1/heartbeat", {"host": socket.gethostname()})  # registers on first call
    capabilities = [c for c in reg["capabilities"] if c in HANDLERS]
    if not capabilities:
        raise SystemExit(f"agent {reg['agent_id']} has no capability this worker can handle")
    log.info("registered as %s, working on %s", reg["agent_id"], capabilities)
    threading.Thread(target=heartbeat_loop, daemon=True).start()

    while not stop.is_set():
        for cap in capabilities:
            try:
                work_once(cap)
            except (ApiError, OSError) as e:
                log.warning("bus error: %s; retrying", e)
                stop.wait(2)
    log.info("stopped")


if __name__ == "__main__":
    main()
