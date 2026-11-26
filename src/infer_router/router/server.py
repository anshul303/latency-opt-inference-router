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
import logging
import time
from pathlib import Path

import grpc

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as pb_grpc
from infer_router.router.placement import Config as PlacementConfig, PlacementController
from infer_router.router.policy import POLICIES, NodeView, Policy, candidates
from infer_router.router.telemetry import NodeState, NodeTracker

log = logging.getLogger("router")

RETRYABLE = {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.NOT_FOUND}


def approx_tokens(texts) -> int:
    return max(1, sum(len(t) for t in texts) // 4)  # ~4 chars/token for English


class RouterService(pb_grpc.RouterServicer):
    def __init__(self, tracker: NodeTracker, policy: Policy, log_decisions: bool = False) -> None:
        self.tracker = tracker
        self.policy = policy
        self.log_decisions = log_decisions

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
    def decide(self, model: str, work_tokens: int, exclude: set[str]):
        """Pure in-memory decision -> (node or None, slot or None)."""
        healthy = [n for n in self.tracker.healthy() if n.addr not in exclude]
        views = [NodeView(n.addr, n.status, n.inflight) for n in healthy]
        cands = candidates(views, model)
        if not cands:
            return None, None
        view, slot = self.policy.choose(cands, work_tokens)
        return self.tracker.nodes[view.key], slot

    async def _no_replica(self, model: str, kind: str, context) -> None:
        info = self.model_index().get(model)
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
        if not request.model:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "model is required")
        if err := self._check_kind(request.model, "chat"):
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, err)
        info = self.model_index().get(request.model)
        if request.images and info and "vision" not in info["caps"]:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                f"{request.model!r} has no vision capability")

        exclude: set[str] = set()
        for attempt in range(2):
            t0 = time.perf_counter()
            node, slot = self.decide(request.model, request.max_tokens or 256, exclude)
            routing_ms = (time.perf_counter() - t0) * 1000
            if node is None:
                await self._no_replica(request.model, "chat", context)
            self._log(request.request_id, node, request.model, routing_ms)

            node.inflight[request.model] = node.inflight.get(request.model, 0) + 1
            sent_any = False
            try:
                async for chunk in node.stub.Generate(request):
                    if chunk.done:
                        chunk.metrics.routing_ms = routing_ms
                    sent_any = True
                    yield chunk
                return
            except grpc.aio.AioRpcError as e:
                if sent_any or e.code() not in RETRYABLE or attempt == 1:
                    await context.abort(e.code(), f"{node.node_id}: {e.details()}")
                log.warning("retrying %s: %s failed with %s", request.request_id, node.node_id,
                            e.code().name)
                self.tracker.mark_failed(node)
                exclude.add(node.addr)
            finally:
                node.inflight[request.model] -= 1

    async def Embed(self, request, context):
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
                await self._no_replica(request.model, "embedding", context)
            self._log(request.request_id, node, request.model, routing_ms)

            node.inflight[request.model] = node.inflight.get(request.model, 0) + 1
            try:
                resp = await node.stub.Embed(request)
                resp.metrics.routing_ms = routing_ms
                return resp
            except grpc.aio.AioRpcError as e:
                if e.code() not in RETRYABLE or attempt == 1:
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
    if args.placement:
        settings = json.loads((Path(__file__).resolve().parents[3] / "config/settings.json").read_text())
        overrides = {k: float(v) for k, v in (kv.split("=", 1) for kv in args.placement_set)}
        controller = PlacementController(tracker, PlacementConfig.from_settings(
                                             {**settings["placement"], **overrides}),
                                         event_log=args.placement_log)
        controller.start()
    log.info("router on %s | policy=%s | placement=%s | workers=%s", addr, policy.name,
             "on" if controller else "off", args.worker)
    try:
        await server.wait_for_termination()
    finally:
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
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()
