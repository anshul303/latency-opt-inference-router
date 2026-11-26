# Aborted: first two-machine run (2026-11-26 22:32)

RTX 4070 (4 slots, localhost) + M5 MacBook Air (8 slots, over Tailscale Wi-Fi, battery, Low Power
Mode off), qwen3-1.7b, `bench/compare_policies.py --users 4 8 16 24 --reps 3`.

Stopped after 8 of 36 runs (all at 4 users) when the driving session ended, not because
of a worker or network failure (0 errors). Kept for the record; not combined with the re-run.
At 4 users (12 slots, no queueing) TTFT p95 was 73–91 ms for every policy: there is
nothing for a routing policy to fix when nobody waits.
