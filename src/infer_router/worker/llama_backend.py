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
from collections import deque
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
# Bytes per KV element relative to f16. q8_0 stores 32 values in 34 bytes
# (vs 64 at f16); q4_0 in 18. Halving the KV cache is what makes 32k+ pools
# fit next to the weights on an 8 GB card.
# q8_0 is measured, not 34/64: qwen3-1.7b pools of 24k and 32k took 2776 and 3292
# MiB (NVML), i.e. 0.063 MiB/token vs 0.109 at f16 -> 0.576 (knowledge.md).
# The others are the byte ratios, unmeasured.
KV_FACTOR = {"f16": 1.0, "bf16": 1.0, "f32": 2.0, "q8_0": 0.576, "q5_1": 24 / 64,
             "q5_0": 22 / 64, "q4_1": 20 / 64, "q4_0": 18 / 64, "iq4_nl": 18 / 64}
# Image tokens aren't known before llama-server encodes the image; reserve
# this many per image for admission (see knowledge.md for the measurement).
IMAGE_TOKENS_GUESS = 1024


def kv_mib_per_token(name: str, kv_type: str, profile: dict | None) -> float:
    """KV memory per token of context: measured if profiled, else the guess."""
    if profile and profile.get("kv_per_slot_mib"):
        per_tok = profile["kv_per_slot_mib"] / profile.get("ctx_per_slot", 4096)
        measured_as = KV_FACTOR.get(profile.get("kv_type", "f16"), 1.0)
    else:
        if load_catalog()[name].get("kind") == "embedding":
            return 0.0
        per_tok, measured_as = KV_GUESS_MIB_PER_4K / 4096, 1.0
    return per_tok * KV_FACTOR.get(kv_type, 1.0) / measured_as


def estimate_mib(name: str, ctx_pool: int, profile: dict | None, kv_type: str = "f16") -> float | None:
    """Memory a model would take with a KV pool of `ctx_pool` tokens. Measured
    profile if we have one (base + kv/token, from bench/profile_node.py), else
    file size plus a conservative KV guess. Slot count doesn't matter beyond
    the pool: with a unified KV cache all slots share it."""
    kv = kv_mib_per_token(name, kv_type, profile) * ctx_pool
    if profile and "base_mib" in profile:
        return profile["base_mib"] + kv
    files = model_files(name)
    if files is None:
        return None
    return sum(f.stat().st_size for f in files) / 2**20 + RUNTIME_OVERHEAD_MIB + kv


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
    parallel: int          # batch slots (max concurrent requests)
    ctx_pool: int          # KV tokens shared by all slots (chat) / split across slots (embedding)
    kv_type: str = "f16"   # KV cache element type (q8_0 halves memory; needs flash attention)
    cache_ram_mib: int = 0 # host-RAM prompt cache for prefixes evicted from VRAM (0 = off)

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
    def from_catalog(cls, name: str, parallel: int, ctx_pool: int, kv_type: str = "f16",
                     cache_ram_mib: int = 0, models_dir: Path = DEFAULT_MODELS_DIR) -> ModelSpec:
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
                   parallel, ctx_pool, kv_type, cache_ram_mib)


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
        # Admission: a request needs a slot AND room in the shared KV pool for
        # prompt + max_tokens. Overflowing the pool makes llama-server fail
        # every request in the batch (results/context/NOTES.md), so we queue
        # instead. FIFO, so one big request can't be starved by small ones.
        self.reserved = 0                 # tokens reserved by admitted requests
        # One request in prompt processing at a time. Token admission alone is
        # not enough: a slot that takes a new task keeps its previous cells (or
        # a state restored from the RAM cache) until its own prompt processing
        # starts, and llama-server batches pending prompts in slot-id order, so
        # a long prefill on a lower slot can postpone that for seconds. Those
        # leftover cells aren't in anyone's reservation, and the pool overflows,
        # failing every request in the batch (bench/probes/stale_slot.py
        # reproduces it; results/context/NOTES.md §4). With one pending prompt,
        # it is always first in the next batch, where llama-server trims the
        # slot down to the shared prefix before decoding anything.
        # llama-server mostly prefills one slot at a time anyway (the batch
        # fills up in slot order), so this mainly changes the order: FIFO
        # instead of lowest slot id first.
        self._prefill = asyncio.Lock()    # asyncio.Lock wakes waiters FIFO
        self.n_ctx_train = 0              # model's native context (read at start)
        self._waiters: deque[tuple[int, asyncio.Future]] = deque()
        # Prompt cache stats (cumulative) and prefill speed for routing.
        self.prompt_tokens_total = 0
        self.cached_tokens_total = 0
        self.ewma_prefill_tps = 0.0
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
               "--ctx-size", str(s.ctx_pool),
               "--metrics", "--slots", "--no-webui"]
        if s.kind == "embedding":
            # Embedding inputs are processed in one non-causal pass, so a whole
            # input must fit in a micro-batch; the pool is split per slot.
            per_slot = s.ctx_pool // s.parallel
            cmd += ["--embeddings", "--no-kv-unified",
                    "--batch-size", str(per_slot), "--ubatch-size", str(per_slot)]
        else:
            cmd += ["--jinja",                            # model's own chat template
                    "--reasoning-format", "deepseek",     # thinking -> reasoning_content
                    # One KV pool shared by all slots: a single request can use
                    # all of it, and idle slots don't hold memory hostage.
                    "--kv-unified",
                    "--flash-attn", "on",                 # required for a quantized V cache
                    "--cache-type-k", s.kv_type, "--cache-type-v", s.kv_type,
                    "--cache-ram", str(s.cache_ram_mib)]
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
        meta = (await self._http.get("/v1/models")).json()["data"][0].get("meta", {})
        self.n_ctx_train = int(meta.get("n_ctx_train", 0))
        # One real request: absorbs first-pass GPU setup (the cold start we measured).
        if self.spec.kind == "embedding":
            await self.embed(["warm up"])
        else:
            async for _ in self.generate("hi", 1):
                pass
        self.load_ms = (time.perf_counter() - t0) * 1000
        self.ready_at = self.last_busy = time.monotonic()
        self.state = "ready"
        log.info("%s ready on :%d (pid %d, %s, parallel=%d, pool=%d tok %s, max/request=%d, "
                 "cache-ram=%d MiB) in %.1fs", self.spec.name, self.port, self.pid,
                 ",".join(self.spec.capabilities), self.spec.parallel, self.spec.ctx_pool,
                 self.spec.kv_type, self.max_request_ctx, self.spec.cache_ram_mib,
                 self.load_ms / 1000)

    @property
    def max_request_ctx(self) -> int:
        """Largest prompt + max_tokens one request may ask for."""
        if self.spec.kind == "embedding":
            return self.spec.ctx_pool // self.spec.parallel
        return min(self.spec.ctx_pool, self.n_ctx_train or self.spec.ctx_pool)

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

    @staticmethod
    def _messages(prompt: str, messages: list[dict] | None) -> list[dict]:
        return [dict(m) for m in messages] if messages else [{"role": "user", "content": prompt}]

    def _template_kwargs(self, think: bool) -> dict:
        if self.spec.thinking == "hybrid":
            # Qwen3's template switches its <think> phase on/off per request.
            return {"chat_template_kwargs": {"enable_thinking": think}}
        return {}

    async def count_tokens(self, prompt: str, messages: list[dict] | None = None,
                           n_images: int = 0, think: bool = False) -> int:
        """Exact prompt length as the model will see it: chat template applied
        by llama-server, then tokenized. A few ms even for 20k-token prompts,
        and the only way admission can be exact (our own chars/4 guesses were
        off by up to 3x; knowledge.md)."""
        think = think and self.spec.thinking == "hybrid"
        r = await self._http.post("/apply-template", json={
            "messages": self._messages(prompt, messages), **self._template_kwargs(think)})
        r.raise_for_status()
        r = await self._http.post("/tokenize", json={"content": r.json()["prompt"]})
        r.raise_for_status()
        return len(r.json()["tokens"]) + n_images * IMAGE_TOKENS_GUESS

    async def generate(self, prompt: str, max_tokens: int, images: list[bytes] | None = None,
                       think: bool = False,
                       messages: list[dict] | None = None) -> AsyncIterator[dict]:
        """Yields {"text": s} / {"reasoning": s} chunks, then {"done": True, "tokens", "tps"}.

        `messages` (role/content dicts) is a whole conversation; without it,
        `prompt` is a single user turn. Images attach to the last user turn.
        """
        msgs = self._messages(prompt, messages)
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
        body.update(self._template_kwargs(think))
        # Some templates aren't recognised by llama.cpp's reasoning parser, so
        # the <think> block arrives inside `content`. Split it ourselves so
        # reasoning vs answer (and therefore TTFA) is right for every model.
        # Only when this request can think at all, and only until llama.cpp
        # shows it parsed the reasoning itself (then `content` is pure answer --
        # running the splitter over it would mislabel the answer as reasoning).
        split = ThinkSplitter() if (think or self.spec.thinking == "always") else None

        tokens, tps, t = 0, 0.0, {}
        await self._prefill.acquire()
        prefilling = True
        try:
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
                        if prefilling and (delta.get("content") or delta.get("reasoning_content")):
                            prefilling = False          # first token out: prompt is processed
                            self._prefill.release()
                        if delta.get("reasoning_content"):
                            split = None  # llama.cpp is separating them for us
                            yield {"reasoning": delta["reasoning_content"]}
                        if delta.get("content"):
                            if split is None:
                                yield {"text": delta["content"]}
                            else:
                                for part in split.feed(delta["content"]):
                                    yield part
                    if d.get("timings"):  # final chunk carries server-side timings
                        t = d["timings"]
                        tokens = int(t.get("predicted_n", 0))
                        tps = float(t.get("predicted_per_second", 0.0))
        finally:
            if prefilling:                          # error, cancel, or no output at all
                self._prefill.release()
        if split is not None:
            for part in split.flush():
                yield part
        self._update_tps(tps)
        # Prompt cache accounting: prompt_n = tokens computed now, cache_n =
        # tokens reused from a cached prefix (in VRAM or restored from RAM).
        computed, cached = int(t.get("prompt_n", 0)), int(t.get("cache_n", 0))
        prefill_ms = float(t.get("prompt_ms", 0.0))
        self.prompt_tokens_total += computed + cached
        self.cached_tokens_total += cached
        if computed >= 256 and prefill_ms > 0:  # short prefills are all overhead, not speed
            pt = computed / prefill_ms * 1000
            self.ewma_prefill_tps = pt if not self.ewma_prefill_tps else (
                EWMA_ALPHA * pt + (1 - EWMA_ALPHA) * self.ewma_prefill_tps)
        yield {"done": True, "tokens": tokens, "tps": tps, "prompt_tokens": computed + cached,
               "cached_tokens": cached, "prefill_ms": prefill_ms}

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

    def _fits(self, tokens: int) -> bool:
        if self.active >= self.spec.parallel:
            return False
        # Embedding models split the pool per slot, so a free slot is enough.
        return self.spec.kind == "embedding" or self.reserved + tokens <= self.spec.ctx_pool

    def _pump(self) -> None:
        """Admit waiters in arrival order while the head one fits."""
        while self._waiters:
            tokens, fut = self._waiters[0]
            if fut.done():          # cancelled while waiting: drop it BEFORE the fit
                self._waiters.popleft()  # check, or a dead head blocks everyone behind it
                continue
            if not self._fits(tokens):
                return
            self._waiters.popleft()
            self.active += 1
            self.reserved += tokens
            fut.set_result(None)

    async def acquire(self, tokens: int = 0) -> None:
        """Wait for a slot and `tokens` of KV pool. Caller must release(tokens)."""
        self.last_busy = time.monotonic()
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append((tokens, fut))
        self.queued += 1
        try:
            self._pump()
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():   # admitted, then cancelled: give it back
                self.release(tokens)
            else:
                fut.cancel()
                self._pump()                         # it may have been blocking the head
            raise
        finally:
            self.queued -= 1

    def release(self, tokens: int = 0) -> None:
        self.last_busy = time.monotonic()
        self.active -= 1
        self.reserved -= tokens
        self._pump()
