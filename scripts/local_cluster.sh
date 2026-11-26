#!/usr/bin/env bash
# Local "dress rehearsal" of a heterogeneous cluster on ONE GPU.
#   big  : small model with 4 batch slots (like a 4070/M5)
#          BIG_EXTRA="--model chat.medium=gemma3-4b@2" adds a medium model
#   weak : small model with 1 slot                     (like the 4 GB 3050)
# Both share this GPU, so absolute numbers are NOT cluster results -- this
# only exercises the policies against unequal capacity before the real M4 run.
# Stop with: scripts/local_cluster.sh stop
set -euo pipefail
cd "$(dirname "$0")/.."
if [ "${1:-}" = "stop" ]; then pkill -TERM -f "[i]nfer-worker --node-id local-" || true; exit 0; fi
CTX=2048
uv run infer-worker --node-id local-big  --port 50051 --ctx-per-slot $CTX \
  --model chat.small=qwen3-1.7b@4 ${BIG_EXTRA:-} > /tmp/local-big.log 2>&1 &
until grep -q "worker local-big on" /tmp/local-big.log; do sleep 1; done
uv run infer-worker --node-id local-weak --port 50052 --ctx-per-slot $CTX \
  --model chat.small=qwen3-1.7b@1 > /tmp/local-weak.log 2>&1 &
until grep -q "worker local-weak on" /tmp/local-weak.log; do sleep 1; done
grep -h "ready on" /tmp/local-big.log /tmp/local-weak.log | cut -c25-
nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader 2>/dev/null || true
