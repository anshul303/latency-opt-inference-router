# Context and prompt-cache probes (2026-11-27, RTX 4070 Laptop, llama.cpp b12774)

Single runs (n=1) against a bare llama-server, qwen3-1.7b Q4_K_M,
`-fa on -ctk q8_0 -ctv q8_0 --kv-unified`. These are probes that shape the design,
not benchmark results.

## 1. Overflowing a unified KV pool fails every request in the batch
`bench/probes/kv_overflow.py http://localhost:41999 4 6000`, server `-np 4 -c 16384`.
Four concurrent long prompts (more than 16k tokens in total) into a 16k pool:
```
{'i': 0, 'error': {'code': 500, 'message': 'Context size has been exceeded.', 'type': 'server_error'}}
{'i': 1, ... same}
{'i': 2, ... same}
{'i': 3, ... same}
```
llama-server retries with smaller batches, then sends the error to *all* slots
(`kv_overflow.server.log`). Consequence: the worker must admit by tokens
(committed prompt + max_tokens <= pool), not just by free slot count.
Memory: 2260 MiB for the process at 16k pool (q8_0 KV).

## 2. Prompt cache: VRAM hits, eviction, RAM restore
`bench/probes/prompt_cache.py http://localhost:41999`, server `-np 2 -c 32768`.
The "6000-token" documents are really ~17.4k tokens (synthetic words tokenize to more than 1 token each).
```
=== --cache-ram 0
A cold                             prompt_n=17355 cache_n=    0 hit=0% prefill=   2710 ms  wall=  3151 ms
A again (same prompt)              prompt_n=    1 cache_n=17354 hit=100% prefill=     30 ms  wall=   426 ms
A + follow-up turn                 prompt_n=   35 cache_n=17351 hit=100% prefill=     37 ms  wall=   472 ms
other doc 2                        prompt_n=17355 cache_n=    0 hit=0% prefill=   3113 ms  wall=  3715 ms
other doc 3                        prompt_n=17351 cache_n=    0 hit=0% prefill=   3248 ms  wall=  3652 ms
other doc 4                        prompt_n=17356 cache_n=    0 hit=0% prefill=   3143 ms  wall=  3748 ms
A after eviction from slots        prompt_n=17355 cache_n=    0 hit=0% prefill=   3329 ms  wall=  3927 ms
=== --cache-ram 4096
A cold                             prompt_n=17355 cache_n=    0 hit=0% prefill=   2886 ms  wall=  3303 ms
A again (same prompt)              prompt_n=    1 cache_n=17354 hit=100% prefill=     28 ms  wall=   459 ms
A + follow-up turn                 prompt_n=   33 cache_n=17351 hit=100% prefill=     33 ms  wall=   400 ms
other doc 2                        prompt_n=17355 cache_n=    0 hit=0% prefill=   2913 ms  wall=  3672 ms
other doc 3                        prompt_n=17351 cache_n=    0 hit=0% prefill=   2713 ms  wall=  3454 ms
other doc 4                        prompt_n=17356 cache_n=    0 hit=0% prefill=   2716 ms  wall=  3469 ms
A after eviction from slots        prompt_n=    4 cache_n=17351 hit=100% prefill=     35 ms  wall=  1199 ms
```
- A cached 17k prefix: wall 3.2 s -> 0.43 s. Multi-turn follow-ups hit fully.
- Evicted from slots: recomputed (3.9 s) without a RAM cache; restored from RAM (1.2 s) with one.
- The RAM restore failed once ("failed to restore kv cache", state size 1,060,173,884 bytes)
  and succeeded on retry after llama.cpp cleared idle slots (`prompt_cache_cache-ram-4096.server.log`).
- ~1.06 GB per 17k-token state at q8_0, so a 4 GiB RAM cache holds about 3 such prompts.

Implication for routing: a follow-up sent to the machine holding the conversation's
prefix is roughly 8x faster here than a cold one. Cache affinity is a routing
decision; hit rate is measurable per request from `cache_n` / `prompt_n`.

## 3. Token admission in the worker (after the fix)
`bench/probes/admission.py http://127.0.0.1:8080 4 3600` through router + worker,
qwen3-1.7b, 4 slots, one 32k q8_0 pool. Each prompt is ~20.8k tokens, so only one
fits at a time. Raw: `admission_4x.jsonl`.
```
i=3 queue     9.7 ms  TTFT  3611 ms  prefill 3582 ms
i=2 queue  4232.0 ms  TTFT  8161 ms  prefill 3566 ms
i=1 queue  8629.7 ms  TTFT 12682 ms  prefill 3657 ms
i=0 queue 13265.1 ms  TTFT 17494 ms  prefill 3838 ms
```
No failures (vs all four failing in §1); requests are admitted FIFO as KV frees up.
Prefill ran at ~5.7k tok/s for a cold 20.8k prompt on the 4070. A 60.9k-token request is rejected up
front: 400 "prompt (60902 tokens) + max_tokens (64) exceeds 'qwen3-1.7b''s limit of 32768".

## 4. Token admission was not enough: leftover cells in a slot that took a new task
The first sessions comparison (`results/m3/local-sessions-affinity`, 16 users, two
workers with 24k pools) still hit 500 "Context size has been exceeded" in 5 of 12
runs at 16 users (1–3 failed requests per run, 9 in total; a failed turn also ends its
session, hence 260–266 requests instead of 269), although admission kept prompt + max_tokens of live requests
within the pool. In every case the slots held more than the pool at failure, e.g.
1233 + 2935 + 6240 + 14322 = 24,730 > 24,576 tokens, with one slot still holding its
*previous* request's 6240 tokens and no prompt progress for its new one.
(Filtered server logs: `stale_slot_logs/`.)

Why, from the llama.cpp b12774 source (`tools/server/server-context.cpp`):
- idle slots are saved to the RAM cache and cleared when a new task starts
  (`cache_idle_slots`, on by default), but only *idle* ones;
- a slot that has taken a task keeps its old cells, or a state restored from the RAM
  cache, until its own prompt processing begins and trims it to the shared prefix;
- pending prompts are batched in slot-id order, and a full batch skips the remaining
  slots, so a long prefill on slot 0 postpones slot 3's trimming for seconds.

Reproduction (`bench/probes/stale_slot.py`, 2 slots, 8k pool, slots pinned): A (5k
tokens) finishes on slot 1; then B (400 tokens) on slot 1 and C (6k) on slot 0. Live
need 6.4k < 8k, yet both fail with 500. Same with the long prompt on slot 1: both
succeed. Without A: both succeed.

Fix: the worker lets one request at a time be in prompt processing per model
(released at its first token), so a new prompt is always first in the next batch.
Raw probe output: `stale_slot.txt` (run twice, same result both times).

Effect, same matrix rerun after the fix (`results/m3/local-sessions-affinity-prefill1`,
3 reps each, mean ± sd across reps):

| users | policy | errors before → after | TTFT p50 before → after | TTFT p95 before → after |
|---:|---|---|---|---|
| 8 | round_robin | 0 → 0 | 283 → 255 | 3373 ±1057 → 3360 ±722 |
| 8 | least_loaded | 0 → 0 | 286 → 257 | 2134 → 2132 |
| 8 | smart_noaffinity | 0 → 0 | 293 → 279 | 2130 → 1994 |
| 8 | smart | 0 → 0 | 208 → 197 | 1804 → 1568 |
| 16 | round_robin | 3 → 0 | 7340 → 7360 | 43500 ±7035 → 52714 ±1378 |
| 16 | least_loaded | 5 → 0 | 8136 → 8828 | 39473 → 37327 |
| 16 | smart_noaffinity | 1 → 0 | 7792 → 8727 | 38439 → 35214 |
| 16 | smart | 0 → 0 | 8399 → 7688 | 36461 → 36176 |

Errors: 9 in 5 of 12 runs → 0 in 12. No consistent latency cost from serializing
prefills: changes go both ways and mostly sit within the rep-to-rep spread. The one
large move (round_robin p95 at 16 users, +21%) is from a run whose "before" sd was
7 s; and before, failed turns ended sessions early, which removed load, so "before"
at 16 users is slightly flattered. smart's 0 errors before the fix is not evidence
of anything (n = 3 runs, errors were rare for every policy).
