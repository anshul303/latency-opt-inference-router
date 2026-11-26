"""HTTP side of the router: an OpenAI-compatible API and the dashboard.

Runs in the router's process and event loop, so it reads the same live
telemetry the routing decision uses (no second source of truth).

OpenAI-compatible (so ordinary clients and SDKs can use the cluster):
  GET  /v1/models
  POST /v1/chat/completions   stream or not; reasoning in `reasoning_content`
  POST /v1/embeddings
These call the router's own gRPC service over loopback, so HTTP and gRPC
clients get exactly the same routing, retries and errors.

Dashboard API:
  GET  /api/state                     nodes, models, traffic, placement events
  GET  /api/stream                    the same, pushed every second (server-sent events)
  POST /api/nodes/{node}/load         {"model", "parallel"?}
  POST /api/nodes/{node}/unload       {"model"}
  GET/PUT /api/settings               sweet-spot threshold, placement tunables
  GET  /api/profiles                  saved sweeps + current picks per machine
  POST /api/profiles/{name}/rescore   re-pick slots from the saved sweep (no GPU work)
  POST /api/profiles/{name}/reprofile run the sweep on that machine (scripts/cluster.py)
  GET  /api/jobs/{id}                 status + log of a background job

Load/unload are powerful and unauthenticated: bind to 127.0.0.1 (the default)
or a private Tailscale address, never a public interface.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import sys
import time
import uuid
from pathlib import Path

import grpc
from aiohttp import web

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as pb_grpc
from infer_router.router.placement import Config as PlacementConfig

log = logging.getLogger("http")
ROOT = Path(__file__).resolve().parents[3]
STATIC = Path(__file__).resolve().parent / "dashboard"
SETTINGS = ROOT / "config/settings.json"
PROFILES = ROOT / "config/profiles"

HTTP_STATUS = {  # gRPC -> HTTP, following what OpenAI-style clients expect
    grpc.StatusCode.NOT_FOUND: 404, grpc.StatusCode.INVALID_ARGUMENT: 400,
    grpc.StatusCode.UNAVAILABLE: 503, grpc.StatusCode.RESOURCE_EXHAUSTED: 507,
    grpc.StatusCode.ALREADY_EXISTS: 409, grpc.StatusCode.DEADLINE_EXCEEDED: 504,
}


def _profile_module():
    """bench/profile_node.py's pick() is the one definition of the sweet-spot
    rule; reuse it rather than keeping a second copy in sync."""
    spec = importlib.util.spec_from_file_location("profile_node", ROOT / "bench/profile_node.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return s[max(0, min(len(s) - 1, round(p / 100 * len(s) + 0.5) - 1))]


def err(status: int, message: str, code: str = "") -> web.Response:
    return web.json_response({"error": {"message": message, "type": code or "error",
                                        "code": code}}, status=status)


def grpc_err(e: grpc.aio.AioRpcError) -> web.Response:
    return err(HTTP_STATUS.get(e.code(), 500), e.details() or e.code().name, e.code().name)


class HttpApi:
    def __init__(self, svc, tracker, controller, grpc_port: int, policy_name: str) -> None:
        self.svc = svc                # RouterService (model index, request log)
        self.tracker = tracker        # live telemetry
        self.controller = controller  # PlacementController (enabled or not)
        self.policy_name = policy_name
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{grpc_port}")
        self.router = pb_grpc.RouterStub(self.channel)
        self.jobs: dict[str, dict] = {}
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.grpc_port = grpc_port

    def app(self) -> web.Application:
        app = web.Application(client_max_size=32 * 2**20)  # images in chat requests
        r = app.router
        r.add_get("/v1/models", self.models)
        r.add_post("/v1/chat/completions", self.chat)
        r.add_post("/v1/embeddings", self.embeddings)
        r.add_get("/api/state", self.state)
        r.add_get("/api/stream", self.stream)
        r.add_post("/api/nodes/{node}/load", self.load)
        r.add_post("/api/nodes/{node}/unload", self.unload)
        r.add_get("/api/settings", self.get_settings)
        r.add_put("/api/settings", self.put_settings)
        r.add_get("/api/profiles", self.profiles)
        r.add_post("/api/profiles/{name}/rescore", self.rescore)
        r.add_post("/api/profiles/{name}/reprofile", self.reprofile)
        r.add_get("/api/jobs/{id}", self.job)
        r.add_delete("/api/jobs/{id}", self.stop_job)
        r.add_get("/api/loadtest", self.loadtest_info)
        r.add_post("/api/loadtest", self.loadtest)
        r.add_get("/", lambda _: web.FileResponse(STATIC / "index.html"))
        r.add_get("/chat", lambda _: web.FileResponse(STATIC / "chat.html"))
        r.add_static("/static/", STATIC)
        r.add_static("/omega/", ROOT / "omega-design-system")
        return app

    # ------------------------------------------------------------ OpenAI-compatible
    async def models(self, request):
        ml = await self.router.ListModels(pb.ListModelsRequest())
        return web.json_response({"object": "list", "data": [
            {"id": m.id, "object": "model", "created": 0, "owned_by": "infer-router",
             "kind": m.kind, "capabilities": list(m.capabilities), "replicas": m.replicas,
             "nodes": list(m.nodes), "total_slots": m.total_slots} for m in ml.models]})

    @staticmethod
    def _parse_messages(body: dict) -> tuple[list[pb.ChatMessage], list[bytes]]:
        """OpenAI messages -> our ChatMessages + images. Content may be a string
        or a list of parts ({"type":"text"} / {"type":"image_url"} with a data URL)."""
        msgs, images = [], []
        for m in body.get("messages") or []:
            content = m.get("content") or ""
            if isinstance(content, list):
                texts = []
                for part in content:
                    if part.get("type") == "text":
                        texts.append(part.get("text", ""))
                    elif part.get("type") == "image_url":
                        url = (part.get("image_url") or {}).get("url", "")
                        if not url.startswith("data:"):
                            raise ValueError("only data: URLs are supported for images")
                        images.append(base64.b64decode(url.split(",", 1)[1]))
                content = "\n".join(texts)
            msgs.append(pb.ChatMessage(role=m.get("role", "user"), content=content))
        if not msgs:
            raise ValueError("messages is required")
        return msgs, images

    async def chat(self, request):
        try:
            body = await request.json()
            msgs, images = self._parse_messages(body)
        except (ValueError, json.JSONDecodeError) as e:
            return err(400, str(e), "invalid_request_error")
        # `think` is ours; also accept the llama.cpp/Qwen convention.
        think = bool(body.get("think") or
                     (body.get("chat_template_kwargs") or {}).get("enable_thinking"))
        req = pb.GenerateRequest(request_id=f"http-{uuid.uuid4().hex[:8]}",
                                 model=body.get("model", ""), messages=msgs, images=images,
                                 max_tokens=int(body.get("max_tokens") or 256), think=think)
        cid, created, model = f"chatcmpl-{uuid.uuid4().hex[:12]}", int(time.time()), req.model

        if not body.get("stream"):
            text, reasoning, m = [], [], None
            try:
                async for c in self.router.Generate(req):
                    text.append(c.text)
                    reasoning.append(c.reasoning)
                    if c.done:
                        m = c.metrics
            except grpc.aio.AioRpcError as e:
                return grpc_err(e)
            msg = {"role": "assistant", "content": "".join(text)}
            if any(reasoning):
                msg["reasoning_content"] = "".join(reasoning)
            return web.json_response({
                "id": cid, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                "usage": {"completion_tokens": m.output_tokens if m else 0},
                "x_metrics": _metrics(m)})

        # Streaming: open the gRPC stream first so errors become proper HTTP
        # statuses instead of a 200 followed by a broken stream.
        call = self.router.Generate(req)
        try:
            first = await call.read()
        except grpc.aio.AioRpcError as e:
            return grpc_err(e)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream",
                                           "Cache-Control": "no-cache"})
        await resp.prepare(request)

        async def send(delta: dict, finish: str | None = None, extra: dict | None = None):
            payload = {"id": cid, "object": "chat.completion.chunk", "created": created,
                       "model": model, "choices": [{"index": 0, "delta": delta,
                                                    "finish_reason": finish}], **(extra or {})}
            await resp.write(f"data: {json.dumps(payload)}\n\n".encode())

        try:
            c = first
            while c is not grpc.aio.EOF:
                if c.reasoning:
                    await send({"reasoning_content": c.reasoning})
                if c.text:
                    await send({"content": c.text})
                if c.done:
                    await send({}, "stop", {"x_metrics": _metrics(c.metrics)})
                c = await call.read()
        except grpc.aio.AioRpcError as e:  # failed mid-stream: tell the client in-band
            await resp.write(f"data: {json.dumps({'error': {'message': e.details()}})}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    async def embeddings(self, request):
        try:
            body = await request.json()
        except json.JSONDecodeError as e:
            return err(400, str(e), "invalid_request_error")
        inputs = body.get("input")
        inputs = [inputs] if isinstance(inputs, str) else list(inputs or [])
        try:
            r = await self.router.Embed(pb.EmbedRequest(
                request_id=f"http-{uuid.uuid4().hex[:8]}", model=body.get("model", ""),
                inputs=inputs))
        except grpc.aio.AioRpcError as e:
            return grpc_err(e)
        return web.json_response({
            "object": "list", "model": body.get("model"),
            "data": [{"object": "embedding", "index": i, "embedding": list(e.values)}
                     for i, e in enumerate(r.embeddings)],
            "x_metrics": _metrics(r.metrics)})

    # ------------------------------------------------------------ dashboard state
    def snapshot(self) -> dict:
        now = time.time()
        nodes = []
        for n in self.tracker.nodes.values():
            st = n.status
            up = n in self.tracker.healthy()
            nodes.append({
                "addr": n.addr, "node_id": n.node_id, "up": up,
                "telemetry_age_ms": round((time.monotonic() - n.last_seen) * 1000) if n.last_seen else None,
                "accelerator": st.accelerator if st else None,
                "profile": st.profile if st else None,
                "mem_total": st.vram_total_bytes if st else 0,
                "mem_used": st.vram_used_bytes if st else 0,
                "models": [{"model": m.model, "kind": m.kind, "capabilities": list(m.capabilities),
                            "parallel": m.parallel, "active": m.active, "queued": m.queued,
                            "router_inflight": n.inflight.get(m.model, 0),
                            "tps": round(m.tokens_per_sec, 1), "state": m.state,
                            "mem": m.vram_bytes, "idle_s": round(m.idle_s, 1),
                            "age_s": round(m.age_s), "load_ms": round(m.load_ms),
                            "ctx_pool": m.ctx_pool, "ctx_reserved": m.ctx_reserved,
                            "max_request_ctx": m.max_request_ctx,
                            "prompt_tokens_total": m.prompt_tokens_total,
                            "cached_tokens_total": m.cached_tokens_total,
                            "prefill_tps": round(m.prefill_tps)}
                           for m in st.models] if st else [],
                "loadable": [{"model": l.model, "est_bytes": l.est_bytes, "parallel": l.parallel}
                             for l in st.loadable] if st else [],
            })
        window = [r for r in self.svc.recent if now - r["t"] <= 60]
        ok = [r for r in window if r["ok"]]
        chat = [r for r in ok if r["kind"] == "chat" and r["ttft_ms"] is not None]
        traffic = {
            "window_s": 60, "requests": len(window), "errors": len(window) - len(ok),
            "rps": round(len(window) / 60, 2),
            "ttft_p50": pct([r["ttft_ms"] for r in chat], 50),
            "ttft_p95": pct([r["ttft_ms"] for r in chat], 95),
            "routing_p99": pct([r["routing_ms"] for r in ok], 99),
            "by_node": _count(ok, "node"), "by_model": _count(ok, "model"),
        }
        pt = sum(r["prompt_tokens"] or 0 for r in chat)
        traffic["cache_hit"] = round(sum(r["cached_tokens"] or 0 for r in chat) / pt, 3) if pt else None
        # How good is the router's guess of what each replica has cached?
        # Mean |predicted - actual| as a share of prompt tokens.
        pred = [r for r in chat if r.get("predicted_cached") is not None and r["prompt_tokens"]]
        traffic["cache_pred_err"] = round(sum(abs(r["predicted_cached"] - r["cached_tokens"])
                                              for r in pred) / sum(r["prompt_tokens"] for r in pred), 3) if pred else None
        # TTFT p95 per 10 s bucket over 5 min, from the router's own request
        # log (so a freshly opened page shows history, not a blank chart).
        series = []
        for i in range(30):
            lo, hi = now - 300 + i * 10, now - 290 + i * 10
            xs = [r["ttft_ms"] for r in self.svc.recent
                  if lo <= r["t"] < hi and r["ok"] and r["kind"] == "chat" and r["ttft_ms"] is not None]
            series.append({"t": hi, "p95": pct(xs, 95), "n": len(xs)})
        traffic["series"] = series
        c = self.controller
        return {
            "time": now, "policy": self.policy_name,
            "placement": {"enabled": bool(c and c.enabled),
                          "in_flight": dict(c.in_flight) if c else {},
                          "events": list(c.events[-30:]) if c else []},
            "nodes": nodes,
            "models": [{"id": k, **{kk: vv for kk, vv in v.items()}}
                       for k, v in sorted(self.svc.model_index().items())],
            "traffic": traffic,
            "recent": [{k: v for k, v in r.items()} for r in list(self.svc.recent)[-25:]][::-1],
        }

    async def state(self, request):
        return web.json_response(self.snapshot())

    async def stream(self, request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream",
                                           "Cache-Control": "no-cache"})
        await resp.prepare(request)
        try:
            while True:
                await resp.write(f"data: {json.dumps(self.snapshot())}\n\n".encode())
                await asyncio.sleep(1)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    # ------------------------------------------------------------ management
    def _node(self, key: str):
        for n in self.tracker.nodes.values():
            if key in (n.addr, n.node_id):
                return n
        return None

    async def load(self, request):
        n = self._node(request.match_info["node"])
        if n is None:
            return err(404, "unknown node")
        body = await request.json()
        try:
            r = await n.stub.LoadModel(pb.LoadRequest(model=body.get("model", ""),
                                                      parallel=int(body.get("parallel") or 0)),
                                       timeout=300)
        except grpc.aio.AioRpcError as e:
            return grpc_err(e)
        return web.json_response({"model": r.model, "took_ms": round(r.took_ms)})

    async def unload(self, request):
        n = self._node(request.match_info["node"])
        if n is None:
            return err(404, "unknown node")
        body = await request.json()
        try:
            r = await n.stub.UnloadModel(pb.UnloadRequest(model=body.get("model", "")), timeout=300)
        except grpc.aio.AioRpcError as e:
            return grpc_err(e)
        return web.json_response({"model": r.model, "took_ms": round(r.took_ms)})

    async def get_settings(self, request):
        return web.json_response(json.loads(SETTINGS.read_text()))

    async def put_settings(self, request):
        """Validated merge into config/settings.json. Placement changes apply
        live; the sweet-spot threshold applies to the next rescore/profile."""
        body = await request.json()
        cur = json.loads(SETTINGS.read_text())
        ss = body.get("sweet_spot", {})
        if "min_per_req_frac" in ss:
            v = float(ss["min_per_req_frac"])
            if not 0.1 <= v <= 1.0:
                return err(400, "min_per_req_frac must be between 0.1 and 1.0")
            cur["sweet_spot"]["min_per_req_frac"] = v
        if "headroom_mib" in ss:
            cur["sweet_spot"]["headroom_mib"] = int(ss["headroom_mib"])
        pl = body.get("placement", {})
        for k, v in pl.items():
            if k == "enabled":
                continue
            if k not in PlacementConfig.__dataclass_fields__ or float(v) < 0:
                return err(400, f"bad placement setting {k!r}")
            # keep the type already in the file (3.0 stays 3.0, 512 stays 512)
            cur["placement"][k] = type(cur["placement"].get(k, 0.0))(float(v))
        SETTINGS.write_text(json.dumps(cur, indent=2) + "\n")
        if self.controller:
            self.controller.cfg = PlacementConfig.from_settings(cur["placement"])
            if "enabled" in pl:
                self.controller.enabled = bool(pl["enabled"])
                self.controller._event(phase="enabled" if self.controller.enabled else "disabled")
        return web.json_response(cur)

    async def profiles(self, request):
        out = []
        for f in sorted(PROFILES.glob("*.json")):
            d = json.loads(f.read_text())
            out.append({"name": f.stem, "accelerator": d.get("accelerator"),
                        "profiled_at": d.get("profiled_at"), "rescored_at": d.get("rescored_at"),
                        "models": {m: {"parallel": v["parallel"], "rule": v.get("rule"),
                                       "sweep": v["sweep"]} for m, v in d["models"].items()}})
        return web.json_response(out)

    async def rescore(self, request):
        """Instant re-sync: re-apply the rule (current threshold) to saved sweeps.
        {"save": false} previews; {"save": true} writes the profile. Applying a
        new slot count to a running model is a separate unload+load."""
        f = PROFILES / f"{request.match_info['name']}.json"
        if not f.exists():
            return err(404, "no such profile")
        body = await request.json() if request.can_read_body else {}
        prof = json.loads(f.read_text())
        ss = json.loads(SETTINGS.read_text())["sweet_spot"]
        frac = float(body.get("min_per_req_frac", ss["min_per_req_frac"]))

        class A:  # the argument object pick() expects
            min_per_req_frac = frac
            max_ttft_ms = ss.get("max_ttft_ms")
            headroom_mib = ss["headroom_mib"]

        mod = _profile_module()
        changes = {}
        for name, res in prof["models"].items():
            old = res["parallel"]
            new = mod.pick(json.loads(json.dumps(res)), A, prof["vram_total_mib"])
            changes[name] = {"old": old, "new": new["parallel"], "sweep": new["sweep"]}
            if body.get("save"):
                prof["models"][name] = new
        if body.get("save"):
            prof["rescored_at"] = time.strftime("%Y-%m-%d %H:%M")
            f.write_text(json.dumps(prof, indent=1))
        return web.json_response({"profile": f.stem, "min_per_req_frac": frac,
                                  "saved": bool(body.get("save")), "models": changes})

    async def reprofile(self, request):
        """Full re-sync: run the sweep on the machine itself (slow, minutes;
        stops that machine's worker while it runs)."""
        name = request.match_info["name"]
        body = await request.json() if request.can_read_body else {}
        models = body.get("models") or list(
            json.loads((PROFILES / f"{name}.json").read_text())["models"]) \
            if (PROFILES / f"{name}.json").exists() else body.get("models")
        if not models:
            return err(400, "models required")
        cmd = [sys.executable, str(ROOT / "scripts/cluster.py"), "profile", name, *models]
        return web.json_response(await self._start_job("reprofile", cmd))

    async def _start_job(self, kind: str, cmd: list[str], **extra) -> dict:
        jid = uuid.uuid4().hex[:8]
        job = {"id": jid, "kind": kind, "cmd": cmd, "status": "running", "log": "",
               "started": time.time(), **extra}
        self.jobs[jid] = job
        p = await asyncio.create_subprocess_exec(*cmd, cwd=ROOT, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
        self.procs[jid] = p

        async def run():
            async for line in p.stdout:
                job["log"] = (job["log"] + line.decode(errors="replace"))[-20000:]
            rc = await p.wait()
            job["status"] = "stopped" if job.get("stop") else "done" if rc == 0 else "failed"
            job["ended"] = time.time()
            self.procs.pop(jid, None)
            if kind == "loadtest" and rc == 0:  # loadgen's last line is its JSON summary
                try:
                    job["summary"] = json.loads(job["log"].strip().splitlines()[-1])
                except (ValueError, IndexError):
                    pass

        asyncio.create_task(run())
        return job

    async def stop_job(self, request):
        jid = request.match_info["id"]
        p = self.procs.get(jid)
        if p is None:
            return err(404, "no running job with that id")
        self.jobs[jid]["stop"] = True
        p.terminate()
        return web.json_response({"id": jid, "status": "stopping"})

    async def loadtest_info(self, request):
        running = [j for j in self.jobs.values() if j["kind"] == "loadtest" and j["status"] == "running"]
        return web.json_response({
            "workloads": sorted(p.name for p in (ROOT / "bench/workloads").glob("*.jsonl")),
            "running": running[0] if running else None,
            "history": sorted((j for j in self.jobs.values() if j["kind"] == "loadtest"),
                              key=lambda j: -j["started"])[:10]})

    async def loadtest(self, request):
        """Real traffic through the router with bench/loadgen.py (the same tool
        the reported benchmarks use), so the dashboard shows real behaviour.
        One at a time; raw output kept in results/adhoc/ (not reported results)."""
        if any(j["kind"] == "loadtest" and j["status"] == "running" for j in self.jobs.values()):
            return err(409, "a load test is already running")
        b = await request.json()
        model = b.get("model")
        if model not in self.svc.model_index():
            return err(400, "pick a model that is running")
        workload = ROOT / "bench/workloads" / Path(b.get("workload", "mixed.jsonl")).name
        if not workload.exists():
            return err(400, "unknown workload")
        out = ROOT / "results/adhoc" / f"{time.strftime('%Y%m%d-%H%M%S')}-{model}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, str(ROOT / "bench/loadgen.py"), "--service", "router",
               "--target", f"127.0.0.1:{self.grpc_port}", "--model", model,
               "--workload", str(workload), "--seed", str(int(b.get("seed", 0))), "--out", str(out)]
        kind = self.svc.model_index()[model]["kind"]
        if kind == "embedding":
            cmd += ["--embed", str(max(1, int(b.get("batch", 8))))]
        if b.get("mode") == "open":
            cmd += ["--mode", "open", "--rate", str(float(b.get("rate", 2))),
                    "--duration", str(float(b.get("duration", 30)))]
        else:
            cmd += ["--mode", "closed", "--users", str(int(b.get("users", 8))),
                    "--requests", str(int(b.get("requests", 80)))]
        if b.get("think"):
            cmd.append("--think")
        if b.get("max_tokens"):
            cmd += ["--max-tokens", str(int(b["max_tokens"]))]
        return web.json_response(await self._start_job("loadtest", cmd, params=b, out=str(out)))

    async def job(self, request):
        j = self.jobs.get(request.match_info["id"])
        return web.json_response(j) if j else err(404, "no such job")


def _metrics(m) -> dict:
    if m is None:
        return {}
    return {"node": m.node_id, "queue_wait_ms": round(m.queue_wait_ms, 1),
            "worker_ttft_ms": round(m.worker_ttft_ms, 1), "worker_ttfa_ms": round(m.worker_ttfa_ms, 1),
            "routing_ms": round(m.routing_ms, 3), "output_tokens": m.output_tokens,
            "prompt_tokens": m.prompt_tokens, "cached_tokens": m.cached_tokens,
            "prefill_ms": round(m.prefill_ms, 1)}


def _count(rows: list[dict], key: str) -> dict:
    out: dict = {}
    for r in rows:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


async def start_http(api: HttpApi, host: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(api.app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("http on http://%s:%d  (dashboard /, OpenAI API /v1)", host, port)
    return runner
