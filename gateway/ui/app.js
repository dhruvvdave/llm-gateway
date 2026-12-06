// llm-gateway UI. Plain JS, no build step. Talks to the same endpoints any client uses.
"use strict";

const $ = (id) => document.getElementById(id);

function el(tag, text, cls) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text; // textContent only: model output never becomes HTML
  if (cls) n.className = cls;
  return n;
}

const usd = (v) => (v ? "$" + (v < 0.01 ? v.toPrecision(2) : v.toFixed(4)) : "$0");
const ms = (v) => (v >= 1000 ? (v / 1000).toFixed(2) + " s" : Math.round(v) + " ms");
const used = (u, limit) => (limit ? `${u}/${limit}` : u ? String(u) : "·");

// The mock provider is for load tests. Hide it unless it is all this gateway has (the :8001 load-test stack).
function hideMock(items, providerOf) {
  const real = items.filter((i) => providerOf(i) !== "mock");
  return real.length ? real : items;
}

async function getJSON(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url} ${r.status}`);
  return r.json();
}

async function loadModels() {
  const { data } = await getJSON("/v1/models");
  const sel = $("model");
  for (const m of hideMock(data.filter((m) => m.id !== "auto"), (m) => m.owned_by)) {
    const o = el("option", m.available ? m.id : `${m.id} (no key)`);
    o.value = m.id;
    o.disabled = !m.available;
    sel.append(o);
  }
}

async function loadStatus() {
  const s = await getJSON("/admin/status");
  $("default-policy").textContent = `default policy: ${s.default_policy}`;
  const body = $("providers").tBodies[0];
  body.replaceChildren();
  for (const [name, p] of hideMock(Object.entries(s.providers), ([n]) => n)) {
    const tr = el("tr");
    const q = p.quota;
    const state = !p.configured ? "no key" : q.cooldown_s > 0 ? `cooldown ${q.cooldown_s}s` : p.breaker.replace("_", " ");
    const nameCell = el("td");
    nameCell.append(el("span", null, "dot " + (p.configured ? p.breaker : "")), name);
    tr.append(
      nameCell,
      el("td", state, p.configured ? "" : "off"),
      el("td", used(q.rpm_used, q.rpm_limit), "num"),
      el("td", used(q.rpd_used, q.rpd_limit), "num"),
      el("td", used(q.tpm_used, q.tpm_limit), "num"),
    );
    body.append(tr);
  }
}

async function loadRequests() {
  const { data } = await getJSON("/admin/requests?limit=15");
  const body = $("requests").tBodies[0];
  body.replaceChildren();
  $("empty").hidden = data.length > 0;
  let cost = 0, errors = 0;
  for (const r of data) {
    cost += r.shadow_cost_usd;
    if (r.status !== "ok") errors++;
    const tr = el("tr", null, r.status === "ok" ? "" : "err");
    const time = new Date(r.ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    const served = r.status === "ok" ? r.served_model + (r.cache_hit ? " (cache)" : "") : "failed";
    tr.title = r.error || `${r.provider} · ${r.attempts} attempt(s) · ${r.prompt_tokens}+${r.completion_tokens} tokens`;
    tr.append(el("td", time), el("td", r.policy), el("td", served), el("td", Math.round(r.latency_ms), "num"), el("td", usd(r.shadow_cost_usd), "num"));
    body.append(tr);
  }
  $("totals").textContent = data.length ? `last ${data.length}: ${usd(cost)}${errors ? `, ${errors} failed` : ""}` : "";
}

function fact(label, value, cls) {
  const d = el("div");
  d.append(el("dt", label), el("dd", value, cls));
  return d;
}

function showResult(body, ok) {
  $("result").hidden = false;
  const answer = $("answer");
  const facts = $("facts");
  const trace = $("trace");
  facts.replaceChildren();
  trace.replaceChildren();
  if (!ok) {
    const e = body.error || {};
    answer.className = "answer error";
    answer.textContent = e.message || "Request failed.";
    for (const d of e.details || []) trace.append(el("li", d));
    return;
  }
  const g = body.x_gateway;
  answer.className = "answer";
  answer.textContent = body.choices?.[0]?.message?.content ?? "";
  facts.append(
    fact("served", g.served_model),
    fact("provider", g.provider),
    fact("policy", g.policy),
    fact("latency", ms(g.latency_ms)),
    fact("shadow cost", usd(g.shadow_cost_usd), "cost"),
    fact("tokens", `${body.usage?.prompt_tokens ?? 0} in / ${body.usage?.completion_tokens ?? 0} out`),
    fact("attempts", String(g.attempts)),
    fact("cache", g.cache_hit ? "hit" : "miss"),
  );
  for (const t of g.trace) trace.append(el("li", t));
}

async function send(ev) {
  ev.preventDefault();
  const prompt = $("prompt").value.trim();
  if (!prompt) return;
  const model = $("model").value;
  const headers = { "content-type": "application/json", "x-run-tag": "ui" };
  if (model === "auto" && $("policy").value) headers["x-routing-policy"] = $("policy").value;
  if ($("bypass").checked) headers["x-cache"] = "bypass";

  const btn = $("send");
  btn.disabled = true;
  btn.firstChild.textContent = "Sending ";
  try {
    const r = await fetch("/v1/chat/completions", {
      method: "POST",
      headers,
      body: JSON.stringify({ model, messages: [{ role: "user", content: prompt }] }),
    });
    showResult(await r.json(), r.ok);
  } catch (err) {
    showResult({ error: { message: String(err) } }, false);
  } finally {
    btn.disabled = false;
    btn.firstChild.textContent = "Send ";
    refresh();
  }
}

function refresh() {
  loadStatus().catch(() => {});
  loadRequests().catch(() => {});
}

$("ask").addEventListener("submit", send);
$("prompt").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) $("ask").requestSubmit();
});
$("model").addEventListener("change", () => {
  $("policy-wrap").hidden = $("model").value !== "auto";
});

loadModels().catch(() => {});
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 5000);
