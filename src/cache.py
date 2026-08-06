"""Persistent result cache — the reason this Actor exists.

An advertiser.s ad set barely changes minute to minute — a creator posts a few a week — so two
users asking for the same channel an hour apart should not cost two trips to YouTube. Incumbent
Actors are stateless per run, so demand piles straight onto YouTube's per-IP limit.

Caching turns that around three ways at once: fewer upstream requests means fewer blocks (higher
success rate), less compute per served result (cheaper to run, so a better margin after Apify
deducts platform costs), and faster responses for the caller.

The store is a NAMED key-value store on purpose. Unnamed stores follow the run's data-retention
window (7 days on the free plan) — a cache that evaporates with the run is not a cache.
"""

from __future__ import annotations

import hashlib
import json
import time

DEFAULT_STORE = "ads-transparency-cache"


def cache_key(kind: str, **parts) -> str:
    """Stable key for a request. Sorted JSON so argument order can never split the cache, and a
    readable prefix so the store can be browsed by eye in the Apify console."""
    canon = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:24]
    return "%s-%s" % (kind, digest)


class ResultCache:
    """Thin wrapper over an Apify key-value store with a TTL and hit/miss counters."""

    def __init__(self, store, max_age_seconds: float):
        self._store = store
        self.max_age = float(max_age_seconds)
        self.hits = 0
        self.misses = 0
        self.writes = 0

    @property
    def total(self) -> int:
        return self.hits + self.misses

    @property
    def hit_rate(self) -> float:
        return (self.hits / self.total) if self.total else 0.0

    async def get(self, key: str):
        """Return the cached payload, or None on miss/expiry.

        A read failure counts as a miss and never raises: a broken cache must degrade into a
        slower Actor, never into a failed run. That is the same fail-open rule the store page
        promises the user.
        """
        if self.max_age <= 0:
            self.misses += 1
            return None
        try:
            rec = await self._store.get_value(key)
        except Exception:
            rec = None
        if not isinstance(rec, dict) or "data" not in rec:
            self.misses += 1
            return None
        age = time.time() - float(rec.get("cachedAt") or 0)
        if age > self.max_age:
            self.misses += 1
            return None
        self.hits += 1
        return rec["data"]

    async def put(self, key: str, data) -> None:
        try:
            await self._store.set_value(key, {"cachedAt": time.time(), "data": data})
            self.writes += 1
        except Exception:
            pass    # a cache that cannot write is still a working Actor
