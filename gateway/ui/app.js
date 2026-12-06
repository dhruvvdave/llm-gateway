"use strict";

const $ = (id) => document.getElementById(id);
const stage = $("stage"), thread = $("thread"), form = $("composer");
const input = $("input"), send = $("send"), route = $("route"), reset = $("reset");

let history = [];
let busy = false;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text; // model output stays text, never HTML
  return n;
}

const usd = (v) => (v ? "$" + (v < 0.001 ? v.toPrecision(2) : v.toFixed(4)) : "$0");
const ms = (v) => (v >= 1000 ? (v / 1000).toFixed(1) + " s" : Math.round(v) + " ms");

// Route menu: Auto (the gateway's default policy), Auto with a named policy, or one model directly.
async function loadRoutes() {
  const { data } = await (await fetch("/v1/models")).json();
  const auto = el("optgroup");
  auto.label = "Routing";
  for (const p of ["rules", "cascade", "fixed"]) {
    const o = el("option", null, "Auto · " + p);
    o.value = "auto:" + p;
    auto.append(o);
  }
  const direct = el("optgroup");
  direct.label = "Model";
  const models = data.filter((m) => m.id !== "auto" && m.available);
  const real = models.filter((m) => m.owned_by !== "mock"); // mock only shows on the load-test gateway
  for (const m of real.length ? real : models) {
    const o = el("option", null, m.id);
    o.value = m.id;
    direct.append(o);
  }
  route.append(auto, direct);
  fitRoute();
}

// Size the route pill to the chosen option (Safari has no field-sizing yet).
function fitRoute() {
  if (CSS.supports("field-sizing", "content")) return;
  const ctx = (fitRoute.c ||= document.createElement("canvas").getContext("2d"));
  ctx.font = getComputedStyle(route).font;
  route.style.width = Math.ceil(ctx.measureText(route.selectedOptions[0].text).width) + 36 + "px";
}

function grow() {
  input.style.height = "auto";
  input.style.height = input.scrollHeight + "px";
  send.disabled = busy || !input.value.trim();
}

function add(node) {
  thread.append(node);
  thread.scrollTop = thread.scrollHeight;
  reset.hidden = false;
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

  const [model, policy] = route.value.split(":");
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
route.addEventListener("change", fitRoute);
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    form.requestSubmit();
  }
});

reset.addEventListener("click", () => {
  history = [];
  thread.replaceChildren();
  reset.hidden = true;
  input.focus();
});

fitRoute();
loadRoutes().catch(() => {});
input.focus();
