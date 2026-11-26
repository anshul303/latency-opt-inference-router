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
