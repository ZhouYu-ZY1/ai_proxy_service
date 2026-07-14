import asyncio
from datetime import datetime, timezone

from core.storage import load_usage_stats, record_usage as record_usage_sync


def _today_key() -> str:
    return datetime.now(timezone.utc).date().isoformat()


async def record_usage(tokens: int = 0):
    tokens = max(int(tokens or 0), 0)
    await asyncio.to_thread(record_usage_sync, tokens, _today_key())


async def get_usage_stats() -> dict:
    return await asyncio.to_thread(load_usage_stats, _today_key())
