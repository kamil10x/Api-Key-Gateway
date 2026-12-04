# app/core/usage_read.py
"""Live monthly usage, read from the same Redis counter the limiter admits against."""

from __future__ import annotations

import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any, Protocol

import redis

from app.core.limiter import EPOCH_KEY, LimiterUnavailableError, counter_key, month_label
from app.data.redis_client import RedisClient, get_redis


class UsageCounter(Protocol):
    def month_used(self, org_id: uuid.UUID, now: datetime) -> int: ...


class RedisUsageCounter:
    def __init__(self, client: RedisClient) -> None:
        self._r = client

    def month_used(self, org_id: uuid.UUID, now: datetime) -> int:
        try:
            pipe = self._r.pipeline(transaction=False)  # one round trip: epoch + counter
            pipe.exists(EPOCH_KEY)
            pipe.get(counter_key(org_id, month_label(now)))
            res: Any = pipe.execute()
        except redis.RedisError as exc:
            raise LimiterUnavailableError from exc
        if not res[0]:  # counters not rebuilt yet: a 0 here would be a lie
            raise LimiterUnavailableError
        return int(res[1]) if res[1] is not None else 0


@lru_cache(maxsize=1)
def get_usage_counter() -> RedisUsageCounter:
    return RedisUsageCounter(get_redis())
