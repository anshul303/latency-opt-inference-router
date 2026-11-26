# Latency-Optimized Inference Router

A gRPC router for a small cluster of mixed local GPUs (RTX 3050 / 4060 / 4070, Apple M5).
Clients pick a model (`ListModels` lists what the cluster serves: chat, vision, thinking,
embedding). The router sends each request to the replica of that model that will produce
the first token soonest, using live per-model queue depth, batch-slot capacity, measured
decode speed and VRAM headroom.

```
client ──gRPC (model=X)──▶ router ──policy: best replica of X──▶ worker ──▶ llama-server (per model)
                   ▲                                       │
                   └──── WatchStatus telemetry stream ◀────┘   (VRAM, slots, queue, tok/s)
```

## Status
| Milestone | State |
|---|---|
| M1 worker: streaming gRPC, telemetry, NVML VRAM probe | done |
| M2 router: 3 policies, retry, per-request routing time | done |
| Client-selected models, ListModels, embeddings, thinking (TTFT vs TTFA) | done |
| Backend switch Ollama → llama.cpp, batching sweet-spot profiler | done |
| M3 policy comparison under identical workloads | done (single-GPU rehearsal) |
| Placement controller (swap idle models for overloaded ones) | planned |
| Dashboard | planned |
| M4 real 4-machine run over Tailscale | planned |

## Measured so far (RTX 4070 Laptop, single node)
| What | Result | Source |
|---|---|---|
| Routing decision time | p99 0.077 ms, max 0.23 ms at 16 users | `bench/loadgen.py` |
| Router hop overhead | +0.1 ms TTFT p50 vs direct | `bench/loadgen.py` |
| qwen3-1.7b TTFT, Ollama → llama.cpp | 163 ms → 18 ms | `bench/batching.py`, `profile_node.py` |
| Batching, qwen3-1.7b, B=1 → B=8 | 142 → 597 aggregate tok/s | `profile_node.py` |

## M3 rehearsal (one GPU, two unequal workers; *not* a cluster result)
smart vs round_robin, TTFT p95: −98% at 4 users, −80% at 8, −73% at 16, −64% at 24
(p99 −99/−66/−70/−54%). smart's median is higher from 8 users up. Details and caveats:
`results/m3/local-rehearsal-small/NOTES.md`.

## Thinking models
First answer token after ~10 s (TTFT ~0.1 s); ~1/12 requests never answer in 3000 tokens.
`results/thinking/NOTES.md`.

See `CLAUDE.md` for commands and design notes.
