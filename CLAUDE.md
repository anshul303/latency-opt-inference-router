# CLAUDE.md

Latency-optimized inference router for a small, mixed-hardware local LLM cluster.
The **client picks the model** (by catalog id; `Router.ListModels` is the `/v1/models`
equivalent). The gRPC **router** picks which **replica** of that model serves it. Each worker
runs one `llama-server` (llama.cpp) process per model, with continuous batching.
Model kinds: chat (optionally vision, thinking-hybrid, thinking-always) and embedding.

## Ground rules
- **Every number must come from a script in this repo**, with its raw output kept
  (`results/`). Never tune code or thresholds just to hit a target number. Report
  regressions and dead ends as plainly as wins.
- Keep **routing gains** (node selection) separate from **engine gains** (batching,
  switching backends) when reporting results. They are different claims.
- Model choices are limited to models released by Dec 2025 (see `config/models.json`).
- Explain *why* in code comments. This codebase is also a learning resource.

## Layout
```
proto/inference.proto        gRPC contract (Worker + Router services). Regenerate: scripts/gen_proto.sh
src/infer_router/gen/        generated stubs; do not edit
src/infer_router/worker/     server.py (gRPC + telemetry), llama_backend.py (llama-server per model),
                             gpu_probe.py (NVML / Apple unified memory / RAM)
src/infer_router/router/     server.py (ListModels, Generate/Embed proxy + retry),
                             policy.py (round_robin|least_loaded|smart), telemetry.py (WatchStatus streams),
                             placement.py (add/replace replicas), http_api.py (OpenAI-compatible /v1 +
                             dashboard /api), dashboard/ (static page on omega-design-system tokens)
bench/                       loadgen.py (closed/open loop, multi-turn sessions), workload.py,
                             make_workloads.py (longdoc/docqa/sessions over workloads/corpus.txt),
                             probes/ (one-off llama.cpp behaviour checks),
                             profile_node.py (batch-size sweet spots), compare_policies.py (M3),
                             thinking.py (TTFT vs TTFA, sampling)
config/models.json           model catalog: pinned GGUF files (HF repo + filename)
config/profiles/<node>.json  per-machine sweet spots produced by profile_node.py
scripts/                     install_llamacpp.sh (pinned b12774), fetch_models.py, local_cluster.sh
omega-design-system/         design system for the dashboard (tokens, guidelines, UI kits)
```

## Commands
```bash
uv sync                                   # deps (Python 3.12)
./scripts/install_llamacpp.sh             # pinned llama.cpp build -> ~/.local/share/infer-router
uv run python scripts/fetch_models.py qwen3-1.7b qwen3-vl-2b qwen3-embedding-0.6b
uv run pytest -q tests                    # policy + think-splitter unit tests (no GPU needed)

uv run infer-worker --node-id rtx4070 --profile config/profiles/rtx4070.json \
    --model qwen3-1.7b --model qwen3-vl-2b@1 --model qwen3-embedding-0.6b   # @N = batch slots
uv run python scripts/smoke_tasks.py      # via router: ListModels + every capability + error paths
uv run infer-router --policy smart --worker localhost:50051 --worker <tailscale-ip>:50051 \
    --http-port 8080                      # dashboard http://127.0.0.1:8080, OpenAI API /v1/*

uv run python bench/profile_node.py --node-id <id> --models <names...>   # add --rescore to re-pick
uv run python bench/loadgen.py --service router --target localhost:50050 --users 16 \
    --model qwen3-1.7b --workload bench/workloads/mixed.jsonl   # or --model-map easy=...,hard=...
                                          # --think (hybrid models), --embed N (embedding models)
./scripts/local_cluster.sh [stop]         # 2 unequal workers on one GPU (rehearsal only)

# real cluster (machines in config/cluster.json, gitignored; see cluster.example.json)
uv run python scripts/cluster.py status | sync | up | down [node...]
uv run python scripts/cluster.py profile <node> <models...>   # profile remotely, copy back
uv run python bench/compare_policies.py $(uv run python scripts/cluster.py workers) \
    --model qwen3-1.7b --tag <tag>        # resumable: re-run the same command after an interruption
```

## Key design decisions (and why)
- **Routing decision never does network I/O.** Telemetry arrives over server-streaming
  `WatchStatus` and is cached. Measured decision time: p99 ≈ 0.08 ms for short prompts,
  ~0.5–0.6 ms for 16k-token prompts (the prefix hashing scales with prompt length).
- **Long context: one shared KV pool per chat model** (`--kv-unified`, q8_0, 32k by default in
  `config/settings.json` "context"). The worker counts exact prompt tokens and admits by
  slot AND pool room (FIFO), because overflowing the pool fails every request in the batch.
- **Cache-aware routing:** the router hashes each conversation in 256-char blocks and
  remembers which replica saw which prefix (`router/prefix.py`); `smart` charges only the
  uncached part of the prompt at that replica's measured prefill speed.
  `smart_noaffinity` is the same without the cache term, to measure affinity alone.
- **Load is tracked per model, not per node.** Each model has its own batch slots.
  `load = max(telemetry active+queued, router's own in-flight count)` covers telemetry lag.
- **The worker owns the queue** (a semaphore sized to the batch slots), so queue depth is
  visible and exact, not hidden inside the engine.
- **Batch-size sweet spot** = highest aggregate tok/s where each request still gets ≥60% (configurable in `config/settings.json`)
  of single-request speed and the model fits in VRAM (`profile_node.py`).
- **llama.cpp instead of Ollama:** fixed memory per model, no silent eviction or CPU
  offload (we measured 150 ms → 9.4 s TTFT under Ollama), and per-process VRAM via NVML.
- **Worker shutdown:** SIGTERM is handled gracefully, and children get `PR_SET_PDEATHSIG`,
  so a dead worker never leaves `llama-server` processes holding the GPU.

## Known limitations
- Thinking models: first *answer* token takes ~10 s (vs ~0.1 s TTFT) and ~1 in 12 requests
  never answers within 3000 tokens (reasoning loops). Model-card sampling did not measurably
  change that (`results/thinking/NOTES.md`). Report TTFA, not just TTFT, for these.
- No model is ever silently substituted: unknown model -> NOT_FOUND, no ready replica ->
  UNAVAILABLE, wrong kind/capability -> INVALID_ARGUMENT.
- Local multi-worker runs share one GPU. They are rehearsals, not cluster results.
- Friends' machines: touch nothing outside the node's `dir` (the Mac keeps uv, Python, cache,
  llama.cpp and models inside `~/infer-router`; see its `.env.sh`). No sudo, no settings changes.

## Gotchas
**Read `knowledge.md` first**: hard-won facts (llama.cpp KV/cache behaviour, measurement
traps, tooling, cluster quirks). Add to it whenever something surprises you.
- The HTTP API (`--http-port`) can load/unload models and has no auth. It binds to 127.0.0.1
  by default; only ever expose it on the Tailscale interface, never publicly.
- Dashboard numbers come from the router's own request log (`RouterService.recent`), not from
  the workers' estimates. On loopback they matched loadgen's client-side TTFT (p95 1280 ms both).
- `pkill -f infer-worker` also matches the shell running it; use `pkill -f "[b]in/infer-worker"`.
- Qwen3 is hybrid: `enable_thinking` follows the request's `think` flag (default off).
  llama.cpp splits reasoning into `reasoning_content` for most templates; for others (phi4-mini-
  reasoning) `<think>` arrives in `content` and `ThinkSplitter` separates it. Never run the
  splitter over content that llama.cpp already parsed: it will label the answer as reasoning.
- Several models on one 8 GB GPU OOM quickly (qwen3-1.7b + qwen3-vl-2b + phi4 + an embedder
  did not fit at 2048 ctx). Check VRAM before adding models.
- The KV cache costs ~448 MiB per slot at 4096 ctx for qwen3-1.7b. Watch the VRAM sum
  when putting several models on one node.

## Git
Commit after each working step. End commit messages with the
`Co-Authored-By` line given by the session.
