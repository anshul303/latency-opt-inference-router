// Dashboard: one SSE stream (/api/stream, 1 Hz) drives every live panel.
// Management actions are plain JSON calls to /api/*. No framework: the
// whole UI is a render(state) function plus a few event handlers.
"use strict";

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const ms = (v) => v == null ? "–" : v >= 1000 ? (v / 1000).toFixed(2) + " s" : v.toFixed(v < 10 ? 2 : 0) + " ms";
const gib = (b) => (b / 2 ** 30).toFixed(1);
const kt = (n) => n >= 100000 ? (n / 1000).toFixed(0) + "k" : n >= 10000 ? (n / 1000).toFixed(1).replace(/\.0$/, "") + "k" : n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n ?? 0);
const ago = (t) => { const s = Math.max(0, Date.now() / 1000 - t); return s < 60 ? `${s.toFixed(0)} s ago` : `${(s / 60).toFixed(0)} min ago`; };

let state = null;
const formState = {};        // node -> {model, parallel}: survives re-renders

function toast(msg, isErr = false) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show" + (isErr ? " err" : "");
  clearTimeout(t._h);
  t._h = setTimeout(() => (t.className = "toast"), isErr ? 6000 : 3000);
}

async function api(method, path, body) {
  const r = await fetch(path, {method, headers: {"Content-Type": "application/json"},
                               body: body === undefined ? undefined : JSON.stringify(body)});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error?.message || `${r.status} ${r.statusText}`);
  return j;
}

// ------------------------------------------------------------------ live view
function connect() {
  const es = new EventSource("/api/stream");
  es.onopen = () => { $("conn").textContent = "live"; $("conn").className = "badge ok"; };
  es.onerror = () => { $("conn").textContent = "reconnecting"; $("conn").className = "badge warn"; };
  es.onmessage = (e) => { state = JSON.parse(e.data); render(state); };
}

function render(s) {
  const up = s.nodes.filter((n) => n.up).length;
  $("sub").textContent = `${up} of ${s.nodes.length} machines up · ${s.models.length} models`;
  $("policy").textContent = `policy: ${s.policy}`;
  const tog = $("placement-toggle");
  if (document.activeElement !== tog) tog.checked = s.placement.enabled;

  const t = s.traffic;
  $("s-rps").textContent = t.rps.toFixed(2);
  $("s-p50").textContent = ms(t.ttft_p50);
  $("s-p95").textContent = ms(t.ttft_p95);
  $("s-route").textContent = ms(t.routing_p99);
  $("s-err").textContent = `${t.errors}`;
  $("s-cache").textContent = t.cache_hit == null ? "–" : `${Math.round(t.cache_hit * 100)}%`;
  $("s-cache").title = t.cache_pred_err == null ? "" : `router's prediction off by ${Math.round(t.cache_pred_err * 100)}% of prompt tokens on average`;
  renderSpark(t.series);

  renderNodes(s.nodes);
  renderModels(s.models);
  renderRecent(s.recent);
  renderEvents(s.placement);
  syncLoadModels(s.models);
}

function renderSpark(series) {
  // Bars, one per 10 s bucket; an empty bucket is a gap, not zero latency.
  const svg = $("spark"), pts = series.filter((b) => b.p95 != null);
  if (!pts.length) { svg.innerHTML = ""; $("spark-cap").textContent = "TTFT p95 per 10 s, last 5 minutes · no traffic yet"; return; }
  const max = Math.max(...pts.map((b) => b.p95)), w = 600 / series.length;
  svg.innerHTML = series.map((b, i) => b.p95 == null ? "" :
    `<rect x="${(i * w + 2).toFixed(1)}" y="${(64 - b.p95 / max * 58).toFixed(1)}" width="${(w - 4).toFixed(1)}"
      height="${(b.p95 / max * 58).toFixed(1)}" rx="2"><title>${ms(b.p95)} · ${b.n} requests</title></rect>`).join("");
  $("spark-cap").textContent = `TTFT p95 per 10 s, last 5 minutes · tallest bar ${ms(max)}`;
}

const STATE_BADGE = {ready: "ok", loading: "info", draining: "warn", starting: "info"};

function renderNodes(nodes) {
  const host = $("nodes");
  for (const n of nodes) {
    let card = host.querySelector(`[data-node="${CSS.escape(n.addr)}"]`);
    if (!card) {
      card = document.createElement("div");
      card.className = "card node";
      card.dataset.node = n.addr;
      host.appendChild(card);
    }
    // Don't rebuild a card the user is interacting with (open select, typing).
    if (card.contains(document.activeElement)) continue;
    card.classList.toggle("down", !n.up);
    const memFrac = n.mem_total ? n.mem_used / n.mem_total : 0;
    const head = `
      <div class="node-head">
        <div><p class="om-body-strong">${esc(n.node_id)}</p>
          <p class="om-caption muted">${esc(n.accelerator || n.addr)}</p></div>
        <span class="badge ${n.up ? "ok" : "bad"}">${n.up ? "up" : "down"}</span>
      </div>
      <div><div class="meter ${memFrac > 0.9 ? "hot" : ""}"><i style="width:${(memFrac * 100).toFixed(1)}%"></i></div>
        <p class="om-caption muted om-num">${gib(n.mem_used)} of ${gib(n.mem_total)} GiB memory used
          ${n.profile ? ` · profile ${esc(n.profile)}` : " · no profile"}</p></div>`;
    const models = n.models.map((m) => {
      const slots = Array.from({length: m.parallel}, (_, i) => `<span class="${i < m.active ? "on" : ""}"></span>`).join("")
        + Array.from({length: Math.min(m.queued, 12)}, () => `<span class="q"></span>`).join("");
      return `<div class="slotmodel">
        <div class="slotrow"><span class="om-body-strong">${esc(m.model)}</span>
          <span class="badge ${STATE_BADGE[m.state] || ""}">${esc(m.state)}</span></div>
        <div class="slots" title="${m.active} active of ${m.parallel} slots, ${m.queued} queued">${slots}</div>
        ${m.kind === "chat" && m.ctx_pool ? `<div class="kv" title="KV pool: tokens reserved by running requests (prompt + max_tokens)">
          <div class="meter ${m.ctx_reserved / m.ctx_pool > 0.9 ? "hot" : ""}"><i style="width:${(100 * m.ctx_reserved / m.ctx_pool).toFixed(1)}%"></i></div>
          <span class="om-caption muted om-num">${kt(m.ctx_reserved)} / ${kt(m.ctx_pool)} ctx</span></div>
        <p class="om-caption muted om-num">cache hit ${m.prompt_tokens_total ? (100 * m.cached_tokens_total / m.prompt_tokens_total).toFixed(0) + "%" : "–"}
          of ${kt(m.prompt_tokens_total)} prompt tokens · prefill ${m.prefill_tps ? kt(m.prefill_tps) + " tok/s" : "–"} · max ${kt(m.max_request_ctx)}/request</p>` : ""}
        <div class="slotrow"><span class="om-caption muted om-num">${m.active}/${m.parallel} busy · ${m.queued} queued ·
          ${m.tps} tok/s · ${gib(m.mem)} GiB · idle ${m.idle_s}s</span>
          <button class="btn danger" data-act="unload" data-node="${esc(n.addr)}" data-model="${esc(m.model)}"
            ${m.state !== "ready" ? "disabled" : ""}>Unload</button></div>
      </div>`;
    }).join("");
    const running = new Set(n.models.map((m) => m.model));
    const opts = n.loadable.filter((l) => !running.has(l.model));
    const f = formState[n.addr] || {};
    const form = n.up && opts.length ? `<div class="load-form">
        <select data-form="model" data-node="${esc(n.addr)}">${opts.map((l) =>
          `<option value="${esc(l.model)}" ${f.model === l.model ? "selected" : ""}>${esc(l.model)} · ~${gib(l.est_bytes)} GiB @${l.parallel}</option>`).join("")}</select>
        <input type="number" min="1" max="32" placeholder="slots" title="batch slots (empty = profile)"
          data-form="parallel" data-node="${esc(n.addr)}" value="${esc(f.parallel || "")}">
        <button class="btn" data-act="load" data-node="${esc(n.addr)}">Load</button></div>` : "";
    card.innerHTML = head + models + form;
  }
}

function renderModels(models) {
  $("models").innerHTML = `<tr><th>Model</th><th>Kind</th><th>Capabilities</th><th class="r">Replicas</th>
    <th>Machines</th><th class="r">Slots</th><th class="r">Active</th><th class="r">Queued</th></tr>` +
    (models.length ? models.map((m) => `<tr><td class="om-body-strong">${esc(m.id)}</td><td>${esc(m.kind)}</td>
      <td>${m.caps.map((c) => `<span class="badge">${esc(c)}</span>`).join(" ")}</td>
      <td class="r">${m.replicas}</td><td>${esc(m.nodes.join(", "))}</td><td class="r">${m.slots}</td>
      <td class="r">${m.active}</td><td class="r">${m.queued ? `<span class="badge warn">${m.queued}</span>` : 0}</td></tr>`).join("")
      : `<tr><td colspan="8" class="muted">No models reported yet</td></tr>`);
}

function renderRecent(rows) {
  $("recent").innerHTML = `<tr><th>When</th><th>Model</th><th>Machine</th><th class="r">TTFT</th>
    <th class="r">Queue</th><th class="r">Total</th><th class="r" title="prompt tokens: cached / total (router's prediction)">Prompt cached</th><th class="r">Tokens</th><th></th></tr>` +
    (rows.length ? rows.map((r) => `<tr><td class="muted">${ago(r.t)}</td><td>${esc(r.model)}</td>
      <td>${esc(r.node || "–")}</td><td class="r">${ms(r.ttft_ms)}</td><td class="r">${ms(r.queue_ms)}</td>
      <td class="r">${ms(r.total_ms)}</td>
      <td class="r" title="router predicted ${r.predicted_cached ?? "–"} cached">${r.prompt_tokens ? `${kt(r.cached_tokens)} / ${kt(r.prompt_tokens)}` : "–"}${r.predicted_cached != null && r.prompt_tokens ? ` <span class="muted">(${kt(r.predicted_cached)})</span>` : ""}</td>
      <td class="r">${r.tokens ?? (r.inputs != null ? r.inputs + " in" : "–")}</td>
      <td>${r.ok ? (r.retried ? `<span class="badge warn">retried</span>` : "") : `<span class="badge bad">${esc(r.error)}</span>`}</td></tr>`).join("")
      : `<tr><td colspan="9" class="muted">No requests yet</td></tr>`);
}

function renderEvents(p) {
  const evs = [...p.events].reverse();
  const inflight = Object.entries(p.in_flight).map(([n, m]) =>
    `<li><span class="badge info">in progress</span> adding ${esc(m)} on ${esc(n)}</li>`).join("");
  $("events").innerHTML = inflight + (evs.length ? evs.map((e) => {
    const what = e.phase === "start" ? `${e.action === "replace" ? "Replace" : "Add"} ${esc(e.model)} on ${esc(e.node)}`
      + (e.evict?.length ? `, evicting ${esc(e.evict.join(", "))}` : "")
      : e.phase === "loaded" ? `Loaded ${esc(e.model)} on ${esc(e.node)} in ${ms(e.took_ms)}`
      : e.phase === "unloaded" ? `Unloaded ${esc(e.model)} on ${esc(e.node)}`
      : e.phase === "failed" ? `<span class="badge bad">failed</span> ${esc(e.model)} on ${esc(e.node)}: ${esc(e.error)}`
      : `Placement ${esc(e.phase)}`;
    return `<li><p class="when">${ago(e.t)}</p>${what}${e.reason ? `<p class="om-caption muted">${esc(e.reason)}</p>` : ""}</li>`;
  }).join("") : `<li class="muted">No placement actions yet${p.enabled ? "" : " (controller is off)"}</li>`);
}

// ------------------------------------------------------------------ actions
document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.dataset.form) (formState[el.dataset.node] ||= {})[el.dataset.form] = el.value;
});
document.addEventListener("input", (e) => {
  const el = e.target;
  if (el.dataset.form) (formState[el.dataset.node] ||= {})[el.dataset.form] = el.value;
});

document.addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const node = b.dataset.node;
  b.disabled = true;
  try {
    if (b.dataset.act === "unload") {
      if (!confirm(`Unload ${b.dataset.model} from this machine? In-flight requests finish first.`)) return;
      toast(`Draining ${b.dataset.model}…`);
      const r = await api("POST", `/api/nodes/${encodeURIComponent(node)}/unload`, {model: b.dataset.model});
      toast(`Unloaded ${r.model} in ${ms(r.took_ms)}`);
    } else if (b.dataset.act === "load") {
      const card = b.closest(".node");
      const model = card.querySelector("select[data-form=model]").value;
      const parallel = parseInt(card.querySelector("input[data-form=parallel]").value) || 0;
      toast(`Loading ${model}…`);
      const r = await api("POST", `/api/nodes/${encodeURIComponent(node)}/load`, {model, parallel});
      delete formState[node];
      toast(`Loaded ${r.model} in ${ms(r.took_ms)}`);
    }
  } catch (err) {
    toast(err.message, true);
  } finally {
    b.disabled = false;
    b.blur();
  }
});

$("placement-toggle").addEventListener("change", async (e) => {
  try {
    await api("PUT", "/api/settings", {placement: {enabled: e.target.checked}});
    toast(`Dynamic placement ${e.target.checked ? "on" : "off"}`);
  } catch (err) { toast(err.message, true); e.target.checked = !e.target.checked; }
  e.target.blur();
});

// ------------------------------------------------------------------ settings + re-sync
const PL_LABELS = {
  sustain_s: "Queue must persist (s)", idle_s: "Evict only if idle for (s)",
  min_residency_s: "Keep a new model at least (s)", cooldown_s: "Per-machine cooldown (s)",
  headroom_mib: "Memory headroom (MiB)", default_load_ms: "Assumed load time (ms)",
  default_tps: "Assumed tok/s if unknown", work_tokens: "Assumed tokens per request",
};

async function loadSettings() {
  const s = await api("GET", "/api/settings");
  $("frac").value = s.sweet_spot.min_per_req_frac;
  $("frac-v").textContent = Math.round(s.sweet_spot.min_per_req_frac * 100) + "%";
  $("pl-form").innerHTML = Object.entries(s.placement).map(([k, v]) =>
    `<label>${esc(PL_LABELS[k] || k)}<input type="number" step="any" min="0" data-pl="${esc(k)}" value="${esc(v)}"></label>`).join("");
}

$("frac").addEventListener("input", (e) => ($("frac-v").textContent = Math.round(e.target.value * 100) + "%"));
$("frac-save").addEventListener("click", async () => {
  try {
    await api("PUT", "/api/settings", {sweet_spot: {min_per_req_frac: parseFloat($("frac").value)}});
    toast("Threshold saved. Re-sync a machine to see what changes.");
  } catch (err) { toast(err.message, true); }
});
$("pl-save").addEventListener("click", async () => {
  const placement = {};
  document.querySelectorAll("[data-pl]").forEach((el) => (placement[el.dataset.pl] = parseFloat(el.value)));
  try { await api("PUT", "/api/settings", {placement}); toast("Placement settings applied"); }
  catch (err) { toast(err.message, true); }
});

const rescored = {};  // profile -> last rescore preview

async function loadProfiles() {
  const ps = await api("GET", "/api/profiles");
  $("profiles").innerHTML = ps.map((p) => {
    const pv = rescored[p.name];
    const rows = Object.entries(p.models).map(([m, v]) => {
      const nv = pv?.models[m]?.new;
      const best = v.sweep.reduce((a, r) => (r.aggregate_tps > a.aggregate_tps ? r : a), v.sweep[0]);
      return `<tr><td>${esc(m)}</td><td class="r">${v.parallel}</td>
        <td class="r">${nv == null ? "–" : nv === v.parallel ? nv : `<span class="badge info">${nv}</span>`}</td>
        <td class="r">${v.sweep.map((r) => r.B).join(" · ")}</td>
        <td class="r">${best.aggregate_tps} @ ${best.B}</td></tr>`;
    }).join("");
    const changed = pv && Object.entries(pv.models).some(([m, c]) => c.new !== c.old);
    return `<div class="profile" data-profile="${esc(p.name)}">
      <div class="profile-head"><div><p class="om-body-strong">${esc(p.name)}</p>
        <p class="om-caption muted">${esc(p.accelerator || "")} · profiled ${esc(p.profiled_at || "?")}
        ${p.rescored_at ? ` · rescored ${esc(p.rescored_at)}` : ""}</p></div>
        <div class="actions">
          <button class="btn quiet" data-prof="preview">Re-sync</button>
          <button class="btn" data-prof="save" ${pv ? "" : "disabled"}>Save${changed ? " + apply" : ""}</button>
          <button class="btn quiet" data-prof="reprofile">Re-profile</button></div></div>
      <table><tr><th>Model</th><th class="r">Slots now</th><th class="r">At new threshold</th>
        <th class="r">Batch sizes swept</th><th class="r">Peak tok/s</th></tr>${rows}</table>
      <pre class="log" hidden></pre></div>`;
  }).join("") || `<p class="muted">No saved profiles in config/profiles/</p>`;
}

async function applyProfile(name, changes) {
  // Restart each running copy whose slot count changed, on the machine using
  // this profile. Unload drains in-flight requests first.
  const n = state?.nodes.find((x) => x.profile === name || x.node_id === name);
  if (!n) return toast(`Saved. No running machine uses profile ${name}.`);
  for (const [model, c] of Object.entries(changes)) {
    const m = n.models.find((x) => x.model === model);
    if (!m || m.parallel === c.new) continue;
    toast(`Restarting ${model} on ${n.node_id} with ${c.new} slots…`);
    await api("POST", `/api/nodes/${encodeURIComponent(n.addr)}/unload`, {model});
    await api("POST", `/api/nodes/${encodeURIComponent(n.addr)}/load`, {model, parallel: c.new});
  }
  toast(`Applied to ${n.node_id}`);
}

$("profiles").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-prof]");
  if (!b) return;
  const box = b.closest(".profile"), name = box.dataset.profile, frac = parseFloat($("frac").value);
  b.disabled = true;
  try {
    if (b.dataset.prof === "preview") {
      rescored[name] = await api("POST", `/api/profiles/${encodeURIComponent(name)}/rescore`, {min_per_req_frac: frac});
      await loadProfiles();
    } else if (b.dataset.prof === "save") {
      const r = await api("POST", `/api/profiles/${encodeURIComponent(name)}/rescore`, {min_per_req_frac: frac, save: true});
      delete rescored[name];
      const changed = Object.fromEntries(Object.entries(r.models).filter(([, c]) => c.new !== c.old));
      if (Object.keys(changed).length &&
          confirm(`Restart ${Object.keys(changed).join(", ")} on ${name} with the new slot counts?`)) {
        await applyProfile(name, changed);
      } else toast("Profile saved");
      await loadProfiles();
    } else if (b.dataset.prof === "reprofile") {
      if (!confirm(`Re-profile ${name}? This stops its worker and benchmarks for several minutes.`)) return;
      const job = await api("POST", `/api/profiles/${encodeURIComponent(name)}/reprofile`, {});
      const log = box.querySelector("pre.log");
      log.hidden = false;
      const poll = setInterval(async () => {
        const j = await api("GET", `/api/jobs/${job.id}`);
        log.textContent = j.log.slice(-4000);
        log.scrollTop = log.scrollHeight;
        if (j.status !== "running") { clearInterval(poll); toast(`Re-profile ${j.status}`, j.status !== "done"); loadProfiles(); }
      }, 2000);
    }
  } catch (err) { toast(err.message, true); }
  finally { b.disabled = false; }
});

// ------------------------------------------------------------------ load simulation
let ltJob = null;

function syncLoadModels(models) {
  const sel = $("lt-model");
  if (document.activeElement === sel) return;
  const prev = sel.value, ids = models.filter((m) => m.replicas).map((m) => m.id);
  if (sel.dataset.ids !== ids.join()) {
    sel.innerHTML = models.filter((m) => m.replicas).map((m) =>
      `<option value="${esc(m.id)}">${esc(m.id)} (${esc(m.kind)})</option>`).join("");
    sel.dataset.ids = ids.join();
    if (ids.includes(prev)) sel.value = prev;
  }
  const m = models.find((x) => x.id === sel.value);
  $("lt-think-wrap").hidden = !(m && m.caps.includes("thinking-hybrid"));
}

function syncMode() {
  const open = $("lt-mode").value === "open";
  document.querySelectorAll(".lt-open").forEach((e) => (e.hidden = !open));
  document.querySelectorAll(".lt-closed").forEach((e) => (e.hidden = open));
}

function renderJob(j) {
  const running = j && j.status === "running";
  $("lt-start").textContent = running ? "Stop" : "Start";
  $("lt-start").className = running ? "btn danger" : "btn";
  if (!j) return;
  const p = j.params || {};
  const what = `${p.model} · ${p.mode === "open" ? `${p.rate} req/s for ${p.duration}s` : `${p.users} users, ${p.requests} requests`} · ${p.workload}${p.think ? " · think" : ""}`;
  $("lt-status").textContent = running ? `Running: ${what} (${Math.round(Date.now() / 1000 - j.started)} s)`
    : `${j.status[0].toUpperCase() + j.status.slice(1)}: ${what}`;
  const s = j.summary;
  $("lt-result").innerHTML = s ? `<div class="lt-sum">${[
      ["Requests", s.requests], ["Errors", s.errors], ["Req/s", s.throughput_rps],
      ["TTFT p50", ms(s.ttft_p50)], ["TTFT p95", ms(s.ttft_p95)], ["TTFT p99", ms(s.ttft_p99)],
      ["Output tok/s", s.output_tok_per_s], ["Queue p95", ms(s.queue_wait_p95)],
      ["Routing p99", ms(s.routing_ms_p99)]].filter(([, v]) => v != null && v !== "–")
      .map(([k, v]) => `<div><p>${k}</p><p>${esc(v)}</p></div>`).join("")}</div>
      <p class="om-caption muted">Raw: ${esc(j.out || "")} · by machine: ${esc(JSON.stringify(s.by_node || {}))}</p>`
    : j.status === "failed" ? `<pre class="log">${esc(j.log.slice(-2000))}</pre>` : "";
}

async function pollJob() {
  if (!ltJob) return;
  ltJob = await api("GET", `/api/jobs/${ltJob.id}`);
  renderJob(ltJob);
  if (ltJob.status === "running") setTimeout(pollJob, 1000);
}

$("lt-mode").addEventListener("change", syncMode);
$("lt-model").addEventListener("change", () => state && syncLoadModels(state.models));
$("lt-start").addEventListener("click", async () => {
  try {
    if (ltJob && ltJob.status === "running") {
      await api("DELETE", `/api/jobs/${ltJob.id}`);
      return;
    }
    const body = {model: $("lt-model").value, mode: $("lt-mode").value,
      users: +$("lt-users").value, requests: +$("lt-requests").value,
      rate: +$("lt-rate").value, duration: +$("lt-duration").value,
      workload: $("lt-workload").value, think: $("lt-think").checked && !$("lt-think-wrap").hidden};
    ltJob = await api("POST", "/api/loadtest", body);
    renderJob(ltJob);
    pollJob();
  } catch (err) { toast(err.message, true); }
});

async function loadLoadtest() {
  const info = await api("GET", "/api/loadtest");
  $("lt-workload").innerHTML = info.workloads.map((w) => `<option>${esc(w)}</option>`).join("");
  ltJob = info.running || info.history[0] || null;
  renderJob(ltJob);
  if (ltJob?.status === "running") pollJob();
}

syncMode();
loadLoadtest().catch((e) => toast(e.message, true));
connect();
loadSettings().catch((e) => toast(e.message, true));
loadProfiles().catch((e) => toast(e.message, true));
