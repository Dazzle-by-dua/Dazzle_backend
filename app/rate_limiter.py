"""
Shared, distributed rate limiter for Dazzle by Dua.
Uses MongoDB persistent storage with TTL expiration when available,
ensuring consistent rate limiting across multiple server instances/workers.
Gracefully falls back to bounded in-memory sliding window when database is unavailable.
"""

import time
import logging
import datetime
from fastapi import Request, HTTPException, status
from app.config import TRUST_PROXY_HEADERS, TRUSTED_PROXY_HOPS
from app.database import get_database

try:
    from pymongo import ReturnDocument
    RETURN_DOCUMENT_AFTER = ReturnDocument.AFTER
except ImportError:
    RETURN_DOCUMENT_AFTER = True

logger = logging.getLogger("dazzle.ratelimit")

# Bounded in-memory fallback dictionary: { key: [timestamps] }
_in_memory_store: dict = {}
_MAX_IN_MEMORY_KEYS = 5000


def _get_client_ip(request: Request) -> str:
    """
    Extract client IP safely.
    Only trusts X-Forwarded-For / X-Real-IP when TRUST_PROXY_HEADERS is explicitly enabled,
    selecting from the right-hand trusted proxy hop rather than the client-spoofable leftmost value.
    """
    direct_host = request.client.host if request.client else "127.0.0.1"
    if not TRUST_PROXY_HEADERS:
        return direct_host

    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        parts = [p.strip() for p in forwarded_for.split(",") if p.strip()]
        if parts:
            idx = max(0, len(parts) - TRUSTED_PROXY_HOPS)
            return parts[idx]
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    return direct_host


def _prune_in_memory_store(now_ts: int, max_age: int):
    if len(_in_memory_store) < _MAX_IN_MEMORY_KEYS:
        return
    cutoff = now_ts - max_age
    stale_keys = [k for k, ts_list in _in_memory_store.items() if not ts_list or ts_list[-1] <= cutoff]
    for k in stale_keys:
        _in_memory_store.pop(k, None)


class RateLimiter:
    def __init__(self, max_requests: int, window_seconds: int, key_prefix: str = "rl"):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.key_prefix = key_prefix

    async def __call__(self, request: Request):
        return await self.check_request(request)

    async def check_request(self, request: Request):
        client_ip = _get_client_ip(request)
        now_ts = int(time.time())
        window_bucket = now_ts // self.window_seconds
        rate_key = f"{self.key_prefix}:{client_ip}:{window_bucket}"

        db = None
        try:
            db = get_database()
        except Exception:
            pass

        if db is not None:
            try:
                expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=self.window_seconds * 2)
                res = await db.rate_limits.find_one_and_update(
                    {"key": rate_key},
                    {
                        "$inc": {"count": 1},
                        "$setOnInsert": {
                            "key": rate_key,
                            "ip": client_ip,
                            "prefix": self.key_prefix,
                            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            "expires_at": expires_at
                        }
                    },
                    upsert=True,
                    return_document=RETURN_DOCUMENT_AFTER
                )
                current_count = res.get("count", 1) if res else 1
                if current_count > self.max_requests:
                    retry_after = self.window_seconds - (now_ts % self.window_seconds)
                    logger.warning(f"Rate limit exceeded for IP {client_ip} on '{self.key_prefix}'. Retry in {retry_after}s.")
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"Too many requests. Please wait {max(1, retry_after)} seconds before trying again.",
                        headers={"Retry-After": str(max(1, retry_after))}
                    )
                return
            except HTTPException:
                raise
            except Exception as db_err:
                logger.debug(f"MongoDB rate limit update error, falling back to in-memory: {db_err}")

        # Sliding window in-memory fallback (keyed per IP+prefix)
        mem_key = f"{self.key_prefix}:{client_ip}"
        _prune_in_memory_store(now_ts, self.window_seconds)
        cutoff = now_ts - self.window_seconds
        timestamps = [t for t in _in_memory_store.get(mem_key, []) if t > cutoff]
        if len(timestamps) >= self.max_requests:
            retry_after = self.window_seconds - (now_ts - timestamps[0])
            _in_memory_store[mem_key] = timestamps
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many requests. Please wait {max(1, retry_after)} seconds before trying again.",
                headers={"Retry-After": str(max(1, retry_after))}
            )
        timestamps.append(now_ts)
        _in_memory_store[mem_key] = timestamps

    async def reset_request(self, request: Request):
        """Reset rate limit counter for the requesting client upon successful action."""
        client_ip = _get_client_ip(request)
        now_ts = int(time.time())
        window_bucket = now_ts // self.window_seconds
        rate_key = f"{self.key_prefix}:{client_ip}:{window_bucket}"

        try:
            db = get_database()
            if db is not None:
                await db.rate_limits.delete_many({
                    "$or": [
                        {"key": rate_key},
                        {"prefix": self.key_prefix, "ip": client_ip}
                    ]
                })
        except Exception:
            pass

        keys_to_del = [k for k in _in_memory_store if k.startswith(f"{self.key_prefix}:{client_ip}")]
        for k in keys_to_del:
            _in_memory_store.pop(k, None)
