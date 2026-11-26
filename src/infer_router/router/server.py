"""Router: the single gRPC entry point for clients.

Per request:
  1. classify   prompt -> tier (unless the client pinned one)        [microseconds]
  2. filter     nodes that serve (task, tier), with tier fallback    [microseconds]
  3. choose     node via policy, reading cached telemetry only       [microseconds]
  4. proxy      stream the worker's tokens straight back to the client

Steps 1-3 are timed as `routing_ms` and returned in the final chunk's
metrics, so every request carries proof of the routing overhead.

If a worker fails *before* sending any token, we retry once on another node.
After the first token we can't retry transparently (the client already has
partial output), so we surface the error.

Run:  uv run infer-router --port 50050 --policy smart \
          --worker localhost:50051 --worker 100.x.y.z:50051 ...
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import time

import grpc

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as pb_grpc
from infer_router.router.classifier import classify
from infer_router.router.policy import POLICIES, NodeView, Policy, candidates
from infer_router.router.telemetry import NodeTracker

log = logging.getLogger("router")

RETRYABLE = {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.FAILED_PRECONDITION}


class RouterService(pb_grpc.RouterServicer):
    def __init__(self, tracker: NodeTracker, policy: Policy, log_decisions: bool = False) -> None:
        self.tracker = tracker
        self.policy = policy
        self.log_decisions = log_decisions

    def decide(self, request: pb.GenerateRequest, exclude: set[str]):
        """Pure in-memory decision. Returns (node_state, model, task, tier, reasons)."""
        task = request.task or pb.TASK_CHAT
        reasons: tuple[str, ...] = ()
        if task == pb.TASK_CHAT:
            if request.tier:
                tier = request.tier
                reasons = ("client-pinned",)
            else:
                c = classify(request.prompt, request.max_tokens or 256)
                tier, reasons = c.tier, (f"score={c.score}", *c.reasons)
        else:
            tier = pb.TIER_UNSPECIFIED

        healthy = [n for n in self.tracker.healthy() if n.addr not in exclude]
        views = [NodeView(n.addr, n.status, n.inflight) for n in healthy]
        used_tier, cands = candidates(views, task, tier)
        if not cands:
            return None, None, task, tier, reasons
        view, slot = self.policy.choose(cands, request.max_tokens or 256)
        return self.tracker.nodes[view.key], slot.model, task, used_tier, reasons

    async def Generate(self, request, context):
        exclude: set[str] = set()
        for attempt in range(2):
            t0 = time.perf_counter()
            node, model, task, tier, reasons = self.decide(request, exclude)
            routing_ms = (time.perf_counter() - t0) * 1000

            if node is None:
                await context.abort(
                    grpc.StatusCode.UNAVAILABLE,
                    f"no healthy node serves {pb.Task.Name(task)}/{pb.Tier.Name(tier)}",
                )
            if self.log_decisions:
                log.info("%s -> %s [%s %s] %.3fms %s", request.request_id or "-", node.node_id,
                         model, pb.Tier.Name(tier), routing_ms, " ".join(reasons))

            fwd = pb.GenerateRequest()
            fwd.CopyFrom(request)
            fwd.task, fwd.tier = task, tier

            node.inflight[model] = node.inflight.get(model, 0) + 1
            sent_any = False
            try:
                async for chunk in node.stub.Generate(fwd):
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
                node.inflight[model] -= 1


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
    log.info("router on %s | policy=%s | workers=%s", addr, policy.name, args.worker)
    try:
        await server.wait_for_termination()
    finally:
        await tracker.stop()


def main() -> None:
    p = argparse.ArgumentParser(description="Latency-aware inference router")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=50050)
    p.add_argument("--worker", action="append", required=True, help="host:port (repeatable)")
    p.add_argument("--policy", choices=sorted(POLICIES), default="smart")
    p.add_argument("--telemetry-ms", type=int, default=100)
    p.add_argument("--log-decisions", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()
