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
demand (30 s phases), where short hysteresis should hurt. Results below.
