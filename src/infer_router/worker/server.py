"""Worker node: a gRPC server that runs one llama-server per model on this machine.

Responsibilities
  1. Start/stop a llama-server process per configured model, each with its
     tuned number of batch slots (from this machine's profile -- see
     bench/profile_node.py).
  2. Serve Generate (chat, streamed) and Embed (vectors): find that model's
     runner, wait for a batch slot, run it.
  3. Publish live telemetry per model (slots, active, queued, tok/s, state,
     exact VRAM footprint) and per node (total/used VRAM).

Run:
  uv run infer-worker --node-id rtx4070 --profile config/profiles/rtx4070.json \
      --model qwen3-1.7b --model qwen3-vl-2b@2 --model qwen3-embedding-0.6b
  (name@N sets N batch slots for that model)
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
from infer_router.worker.llama_backend import (
    DEFAULT_LLAMA_SERVER, LlamaRunner, ModelSpec, estimate_mib, load_catalog, model_files,
)

log = logging.getLogger("worker")


class WorkerService(pb_grpc.WorkerServicer):
    def __init__(self, node_id: str, runners: dict[str, LlamaRunner], probe: GpuProbe,
                 profile: dict | None = None, ctx_per_slot: int | None = None,
                 binary: Path = DEFAULT_LLAMA_SERVER, headroom_mib: int = 512) -> None:
        self.node_id = node_id
        self.runners = runners  # model id -> runner
        self.probe = probe
        self.profile = profile or {}
        self.ctx_override = ctx_per_slot
        self.binary = binary
        self.headroom_mib = headroom_mib
        self._mem = probe.sample([])
        self._proc_vram: dict[int, int] = {}
        self._placement_lock = asyncio.Lock()  # one load/unload at a time per machine
        self.loadable = self._loadable()
        self.profile_name = ""  # set by serve() from --profile

    # ---------------------------------------------------------------- sizing
    def slots_for(self, name: str, requested: int = 0) -> tuple[int, int]:
        """(parallel, ctx_per_slot) for a model: request > profile sweet spot > 2."""
        prof = self.profile.get(name, {})
        return (requested or prof.get("parallel") or 2,
                self.ctx_override or prof.get("ctx_per_slot") or 4096)

    def _loadable(self) -> list[pb.LoadableModel]:
        out = []
        for name in sorted(load_catalog()):
            if model_files(name) is None:
                continue
            par, ctx = self.slots_for(name)
            est = estimate_mib(name, par, ctx, self.profile.get(name))
            out.append(pb.LoadableModel(model=name, est_bytes=int(est * 2**20), parallel=par))
        return out

    # ---------------------------------------------------------------- telemetry
    async def sampler_loop(self, interval_s: float = 0.1) -> None:
        """Refresh hardware readings in the background so status RPCs are O(1)."""
        while True:
            pids = [r.pid for r in self.runners.values() if r.pid]
            self._mem = self.probe.sample(pids)
            self._proc_vram = self.probe.process_vram(pids)
            await asyncio.sleep(interval_s)

    def snapshot(self) -> pb.NodeStatus:
        return pb.NodeStatus(
            node_id=self.node_id,
            accelerator=self._mem.accelerator,
            vram_total_bytes=self._mem.total_bytes,
            vram_used_bytes=self._mem.used_bytes,
            models=[pb.ModelSlot(
                model=name, kind=r.spec.kind, capabilities=r.spec.capabilities,
                parallel=r.spec.parallel, active=r.active, queued=r.queued,
                tokens_per_sec=r.ewma_tps, state=r.state,
                vram_bytes=self._proc_vram.get(r.pid or -1, 0),
                idle_s=r.idle_s, age_s=r.age_s, load_ms=r.load_ms)
                for name, r in sorted(self.runners.items())],
            timestamp_ms=int(time.time() * 1000),
            loadable=self.loadable,
            profile=self.profile_name,
        )

    # ---------------------------------------------------------------- placement
    async def LoadModel(self, request, context):
        name = request.model
        if name in self.runners:
            await context.abort(grpc.StatusCode.ALREADY_EXISTS, f"{name!r} is already {self.runners[name].state}")
        if model_files(name) is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, f"{name!r} is not on this machine's disk")
        async with self._placement_lock:
            par, ctx = self.slots_for(name, request.parallel)
            # Admission check BEFORE starting: a llama-server that OOMs halfway
            # through loading wastes seconds and can disturb running models.
            need = estimate_mib(name, par, ctx, self.profile.get(name)) or 0
            mem = self.probe.sample([r.pid for r in self.runners.values() if r.pid])
            free = (mem.total_bytes - mem.used_bytes) / 2**20 - self.headroom_mib
            if mem.total_bytes and need > free:
                await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,
                                    f"{name!r}@{par} needs ~{need:.0f} MiB, {free:.0f} MiB free")
            r = LlamaRunner(ModelSpec.from_catalog(name, par, ctx), self.binary)
            self.runners[name] = r   # visible as "loading" in telemetry right away
            try:
                await r.start()
            except Exception as e:
                del self.runners[name]
                await r.stop()
                await context.abort(grpc.StatusCode.INTERNAL, f"failed to load {name!r}: {e}")
        log.info("loaded %s@%d in %.1fs", name, par, r.load_ms / 1000)
        return pb.LoadResponse(model=name, took_ms=r.load_ms)

    async def UnloadModel(self, request, context):
        r = self.runners.get(request.model)
        if r is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, f"{request.model!r} is not loaded")
        t0 = time.perf_counter()
        async with self._placement_lock:
            # Drain: "draining" makes the router stop sending and makes new
            # arrivals fail fast with UNAVAILABLE (the router retries them on
            # another replica). Requests already admitted finish normally.
            r.state = "draining"
            while r.active or r.queued:
                await asyncio.sleep(0.05)
            del self.runners[request.model]
            await r.stop()
        log.info("unloaded %s in %.1fs", request.model, time.perf_counter() - t0)
        return pb.LoadResponse(model=request.model, took_ms=(time.perf_counter() - t0) * 1000)

    async def GetStatus(self, request, context):
        return self.snapshot()

    async def WatchStatus(self, request, context):
        interval = max(request.interval_ms, 20) / 1000
        while True:
            yield self.snapshot()
            await asyncio.sleep(interval)

    # -------------------------------------------------------------------- helpers
    async def _runner(self, model: str, kind: str, context) -> LlamaRunner:
        r = self.runners.get(model)
        if r is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, f"{self.node_id} does not run {model!r}")
        if r.spec.kind != kind:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                f"{model!r} is a {r.spec.kind} model, not {kind}")
        if r.state != "ready":
            await context.abort(grpc.StatusCode.UNAVAILABLE, f"{model!r} is {r.state}")
        return r

    # --------------------------------------------------------------- generation
    async def Generate(self, request, context):
        t_arrival = time.perf_counter()
        runner = await self._runner(request.model, "chat", context)
        if request.images and "vision" not in runner.spec.capabilities:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                                f"{request.model!r} has no vision capability")

        # Wait for a batch slot. Cancellation while queued is safe: acquire()
        # decrements the queue counter in its own finally.
        await runner.acquire()
        t_slot = time.perf_counter()
        ttft_ms = ttfa_ms = None
        tokens = 0
        try:
            msgs = [{"role": m.role, "content": m.content} for m in request.messages] or None
            async for part in runner.generate(request.prompt, request.max_tokens or 256,
                                              images=list(request.images), think=request.think,
                                              messages=msgs):
                if "done" in part:
                    tokens = part["tokens"]
                    continue
                now_ms = (time.perf_counter() - t_arrival) * 1000
                if ttft_ms is None:
                    ttft_ms = now_ms
                if "text" in part:
                    if ttfa_ms is None:
                        ttfa_ms = now_ms
                    yield pb.GenerateChunk(text=part["text"])
                else:
                    yield pb.GenerateChunk(reasoning=part["reasoning"])
        finally:
            runner.release()

        yield pb.GenerateChunk(done=True, metrics=pb.RequestMetrics(
            node_id=self.node_id, model=request.model,
            queue_wait_ms=(t_slot - t_arrival) * 1000,
            worker_ttft_ms=ttft_ms or 0.0, worker_ttfa_ms=ttfa_ms or 0.0,
            worker_total_ms=(time.perf_counter() - t_arrival) * 1000,
            output_tokens=tokens))

    async def Embed(self, request, context):
        t_arrival = time.perf_counter()
        runner = await self._runner(request.model, "embedding", context)
        if not request.inputs:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "no inputs")
        await runner.acquire()
        t_slot = time.perf_counter()
        try:
            vecs, _ = await runner.embed(list(request.inputs))
        finally:
            runner.release()
        return pb.EmbedResponse(
            embeddings=[pb.Embedding(values=v) for v in vecs],
            metrics=pb.RequestMetrics(
                node_id=self.node_id, model=request.model,
                queue_wait_ms=(t_slot - t_arrival) * 1000,
                worker_total_ms=(time.perf_counter() - t_arrival) * 1000))


def parse_models(specs: list[str]) -> dict[str, int | None]:
    """'qwen3-1.7b' or 'qwen3-1.7b@4' (4 batch slots) -> {model id: parallel or None}."""
    out = {}
    for spec in specs:
        name, _, par = spec.partition("@")
        if not name or (par and not par.isdigit()):
            raise SystemExit(f"bad --model {spec!r}; expected <catalog id> or <catalog id>@<slots>")
        out[name] = int(par) if par else None
    return out


def load_profile(path: str | None) -> dict:
    """Per-machine sweet spots written by bench/profile_node.py."""
    if not path:
        return {}
    return json.loads(Path(path).read_text()).get("models", {})


async def serve(args: argparse.Namespace) -> None:
    profile = load_profile(args.profile)
    settings = json.loads((Path(__file__).resolve().parents[3] / "config/settings.json").read_text())
    runners: dict[str, LlamaRunner] = {}
    for name, par in parse_models(args.model).items():
        prof = profile.get(name, {})
        # precedence: name@N  >  --parallel  >  profile sweet spot  >  2
        parallel = par or args.parallel or prof.get("parallel") or 2
        ctx = args.ctx_per_slot or prof.get("ctx_per_slot") or 4096
        src = ("@" if par else "flag" if args.parallel else
               "profile" if "parallel" in prof else "default")
        log.info("%s: parallel=%d (%s), ctx/slot=%d", name, parallel, src, ctx)
        runners[name] = LlamaRunner(ModelSpec.from_catalog(name, parallel, ctx),
                                    Path(args.llama_server))

    probe = detect_probe()
    svc = WorkerService(args.node_id, runners, probe, profile, args.ctx_per_slot,
                        Path(args.llama_server), settings["sweet_spot"]["headroom_mib"])
    svc.profile_name = Path(args.profile).stem if args.profile else ""
    try:
        # Start sequentially: loading two models at once fights over VRAM/disk.
        for r in runners.values():
            await r.start()

        server = grpc.aio.server()
        pb_grpc.add_WorkerServicer_to_server(svc, server)
        addr = f"{args.host}:{args.port}"
        server.add_insecure_port(addr)
        await server.start()
        mem = probe.sample([])
        free_mib = (mem.total_bytes - mem.used_bytes) / 2**20
        if mem.total_bytes and free_mib < svc.headroom_mib:
            # Not fatal, but the placement controller keeps this much free, so it
            # will never recreate a layout this tight once it changes it.
            log.warning("only %.0f MiB free after startup, below the %d MiB headroom",
                        free_mib, svc.headroom_mib)
        sampler = asyncio.create_task(svc.sampler_loop())
        log.info("worker %s on %s | probe=%s | models=%s",
                 args.node_id, addr, probe.name, list(runners))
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
        for r in list(svc.runners.values()):  # includes models loaded at runtime
            await r.stop()


def main() -> None:
    p = argparse.ArgumentParser(description="Inference worker node (llama.cpp backend)")
    p.add_argument("--node-id", required=True)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=50051)
    p.add_argument("--model", action="append", default=[],
                   help="catalog id, optionally @<batch slots> (repeatable); "
                        "a worker may start empty and get models via LoadModel")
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
