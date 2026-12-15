# SPDX-License-Identifier: GPL-3.0-or-later
"""Small async cache layer with request coalescing.

Two backends:
  * MemoryCache: in-process TTL + LRU. Zero setup, per worker.
  * RedisCache: Redis/Valkey/KeyDB, shared between workers and restarts.

``Cache.get_or_fetch`` makes sure concurrent misses for the same key only
trigger one upstream request ("single flight").
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger("libsubstack.cache")


class MemoryBackend:
    def __init__(self, max_entries: int = 2000) -> None:
        self.max_entries = max_entries
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    async def get(self, key: str) -> Any | None:
        item = self._data.get(key)
        if item is None:
            return None
        expires, value = item
        if expires < time.monotonic():
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    async def set(self, key: str, value: Any, ttl: int) -> None:
        self._data[key] = (time.monotonic() + ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    async def close(self) -> None:
        self._data.clear()

    def stats(self) -> dict[str, Any]:
        return {"backend": "memory", "entries": len(self._data), "max_entries": self.max_entries}


class RedisBackend:
    prefix = "libsubstack:"

    def __init__(self, url: str) -> None:
        import redis.asyncio as redis  # optional dependency

        self._r = redis.from_url(url)

    async def get(self, key: str) -> Any | None:
        try:
            raw = await self._r.get(self.prefix + key)
        except Exception as exc:  # cache must never break the page
            log.warning("redis get failed: %s", exc)
            return None
        return None if raw is None else json.loads(raw)

    async def set(self, key: str, value: Any, ttl: int) -> None:
        try:
            await self._r.set(self.prefix + key, json.dumps(value, separators=(",", ":")), ex=ttl)
        except Exception as exc:
            log.warning("redis set failed: %s", exc)

    async def close(self) -> None:
        await self._r.aclose()

    def stats(self) -> dict[str, Any]:
        return {"backend": "redis"}


class Cache:
    def __init__(self, backend: MemoryBackend | RedisBackend) -> None:
        self.backend = backend
        self._inflight: dict[str, asyncio.Future[Any]] = {}
        self.hits = 0
        self.misses = 0

    async def get_or_fetch(self, key: str, ttl: int, fetch: Callable[[], Awaitable[Any]]) -> Any:
        cached = await self.backend.get(key)
        if cached is not None:
            self.hits += 1
            return cached
        if key in self._inflight:
            return await asyncio.shield(self._inflight[key])
        self.misses += 1
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            value = await fetch()
        except BaseException as exc:
            fut.set_exception(exc)
            fut.exception()  # mark retrieved, avoid "never retrieved" warnings
            raise
        else:
            fut.set_result(value)
            if value is not None:
                await self.backend.set(key, value, ttl)
            return value
        finally:
            self._inflight.pop(key, None)

    async def close(self) -> None:
        await self.backend.close()

    def stats(self) -> dict[str, Any]:
        return {**self.backend.stats(), "hits": self.hits, "misses": self.misses}


def make_cache(backend: str, *, redis_url: str, max_entries: int) -> Cache:
    if backend == "redis":
        log.info("using redis cache at %s", redis_url.split("@")[-1])
        return Cache(RedisBackend(redis_url))
    if backend != "memory":
        log.warning("unknown cache backend %r, falling back to memory", backend)
    return Cache(MemoryBackend(max_entries))
