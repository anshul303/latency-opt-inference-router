"""Router-side guess of which replica has which prompt prefix cached.

llama-server reuses the KV of a cached prompt prefix (and restores evicted
ones from its RAM cache), so a follow-up turn is ~8x faster on the machine
that served the previous turn (results/context/NOTES.md). To exploit that the
router must know where prefixes live, without asking (no network I/O in the
routing decision).

How: serialize the conversation to text, cut it into fixed BLOCK_CHARS blocks
and chain-hash them (block i's hash covers blocks 0..i, like vLLM's block
hashes but on characters, because the router has no tokenizer). When a
request is sent to a replica, its block hashes are recorded for that replica.
A new request's expected cache hit on a replica = its longest run of leading
blocks that replica has seen.

It is a guess: the replica may have evicted the prefix, and a partial block is
never counted. Each reply reports the real `cached_tokens`, and the router logs
predicted vs actual so the guess is measured, not trusted.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict

BLOCK_CHARS = 256
CHARS_PER_TOKEN = 4.0   # English-ish; only used to turn matched chars into tokens


def serialize(prompt: str, messages, images=()) -> str:
    """Stable text form of a request's prompt. Roles are included because the
    chat template puts them in the prompt; images by content hash."""
    if messages:
        parts = [f"{m.role}\x00{m.content}\x01" for m in messages]
    else:
        parts = [f"user\x00{prompt}\x01"]
    for img in images:
        parts.append(f"img\x00{hashlib.blake2b(img, digest_size=8).hexdigest()}\x01")
    return "".join(parts)


def block_hashes(text: str) -> list[bytes]:
    """Chained hashes of every *complete* block."""
    h = hashlib.blake2b(digest_size=12)
    out = []
    for i in range(0, len(text) - BLOCK_CHARS + 1, BLOCK_CHARS):
        h.update(text[i:i + BLOCK_CHARS].encode())
        out.append(h.copy().digest())
    return out


class PrefixIndex:
    """Per (replica, model): an LRU set of block hashes it has processed."""

    def __init__(self) -> None:
        self._idx: dict[tuple[str, str], OrderedDict[bytes, None]] = {}

    def matched_blocks(self, key: str, model: str, hashes: list[bytes]) -> int:
        lru = self._idx.get((key, model))
        if not lru:
            return 0
        n = 0
        for h in hashes:               # chained: the first miss ends the prefix
            if h not in lru:
                break
            n += 1
        return n

    def expected_cached_tokens(self, key: str, model: str, hashes: list[bytes]) -> int:
        return int(self.matched_blocks(key, model, hashes) * BLOCK_CHARS / CHARS_PER_TOKEN)

    def record(self, key: str, model: str, hashes: list[bytes], capacity_tokens: int) -> None:
        """The replica now holds this prefix. Capacity bounds what we believe
        it can hold (KV pool + RAM cache, roughly); oldest prefixes fall out first."""
        lru = self._idx.setdefault((key, model), OrderedDict())
        for h in hashes:
            lru[h] = None
            lru.move_to_end(h)
        cap = max(1, int(capacity_tokens * CHARS_PER_TOKEN / BLOCK_CHARS))
        while len(lru) > cap:
            lru.popitem(last=False)

    def forget(self, key: str, model: str | None = None) -> None:
        """Replica restarted / unloaded: its cache is gone."""
        for k in [k for k in self._idx if k[0] == key and (model is None or k[1] == model)]:
            del self._idx[k]
