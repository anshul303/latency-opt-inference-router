"""Load generator: acts as the CLIENT -- picks models, fires concurrent requests,
reports latency percentiles.

Load models:
  closed  -- N virtual users; each sends a request, waits for it to finish,
             sends the next. "16 concurrent requests" = --users 16.
             Caveat: when the server slows down, users slow down too, which
             hides tail latency (coordinated omission).
  open    -- requests arrive as a Poisson process at --rate req/s no matter
             how the server is doing, like real traffic. Latency is measured
             from the *scheduled* send time, so queueing shows up honestly.

Which model (the client's choice):
  --model qwen3-1.7b                          every request
  --model-map easy=qwen3-1.7b,medium=gemma3-4b,hard=qwen3-8b
                                              per workload class (a client that
                                              picks bigger models for harder asks)
Request types:
  chat (default)    Generate, streamed. --think turns on reasoning for hybrid models.
  --embed N         Embed, N workload prompts per request.

Metrics (client-side: include network + router):
  ttft  first token of any kind (reasoning or answer)
  ttfa  first ANSWER token -- what a user waits for; differs from ttft only
        for thinking models
  e2e   request sent -> finished

Examples:
  uv run python bench/loadgen.py --service router --target localhost:50050 \
      --model qwen3-1.7b --users 16 --workload bench/workloads/mixed.jsonl
  uv run python bench/loadgen.py --service router --target localhost:50050 \
      --model qwen3-embedding-0.6b --embed 16 --users 8 --requests 200
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import grpc

from infer_router.gen import inference_pb2 as pb
from infer_router.gen import inference_pb2_grpc as pb_grpc

PROMPTS = [
    "What is 17*3? Answer briefly.",
    "Name the capital of Japan.",
    "Explain what a hash map is in two sentences.",
    "Write a haiku about GPUs.",
    "Give three tips for writing readable Python code.",
    "Summarize what TCP congestion control does in three sentences.",
]
WORKLOAD: list[dict] = []  # from --workload; replayed in order


@dataclass
class Result:
    ok: bool
    ttft_ms: float
    ttfa_ms: float
    e2e_ms: float
    queue_wait_ms: float
    tokens: int
    node: str
    model: str
    error: str = ""
    routing_ms: float = 0.0
    cls: str = ""        # workload class (easy/medium/hard) if known
    t_s: float = 0.0     # scheduled send time, seconds from start (open loop)
    phase: int = -1      # --phases index


def pct(xs: list[float], p: float) -> float:
    """Nearest-rank percentile -- simple and exact for small samples."""
    if not xs:
        return float("nan")
    s = sorted(xs)
    k = max(0, min(len(s) - 1, round(p / 100 * len(s) + 0.5) - 1))
    return s[k]


# ------------------------------------------------------------------- requests
def pick_model(args, cls: str, t_s: float = 0.0) -> str:
    if args.phases:
        return args.phases[phase_of(args, t_s)][0]
    if args.model_map and cls in args.model_map:
        return args.model_map[cls]
    return args.model


def make_item(i: int, args) -> tuple[str, int, str]:
    """-> (prompt, max_tokens, class)"""
    if WORKLOAD:
        x = WORKLOAD[i % len(WORKLOAD)]
        return x["prompt"], x["max_tokens"], x["class"]
    return random.choice(PROMPTS), args.max_tokens, ""


def phase_of(args, t_s: float) -> int:
    end = 0.0
    for k, (_, dur) in enumerate(args.phases):
        end += dur
        if t_s < end:
            return k
    return len(args.phases) - 1


async def chat_request(stub, i: int, args, t_sched: float, t_s: float = 0.0) -> Result:
    prompt, max_tokens, cls = make_item(i, args)
    model = pick_model(args, cls, t_s)
    ph = phase_of(args, t_s) if args.phases else -1
    req = pb.GenerateRequest(request_id=f"r{i}", model=model, prompt=prompt,
                             max_tokens=max_tokens, think=args.think)
    ttft = ttfa = None
    m = None
    try:
        async for chunk in stub.Generate(req):
            now = (time.perf_counter() - t_sched) * 1000
            if (chunk.text or chunk.reasoning) and ttft is None:
                ttft = now
            if chunk.text and ttfa is None:
                ttfa = now
            if chunk.done:
                m = chunk.metrics
        e2e = (time.perf_counter() - t_sched) * 1000
        return Result(True, ttft or e2e, ttfa or e2e, e2e, m.queue_wait_ms if m else 0,
                      m.output_tokens if m else 0, m.node_id if m else "", model,
                      routing_ms=m.routing_ms if m else 0.0, cls=cls, t_s=t_s, phase=ph)
    except grpc.aio.AioRpcError as e:
        return Result(False, 0, 0, (time.perf_counter() - t_sched) * 1000, 0, 0, "", model,
                      f"{e.code().name}: {e.details()}", cls=cls, t_s=t_s, phase=ph)


async def embed_request(stub, i: int, args, t_sched: float) -> Result:
    inputs = [make_item(i * args.embed + k, args)[0] for k in range(args.embed)]
    try:
        r = await stub.Embed(pb.EmbedRequest(request_id=f"e{i}", model=args.model, inputs=inputs))
        e2e = (time.perf_counter() - t_sched) * 1000
        m = r.metrics
        return Result(True, e2e, e2e, e2e, m.queue_wait_ms, len(r.embeddings), m.node_id,
                      args.model, routing_ms=m.routing_ms)
    except grpc.aio.AioRpcError as e:
        return Result(False, 0, 0, (time.perf_counter() - t_sched) * 1000, 0, 0, "", args.model,
                      f"{e.code().name}: {e.details()}")


def one(stub, i, args, t_sched, t_s=0.0):
    if args.embed:
        return embed_request(stub, i, args, t_sched)
    return chat_request(stub, i, args, t_sched, t_s)


# ------------------------------------------------------------------- load models
async def run_closed(stub, args) -> list[Result]:
    results: list[Result] = []
    counter = iter(range(10**9))

    async def user():
        while (i := next(counter)) < args.requests:
            results.append(await one(stub, i, args, time.perf_counter()))

    await asyncio.gather(*(user() for _ in range(args.users)))
    return results


async def run_open(stub, args) -> list[Result]:
    tasks = []
    arrivals = random.Random(args.seed)  # same seed -> identical arrival times per policy
    t0 = t_next = time.perf_counter()
    i = 0
    duration = sum(d for _, d in args.phases) if args.phases else args.duration
    while t_next - t0 < duration:
        await asyncio.sleep(max(0, t_next - time.perf_counter()))
        tasks.append(asyncio.create_task(one(stub, i, args, t_next, t_next - t0)))
        i += 1
        t_next += arrivals.expovariate(args.rate)  # Poisson arrivals
    return list(await asyncio.gather(*tasks))


# ------------------------------------------------------------------- reporting
def summarize(results: list[Result], wall_s: float, label: str) -> dict:
    ok = [r for r in results if r.ok]
    s = {
        "label": label, "requests": len(results), "errors": len(results) - len(ok),
        "wall_s": round(wall_s, 2), "throughput_rps": round(len(ok) / wall_s, 2),
        "output_tok_per_s": round(sum(r.tokens for r in ok) / wall_s, 1),
        "queue_wait_p95": round(pct([r.queue_wait_ms for r in ok], 95), 1),
        "routing_ms_p50": round(pct([r.routing_ms for r in ok], 50), 3),
        "routing_ms_p99": round(pct([r.routing_ms for r in ok], 99), 3),
        "routing_ms_max": round(max((r.routing_ms for r in ok), default=0), 3),
    }
    for name in ("ttft", "ttfa", "e2e"):
        xs = [getattr(r, f"{name}_ms") for r in ok]
        s.update({f"{name}_p{p}": round(pct(xs, p), 1) for p in (50, 95, 99)})
    s["ttft_mean"] = round(statistics.fmean(r.ttft_ms for r in ok), 1) if ok else None
    for key in ("node", "model"):
        counts: dict[str, int] = {}
        for r in ok:
            counts[getattr(r, key)] = counts.get(getattr(r, key), 0) + 1
        s[f"by_{key}"] = counts
    for cls in sorted({r.cls for r in ok if r.cls}):
        s[f"ttft_p95_{cls}"] = round(pct([r.ttft_ms for r in ok if r.cls == cls], 95), 1)
    for ph in sorted({r.phase for r in ok if r.phase >= 0}):
        xs = [r.ttft_ms for r in ok if r.phase == ph]
        s.update({f"ttft_p{p}_phase{ph}": round(pct(xs, p), 1) for p in (50, 95, 99)})
    errs = {r.error for r in results if not r.ok}
    if errs:
        s["error_samples"] = sorted(errs)[:3]
    return s


async def main_async(args) -> dict:
    random.seed(args.seed)
    async with grpc.aio.insecure_channel(args.target) as ch:
        stub = pb_grpc.RouterStub(ch) if args.service == "router" else pb_grpc.WorkerStub(ch)
        for i in range(args.warmup):  # sent but not counted (cold-start noise)
            await one(stub, -1 - i, args, time.perf_counter())
        t0 = time.perf_counter()
        results = await (run_closed(stub, args) if args.mode == "closed" else run_open(stub, args))
        wall = time.perf_counter() - t0

    label = f"closed users={args.users}" if args.mode == "closed" else f"open rate={args.rate}/s"
    summary = summarize(results, wall, label)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(
            {"args": {k: v for k, v in vars(args).items()}, "summary": summary,
             "results": [asdict(r) for r in results]}, indent=1))
    return summary


def parse_phases(s: str) -> list[tuple[str, float]]:
    """'qwen3-1.7b:90,qwen3-vl-2b:90' -> [(model, seconds), ...]"""
    return [(m, float(d)) for m, d in (x.rsplit(":", 1) for x in s.split(","))]


def parse_map(s: str | None) -> dict[str, str]:
    return dict(kv.split("=", 1) for kv in s.split(",")) if s else {}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--target", default="localhost:50050")
    p.add_argument("--service", choices=["worker", "router"], default="router")
    p.add_argument("--mode", choices=["closed", "open"], default="closed")
    p.add_argument("--users", type=int, default=4, help="closed: concurrent users")
    p.add_argument("--requests", type=int, default=40, help="closed: total requests")
    p.add_argument("--rate", type=float, default=2.0, help="open: arrivals per second")
    p.add_argument("--duration", type=float, default=30, help="open: seconds")
    p.add_argument("--model", help="model id for every request (or the fallback for --model-map)")
    p.add_argument("--model-map", type=parse_map, help="class=model,... e.g. easy=qwen3-1.7b")
    p.add_argument("--phases", type=parse_phases,
                   help="open loop: model:seconds,... -- demand shifts between models over time")
    p.add_argument("--think", action="store_true", help="enable reasoning on hybrid models")
    p.add_argument("--embed", type=int, default=0, help="Embed mode: N inputs per request")
    p.add_argument("--max-tokens", type=int, default=64)
    p.add_argument("--warmup", type=int, default=2)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--workload", help="JSONL from bench/workload.py (replayed in order)")
    p.add_argument("--out", help="write raw per-request results as JSON")
    args = p.parse_args()
    if not args.model and not args.model_map and not args.phases:
        p.error("pick a model: --model <id> or --model-map class=id,...")
    if args.workload:
        WORKLOAD.extend(json.loads(l) for l in open(args.workload) if l.strip())
    print(json.dumps(asyncio.run(main_async(args))))


if __name__ == "__main__":
    main()
