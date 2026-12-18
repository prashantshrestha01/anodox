"""anodox — operator CLI.

    anodox dispatch <capability> <instruction> [--payload JSON] [--requires-approval] [--max-depth N] [--deadline ISO]
    anodox agents
    anodox tasks [--state STATE] [TASK_ID]
    anodox approve <task_id> [--reason TEXT]
    anodox deny <task_id> [--reason TEXT]

Environment: ANODOX_URL (default http://127.0.0.1:8080), ANODOX_TOKEN (operator token).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from typing import Any

import httpx


def _client() -> httpx.Client:
    token = os.environ.get("ANODOX_TOKEN") or os.environ.get("ANODOX_ADMIN_TOKEN")
    if not token:
        sys.exit("set ANODOX_TOKEN to the operator token")
    return httpx.Client(
        base_url=os.environ.get("ANODOX_URL", "http://127.0.0.1:8080"),
        headers={"Authorization": f"Bearer {token}", "X-Anodox-Operator": getpass.getuser()},
        timeout=30,
    )


def _call(method: str, path: str, body: dict[str, Any] | None = None, **params: Any) -> Any:
    with _client() as c:
        r = c.request(method, path, json=body, params={k: v for k, v in params.items() if v is not None})
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = r.text
        sys.exit(f"error {r.status_code}: {detail}")
    return r.json() if r.content else None


def _table(rows: list[dict[str, Any]], cols: list[str]) -> None:
    if not rows:
        print("(none)")
        return
    cells = [[str(r.get(c) if r.get(c) not in (None, "") else "-") for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    print("  ".join(c.upper().ljust(w) for c, w in zip(cols, widths)))
    for row in cells:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="anodox", description="Anodox operator CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("dispatch", help="dispatch a task to a capability")
    d.add_argument("capability")
    d.add_argument("instruction")
    d.add_argument("--payload", default="{}", help="JSON object")
    d.add_argument("--requires-approval", action="store_true")
    d.add_argument("--max-depth", type=int, default=3)
    d.add_argument("--deadline", help="ISO-8601 with timezone, e.g. 2026-12-31T23:00:00Z")

    sub.add_parser("agents", help="list agents and their online state")

    t = sub.add_parser("tasks", help="list tasks, or show one task")
    t.add_argument("task_id", nargs="?")
    t.add_argument("--state")

    for name in ("approve", "deny"):
        s = sub.add_parser(name, help=f"{name} a task awaiting approval")
        s.add_argument("task_id")
        s.add_argument("--reason", default="")

    a = ap.parse_args(argv)

    if a.cmd == "dispatch":
        try:
            payload = json.loads(a.payload)
        except json.JSONDecodeError as e:
            sys.exit(f"--payload is not valid JSON: {e}")
        body = {"capability": a.capability, "instruction": a.instruction, "payload": payload,
                "requires_approval": a.requires_approval, "max_depth": a.max_depth}
        if a.deadline:
            body["deadline"] = a.deadline
        task = _call("POST", "/v1/tasks", body)
        print(f"{task['task_id']}  {task['state']}")
    elif a.cmd == "agents":
        rows = _call("GET", "/v1/agents")
        for r in rows:
            r["capabilities"] = ",".join(r["capabilities"])
            r["online"] = "yes" if r["online"] else "no"
        _table(rows, ["agent_id", "online", "capabilities", "host", "last_heartbeat"])
    elif a.cmd == "tasks" and a.task_id:
        print(json.dumps(_call("GET", f"/v1/tasks/{a.task_id}"), indent=2))
    elif a.cmd == "tasks":
        _table(_call("GET", "/v1/tasks", state=a.state),
               ["task_id", "state", "capability", "owner", "created_by", "depth", "created_at"])
    else:
        task = _call("POST", f"/v1/tasks/{a.task_id}/{a.cmd}", {"reason": a.reason})
        print(f"{task['task_id']}  {task['state']}")


if __name__ == "__main__":
    main()
