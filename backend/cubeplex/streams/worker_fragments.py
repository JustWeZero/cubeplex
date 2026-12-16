"""Short-lived text for authorized attempts. Durable messages remain authoritative."""

import asyncio
import os
from collections.abc import Awaitable
from typing import cast

from redis.asyncio import Redis
from redis.exceptions import RedisError

from cubeplex.config import config


def cache() -> Redis:
    return Redis.from_url(config.get("redis.url"), decode_responses=True)


def key(attempt_id: str) -> str:
    env = os.getenv("ENV_FOR_DYNACONF", "development")
    return f"{config.get('redis.key_prefix')}:{env}:worker:text:{attempt_id}"


async def publish(client: Redis, attempt_id: str, text: str) -> bool:
    try:
        async with asyncio.timeout(0.25), client.pipeline() as pipe:
            pipe.rpush(key(attempt_id), text)
            pipe.expire(key(attempt_id), 120)
            await pipe.execute()
            return True
    except (RedisError, TimeoutError):
        return False


async def read(attempt_id: str, after: int) -> list[str]:
    try:
        async with asyncio.timeout(0.25), cache() as client:
            return await cast(Awaitable[list[str]], client.lrange(key(attempt_id), after, -1))
    except (RedisError, TimeoutError):
        return []
