// NDR Rescue ops console. Plain JS, no build step. Every value from the server is rendered with
// textContent (never innerHTML), and the page's CSP allows only this file as script.
"use strict";

const QUEUES = [
  ["", "All"], ["needs_agent", "Needs agent"], ["with_agent", "With agent"], ["no_reply", "No reply"],
  ["write_pending", "Write pending"], ["active", "In progress"], ["resolved", "Resolved"],
  ["closed", "Closed"], ["opted_out", "Opted out"],
];
const QUEUE_LABEL = Object.fromEntries(QUEUES.filter(([k]) => k));
const REASON = {
  CUSTOMER_NOT_REACHABLE: "Not reachable", ADDRESS_ISSUE: "Address issue",
  FUTURE_DELIVERY_REQUESTED: "Later delivery", CUSTOMER_REFUSED: "Refused", COD_NOT_READY: "COD not ready",
};
const LANG = { en: "English", hinglish: "Hinglish", hi: "Hindi", ta: "Tamil" };
const OUTCOME = { reattempt: "Re-attempt", address: "New address", prepaid: "Prepaid", rto: "Return (RTO)" };

const state = { me: null, queue: "", rows: [], selected: null, detail: null, tmsEvents: [], es: null };

// ------------------------------------------------------------------ helpers

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v === true) node.setAttribute(k, "");
    else node.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: options.body ? { "Content-Type": "application/json" } : {},
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* empty body */ }
  if (res.status === 401 && path !== "/api/console/login") { showLogin(); throw new Error("log in first"); }
  if (res.status === 403 && await signedInElsewhere()) throw new Error("another tab changed who is logged in here");
  if (!res.ok) {
    const detail = data && data.detail;
    throw new Error(typeof detail === "string" ? detail : (Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : `HTTP ${res.status}`));
  }
  return data;
}

function ago(iso) {
  if (!iso) return "";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${Math.floor(s)}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function istTime(iso) {
  if (!iso) return "";
  return new Date(iso).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short",
    hour: "2-digit", minute: "2-digit" });
}

function badge(queue) {
  return el("span", { class: `badge q-${queue}` }, QUEUE_LABEL[queue] || queue);
}

function debounce(fn, ms) {
  let t = null;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

// ------------------------------------------------------------------ login

function showLogin() {
  $("app").hidden = true;
  $("login").hidden = false;
  if (state.es) { state.es.close(); state.es = null; }
}

async function boot() {
  try {
    state.me = await api("/api/console/me");
  } catch (_) {
    showLogin();
    return;
  }
  $("login").hidden = true;
  $("app").hidden = false;
  $("who").textContent = `${state.me.email} · ${state.me.role === "ops_head" ? "ops head" : "agent"}`;
  $("seed-btn").hidden = state.me.role !== "ops_head";
  renderChips({});
  await Promise.all([loadRows(), loadMetrics(), loadSeed()]);
  connectStream();
}

// Every tab of this site shares one login cookie. If another tab logs in as someone else, this tab would
// keep showing the old name and role while its requests go out as the new user. Notice that and re-render.
async function signedInElsewhere() {
  if (!state.me) return false;
  let res;
  try { res = await fetch("/api/console/me", { credentials: "same-origin" }); } catch (_) { return false; }
  if (res.status === 401) { showLogin(); return true; }
  if (!res.ok) return false;
  const me = await res.json().catch(() => null);
  if (!me || (me.email === state.me.email && me.role === state.me.role)) return false;
  state.selected = null;
  $("detail").replaceChildren(el("p", { class: "muted empty" }, "Pick a shipment on the left."));
  await boot();
  flash(`This browser is now signed in as ${me.email} (${me.role === "ops_head" ? "ops head" : "agent"}): another tab logged in.`, true);
  return true;
}
window.addEventListener("focus", () => { signedInElsewhere(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) signedInElsewhere(); });

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("login-error").textContent = "";
  try {
    await api("/api/console/login", { method: "POST", body: { email: $("login-email").value, password: $("login-password").value } });
    $("login-password").value = "";
    await boot();
  } catch (err) {
    $("login-error").textContent = err.message;
  }
});

$("logout-btn").addEventListener("click", async () => {
  await api("/api/console/logout", { method: "POST" }).catch(() => {});
  state.selected = null;
  showLogin();
});

// ------------------------------------------------------------------ live updates

function connectStream() {
  if (state.es) state.es.close();
  const es = new EventSource("/api/console/stream");
  state.es = es;
  let reconnect = false;
  es.addEventListener("open", () => {
    $("live").classList.remove("off");
    if (reconnect) { refreshLists(); refreshDetail(); }  // changes made while disconnected were not pushed
    reconnect = true;
  });
  es.addEventListener("error", () => $("live").classList.add("off"));
  es.addEventListener("change", (ev) => {
    let data = {};
    try { data = JSON.parse(ev.data); } catch (_) { /* ignore */ }
    refreshLists();
    const d = state.detail;
    if (d && (!data.complete || (data.conversations || []).includes(d.id) || (data.ndrs || []).includes(d.shipment.ndr_id))) {
      refreshDetail();
    }
  });
}

const refreshLists = debounce(() => { loadRows(); loadMetrics(); }, 400);
const refreshDetail = debounce(() => { if (state.selected) loadDetail(state.selected, false); }, 300);

// ------------------------------------------------------------------ metrics

function tile(label, value, sub, title) {
  return el("div", { class: "tile", title: title || null },
    el("div", { class: "tile-value" }, value === null || value === undefined ? "–" : value),
    el("div", { class: "tile-label" }, label),
    sub ? el("div", { class: "tile-sub" }, sub) : null);
}

async function loadMetrics() {
  const channel = $("f-channel").value;
  const m = await api(`/api/console/metrics${channel ? `?channel=${encodeURIComponent(channel)}` : ""}`).catch(() => null);
  if (!m) return;
  const pct = (v) => (v === null || v === undefined ? null : `${v}%`);
  $("metrics").replaceChildren(
    tile("NDRs", m.ndrs),
    tile("Contacted", m.contacted, m.contacted_within_30_min_pct === null ? null : `${m.contacted_within_30_min_pct}% within 30 min`,
      "First message sent; within 30 minutes of the failed attempt"),
    tile("Replied", m.replied),
    tile("Saved", m.saved, pct(m.saved_pct) ? `${pct(m.saved_pct)} of contacted` : null,
      "Re-attempt, new address or prepaid booked in the TMS (RTO not counted)"),
    tile("RTO", m.rto, null, "Customer confirmed the return"),
    tile("Delivered", m.delivered === null ? "n/a" : m.delivered, null, m.delivered_note),
    tile("Median time to resolve", m.median_ttr_minutes === null ? null : `${m.median_ttr_minutes} min`),
    tile("With ops", m.handoffs, "needs agent + with agent",
      "Handed to a person: the customer asked for one, the bot could not understand, an outcome conflict, or an agent took over"),
    tile("No reply", m.no_reply, null, "Silent after the reminder; nothing written"),
    tile("Opted out", m.opted_out, null, "Said STOP; never messaged again"),
    tile("LLM ₹ per saved", m.inr_per_saved === null ? "₹0" : `₹${m.inr_per_saved}`, `₹${m.llm_cost_inr} total`,
      "LLM spend divided by saved shipments (the live deploy runs rules only)"),
  );
}

// ------------------------------------------------------------------ queue

function renderChips(counts) {
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  $("chips").replaceChildren(...QUEUES.map(([key, label]) => el("button", {
    class: `chip${state.queue === key ? " on" : ""}`, role: "tab", "aria-selected": state.queue === key ? "true" : "false",
    onclick: () => { state.queue = key; loadRows(); },
  }, label, el("span", { class: "count" }, key ? (counts[key] || 0) : total))));
}

async function loadRows() {
  const params = new URLSearchParams();
  if (state.queue) params.set("queue", state.queue);
  for (const [id, name] of [["f-reason", "reason"], ["f-brand", "brand"], ["f-channel", "channel"], ["f-language", "language"], ["f-q", "q"]]) {
    const v = $(id).value.trim();
    if (v) params.set(name, v);
  }
  const data = await api(`/api/console/conversations?${params}`).catch(() => null);
  if (!data) return;
  state.rows = data.rows;
  renderChips(data.counts);
  const brandSel = $("f-brand");
  const current = brandSel.value;
  brandSel.replaceChildren(el("option", { value: "" }, "All brands"), ...data.brands.map((b) => el("option", { value: b }, b)));
  brandSel.value = data.brands.includes(current) ? current : "";
  if (!data.rows.length) {
    $("rows").replaceChildren(el("p", { class: "muted empty" }, "No shipments match."));
    return;
  }
  $("rows").replaceChildren(...data.rows.map((r) => el("button", {
    class: `row${state.selected === r.id ? " on" : ""}`, onclick: () => select(r.id),
  },
  el("div", { class: "row-top" },
    el("span", { class: "awb" }, r.awb), badge(r.queue),
    r.outbox ? el("span", { class: `pill ob-${r.outbox.status.toLowerCase()}` }, `${OUTCOME[r.outbox.action] || r.outbox.action}: ${r.outbox.status.toLowerCase()}`) : null),
  el("div", { class: "row-sub muted" },
    [r.customer, r.brand, REASON[r.reason] || r.reason, LANG[r.language] || r.language, r.channel === "eval" ? "eval API" : null]
      .filter(Boolean).join(" · "),
    el("span", { class: "when", "data-at": r.last_activity }, ago(r.last_activity))),
  r.assigned ? el("div", { class: "row-sub small" }, `with ${r.assigned}`) : null)));
}

for (const id of ["f-reason", "f-brand", "f-channel", "f-language"]) {
  $(id).addEventListener("change", () => { loadRows(); if (id === "f-channel") loadMetrics(); });
}
$("f-q").addEventListener("input", debounce(loadRows, 300));

// ------------------------------------------------------------------ one conversation

async function select(id) {
  state.selected = id;
  state.tmsEvents = [];
  for (const b of document.querySelectorAll(".row")) b.classList.remove("on");
  await loadDetail(id, true);
  loadRows();
}

async function loadDetail(id, withTms) {
  let d;
  try {
    d = await api(`/api/console/conversations/${id}?tms=${withTms ? 1 : 0}`);
  } catch (err) {
    $("detail").replaceChildren(el("p", { class: "error" }, err.message));
    return;
  }
  if (state.selected !== id) return;
  if (withTms) state.tmsEvents = d.timeline.filter((e) => e.source === "tms");
  else d.timeline = d.timeline.concat(state.tmsEvents).sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : 0));
  const typing = state.detail && state.detail.id === d.id ? captureInputs() : null;
  state.detail = d;
  renderDetail(d, withTms);
  if (typing) restoreInputs(typing);  // a live update must not wipe a half-typed reply or form
}

const INPUT_IDS = ["reply-text", "o-action", "o-date", "o-slot", "o-line1", "o-landmark", "o-pincode", "o-reason", "o-note"];

function captureInputs() {
  const values = {};
  for (const id of INPUT_IDS) { const n = $(id); if (n) values[id] = n.value; }
  const a = document.activeElement;
  const focus = a && INPUT_IDS.includes(a.id) ? a.id : null;
  let range = null;
  try { range = focus ? [a.selectionStart, a.selectionEnd] : null; } catch (_) { range = null; }
  return { values, focus, range };
}

function restoreInputs(saved) {
  for (const [id, v] of Object.entries(saved.values)) { const n = $(id); if (n && !n.disabled) n.value = v; }
  const action = $("o-action");
  if (action) action.dispatchEvent(new Event("change"));
  const n = saved.focus && $(saved.focus);
  if (n && !n.disabled) {
    n.focus();
    try { if (saved.range && saved.range[0] !== null) n.setSelectionRange(saved.range[0], saved.range[1]); } catch (_) { /* not a text field */ }
  }
}

function section(title, ...body) {
  return el("section", { class: "block" }, el("h3", {}, title), ...body);
}

function renderDetail(d, withTms) {
  const s = d.shipment;
  const mine = d.controller === "human" && (d.assigned === state.me.email || state.me.role === "ops_head");
  const actions = el("div", { class: "actions" });
  if (d.controller === "human") {
    actions.append(el("button", { class: "ghost", disabled: !mine, onclick: () => act(`/release`, "Released to the bot") }, "Release to bot"));
  }
  if (!(d.controller === "human" && d.assigned === state.me.email) && !["OPTED_OUT", "SUPERSEDED"].includes(d.state)) {
    actions.append(el("button", { class: "primary", onclick: () => act(`/takeover`, "You have this conversation") }, d.controller === "human" && d.assigned ? "Take over (reassign)" : "Take over"));
  }
  actions.append(el("a", { class: "button ghost", href: d.chat_url, target: "_blank", rel: "noopener" }, "Open customer chat ↗"));

  const header = el("div", { class: "detail-head" },
    el("div", {},
      el("h2", {}, s.awb, " ", badge(d.queue)),
      el("div", { class: "muted" }, [s.brand, REASON[s.reason] || s.reason, LANG[d.language] || d.language,
        d.channel === "eval" ? "eval API" : "web chat", d.assigned ? `with ${d.assigned}` : (d.controller === "bot" ? "bot in control" : "waiting for an agent")]
        .filter(Boolean).join(" · "))),
    actions);

  const msgs = el("div", { class: "transcript" }, ...d.messages.map((m) => el("div", { class: `msg from-${m.sender}` },
    el("div", { class: "who" }, m.sender === "customer" ? "Customer" : m.sender === "agent" ? "Agent" : m.sender === "bot" ? "Bot" : m.sender,
      el("span", { class: "muted" }, istTime(m.at))),
    el("div", { class: "text" }, m.text))));
  if (!d.messages.length) msgs.append(el("p", { class: "muted" }, d.opted_out ? "No messages: the customer had opted out." : "No messages yet."));

  const replyForm = el("form", { class: "reply" },
    el("textarea", { id: "reply-text", rows: "2", maxlength: "1000", placeholder: d.can_reply ? "Reply as agent… (no refunds, discounts or free delivery)" : (d.opted_out ? "Customer said STOP: no more messages" : "Take over to reply"), disabled: !d.can_reply }),
    el("button", { class: "primary", type: "submit", disabled: !d.can_reply }, "Send"));
  replyForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = $("reply-text").value.trim();
    if (!text) return;
    try {
      await api(`/api/console/conversations/${d.id}/reply`, { method: "POST", body: { text } });
      $("reply-text").value = "";
      flash("Sent");
      loadDetail(d.id, false);
    } catch (err) { flash(err.message, true); }
  });

  const shipment = el("dl", { class: "facts" },
    ...[["Customer", s.customer], ["Phone", s.phone], ["Attempt", `#${s.attempt_no} · ${istTime(s.attempted_at)}`],
      ["Courier remark", s.courier_remark], ["Payment", s.payment_mode === "COD" ? `COD ₹${s.cod_amount}` : s.payment_mode],
      ["Items", (s.items || []).map((i) => `${i.qty || 1} × ${i.name}`).join(", ")],
      ["Address", [s.address.line1, s.address.landmark, s.address.city, s.address.pincode].filter(Boolean).join(", ")],
      ["Outcome", d.final_outcome ? (OUTCOME[d.final_outcome] || d.final_outcome) : "none yet"],
      ["Bot rules", rulesText(d.brand_rules)]]
      .flatMap(([k, v]) => [el("dt", {}, k), el("dd", {}, v || "–")]));

  const outbox = d.outbox.length ? el("table", { class: "table" },
    el("thead", {}, el("tr", {}, ...["Write", "Status", "Tries", "Idempotency key", "Payload"].map((h) => el("th", {}, h)))),
    el("tbody", {}, ...d.outbox.map((o) => el("tr", {},
      el("td", {}, `${o.kind === "optout" ? "opt-out" : OUTCOME[o.action] || o.action}`),
      el("td", {}, el("span", { class: `pill ob-${o.status.toLowerCase()}` }, o.status), o.last_error ? el("div", { class: "small muted" }, o.last_error) : null),
      el("td", {}, o.attempts), el("td", { class: "mono" }, o.idempotency_key),
      el("td", { class: "mono small" }, JSON.stringify(o.payload)))))) : el("p", { class: "muted" }, "Nothing written to the TMS yet.");

  const timeline = el("ol", { class: "timeline" }, ...d.timeline.map((e) => el("li", { class: `t-${e.source}` },
    el("span", { class: "t-when" }, istTime(e.at)),
    el("span", { class: `pill src-${e.source}` }, e.source === "tms" ? "TMS" : "app"),
    el("span", { class: "t-type" }, e.type), el("span", { class: "muted small" }, e.actor),
    Object.keys(e.detail || {}).length ? el("span", { class: "mono small" }, JSON.stringify(e.detail)) : null)));
  const tmsNote = d.timeline_tms_error ? el("p", { class: "error small" }, `TMS timeline unavailable (${d.timeline_tms_error}); showing ours.`)
    : el("button", { class: "link small", onclick: () => loadDetail(d.id, true) }, withTms ? "TMS events loaded · refresh" : "Load TMS events");

  $("detail").replaceChildren(header,
    el("div", { class: "detail-grid" },
      el("div", {}, section("Conversation", msgs, replyForm), mine ? section("Book an outcome", outcomeForm(d)) : null),
      el("div", {}, section("Shipment", shipment), section("TMS writes (outbox)", outbox), section("Timeline", tmsNote, timeline))));
  const t = document.querySelector(".transcript");
  if (t) t.scrollTop = t.scrollHeight;
}

function outcomeForm(d) {
  const today = new Date(new Date().toLocaleString("en-US", { timeZone: "Asia/Kolkata" }));
  const iso = (dt) => `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`;
  const max = new Date(today); max.setDate(max.getDate() + 3);
  const form = el("form", { class: "outcome" },
    el("label", {}, "Outcome ", el("select", { id: "o-action" },
      ...Object.entries(OUTCOME).map(([k, v]) => el("option", { value: k }, v)))),
    el("div", { class: "o-fields", "data-for": "reattempt" },
      el("label", {}, "Date ", el("input", { id: "o-date", type: "date", min: iso(today), max: iso(max) })),
      el("label", {}, "Slot ", el("select", { id: "o-slot" }, ...d.slots.map((s) => el("option", { value: s }, s))))),
    el("div", { class: "o-fields", "data-for": "address", hidden: true },
      el("label", {}, "Address line ", el("input", { id: "o-line1", maxlength: "200" })),
      el("label", {}, "Landmark ", el("input", { id: "o-landmark", maxlength: "120" })),
      el("label", {}, "Pincode ", el("input", { id: "o-pincode", inputmode: "numeric", maxlength: "6", pattern: "[1-9][0-9]{5}" }))),
    el("div", { class: "o-fields", "data-for": "rto", hidden: true },
      el("label", {}, "Reason ", el("select", { id: "o-reason" },
        ...["customer_refused", "customer_unreachable", "address_unserviceable", "other"].map((r) => el("option", { value: r }, r.replace(/_/g, " ")))))),
    el("label", {}, "How did the customer agree? ", el("input", { id: "o-note", required: true, minlength: "3", maxlength: "200", placeholder: "e.g. confirmed on a call at 4:10 PM" })),
    el("p", { class: "muted small" }, "Written once through the same outbox as the bot: a second booking for this shipment is refused."),
    el("button", { class: "primary", type: "submit" }, "Book in TMS"));
  form.querySelector("#o-action").addEventListener("change", (e) => {
    for (const f of form.querySelectorAll(".o-fields")) f.hidden = f.dataset.for !== e.target.value;
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const action = $("o-action").value;
    const body = { action, note: $("o-note").value };
    if (action === "reattempt") Object.assign(body, { date: $("o-date").value, slot: $("o-slot").value });
    if (action === "address") Object.assign(body, { line1: $("o-line1").value, landmark: $("o-landmark").value, pincode: $("o-pincode").value });
    if (action === "rto") body.reason = $("o-reason").value;
    try {
      const r = await api(`/api/console/conversations/${d.id}/action`, { method: "POST", body });
      flash(r.status === "done" ? (r.replayed ? "Already booked (same request)" : "Booked in the TMS") : "TMS slow: queued, it will land with the same key");
      loadDetail(d.id, true);
    } catch (err) { flash(err.message, true); }
  });
  return form;
}

async function act(path, okText) {
  const d = state.detail;
  if (!d) return;
  try {
    await api(`/api/console/conversations/${d.id}${path}`, { method: "POST" });
    flash(okText);
    loadDetail(d.id, false);
    loadRows();
  } catch (err) { flash(err.message, true); }
}

function flash(text, isError) {
  const n = el("div", { class: `toast${isError ? " error" : ""}`, role: "status" }, text);
  document.body.append(n);
  setTimeout(() => n.remove(), isError ? 6000 : 2500);
}

// ------------------------------------------------------------------ brand rules (G2)

function rulesText(r) {
  if (!r) return "";
  const text = `${r.tone} · offers ${r.actions.map((a) => OUTCOME[a] || a).join(", ")} · replies in ${r.languages.map((l) => LANG[l] || l).join(", ")}`;
  return r.eval_defaults ? `${text} (eval API: always the defaults)` : text;
}

function check(name, value, checked, disabled) {
  return el("label", { class: "check" }, el("input", { type: "checkbox", name, value, checked, disabled }), " ", name === "actions" ? OUTCOME[value] : LANG[value]);
}

function brandCard(b, meta) {
  const form = el("form", { class: "brand-card card" },
    el("div", { class: "brand-head" }, el("strong", {}, b.brand), " ",
      el("span", { class: "pill" }, b.customised ? "custom rules" : "defaults")),
    el("label", {}, "Tone ", el("select", { name: "tone", disabled: !meta.can_edit },
      ...meta.tones.map((t) => el("option", { value: t, selected: t === b.tone }, t === "friendly" ? "Friendly (default)" : "Formal")))),
    el("div", { class: "checks" }, el("span", { class: "muted small" }, "Outcomes the bot may offer and book"),
      check("actions", "reattempt", true, true),
      ...meta.optional_actions.map((a) => check("actions", a, b.actions.includes(a), !meta.can_edit))),
    el("div", { class: "checks" }, el("span", { class: "muted small" }, "Languages the bot replies in"),
      ...meta.languages.map((l) => check("languages", l, b.languages.includes(l), !meta.can_edit))),
    meta.can_edit ? el("div", { class: "actions" },
      el("button", { type: "submit", class: "primary" }, "Save"),
      el("button", { type: "button", class: "ghost", disabled: !b.customised, onclick: () => resetBrand(b.brand, form, meta) }, "Reset to defaults")) : null);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const picked = (name) => [...form.querySelectorAll(`input[name=${name}]:checked`)].map((i) => i.value);
    try {
      const saved = await api("/api/console/brands", { method: "PUT", body: { brand: b.brand, tone: form.querySelector("select[name=tone]").value, actions: picked("actions"), languages: picked("languages") } });
      flash(`Saved the rules for ${b.brand}`);
      form.replaceWith(brandCard(saved, meta));
    } catch (err) { flash(err.message, true); }
  });
  return form;
}

async function resetBrand(brand, form, meta) {
  try {
    const fresh = await api("/api/console/brands/reset", { method: "POST", body: { brand } });
    flash(`${brand} is back on the defaults`);
    form.replaceWith(brandCard(fresh, meta));
  } catch (err) { flash(err.message, true); }
}

async function showBrands() {
  state.selected = null;
  state.detail = null;
  for (const b of document.querySelectorAll(".row")) b.classList.remove("on");
  let meta;
  try { meta = await api("/api/console/brands"); } catch (err) { flash(err.message, true); return; }
  $("detail").replaceChildren(
    el("div", { class: "detail-head" }, el("div", {}, el("h2", {}, "Brand rules"), el("p", { class: "muted small" }, meta.note),
      meta.can_edit ? null : el("p", { class: "muted small" }, "Only the ops head can change them."))),
    el("div", { class: "brands" }, ...(meta.brands.length ? meta.brands.map((b) => brandCard(b, meta)) : [el("p", { class: "muted" }, "No brands yet.")])));
}

$("brands-btn").addEventListener("click", showBrands);

// ------------------------------------------------------------------ demo seeding

async function loadSeed() {
  if (state.me.role !== "ops_head") return;
  const s = await api("/api/console/seed").catch(() => null);
  if (!s) return;
  $("seed-btn").disabled = !s.enabled || s.running;
  $("seed-btn").title = s.enabled ? `Creates up to ${s.max} fresh sandbox NDRs and contacts them` : "No TMS_API_KEY on this deployment";
  $("seed-status").textContent = s.running ? `seeding… ${s.created}/${s.count}` : (s.finished_at ? `last seed: ${s.created} created, ${s.contacted} contacted` +
    (s.errors ? `, ${s.errors} failed${s.last_error ? ` (${s.last_error})` : ""}` : "") : "");
  if (s.running) setTimeout(loadSeed, 3000);
}

$("seed-btn").addEventListener("click", async () => {
  try {
    const r = await api("/api/console/seed", { method: "POST", body: { count: 6 } });
    flash(`Seeding ${r.started} demo NDRs…`);
    loadSeed();
  } catch (err) { flash(err.message, true); }
});

// "5m ago" labels are updated in the browser: an open tab must not query the server (or wake the database).
setInterval(() => { for (const n of document.querySelectorAll(".when[data-at]")) n.textContent = ago(n.dataset.at); }, 30000);
boot();
