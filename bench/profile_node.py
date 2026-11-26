"""Find each model's batching sweet spot on THIS machine and save it as a profile.

For every model:
  1. Start llama-server with parallel = max batch size; fire B simultaneous
     requests for each B in --batch; record per-request decode tok/s,
     aggregate tok/s, TTFT. (Continuous batching: the B requests share each
     forward pass.)
  2. Measure the model process's real VRAM at parallel=1 and parallel=max to
     get  footprint(N) = base + N * kv_per_slot  (weights + per-slot KV cache).
  3. Pick the sweet spot:
        highest aggregate tok/s
        subject to  per-request tok/s >= --min-per-req-frac x single-request speed
                    TTFT p50 <= --max-ttft-ms (if given)
                    footprint(N) fits in VRAM with --headroom-mib to spare
     The per-request floor is what stops us picking "max throughput" blindly:
     at B=8 the GPU does more total work, but each user's stream crawls.
  4. Merge into config/profiles/<node-id>.json, which the worker reads.

  uv run python bench/profile_node.py --node-id rtx4070 --models qwen3-1.7b gemma3-4b
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import statistics
import time
from pathlib import Path

from infer_router.worker.gpu_probe import detect_probe
from infer_router.worker.llama_backend import REPO_ROOT, LlamaRunner, ModelSpec

TOPICS = ["a lighthouse keeper", "a robot chef", "a lost satellite", "a desert caravan",
          "a jazz pianist", "a deep-sea diver", "a mountain village", "a chess prodigy",
          "a time-traveling cat", "a rainforest", "a city at night", "an old library",
          "a volcano observatory", "a pirate radio station", "a glacier", "a space elevator"]


async def one(r: LlamaRunner, prompt: str, n: int) -> dict:
    t0 = time.perf_counter()
    ttft = None
    async for part in r.generate(prompt, n):
        if "text" in part and ttft is None:
            ttft = (time.perf_counter() - t0) * 1000
        if part.get("done"):
            return {"ttft_ms": ttft or 0.0, "tokens": part["tokens"], "tps": part["tps"],
                    "e2e_ms": (time.perf_counter() - t0) * 1000}
    raise RuntimeError("no final chunk")


async def footprint(name: str, parallel: int, ctx: int, probe) -> int:
    # pool = ctx x slots, f16 KV: the per-slot cost stays comparable with
    # older profiles (estimate_mib rescales it for q8_0 pools).
    r = LlamaRunner(ModelSpec.from_catalog(name, parallel, ctx * parallel))
    await r.start()
    await asyncio.sleep(0.5)
    vram = probe.process_vram([r.pid]).get(r.pid, 0)
    await r.stop()
    return vram


async def sweep(name: str, a, probe) -> dict:
    bmax = max(a.batch)
    r = LlamaRunner(ModelSpec.from_catalog(name, bmax, a.ctx_per_slot * bmax))
    await r.start()
    rows = []
    try:
        for B in a.batch:
            reps = []
            for rep in range(a.reps):
                prompts = [f"Write a long, detailed story about {TOPICS[(i + rep * B) % len(TOPICS)]}."
                           for i in range(B)]
                t0 = time.perf_counter()
                res = await asyncio.gather(*(one(r, p, a.tokens) for p in prompts))
                reps.append((res, time.perf_counter() - t0))
            allr = [x for res, _ in reps for x in res]
            rows.append({
                "B": B,
                "per_req_tps": round(statistics.fmean(x["tps"] for x in allr), 1),
                "aggregate_tps": round(statistics.fmean(
                    sum(x["tokens"] for x in res) / wall for res, wall in reps), 1),
                "ttft_p50_ms": round(statistics.median(x["ttft_ms"] for x in allr), 1),
                "ttft_max_ms": round(max(x["ttft_ms"] for x in allr), 1),
                "e2e_p50_ms": round(statistics.median(x["e2e_ms"] for x in allr), 1),
            })
            print(f"  {name} B={B}: {rows[-1]}", flush=True)
        vram_max = probe.process_vram([r.pid]).get(r.pid, 0)
    finally:
        await r.stop()

    vram_1 = await footprint(name, 1, a.ctx_per_slot, probe)
    kv_per_slot = (vram_max - vram_1) / (bmax - 1) if bmax > 1 and vram_max else 0
    base = vram_1 - kv_per_slot

    total = probe.sample([]).total_bytes
    return pick({"ctx_per_slot": a.ctx_per_slot, "kv_type": "f16", "base_mib": round(base / 2**20),
                 "kv_per_slot_mib": round(kv_per_slot / 2**20), "sweep": rows},
                a, total / 2**20)


def pick(res: dict, a, vram_total_mib: float) -> dict:
    """Choose the sweet spot from a sweep. Pure: also used by --rescore."""
    rows = res["sweep"]
    budget = vram_total_mib - a.headroom_mib
    single = rows[0]["per_req_tps"]
    ok = []
    for row in rows:
        fp = res["base_mib"] + row["B"] * res["kv_per_slot_mib"]
        row["footprint_mib"] = round(fp)
        frac = row["per_req_tps"] / single          # compare UNROUNDED (69.9% is not 70%)
        row["per_req_frac"] = round(frac, 3)
        reasons = []
        if frac < a.min_per_req_frac:
            reasons.append(f"per-request speed {frac:.1%} < {a.min_per_req_frac:.0%}")
        if a.max_ttft_ms and row["ttft_p50_ms"] > a.max_ttft_ms:
            reasons.append(f"TTFT p50 {row['ttft_p50_ms']}ms > {a.max_ttft_ms}ms")
        if res["base_mib"] and fp > budget:
            reasons.append(f"needs {fp:.0f} MiB > budget {budget:.0f} MiB")
        row["rejected"] = reasons
        if not reasons:
            ok.append(row)
    best = max(ok, key=lambda r: r["aggregate_tps"]) if ok else rows[0]
    res.update({
        "parallel": best["B"],
        "footprint_mib": best["footprint_mib"],
        "rule": f"max aggregate tok/s s.t. per-request >= {a.min_per_req_frac:.0%} of B=1"
                + (f", TTFT p50 <= {a.max_ttft_ms}ms" if a.max_ttft_ms else "")
                + f", fits VRAM minus {a.headroom_mib} MiB",
    })
    return res


async def main_async(a) -> None:
    probe = detect_probe()
    out = Path(a.out or REPO_ROOT / f"config/profiles/{a.node_id}.json")
    prof = json.loads(out.read_text()) if out.exists() else {"models": {}}
    mem = probe.sample([])
    prof.update({"node_id": a.node_id, "accelerator": mem.accelerator,
                 "vram_total_mib": round(mem.total_bytes / 2**20),
                 "host": platform.node(), "profiled_at": time.strftime("%Y-%m-%d %H:%M")})
    for name in a.models:
        print(f"profiling {name} ...", flush=True)
        res = await sweep(name, a, probe)
        prof["models"][name] = res
        print(f"=> {name}: sweet spot parallel={res['parallel']} "
              f"({res['footprint_mib']} MiB; base {res['base_mib']} + "
              f"{res['kv_per_slot_mib']}/slot)", flush=True)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(prof, indent=1))  # save after each model
    print(f"wrote {out}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--node-id", required=True)
    p.add_argument("--models", nargs="+", required=True, help="catalog names")
    p.add_argument("--batch", type=int, nargs="+", default=[1, 2, 4, 8])
    p.add_argument("--tokens", type=int, default=128)
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--ctx-per-slot", type=int, default=4096)
    # Defaults come from config/settings.json (shared with the dashboard); flags override.
    ss = json.loads((REPO_ROOT / "config/settings.json").read_text())["sweet_spot"]
    p.add_argument("--min-per-req-frac", type=float, default=ss["min_per_req_frac"],
                   help="per-request speed floor as a fraction of B=1 (default from settings)")
    p.add_argument("--max-ttft-ms", type=float, default=ss["max_ttft_ms"])
    p.add_argument("--headroom-mib", type=int, default=ss["headroom_mib"])
    p.add_argument("--out")
    p.add_argument("--rescore", action="store_true",
                   help="re-pick sweet spots from the saved sweep (no GPU runs)")
    a = p.parse_args()
    if a.rescore:
        rescore(a)
    else:
        asyncio.run(main_async(a))


def rescore(a) -> None:
    out = Path(a.out or REPO_ROOT / f"config/profiles/{a.node_id}.json")
    prof = json.loads(out.read_text())
    for name in a.models:
        old = prof["models"][name]["parallel"]
        res = pick(prof["models"][name], a, prof["vram_total_mib"])
        print(f"{name}: parallel {old} -> {res['parallel']}  "
              + "  ".join(f"B={r['B']}:{r['per_req_frac']:.1%}{'' if not r['rejected'] else 'x'}"
                          for r in res["sweep"]))
    prof["rescored_at"] = time.strftime("%Y-%m-%d %H:%M")
    out.write_text(json.dumps(prof, indent=1))


if __name__ == "__main__":
    main()
