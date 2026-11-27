# M3 policy comparison: local-sessions-affinity-prefill1

workers: localhost:50051, localhost:50052 | workload: `bench/workloads/sessions.jsonl` | reps: 3 | git: 66c596d | 2026-11-27 06:34

| users | policy | TTFT p50 | TTFT p95 | TTFT p99 | e2e p95 | req/s | errors | vs round_robin (p95 / p99) | cache hit | follow-up TTFT p50 / p95 | p95 by class |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 8 | round_robin | 255 ±4 | 3360 ±722 | 5410 ±1294 | 14623 | 0.67 | 0 |  | 63% | 223 / 2765 | chat 1882 long 4002 medium 3304 short 3289 |
| 8 | least_loaded | 257 ±9 | 2132 ±256 | 3803 ±198 | 15201 | 0.66 | 0 | -37% / -30% | 64% | 236 / 1639 | chat 625 long 4404 medium 2453 short 1141 |
| 8 | smart_noaffinity | 279 ±11 | 1994 ±83 | 3686 ±182 | 13938 | 0.68 | 0 | -41% / -32% | 63% | 246 / 1556 | chat 756 long 5948 medium 2248 short 1081 |
| 8 | smart | 197 ±18 | 1568 ±174 | 3356 ±497 | 13188 | 0.73 | 0 | -53% / -38% | 77% | 181 / 698 | chat 787 long 3926 medium 2257 short 879 |
| 16 | round_robin | 7360 ±971 | 52714 ±1378 | 61085 ±1378 | 67454 | 0.56 | 0 |  | 28% | 7147 / 52816 | chat 42902 long 56913 medium 53934 short 46619 |
| 16 | least_loaded | 8828 ±1043 | 37327 ±2296 | 45719 ±4924 | 52399 | 0.58 | 0 | -29% / -25% | 32% | 8552 / 37824 | chat 27838 long 42410 medium 38865 short 30228 |
| 16 | smart_noaffinity | 8727 ±972 | 35214 ±1346 | 43752 ±6179 | 51649 | 0.58 | 0 | -33% / -28% | 33% | 8310 / 35383 | chat 27123 long 39029 medium 40411 short 29610 |
| 16 | smart | 7688 ±605 | 36176 ±1031 | 42182 ±2606 | 52110 | 0.60 | 0 | -31% / -31% | 37% | 7229 / 36179 | chat 26532 long 40429 medium 37676 short 33758 |
