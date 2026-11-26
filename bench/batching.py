"""[Ollama-era experiment, kept for the record] Measure what batching buys: B requests decoded together in one forward pass.

Talks to Ollama directly (no gRPC, no router) so we measure the engine itself.
For each batch size B, fire B requests at the same instant and record:

  per-request decode tok/s  -- how fast each individual user sees tokens
  aggregate decode tok/s    -- total tokens/s the GPU produces for everyone
  TTFT                      -- prefill of B prompts competes for the GPU

Why batching helps: decoding one token means reading *all* model weights from
VRAM. That's memory-bandwidth bound -- the GPU's compute units mostly wait.
Decoding B sequences in the same step reads the weights once and does B times
the math, so aggregate throughput rises ~linearly until compute becomes the
bottleneck. The cost: each sequence needs its own KV cache (more VRAM), and
each individual stream gets a bit slower.

Server must allow B parallel sequences: OLLAMA_NUM_PARALLEL >= max B.

  uv run python bench/batching.py --url http://127.0.0.1:11435 --model qwen3:1.7b
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import subprocess
import time
from pathlib import Path

import httpx

TOPICS = ["a lighthouse keeper", "a robot chef", "a lost satellite", "a desert caravan",
          "a jazz pianist", "a deep-sea diver", "a mountain village", "a chess prodigy",
          "a time-traveling cat", "a rainforest", "a city at night", "an old library",
          "a volcano observatory", "a pirate radio station", "a glacier", "a space elevator"]


def vram_used_mib() -> int:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"], text=True)
        return int(out.split()[0])
    except Exception:
        return -1


async def one(client: httpx.AsyncClient, model: str, prompt: str, n: int, think) -> dict:
    body = {"model": model, "prompt": prompt, "stream": True, "keep_alive": "30m",
            "options": {"num_predict": n, "temperature": 0.8}}
    if think is not None:
        body["think"] = think
    t0 = time.perf_counter()
    ttft = None
    async with client.stream("POST", "/api/generate", json=body) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            if not line:
                continue
            d = json.loads(line)
            if d.get("response") and ttft is None:
                ttft = (time.perf_counter() - t0) * 1000
            if d.get("done"):
                return {"ttft_ms": ttft or 0, "e2e_ms": (time.perf_counter() - t0) * 1000,
                        "tokens": d.get("eval_count", 0),
                        "decode_tps": d["eval_count"] / (d["eval_duration"] / 1e9)}
    raise RuntimeError("stream ended without done")


async def main_async(a) -> list[dict]:
    rows = []
    async with httpx.AsyncClient(base_url=a.url, timeout=None) as c:
        caps = (await c.post("/api/show", json={"model": a.model})).json().get("capabilities", [])
        think = False if "thinking" in caps else None
        await one(c, a.model, "hi", 4, think)  # load + warm
        for B in a.batch:
            reps = []
            for rep in range(a.reps):
                prompts = [f"Write a long, detailed story about {TOPICS[(i + rep) % len(TOPICS)]}."
                           for i in range(B)]
                t0 = time.perf_counter()
                res = await asyncio.gather(*(one(c, a.model, p, a.tokens, think) for p in prompts))
                wall = time.perf_counter() - t0
                reps.append((res, wall))
            allres = [r for res, _ in reps for r in res]
            agg = statistics.fmean(sum(r["tokens"] for r in res) / wall for res, wall in reps)
            row = {"B": B,
                   "per_req_tps": round(statistics.fmean(r["decode_tps"] for r in allres), 1),
                   "aggregate_tps": round(agg, 1),
                   "ttft_p50_ms": round(statistics.median(r["ttft_ms"] for r in allres), 0),
                   "ttft_max_ms": round(max(r["ttft_ms"] for r in allres), 0),
                   "e2e_p50_ms": round(statistics.median(r["e2e_ms"] for r in allres), 0),
                   "vram_mib": vram_used_mib()}
            rows.append(row)
            print(json.dumps(row), flush=True)
    return rows


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:11435")
    p.add_argument("--model", default="qwen3:1.7b")
    p.add_argument("--batch", type=int, nargs="+", default=[1, 2, 4, 8])
    p.add_argument("--tokens", type=int, default=128)
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--out")
    a = p.parse_args()
    rows = asyncio.run(main_async(a))
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps({"args": vars(a), "rows": rows}, indent=1))


if __name__ == "__main__":
    main()
