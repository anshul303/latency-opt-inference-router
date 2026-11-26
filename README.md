# Latency-Optimized Inference Router

A gRPC router for a small cluster of mixed local GPUs (RTX 3050 / 4060 / 4070, Apple M5).
It sends each prompt to a model tier by complexity, then to the node that will produce
the first token soonest. That choice uses live per-model queue depth, batch-slot
capacity, measured decode speed, and VRAM headroom.

```
client ──gRPC──▶ router ──classify──▶ tier ──policy──▶ worker node ──▶ llama-server (per model)
                   ▲                                       │
                   └──── WatchStatus telemetry stream ◀────┘   (VRAM, slots, queue, tok/s)
```

## Status
| Milestone | State |
|---|---|
| M1 worker: streaming gRPC, telemetry, NVML VRAM probe | done |
| M2 router: classifier, 3 policies, retry, per-request routing time | done |
| Backend switch Ollama → llama.cpp, batching sweet-spot profiler | done |
| M3 policy comparison under identical workloads | in progress |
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

See `CLAUDE.md` for commands and design notes.
