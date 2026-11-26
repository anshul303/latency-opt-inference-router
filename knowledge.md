# knowledge.md

Things learned the hard way while building this, kept so they aren't relearned.
Each entry: the fact, and where the evidence is. Add to it whenever something
surprises you. Wrong entries get corrected, not deleted silently.

## llama.cpp / llama-server (b12774)
- **Overflowing a unified KV pool fails the whole batch.** Four concurrent long
  prompts that don't fit in `--kv-unified -c 16384` all return 500 "Context size has
  been exceeded", not just the one that didn't fit. Admit by tokens, not slots.
  (`results/context/NOTES.md` §1)
- **Without `--kv-unified`, `-c` is split evenly across `-np` slots**: 4 slots x 4k means
  no request can exceed 4k, even when 3 slots are idle.
- **Prompt cache works and is reported per request**: `timings.cache_n` (tokens reused)
  vs `timings.prompt_n` (tokens computed). A 17k-token prefix: 3.2 s cold -> 0.43 s cached.
  (`results/context/NOTES.md` §2)
- **`--cache-ram N` keeps evicted prompt states in host RAM**: restore took 1.2 s vs
  3.9 s recompute. It failed once and then succeeded on retry. ~1.06 GB per 17k-token
  state at q8_0 KV.
- **Embedding context is expensive**: inputs run in one non-causal micro-batch (`--ubatch-size`
  = per-slot ctx), so the compute buffer grows with it. qwen3-embedding-0.6b (2 slots): ~1.3 GiB at 2048, 1892 MiB at 4096,
  3092 MiB at 8192. Chat pools are cheap by comparison: qwen3-1.7b with a 32k q8_0 pool = 3292 MiB
  (the estimate from the f16 profile rescaled to q8_0 said ~3250).
- **q8_0 KV costs 0.576x of f16, not its 34/64 = 0.531 byte ratio**: qwen3-1.7b pools of
  24k / 32k tokens took 2776 / 3292 MiB. Before calibrating, the estimate was 3–4% low,
  the dangerous direction for admission checks.
- **A starting layout over the headroom also breaks cache resets**: unload+reload of a model is
  refused if the layout only fit by ignoring the 512 MiB headroom (two 32k workers: 7706 of 8188
  MiB). Size rehearsals so a reload fits.
- KV cost for qwen3-1.7b: ~112 KiB/token at f16 (448 MiB per 4k), about half at q8_0.
  A quantized V cache needs flash attention (`-fa on`).
- `--reasoning-format deepseek` puts thinking into `reasoning_content` for most templates;
  phi4-mini-reasoning still emits `<think>` in `content` (hence ThinkSplitter). Never split
  text that llama.cpp already parsed: it labels the answer as reasoning.
- Spawning llama-server with `preexec_fn` from a multithreaded Python process segfaulted
  (-11) in about 1 of 8 loads. `setpriv --pdeathsig TERM --` fixed it (40/40). (commit 787b48e)
- Ollama silently offloaded to CPU / evicted: TTFT went 150 ms -> 9.4 s. Hence llama.cpp.

- **A busy slot can hold cells nobody reserved.** A slot that takes a new task keeps its previous
  prompt (or a RAM-cache state it restored) until its own prefill starts, and prefills are batched
  in slot-id order, so a long prefill on slot 0 can delay that for seconds. Token admission then
  undercounts and the pool overflows (all requests in the batch fail). Fixed by allowing one
  request in prefill at a time. Idle slots are fine: they're saved and cleared when a task starts.
  (`results/context/NOTES.md` §4, `bench/probes/stale_slot.py`; reading the llama.cpp source beat
  guessing: my first probe didn't reproduce because it put the long prompt on the higher slot.)

- When a task awaiting a future is cancelled, asyncio cancels that future too. A FIFO
  admission queue must therefore drop done futures at its head *before* checking fit,
  or a cancelled big request blocks the queue (caught by tests/test_admission.py).

## Measurement traps
- Synthetic "N-token" filler text isn't N tokens: random `wNNNN` words came out ~3x longer.
  Read `prompt_n` from the server; don't trust your own estimate.
- Time thinking benchmarks from slot acquisition, not request send, or queueing pollutes TTFA.
- On one GPU, a second "node" adds batch width, not hardware. Local runs are rehearsals.
- A starting layout must itself respect the placement headroom, or the controller can
  never restore it (first placement trial at 1024 ctx). (`results/placement/NOTES.md`)
- Router-measured TTFT matched loadgen's client-side TTFT on loopback (p95 1280 ms both),
  so the dashboard's numbers are trustworthy locally. Over Tailscale they exclude the
  client's own network hop.
- Closed-loop loadgen stops after `--requests` (default 40); `--duration` is open-loop only.

## Shell / tooling
- `pkill -f <pattern>` matches the shell running the pkill (exit 144 kills your own
  command). Always bracket a character: `pkill -f "[b]in/infer-worker"`, `"[h]eadless"`.
- Headless Chrome `--screenshot` never finishes on a page holding an SSE stream. Use
  Playwright with the installed Chrome, without touching the project:
  `uv run --no-project --with playwright python shot.py` and `launch(channel="chrome")`.
- A background process launched over ssh with captured pipes keeps the ssh call open.
  Redirect to a file and `< /dev/null` (scripts/cluster.py uses DEVNULL).
- `config/settings.json` writes from the dashboard keep each value's existing type
  (3.0 stays 3.0), so a no-op save doesn't create a git diff.

## Cluster
- 4060 (`rakshit@anshul-tuf`): USB Wi-Fi, ~600 ms Tailscale RTT; it pollutes TTFT. Note it in results.
- Mac (`anshul-mac`): a friend's machine. Everything stays in `~/infer-router` (env in `.env.sh`):
  no sudo, no settings, no shell rc edits. Use `caffeinate -i` (cluster.py keep_awake).
  Jitter 5–322 ms on the LAN path; it was on battery during the first runs.
- The first 2-node run was cut off at 8/36 by sleep/reboot; compare_policies.py is now resumable.
- gRPC and the HTTP API have no auth: bind to Tailscale IPs or loopback only.
