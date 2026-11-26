"""Router: the single gRPC entry point for clients.

The client picks the model (ListModels shows what exists, like GET /v1/models).
Per request the router:
  1. finds ready replicas of that model, from cached telemetry      [microseconds]
  2. picks one with the policy                                       [microseconds]
  3. proxies: streams tokens (Generate) or returns vectors (Embed)

Steps 1-2 are timed as `routing_ms` and returned in the response metrics, so
every request carries proof of the routing overhead.

Errors are explicit, never silent substitutions:
  NOT_FOUND         no node has ever reported this model
  UNAVAILABLE       the model exists but no replica is ready right now
  INVALID_ARGUMENT  wrong kind (embedding model for chat, images to a non-vision model)

If a replica fails *before* sending anything, we retry once on another one.
After the first token we can't retry transparently (the client already has
partial output), so the error is surfaced.

Run:  uv run infer-router --port 50050 --policy smart \
          --worker localhost:50051 --worker 100.x.y.z:50051 ...
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import deque
import logging
import time
from pathlib import Path

import grpc

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as pb_grpc
from infer_router.router.placement import Config as PlacementConfig, PlacementController
from infer_router.router.policy import POLICIES, NodeView, Policy, Req, candidates
from infer_router.router.prefix import CHARS_PER_TOKEN, PrefixIndex, block_hashes, serialize
from infer_router.router.telemetry import NodeState, NodeTracker

log = logging.getLogger("router")

RETRYABLE = {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.NOT_FOUND}
# What we believe a replica's prompt cache holds, as a multiple of its KV pool
# (pool + llama.cpp's host-RAM cache). A guess; predicted-vs-actual is logged.
CACHE_CAPACITY_X_POOL = 2


def approx_tokens(texts) -> int:
    return max(1, sum(len(t) for t in texts) // 4)  # ~4 chars/token for English


class RouterService(pb_grpc.RouterServicer):
    def __init__(self, tracker: NodeTracker, policy: Policy, log_decisions: bool = False) -> None:
        self.tracker = tracker
        self.policy = policy
        self.log_decisions = log_decisions
        # Every finished request, measured at the router (what a client sees,
        # minus the client's own network hop). Feeds the dashboard's traffic view.
        self.recent: deque[dict] = deque(maxlen=20_000)
        self.prefixes = PrefixIndex()
        self._epoch: dict[tuple[str, str], float] = {}   # (node, model) -> when it became ready

    def _record(self, kind: str, model: str, t_arrival: float, node: NodeState | None,
                ok: bool, ttft_ms: float | None = None, routing_ms: float = 0.0,
                m: pb.RequestMetrics | None = None, error: str = "", **extra) -> None:
        self.recent.append({
            "t": time.time(), "kind": kind, "model": model, "ok": ok,
            "node": node.node_id if node else None,
            "ttft_ms": ttft_ms, "total_ms": (time.perf_counter() - t_arrival) * 1000,
            "routing_ms": routing_ms, "queue_ms": m.queue_wait_ms if m else None,
            "ttfa_ms": m.worker_ttfa_ms if m else None,
            "tokens": m.output_tokens if m else None,
            "prompt_tokens": m.prompt_tokens if m else None,
            "cached_tokens": m.cached_tokens if m else None, "error": error, **extra})

    # ------------------------------------------------------------------ catalog
    def model_index(self) -> dict[str, dict]:
        """Aggregate per-model info across healthy nodes (any state)."""
        out: dict[str, dict] = {}
        for n in self.tracker.healthy():
            for s in n.status.models:
                m = out.setdefault(s.model, {"kind": s.kind, "caps": list(s.capabilities),
                                             "replicas": 0, "nodes": [], "slots": 0,
                                             "active": 0, "queued": 0})
                if s.state == "ready":
                    m["replicas"] += 1
                    m["nodes"].append(n.node_id)
                    m["slots"] += s.parallel
                    m["active"] += s.active
                    m["queued"] += s.queued
        return out

    async def ListModels(self, request, context):
        return pb.ModelList(models=[
            pb.ModelInfo(id=k, kind=v["kind"], capabilities=v["caps"], replicas=v["replicas"],
                         nodes=sorted(v["nodes"]), total_slots=v["slots"],
                         active=v["active"], queued=v["queued"])
            for k, v in sorted(self.model_index().items())])

    # ----------------------------------------------------------------- decision
    def decide(self, model: str, req: Req | int, exclude: set[str],
               hashes: list[bytes] | None = None):
        """Pure in-memory decision -> (node or None, slot or None)."""
        req = req if isinstance(req, Req) else Req(work_tokens=req)
        healthy = [n for n in self.tracker.healthy() if n.addr not in exclude]
        views = [NodeView(n.addr, n.status, n.inflight) for n in healthy]
        cands = candidates(views, model, self._filter_need(req))
        if not cands:
            return None, None
        if hashes:
            for v, slot in cands:
                self._check_epoch(v.key, slot)
                req.cached[v.key] = self.prefixes.expected_cached_tokens(v.key, model, hashes)
        view, slot = self.policy.choose(cands, req)
        return self.tracker.nodes[view.key], slot

    @staticmethod
    def _filter_need(req: Req) -> int:
        """Context needed, for filtering replicas by their per-request limit.
        Our token count is a chars/4 guess, so be lenient (x0.75): the worker
        counts exactly and rejects what truly doesn't fit."""
        return int(req.prompt_tokens * 0.75) + req.work_tokens

    def _check_epoch(self, key: str, slot) -> None:
        """A replica that was reloaded has an empty cache: forget what we knew."""
        ready_at = time.time() - slot.age_s
        prev = self._epoch.get((key, slot.model))
        if prev is not None and abs(ready_at - prev) > 5:
            self.prefixes.forget(key, slot.model)
        self._epoch[(key, slot.model)] = ready_at

    async def _no_replica(self, model: str, kind: str, context, t_arrival: float,
                          need: int = 0) -> None:
        info = self.model_index().get(model)
        views = [NodeView(n.addr, n.status, n.inflight) for n in self.tracker.healthy()]
        if info and need and info["replicas"] and not candidates(views, model, need):
            self._record(kind, model, t_arrival, None, False, error="INVALID_ARGUMENT")
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                f"request needs ~{need} tokens of context; no replica of "
                                f"{model!r} allows that much")
        self._record(kind, model, t_arrival, None, False,
                     error="NOT_FOUND" if info is None else "UNAVAILABLE")
        if info is None:
            await context.abort(grpc.StatusCode.NOT_FOUND,
                                f"unknown model {model!r}; see ListModels")
        if info["kind"] != kind:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                f"{model!r} is a {info['kind']} model, not {kind}")
        await context.abort(grpc.StatusCode.UNAVAILABLE, f"no ready replica of {model!r}")

    def _check_kind(self, model: str, kind: str) -> str | None:
        info = self.model_index().get(model)
        if info and info["kind"] != kind:
            return f"{model!r} is a {info['kind']} model, not {kind}"
        return None

    def _log(self, rid: str, node: NodeState, model: str, routing_ms: float) -> None:
        if self.log_decisions:
            log.info("%s -> %s [%s] %.3fms", rid or "-", node.node_id, model, routing_ms)

    # --------------------------------------------------------------- generation
    async def Generate(self, request, context):
        t_arrival = time.perf_counter()
        if not request.model:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "model is required")
        if err := self._check_kind(request.model, "chat"):
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, err)
        info = self.model_index().get(request.model)
        if request.images and info and "vision" not in info["caps"]:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                f"{request.model!r} has no vision capability")

        exclude: set[str] = set()
        t_hash = time.perf_counter()
        text = serialize(request.prompt, request.messages, request.images)
        hashes = block_hashes(text)
        hash_ms = (time.perf_counter() - t_hash) * 1000
        for attempt in range(2):
            t0 = time.perf_counter()
            req = Req(work_tokens=request.max_tokens or 256,
                      prompt_tokens=int(len(text) / CHARS_PER_TOKEN))
            node, slot = self.decide(request.model, req, exclude, hashes)
            routing_ms = (time.perf_counter() - t0) * 1000 + hash_ms   # hashing is part of it
            if node is None:
                await self._no_replica(request.model, "chat", context, t_arrival,
                                       self._filter_need(req))
            self._log(request.request_id, node, request.model, routing_ms)
            predicted = req.cached.get(node.addr, 0)
            # The replica will hold this prefix after prefill (whether or not it succeeds
            # in full, the shared part is there).
            self.prefixes.record(node.addr, request.model, hashes,
                                 CACHE_CAPACITY_X_POOL * (slot.ctx_pool or 32768))

            node.inflight[request.model] = node.inflight.get(request.model, 0) + 1
            sent_any = False
            ttft_ms = None
            try:
                async for chunk in node.stub.Generate(request):
                    if ttft_ms is None and (chunk.text or chunk.reasoning):
                        ttft_ms = (time.perf_counter() - t_arrival) * 1000
                    if chunk.done:
                        chunk.metrics.routing_ms = routing_ms
                        self._record("chat", request.model, t_arrival, node, True, ttft_ms,
                                     routing_ms, chunk.metrics, retried=attempt > 0,
                                     predicted_cached=predicted)
                    sent_any = True
                    yield chunk
                return
            except grpc.aio.AioRpcError as e:
                if sent_any or e.code() not in RETRYABLE or attempt == 1:
                    self._record("chat", request.model, t_arrival, node, False, ttft_ms,
                                 routing_ms, error=e.code().name)
                    await context.abort(e.code(), f"{node.node_id}: {e.details()}")
                log.warning("retrying %s: %s failed with %s", request.request_id, node.node_id,
                            e.code().name)
                self.tracker.mark_failed(node)
                exclude.add(node.addr)
            finally:
                node.inflight[request.model] -= 1

    async def Embed(self, request, context):
        t_arrival = time.perf_counter()
        if not request.model:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "model is required")
        if err := self._check_kind(request.model, "embedding"):
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, err)
        work = approx_tokens(request.inputs)
        exclude: set[str] = set()
        for attempt in range(2):
            t0 = time.perf_counter()
            node, slot = self.decide(request.model, work, exclude)
            routing_ms = (time.perf_counter() - t0) * 1000
            if node is None:
                await self._no_replica(request.model, "embedding", context, t_arrival)
            self._log(request.request_id, node, request.model, routing_ms)

            node.inflight[request.model] = node.inflight.get(request.model, 0) + 1
            try:
                resp = await node.stub.Embed(request)
                resp.metrics.routing_ms = routing_ms
                total = (time.perf_counter() - t_arrival) * 1000
                self._record("embedding", request.model, t_arrival, node, True, total,
                             routing_ms, resp.metrics, inputs=len(request.inputs))
                return resp
            except grpc.aio.AioRpcError as e:
                if e.code() not in RETRYABLE or attempt == 1:
                    self._record("embedding", request.model, t_arrival, node, False,
                                 routing_ms=routing_ms, error=e.code().name)
                    await context.abort(e.code(), f"{node.node_id}: {e.details()}")
                self.tracker.mark_failed(node)
                exclude.add(node.addr)
            finally:
                node.inflight[request.model] -= 1


async def serve(args: argparse.Namespace) -> None:
    tracker = NodeTracker(args.worker, interval_ms=args.telemetry_ms)
    await tracker.start()
    policy = POLICIES[args.policy]()
    svc = RouterService(tracker, policy, log_decisions=args.log_decisions)

    server = grpc.aio.server()
    pb_grpc.add_RouterServicer_to_server(svc, server)
    addr = f"{args.host}:{args.port}"
    server.add_insecure_port(addr)
    await server.start()
    controller = None
    # With the dashboard on, the controller always exists (so it can be
    # switched on from the UI) but only acts if --placement was given or the
    # UI enables it. Without the dashboard, no --placement = no controller.
    if args.placement or args.http_port:
        settings = json.loads((Path(__file__).resolve().parents[3] / "config/settings.json").read_text())
        overrides = {k: float(v) for k, v in (kv.split("=", 1) for kv in args.placement_set)}
        controller = PlacementController(tracker, PlacementConfig.from_settings(
                                             {**settings["placement"], **overrides}),
                                         event_log=args.placement_log)
        controller.enabled = args.placement
        controller.start()
    http = None
    if args.http_port:
        from infer_router.router.http_api import HttpApi, start_http  # aiohttp only if used
        http = await start_http(HttpApi(svc, tracker, controller, args.port, policy.name),
                                args.http_host, args.http_port)
    log.info("router on %s | policy=%s | placement=%s | workers=%s", addr, policy.name,
             "on" if args.placement else "off", args.worker)
    try:
        await server.wait_for_termination()
    finally:
        if http:
            await http.cleanup()
        if controller:
            await controller.stop()
        await tracker.stop()


def main() -> None:
    p = argparse.ArgumentParser(description="Latency-aware inference router")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=50050)
    p.add_argument("--worker", action="append", required=True, help="host:port (repeatable)")
    p.add_argument("--policy", choices=sorted(POLICIES), default="smart")
    p.add_argument("--telemetry-ms", type=int, default=100)
    p.add_argument("--log-decisions", action="store_true")
    p.add_argument("--placement", action="store_true",
                   help="dynamic placement: add/replace replicas as demand shifts")
    p.add_argument("--placement-log", help="append placement events as JSON lines")
    p.add_argument("--placement-set", action="append", default=[], metavar="KEY=VALUE",
                   help="override a config/settings.json placement value (repeatable)")
    p.add_argument("--http-port", type=int, default=0,
                   help="serve the dashboard + OpenAI-compatible API on this port (0 = off)")
    p.add_argument("--http-host", default="127.0.0.1",
                   help="the HTTP API can load/unload models and has no auth: keep it private")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()
