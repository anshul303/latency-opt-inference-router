"""Static vs dynamic placement when demand shifts between models.

Setup (identical start for every run; workers are restarted between runs so a
dynamic run never inherits an earlier run's swaps):
  node A: qwen3-1.7b@4 + qwen3-vl-2b@4
  node B: qwen3-vl-2b@4
Open-loop Poisson traffic at --rate req/s, in two phases:
  phase 0: every request wants qwen3-1.7b   (only A has it -> it queues)
  phase 1: every request wants qwen3-vl-2b  (demand flips)
Arms:
  static   router without the controller
  dynamic  router --placement: expected to swap B's idle vl -> qwen in phase 0,
           and back in phase 1 once qwen on B has been idle long enough

ON ONE GPU this is a rehearsal: both "nodes" share the GPU, so a second
replica adds batch width (more requests per forward pass), not hardware.
On the real cluster it adds a whole machine.

  uv run python bench/placement_exp.py --rates 2.5 4 --reps 2 --tag local-rehearsal
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKERS = {
    "A": (50061, ["qwen3-1.7b@4", "qwen3-vl-2b@4"]),
    "B": (50062, ["qwen3-vl-2b@4"]),
}
ROUTER_PORT = 50060


def sh_kill() -> None:
    subprocess.run(["pkill", "-f", "[b]in/infer-router"])
    subprocess.run(["pkill", "-f", "[b]in/infer-worker"])
    time.sleep(3)


def start_workers(a) -> list[subprocess.Popen]:
    procs = []
    for name, (port, models) in WORKERS.items():
        log = open(f"/tmp/pl-worker-{name}.log", "w")
        cmd = [sys.executable, "-m", "infer_router.worker.server", "--node-id", f"local-{name}",
               "--port", str(port), "--ctx-per-slot", str(a.ctx), "--profile", a.profile]
        for m in models:
            cmd += ["--model", m]
        procs.append(subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT))
        wait_for(f"/tmp/pl-worker-{name}.log", "worker local-", 240)  # sequential: no load races
    return procs


def wait_for(path: str, text: str, timeout: float) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        body = Path(path).read_text()
        if text in body:
            return
        if "Traceback" in body:
            raise RuntimeError(f"failed: see {path}")
        time.sleep(0.5)
    raise TimeoutError(path)


def run_one(a, rate: float, arm: str, out: Path) -> dict:
    """arm: "static" or "dynamic[:key=val,...]" (placement setting overrides)."""
    sh_kill()
    workers = start_workers(a)
    # Let startup models age past min_residency: otherwise the controller
    # (correctly) refuses to evict them, and we'd be measuring startup timing.
    time.sleep(a.settle)
    events = out.with_suffix(".events.jsonl")
    events.unlink(missing_ok=True)
    rlog = open("/tmp/pl-router.log", "w")
    cmd = [sys.executable, "-m", "infer_router.router.server", "--port", str(ROUTER_PORT),
           "--policy", "smart"] + [x for p, _ in WORKERS.values() for x in ("--worker", f"localhost:{p}")]
    if arm.startswith("dynamic"):
        cmd += ["--placement", "--placement-log", str(events)]
        for kv in filter(None, arm.partition(":")[2].split(",")):
            cmd += ["--placement-set", kv]
    router = subprocess.Popen(cmd, stdout=rlog, stderr=subprocess.STDOUT)
    try:
        t0 = time.time()
        while Path("/tmp/pl-router.log").read_text().count("node up") < len(WORKERS):
            if time.time() - t0 > 30:
                raise TimeoutError("router")
            time.sleep(0.2)
        t_start = time.time()
        res = subprocess.run(
            [sys.executable, "bench/loadgen.py", "--service", "router",
             "--target", f"localhost:{ROUTER_PORT}", "--mode", "open", "--rate", str(rate),
             "--phases", a.phases, "--workload", a.workload, "--warmup", "0",
             "--seed", str(a.seed), "--out", str(out)],
            capture_output=True, text=True, check=True)
        summary = json.loads(res.stdout.strip().splitlines()[-1])
    finally:
        router.terminate()
        router.wait()
        for w in workers:
            w.terminate()
        for w in workers:
            w.wait()
    evs = [json.loads(l) for l in events.read_text().splitlines()] if events.exists() else []
    for e in evs:
        e["t_rel"] = round(e["t"] - t_start, 1)
    summary["placement_events"] = evs
    return summary


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--rates", type=float, nargs="+", default=[2.5, 4.0])
    p.add_argument("--reps", type=int, default=2)
    p.add_argument("--phases", default="qwen3-1.7b:90,qwen3-vl-2b:90")
    p.add_argument("--workload", default="bench/workloads/mixed.jsonl")
    p.add_argument("--profile", default="config/profiles/gpu-4070.json")
    # 512 ctx/slot: the starting layout must itself respect the controller's
    # VRAM headroom, or the controller can never restore it (first trial at
    # 1024 packed the GPU past the headroom; see results/placement/NOTES.md).
    # The longest workload request is ~400 tokens including the prompt.
    p.add_argument("--ctx", type=int, default=512)
    p.add_argument("--settle", type=float, default=35)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--arms", nargs="+", default=["static", "dynamic"],
                   help='e.g. static dynamic:idle_s=5 dynamic:idle_s=20')
    p.add_argument("--tag", required=True)
    a = p.parse_args()

    outdir = ROOT / "results/placement" / a.tag
    (outdir / "raw").mkdir(parents=True, exist_ok=True)
    runs = []
    for rate in a.rates:
        for rep in range(a.reps):
            k = rep % len(a.arms)
            for arm in a.arms[k:] + a.arms[:k]:   # rotate order across reps
                fname = arm.replace(":", "_").replace("=", "").replace(",", "_")
                s = run_one(a, rate, arm, outdir / "raw" / f"r{rate}_rep{rep}_{fname}.json")
                runs.append({"rate": rate, "rep": rep, "arm": arm, **s})
                ev = "; ".join(f"{e['t_rel']}s {e['phase']} {e.get('action', '')} "
                               f"{e['model']}@{e['node']}" for e in s["placement_events"])
                print(f"rate={rate} rep={rep} {arm:18} TTFT p95 ph0 {s.get('ttft_p95_phase0')} "
                      f"ph1 {s.get('ttft_p95_phase1')} err={s['errors']} | {ev}", flush=True)
    sh_kill()

    keys = ["ttft_p50_phase0", "ttft_p95_phase0", "ttft_p99_phase0",
            "ttft_p50_phase1", "ttft_p95_phase1", "ttft_p99_phase1",
            "ttft_p50", "ttft_p95", "ttft_p99", "throughput_rps", "errors"]
    table = []
    for rate in a.rates:
        for arm in a.arms:
            rs = [r for r in runs if r["rate"] == rate and r["arm"] == arm]
            row = {"rate": rate, "arm": arm, "n": len(rs)}
            for k in keys:
                xs = [r[k] for r in rs if k in r]
                row[k] = round(statistics.fmean(xs), 1) if xs else None
                row[k + "_sd"] = round(statistics.stdev(xs), 1) if len(xs) > 1 else 0.0
            table.append(row)
    git = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                         text=True).stdout.strip()
    meta = {"phases": a.phases, "workers": WORKERS, "ctx": a.ctx, "reps": a.reps, "git": git,
            "time": time.strftime("%Y-%m-%d %H:%M"), "settings": json.loads(
                (ROOT / "config/settings.json").read_text())["placement"]}
    (outdir / "summary.json").write_text(json.dumps({"meta": meta, "table": table, "runs": runs},
                                                    indent=1))
    lines = [f"# Placement: {a.tag}", "", f"phases `{a.phases}` | reps {a.reps} | git {git}", "",
             "| rate | arm | overall TTFT p50 / p95 / p99 | phase0 p50 / p95 / p99 | phase1 p50 / p95 / p99 | req/s | errors |",
             "|---:|---|---|---|---|---:|---:|"]
    for r in table:
        lines.append(f"| {r['rate']} | {r['arm']} | {r['ttft_p50']} / {r['ttft_p95']} ±{r['ttft_p95_sd']} / "
                     f"{r['ttft_p99']} | {r['ttft_p50_phase0']} / {r['ttft_p95_phase0']} "
                     f"±{r['ttft_p95_phase0_sd']} / {r['ttft_p99_phase0']} | {r['ttft_p50_phase1']} / "
                     f"{r['ttft_p95_phase1']} ±{r['ttft_p95_phase1_sd']} / {r['ttft_p99_phase1']} | "
                     f"{r['throughput_rps']} | {r['errors']} |")
    (outdir / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
