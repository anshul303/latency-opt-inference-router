#!/usr/bin/env bash
# Regenerate Python gRPC stubs from proto/inference.proto.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=src/infer_router/gen
mkdir -p "$OUT"
uv run python -m grpc_tools.protoc -Iinfer_router/gen=proto \
  --python_out=src --grpc_python_out=src --pyi_out=src proto/inference.proto
touch "$OUT/__init__.py"
echo "generated stubs in $OUT"
