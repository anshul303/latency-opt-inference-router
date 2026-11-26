"""Worker node: a gRPC server that runs one llama-server per model on this machine.

Responsibilities
  1. Start/stop a llama-server process per configured model, each with its
     tuned number of batch slots (from this machine's profile -- see
     bench/profile_node.py).
  2. Serve Generate: route to that model's runner, wait for a batch slot,
     stream tokens back as they are produced.
  3. Publish live telemetry per model (slots, active, queued, tok/s, state,
     exact VRAM footprint) and per node (total/used VRAM).

Run:
  uv run infer-worker --node-id gpu-4070 \
      --model chat.small=qwen3-1.7b --model vision=qwen3-vl-2b \
      --profile config/profiles/gpu-4070.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import time
from pathlib import Path

import grpc

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as pb_grpc
from infer_router.worker.gpu_probe import GpuProbe, detect_probe
from infer_router.worker.llama_backend import DEFAULT_LLAMA_SERVER, LlamaRunner, ModelSpec

log = logging.getLogger("worker")

TIER_BY_NAME = {"small": pb.TIER_SMALL, "medium": pb.TIER_MEDIUM, "large": pb.TIER_LARGE}
TASK_BY_NAME = {"chat": pb.TASK_CHAT, "vision": pb.TASK_VISION}

# (task, tier). Non-chat tasks use TIER_UNSPECIFIED.
ModelKey = tuple[int, int]


def normalize(task: int, tier: int) -> ModelKey:
    task = task or pb.TASK_CHAT
    return (task, tier if task == pb.TASK_CHAT else pb.TIER_UNSPECIFIED)


class WorkerService(pb_grpc.WorkerServicer):
    def __init__(self, node_id: str, runners: dict[ModelKey, LlamaRunner],
                 probe: GpuProbe) -> None:
        self.node_id = node_id
        self.runners = runners
        self.probe = probe
        self._mem = probe.sample([])
        self._proc_vram: dict[int, int] = {}

    # ---------------------------------------------------------------- telemetry
    async def sampler_loop(self, interval_s: float = 0.1) -> None:
        """Refresh hardware readings in the background so status RPCs are O(1)."""
        while True:
            pids = [r.pid for r in self.runners.values() if r.pid]
            self._mem = self.probe.sample(pids)
            self._proc_vram = self.probe.process_vram(pids)
            await asyncio.sleep(interval_s)

    def snapshot(self) -> pb.NodeStatus:
        slots = []
        for (task, tier), r in sorted(self.runners.items()):
            slots.append(pb.ModelSlot(
                task=task, tier=tier, model=r.spec.name, parallel=r.spec.parallel,
                active=r.active, queued=r.queued, tokens_per_sec=r.ewma_tps,
                state=r.state, vram_bytes=self._proc_vram.get(r.pid or -1, 0)))
        return pb.NodeStatus(
            node_id=self.node_id,
            accelerator=self._mem.accelerator,
            vram_total_bytes=self._mem.total_bytes,
            vram_used_bytes=self._mem.used_bytes,
            active_requests=sum(s.active for s in slots),
            queued_requests=sum(s.queued for s in slots),
            max_concurrency=sum(s.parallel for s in slots),
            models=slots,
            models_loaded=[s.model for s in slots if s.state == "ready"],
            ewma_tokens_per_sec=max((s.tokens_per_sec for s in slots), default=0.0),
            timestamp_ms=int(time.time() * 1000),
        )

    async def GetStatus(self, request, context):
        return self.snapshot()

    async def WatchStatus(self, request, context):
        interval = max(request.interval_ms, 20) / 1000
        while True:
            yield self.snapshot()
            await asyncio.sleep(interval)

    # --------------------------------------------------------------- generation
    async def Generate(self, request, context):
        t_arrival = time.perf_counter()
        key = normalize(request.task, request.tier)
        runner = self.runners.get(key)
        if runner is None or runner.state != "ready":
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                f"{self.node_id} does not serve {pb.Task.Name(key[0])}/{pb.Tier.Name(key[1])}"
                + (f" (state={runner.state})" if runner else ""))

        # Wait for a batch slot. Cancellation while queued is safe: acquire()
        # decrements the queue counter in its own finally.
        await runner.acquire()
        t_slot = time.perf_counter()
        ttft_ms = None
        tokens = 0
        try:
            async for part in runner.generate(request.prompt, request.max_tokens or 256,
                                              images=list(request.images)):
                if "text" in part:
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - t_arrival) * 1000
                    yield pb.GenerateChunk(text=part["text"])
                else:
                    tokens = part["tokens"]
        finally:
            runner.release()

        yield pb.GenerateChunk(done=True, metrics=pb.RequestMetrics(
            node_id=self.node_id, model=runner.spec.name, tier=key[1], task=key[0],
            queue_wait_ms=(t_slot - t_arrival) * 1000,
            worker_ttft_ms=ttft_ms or 0.0,
            worker_total_ms=(time.perf_counter() - t_arrival) * 1000,
            output_tokens=tokens))


def parse_models(specs: list[str]) -> dict[ModelKey, tuple[str, int | None]]:
    """Parse 'chat.small=qwen3-1.7b', 'chat.small=qwen3-1.7b@4' (4 batch slots) or
    'vision=qwen3-vl-2b' -> {key: (catalog name, parallel or None)}."""
    models = {}
    for spec in specs:
        key, _, name = spec.partition("=")
        name, _, par = name.partition("@")
        task_name, _, tier_name = key.partition(".")
        task = TASK_BY_NAME.get(task_name)
        tier = TIER_BY_NAME.get(tier_name, pb.TIER_UNSPECIFIED)
        if not name or task is None or (task == pb.TASK_CHAT and tier_name not in TIER_BY_NAME):
            raise SystemExit(f"bad --model {spec!r}; expected chat.small|chat.medium|"
                             "chat.large=<catalog model> or vision=<catalog model>")
        models[normalize(task, tier)] = (name, int(par) if par else None)
    return models


def load_profile(path: str | None) -> dict:
    """Per-machine sweet spots written by bench/profile_node.py."""
    if not path:
        return {}
    return json.loads(Path(path).read_text()).get("models", {})


async def serve(args: argparse.Namespace) -> None:
    models = parse_models(args.model)
    profile = load_profile(args.profile)
    runners: dict[ModelKey, LlamaRunner] = {}
    for key, (name, par) in models.items():
        prof = profile.get(name, {})
        # precedence: name@N  >  --parallel  >  profile sweet spot  >  2
        parallel = par or args.parallel or prof.get("parallel") or 2
        ctx = args.ctx_per_slot or prof.get("ctx_per_slot") or 4096
        src = ("@" if par else "flag" if args.parallel else
               "profile" if "parallel" in prof else "default")
        log.info("%s: parallel=%d (%s), ctx/slot=%d", name, parallel, src, ctx)
        runners[key] = LlamaRunner(ModelSpec.from_catalog(name, parallel, ctx),
                                   Path(args.llama_server))

    probe = detect_probe()
    svc = WorkerService(args.node_id, runners, probe)
    try:
        # Start sequentially: loading two models at once fights over VRAM/disk.
        for r in runners.values():
            await r.start()

        server = grpc.aio.server()
        pb_grpc.add_WorkerServicer_to_server(svc, server)
        addr = f"{args.host}:{args.port}"
        server.add_insecure_port(addr)
        await server.start()
        sampler = asyncio.create_task(svc.sampler_loop())
        log.info("worker %s on %s | probe=%s | models=%s", args.node_id, addr, probe.name,
                 {f"{pb.Task.Name(t)}/{pb.Tier.Name(r)}": n for (t, r), (n, _) in models.items()})
        # SIGTERM/SIGINT -> graceful stop, so the finally below shuts down the
        # llama-server children instead of Python dying mid-flight.
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        log.info("shutting down")
        sampler.cancel()
        await server.stop(grace=2)
    finally:
        for r in runners.values():
            await r.stop()


def main() -> None:
    p = argparse.ArgumentParser(description="Inference worker node (llama.cpp backend)")
    p.add_argument("--node-id", required=True)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=50051)
    p.add_argument("--model", action="append", required=True,
                   help="chat.<small|medium|large>=<catalog model> or vision=<model> (repeatable)")
    p.add_argument("--profile", help="config/profiles/<node>.json with per-model sweet spots")
    p.add_argument("--parallel", type=int, help="override batch slots for every model")
    p.add_argument("--ctx-per-slot", type=int, help="override context tokens per slot")
    p.add_argument("--llama-server", default=str(DEFAULT_LLAMA_SERVER))
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()
