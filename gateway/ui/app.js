"use strict";

const $ = (id) => document.getElementById(id);
const stage = $("stage"), thread = $("thread"), form = $("composer");
const input = $("input"), send = $("send"), more = $("more"), menu = $("menu"), routes = $("routes");

let history = [];
let busy = false;
let route = localStorage.getItem("route") || "auto"; // "auto", "auto:<policy>" or a model name

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text; // model output stays text, never HTML
  return n;
}

const usd = (v) => (v ? "$" + (v < 0.001 ? v.toPrecision(2) : v.toFixed(4)) : "$0");
const ms = (v) => (v >= 1000 ? (v / 1000).toFixed(1) + " s" : Math.round(v) + " ms");

// Settings menu

function choice(label, value) {
  const b = el("button", null, label);
  b.type = "button";
  b.setAttribute("role", "menuitemradio");
  b.setAttribute("aria-checked", String(value === route));
  b.addEventListener("click", () => {
    route = value;
    localStorage.setItem("route", value);
    for (const o of routes.querySelectorAll("button")) o.setAttribute("aria-checked", String(o === b));
    toggleMenu(false);
  });
  return b;
}

async function loadRoutes() {
  const { data } = await (await fetch("/v1/models")).json();
  const models = data.filter((m) => m.id !== "auto" && m.available);
  const real = models.filter((m) => m.owned_by !== "mock"); // mock only shows on the load-test gateway
  const list = real.length ? real : models;
  if (route !== "auto" && !route.startsWith("auto:") && !list.some((m) => m.id === route)) route = "auto";

  routes.append(el("div", "heading", "Routing"), choice("Auto", "auto"));
  for (const p of ["rules", "cascade", "fixed"]) routes.append(choice("Auto · " + p, "auto:" + p));
  routes.append(el("div", "heading", "Model"));
  for (const m of list) routes.append(choice(m.id, m.id));
}

function toggleMenu(open = menu.hidden) {
  menu.hidden = !open;
  more.setAttribute("aria-expanded", String(open));
  if (open) (menu.querySelector('[aria-checked="true"]') || menu.querySelector("button")).focus();
}

more.addEventListener("click", () => toggleMenu());
document.addEventListener("click", (e) => {
  if (!menu.hidden && !e.target.closest(".corner")) toggleMenu(false);
});
document.addEventListener("keydown", (e) => {
  if (menu.hidden) return;
  if (e.key === "Escape") { toggleMenu(false); more.focus(); }
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    const items = [...menu.querySelectorAll("button")];
    const i = items.indexOf(document.activeElement) + (e.key === "ArrowDown" ? 1 : -1);
    items[(i + items.length) % items.length].focus();
  }
});

$("reset").addEventListener("click", () => {
  history = [];
  thread.replaceChildren();
  toggleMenu(false);
  input.focus();
});

// Conversation

function grow() {
  input.style.height = "auto";
  input.style.height = input.scrollHeight + "px";
  send.disabled = busy || !input.value.trim();
}

function add(node) {
  thread.append(node);
  thread.scrollTop = thread.scrollHeight;
  return node;
}

function details(body) {
  const g = body.x_gateway;
  const d = el("details");
  d.append(el("summary", null, `${g.served_model} · ${ms(g.latency_ms)} · ${usd(g.shadow_cost_usd)}`));
  const dl = el("dl");
  const rows = [
    ["provider", g.provider],
    ["policy", g.policy],
    ["tokens", `${body.usage?.prompt_tokens ?? 0} in, ${body.usage?.completion_tokens ?? 0} out`],
    ["attempts", g.attempts],
    ["cache", g.cache_hit ? "hit" : "miss"],
    ["trace", g.trace.join("\n")],
  ];
  for (const [k, v] of rows) dl.append(el("dt", null, k), el("dd", null, String(v)));
  d.append(dl);
  return d;
}

async function ask(text) {
  history.push({ role: "user", content: text });
  add(el("li", "user text", text));
  const reply = add(el("li", "pending"));
  reply.append(el("div", "text", "Thinking"));

  const [model, policy] = route.split(":");
  const headers = { "content-type": "application/json", "x-run-tag": "ui" };
  if (policy) headers["x-routing-policy"] = policy;

  busy = true;
  stage.classList.add("busy");
  grow();
  try {
    const r = await fetch("/v1/chat/completions", { method: "POST", headers, body: JSON.stringify({ model, messages: history }) });
    const body = await r.json();
    if (!r.ok) throw new Error(body.error?.message || `HTTP ${r.status}`);
    const answer = body.choices?.[0]?.message?.content ?? "";
    history.push({ role: "assistant", content: answer });
    reply.className = "";
    reply.firstChild.textContent = answer;
    reply.append(details(body));
  } catch (err) {
    history.pop(); // drop the unanswered turn so the next message doesn't resend it
    reply.className = "error";
    reply.firstChild.textContent = err.message;
  } finally {
    busy = false;
    stage.classList.remove("busy");
    grow();
    thread.scrollTop = thread.scrollHeight;
  }
}

form.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (!text || busy) return;
  input.value = "";
  ask(text);
});

input.addEventListener("input", grow);
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    form.requestSubmit();
  }
});

loadRoutes().catch(() => routes.append(choice("Auto", "auto")));
input.focus();
