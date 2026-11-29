import asyncio
import json
from typing import Any, Awaitable, Callable

from redis.asyncio import BlockingConnectionPool, Redis

from .config import get_settings

settings = get_settings()
# 연결이 모자라면 오류 대신 잠깐 기다림(11-30: 한꺼번에 몰린 요청에 'Too many connections'로 자동 운용 확인이 실패했음)
REDIS_MAX_CONNECTIONS = 64
redis: Redis = Redis(connection_pool=BlockingConnectionPool.from_url(
    settings.redis_url, decode_responses=True, max_connections=REDIS_MAX_CONNECTIONS, timeout=10))

CACHE_NAMES = ("rising", "falling", "trading_value")


def cache_key(market: str, name: str) -> str:
    return f"market:ranking:{market}:{name}"


async def set_json(key: str, value: Any, ttl: int) -> None:
    await redis.set(key, json.dumps(value, ensure_ascii=False), ex=ttl)


async def get_json(key: str) -> Any | None:
    raw = await redis.get(key)
    return json.loads(raw) if raw else None


async def cached_json(key: str, ttl: int, loader: Callable[[], Awaitable[Any]]) -> Any:
    """캐시에 있으면 그대로 반환하고, 없으면 loader 결과를 ttl초 동안 저장합니다."""
    value = await get_json(key)
    if value is None:
        value = await loader()
        if value is not None:
            await set_json(key, value, ttl)
    return value


async def save_rankings(market: str, rankings: dict[str, Any]) -> None:
    # 개별 저장이므로 한 종류가 실패해도 기존의 다른 캐시를 덮어쓰지 않습니다.
    for name, value in rankings.items():
        if name in CACHE_NAMES:
            await set_json(cache_key(market, name), value, settings.cache_ttl_seconds)


async def load_rankings(market: str) -> dict[str, Any | None]:
    values = await asyncio.gather(*(get_json(cache_key(market, name)) for name in CACHE_NAMES))
    return dict(zip(CACHE_NAMES, values))


async def close_redis() -> None:
    await redis.aclose()