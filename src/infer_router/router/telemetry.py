"""Live view of every worker, fed by server-streaming WatchStatus.

Why push (server-streaming) instead of polling GetStatus on each request?
  * The routing decision must not do network I/O -- that's how we keep its
    cost in microseconds instead of milliseconds. So telemetry is gathered
    *in the background* and the decision just reads the latest snapshot.
  * One long-lived stream per worker costs less than repeated unary polls,
    and a broken stream tells us immediately that a node is gone.

Staleness: telemetry is always slightly old (up to interval_ms). The router
compensates by also counting its *own* in-flight requests per node, which
are exact and instant (see policy.NodeView.load).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import grpc

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as pb_grpc

log = logging.getLogger("telemetry")


@dataclass
class NodeState:
    addr: str
    channel: grpc.aio.Channel
    stub: pb_grpc.WorkerStub
    status: pb.NodeStatus | None = None
    last_seen: float = 0.0          # time.monotonic() of last snapshot
    inflight: dict[str, int] = field(default_factory=dict)  # per model, sent by us, unfinished
    failures: int = 0
    task: asyncio.Task | None = field(default=None, repr=False)

    @property
    def node_id(self) -> str:
        return self.status.node_id if self.status else self.addr


class NodeTracker:
    def __init__(self, addrs: list[str], interval_ms: int = 100, stale_s: float = 1.0) -> None:
        self.interval_ms = interval_ms
        self.stale_s = stale_s
        self.nodes: dict[str, NodeState] = {}
        for a in addrs:
            ch = grpc.aio.insecure_channel(a)
            self.nodes[a] = NodeState(a, ch, pb_grpc.WorkerStub(ch))

    async def start(self) -> None:
        for n in self.nodes.values():
            n.task = asyncio.create_task(self._watch(n))

    async def stop(self) -> None:
        for n in self.nodes.values():
            if n.task:
                n.task.cancel()
            await n.channel.close()

    async def _watch(self, n: NodeState) -> None:
        backoff = 0.25
        while True:
            try:
                async for st in n.stub.WatchStatus(pb.StatusRequest(interval_ms=self.interval_ms)):
                    if n.status is None:
                        log.info("node up: %s (%s) %s", st.node_id, n.addr, st.accelerator)
                    n.status = st
                    n.last_seen = time.monotonic()
                    backoff = 0.25
            except asyncio.CancelledError:
                raise
            except grpc.aio.AioRpcError as e:
                if n.status is not None:
                    log.warning("node down: %s (%s): %s", n.node_id, n.addr, e.code().name)
                n.status = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 5.0)  # exponential backoff on reconnect

    def mark_failed(self, n: NodeState) -> None:
        """Called by the proxy when a request to n fails: drop it until telemetry resumes."""
        n.failures += 1
        n.status = None

    def healthy(self) -> list[NodeState]:
        now = time.monotonic()
        return [n for n in self.nodes.values()
                if n.status is not None and now - n.last_seen < self.stale_s]
