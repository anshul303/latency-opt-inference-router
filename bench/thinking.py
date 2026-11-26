"""Thinking models: does sampling decide whether they ever answer? And what does
thinking cost in time-to-first-ANSWER-token (TTFA)?

For each arm, the same prompts go straight to one llama-server (no router):
  default  llama-server's generic sampling (temp 0.8, top_k 40, ...)
  card     the model card's recommended sampling (config/models.json)
Per request we record whether reasoning ended with an answer inside the
token budget, reasoning/answer sizes, TTFT and TTFA.

  uv run python bench/thinking.py --model qwen3-1.7b --n 12 --budget 3000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path

from infer_router.worker.llama_backend import LlamaRunner, ModelSpec

PROMPTS = [  # short reasoning tasks with one checkable answer
    "A train leaves at 3:40 pm and the trip takes 2 h 35 min. When does it arrive?",
    "What is 17 * 24?",
    "If 3 pencils cost 45 cents, how much do 7 pencils cost?",
    "Is 221 a prime number?",
    "A rectangle is 7 cm by 12 cm. What is its perimeter?",
    "Tom is twice as old as Ana. In 5 years their ages sum to 40. How old is Ana now?",
    "How many minutes are there between 9:50 am and 1:15 pm?",
    "What is 15% of 260?",
    "Sort these numbers ascending: 42, 7, 19, 3, 88, 21.",
    "A shop sells a $80 jacket at 25% off. What is the sale price?",
    "How many days are there in February 2028?",
    "What is the next number: 2, 6, 12, 20, 30, ?",
]


async def one(r: LlamaRunner, prompt: str, budget: int, think: bool) -> dict:
    # Timed from getting a batch slot: we measure thinking cost, not queueing.
    await r.acquire()
    try:
        return await _one(r, prompt, budget, think)
    finally:
        r.release()


async def _one(r: LlamaRunner, prompt: str, budget: int, think: bool) -> dict:
    t0 = time.perf_counter()
    ttft = ttfa = None
    reasoning = answer = ""
    tokens = 0
    async for p in r.generate(prompt, budget, think=think):
        now = (time.perf_counter() - t0) * 1000
        if "done" in p:
            tokens = p["tokens"]
            continue
        ttft = ttft or now
        if "text" in p:
            ttfa = ttfa or now
            answer += p["text"]
        else:
            reasoning += p["reasoning"]
    return {"prompt": prompt, "answered": bool(answer.strip()), "tokens": tokens,
            "reasoning_chars": len(reasoning), "answer": answer.strip()[:200],
            "ttft_ms": round(ttft or 0, 1), "ttfa_ms": round(ttfa, 1) if ttfa else None,
            "total_ms": round((time.perf_counter() - t0) * 1000, 1)}


async def main_async(a) -> dict:
    spec = ModelSpec.from_catalog(a.model, a.parallel, (a.budget + 256) * a.parallel)
    card = (dict(spec.sampling), dict(spec.sampling_think))
    r = LlamaRunner(spec)
    await r.start()
    out = {}
    try:
        for arm in a.arms:
            spec.sampling, spec.sampling_think = card if arm == "card" else ({}, {})
            prompts = (PROMPTS * ((a.n // len(PROMPTS)) + 1))[:a.n]
            rows = await asyncio.gather(*(one(r, p, a.budget, True) for p in prompts))
            done = [x for x in rows if x["answered"]]
            out[arm] = {
                "sampling": spec.sampling_think or spec.sampling or "llama-server defaults",
                "answered": f"{len(done)}/{len(rows)}",
                "ttfa_p50_ms": round(statistics.median(x["ttfa_ms"] for x in done), 1) if done else None,
                "ttfa_max_ms": max((x["ttfa_ms"] for x in done), default=None),
                "tokens_p50": statistics.median(x["tokens"] for x in rows),
                "ttft_p50_ms": round(statistics.median(x["ttft_ms"] for x in rows), 1),
                "rows": rows}
            print(f"{a.model} {arm:8} answered {out[arm]['answered']}  "
                  f"TTFT p50 {out[arm]['ttft_p50_ms']} ms  TTFA p50 {out[arm]['ttfa_p50_ms']} ms  "
                  f"(max {out[arm]['ttfa_max_ms']})  tokens p50 {out[arm]['tokens_p50']}", flush=True)
    finally:
        await r.stop()
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--model", required=True)
    p.add_argument("--n", type=int, default=12)
    p.add_argument("--budget", type=int, default=3000, help="max_tokens per request")
    p.add_argument("--parallel", type=int, default=4)
    p.add_argument("--arms", nargs="+", default=["default", "card"])
    a = p.parse_args()
    res = asyncio.run(main_async(a))
    out = Path(f"results/thinking/{a.model}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"args": vars(a), "time": time.strftime("%Y-%m-%d %H:%M"),
                               "results": res}, indent=1))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
