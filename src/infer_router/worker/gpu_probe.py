"""Accelerator memory probes.

Different hardware exposes memory differently, so the worker picks a probe at
startup:

* NVIDIA (Linux/Windows): NVML -- the library behind `nvidia-smi`. Reading
  memory is a local driver call (tens of microseconds), cheap enough to sample
  many times a second. It reports *all* usage on the GPU (desktop, browser,
  other users), which is why we probe live instead of trusting "8 GB card".
  It also reports VRAM *per process* -- and since each model runs in its own
  llama-server process, that gives us each model's exact footprint.

* Apple Silicon: no discrete VRAM, no NVML. GPU and CPU share unified memory,
  and macOS lets the GPU wire roughly 65-75% of it by default. We approximate:
      total = RAM * gpu_fraction
      used  = resident memory of our llama-server processes
  An approximation, and we say so.

* Fallback: system RAM, for CPU-only test machines.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

import psutil


@dataclass
class MemorySample:
    accelerator: str
    total_bytes: int
    used_bytes: int


class GpuProbe:
    name = "base"

    def sample(self, pids: list[int]) -> MemorySample:
        raise NotImplementedError

    def process_vram(self, pids: list[int]) -> dict[int, int]:
        """pid -> accelerator bytes used by that process."""
        return {}


def _rss(pids: list[int]) -> dict[int, int]:
    out = {}
    for pid in pids:
        try:
            out[pid] = psutil.Process(pid).memory_info().rss
        except psutil.Error:
            pass
    return out


class NvmlProbe(GpuProbe):
    name = "nvml"

    def __init__(self, device_index: int = 0) -> None:
        import pynvml

        self._nvml = pynvml
        pynvml.nvmlInit()
        self._handle = pynvml.nvmlDeviceGetHandleByIndex(device_index)
        raw = pynvml.nvmlDeviceGetName(self._handle)
        self._device_name = raw.decode() if isinstance(raw, bytes) else raw

    def sample(self, pids: list[int]) -> MemorySample:
        info = self._nvml.nvmlDeviceGetMemoryInfo(self._handle)
        return MemorySample(self._device_name, int(info.total), int(info.used))

    def process_vram(self, pids: list[int]) -> dict[int, int]:
        want = set(pids)
        return {p.pid: int(p.usedGpuMemory)
                for p in self._nvml.nvmlDeviceGetComputeRunningProcesses(self._handle)
                if p.pid in want and p.usedGpuMemory is not None}


class UnifiedMemoryProbe(GpuProbe):
    """Apple Silicon (or any unified-memory box)."""

    name = "unified"

    def __init__(self, gpu_fraction: float = 0.70) -> None:
        self._total = int(psutil.virtual_memory().total * gpu_fraction)
        self._label = f"Apple Silicon unified memory ({gpu_fraction:.0%} of RAM)"

    def sample(self, pids: list[int]) -> MemorySample:
        return MemorySample(self._label, self._total, sum(_rss(pids).values()))

    def process_vram(self, pids: list[int]) -> dict[int, int]:
        return _rss(pids)


class SystemRamProbe(GpuProbe):
    name = "ram"

    def sample(self, pids: list[int]) -> MemorySample:
        vm = psutil.virtual_memory()
        return MemorySample("CPU (system RAM)", int(vm.total), int(vm.total - vm.available))

    def process_vram(self, pids: list[int]) -> dict[int, int]:
        return _rss(pids)


def detect_probe() -> GpuProbe:
    if sys.platform == "darwin":
        return UnifiedMemoryProbe()
    try:
        return NvmlProbe()
    except Exception:
        return SystemRamProbe()
