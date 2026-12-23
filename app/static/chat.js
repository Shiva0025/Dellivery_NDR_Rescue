// Customer web chat. Plain JS; every message is rendered with textContent.
"use strict";

const token = decodeURIComponent(location.pathname.split("/").pop());
const base = `/api/chat/${encodeURIComponent(token)}`;
const $ = (id) => document.getElementById(id);
let sending = false;

function bubble(m) {
  const row = document.createElement("div");
  row.className = `bubble ${m.sender === "customer" ? "out" : "in"}`;
  if (m.sender === "agent") {
    const who = document.createElement("div");
    who.className = "who";
    who.textContent = "Support agent";
    row.append(who);
  }
  const text = document.createElement("div");
  text.textContent = m.text;
  const time = document.createElement("div");
  time.className = "time";
  time.textContent = new Date(m.at).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit" });
  row.append(text, time);
  return row;
}

async function load() {
  const res = await fetch(base);
  if (!res.ok) {
    $("messages").replaceChildren(Object.assign(document.createElement("p"), { className: "note", textContent: "This chat is not available." }));
    $("composer").hidden = true;
    return;
  }
  const data = await res.json();
  $("brand").textContent = `${data.brand || "Delivery"} support`;
  $("sub").textContent = `Order ${data.awb}`;
  $("messages").replaceChildren(...data.messages.map(bubble));
  $("messages").scrollTop = $("messages").scrollHeight;
  $("composer").hidden = data.closed && data.state === "SUPERSEDED";
}

$("composer").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = $("text").value.trim();
  if (!text || sending) return;
  sending = true;
  $("text").value = "";
  $("messages").append(bubble({ sender: "customer", text, at: new Date().toISOString() }));
  $("messages").scrollTop = $("messages").scrollHeight;
  try {
    await fetch(`${base}/messages`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
  } finally {
    sending = false;
    load();
  }
});

const es = new EventSource(`${base}/stream`);
es.addEventListener("change", () => { if (!sending) load(); });
es.addEventListener("open", () => { if (!sending) load(); });  // catch up after a reconnect
load();
