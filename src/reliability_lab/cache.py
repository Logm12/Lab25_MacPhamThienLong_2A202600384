from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Shared utilities — use these in both ResponseCache and SharedRedisCache
# ---------------------------------------------------------------------------

PRIVACY_PATTERNS = re.compile(
    r"\b(balance|password|credit.card|ssn|social.security|user.\d+|account.\d+)\b",
    re.IGNORECASE,
)


def _is_uncacheable(query: str) -> bool:
    """Return True if query contains privacy-sensitive keywords."""
    return bool(PRIVACY_PATTERNS.search(query))


def _looks_like_false_hit(query: str, cached_key: str) -> bool:
    """Return True if query and cached key contain different 4-digit numbers (years, IDs)."""
    nums_q = set(re.findall(r"\b\d{4}\b", query))
    nums_c = set(re.findall(r"\b\d{4}\b", cached_key))
    return bool(nums_q and nums_c and nums_q != nums_c)


# ---------------------------------------------------------------------------
# In-memory cache (existing)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CacheEntry:
    key: str
    value: str
    created_at: float
    metadata: dict[str, str]


class ResponseCache:
    """Simple in-memory cache skeleton.

    TODO(student): Add a better semantic similarity function and false-hit guardrails.
    Use the module-level _is_uncacheable() and _looks_like_false_hit() helpers in your
    get() and set() methods.  For production, replace with SharedRedisCache.
    """

    def __init__(self, ttl_seconds: int, similarity_threshold: float):
        self.ttl_seconds = ttl_seconds
        self.similarity_threshold = similarity_threshold
        self._entries: list[CacheEntry] = []
        self.false_hit_log: list[dict[str, object]] = []
        self._lock = threading.Lock()

    def get(self, query: str) -> tuple[str | None, float]:
        if _is_uncacheable(query):
            return None, 0.0

        with self._lock:
            best_value: str | None = None
            best_key: str | None = None
            best_score = 0.0
            now = time.time()
            self._entries = [e for e in self._entries if now - e.created_at <= self.ttl_seconds]
            
            for entry in self._entries:
                score = self.similarity(query, entry.key)
                if score > best_score:
                    best_score = score
                    best_value = entry.value
                    best_key = entry.key
            
            if best_score >= self.similarity_threshold:
                if best_key and _looks_like_false_hit(query, best_key):
                    self.false_hit_log.append({"query": query, "cached_key": best_key, "score": best_score})
                    return None, best_score
                return best_value, best_score
                
            return None, best_score

    def set(self, query: str, value: str, metadata: dict[str, str] | None = None) -> None:
        if _is_uncacheable(query):
            return
        with self._lock:
            self._entries.append(CacheEntry(query, value, time.time(), metadata or {}))

    @staticmethod
    def similarity(a: str, b: str) -> float:
        """Improved similarity using character trigram Jaccard overlap."""
        if not a or not b:
            return 0.0
        
        s1 = a.lower().strip()
        s2 = b.lower().strip()
        if s1 == s2:
            return 1.0
            
        def get_trigrams(text: str) -> set[str]:
            if len(text) < 3:
                return {text}
            return {text[i : i + 3] for i in range(len(text) - 2)}

        left = get_trigrams(s1)
        right = get_trigrams(s2)
        if not left or not right:
            return 0.0
        return len(left & right) / len(left | right)


# ---------------------------------------------------------------------------
# Redis shared cache (new)
# ---------------------------------------------------------------------------


class SharedRedisCache:
    """Redis-backed shared cache for multi-instance deployments.

    TODO(student): Implement the get() and set() methods using Redis commands
    so that cache state is shared across multiple gateway instances.

    Data model (suggested):
        Key    = "{prefix}{query_hash}"   (Redis String namespace)
        Value  = Redis Hash with fields:  "query", "response"
        TTL    = Redis EXPIRE (automatic cleanup — no manual eviction)

    For similarity lookup: SCAN all keys with self.prefix, HGET each entry's
    "query" field, compute similarity locally via ResponseCache.similarity().

    Provided helpers:
        _is_uncacheable(query)          — True if privacy-sensitive
        _looks_like_false_hit(q, key)   — True if 4-digit numbers differ
        self._query_hash(query)         — deterministic short hash for Redis key
        ResponseCache.similarity(a, b)  — reuse your improved similarity function
    """

    def __init__(
        self,
        redis_url: str,
        ttl_seconds: int,
        similarity_threshold: float,
        prefix: str = "rl:cache:",
    ):
        import redis as redis_lib

        self.ttl_seconds = ttl_seconds
        self.similarity_threshold = similarity_threshold
        self.prefix = prefix
        self.false_hit_log: list[dict[str, object]] = []
        self._redis: Any = redis_lib.Redis.from_url(redis_url, decode_responses=True)

    def ping(self) -> bool:
        """Check Redis connectivity."""
        try:
            return bool(self._redis.ping())
        except Exception:
            return False

    def get(self, query: str) -> tuple[str | None, float]:
        if _is_uncacheable(query):
            return None, 0.0

        # Phase A: Exact match lookup (Fast path)
        exact_key = f"{self.prefix}{self._query_hash(query)}"
        cached_exact = self._redis.hget(exact_key, "response")
        if cached_exact:
            # Optional: Double check false hit logic for exact too? Doc suggests standard process.
            if _looks_like_false_hit(query, query): # This would theoretically return false, which is correct.
                return None, 1.0
            return cached_exact, 1.0

        # Phase B: Similarity search scanning
        best_response: str | None = None
        best_q: str | None = None
        best_score = 0.0

        for key in self._redis.scan_iter(f"{self.prefix}*"):
            data = self._redis.hgetall(key)
            if not data or "query" not in data or "response" not in data:
                continue
            
            candidate_query = data["query"]
            score = ResponseCache.similarity(query, candidate_query)
            if score > best_score:
                best_score = score
                best_q = candidate_query
                best_response = data["response"]
        
        if best_score >= self.similarity_threshold:
            if best_q and _looks_like_false_hit(query, best_q):
                self.false_hit_log.append({"query": query, "cached_key": best_q, "score": best_score})
                return None, best_score
            return best_response, best_score

        return None, best_score

    def set(self, query: str, value: str, metadata: dict[str, str] | None = None) -> None:
        if _is_uncacheable(query):
            return
        
        cache_key = f"{self.prefix}{self._query_hash(query)}"
        self._redis.hset(cache_key, mapping={"query": query, "response": value})
        self._redis.expire(cache_key, self.ttl_seconds)

    def flush(self) -> None:
        """Remove all entries with this cache prefix (for testing)."""
        for key in self._redis.scan_iter(f"{self.prefix}*"):
            self._redis.delete(key)

    def close(self) -> None:
        """Close Redis connection."""
        if self._redis is not None:
            self._redis.close()

    @staticmethod
    def _query_hash(query: str) -> str:
        """Deterministic short hash for a query string."""
        return hashlib.md5(query.lower().strip().encode()).hexdigest()[:12]
