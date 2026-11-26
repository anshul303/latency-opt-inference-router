# CLAUDE.md

Latency-optimized inference router for a small, mixed-hardware local LLM cluster.
A gRPC **router** sends each request to a **worker** node. Each worker runs one
`llama-server` (llama.cpp) process per model, with continuous batching.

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
src/infer_router/router/     server.py (proxy + retry), policy.py (round_robin|least_loaded|smart),
                             classifier.py (prompt -> tier heuristic), telemetry.py (WatchStatus streams)
bench/                       loadgen.py (closed/open loop), workload.py (seeded request mixes),
                             profile_node.py (batch-size sweet spots), compare_policies.py (M3)
config/models.json           model catalog: pinned GGUF files (HF repo + filename)
config/profiles/<node>.json  per-machine sweet spots produced by profile_node.py
scripts/                     install_llamacpp.sh (pinned b12774), fetch_models.py, local_cluster.sh
omega-design-system/         design system for the dashboard (tokens, guidelines, UI kits)
```

## Commands
```bash
uv sync                                   # deps (Python 3.12)
./scripts/install_llamacpp.sh             # pinned llama.cpp build -> ~/.local/share/infer-router
uv run python scripts/fetch_models.py qwen3-1.7b gemma3-4b qwen3-vl-2b
uv run pytest -q tests                    # policy + classifier unit tests (no GPU needed)

uv run infer-worker --node-id gpu-4070 --profile config/profiles/gpu-4070.json \
    --model chat.small=qwen3-1.7b --model vision=qwen3-vl-2b     # name@N overrides batch slots
uv run infer-router --policy smart --worker localhost:50051 --worker <tailscale-ip>:50051

uv run python bench/profile_node.py --node-id <id> --models <names...>   # add --rescore to re-pick
uv run python bench/loadgen.py --service router --target localhost:50050 --users 16 \
    --tier auto --workload bench/workloads/mixed.jsonl
./scripts/local_cluster.sh [stop]         # 2 unequal workers on one GPU (rehearsal only)
```

## Key design decisions (and why)
- **Routing decision never does network I/O.** Telemetry arrives over server-streaming
  `WatchStatus` and is cached. Measured decision time is p99 ≈ 0.08 ms.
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
- `classifier.py` is a keyword heuristic: **43% accuracy** on the naturally worded holdout
  (`bench/workloads/holdout.jsonl`); it under-routes hard prompts. The synthetic workload
  scores 100% only because it was built with the same keywords. Don't tune on the holdout.
- Local multi-worker runs share one GPU. They are rehearsals, not cluster results.

## Gotchas
- `pkill -f infer-worker` also matches the shell running it; use `pkill -f "[b]in/infer-worker"`.
- Qwen3 is a thinking model; we pass `chat_template_kwargs.enable_thinking=false`.
- The KV cache costs ~448 MiB per slot at 4096 ctx for qwen3-1.7b. Watch the VRAM sum
  when putting several models on one node.

## Git
Commit after each working step. End commit messages with the
`Co-Authored-By` line given by the session.
