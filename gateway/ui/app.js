"use strict";

const $ = (id) => document.getElementById(id);
const stage = $("stage"), thread = $("thread"), form = $("composer");
const input = $("input"), send = $("send"), more = $("more"), menu = $("menu");
const unlock = $("unlock"), keyInput = $("key");
const isMac = /Mac|iPhone|iPad/.test(navigator.platform);

let history = [];
let pending = null; // AbortController of the request in flight
let route = localStorage.getItem("route"); // "policy:<name>" or "model:<name>"; null until the menu loads
let retry = null; // the question to resend once the access key is in

/* Access key: only asked for when the gateway has auth on and answers 401. */

function api(path, opts = {}) {
  const key = localStorage.getItem("key");
  const headers = { ...(opts.headers || {}) };
  if (key) headers.authorization = "Bearer " + key;
  return fetch(path, { ...opts, headers });
}

function locked(wrongKey) {
  localStorage.removeItem("key");
  form.hidden = true;
  unlock.hidden = false;
  keyInput.value = "";
  keyInput.placeholder = wrongKey ? "That key didn't work" : "Access key";
  keyInput.focus();
}

unlock.addEventListener("submit", async (e) => {
  e.preventDefault();
  const key = keyInput.value.trim();
  if (!key) return;
  localStorage.setItem("key", key);
  const r = await api("/v1/models").catch(() => null);
  if (r?.status === 401) return locked(true);
  unlock.hidden = true;
  form.hidden = false;
  menu.replaceChildren();
  await buildMenu();
  input.focus();
  if (retry) { const q = retry; retry = null; ask(q); }
});

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text; // everything goes in as text, never HTML
  return n;
}

const usd = (v) => (v ? "$" + (v < 0.001 ? v.toPrecision(2) : v.toFixed(4)) : "$0");
const ms = (v) => (v >= 1000 ? (v / 1000).toFixed(1) + " s" : Math.round(v) + " ms");

/* Markdown, the small subset models use: paragraphs, lists, headings, code, bold, italic. */

function inline(parent, text) {
  for (const part of text.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\s][^*\n]*\*)/)) {
    if (!part) continue;
    if (part.startsWith("`")) parent.append(el("code", null, part.slice(1, -1)));
    else if (part.startsWith("**")) parent.append(el("strong", null, part.slice(2, -2)));
    else if (part.startsWith("*") && part.length > 2) parent.append(el("em", null, part.slice(1, -1)));
    else parent.append(part);
  }
  return parent;
}

function markdown(target, src) {
  const blocks = src.split(/^```[^\n]*\n?/m);
  blocks.forEach((block, i) => {
    if (i % 2) return target.append(el("pre", null, block.replace(/\n$/, "")));
    let para = null, list = null;
    for (const line of block.split("\n")) {
      const item = line.match(/^\s*(?:([-*•])|(\d+)[.)])\s+(.*)/);
      const heading = line.match(/^#{1,6}\s+(.*)/);
      if (item) {
        const tag = item[1] ? "UL" : "OL";
        if (list?.tagName !== tag) target.append((list = el(tag)));
        list.append(inline(el("li"), item[3]));
        para = null;
      } else if (heading) {
        target.append(inline(el("p", "heading"), heading[1]));
        para = list = null;
      } else if (!line.trim()) {
        para = list = null;
      } else if (para) {
        inline(para, "\n" + line);
      } else {
        target.append(inline((para = el("p")), line));
        list = null;
      }
    }
  });
}

/* Settings menu */

function item(label, hint, onPick, checked) {
  const b = el("button");
  b.type = "button";
  b.setAttribute("role", checked == null ? "menuitem" : "menuitemradio");
  if (checked != null) b.setAttribute("aria-checked", String(checked));
  b.append(el("span", null, label));
  if (hint) b.append(el("span", "hint", hint));
  b.addEventListener("click", () => { onPick(b); closeMenu(); });
  return b;
}

function pickRoute(value) {
  return (b) => {
    route = value;
    localStorage.setItem("route", value);
    for (const o of menu.querySelectorAll("[role=menuitemradio]")) o.setAttribute("aria-checked", String(o === b));
  };
}

async function buildMenu() {
  try {
    const [statusR, modelsR] = await Promise.all([api("/admin/status"), api("/v1/models")]);
    if (statusR.status === 401 || modelsR.status === 401) {
      locked(false);
      return;
    }
    const [status, models] = await Promise.all([statusR.json(), modelsR.json()]);
    const usable = models.data.filter((m) => m.id !== "auto" && m.available);
    const real = usable.filter((m) => m.owned_by !== "mock"); // mock only shows on the load-test gateway
    const list = real.length ? real : usable;
    const valid = ["fixed", "rules", "cascade"].map((p) => "policy:" + p).concat(list.map((m) => "model:" + m.id));
    if (!valid.includes(route)) route = "policy:" + status.default_policy;

    menu.append(el("div", "heading", "Routing"));
    for (const p of ["rules", "cascade", "fixed"]) {
      const v = "policy:" + p;
      menu.append(item(p[0].toUpperCase() + p.slice(1), p === status.default_policy ? "default" : "", pickRoute(v), route === v));
    }
    menu.append(el("div", "heading", "Model"));
    for (const m of list) menu.append(item(m.id, m.owned_by, pickRoute("model:" + m.id), route === "model:" + m.id));
    menu.append(el("hr"));
  } catch {
    route = null; // gateway default
  }
  menu.append(item("New chat", isMac ? "⌘K" : "Ctrl K", newChat));
  if (localStorage.getItem("key")) menu.append(item("Forget access key", "", () => { newChat(); locked(false); }));
  for (const h of menu.querySelectorAll(".heading, hr")) h.setAttribute("role", "presentation");
}

function openMenu() {
  menu.hidden = false;
  more.setAttribute("aria-expanded", "true");
  (menu.querySelector('[aria-checked="true"]') || menu.querySelector("button")).focus();
}

function closeMenu(refocus) {
  if (menu.hidden) return;
  menu.hidden = true;
  more.setAttribute("aria-expanded", "false");
  if (refocus) more.focus();
}

more.addEventListener("click", () => (menu.hidden ? openMenu() : closeMenu()));
document.addEventListener("pointerdown", (e) => { if (!e.target.closest(".corner")) closeMenu(); });
menu.addEventListener("keydown", (e) => {
  const items = [...menu.querySelectorAll("button")];
  const at = items.indexOf(document.activeElement);
  const step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
  if (step) {
    e.preventDefault();
    items[(at + step + items.length) % items.length].focus();
  } else if (e.key === "Home" || e.key === "End") {
    e.preventDefault();
    items.at(e.key === "Home" ? 0 : -1).focus();
  } else if (e.key === "Escape" || e.key === "Tab") {
    closeMenu(e.key === "Escape");
  }
});

/* Conversation */

function newChat() {
  pending?.abort();
  history = [];
  thread.replaceChildren();
  input.focus();
}

function update() {
  input.style.height = "auto";
  input.style.height = input.scrollHeight + "px";
  send.classList.toggle("busy", !!pending);
  send.setAttribute("aria-label", pending ? "Stop" : "Send");
  send.disabled = !pending && !input.value.trim();
}

function add(node) {
  thread.append(node);
  thread.scrollTop = thread.scrollHeight;
  return node;
}

function info(summary, rows) {
  const d = el("details");
  d.append(el("summary", null, summary));
  const dl = el("dl");
  for (const [k, v] of rows) dl.append(el("dt", null, k), el("dd", null, String(v)));
  d.append(dl);
  return d;
}

function answered(reply, body) {
  const g = body.x_gateway;
  const answer = body.choices?.[0]?.message?.content ?? "";
  history.push({ role: "assistant", content: answer });
  const text = el("div", "text");
  markdown(text, answer);
  const rows = [["provider", g.provider]];
  if (g.ttft_ms != null) rows.push(["first token", ms(g.ttft_ms)]);
  reply.replaceChildren(text, info(`${g.served_model} · ${ms(g.latency_ms)} · ${usd(g.shadow_cost_usd)}`, [
    ...rows,
    ["policy", g.policy],
    ["tokens", `${body.usage?.prompt_tokens ?? 0} in, ${body.usage?.completion_tokens ?? 0} out`],
    ["attempts", g.attempts],
    ["cache", g.cache_hit ? "hit" : "miss"],
    ["trace", g.trace.join("\n")],
  ]));
}

function failed(reply, question, text, problem, reasons = []) {
  history.pop(); // forget the unanswered question; Try again asks it afresh
  reply.className = problem ? "error" : "stopped";
  reply.replaceChildren(el("div", "text", text));
  const again = el("button", "again", "Try again");
  again.type = "button";
  again.addEventListener("click", () => {
    if (pending) return;
    question.remove();
    reply.remove();
    ask(question.textContent);
  });
  const row = el("div", "row");
  row.append(again);
  if (problem) row.append(info("Details", reasons.length ? [["error", problem], ["attempts", reasons.join("\n")]] : [["error", problem]]));
  reply.append(row);
}

/* Read an SSE reply, showing the text as it arrives. Returns a body shaped like a non-streamed reply. */
async function readStream(r, reply) {
  const reader = r.body.getReader();
  const decoder = new TextDecoder();
  let buf = "", content = "", usage = null, gateway = null, error = null, drawn = false, frame = 0;
  const text = el("div", "text");
  const draw = () => {
    frame = 0;
    if (!drawn) { reply.className = ""; reply.replaceChildren(text); drawn = true; }
    text.replaceChildren();
    markdown(text, content);
    thread.scrollTop = thread.scrollHeight;
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buf.indexOf("\n\n")) >= 0) {
      const event = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      for (const line of event.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const data = line.slice(5).trim();
        if (data === "[DONE]") continue;
        let chunk;
        try { chunk = JSON.parse(data); } catch { continue; }
        if (chunk.error) error = chunk.error;
        if (chunk.usage) usage = chunk.usage;
        if (chunk.x_gateway) gateway = chunk.x_gateway;
        const piece = chunk.choices?.[0]?.delta?.content;
        if (piece) {
          content += piece;
          if (!frame && reply.isConnected) frame = requestAnimationFrame(draw);
        }
      }
    }
  }
  if (frame) cancelAnimationFrame(frame);
  if (error) return { error };
  if (!gateway) return { error: { message: "the stream ended before the reply finished" } };
  return { choices: [{ message: { content } }], usage, x_gateway: gateway };
}

async function ask(text) {
  history.push({ role: "user", content: text });
  const question = add(el("li", "user", text));
  const reply = add(el("li", "pending"));
  reply.append(el("div", "text", "Thinking"));

  const [kind, name] = (route || "model:auto").split(":");
  const headers = { "content-type": "application/json", "x-run-tag": "ui" };
  if (kind === "policy") headers["x-routing-policy"] = name;
  const model = kind === "model" ? name : "auto";

  const ctrl = (pending = new AbortController());
  stage.classList.add("busy");
  update();
  try {
    const r = await api("/v1/chat/completions", {
      method: "POST", headers, signal: ctrl.signal, body: JSON.stringify({ model, messages: history, stream: true }),
    });
    const streamed = r.ok && (r.headers.get("content-type") || "").startsWith("text/event-stream");
    const body = streamed ? await readStream(r, reply) : await r.json().catch(() => ({}));
    if (!reply.isConnected) return; // New chat cleared the thread while this was in flight
    if (body.error) {
      reply.className = "";
      return failed(reply, question, "The answer broke off.", body.error.message);
    }
    reply.className = "";
    if (r.status === 401) {
      history.pop();
      question.remove();
      reply.remove();
      retry = text;
      return locked(!!localStorage.getItem("key"));
    }
    if (r.ok) answered(reply, body);
    else if (r.status === 503) failed(reply, question, "No model could answer right now.", body.error?.message, body.error?.details);
    else if (r.status === 429) failed(reply, question, "Too many requests. Wait a minute and try again.", body.error?.message);
    else failed(reply, question, "The gateway rejected this request.", body.error?.message || `HTTP ${r.status}`);
  } catch (err) {
    if (!reply.isConnected) return;
    reply.className = "";
    if (err.name === "AbortError") failed(reply, question, "Stopped.");
    else failed(reply, question, "Can't reach the gateway. Is it running?", err.message);
  } finally {
    if (pending === ctrl) pending = null;
    stage.classList.toggle("busy", !!pending);
    update();
    thread.scrollTop = thread.scrollHeight;
  }
}

form.addEventListener("submit", (e) => {
  e.preventDefault();
  if (pending) return pending.abort();
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  ask(text);
});

input.addEventListener("input", update);
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    if (!pending) form.requestSubmit();
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key.toLowerCase() === "k" && (isMac ? e.metaKey : e.ctrlKey)) {
    e.preventDefault();
    closeMenu();
    newChat();
  }
});

buildMenu();
input.focus();
