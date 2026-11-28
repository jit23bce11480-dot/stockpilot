"use strict";

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const money = (n) => "$" + Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtMs = (ms) => (ms == null ? "" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`);

const PRESETS = {
  happy: {},
  flaky: { flaky: true },
  primary: { primary_down: true },
  crash: { crash: "quote" },
  crash_po: { crash: "draft_po" },
  outage: { outage: true },
};

let META = null;
let state = null;        // { run, steps, events }
let runId = null;
let selected = null;
let source = null;
let pollTimer = null;
let clockOffset = 0;     // server time - local time, seconds

const now = () => Date.now() / 1000 + clockOffset;

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json", "X-CSRF-Token": window.CSRF }, ...opts });
  if (res.status === 401) { location.href = "/login?next=" + encodeURIComponent(location.pathname); return; }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || res.statusText);
  return body;
}

// ---------------------------------------------------------------- starting

async function startRun(options) {
  const err = $("#start-error");
  err.hidden = true;
  document.querySelectorAll(".preset").forEach((b) => (b.disabled = true));
  try {
    const { id } = await api("/api/runs", { method: "POST", body: JSON.stringify(options) });
    openRun(id, true);
    loadRuns();
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
  } finally {
    setTimeout(() => document.querySelectorAll(".preset").forEach((b) => (b.disabled = false)), 800);
  }
}

document.querySelectorAll(".preset").forEach((b) =>
  b.addEventListener("click", () => startRun(PRESETS[b.dataset.preset])));
$("#start-custom")?.addEventListener("click", () => startRun({
  flaky: $("#opt-flaky").checked,
  primary_down: $("#opt-primary").checked,
  outage: $("#opt-outage").checked,
  crash: $("#opt-crash").value,
}));
$("#resume-btn").addEventListener("click", async () => {
  try {
    await api(`/api/runs/${runId}/resume`, { method: "POST" });
    openRun(runId, false, true);
  } catch (e) { alert(e.message); }
});
$("#share-btn").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText(location.href); $("#share-btn").textContent = "Copied"; } catch { /* ignore */ }
  setTimeout(() => ($("#share-btn").textContent = "Copy link"), 1500);
});

// ---------------------------------------------------------------- live data

function openRun(id, scroll = false, keep = false) {
  runId = id;
  if (!keep) { state = null; selected = null; }
  history.replaceState(null, "", `#run=${id}`);
  if (scroll) $("#run").scrollIntoView({ behavior: "smooth", block: "start" });
  stopStream();
  render();
  if (window.EventSource) {
    source = new EventSource(`/api/runs/${id}/stream`);
    source.onmessage = (e) => merge(JSON.parse(e.data));
    source.addEventListener("done", () => { stopStream(); loadRuns(); });
    source.onerror = () => { stopStream(); poll(); };  // e.g. a proxy that buffers SSE
  } else {
    poll();
  }
}

function stopStream() {
  if (source) { source.close(); source = null; }
  clearTimeout(pollTimer);
}

async function poll() {
  const id = runId;
  try {
    const after = state?.events?.length ? state.events[state.events.length - 1].id : 0;
    const snap = await api(`/api/runs/${id}?after=${after}`);
    if (id !== runId) return;
    merge(snap);
    if (["succeeded", "failed"].includes(snap.run.status)) { loadRuns(); return; }
  } catch { /* retry below */ }
  pollTimer = setTimeout(poll, 800);
}

function merge(snap) {
  if (snap.run.id !== runId) return;
  clockOffset = snap.run.now - Date.now() / 1000;
  const events = state?.events || [];
  const seen = new Set(events.map((e) => e.id));
  for (const e of snap.events) if (!seen.has(e.id)) events.push(e);
  const wasDone = state && ["succeeded", "failed"].includes(state.run.status);
  state = { run: snap.run, steps: snap.steps, events };
  render();
  if (!wasDone && ["succeeded", "failed"].includes(snap.run.status)) loadRuns();
}

// ticking clock so durations of running steps and the heartbeat count up
setInterval(() => { if (state && !["succeeded", "failed"].includes(state.run.status)) render(); }, 250);

// ---------------------------------------------------------------- rendering

function stepView(s) {
  // A step whose worker has stopped heartbeating is shown as "stalled":
  // the DB still says running, but nobody is actually running it.
  const r = state.run;
  const stale = r.lease_owner && r.lease_expires && now() - (r.lease_expires - META.lease_seconds) > META.heartbeat_seconds * 2.5;
  const leaseGone = !r.lease_owner || (r.lease_expires && r.lease_expires < now());
  if ((s.status === "running" || s.status === "retrying") && (stale || (leaseGone && r.status === "running"))) return "stalled";
  return s.status;
}

function workersByStep() {
  const out = {};
  for (const e of state.events) if (e.step && e.worker) out[e.step] = e.worker;
  return out;
}

function render() {
  renderHeader();
  renderDiagram();
  renderDetail();
  renderTimeline();
  renderEvents();
  renderPlan();
}

function renderHeader() {
  const badge = $("#run-status");
  if (!state) {
    $("#run-title").textContent = runId ? `run #${runId}` : "no run yet";
    badge.hidden = true; $("#resume-btn").hidden = true; $("#share-btn").hidden = !runId;
    setLane("", runId ? "Connecting…" : "Idle: start a run above");
    return;
  }
  const r = state.run;
  $("#run-title").textContent = `run #${r.id}`;
  $("#run-chaos").textContent = r.chaos + (r.workers_used > 1 ? ` · ${r.workers_used} workers used` : "");
  badge.hidden = false;
  badge.className = `status-badge st-${r.status}`;
  badge.textContent = r.status;
  $("#resume-btn").hidden = r.status !== "failed";
  $("#share-btn").hidden = false;

  const t = now();
  if (r.status === "queued" && !r.lease_owner) setLane("waiting", "Queued: waiting for the reaper to hand it to a worker…");
  else if (r.lease_owner && r.lease_expires) {
    const since = t - (r.lease_expires - META.lease_seconds);
    const left = r.lease_expires - t;
    if (since > META.heartbeat_seconds * 2.5) {
      setLane("stale", left > 0
        ? `Worker ${r.lease_owner}: no heartbeat for ${since.toFixed(1)}s · lease expires in ${left.toFixed(1)}s, then another worker takes over`
        : `Worker ${r.lease_owner}: lease expired ${(-left).toFixed(1)}s ago · reaper is reassigning the run…`);
    } else {
      setLane("alive", `Worker ${r.lease_owner} · heartbeat ${since.toFixed(1)}s ago · lease ${left.toFixed(1)}s left`);
    }
  } else if (r.status === "succeeded") setLane("", `Done in ${fmtMs((r.finished_at - r.started_at) * 1000)} (wall clock, incl. ${META.step_pause_seconds}s slow-motion pauses between steps)`);
  else if (r.status === "failed") setLane("stale", `Failed: ${r.error}`);
  else setLane("waiting", "Waiting for a worker…");
}

function setLane(cls, text) {
  $("#worker-lane").className = "worker-lane " + cls;
  $("#worker-text").textContent = text;
}

function summaryLine(key, s) {
  if (!s) return "";
  switch (key) {
    case "snapshot": return `${s.products} products · ${s.open_po_units} units on order`;
    case "forecast": return `tightest: ${s.tightest}`;
    case "prioritize": return `${s.to_reorder} to reorder · ${s.fine} fine`;
    case "quote": return `${s.quotes} quotes · ${s.retries} retries · ${s.backup_suppliers_used} backups`;
    case "draft_po": return `${s.created_now} POs written now` + (s.already_existed ? ` · ${s.already_existed} already existed` : "");
    case "report": return `${s.lines} lines · ${money(s.total_spend)}`;
  }
  return "";
}

function renderDiagram() {
  const list = $("#diagram");
  const steps = state ? state.steps : META.steps.map((m) => ({ step: m.key, status: "pending", attempts: 0 }));
  const who = state ? workersByStep() : {};
  const recovers = state ? state.events.filter((e) => e.level === "recover" && /picked up the run/.test(e.message)) : [];
  const firstRecovery = recovers.length ? recovers[0].ts : null;

  list.innerHTML = steps.map((s, i) => {
    const m = META.steps[i];
    const view = state ? stepView(s) : "pending";
    let meta = "";
    if (s.duration_ms != null && (s.status === "succeeded" || s.status === "failed")) meta = fmtMs(s.duration_ms);
    else if (s.started_at && view !== "pending") meta = fmtMs((now() - s.started_at) * 1000) + "…";
    if (s.attempts > 1) meta += ` · ${s.attempts} attempts`;
    const reused = firstRecovery && s.status === "succeeded" && s.finished_at < firstRecovery;
    const label = view === "stalled" ? "no worker" : view;
    const deps = m.touches.map((t) => `<i class="dep ${t}">${t === "db" ? "DB" : "API"}</i>`).join("");
    const done = s.status === "succeeded";
    return `<li class="${done ? "flow" : ""}"><button class="node n-${view}${selected === s.step ? " selected" : ""}" data-step="${s.step}" aria-label="Step ${i + 1}: ${esc(m.title)}, ${label}">
      <div class="node-top"><span class="idx">STEP ${i + 1}</span><span class="pill">${esc(label)}</span></div>
      <div class="node-title">${esc(m.title)}</div>
      <div class="node-meta">${esc(meta)}</div>
      <div class="node-sum">${esc(summaryLine(s.step, s.summary) || (s.error ? "error, see details" : ""))}</div>
      <div class="node-foot">${deps}${reused ? '<span class="reused">checkpoint</span>' : ""}${who[s.step] ? `<span class="who">${esc(who[s.step])}</span>` : ""}</div>
    </button></li>`;
  }).join("");
  list.querySelectorAll(".node").forEach((n) => n.addEventListener("click", () => {
    selected = selected === n.dataset.step ? null : n.dataset.step;
    render();
  }));
}

function renderDetail() {
  const box = $("#detail");
  if (!selected) { box.hidden = true; return; }
  const i = META.steps.findIndex((m) => m.key === selected);
  const m = META.steps[i];
  const s = state?.steps.find((x) => x.step === selected) || { status: "pending", attempts: 0 };
  const t0 = state ? (state.run.started_at || state.run.created_at) : 0;
  const rel = (t) => (t ? `+${(t - t0).toFixed(2)}s` : "—");
  const kv = [
    ["status", state ? stepView(s) : "pending"],
    ["attempts", s.attempts],
    ["work time", s.duration_ms != null ? fmtMs(s.duration_ms) : "—"],
    ["started", rel(s.started_at)],
    ["finished", rel(s.finished_at)],
    ...Object.entries(s.summary || {}).map(([k, v]) => [k.replaceAll("_", " "), typeof v === "number" && k.includes("spend") ? money(v) : v]),
  ];
  const evs = (state?.events || []).filter((e) => e.step === selected);
  box.hidden = false;
  box.innerHTML = `<h4>Step ${i + 1}: ${esc(m.title)}</h4><p class="desc">${esc(m.description)}</p>
    ${s.error ? `<div class="error-box">${esc(s.error)}</div>` : ""}
    <dl class="kv">${kv.map(([k, v]) => `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join("")}</dl>
    ${evs.length ? `<ol class="events" style="max-height:200px">${evs.map(evRow).join("")}</ol>` : '<p class="muted small">No log lines from this step yet.</p>'}`;
}

function renderTimeline() {
  const box = $("#timeline");
  if (!state || !state.run.started_at) { box.innerHTML = '<p class="muted small">Waiting for a worker to start…</p>'; return; }
  const r = state.run;
  const t0 = r.started_at;
  const end = r.finished_at || now();
  const span = Math.max(1, end - t0);
  const pct = (t) => `${Math.max(0, Math.min(100, ((t - t0) / span) * 100))}%`;
  const marks = state.events.filter((e) => (e.level === "error" && /died/.test(e.message)) || (e.level === "recover" && /took over|resume requested/.test(e.message)));
  const markHtml = marks.map((e) => `<span class="tl-mark ${e.level === "error" ? "crash" : "recover"}" style="left:${pct(e.ts)}" title="${esc(e.message)}"></span>`).join("");
  const rows = state.steps.map((s, i) => {
    let bar = "";
    if (s.started_at) {
      const stop = s.finished_at || end;
      bar = `<span class="tl-bar b-${stepView(s)}" style="left:${pct(s.started_at)};width:calc(${pct(stop)} - ${pct(s.started_at)})" title="${esc(META.steps[i].title)}"></span>`;
    }
    return `<div class="tl-row"><div class="tl-label">${esc(META.steps[i].title)}</div><div class="tl-track">${bar}${markHtml}</div></div>`;
  }).join("");
  box.innerHTML = rows +
    `<div class="tl-axis"><div></div><div><span>0s</span><span>${(span / 2).toFixed(1)}s</span><span>${span.toFixed(1)}s</span></div></div>` +
    `<div class="tl-legend small"><span><i style="background:var(--ok)"></i>done</span><span><i style="background:var(--run)"></i>running</span><span><i style="background:var(--warn)"></i>retrying</span><span><i style="background:var(--bad)"></i>failed / no worker</span><span><i style="background:var(--bad);width:2px;height:10px"></i>crash</span><span><i style="background:var(--rec);width:2px;height:10px"></i>recovery</span></div>`;
}

function evRow(e) {
  const t0 = state.run.started_at || state.run.created_at;
  const t = e.ts - t0;
  return `<li class="ev-${esc(e.level)}"><span class="t">${t >= 0 ? "+" : ""}${t.toFixed(2)}s</span><span>${e.worker ? `<span class="tag">${esc(e.worker)}</span>` : ""}${e.step ? `<span class="tag">${esc(e.step)}</span>` : ""}${esc(e.message)}</span></li>`;
}

let lastEventCount = 0;
function renderEvents() {
  const ol = $("#events");
  if (!state) { ol.innerHTML = ""; $("#event-count").textContent = ""; lastEventCount = 0; return; }
  if (state.events.length === lastEventCount && ol.children.length) return;
  const atBottom = ol.scrollHeight - ol.scrollTop - ol.clientHeight < 40;
  ol.innerHTML = state.events.map(evRow).join("");
  $("#event-count").textContent = `(${state.events.length})`;
  if (atBottom || lastEventCount === 0) ol.scrollTop = ol.scrollHeight;
  lastEventCount = state.events.length;
}

function renderPlan() {
  const wrap = $("#plan-wrap");
  const plan = state?.run.plan;
  if (!plan) { wrap.hidden = true; return; }
  wrap.hidden = false;
  const total = plan.reduce((a, p) => a + p.total, 0);
  const q = state.steps.find((s) => s.step === "quote")?.summary || {};
  const pos = [...new Set(plan.map((p) => p.po_id))];
  $("#plan-stats").innerHTML = [
    [plan.length, "lines"], [money(total), "total spend"], [pos.length, "draft POs"],
    [q.supplier_calls ?? "—", "supplier API calls"], [q.retries ?? 0, "retries"],
  ].map(([b, s]) => `<div class="stat"><b>${esc(b)}</b><span>${esc(s)}</span></div>`).join("");
  const po = (id) => `<a href="/purchase-orders/${id}">PO-${String(id).padStart(5, "0")}</a>`;
  $("#plan").innerHTML = plan.length ? `<thead><tr><th>Product</th><th class="num">Qty</th><th>Supplier</th><th class="num">Unit</th><th class="num">Total</th><th>Why</th><th>PO</th></tr></thead>
    <tbody>${plan.map((p) => `<tr><td><a href="/products/${p.product_id}">${esc(p.name)}</a><div class="sub mono">${esc(p.sku)}</div></td><td class="num">${p.qty}</td>
      <td>${esc(p.supplier)} ${p.used_fallback ? '<span class="pbadge">backup</span>' : ""}<div class="sub">${p.lead_time_days}-day lead time</div></td>
      <td class="num">${money(p.unit_cost)}</td><td class="num">${money(p.total)}</td><td class="small">${esc(p.reason)}</td><td>${po(p.po_id)}</td></tr>`).join("")}</tbody>
    <tfoot><tr><td>Total</td><td></td><td></td><td></td><td class="num">${money(total)}</td><td></td><td></td></tr></tfoot>`
    : `<tbody><tr><td class="empty">Nothing needs reordering right now.</td></tr></tbody>`;
}

// ---------------------------------------------------------------- side panels

async function loadRuns() {
  const rows = await api("/api/runs");
  $("#runs").innerHTML = rows.length ? rows.map((r) => {
    const dur = r.finished_at && r.started_at ? `${(r.finished_at - r.started_at).toFixed(1)}s` : r.status;
    return `<li><button data-id="${r.id}"><span class="dot ${r.status}"></span><b>#${r.id}</b><span class="chaos">${esc(r.user_name || "")} · ${esc(r.chaos.replace("chaos = ", ""))}${r.workers_used > 1 ? ` · ${r.workers_used} workers` : ""}</span><span class="dur">${esc(dur)}</span></button></li>`;
  }).join("") : '<li class="muted small" style="padding:8px 0">No runs yet. Be the first.</li>';
  $("#runs").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => openRun(+b.dataset.id, true)));
}

// ---------------------------------------------------------------- boot

(async function boot() {
  META = await api("/api/meta");
  render();
  loadRuns();
  const m = location.hash.match(/run=(\d+)/);
  if (m) openRun(+m[1]);
  setInterval(loadRuns, 10000);
})();
