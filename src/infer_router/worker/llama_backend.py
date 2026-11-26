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

Two kinds of model:
  chat       /v1/chat/completions, streamed. Thinking models put their
             reasoning in `reasoning_content` (--reasoning-format deepseek),
             separate from the answer in `content`.
  embedding  /v1/embeddings (--embeddings). Not streamed: texts in, vectors out.

Each runner owns a semaphore sized to its slot count, so requests beyond N
wait in *our* queue (visible to the router) rather than inside llama-server.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import shutil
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


def _die_with_parent_prefix() -> list[str]:
    """Command prefix so the kernel sends SIGTERM to llama-server if the worker
    dies for any reason (even SIGKILL or a crash): a dead worker can never leave
    orphan servers holding GPU memory.

    Why `setpriv --pdeathsig` and not Python's preexec_fn + prctl: preexec_fn
    runs Python in the forked child, which is unsafe in a multi-threaded
    process (gRPC runs threads). We measured it: ~1 in 8 runtime model loads
    segfaulted (exit -11) before llama-server printed anything. setpriv is a
    plain binary that sets PR_SET_PDEATHSIG and execs; the flag survives exec.
    """
    if sys.platform.startswith("linux") and shutil.which("setpriv"):
        return ["setpriv", "--pdeathsig", "TERM", "--"]
    return []  # macOS has no PDEATHSIG; graceful SIGTERM handling still applies


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def model_files(name: str, models_dir: Path = DEFAULT_MODELS_DIR) -> list[Path] | None:
    """GGUF files for a catalog model, or None if any is missing on this machine."""
    spec = load_catalog().get(name)
    if spec is None:
        return None
    d = models_dir / spec["repo"].replace("/", "__")
    files = [d / spec["file"]] + ([d / spec["mmproj"]] if "mmproj" in spec else [])
    return files if all(f.exists() for f in files) else None


# Fallback KV estimate when a model hasn't been profiled on this machine:
# qwen3-1.7b measured 448 MiB/slot at 4096 ctx; most of our models are in that
# range or below. Over-estimating only makes the controller more cautious.
KV_GUESS_MIB_PER_4K = 448
RUNTIME_OVERHEAD_MIB = 300   # CUDA context + compute buffers, roughly


def estimate_mib(name: str, parallel: int, ctx_per_slot: int, profile: dict | None) -> float | None:
    """Memory a model would take at `parallel` slots. Measured profile if we
    have one (base + N x kv/slot, from bench/profile_node.py), else file size
    plus a conservative KV guess."""
    if profile and "base_mib" in profile and profile.get("kv_per_slot_mib"):
        kv = profile["kv_per_slot_mib"] * ctx_per_slot / profile.get("ctx_per_slot", 4096)
        return profile["base_mib"] + parallel * kv
    files = model_files(name)
    if files is None:
        return None
    weights = sum(f.stat().st_size for f in files) / 2**20
    kv = 0 if load_catalog()[name].get("kind") == "embedding" else KV_GUESS_MIB_PER_4K
    return weights + RUNTIME_OVERHEAD_MIB + parallel * kv * ctx_per_slot / 4096


class ThinkSplitter:
    """Streaming splitter for answers of the form  [<think>] reasoning </think> answer.

    Text before </think> is reasoning, text after is the answer. The opening
    tag is optional (several templates put it in the prompt, so the model only
    emits the closing one). Tags can be split across stream chunks, so we hold
    back any tail that could be the start of a tag.
    """
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.in_answer = False
        self.buf = ""

    def feed(self, s: str) -> list[dict]:
        if self.in_answer:
            return [{"text": s}]
        self.buf += s
        out = []
        if self.buf.lstrip().startswith(self.OPEN):
            self.buf = self.buf.lstrip()[len(self.OPEN):]
        i = self.buf.find(self.CLOSE)
        if i >= 0:
            reasoning, answer = self.buf[:i], self.buf[i + len(self.CLOSE):].lstrip("\n")
            self.in_answer, self.buf = True, ""
            if reasoning:
                out.append({"reasoning": reasoning})
            if answer:
                out.append({"text": answer})
            return out
        # keep a possible partial tag ("</thi") for the next chunk
        keep = max((k for k in range(1, len(self.CLOSE)) if self.buf.endswith(self.CLOSE[:k])),
                   default=0)
        if len(self.buf) - keep > 0 and not self.OPEN.startswith(self.buf.lstrip()):
            out.append({"reasoning": self.buf[:len(self.buf) - keep]})
            self.buf = self.buf[len(self.buf) - keep:]
        return out

    def flush(self) -> list[dict]:
        # Stream ended without </think>: everything was reasoning (budget ran out).
        out = [{"reasoning": self.buf}] if self.buf and not self.in_answer else []
        self.buf = ""
        return out


@dataclass
class ModelSpec:
    name: str              # catalog id, e.g. "qwen3-1.7b"
    path: Path
    mmproj: Path | None
    kind: str              # "chat" | "embedding"
    thinking: str | None   # None | "hybrid" | "always"
    sampling: dict         # model card's recommended sampling params
    sampling_think: dict   # hybrid models with think=True (empty -> use sampling)
    parallel: int          # batch slots
    ctx_per_slot: int      # context tokens available to each request

    @property
    def capabilities(self) -> list[str]:
        if self.kind == "embedding":
            return ["embedding"]
        caps = ["chat"]
        if self.mmproj:
            caps.append("vision")
        if self.thinking:
            caps.append(f"thinking-{self.thinking}")
        return caps

    @classmethod
    def from_catalog(cls, name: str, parallel: int, ctx_per_slot: int,
                     models_dir: Path = DEFAULT_MODELS_DIR) -> ModelSpec:
        catalog = load_catalog()
        if name not in catalog:
            raise SystemExit(f"unknown model {name!r}; catalog has {sorted(catalog)}")
        spec = catalog[name]
        d = models_dir / spec["repo"].replace("/", "__")
        path = d / spec["file"]
        if not path.exists():
            raise SystemExit(f"missing {path}; run: uv run python scripts/fetch_models.py {name}")
        mm = d / spec["mmproj"] if "mmproj" in spec else None
        return cls(name, path, mm, spec.get("kind", "chat"), spec.get("thinking"),
                   spec.get("sampling", {}), spec.get("sampling_think", {}),
                   parallel, ctx_per_slot)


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
        self.ready_at = 0.0               # monotonic time it became ready
        self.last_busy = time.monotonic()  # last time a request finished or started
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
               "--metrics", "--slots", "--no-webui"]
        if s.kind == "embedding":
            # Embedding inputs are processed in one non-causal pass, so a whole
            # input must fit in a micro-batch.
            cmd += ["--embeddings", "--batch-size", str(s.ctx_per_slot),
                    "--ubatch-size", str(s.ctx_per_slot)]
        else:
            cmd += ["--jinja",                            # model's own chat template
                    "--reasoning-format", "deepseek"]     # thinking -> reasoning_content
        if s.mmproj:
            cmd += ["--mmproj", str(s.mmproj)]
        return cmd

    async def start(self, timeout_s: float = 180) -> None:
        self.state = "loading"
        t0 = time.perf_counter()
        log_path = Path(f"/tmp/llama-{self.spec.name}-{self.port}.log")
        self._log_file = open(log_path, "wb")
        self.proc = await asyncio.create_subprocess_exec(
            *_die_with_parent_prefix(), *self.command(),
            stdout=self._log_file, stderr=asyncio.subprocess.STDOUT)
        while time.perf_counter() - t0 < timeout_s:
            if self.proc.returncode is not None:
                raise RuntimeError(f"llama-server for {self.spec.name} exited with code "
                                   f"{self.proc.returncode}; see {log_path}")
            try:
                if (await self._http.get("/health")).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.2)
        else:
            raise TimeoutError(f"{self.spec.name} not healthy after {timeout_s}s; see {log_path}")
        # One real request: absorbs first-pass GPU setup (the cold start we measured).
        if self.spec.kind == "embedding":
            await self.embed(["warm up"])
        else:
            async for _ in self.generate("hi", 1):
                pass
        self.load_ms = (time.perf_counter() - t0) * 1000
        self.ready_at = self.last_busy = time.monotonic()
        self.state = "ready"
        log.info("%s ready on :%d (pid %d, %s, parallel=%d, ctx/slot=%d) in %.1fs",
                 self.spec.name, self.port, self.pid, ",".join(self.spec.capabilities),
                 self.spec.parallel, self.spec.ctx_per_slot, self.load_ms / 1000)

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

    def _update_tps(self, tps: float) -> None:
        if tps > 0:
            self.ewma_tps = tps if self.ewma_tps == 0 else (
                EWMA_ALPHA * tps + (1 - EWMA_ALPHA) * self.ewma_tps)

    async def generate(self, prompt: str, max_tokens: int, images: list[bytes] | None = None,
                       think: bool = False,
                       messages: list[dict] | None = None) -> AsyncIterator[dict]:
        """Yields {"text": s} / {"reasoning": s} chunks, then {"done": True, "tokens", "tps"}.

        `messages` (role/content dicts) is a whole conversation; without it,
        `prompt` is a single user turn. Images attach to the last user turn.
        """
        msgs = [dict(m) for m in messages] if messages else [{"role": "user", "content": prompt}]
        if images:
            last = max((i for i, m in enumerate(msgs) if m["role"] == "user"), default=None)
            if last is None:
                raise ValueError("images need a user message")
            msgs[last]["content"] = [{"type": "text", "text": msgs[last]["content"]}] + [
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + base64.b64encode(b).decode()}}
                for b in images]
        body = {"messages": msgs, "max_tokens": max_tokens, "stream": True}
        # Model-card sampling (vendor recommendation). We measured no clear effect
        # on how often thinking models finish (results/thinking/NOTES.md).
        think = think and self.spec.thinking == "hybrid"
        body.update((think and self.spec.sampling_think) or self.spec.sampling)
        if self.spec.thinking == "hybrid":
            # Qwen3's template switches its <think> phase on/off per request.
            body["chat_template_kwargs"] = {"enable_thinking": think}
        # Some templates aren't recognised by llama.cpp's reasoning parser, so
        # the <think> block arrives inside `content`. Split it ourselves so
        # reasoning vs answer (and therefore TTFA) is right for every model.
        # Only when this request can think at all, and only until llama.cpp
        # shows it parsed the reasoning itself (then `content` is pure answer --
        # running the splitter over it would mislabel the answer as reasoning).
        split = ThinkSplitter() if (think or self.spec.thinking == "always") else None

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
                    delta = ch.get("delta") or {}
                    if delta.get("reasoning_content"):
                        split = None  # llama.cpp is separating them for us
                        yield {"reasoning": delta["reasoning_content"]}
                    if delta.get("content"):
                        if split is None:
                            yield {"text": delta["content"]}
                        else:
                            for part in split.feed(delta["content"]):
                                yield part
                t = d.get("timings")
                if t:  # final chunk carries server-side timings
                    tokens = int(t.get("predicted_n", 0))
                    tps = float(t.get("predicted_per_second", 0.0))
        if split is not None:
            for part in split.flush():
                yield part
        self._update_tps(tps)
        yield {"done": True, "tokens": tokens, "tps": tps}

    async def embed(self, inputs: list[str]) -> tuple[list[list[float]], int]:
        """Returns (vectors, prompt tokens processed)."""
        t0 = time.perf_counter()
        r = await self._http.post("/v1/embeddings", json={"input": inputs, "model": self.spec.name})
        if r.status_code != 200:
            raise RuntimeError(f"llama-server {r.status_code}: {r.text[:300]!r}")
        d = r.json()
        vecs = [x["embedding"] for x in sorted(d["data"], key=lambda x: x["index"])]
        n_tok = int((d.get("usage") or {}).get("prompt_tokens", 0))
        self._update_tps(n_tok / max(time.perf_counter() - t0, 1e-6))
        return vecs, n_tok

    @property
    def idle_s(self) -> float:
        if self.active or self.queued:
            return 0.0
        return time.monotonic() - self.last_busy

    @property
    def age_s(self) -> float:
        return time.monotonic() - self.ready_at if self.ready_at else 0.0

    async def acquire(self) -> None:
        self.last_busy = time.monotonic()
        self.queued += 1
        try:
            await self._slots.acquire()
        finally:
            self.queued -= 1
        self.active += 1

    def release(self) -> None:
        self.last_busy = time.monotonic()
        self.active -= 1
        self._slots.release()
