"""llama.cpp backend: one `llama-server` process per model.

Why one process per model (vs Ollama's single daemon juggling models):
  * Memory is fixed and visible: weights + KV cache for exactly `parallel`
    slots are allocated at startup. Nothing gets silently evicted or
    offloaded to CPU (the Ollama problem we measured: 150 ms -> 9.4 s TTFT).
  * Batching is explicit: `--parallel N` gives N slots; llama-server runs
    *continuous batching* -- whenever >1 request is in flight, each decode
    step advances all of them in one forward pass, and new requests join the
    batch between steps instead of waiting for the batch to finish.
  * Every model process has its own PID, so NVML reports its exact VRAM.
  * Swapping models (dynamic placement) = stop one process, start another.

Each runner owns a semaphore sized to its slot count, so requests beyond N
wait in *our* queue (visible to the router) rather than inside llama-server.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import signal
import socket
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx

log = logging.getLogger("llama")

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_MODELS_DIR = Path(os.environ.get(
    "INFER_ROUTER_MODELS", Path.home() / ".local/share/infer-router/models"))
DEFAULT_LLAMA_SERVER = Path(os.environ.get(
    "LLAMA_SERVER", Path.home() / ".local/share/infer-router/llama.cpp/current/bin/llama-server"))
EWMA_ALPHA = 0.2


def load_catalog() -> dict:
    data = json.loads((REPO_ROOT / "config/models.json").read_text())
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _die_with_parent() -> None:
    """Runs in the child before exec (Linux only): the kernel sends SIGTERM to
    llama-server if the worker dies for any reason -- even SIGKILL or a crash --
    so a dead worker can never leave orphan servers holding GPU memory."""
    import ctypes
    PR_SET_PDEATHSIG = 1
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(PR_SET_PDEATHSIG, signal.SIGTERM)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class ModelSpec:
    name: str              # catalog name, e.g. "qwen3-1.7b"
    path: Path
    mmproj: Path | None
    thinking: bool
    parallel: int          # batch slots
    ctx_per_slot: int      # context tokens available to each request

    @classmethod
    def from_catalog(cls, name: str, parallel: int, ctx_per_slot: int,
                     models_dir: Path = DEFAULT_MODELS_DIR) -> ModelSpec:
        spec = load_catalog()[name]
        d = models_dir / spec["repo"].replace("/", "__")
        path = d / spec["file"]
        if not path.exists():
            raise SystemExit(f"missing {path}; run: uv run python scripts/fetch_models.py {name}")
        mm = d / spec["mmproj"] if "mmproj" in spec else None
        return cls(name, path, mm, bool(spec.get("thinking")), parallel, ctx_per_slot)


class LlamaRunner:
    """Owns one llama-server subprocess and the request queue in front of it."""

    def __init__(self, spec: ModelSpec, binary: Path = DEFAULT_LLAMA_SERVER) -> None:
        self.spec = spec
        self.binary = binary
        self.port = free_port()
        self.proc: asyncio.subprocess.Process | None = None
        self.state = "stopped"     # stopped | loading | ready | draining
        self.active = 0
        self.queued = 0
        self.ewma_tps = 0.0
        self.load_ms = 0.0
        self._slots = asyncio.Semaphore(spec.parallel)
        self._http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}",
                                       timeout=httpx.Timeout(10.0, read=None))
        self._log_file = None

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    def command(self) -> list[str]:
        s = self.spec
        cmd = [str(self.binary), "-m", str(s.path),
               "--host", "127.0.0.1", "--port", str(self.port),
               "--n-gpu-layers", "999",            # everything on GPU
               "--parallel", str(s.parallel),      # batch slots
               "--ctx-size", str(s.ctx_per_slot * s.parallel),  # total KV, split per slot
               "--jinja",                          # model's own chat template
               "--metrics", "--slots", "--no-webui"]
        if s.mmproj:
            cmd += ["--mmproj", str(s.mmproj)]
        return cmd

    async def start(self, timeout_s: float = 180) -> None:
        self.state = "loading"
        t0 = time.perf_counter()
        log_path = Path(f"/tmp/llama-{self.spec.name}-{self.port}.log")
        self._log_file = open(log_path, "wb")
        self.proc = await asyncio.create_subprocess_exec(
            *self.command(), stdout=self._log_file, stderr=asyncio.subprocess.STDOUT,
            preexec_fn=_die_with_parent if sys.platform.startswith("linux") else None)
        while time.perf_counter() - t0 < timeout_s:
            if self.proc.returncode is not None:
                raise RuntimeError(f"llama-server for {self.spec.name} exited; see {log_path}")
            try:
                if (await self._http.get("/health")).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.2)
        else:
            raise TimeoutError(f"{self.spec.name} not healthy after {timeout_s}s; see {log_path}")
        # One real token: absorbs first-pass GPU setup (cold start we measured).
        async for _ in self.generate("hi", 1):
            pass
        self.load_ms = (time.perf_counter() - t0) * 1000
        self.state = "ready"
        log.info("%s ready on :%d (pid %d, parallel=%d, ctx/slot=%d) in %.1fs",
                 self.spec.name, self.port, self.pid, self.spec.parallel,
                 self.spec.ctx_per_slot, self.load_ms / 1000)

    async def stop(self) -> None:
        self.state = "stopped"
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 10)
            except asyncio.TimeoutError:
                self.proc.kill()
        if self._log_file:
            self._log_file.close()
        await self._http.aclose()

    async def generate(self, prompt: str, max_tokens: int,
                       images: list[bytes] | None = None) -> AsyncIterator[dict]:
        """Yields {"text": str} chunks, then {"done": True, "tokens": int, "tps": float}."""
        content: str | list = prompt
        if images:
            content = [{"type": "text", "text": prompt}] + [
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + base64.b64encode(b).decode()}}
                for b in images]
        body = {"messages": [{"role": "user", "content": content}],
                "max_tokens": max_tokens, "stream": True}
        if self.spec.thinking:
            # Qwen3's template honours enable_thinking=False -> no hidden <think> phase.
            body["chat_template_kwargs"] = {"enable_thinking": False}

        tokens, tps = 0, 0.0
        async with self._http.stream("POST", "/v1/chat/completions", json=body) as r:
            if r.status_code != 200:
                raise RuntimeError(f"llama-server {r.status_code}: {(await r.aread())[:300]!r}")
            async for line in r.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    break
                d = json.loads(data)
                for ch in d.get("choices", []):
                    text = (ch.get("delta") or {}).get("content")
                    if text:
                        yield {"text": text}
                t = d.get("timings")
                if t:  # final chunk carries server-side timings
                    tokens = int(t.get("predicted_n", 0))
                    tps = float(t.get("predicted_per_second", 0.0))
        if tokens and tps:
            self.ewma_tps = tps if self.ewma_tps == 0 else (
                EWMA_ALPHA * tps + (1 - EWMA_ALPHA) * self.ewma_tps)
        yield {"done": True, "tokens": tokens, "tps": tps}

    async def acquire(self) -> None:
        self.queued += 1
        try:
            await self._slots.acquire()
        finally:
            self.queued -= 1
        self.active += 1

    def release(self) -> None:
        self.active -= 1
        self._slots.release()
