"""Shared Redis client helper with short timeouts and graceful fallback."""
from functools import lru_cache
import redis

from app.core.config import settings


@lru_cache(maxsize=1)
def get_redis() -> redis.Redis | None:
    if not settings.REDIS_URL:
        return None
    return redis.Redis.from_url(
        settings.REDIS_URL,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
        decode_responses=False,
    )
