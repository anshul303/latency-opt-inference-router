# Placement controller: experiment log

All runs: one RTX 4070 Laptop shared by two workers (A: qwen3-1.7b@4 + qwen3-vl-2b@4,
B: qwen3-vl-2b@4), ctx 512/slot, open-loop Poisson traffic, smart routing policy.
On one GPU an extra replica adds batch width, not hardware. These are rehearsals.

## v1: `local-rehearsal` (step shift qwen3-1.7b 90 s -> qwen3-vl-2b 90 s, 2 reps)
| rate | arm | phase 0 TTFT p95 | phase 1 TTFT p95 | overall p95 |
|---:|---|---:|---:|---:|
| 2.5 | static | 780 ms | 1030 ms | ~850 ms |
| 2.5 | dynamic | 821 ms | 1683 ms (±740) | ~1220 ms |
| 4 | static | 9224 ms (±5003) | 9953 ms | ~9880 ms |
| 4 | dynamic | **3228 ms (−65%)** | **19920 ms (+100%)** | ~17790 ms |

- At rate 2.5 the controller took no actions. The phase-1 difference there is run-to-run noise
  (identical placement; one run hit 2206 ms vs 1160 ms for the other).
- At rate 4 it swapped B's idle vl for qwen 4–5 s into phase 0 (unload 0.2 s, load 1.1–2.7 s).
  Phase 0 p95 dropped 65%.
- **The swap back was too slow.** It happened ~31 s into phase 1: qwen on B first drained its
  backlog, then had to sit idle for `idle_s` = 20 s. Meanwhile vl ran on 4 slots instead of 8 and
  its backlog dominated the tail. **Net: worse overall p95 than static in this scenario.**
- Bug found: ~1 in 8 runtime loads segfaulted (exit -11) before llama-server started, because
  `preexec_fn` ran Python in a forked multi-threaded process. It hit one v1 run (a 10 s delay
  on the first swap). Fixed with `setpriv --pdeathsig`; 40/40 swaps then succeeded.
- Earlier trial (1024 ctx/slot, discarded): the swap back never happened at all. The hand-made
  starting layout left less free VRAM than the controller's 512 MiB headroom, so the controller
  could never recreate it. The worker now warns at startup when that happens.

## v2: hysteresis sensitivity (`idle-sensitivity`)
`idle_s` trades reaction time against thrashing. Rather than pick the value that wins on the
step-shift workload, measure static / idle_s=20 / idle_s=5 on the step shift AND on oscillating
demand (30 s phases), where short hysteresis should hurt. Rate 4 req/s, 2 reps, order rotated,
segfault fix in place (0 failed loads in 8 dynamic runs).

### Step shift (`idle-step`): qwen 90 s -> vl 90 s
| arm | overall p50 | overall p95 | phase 0 p95 | phase 1 p95 |
|---|---:|---:|---:|---:|
| static | 2146 ms | 7986 ±2726 | 9029 ±4234 | 7927 ±2643 |
| idle_s=20 | **619** | 12466 ±1483 | **1935** ±57 | 13959 ±1464 |
| idle_s=5 | **746** | 8971 ±2262 | **2270** ±354 | 12484 ±2827 |

### Oscillating (`idle-oscillate`): qwen/vl alternating every 30 s, 180 s
| arm | overall p50 | overall p95 | swaps per run |
|---|---:|---:|---:|
| static | 3094 ms | 14124 ±2287 | 0 |
| idle_s=20 | 3974 | 21958 ±5238 | 2 |
| idle_s=5 | 2060 | 14749 ±8057 | 3 |

### What this shows
1. **Adding capacity works.** In the phase where demand rises into an under-provisioned model,
   p95 drops 75–79% (9.0 s -> 1.9–2.3 s), with low variance. The swap itself is fast: unload ~0.2 s,
   load ~1.1 s.
2. **Giving it back is the problem.** The reverse swap waits until the borrowed replica has
   drained its own backlog AND been idle for `idle_s`. By the time it fires, the other model has
   4–51 requests queued (`reason` field in the events). That backlog sets the phase-1 tail.
3. **Overall p95 is not better than static** (step: 9.0 s vs 8.0 s with idle_s=5, inside the noise;
   idle_s=20 is worse in both workloads). Overall *median* improves 65–70% on the step shift.
4. **idle_s=5 did not thrash** under 30 s oscillation (3 swaps per run, no failures), and it beat
   idle_s=20 on every metric. So 20 s was too conservative *here*. But a 5 s idle window on real
   bursty traffic is unproven, and these are 2 reps with large variance.
5. The cause is structural, not a tuning problem: the rule "only evict an *idle* model" means
   swapping back can never be faster than drain + idle_s. A faster design would start draining
   the borrowed replica as soon as the original model backs up (stop routing new requests to it,
   finish in-flight ones), when the borrower has another replica to absorb its traffic. That
   changes the user's "only if idle" rule, so it is a decision for the user, not a silent tweak.
6. Single-GPU caveat: here both models compete for one GPU, so a swap moves batch width, not
   compute. On the real cluster a swap moves a whole machine's capacity, and the gain and the
   cost of a late swap back should both be larger.

Defaults unchanged (idle_s=20) pending that decision.
