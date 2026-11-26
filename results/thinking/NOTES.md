# Thinking models: cost and sampling (RTX 4070 Laptop, 2026-11-26)

`bench/thinking.py`, 12 short arithmetic/logic prompts, budget 3000 tokens, timed from batch-slot
acquisition (no queueing included). qwen3-1.7b at 4 slots (think=True), phi4-mini-reasoning at 2 slots.

| model | sampling | answered | TTFT p50 | TTFA p50 | TTFA max | tokens p50 |
|---|---|---:|---:|---:|---:|---:|
| qwen3-1.7b | llama-server defaults | 11/12 | 100 ms | 9.3 s | 26.8 s | 1355 |
| qwen3-1.7b | model card | 11/12 | 111 ms | 9.6 s | 19.3 s | 1174 |
| phi4-mini-reasoning | llama-server defaults | 12/12 | 122 ms | 12.8 s | 24.2 s | 1102 |
| phi4-mini-reasoning | model card | 11/12 | 129 ms | 10.8 s | 18.5 s | 1015 |

## Findings
1. **Thinking costs ~100x in time-to-first-answer.** First token in ~0.1 s, first *answer* token
   in ~10 s, for questions like "what is 17 × 24". TTFT alone would hide that, so we report TTFA.
2. **Roughly 1 in 12 runs never answers within 3000 tokens.** These are reasoning loops: the model
   keeps re-checking the same sum. Thinking requests need a generous budget and still need a
   fallback.
3. **Sampling made no clear difference at n=12.** I had blamed the loops on generic sampling after
   one bad sample. This test doesn't support that. We keep the model-card settings because the
   vendors recommend them, not because we measured a gain.
4. Earlier run of this script was wrong (0/12 answered, TTFT 12–60 s). Two bugs: the `<think>` splitter
   treated already-parsed answers as reasoning, and timing included queueing. Both are fixed; the
   wrong numbers were overwritten and are not reported anywhere.

Implication for routing: a thinking request holds a batch slot ~10x longer than a plain one, so
`max_tokens` (the budget) is the right service-time estimate for these, not typical output length.
