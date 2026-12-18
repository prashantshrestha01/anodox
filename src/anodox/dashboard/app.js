// Anodox operator dashboard. Plain JS, no build step.
//
// Security notes:
// - Everything shown comes from agents or operators and is untrusted: it is only
//   ever written with textContent, never innerHTML.
// - The operator token lives in sessionStorage for this tab and is sent as a
//   Bearer header (no cookies, so no CSRF surface).
// - Approve / Deny / Dispatch call the same /v1 endpoints as the `anodox` CLI,
//   so they run the same code and write the same audit entries.
"use strict";

const POLL_MS = 2000;
const TOKEN_KEY = "anodox.token";
const OPERATOR_KEY = "anodox.operator";

const $ = (id) => document.getElementById(id);
let timer = null;
let inflight = false;

// --- API ------------------------------------------------------------------
class ApiError extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
  }
}

async function api(method, path, body) {
  const headers = {
    Authorization: `Bearer ${sessionStorage.getItem(TOKEN_KEY) || ""}`,
    "X-Anodox-Operator": sessionStorage.getItem(OPERATOR_KEY) || "dashboard",
  };
  const init = { method, headers, cache: "no-store", credentials: "omit" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) {
    const detail = data && data.detail;
    throw new ApiError(res.status, typeof detail === "string" ? detail : `HTTP ${res.status}`);
  }
  return data;
}

const snapshot = () => api("GET", "/dashboard/api/snapshot");
// Identical to `anodox approve <id>` / `anodox deny <id>` / `anodox dispatch`.
const approve = (id, reason) => api("POST", `/v1/tasks/${encodeURIComponent(id)}/approve`, { reason });
const deny = (id, reason) => api("POST", `/v1/tasks/${encodeURIComponent(id)}/deny`, { reason });
const dispatch = (body) => api("POST", "/v1/tasks", body);

// --- formatting -----------------------------------------------------------
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

function shortId(id) {
  return id ? String(id).slice(0, 8) : "-";
}

function idCell(id) {
  const td = el("td", shortId(id), "mono");
  if (id) td.title = id;
  return td;
}

function time(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? String(iso) : d.toLocaleString();
}

function ago(iso) {
  if (!iso) return "never";
  const s = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function badge(text, kind) {
  return el("span", text, `badge ${kind || String(text)}`);
}

function truncate(text, n) {
  const s = String(text ?? "");
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
}

function replaceRows(table, rows, emptyText, cols) {
  const body = table.tBodies[0];
  if (rows.length === 0) {
    const td = el("td", emptyText, "muted");
    td.colSpan = cols;
    const tr = el("tr");
    tr.append(td);
    rows = [tr];
  }
  body.replaceChildren(...rows);
}

// --- rendering ------------------------------------------------------------
function renderAgents(agents) {
  const caps = new Set();
  const rows = agents.map((a) => {
    a.capabilities.forEach((c) => caps.add(c));
    const tr = el("tr");
    const status = el("td");
    status.append(badge(a.online ? "online" : "offline"));
    const hb = el("td", ago(a.last_heartbeat));
    if (a.last_heartbeat) hb.title = time(a.last_heartbeat);
    tr.append(el("td", a.agent_id, "mono"), el("td", a.capabilities.join(", ")), el("td", a.host || "-"), status, hb);
    return tr;
  });
  replaceRows($("agents"), rows, "No agents configured.", 5);
  $("capabilities").replaceChildren(...[...caps].sort().map((c) => {
    const o = el("option");
    o.value = c;
    return o;
  }));
}

function renderTasks(tasks) {
  const rows = tasks.map((t) => {
    const tr = el("tr");
    const state = el("td");
    state.append(badge(t.state));
    if (t.error) state.title = t.error;
    tr.append(idCell(t.task_id), el("td", t.capability), state, el("td", t.owner || "-", "mono"),
      el("td", time(t.created_at)), el("td", `${t.depth} / ${t.max_depth}`, "num"));
    return tr;
  });
  replaceRows($("tasks"), rows, "No tasks yet.", 6);
}

// Approval rows are kept (not rebuilt) across polls so a reason being typed survives.
const approvalRows = new Map();

function approvalRow(t) {
  const tr = el("tr");
  const reason = el("input");
  reason.type = "text";
  reason.maxLength = 1000;
  reason.placeholder = "reason (optional)";
  reason.setAttribute("aria-label", `Decision reason for task ${t.task_id}`);
  const ok = el("button", "Approve", "approve");
  const no = el("button", "Deny", "deny");
  ok.type = no.type = "button";
  const decide = async (fn, verb) => {
    if (!window.confirm(`${verb} task ${t.task_id}?\n\n${truncate(t.instruction, 300)}`)) return;
    ok.disabled = no.disabled = reason.disabled = true;
    try {
      const res = await fn(t.task_id, reason.value);
      flash(`Task ${shortId(t.task_id)} ${verb === "Approve" ? "approved" : "denied"} (now ${res.state}).`);
    } catch (e) {
      flash(`${verb} failed: ${e.message}`, true);
      ok.disabled = no.disabled = reason.disabled = false;
    }
    refresh();
  };
  ok.addEventListener("click", () => decide(approve, "Approve"));
  no.addEventListener("click", () => decide(deny, "Deny"));

  const instr = el("td", truncate(t.instruction, 160));
  instr.title = t.instruction;
  const requested = t.approval || {};
  const decision = el("td", undefined, "decision");
  decision.append(reason, ok, no);
  tr.append(idCell(t.task_id), el("td", t.capability), instr, el("td", requested.requested_by || t.created_by, "mono"),
    el("td", requested.reason || "-"), decision);
  return tr;
}

function renderApprovals(approvals) {
  const body = $("approvals").tBodies[0];
  const live = new Set(approvals.map((t) => t.task_id));
  for (const [id, tr] of approvalRows) {
    if (!live.has(id)) {
      tr.remove();
      approvalRows.delete(id);
    }
  }
  for (const t of approvals) {
    if (!approvalRows.has(t.task_id)) {
      const tr = approvalRow(t);
      approvalRows.set(t.task_id, tr);
      body.append(tr);
    }
  }
  $("approvals").hidden = approvals.length === 0;
  $("approvals-empty").hidden = approvals.length !== 0;
  $("approvals-count").textContent = approvals.length ? String(approvals.length) : "";
}

function renderAudit(events) {
  const rows = events.map((e) => {
    const tr = el("tr");
    const detail = e.detail && Object.keys(e.detail).length ? JSON.stringify(e.detail) : "";
    const d = el("td", truncate(detail, 140), "mono small");
    d.title = detail;
    const t = el("td", time(e.at));
    tr.append(t, el("td", e.event, "mono"), el("td", e.actor, "mono"), idCell(e.task_id), d);
    return tr;
  });
  replaceRows($("audit"), rows, "No audit events yet.", 5);
}

// --- status & polling -----------------------------------------------------
function setStatus(text, bad) {
  $("status").textContent = text;
  $("status").classList.toggle("bad", Boolean(bad));
}

// A flashed message stays in the status line for a few polls before "Live" returns.
let flashUntil = 0;
function flash(text, bad) {
  setStatus(text, bad);
  flashUntil = Date.now() + 6000;
}

async function refresh() {
  if (inflight || !sessionStorage.getItem(TOKEN_KEY)) return;
  inflight = true;
  try {
    const s = await snapshot();
    renderApprovals(s.approvals);
    renderAgents(s.agents);
    renderTasks(s.tasks);
    renderAudit(s.audit);
    if (Date.now() > flashUntil) setStatus(`Live · updated ${new Date().toLocaleTimeString()}`);
  } catch (e) {
    if (e instanceof ApiError && (e.status === 401 || e.status === 403)) {
      signOut(e.status === 403 ? "That token is not the operator token." : "Token rejected. Sign in again.");
      return;
    }
    setStatus(`Disconnected: ${e.message}. Retrying…`, true);
  } finally {
    inflight = false;
  }
}

function startPolling() {
  stopPolling();
  refresh();
  timer = setInterval(() => {
    if (!document.hidden) refresh();
  }, POLL_MS);
}

function stopPolling() {
  if (timer) clearInterval(timer);
  timer = null;
}

// --- session --------------------------------------------------------------
function showApp() {
  $("login").hidden = true;
  $("app").hidden = false;
  $("signout").hidden = false;
  $("whoami").textContent = `as admin:${sessionStorage.getItem(OPERATOR_KEY)}`;
  startPolling();
}

function signOut(message) {
  stopPolling();
  sessionStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(OPERATOR_KEY);
  approvalRows.forEach((tr) => tr.remove());
  approvalRows.clear();
  for (const id of ["agents", "tasks", "audit"]) $(id).tBodies[0].replaceChildren();
  $("app").hidden = true;
  $("signout").hidden = true;
  $("whoami").textContent = "";
  $("login").hidden = false;
  $("login-error").textContent = message || "";
  setStatus("");
  $("token").value = "";
  $("token").focus();
}

async function signIn(event) {
  event.preventDefault();
  const token = $("token").value.trim();
  const operator = $("operator").value.trim();
  sessionStorage.setItem(TOKEN_KEY, token);
  sessionStorage.setItem(OPERATOR_KEY, operator);
  try {
    await snapshot(); // only an operator token can read it
  } catch (e) {
    sessionStorage.removeItem(TOKEN_KEY);
    $("login-error").textContent = e instanceof ApiError && e.status === 403
      ? "That is an agent token. The dashboard needs the operator token."
      : `Sign-in failed: ${e.message}`;
    return;
  }
  $("token").value = "";
  $("login-error").textContent = "";
  showApp();
}

async function submitDispatch(event) {
  event.preventDefault();
  const btn = event.submitter || $("dispatch-form").querySelector("button");
  const msg = $("dispatch-msg");
  btn.disabled = true;
  msg.className = "small";
  try {
    const t = await dispatch({
      capability: $("d-capability").value.trim(),
      instruction: $("d-instruction").value,
      requires_approval: $("d-approval").checked,
    });
    msg.textContent = `Dispatched ${t.task_id} (${t.state}).`;
    $("d-instruction").value = "";
    $("d-approval").checked = false;
    refresh();
  } catch (e) {
    msg.textContent = `Dispatch refused: ${e.message}`;
    msg.className = "small error";
  } finally {
    btn.disabled = false;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $("login-form").addEventListener("submit", signIn);
  $("dispatch-form").addEventListener("submit", submitDispatch);
  $("signout").addEventListener("click", () => signOut());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });
  if (sessionStorage.getItem(TOKEN_KEY)) showApp();
  else $("token").focus();
});
