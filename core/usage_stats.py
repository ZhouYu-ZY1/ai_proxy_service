import asyncio
from datetime import datetime, timezone

from core.storage import (
    load_usage_stability,
    load_usage_stats,
    record_request_audit as record_request_audit_sync,
    record_usage as record_usage_sync,
)


def _today_key() -> str:
    return datetime.now(timezone.utc).date().isoformat()


async def record_usage(tokens: int = 0):
    tokens = max(int(tokens or 0), 0)
    await asyncio.to_thread(record_usage_sync, tokens, _today_key())


async def get_usage_stats() -> dict:
    return await asyncio.to_thread(load_usage_stats, _today_key())


async def record_request_audit(**kwargs) -> None:
    """Record request health asynchronously; telemetry must not block proxy responses."""
    try:
        await asyncio.to_thread(record_request_audit_sync, **kwargs)
    except Exception:
        # Request forwarding must remain available if telemetry storage is unavailable.
        return


async def get_usage_stability(start_time: str | None, end_time: str | None, model: str, status: str, page: int = 1, page_size: int = 10) -> dict:
    return await asyncio.to_thread(load_usage_stability, start_time, end_time, model, status, page, page_size)
