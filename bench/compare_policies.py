"""M3: compare routing policies under identical load.

For each concurrency level and repetition, start a fresh router per policy,
replay the SAME workload file (same prompts, same order), and record latency.
Policy order rotates every repetition (rr,ll,smart -> ll,smart,rr -> ...) so
slow drift (GPU temperature, background apps) doesn't systematically favour
whichever policy runs last.

Workers must already be running (scripts/local_cluster.sh, or real nodes).

  uv run python bench/compare_policies.py --worker localhost:50051 --worker localhost:50052 \
      --users 4 8 16 24 --reps 3 --tag local-rehearsal
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

POLICIES = ["round_robin", "least_loaded", "smart"]
METRICS = ["ttft_p50", "ttft_p95", "ttft_p99", "e2e_p50", "e2e_p95", "e2e_p99",
           "throughput_rps", "routing_ms_p99", "errors"]


def start_router(workers: list[str], policy: str, port: int) -> subprocess.Popen:
    log = open(f"/tmp/m3-router-{policy}.log", "w")
    cmd = [sys.executable, "-m", "infer_router.router.server", "--port", str(port),
           "--policy", policy] + [x for w in workers for x in ("--worker", w)]
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 30
    while time.time() < deadline:  # ready once every worker's telemetry is flowing
        if Path(log.name).read_text().count("node up") >= len(workers):
            return proc
        time.sleep(0.2)
    proc.terminate()
    raise RuntimeError(f"router ({policy}) did not see all workers; see {log.name}")


def run_load(a, users: int, port: int, out: Path) -> dict:
    cmd = [sys.executable, "bench/loadgen.py", "--service", "router",
           "--target", f"localhost:{port}", "--users", str(users),
           "--requests", str(max(a.min_requests, users * a.per_user)),
           *(["--model", a.model] if a.model else []),
           *(["--model-map", a.model_map] if a.model_map else []),
           "--workload", a.workload, "--warmup", "2", "--out", str(out)]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return json.loads(res.stdout.strip().splitlines()[-1])


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--worker", action="append", required=True)
    p.add_argument("--users", type=int, nargs="+", default=[4, 8, 16, 24])
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--per-user", type=int, default=8, help="requests per user per run")
    p.add_argument("--min-requests", type=int, default=64)
    p.add_argument("--workload", default="bench/workloads/mixed.jsonl")
    p.add_argument("--policies", nargs="+", default=POLICIES)
    p.add_argument("--port", type=int, default=50070)
    p.add_argument("--tag", required=True, help="results/m3/<tag>/")
    p.add_argument("--model", help="model id for every request")
    p.add_argument("--model-map", help="class=model,... (client picks per request class)")
    a = p.parse_args()

    outdir = Path("results/m3") / a.tag
    (outdir / "raw").mkdir(parents=True, exist_ok=True)
    # Resumable: a run's raw file is written only when the run completes, so
    # an interrupted benchmark (laptop asleep, session ended) restarts where it
    # stopped. The manifest guards against resuming with a different setup,
    # which would silently mix two experiments in one table.
    manifest = {"workers": a.worker, "model": a.model, "model_map": a.model_map,
                "workload": a.workload, "users": a.users, "reps": a.reps,
                "policies": a.policies, "per_user": a.per_user, "min_requests": a.min_requests}
    mpath = outdir / "manifest.json"
    if mpath.exists() and json.loads(mpath.read_text()) != manifest:
        sys.exit(f"{mpath} differs from this invocation; use a new --tag")
    mpath.write_text(json.dumps(manifest, indent=1))
    runs = []
    for users in a.users:
        for rep in range(a.reps):
            order = a.policies[rep % len(a.policies):] + a.policies[:rep % len(a.policies)]
            for policy in order:
                raw = outdir / "raw" / f"u{users}_r{rep}_{policy}.json"
                if raw.exists():
                    # Completed earlier, kept as is (errors included: re-running
                    # only the bad runs would be cherry-picking).
                    s = json.loads(raw.read_text())["summary"]
                    runs.append({"users": users, "rep": rep, "policy": policy, "resumed": True, **s})
                    continue
                router = start_router(a.worker, policy, a.port)
                try:
                    s = run_load(a, users, a.port, raw)
                finally:
                    router.terminate()
                    router.wait()
                runs.append({"users": users, "rep": rep, "policy": policy, **s})
                print(f"users={users:>2} rep={rep} {policy:13} TTFT p50/p95/p99 "
                      f"{s['ttft_p50']:>7}/{s['ttft_p95']:>7}/{s['ttft_p99']:>7}  "
                      f"{s['throughput_rps']:>5} rps  err={s['errors']}  {s['by_node']}", flush=True)
                time.sleep(2)  # let worker queues drain fully

    # Aggregate: mean and stdev across reps for each (users, policy)
    table = []
    for users in a.users:
        for policy in a.policies:
            rs = [r for r in runs if r["users"] == users and r["policy"] == policy]
            row = {"users": users, "policy": policy, "n_runs": len(rs)}
            classes = sorted({k for r in rs for k in r if k.startswith("ttft_p95_")})
            for m in METRICS + classes:
                xs = [r[m] for r in rs if m in r]
                row[m] = round(statistics.fmean(xs), 2)
                row[m + "_sd"] = round(statistics.stdev(xs), 2) if len(xs) > 1 else 0.0
            table.append(row)
    meta = {"workers": a.worker, "workload": a.workload, "reps": a.reps, "model": a.model,
            "model_map": a.model_map,
            "per_user": a.per_user, "time": time.strftime("%Y-%m-%d %H:%M"),
            "git": subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()}
    (outdir / "summary.json").write_text(json.dumps({"meta": meta, "table": table, "runs": runs},
                                                    indent=1))

    lines = [f"# M3 policy comparison: {a.tag}", "",
             f"workers: {', '.join(a.worker)} | workload: `{a.workload}` | reps: {a.reps} | "
             f"git: {meta['git']} | {meta['time']}", "",
             "| users | policy | TTFT p50 | TTFT p95 | TTFT p99 | e2e p95 | req/s | errors | "
             "vs round_robin (p95 / p99) | p95 by class |",
             "|---:|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for users in a.users:
        base = next((r for r in table if r["users"] == users and r["policy"] == "round_robin"), None)
        for r in (x for x in table if x["users"] == users):
            delta = ""
            if base and r["policy"] != "round_robin":
                d95 = (r["ttft_p95"] - base["ttft_p95"]) / base["ttft_p95"] * 100
                d99 = (r["ttft_p99"] - base["ttft_p99"]) / base["ttft_p99"] * 100
                delta = f"{d95:+.0f}% / {d99:+.0f}%"
            lines.append(
                f"| {users} | {r['policy']} | {r['ttft_p50']:.0f} ±{r['ttft_p50_sd']:.0f} | "
                f"{r['ttft_p95']:.0f} ±{r['ttft_p95_sd']:.0f} | {r['ttft_p99']:.0f} ±{r['ttft_p99_sd']:.0f} | "
                f"{r['e2e_p95']:.0f} | {r['throughput_rps']:.2f} | {r['errors']:.0f} | {delta} | "
                + " ".join(f"{k[9:]} {v:.0f}" for k, v in r.items()
                           if k.startswith("ttft_p95_") and not k.endswith("_sd")) + " |")
    (outdir / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
