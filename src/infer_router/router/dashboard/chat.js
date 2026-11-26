// Chat page: talks to the router's OpenAI-compatible /v1/chat/completions
// (streaming), and shows the router's per-request metrics under each reply.
"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const ms = (v) => v == null ? "–" : v >= 1000 ? (v / 1000).toFixed(2) + " s" : v.toFixed(v < 10 ? 2 : 0) + " ms";

let models = [], history = [], images = [], controller = null;

function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.className = "toast show err";
  clearTimeout(t._h); t._h = setTimeout(() => (t.className = "toast"), 5000);
}

// Tiny, safe formatting: escape everything, then only ``` blocks and `inline` code.
function fmt(text) {
  return esc(text).replace(/\n*```[\w-]*\n?([\s\S]*?)\n?```\n*/g, (_, c) => `<pre><code>${c}</code></pre>`)
                  .replace(/`([^`\n]+)`/g, "<code>$1</code>");
}

async function loadModels() {
  const r = await fetch("/v1/models").then((r) => r.json());
  models = r.data.filter((m) => m.kind === "chat");
  const sel = $("model"), prev = localStorage.getItem("chat.model");
  sel.innerHTML = models.map((m) => `<option value="${esc(m.id)}">${esc(m.id)} · ${m.replicas} replica${m.replicas === 1 ? "" : "s"}</option>`).join("")
    || `<option value="">No chat models running</option>`;
  if (models.some((m) => m.id === prev)) sel.value = prev;
  syncCaps();
}

function syncCaps() {
  const m = models.find((x) => x.id === $("model").value);
  const caps = m ? m.capabilities : [];
  $("think-wrap").hidden = !caps.includes("thinking-hybrid");
  $("img-btn").hidden = !caps.includes("vision");
  if (!caps.includes("vision")) { images = []; renderAttach(); }
  localStorage.setItem("chat.model", $("model").value);
}

function renderAttach() {
  $("attachments").innerHTML = images.map((src, i) =>
    `<span><img src="${src}" alt=""><button type="button" data-rm="${i}" title="Remove"><i class="om-icon om-icon-close"></i></button></span>`).join("");
}

function addMsg(role, html) {
  $("empty")?.remove();
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  el.innerHTML = html;
  $("thread").appendChild(el);
  $("thread").scrollTop = $("thread").scrollHeight;
  return el;
}

function setBusy(busy) {
  const b = $("send");
  b.className = "icon-btn " + (busy ? "stop" : "send");
  b.title = busy ? "Stop" : "Send";
  b.innerHTML = `<i class="om-icon om-icon-${busy ? "stop" : "arrow-up"}"></i>`;
}

async function send() {
  const text = $("input").value.trim();
  const model = $("model").value;
  if (!text || !model) return;
  const content = images.length
    ? [{type: "text", text}, ...images.map((url) => ({type: "image_url", image_url: {url}}))]
    : text;
  addMsg("user", `<div class="bubble">${images.map((s) => `<img src="${s}" alt="">`).join("")}${esc(text)}</div>`);
  history.push({role: "user", content});
  $("input").value = ""; images = []; renderAttach(); autosize();

  const out = addMsg("assistant", `<details class="reasoning" hidden><summary>Thinking…</summary><div></div></details>
    <div class="bubble cursor"></div><div class="meta">${esc(model)} · routing…</div>`);
  const bubble = out.querySelector(".bubble"), rbox = out.querySelector(".reasoning"), meta = out.querySelector(".meta");
  const sys = $("system").value.trim();
  const body = {model, stream: true, max_tokens: parseInt($("max").value) || 1024,
                think: $("think").checked && !$("think-wrap").hidden,
                messages: (sys ? [{role: "system", content: sys}] : []).concat(history)};
  let answer = "", reasoning = "", m = null;
  const t0 = performance.now(); let tFirst = null;
  controller = new AbortController(); setBusy(true);
  try {
    const r = await fetch("/v1/chat/completions", {method: "POST", signal: controller.signal,
      headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error?.message || r.statusText);
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream: true});
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const line = buf.slice(0, i); buf = buf.slice(i + 2);
        if (!line.startsWith("data: ") || line === "data: [DONE]") continue;
        const d = JSON.parse(line.slice(6));
        if (d.error) throw new Error(d.error.message);
        const delta = d.choices?.[0]?.delta || {};
        if (delta.reasoning_content) {
          tFirst ??= performance.now();
          reasoning += delta.reasoning_content;
          rbox.hidden = false; rbox.querySelector("div").textContent = reasoning;
        }
        if (delta.content) {
          tFirst ??= performance.now();
          answer += delta.content; bubble.innerHTML = fmt(answer);
          if (reasoning) rbox.querySelector("summary").textContent = `Thought for ${reasoning.length} characters`;
        }
        if (d.x_metrics) m = d.x_metrics;
        $("thread").scrollTop = $("thread").scrollHeight;
      }
    }
  } catch (e) {
    if (e.name !== "AbortError") { out.classList.add("error"); bubble.textContent = e.message; history.pop(); }
  } finally {
    controller = null; setBusy(false);
    bubble.classList.remove("cursor");
    if (reasoning && !answer) rbox.querySelector("summary").textContent = "Thought, but ran out of tokens before answering";
    if (answer || reasoning) history.push({role: "assistant", content: answer});
    const wall = performance.now() - t0;
    meta.innerHTML = m
      ? `<span class="badge info">${esc(m.node)}</span>` + [`queue ${ms(m.queue_wait_ms)}`,
         `first token ${ms(m.worker_ttft_ms)}`, reasoning ? `first answer ${ms(m.worker_ttfa_ms)}` : "",
         m.prompt_tokens ? `prompt ${m.prompt_tokens} tok, ${m.cached_tokens} cached` : "",
         `${m.output_tokens} tok`, `routing ${ms(m.routing_ms)}`, `in browser ${ms(tFirst ? tFirst - t0 : null)} / ${ms(wall)}`]
        .filter(Boolean).join(" · ")
      : `${esc(model)} · ${out.classList.contains("error") ? "failed" : "stopped"}`;
  }
}

function autosize() { const t = $("input"); t.style.height = "auto"; t.style.height = Math.min(t.scrollHeight, 200) + "px"; }

$("composer").addEventListener("submit", (e) => { e.preventDefault(); controller ? controller.abort() : send(); });
$("input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); if (!controller) send(); }
});
$("input").addEventListener("input", autosize);
$("model").addEventListener("change", syncCaps);
$("new").addEventListener("click", () => {
  history = []; $("thread").innerHTML = `<p class="empty muted om-subhead" id="empty">New chat.</p>`;
});
$("img").addEventListener("change", async (e) => {
  for (const f of e.target.files) {
    images.push(await new Promise((ok) => { const r = new FileReader(); r.onload = () => ok(r.result); r.readAsDataURL(f); }));
  }
  e.target.value = ""; renderAttach();
});
$("attachments").addEventListener("click", (e) => {
  const b = e.target.closest("[data-rm]"); if (b) { images.splice(+b.dataset.rm, 1); renderAttach(); }
});
loadModels().catch((e) => toast(e.message));
setInterval(() => loadModels().catch(() => {}), 15000);  // replicas come and go
