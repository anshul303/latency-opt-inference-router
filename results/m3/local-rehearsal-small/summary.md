# M3 policy comparison: local-rehearsal-small

workers: localhost:50051, localhost:50052 | workload: `bench/workloads/mixed.jsonl` | reps: 3 | git: 65e6d64 | 2026-11-26 19:45

| users | policy | TTFT p50 | TTFT p95 | TTFT p99 | e2e p95 | req/s | vs round_robin (p95 / p99) | p95 by class |
|---:|---|---:|---:|---:|---:|---:|---:|---|
| 4 | round_robin | 56 ±7 | 3655 ±94 | 6577 ±509 | 5468 | 1.69 |  | easy 3631 hard 4590 medium 3748 |
| 4 | least_loaded | 45 ±2 | 4153 ±307 | 7012 ±925 | 6474 | 1.79 | +14% / +7% | easy 4188 hard 4338 medium 2970 |
| 4 | smart | 39 ±3 | 77 ±4 | 96 ±10 | 4187 | 2.55 | -98% / -99% | easy 82 hard 72 medium 80 |
| 8 | round_robin | 145 ±109 | 10144 ±986 | 10771 ±1299 | 10953 | 1.76 |  | easy 10370 hard 8968 medium 10426 |
| 8 | least_loaded | 70 ±6 | 6984 ±30 | 9633 ±1198 | 9588 | 2.41 | -31% / -11% | easy 6735 hard 7604 medium 9348 |
| 8 | smart | 884 ±44 | 2044 ±51 | 3696 ±126 | 6477 | 2.93 | -80% / -66% | easy 2112 hard 3696 medium 2796 |
| 16 | round_robin | 1812 ±29 | 20993 ±510 | 21998 ±510 | 21837 | 1.94 |  | easy 21687 hard 17329 medium 20182 |
| 16 | least_loaded | 1808 ±176 | 11417 ±1389 | 13088 ±2147 | 12671 | 2.93 | -46% / -41% | easy 11886 hard 9933 medium 11609 |
| 16 | smart | 3256 ±294 | 5643 ±261 | 6535 ±907 | 8865 | 3.17 | -73% / -70% | easy 5646 hard 6100 medium 5711 |
| 24 | round_robin | 3243 ±75 | 23048 ±81 | 24000 ±275 | 23838 | 2.14 |  | easy 23509 hard 20269 medium 22077 |
| 24 | least_loaded | 3554 ±190 | 13692 ±723 | 16353 ±1947 | 14807 | 3.16 | -41% / -32% | easy 13997 hard 13001 medium 13985 |
| 24 | smart | 5346 ±148 | 8293 ±202 | 10978 ±1742 | 10767 | 3.32 | -64% / -54% | easy 8444 hard 8270 medium 8401 |
