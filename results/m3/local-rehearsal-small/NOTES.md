# Notes: local rehearsal (small model only), 2026-11-26

**Setup.** One RTX 4070 Laptop GPU shared by two workers: `local-big` (qwen3-1.7b, 4 batch slots)
and `local-weak` (qwen3-1.7b, 1 slot). Every request is pinned to the small model, so every request
has a choice of node. Workload: `bench/workloads/mixed.jsonl`, with outputs of 48/160/320 tokens.
3 reps per cell, policy order rotated each rep, fresh router per run, 0 errors in 36 runs.

**What this is not.** It is not a cluster result. Both "nodes" share one GPU, and the difference
between them is only batch width (1 vs 4 slots), not GPU speed. Do not quote these numbers
as resume numbers. M4, on real machines, produces those.

## Findings
1. **smart cuts TTFT p95 by 64–98% and p99 by 54–99% vs round_robin**, at 4–24 users, with
   21–55% more throughput (e.g. 16 users: p95 21.0 s → 5.6 s, 1.94 → 3.17 req/s).
2. **least_loaded helps less (−31% to −46% p95 from 8 users up) and is worse than round_robin at 4
   users (+14%).** It counts queued requests but ignores batch width: 3 requests on a 1-slot node
   are not the same as 3 on a 4-slot node.
3. **smart sends 25–31% of traffic to the weak node; round_robin always sends 50%.** The
   capacity-proportional share is about 26% (weak: 1 × 143 tok/s; big: 4 × ~100 tok/s from the
   profile), so smart lands close to it without being told the ratio.
4. **Trade-off: smart's median is higher from 8 users up** (p50 884 ms vs 145 ms at 8 users).
   round_robin gives half the requests an idle 4-slot node (fast median) and makes the other half
   wait behind a 1-slot queue (terrible tail). smart evens out the waiting: worse median, far better
   tail, higher throughput. Whether that is right depends on the SLO. For interactive use the
   tail usually matters more.
5. Routing decision time stayed sub-millisecond throughout (see `routing_ms_p99` in summary.json).
