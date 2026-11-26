#!/usr/bin/env bash
# Install a pinned, prebuilt llama.cpp (llama-server, llama-bench) for this machine.
# Every node runs the same build so benchmark differences come from hardware, not code.
#   Linux x86_64 + NVIDIA -> CUDA 13.5 build (+ bundled CUDA runtime; needs driver >= 580)
#   Linux x86_64, no GPU  -> CPU build
#   macOS arm64           -> Metal build
set -euo pipefail
TAG="${LLAMA_CPP_TAG:-b12774}"   # == release v1.1.0
ROOT="${LLAMA_CPP_HOME:-$HOME/.local/share/infer-router/llama.cpp}"
DEST="$ROOT/$TAG"
BASE="https://github.com/ggml-org/llama.cpp/releases/download/$TAG"

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    if command -v nvidia-smi >/dev/null 2>&1; then
      ASSETS=("llama-$TAG-bin-ubuntu-cuda-13.5-x64.tar.gz" "cudart-llama-$TAG-bin-ubuntu-cuda-13.5-x64.tar.gz")
    else
      ASSETS=("llama-$TAG-bin-ubuntu-x64.tar.gz")
    fi ;;
  Darwin-arm64) ASSETS=("llama-$TAG-bin-macos-arm64.tar.gz") ;;
  *) echo "unsupported platform $(uname -sm)"; exit 1 ;;
esac

if [ -x "$DEST/bin/llama-server" ]; then
  echo "already installed: $DEST/bin/llama-server"; exit 0
fi
# curl if present, else wget (a fresh Ubuntu may have only one of them)
fetch() {
  if command -v curl >/dev/null 2>&1; then curl -fL --progress-bar -o "$2" "$1"
  else wget -q --show-progress -O "$2" "$1"; fi
}
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
mkdir -p "$DEST/bin"
for a in "${ASSETS[@]}"; do
  echo "downloading $a"
  fetch "$BASE/$a" "$TMP/$a"
  mkdir -p "$TMP/x"; tar -xzf "$TMP/$a" -C "$TMP/x"
done
# Archives nest files in a top-level dir; flatten all binaries + shared libs into bin/.
find "$TMP/x" -type f \( -name 'llama-*' -o -name '*.so*' -o -name '*.dylib' -o -name '*.metal' \) \
  -exec cp -P {} "$DEST/bin/" \;
find "$TMP/x" -type l -exec cp -P {} "$DEST/bin/" \;
chmod +x "$DEST/bin"/llama-* || true
ln -sfn "$DEST" "$ROOT/current"
"$DEST/bin/llama-server" --version 2>&1 | tail -2
echo "installed: $ROOT/current/bin/llama-server"
