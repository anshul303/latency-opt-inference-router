# M3 policy comparison: local-sessions-affinity

workers: localhost:50051, localhost:50052 | workload: `bench/workloads/sessions.jsonl` | reps: 3 | git: 66f3c39 | 2026-11-27 04:13

| users | policy | TTFT p50 | TTFT p95 | TTFT p99 | e2e p95 | req/s | errors | vs round_robin (p95 / p99) | cache hit | follow-up TTFT p50 / p95 | p95 by class |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 8 | round_robin | 283 ±18 | 3373 ±1057 | 5375 ±791 | 15517 | 0.65 | 0 |  | 62% | 261 / 3354 | chat 1037 long 4641 medium 2927 short 3314 |
| 8 | least_loaded | 286 ±23 | 2134 ±240 | 3770 ±306 | 14254 | 0.65 | 0 | -37% / -30% | 63% | 260 / 1647 | chat 573 long 4097 medium 2095 short 1479 |
| 8 | smart_noaffinity | 293 ±24 | 2130 ±32 | 3970 ±246 | 14684 | 0.67 | 0 | -37% / -26% | 63% | 264 / 1671 | chat 1144 long 3896 medium 2262 short 1189 |
| 8 | smart | 208 ±14 | 1804 ±203 | 3596 ±360 | 13379 | 0.70 | 0 | -47% / -33% | 77% | 185 / 774 | chat 508 long 4027 medium 2340 short 962 |
| 16 | round_robin | 7340 ±1475 | 43500 ±7035 | 53220 ±9671 | 58301 | 0.58 | 1 |  | 33% | 7279 / 43802 | chat 38856 long 51812 medium 44372 short 39385 |
| 16 | least_loaded | 8136 ±833 | 39473 ±816 | 49272 ±616 | 54943 | 0.56 | 2 | -9% / -7% | 34% | 7847 / 40596 | chat 29856 long 48042 medium 41423 short 33545 |
| 16 | smart_noaffinity | 7792 ±396 | 38439 ±2138 | 46699 ±4433 | 52370 | 0.59 | 0 | -12% / -12% | 32% | 7695 / 38681 | chat 24128 long 41815 medium 40241 short 32911 |
| 16 | smart | 8399 ±375 | 36461 ±4152 | 45716 ±5941 | 51588 | 0.60 | 0 | -16% / -14% | 35% | 8093 / 37248 | chat 24746 long 44008 medium 38563 short 31394 |
