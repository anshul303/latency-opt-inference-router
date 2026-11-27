# Sessions workload: cache affinity, local rehearsal (after the prefill fix)

Two qwen3-1.7b workers on ONE RTX 4070 (4 slots, 24k q8_0 pool, 2 GiB RAM cache
each), `bench/workloads/sessions.jsonl` (100 conversations, 70% start with a pasted
0.5k–16k-token document, 4–7 turns, real replies fed back, 3 s mean think-time).
Caches emptied before every run (`--reset-cache`). 3 reps, order rotated.
Same GPU for both "nodes": this measures routing for cache affinity only, not
hardware differences. Pre-fix run (with KV overflow errors): `../local-sessions-affinity`.

At 8 users (the system keeps up):
- smart vs smart_noaffinity (the only difference is the cache term):
  TTFT p50 197 vs 279 ms (-29%), p95 1568 vs 1994 ms (-21%),
  follow-up turns p95 698 vs 1556 ms (-55%); prompt-cache hit 77% vs 63%.
  Same direction in every rep, in both the pre- and post-fix runs.
- vs round_robin: p95 -53%, p99 -38%. Most of that is load awareness:
  least_loaded / smart_noaffinity already get -37% / -41%.
At 16 users the two 4-slot replicas are overloaded (TTFT p50 7–9 s for every
policy); load-aware policies cut p95 by ~30% vs round_robin, and the cache term
adds nothing measurable there (smart 36.2 s vs smart_noaffinity 35.2 s p95).

Not shown here: prefill-speed differences between machines (needs the real
cluster) and the long-document workloads (longdoc, docqa).
