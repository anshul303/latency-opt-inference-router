"""Load generator: fires concurrent streaming requests and reports latency percentiles.

Two load models:

  closed  -- N virtual users; each sends a request, waits for it to finish,
             sends the next. "16 concurrent requests" = --users 16.
             Caveat: when the server slows down, users slow down too, which
             hides tail latency (coordinated omission).

  open    -- requests arrive as a Poisson process at --rate req/s no matter
             how the server is doing, like real traffic. Latency is measured
             from the *scheduled* send time, so queueing shows up honestly.

Metrics per request (client-side, so they include network + any router):
  ttft  -- send -> first text token
  e2e   -- send -> stream finished
  plus server-reported queue_wait_ms and which node/model served it.

Examples:
  uv run python bench/loadgen.py --target localhost:50051 --users 4 --requests 40
  uv run python bench/loadgen.py --target localhost:50051 --mode open --rate 3 --duration 30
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

# A small, fixed prompt mix. (M3 will add a proper workload with a realistic
# mix of easy/hard prompts so the complexity router has something to decide.)
PROMPTS = [
    "What is 17*3? Answer briefly.",
    "Name the capital of Japan.",
    "Explain what a hash map is in two sentences.",
    "Write a haiku about GPUs.",
    "Give three tips for writing readable Python code.",
    "Summarize what TCP congestion control does in three sentences.",
]


@dataclass
class Result:
    ok: bool
    ttft_ms: float
    e2e_ms: float
    queue_wait_ms: float
    tokens: int
    node: str
    model: str
    error: str = ""
    routing_ms: float = 0.0
    cls: str = ""        # workload class (easy/medium/hard) if known


def pct(xs: list[float], p: float) -> float:
    """Nearest-rank percentile -- simple and exact for small samples."""
    if not xs:
        return float("nan")
    s = sorted(xs)
    k = max(0, min(len(s) - 1, round(p / 100 * len(s) + 0.5) - 1))
    return s[k]


async def one_request(stub, req: pb.GenerateRequest, t_sched: float, cls: str = "") -> Result:
    """t_sched = when the request *should* have been sent (open loop)."""
    ttft = None
    m = None
    try:
        async for chunk in stub.Generate(req):
            if chunk.text and ttft is None:
                ttft = (time.perf_counter() - t_sched) * 1000
            if chunk.done:
                m = chunk.metrics
        e2e = (time.perf_counter() - t_sched) * 1000
        return Result(True, ttft or e2e, e2e, m.queue_wait_ms if m else 0,
                      m.output_tokens if m else 0, m.node_id if m else "", m.model if m else "",
                      routing_ms=m.routing_ms if m else 0.0, cls=cls)
    except grpc.aio.AioRpcError as e:
        return Result(False, 0, (time.perf_counter() - t_sched) * 1000, 0, 0, "", "",
                      f"{e.code().name}: {e.details()}", cls=cls)


WORKLOAD: list[dict] = []  # filled from --workload; replayed in order


def make_req(i: int, args) -> tuple[pb.GenerateRequest, str]:
    tier = pb.TIER_UNSPECIFIED if args.tier == "auto" else pb.Tier.Value(f"TIER_{args.tier.upper()}")
    if WORKLOAD:
        x = WORKLOAD[i % len(WORKLOAD)]
        return pb.GenerateRequest(request_id=x["id"], prompt=x["prompt"],
                                  max_tokens=x["max_tokens"], task=pb.TASK_CHAT,
                                  tier=tier), x["class"]
    return pb.GenerateRequest(request_id=f"r{i}", prompt=random.choice(PROMPTS),
                              max_tokens=args.max_tokens, task=pb.TASK_CHAT, tier=tier), ""


async def run_closed(stub, args) -> list[Result]:
    results: list[Result] = []
    counter = iter(range(10**9))
    total = args.requests

    async def user():
        while True:
            i = next(counter)
            if i >= total:
                return
            req, cls = make_req(i, args)
            results.append(await one_request(stub, req, time.perf_counter(), cls))

    await asyncio.gather(*(user() for _ in range(args.users)))
    return results


async def run_open(stub, args) -> list[Result]:
    tasks = []
    arrivals = random.Random(args.seed)  # same seed -> identical arrival times per policy
    t0 = time.perf_counter()
    t_next = t0
    i = 0
    while t_next - t0 < args.duration:
        await asyncio.sleep(max(0, t_next - time.perf_counter()))
        req, cls = make_req(i, args)
        tasks.append(asyncio.create_task(one_request(stub, req, t_next, cls)))
        i += 1
        t_next += arrivals.expovariate(args.rate)  # Poisson arrivals
    return list(await asyncio.gather(*tasks))


def summarize(results: list[Result], wall_s: float, label: str) -> dict:
    ok = [r for r in results if r.ok]
    ttft = [r.ttft_ms for r in ok]
    e2e = [r.e2e_ms for r in ok]
    qw = [r.queue_wait_ms for r in ok]
    toks = sum(r.tokens for r in ok)
    s = {
        "label": label, "requests": len(results), "errors": len(results) - len(ok),
        "wall_s": round(wall_s, 2), "throughput_rps": round(len(ok) / wall_s, 2),
        "output_tok_per_s": round(toks / wall_s, 1),
        **{f"ttft_p{p}": round(pct(ttft, p), 1) for p in (50, 95, 99)},
        **{f"e2e_p{p}": round(pct(e2e, p), 1) for p in (50, 95, 99)},
        "queue_wait_p95": round(pct(qw, 95), 1),
        "routing_ms_p50": round(pct([r.routing_ms for r in ok], 50), 3),
        "routing_ms_p99": round(pct([r.routing_ms for r in ok], 99), 3),
        "routing_ms_max": round(max((r.routing_ms for r in ok), default=0), 3),
        "ttft_mean": round(statistics.fmean(ttft), 1) if ttft else None,
    }
    by_node: dict[str, int] = {}
    for r in ok:
        by_node[r.node] = by_node.get(r.node, 0) + 1
    s["by_node"] = by_node
    by_model: dict[str, int] = {}
    for r in ok:
        by_model[r.model] = by_model.get(r.model, 0) + 1
    s["by_model"] = by_model
    for cls in sorted({r.cls for r in ok if r.cls}):
        xs = [r.ttft_ms for r in ok if r.cls == cls]
        s[f"ttft_p95_{cls}"] = round(pct(xs, 95), 1)
    errs = {r.error for r in results if not r.ok}
    if errs:
        s["error_samples"] = sorted(errs)[:3]
    return s


async def main_async(args) -> dict:
    random.seed(args.seed)
    async with grpc.aio.insecure_channel(args.target) as ch:
        stub = pb_grpc.WorkerStub(ch)  # Router exposes the same Generate signature
        if args.service == "router":
            stub = pb_grpc.RouterStub(ch)

        # Warm-up requests are sent but not counted (avoids cold-start noise).
        for i in range(args.warmup):
            req, _ = make_req(-1 - i, args)
            await one_request(stub, req, time.perf_counter())

        t0 = time.perf_counter()
        results = await (run_closed(stub, args) if args.mode == "closed" else run_open(stub, args))
        wall = time.perf_counter() - t0

    label = (f"closed users={args.users}" if args.mode == "closed"
             else f"open rate={args.rate}/s")
    summary = summarize(results, wall, label)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(
            {"args": vars(args), "summary": summary, "results": [asdict(r) for r in results]},
            indent=1))
    return summary


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--target", default="localhost:50051")
    p.add_argument("--service", choices=["worker", "router"], default="worker")
    p.add_argument("--mode", choices=["closed", "open"], default="closed")
    p.add_argument("--users", type=int, default=4, help="closed: concurrent users")
    p.add_argument("--requests", type=int, default=40, help="closed: total requests")
    p.add_argument("--rate", type=float, default=2.0, help="open: arrivals per second")
    p.add_argument("--duration", type=float, default=30, help="open: seconds")
    p.add_argument("--tier", default="small", choices=["auto", "small", "medium", "large"],
                   help="auto = let the router classify the prompt")
    p.add_argument("--max-tokens", type=int, default=64)
    p.add_argument("--warmup", type=int, default=2)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--workload", help="JSONL from bench/workload.py (replayed in order)")
    p.add_argument("--out", help="write raw per-request results as JSON")
    args = p.parse_args()
    if args.workload:
        WORKLOAD.extend(json.loads(l) for l in open(args.workload) if l.strip())
    s = asyncio.run(main_async(args))
    print(json.dumps(s))


if __name__ == "__main__":
    main()
