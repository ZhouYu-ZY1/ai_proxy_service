import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

STATS_FILE = Path(__file__).resolve().parents[1] / "data" / "usage_stats.json"
_stats_lock = asyncio.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_key() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _empty_stats() -> dict:
    now = _utc_now_iso()
    return {
        "started_at": now,
        "updated_at": now,
        "total_requests": 0,
        "total_tokens": 0,
        "daily": {},
    }


def _read_stats_sync() -> dict:
    if not STATS_FILE.exists():
        return _empty_stats()
    try:
        data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_stats()
    stats = _empty_stats()
    stats.update({k: data.get(k, stats[k]) for k in stats})
    stats["total_requests"] = int(stats.get("total_requests") or 0)
    stats["total_tokens"] = int(stats.get("total_tokens") or 0)
    if not isinstance(stats.get("daily"), dict):
        stats["daily"] = {}
    return stats


def _write_stats_sync(stats: dict):
    STATS_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATS_FILE.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")


def extract_usage_tokens(data) -> int:
    if not isinstance(data, dict):
        return 0
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0

    total_tokens = usage.get("total_tokens")
    if isinstance(total_tokens, int):
        return total_tokens

    input_tokens = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
    output_tokens = usage.get("output_tokens") or usage.get("completion_tokens") or 0
    if isinstance(input_tokens, int) and isinstance(output_tokens, int):
        return input_tokens + output_tokens
    return 0


async def record_usage(tokens: int = 0):
    tokens = max(int(tokens or 0), 0)
    async with _stats_lock:
        stats = await asyncio.to_thread(_read_stats_sync)
        today = _today_key()
        day_stats = stats["daily"].setdefault(today, {"requests": 0, "tokens": 0})
        stats["total_requests"] += 1
        stats["total_tokens"] += tokens
        day_stats["requests"] = int(day_stats.get("requests") or 0) + 1
        day_stats["tokens"] = int(day_stats.get("tokens") or 0) + tokens
        stats["updated_at"] = _utc_now_iso()
        await asyncio.to_thread(_write_stats_sync, stats)


async def get_usage_stats() -> dict:
    async with _stats_lock:
        stats = await asyncio.to_thread(_read_stats_sync)

    today_stats = stats["daily"].get(_today_key(), {"requests": 0, "tokens": 0})
    return {
        **stats,
        "today_requests": int(today_stats.get("requests") or 0),
        "today_tokens": int(today_stats.get("tokens") or 0),
    }
