"""Storage boundary for application configuration and usage statistics.

Only this module contains SQLite details.  A future MySQL implementation can
provide the same methods without changing routes, forwarding, or UI code.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


DATA_DIR = Path(__file__).resolve().parents[1] / "data"
DATABASE_PATH = DATA_DIR / "ai_proxy.db"
CONFIG_JSON_PATH = DATA_DIR / "config_data.json"
USAGE_JSON_PATH = DATA_DIR / "usage_stats.json"
SCHEMA_VERSION = 6

_LOCK = threading.RLock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_load(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


@contextmanager
def _connection() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH, timeout=10, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA journal_mode = WAL")
        yield connection
    finally:
        connection.close()


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS access_keys (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            key_hash TEXT NOT NULL UNIQUE,
            masked_key TEXT NOT NULL,
            encrypted_key TEXT NOT NULL DEFAULT '',
            openai_json TEXT NOT NULL DEFAULT '[]',
            anthropic_json TEXT NOT NULL DEFAULT '[]',
            gemini_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS providers (
            id TEXT PRIMARY KEY,
            position INTEGER NOT NULL,
            name TEXT NOT NULL,
            base_url TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            active_key_index INTEGER NOT NULL DEFAULT 0,
            active_message_key_index INTEGER,
            sort_level INTEGER NOT NULL DEFAULT 0,
            process_system_prompt INTEGER NOT NULL DEFAULT 0,
            tags_json TEXT NOT NULL DEFAULT '[]',
            model_map_json TEXT,
            extra_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS provider_keys (
            provider_id TEXT NOT NULL,
            key_index INTEGER NOT NULL,
            api_key TEXT NOT NULL,
            remark TEXT NOT NULL DEFAULT '',
            extra_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (provider_id, key_index),
            FOREIGN KEY (provider_id) REFERENCES providers(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS active_slots (
            slot_kind TEXT NOT NULL,
            slot_index INTEGER NOT NULL,
            provider_id TEXT NOT NULL DEFAULT '',
            key_index INTEGER,
            model TEXT NOT NULL DEFAULT '',
            retry_attempts INTEGER,
            timeout_seconds INTEGER,
            extra_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (slot_kind, slot_index)
        );
        CREATE TABLE IF NOT EXISTS usage_summary (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            started_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            total_requests INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS usage_daily (
            usage_date TEXT PRIMARY KEY,
            request_count INTEGER NOT NULL DEFAULT 0,
            token_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS request_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            request_id TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT 'unknown',
            status_code INTEGER NOT NULL,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            first_token_latency_ms INTEGER,
            total_latency_ms INTEGER NOT NULL DEFAULT 0,
            token_count INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER,
            output_tokens INTEGER,
            total_tokens INTEGER,
            client_stream INTEGER,
            upstream_stream INTEGER,
            error_summary TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_request_audit_created_at ON request_audit(created_at);
        CREATE INDEX IF NOT EXISTS idx_request_audit_model_created_at ON request_audit(model, created_at);
        """
    )
    key_column_defaults = {"encrypted_key": "''", "gemini_json": "'[]'"}
    key_columns = {row["name"] for row in connection.execute("PRAGMA table_info(access_keys)")}
    if key_column_defaults.keys() - key_columns:
        connection.execute("BEGIN IMMEDIATE")
        try:
            key_columns = {row["name"] for row in connection.execute("PRAGMA table_info(access_keys)")}
            for name, default in key_column_defaults.items():
                if name not in key_columns:
                    connection.execute(f"ALTER TABLE access_keys ADD COLUMN {name} TEXT NOT NULL DEFAULT {default}")
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    audit_columns = {row["name"] for row in connection.execute("PRAGMA table_info(request_audit)")}
    if "first_token_latency_ms" not in audit_columns:
        connection.execute("ALTER TABLE request_audit ADD COLUMN first_token_latency_ms INTEGER")
    if "total_latency_ms" not in audit_columns:
        connection.execute("ALTER TABLE request_audit ADD COLUMN total_latency_ms INTEGER NOT NULL DEFAULT 0")
        connection.execute("UPDATE request_audit SET total_latency_ms = latency_ms")
    for column_name, column_type in (
        ("input_tokens", "INTEGER"),
        ("output_tokens", "INTEGER"),
        ("total_tokens", "INTEGER"),
        ("client_stream", "INTEGER"),
        ("upstream_stream", "INTEGER"),
        ("access_key_id", "TEXT NOT NULL DEFAULT ''"),
        ("access_key_name", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column_name not in audit_columns:
            connection.execute(f"ALTER TABLE request_audit ADD COLUMN {column_name} {column_type}")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_request_audit_key_created_at ON request_audit(access_key_id, created_at)")


def initialize_storage() -> None:
    """Create the database and import legacy JSON exactly once."""
    with _LOCK, _connection() as connection:
        _create_schema(connection)
        migrated = connection.execute(
            "SELECT value FROM schema_metadata WHERE key = 'legacy_json_migrated'"
        ).fetchone()
        if migrated:
            version = connection.execute("SELECT value FROM schema_metadata WHERE key = 'schema_version'").fetchone()
            if version is None or version["value"] != str(SCHEMA_VERSION):
                connection.execute(
                    "INSERT OR REPLACE INTO schema_metadata(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            return

        config_data = _read_json(CONFIG_JSON_PATH, {})
        usage_data = _read_json(USAGE_JSON_PATH, {})
        connection.execute("BEGIN IMMEDIATE")
        try:
            if config_data:
                _save_config(connection, config_data)
            if usage_data:
                _save_usage_snapshot(connection, usage_data)
            connection.execute(
                "INSERT OR REPLACE INTO schema_metadata(key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )
            connection.execute(
                "INSERT OR REPLACE INTO schema_metadata(key, value) VALUES (?, ?)",
                ("legacy_json_migrated", _utc_now_iso()),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

        _backup_legacy_json(CONFIG_JSON_PATH)
        _backup_legacy_json(USAGE_JSON_PATH)


def _read_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    return value if isinstance(value, dict) else default


def _backup_legacy_json(path: Path) -> None:
    if not path.exists():
        return
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = path.with_name(f"{path.name}.{timestamp}.bak")
    if not backup_path.exists():
        shutil.copy2(path, backup_path)


def load_config() -> dict:
    initialize_storage()
    with _LOCK, _connection() as connection:
        return _load_config(connection)


def save_config(data: dict) -> None:
    initialize_storage()
    with _LOCK, _connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            _save_config(connection, data)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise


def _access_key_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    item["enabled"] = bool(item["enabled"])
    for protocol in ("openai", "anthropic", "gemini"):
        item[protocol] = _json_load(item.pop(f"{protocol}_json"), [])
    return item


def load_access_keys() -> list[dict]:
    initialize_storage()
    with _LOCK, _connection() as connection:
        return [_access_key_row(row) for row in connection.execute(
            "SELECT * FROM access_keys ORDER BY created_at, id"
        )]


def find_access_key(*, key_id: str | None = None, key_hash: str | None = None) -> dict | None:
    initialize_storage()
    column, value = ("id", key_id) if key_id is not None else ("key_hash", key_hash)
    with _LOCK, _connection() as connection:
        row = connection.execute(f"SELECT * FROM access_keys WHERE {column} = ?", (value,)).fetchone()
        return _access_key_row(row) if row else None


def save_access_key(item: dict, *, create: bool = False) -> bool:
    initialize_storage()
    values = (
        item["name"], int(item["enabled"]), item["key_hash"], item["masked_key"], item.get("encrypted_key", ""),
        _json_dump(item["openai"]), _json_dump(item["anthropic"]), _json_dump(item.get("gemini", [])), item["updated_at"],
    )
    with _LOCK, _connection() as connection:
        if create:
            connection.execute(
                """INSERT INTO access_keys(name, enabled, key_hash, masked_key, encrypted_key, openai_json,
                   anthropic_json, gemini_json, updated_at, id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*values, item["id"], item["created_at"]),
            )
            return True
        cursor = connection.execute(
            """UPDATE access_keys SET name=?, enabled=?, key_hash=?, masked_key=?, encrypted_key=?, openai_json=?,
               anthropic_json=?, gemini_json=?, updated_at=? WHERE id=?""", (*values, item["id"]),
        )
        return cursor.rowcount == 1


def delete_access_key(key_id: str) -> bool:
    initialize_storage()
    with _LOCK, _connection() as connection:
        return connection.execute("DELETE FROM access_keys WHERE id = ?", (key_id,)).rowcount == 1


def _load_config(connection: sqlite3.Connection) -> dict:
    data = {
        row["key"]: _json_load(row["value_json"], None)
        for row in connection.execute("SELECT key, value_json FROM app_settings")
    }
    providers: list[dict] = []
    for row in connection.execute("SELECT * FROM providers ORDER BY position, id"):
        provider = _json_load(row["extra_json"], {})
        absent_fields = set(provider.pop("__absent_fields__", []))
        null_fields = set(provider.pop("__null_fields__", []))
        provider.update({
            "id": row["id"],
            "name": row["name"],
            "base_url": row["base_url"],
            "description": row["description"],
            "active_key_index": row["active_key_index"],
            "sort_level": row["sort_level"],
            "process_system_prompt": bool(row["process_system_prompt"]),
            "tags": _json_load(row["tags_json"], []),
        })
        if row["active_message_key_index"] is not None:
            provider["active_message_key_index"] = row["active_message_key_index"]
        if row["model_map_json"]:
            provider["model_map"] = _json_load(row["model_map_json"], {})
        keys = []
        for key_row in connection.execute(
            "SELECT * FROM provider_keys WHERE provider_id = ? ORDER BY key_index", (row["id"],)
        ):
            key = _json_load(key_row["extra_json"], {})
            key.update({"key": key_row["api_key"], "remark": key_row["remark"]})
            keys.append(key)
        provider["keys"] = keys
        for field in absent_fields:
            provider.pop(field, None)
        for field in null_fields:
            provider[field] = None
        providers.append(provider)
    data["providers"] = providers
    for kind, config_key in _SLOT_CONFIG_KEYS.items():
        slots = []
        for row in connection.execute(
            "SELECT * FROM active_slots WHERE slot_kind = ? ORDER BY slot_index", (kind,)
        ):
            slot = _json_load(row["extra_json"], {})
            slot.update({"provider_id": row["provider_id"], "model": row["model"]})
            if row["key_index"] is not None:
                slot["key_index"] = row["key_index"]
            if row["retry_attempts"] is not None:
                slot["retry_attempts"] = row["retry_attempts"]
            if row["timeout_seconds"] is not None:
                slot["timeout_seconds"] = row["timeout_seconds"]
            slots.append(slot)
        if slots:
            data[config_key] = slots
    return data


_SLOT_CONFIG_KEYS = {
    "openai": "active_openai_providers",
    "anthropic": "active_anthropic_providers",
    "gemini": "active_gemini_providers",
    "image": "active_image_providers",
    "message_legacy": "active_message_providers",
}

_OPTIONAL_PROVIDER_FIELDS = {
    "description", "active_key_index", "active_message_key_index", "sort_level",
    "process_system_prompt", "tags", "model_map",
}


def _save_config(connection: sqlite3.Connection, data: dict) -> None:
    provider_fields = {
        "id", "name", "base_url", "description", "keys", "active_key_index",
        "active_message_key_index", "sort_level", "process_system_prompt", "tags", "model_map",
    }
    slot_keys = set(_SLOT_CONFIG_KEYS.values())
    connection.execute("DELETE FROM active_slots")
    connection.execute("DELETE FROM provider_keys")
    connection.execute("DELETE FROM providers")
    connection.execute("DELETE FROM app_settings")

    for position, raw_provider in enumerate(data.get("providers") or []):
        provider = dict(raw_provider)
        provider_id = str(provider.get("id") or "")
        if not provider_id:
            continue
        connection.execute(
            """INSERT INTO providers (
                id, position, name, base_url, description, active_key_index,
                active_message_key_index, sort_level, process_system_prompt,
                tags_json, model_map_json, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                provider_id, position, str(provider.get("name") or ""), str(provider.get("base_url") or ""),
                str(provider.get("description") or ""), int(provider.get("active_key_index") or 0),
                provider.get("active_message_key_index"), int(provider.get("sort_level") or 0),
                int(bool(provider.get("process_system_prompt", False))), _json_dump(provider.get("tags") or []),
                _json_dump(provider["model_map"]) if provider.get("model_map") is not None else None,
                _json_dump({
                    **{key: value for key, value in provider.items() if key not in provider_fields},
                    "__absent_fields__": sorted(_OPTIONAL_PROVIDER_FIELDS - set(provider)),
                    "__null_fields__": sorted(
                        field for field in _OPTIONAL_PROVIDER_FIELDS if provider.get(field, object()) is None
                    ),
                }),
            ),
        )
        for key_index, raw_key in enumerate(provider.get("keys") or []):
            item = raw_key if isinstance(raw_key, dict) else {"key": str(raw_key)}
            connection.execute(
                "INSERT INTO provider_keys(provider_id, key_index, api_key, remark, extra_json) VALUES (?, ?, ?, ?, ?)",
                (
                    provider_id, key_index, str(item.get("key") or ""), str(item.get("remark") or ""),
                    _json_dump({key: value for key, value in item.items() if key not in {"key", "remark"}}),
                ),
            )

    for key, value in data.items():
        if key in slot_keys or key == "providers":
            continue
        connection.execute(
            "INSERT INTO app_settings(key, value_json) VALUES (?, ?)", (key, _json_dump(value)),
        )

    for kind, config_key in _SLOT_CONFIG_KEYS.items():
        for slot_index, raw_slot in enumerate(data.get(config_key) or []):
            slot = dict(raw_slot)
            connection.execute(
                """INSERT INTO active_slots(
                    slot_kind, slot_index, provider_id, key_index, model,
                    retry_attempts, timeout_seconds, extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    kind, slot_index, str(slot.get("provider_id") or ""), slot.get("key_index"),
                    str(slot.get("model") or ""), slot.get("retry_attempts"), slot.get("timeout_seconds"),
                    _json_dump({
                        key: value for key, value in slot.items()
                        if key not in {"provider_id", "key_index", "model", "retry_attempts", "timeout_seconds"}
                    }),
                ),
            )


def _save_usage_snapshot(connection: sqlite3.Connection, stats: dict) -> None:
    connection.execute("DELETE FROM usage_daily")
    connection.execute("DELETE FROM usage_summary")
    connection.execute(
        """INSERT INTO usage_summary(singleton, started_at, updated_at, total_requests, total_tokens)
        VALUES (1, ?, ?, ?, ?)""",
        (
            str(stats.get("started_at") or _utc_now_iso()), str(stats.get("updated_at") or _utc_now_iso()),
            int(stats.get("total_requests") or 0), int(stats.get("total_tokens") or 0),
        ),
    )
    for date, day_stats in (stats.get("daily") or {}).items():
        connection.execute(
            "INSERT INTO usage_daily(usage_date, request_count, token_count) VALUES (?, ?, ?)",
            (str(date), int(day_stats.get("requests") or 0), int(day_stats.get("tokens") or 0)),
        )


def record_usage(tokens: int, usage_date: str) -> None:
    initialize_storage()
    tokens = max(int(tokens or 0), 0)
    now = _utc_now_iso()
    with _LOCK, _connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute("SELECT singleton FROM usage_summary WHERE singleton = 1").fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO usage_summary(singleton, started_at, updated_at, total_requests, total_tokens) VALUES (1, ?, ?, 0, 0)",
                    (now, now),
                )
            connection.execute(
                "UPDATE usage_summary SET updated_at = ?, total_requests = total_requests + 1, total_tokens = total_tokens + ? WHERE singleton = 1",
                (now, tokens),
            )
            daily_row = connection.execute(
                "SELECT usage_date FROM usage_daily WHERE usage_date = ?", (usage_date,)
            ).fetchone()
            if daily_row is None:
                connection.execute(
                    "INSERT INTO usage_daily(usage_date, request_count, token_count) VALUES (?, 1, ?)",
                    (usage_date, tokens),
                )
            else:
                connection.execute(
                    "UPDATE usage_daily SET request_count = request_count + 1, token_count = token_count + ? WHERE usage_date = ?",
                    (tokens, usage_date),
                )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise


def _usage_key_filter(access_key_id: str) -> tuple[str, list]:
    if not access_key_id or access_key_id == "all":
        return "", []
    if access_key_id == "general":
        return "(access_key_id = ? OR access_key_id = '')", ["general"]
    return "access_key_id = ?", [access_key_id]


def load_usage_key_options() -> list[dict]:
    initialize_storage()
    with _LOCK, _connection() as connection:
        items = {row["id"]: {"id": row["id"], "name": row["name"], "enabled": bool(row["enabled"]), "deleted": False}
                 for row in connection.execute("SELECT id, name, enabled FROM access_keys ORDER BY created_at, id")}
        for row in connection.execute(
            """SELECT access_key_id, access_key_name FROM request_audit WHERE id IN (
               SELECT MAX(id) FROM request_audit WHERE access_key_id NOT IN ('', 'general', 'unauthenticated')
               GROUP BY access_key_id) ORDER BY id"""
        ):
            items.setdefault(row["access_key_id"], {
                "id": row["access_key_id"], "name": row["access_key_name"] or "历史专用 Key",
                "enabled": False, "deleted": True,
            })
        has_unauthenticated = connection.execute(
            "SELECT 1 FROM request_audit WHERE access_key_id = 'unauthenticated' LIMIT 1"
        ).fetchone()
    options = [{"id": "general", "name": "通用 Key", "enabled": True, "deleted": False}, *items.values()]
    if has_unauthenticated:
        options.append({"id": "unauthenticated", "name": "未认证请求", "enabled": False, "deleted": False})
    return options


def load_usage_stats(today: str, access_key_id: str = "all", timezone_offset_minutes: int = 0) -> dict:
    initialize_storage()
    with _LOCK, _connection() as connection:
        key_where, params = _usage_key_filter(access_key_id)
        clause = " WHERE " + key_where if key_where else ""
        rows = connection.execute(
            "SELECT substr(datetime(created_at, ?), 1, 10) AS usage_date, COUNT(*) AS requests, "
            "COALESCE(SUM(COALESCE(total_tokens, token_count)), 0) AS tokens, "
            "MIN(created_at) AS first_at, MAX(created_at) AS last_at FROM request_audit"
            + clause + " GROUP BY usage_date ORDER BY usage_date",
            [f"{int(timezone_offset_minutes):+d} minutes", *params],
        ).fetchall()
        daily = {row["usage_date"]: {"requests": row["requests"], "tokens": row["tokens"]} for row in rows}
        today_stats = daily.get(today, {"requests": 0, "tokens": 0})
        now = _utc_now_iso()
        stats = {
            "started_at": min((row["first_at"] for row in rows), default=now),
            "updated_at": max((row["last_at"] for row in rows), default=now),
            "total_requests": sum(row["requests"] for row in rows),
            "total_tokens": sum(row["tokens"] for row in rows), "daily": daily,
            "today_requests": today_stats["requests"], "today_tokens": today_stats["tokens"],
        }
        if key_where:
            return stats
        summary = connection.execute("SELECT * FROM usage_summary WHERE singleton = 1").fetchone()
        if summary is None:
            return stats
        # Preserve cumulative history from before request auditing was introduced.
        # Current daily buckets and today's usage share the per-Key audit source.
        daily_rows = connection.execute("SELECT * FROM usage_daily ORDER BY usage_date").fetchall()
        historical_daily = {
            row["usage_date"]: {"requests": row["request_count"], "tokens": row["token_count"]}
            for row in daily_rows
        }
        historical_daily.update(daily)
        if today in historical_daily:
            historical_daily[today] = today_stats
        stats.update({
            "started_at": min(summary["started_at"], stats["started_at"]),
            "updated_at": max(summary["updated_at"], stats["updated_at"]) if rows else summary["updated_at"],
            "total_requests": summary["total_requests"], "total_tokens": summary["total_tokens"],
            "daily": historical_daily,
        })
        return stats


def record_request_audit(
    *, request_id: str, model: str, status_code: int, total_latency_ms: int,
    first_token_latency_ms: int | None = None,
    token_count: int = 0, error_summary: str = "",
    input_tokens: int | None = None, output_tokens: int | None = None,
    total_tokens: int | None = None, client_stream: bool | None = None,
    upstream_stream: bool | None = None,
    access_key_id: str = "", access_key_name: str = "",
) -> None:
    """Persist one proxy request outcome without storing request content."""
    initialize_storage()
    safe_summary = str(error_summary or "").replace("\x00", " ")[:500]
    with _LOCK, _connection() as connection:
        connection.execute(
            """INSERT INTO request_audit(
                created_at, request_id, model, status_code, latency_ms,
                first_token_latency_ms, total_latency_ms, token_count,
                input_tokens, output_tokens, total_tokens, client_stream, upstream_stream,
                error_summary, access_key_id, access_key_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                _utc_now_iso(), str(request_id or ""), str(model or "unknown")[:200],
                int(status_code or 502), max(int(total_latency_ms or 0), 0),
                max(int(first_token_latency_ms), 0) if first_token_latency_ms is not None else None,
                max(int(total_latency_ms or 0), 0),
                max(int(token_count or 0), 0),
                max(int(input_tokens), 0) if input_tokens is not None else None,
                max(int(output_tokens), 0) if output_tokens is not None else None,
                max(int(total_tokens), 0) if total_tokens is not None else None,
                int(client_stream) if client_stream is not None else None,
                int(upstream_stream) if upstream_stream is not None else None,
                safe_summary,
                str(access_key_id or "")[:100], str(access_key_name or "")[:80],
            ),
        )


def _request_audit_row(row: sqlite3.Row) -> dict:
    item = dict(row)
    for key in ("client_stream", "upstream_stream"):
        if item[key] is not None:
            item[key] = bool(item[key])
    return item


def load_usage_stability(start_time: str | None, end_time: str | None, model: str = "all", status: str = "all", page: int = 1, page_size: int = 10, access_key_id: str = "all") -> dict:
    """Return filtered request-health aggregates for the admin dashboard."""
    initialize_storage()
    where: list[str] = []
    params: list[Any] = []
    key_where, key_params = _usage_key_filter(access_key_id)
    if key_where:
        where.append(key_where)
        params.extend(key_params)
    if start_time:
        where.append("created_at >= ?")
        params.append(start_time)
    if end_time:
        where.append("created_at < ?")
        params.append(end_time)
    if model and model != "all":
        where.append("model = ?")
        params.append(model)
    if status == "success":
        where.append("status_code BETWEEN 200 AND 399")
    elif status == "failed":
        where.append("(status_code < 200 OR status_code >= 400)")
    clause = " WHERE " + " AND ".join(where) if where else ""
    page = max(int(page or 1), 1)
    page_size = min(max(int(page_size or 10), 1), 100)
    with _LOCK, _connection() as connection:
        summary = connection.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(status_code BETWEEN 200 AND 399), 0) AS success, "
            "AVG(first_token_latency_ms) AS first_token_latency, "
            "COALESCE(AVG(total_latency_ms), 0) AS total_latency FROM request_audit" + clause,
            params,
        ).fetchone()
        total = int(summary["total"])
        success = int(summary["success"])
        trend_rows = connection.execute(
            "SELECT substr(created_at, 1, 13) || ':00:00Z' AS hour, COUNT(*) AS total, "
            "COALESCE(SUM(status_code BETWEEN 200 AND 399), 0) AS success "
            "FROM request_audit" + clause + " GROUP BY substr(created_at, 1, 13) ORDER BY hour",
            params,
        ).fetchall()
        model_rows = connection.execute(
            "SELECT model, COUNT(*) AS total, COALESCE(SUM(status_code BETWEEN 200 AND 399), 0) AS success, "
            "AVG(first_token_latency_ms) AS first_token_latency, "
            "COALESCE(AVG(total_latency_ms), 0) AS total_latency "
            "FROM request_audit" + clause + " GROUP BY model ORDER BY total DESC, model",
            params,
        ).fetchall()
        request_count = connection.execute("SELECT COUNT(*) AS total FROM request_audit" + clause, params).fetchone()["total"]
        page_count = max((int(request_count) + page_size - 1) // page_size, 1)
        page = min(page, page_count)
        request_rows = connection.execute(
            "SELECT created_at, request_id, model, status_code, first_token_latency_ms, total_latency_ms, "
            "input_tokens, output_tokens, total_tokens, client_stream, upstream_stream, error_summary, access_key_id, access_key_name "
            "FROM request_audit" + clause + " "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
    return {
        "summary": {
            "total": total, "success": success, "failed": total - success,
            "success_rate": (success / total * 100) if total else 0,
            "average_first_token_latency_ms": round(float(summary["first_token_latency"])) if summary["first_token_latency"] is not None else None,
            "average_total_latency_ms": round(float(summary["total_latency"])),
        },
        "trend": [
            {"hour": row["hour"], "total": row["total"], "success_rate": (row["success"] / row["total"] * 100) if row["total"] else 0}
            for row in trend_rows
        ],
        "models": [
            {"model": row["model"], "total": row["total"], "failed": row["total"] - row["success"],
             "success_rate": (row["success"] / row["total"] * 100) if row["total"] else 0,
             "average_first_token_latency_ms": round(float(row["first_token_latency"])) if row["first_token_latency"] is not None else None,
             "average_total_latency_ms": round(float(row["total_latency"]))}
            for row in model_rows
        ],
        "requests": [_request_audit_row(row) for row in request_rows],
        "pagination": {"page": page, "page_size": page_size, "total": int(request_count), "pages": page_count},
    }
