from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

logger = logging.getLogger(__name__)

_KEY_SLUG_RE = re.compile(r"[^a-z0-9]+")


def hash_api_key(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def make_key_prefix(secret: str) -> str:
    if len(secret) <= 16:
        return secret[:4] + "..." + secret[-2:]
    return f"{secret[:14]}...{secret[-4:]}"


def generate_api_key(name: str) -> str:
    slug = _KEY_SLUG_RE.sub("-", name.strip().lower()).strip("-")[:16] or "key"
    return f"sk-agy-{slug}-{secrets.token_hex(24)}"


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


@dataclass(frozen=True)
class ApiKeyRecord:
    id: int
    name: str
    key_hash: str
    key_prefix: str
    enabled: bool
    allowed_models: tuple[str, ...]
    rate_limit_rpm: int | None
    max_concurrent: int | None
    note: str
    created_at: str
    updated_at: str
    last_used_at: str | None = None
    total_requests: int = 0
    total_tokens: int = 0

    def to_public_dict(self, active_concurrent: int = 0) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "key_prefix": self.key_prefix,
            "enabled": self.enabled,
            "allowed_models": list(self.allowed_models),
            "rate_limit_rpm": self.rate_limit_rpm,
            "max_concurrent": self.max_concurrent,
            "note": self.note,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_used_at": self.last_used_at,
            "total_requests": self.total_requests,
            "total_tokens": self.total_tokens,
            "active_concurrent": active_concurrent,
        }


@dataclass(frozen=True)
class RequestLogEntry:
    key_id: int | None
    key_name: str
    endpoint: str
    model: str
    stream: bool
    status_code: int
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    finish_reason: str = ""
    error_message: str = ""


class BridgeStore(Protocol):
    backend_name: str

    async def init(self, seed_keys: tuple[tuple[str, str], ...] = ()) -> None: ...
    async def close(self) -> None: ...
    async def authenticate_key(self, secret: str) -> ApiKeyRecord | None: ...
    async def list_keys(self) -> list[ApiKeyRecord]: ...
    async def create_key(
        self,
        *,
        name: str,
        note: str = "",
        allowed_models: list[str] | None = None,
        rate_limit_rpm: int | None = None,
        max_concurrent: int | None = None,
        enabled: bool = True,
        secret: str | None = None,
    ) -> tuple[ApiKeyRecord, str]: ...
    async def update_key(
        self,
        key_id: int,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        allowed_models: list[str] | None = None,
        rate_limit_rpm: int | None = None,
        rate_limit_rpm_set: bool = False,
        max_concurrent: int | None = None,
        max_concurrent_set: bool = False,
        note: str | None = None,
    ) -> ApiKeyRecord | None: ...
    async def rotate_key(self, key_id: int) -> tuple[ApiKeyRecord, str] | None: ...
    async def delete_key(self, key_id: int) -> bool: ...
    async def record_request(self, entry: RequestLogEntry) -> None: ...
    async def query_logs(
        self,
        *,
        key_name: str | None = None,
        model: str | None = None,
        status_group: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]: ...
    async def get_stats(self, *, hours: int = 24) -> dict[str, Any]: ...


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS api_keys (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    key_hash TEXT NOT NULL UNIQUE,
    key_prefix TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    allowed_models JSONB NOT NULL DEFAULT '[]'::jsonb,
    rate_limit_rpm INTEGER,
    max_concurrent INTEGER,
    note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS request_logs (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    key_id BIGINT REFERENCES api_keys(id) ON DELETE SET NULL,
    key_name TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    stream BOOLEAN NOT NULL DEFAULT FALSE,
    status_code INTEGER NOT NULL,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    finish_reason TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_request_logs_created_at
    ON request_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_request_logs_key_name_created_at
    ON request_logs (key_name, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_request_logs_model_created_at
    ON request_logs (model, created_at DESC);
"""


def _normalize_models(models: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not models:
        return ()
    seen: list[str] = []
    for m in models:
        item = str(m).strip()
        if item and item not in seen:
            seen.append(item)
    return tuple(seen)


class MemoryStore:
    """In-memory store used when DATABASE_URL is not configured or in tests."""

    backend_name = "memory"

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._next_key_id = 1
        self._next_log_id = 1
        self._keys: dict[int, ApiKeyRecord] = {}
        self._hash_to_id: dict[str, int] = {}
        self._logs: list[dict[str, Any]] = []

    async def init(self, seed_keys: tuple[tuple[str, str], ...] = ()) -> None:
        async with self._lock:
            if self._keys:
                return
            now = _iso(datetime.now(timezone.utc)) or ""
            for name, secret in seed_keys:
                h = hash_api_key(secret)
                if h in self._hash_to_id:
                    continue
                rec = ApiKeyRecord(
                    id=self._next_key_id,
                    name=name,
                    key_hash=h,
                    key_prefix=make_key_prefix(secret),
                    enabled=True,
                    allowed_models=(),
                    rate_limit_rpm=None,
                    max_concurrent=None,
                    note="seeded from env",
                    created_at=now,
                    updated_at=now,
                )
                self._keys[rec.id] = rec
                self._hash_to_id[h] = rec.id
                self._next_key_id += 1

    async def close(self) -> None:
        return None

    async def authenticate_key(self, secret: str) -> ApiKeyRecord | None:
        h = hash_api_key(secret)
        async with self._lock:
            key_id = self._hash_to_id.get(h)
            if key_id is None:
                return None
            rec = self._keys.get(key_id)
            if rec is None or not rec.enabled:
                return None
            return rec

    async def list_keys(self) -> list[ApiKeyRecord]:
        async with self._lock:
            counts: dict[int, tuple[int, int]] = {}
            for log in self._logs:
                kid = log["key_id"]
                if kid is not None:
                    reqs, toks = counts.get(kid, (0, 0))
                    counts[kid] = (reqs + 1, toks + int(log["total_tokens"]))
            out: list[ApiKeyRecord] = []
            for rec in sorted(self._keys.values(), key=lambda r: r.id):
                reqs, toks = counts.get(rec.id, (0, 0))
                out.append(
                    ApiKeyRecord(
                        id=rec.id,
                        name=rec.name,
                        key_hash=rec.key_hash,
                        key_prefix=rec.key_prefix,
                        enabled=rec.enabled,
                        allowed_models=rec.allowed_models,
                        rate_limit_rpm=rec.rate_limit_rpm,
                        max_concurrent=rec.max_concurrent,
                        note=rec.note,
                        created_at=rec.created_at,
                        updated_at=rec.updated_at,
                        last_used_at=rec.last_used_at,
                        total_requests=reqs,
                        total_tokens=toks,
                    )
                )
            return out

    async def create_key(
        self,
        *,
        name: str,
        note: str = "",
        allowed_models: list[str] | None = None,
        rate_limit_rpm: int | None = None,
        max_concurrent: int | None = None,
        enabled: bool = True,
        secret: str | None = None,
    ) -> tuple[ApiKeyRecord, str]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Key name is required")
        plain = secret or generate_api_key(clean_name)
        h = hash_api_key(plain)
        now = _iso(datetime.now(timezone.utc)) or ""
        async with self._lock:
            for existing in self._keys.values():
                if existing.name == clean_name:
                    raise ValueError(f"API key name '{clean_name}' already exists")
            rec = ApiKeyRecord(
                id=self._next_key_id,
                name=clean_name,
                key_hash=h,
                key_prefix=make_key_prefix(plain),
                enabled=bool(enabled),
                allowed_models=_normalize_models(allowed_models),
                rate_limit_rpm=rate_limit_rpm if rate_limit_rpm and rate_limit_rpm > 0 else None,
                max_concurrent=max_concurrent if max_concurrent and max_concurrent > 0 else None,
                note=note.strip(),
                created_at=now,
                updated_at=now,
            )
            self._keys[rec.id] = rec
            self._hash_to_id[h] = rec.id
            self._next_key_id += 1
            return rec, plain

    async def update_key(
        self,
        key_id: int,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        allowed_models: list[str] | None = None,
        rate_limit_rpm: int | None = None,
        rate_limit_rpm_set: bool = False,
        max_concurrent: int | None = None,
        max_concurrent_set: bool = False,
        note: str | None = None,
    ) -> ApiKeyRecord | None:
        now = _iso(datetime.now(timezone.utc)) or ""
        async with self._lock:
            old = self._keys.get(key_id)
            if old is None:
                return None
            new_name = old.name if name is None else name.strip()
            if not new_name:
                raise ValueError("Key name cannot be empty")
            for existing in self._keys.values():
                if existing.id != key_id and existing.name == new_name:
                    raise ValueError(f"API key name '{new_name}' already exists")
            new_rpm = old.rate_limit_rpm
            if rate_limit_rpm_set:
                new_rpm = rate_limit_rpm if rate_limit_rpm and rate_limit_rpm > 0 else None
            new_conc = old.max_concurrent
            if max_concurrent_set:
                new_conc = max_concurrent if max_concurrent and max_concurrent > 0 else None
            updated = ApiKeyRecord(
                id=old.id,
                name=new_name,
                key_hash=old.key_hash,
                key_prefix=old.key_prefix,
                enabled=old.enabled if enabled is None else bool(enabled),
                allowed_models=old.allowed_models
                if allowed_models is None
                else _normalize_models(allowed_models),
                rate_limit_rpm=new_rpm,
                max_concurrent=new_conc,
                note=old.note if note is None else note.strip(),
                created_at=old.created_at,
                updated_at=now,
                last_used_at=old.last_used_at,
            )
            self._keys[key_id] = updated
            return updated

    async def rotate_key(self, key_id: int) -> tuple[ApiKeyRecord, str] | None:
        now = _iso(datetime.now(timezone.utc)) or ""
        async with self._lock:
            old = self._keys.get(key_id)
            if old is None:
                return None
            plain = generate_api_key(old.name)
            new_hash = hash_api_key(plain)
            self._hash_to_id.pop(old.key_hash, None)
            updated = ApiKeyRecord(
                id=old.id,
                name=old.name,
                key_hash=new_hash,
                key_prefix=make_key_prefix(plain),
                enabled=old.enabled,
                allowed_models=old.allowed_models,
                rate_limit_rpm=old.rate_limit_rpm,
                max_concurrent=old.max_concurrent,
                note=old.note,
                created_at=old.created_at,
                updated_at=now,
                last_used_at=old.last_used_at,
            )
            self._keys[key_id] = updated
            self._hash_to_id[new_hash] = key_id
            return updated, plain

    async def delete_key(self, key_id: int) -> bool:
        async with self._lock:
            old = self._keys.pop(key_id, None)
            if old is None:
                return False
            self._hash_to_id.pop(old.key_hash, None)
            return True

    async def record_request(self, entry: RequestLogEntry) -> None:
        now_dt = datetime.now(timezone.utc)
        now = _iso(now_dt) or ""
        async with self._lock:
            self._logs.append(
                {
                    "id": self._next_log_id,
                    "created_at": now,
                    "_dt": now_dt,
                    "key_id": entry.key_id,
                    "key_name": entry.key_name,
                    "endpoint": entry.endpoint,
                    "model": entry.model,
                    "stream": entry.stream,
                    "status_code": entry.status_code,
                    "latency_ms": entry.latency_ms,
                    "prompt_tokens": entry.prompt_tokens,
                    "completion_tokens": entry.completion_tokens,
                    "cached_tokens": entry.cached_tokens,
                    "total_tokens": entry.total_tokens,
                    "finish_reason": entry.finish_reason,
                    "error_message": entry.error_message,
                }
            )
            self._next_log_id += 1
            if entry.key_id is not None and entry.key_id in self._keys:
                old = self._keys[entry.key_id]
                self._keys[entry.key_id] = ApiKeyRecord(
                    id=old.id,
                    name=old.name,
                    key_hash=old.key_hash,
                    key_prefix=old.key_prefix,
                    enabled=old.enabled,
                    allowed_models=old.allowed_models,
                    rate_limit_rpm=old.rate_limit_rpm,
                    max_concurrent=old.max_concurrent,
                    note=old.note,
                    created_at=old.created_at,
                    updated_at=old.updated_at,
                    last_used_at=now,
                )

    async def query_logs(
        self,
        *,
        key_name: str | None = None,
        model: str | None = None,
        status_group: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        async with self._lock:
            filtered = []
            for row in reversed(self._logs):
                if key_name and row["key_name"] != key_name:
                    continue
                if model and row["model"] != model:
                    continue
                if status_group == "ok" and not (200 <= row["status_code"] < 300):
                    continue
                if status_group == "error" and row["status_code"] < 400:
                    continue
                filtered.append({k: v for k, v in row.items() if k != "_dt"})
            total = len(filtered)
            return filtered[offset : offset + limit], total

    async def get_stats(self, *, hours: int = 24) -> dict[str, Any]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        async with self._lock:
            recent = [r for r in self._logs if r["_dt"] >= cutoff]
            total_requests = len(recent)
            success_requests = sum(1 for r in recent if 200 <= r["status_code"] < 300)
            error_requests = total_requests - success_requests
            prompt_tokens = sum(r["prompt_tokens"] for r in recent)
            completion_tokens = sum(r["completion_tokens"] for r in recent)
            cached_tokens = sum(r["cached_tokens"] for r in recent)
            total_tokens = sum(r["total_tokens"] for r in recent)
            avg_latency = (
                round(sum(r["latency_ms"] for r in recent) / total_requests)
                if total_requests
                else 0
            )

            by_key: dict[str, dict[str, Any]] = {}
            by_model: dict[str, dict[str, Any]] = {}
            buckets: dict[str, dict[str, Any]] = {}
            for r in recent:
                kn = r["key_name"] or "unknown"
                bk = by_key.setdefault(
                    kn,
                    {
                        "key_name": kn,
                        "requests": 0,
                        "errors": 0,
                        "total_tokens": 0,
                        "avg_latency_ms": 0,
                        "_lat_sum": 0,
                    },
                )
                bk["requests"] += 1
                if r["status_code"] >= 400:
                    bk["errors"] += 1
                bk["total_tokens"] += r["total_tokens"]
                bk["_lat_sum"] += r["latency_ms"]

                m = r["model"] or "(none)"
                if r["model"]:
                    bm = by_model.setdefault(
                        m,
                        {
                            "model": m,
                            "requests": 0,
                            "errors": 0,
                            "total_tokens": 0,
                            "avg_latency_ms": 0,
                            "_lat_sum": 0,
                        },
                    )
                    bm["requests"] += 1
                    if r["status_code"] >= 400:
                        bm["errors"] += 1
                    bm["total_tokens"] += r["total_tokens"]
                    bm["_lat_sum"] += r["latency_ms"]

                hour_key = r["_dt"].replace(minute=0, second=0, microsecond=0).isoformat()
                tb = buckets.setdefault(
                    hour_key,
                    {"bucket": hour_key, "requests": 0, "errors": 0, "total_tokens": 0},
                )
                tb["requests"] += 1
                if r["status_code"] >= 400:
                    tb["errors"] += 1
                tb["total_tokens"] += r["total_tokens"]

            key_list = []
            for v in by_key.values():
                v["avg_latency_ms"] = (
                    round(v.pop("_lat_sum") / v["requests"]) if v["requests"] else 0
                )
                key_list.append(v)
            model_list = []
            for v in by_model.values():
                v["avg_latency_ms"] = (
                    round(v.pop("_lat_sum") / v["requests"]) if v["requests"] else 0
                )
                model_list.append(v)

            return {
                "window_hours": hours,
                "summary": {
                    "total_requests": total_requests,
                    "success_requests": success_requests,
                    "error_requests": error_requests,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cached_tokens": cached_tokens,
                    "total_tokens": total_tokens,
                    "avg_latency_ms": avg_latency,
                },
                "by_key": sorted(key_list, key=lambda x: x["requests"], reverse=True),
                "by_model": sorted(model_list, key=lambda x: x["requests"], reverse=True),
                "timeline": sorted(buckets.values(), key=lambda x: x["bucket"]),
            }


class PostgresStore:
    """PostgreSQL store using psycopg (v3) via thread-offloaded queries."""

    backend_name = "postgres"

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: Any = None
        self._thread_lock = threading.Lock()

    def _connect_locked(self) -> Any:
        import psycopg

        if self._conn is not None and not self._conn.closed:
            return self._conn
        self._conn = psycopg.connect(self._dsn, autocommit=True)
        return self._conn

    def _run_sync(self, fn: Any) -> Any:
        import psycopg

        with self._thread_lock:
            for attempt in range(2):
                try:
                    conn = self._connect_locked()
                    return fn(conn)
                except psycopg.OperationalError:
                    if self._conn is not None:
                        try:
                            self._conn.close()
                        except Exception:
                            pass
                        self._conn = None
                    if attempt == 1:
                        raise

    async def _exec(self, fn: Any) -> Any:
        return await asyncio.to_thread(self._run_sync, fn)

    @staticmethod
    def _row_to_key(row: tuple[Any, ...]) -> ApiKeyRecord:
        allowed = row[5]
        if isinstance(allowed, str):
            allowed = json.loads(allowed)
        return ApiKeyRecord(
            id=int(row[0]),
            name=str(row[1]),
            key_hash=str(row[2]),
            key_prefix=str(row[3]),
            enabled=bool(row[4]),
            allowed_models=tuple(str(x) for x in (allowed or ())),
            rate_limit_rpm=int(row[6]) if row[6] is not None else None,
            max_concurrent=int(row[7]) if row[7] is not None else None,
            note=str(row[8] or ""),
            created_at=_iso(row[9]) or "",
            updated_at=_iso(row[10]) or "",
            last_used_at=_iso(row[11]),
            total_requests=int(row[12]) if len(row) > 12 and row[12] is not None else 0,
            total_tokens=int(row[13]) if len(row) > 13 and row[13] is not None else 0,
        )

    async def init(self, seed_keys: tuple[tuple[str, str], ...] = ()) -> None:
        def _init(conn: Any) -> None:
            with conn.cursor() as cur:
                cur.execute(_SCHEMA_SQL)
                cur.execute("SELECT COUNT(*) FROM api_keys")
                count = int(cur.fetchone()[0])
                if count == 0 and seed_keys:
                    for name, secret in seed_keys:
                        h = hash_api_key(secret)
                        prefix = make_key_prefix(secret)
                        cur.execute(
                            """
                            INSERT INTO api_keys (name, key_hash, key_prefix, enabled, note)
                            VALUES (%s, %s, %s, TRUE, %s)
                            ON CONFLICT DO NOTHING
                            """,
                            (name, h, prefix, "migrated from .env"),
                        )
                    logger.info(
                        "Seeded %d initial API key(s) into PostgreSQL api_keys table",
                        len(seed_keys),
                    )

        await self._exec(_init)

    async def close(self) -> None:
        def _close() -> None:
            with self._thread_lock:
                if self._conn is not None:
                    try:
                        self._conn.close()
                    except Exception:
                        pass
                    self._conn = None

        await asyncio.to_thread(_close)

    async def authenticate_key(self, secret: str) -> ApiKeyRecord | None:
        h = hash_api_key(secret)

        def _query(conn: Any) -> ApiKeyRecord | None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, name, key_hash, key_prefix, enabled, allowed_models,
                           rate_limit_rpm, max_concurrent, note, created_at, updated_at, last_used_at
                    FROM api_keys
                    WHERE key_hash = %s AND enabled = TRUE
                    """,
                    (h,),
                )
                row = cur.fetchone()
                return self._row_to_key(row) if row else None

        return await self._exec(_query)

    async def list_keys(self) -> list[ApiKeyRecord]:
        def _query(conn: Any) -> list[ApiKeyRecord]:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT k.id, k.name, k.key_hash, k.key_prefix, k.enabled, k.allowed_models,
                           k.rate_limit_rpm, k.max_concurrent, k.note, k.created_at, k.updated_at,
                           k.last_used_at,
                           COALESCE(s.req_cnt, 0) AS total_requests,
                           COALESCE(s.tok_sum, 0) AS total_tokens
                    FROM api_keys k
                    LEFT JOIN (
                        SELECT key_id, COUNT(*) AS req_cnt, COALESCE(SUM(total_tokens), 0) AS tok_sum
                        FROM request_logs
                        WHERE key_id IS NOT NULL
                        GROUP BY key_id
                    ) s ON s.key_id = k.id
                    ORDER BY k.id ASC
                    """
                )
                return [self._row_to_key(r) for r in cur.fetchall()]

        return await self._exec(_query)

    async def create_key(
        self,
        *,
        name: str,
        note: str = "",
        allowed_models: list[str] | None = None,
        rate_limit_rpm: int | None = None,
        max_concurrent: int | None = None,
        enabled: bool = True,
        secret: str | None = None,
    ) -> tuple[ApiKeyRecord, str]:
        import psycopg

        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Key name is required")
        plain = secret or generate_api_key(clean_name)
        h = hash_api_key(plain)
        prefix = make_key_prefix(plain)
        models_json = json.dumps(list(_normalize_models(allowed_models)))
        rpm = rate_limit_rpm if rate_limit_rpm and rate_limit_rpm > 0 else None
        conc = max_concurrent if max_concurrent and max_concurrent > 0 else None

        def _insert(conn: Any) -> ApiKeyRecord:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        """
                        INSERT INTO api_keys (
                            name, key_hash, key_prefix, enabled, allowed_models,
                            rate_limit_rpm, max_concurrent, note
                        )
                        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                        RETURNING id, name, key_hash, key_prefix, enabled, allowed_models,
                                  rate_limit_rpm, max_concurrent, note, created_at, updated_at, last_used_at
                        """,
                        (
                            clean_name,
                            h,
                            prefix,
                            bool(enabled),
                            models_json,
                            rpm,
                            conc,
                            note.strip(),
                        ),
                    )
                except psycopg.errors.UniqueViolation as exc:
                    raise ValueError(f"API key name '{clean_name}' already exists") from exc
                row = cur.fetchone()
                return self._row_to_key(row)

        rec = await self._exec(_insert)
        return rec, plain

    async def update_key(
        self,
        key_id: int,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        allowed_models: list[str] | None = None,
        rate_limit_rpm: int | None = None,
        rate_limit_rpm_set: bool = False,
        max_concurrent: int | None = None,
        max_concurrent_set: bool = False,
        note: str | None = None,
    ) -> ApiKeyRecord | None:
        import psycopg

        sets: list[str] = ["updated_at = NOW()"]
        params: list[Any] = []
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Key name cannot be empty")
            sets.append("name = %s")
            params.append(clean_name)
        if enabled is not None:
            sets.append("enabled = %s")
            params.append(bool(enabled))
        if allowed_models is not None:
            sets.append("allowed_models = %s::jsonb")
            params.append(json.dumps(list(_normalize_models(allowed_models))))
        if rate_limit_rpm_set:
            sets.append("rate_limit_rpm = %s")
            params.append(rate_limit_rpm if rate_limit_rpm and rate_limit_rpm > 0 else None)
        if max_concurrent_set:
            sets.append("max_concurrent = %s")
            params.append(max_concurrent if max_concurrent and max_concurrent > 0 else None)
        if note is not None:
            sets.append("note = %s")
            params.append(note.strip())

        params.append(key_id)
        sql = (
            f"UPDATE api_keys SET {', '.join(sets)} WHERE id = %s "
            "RETURNING id, name, key_hash, key_prefix, enabled, allowed_models, "
            "rate_limit_rpm, max_concurrent, note, created_at, updated_at, last_used_at"
        )

        def _update(conn: Any) -> ApiKeyRecord | None:
            with conn.cursor() as cur:
                try:
                    cur.execute(sql, tuple(params))
                except psycopg.errors.UniqueViolation as exc:
                    raise ValueError(f"API key name '{name}' already exists") from exc
                row = cur.fetchone()
                return self._row_to_key(row) if row else None

        return await self._exec(_update)

    async def rotate_key(self, key_id: int) -> tuple[ApiKeyRecord, str] | None:
        def _rotate(conn: Any) -> tuple[ApiKeyRecord, str] | None:
            with conn.cursor() as cur:
                cur.execute("SELECT name FROM api_keys WHERE id = %s", (key_id,))
                row = cur.fetchone()
                if not row:
                    return None
                plain = generate_api_key(str(row[0]))
                new_hash = hash_api_key(plain)
                new_prefix = make_key_prefix(plain)
                cur.execute(
                    """
                    UPDATE api_keys
                    SET key_hash = %s, key_prefix = %s, updated_at = NOW()
                    WHERE id = %s
                    RETURNING id, name, key_hash, key_prefix, enabled, allowed_models,
                              rate_limit_rpm, max_concurrent, note, created_at, updated_at, last_used_at
                    """,
                    (new_hash, new_prefix, key_id),
                )
                updated = cur.fetchone()
                return (self._row_to_key(updated), plain) if updated else None

        return await self._exec(_rotate)

    async def delete_key(self, key_id: int) -> bool:
        def _delete(conn: Any) -> bool:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM api_keys WHERE id = %s", (key_id,))
                return cur.rowcount > 0

        return await self._exec(_delete)

    async def record_request(self, entry: RequestLogEntry) -> None:
        def _record(conn: Any) -> None:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO request_logs (
                        key_id, key_name, endpoint, model, stream, status_code, latency_ms,
                        prompt_tokens, completion_tokens, cached_tokens, total_tokens,
                        finish_reason, error_message
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        entry.key_id,
                        entry.key_name,
                        entry.endpoint,
                        entry.model,
                        entry.stream,
                        entry.status_code,
                        entry.latency_ms,
                        entry.prompt_tokens,
                        entry.completion_tokens,
                        entry.cached_tokens,
                        entry.total_tokens,
                        entry.finish_reason,
                        entry.error_message[:2000],
                    ),
                )
                if entry.key_id is not None:
                    cur.execute(
                        "UPDATE api_keys SET last_used_at = NOW() WHERE id = %s",
                        (entry.key_id,),
                    )

        try:
            await self._exec(_record)
        except Exception:
            logger.exception("Failed to write request log to PostgreSQL")

    async def query_logs(
        self,
        *,
        key_name: str | None = None,
        model: str | None = None,
        status_group: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        if key_name:
            where.append("key_name = %s")
            params.append(key_name)
        if model:
            where.append("model = %s")
            params.append(model)
        if status_group == "ok":
            where.append("status_code >= 200 AND status_code < 300")
        elif status_group == "error":
            where.append("status_code >= 400")

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""

        def _query(conn: Any) -> tuple[list[dict[str, Any]], int]:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM request_logs {where_sql}", tuple(params))
                total = int(cur.fetchone()[0])
                cur.execute(
                    f"""
                    SELECT id, created_at, key_id, key_name, endpoint, model, stream,
                           status_code, latency_ms, prompt_tokens, completion_tokens,
                           cached_tokens, total_tokens, finish_reason, error_message
                    FROM request_logs
                    {where_sql}
                    ORDER BY id DESC
                    LIMIT %s OFFSET %s
                    """,
                    tuple(params) + (limit, offset),
                )
                rows = []
                for r in cur.fetchall():
                    rows.append(
                        {
                            "id": int(r[0]),
                            "created_at": _iso(r[1]),
                            "key_id": int(r[2]) if r[2] is not None else None,
                            "key_name": str(r[3]),
                            "endpoint": str(r[4]),
                            "model": str(r[5]),
                            "stream": bool(r[6]),
                            "status_code": int(r[7]),
                            "latency_ms": int(r[8]),
                            "prompt_tokens": int(r[9]),
                            "completion_tokens": int(r[10]),
                            "cached_tokens": int(r[11]),
                            "total_tokens": int(r[12]),
                            "finish_reason": str(r[13]),
                            "error_message": str(r[14]),
                        }
                    )
                return rows, total

        return await self._exec(_query)

    async def get_stats(self, *, hours: int = 24) -> dict[str, Any]:
        def _query(conn: Any) -> dict[str, Any]:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        COUNT(*),
                        COUNT(*) FILTER (WHERE status_code >= 200 AND status_code < 300),
                        COUNT(*) FILTER (WHERE status_code >= 400),
                        COALESCE(SUM(prompt_tokens), 0),
                        COALESCE(SUM(completion_tokens), 0),
                        COALESCE(SUM(cached_tokens), 0),
                        COALESCE(SUM(total_tokens), 0),
                        COALESCE(ROUND(AVG(latency_ms)), 0)
                    FROM request_logs
                    WHERE created_at >= NOW() - (%s * INTERVAL '1 hour')
                    """,
                    (hours,),
                )
                s = cur.fetchone()
                summary = {
                    "total_requests": int(s[0]),
                    "success_requests": int(s[1]),
                    "error_requests": int(s[2]),
                    "prompt_tokens": int(s[3]),
                    "completion_tokens": int(s[4]),
                    "cached_tokens": int(s[5]),
                    "total_tokens": int(s[6]),
                    "avg_latency_ms": int(s[7]),
                }

                cur.execute(
                    """
                    SELECT
                        key_name,
                        COUNT(*) AS reqs,
                        COUNT(*) FILTER (WHERE status_code >= 400) AS errs,
                        COALESCE(SUM(total_tokens), 0) AS toks,
                        COALESCE(ROUND(AVG(latency_ms)), 0) AS avg_lat
                    FROM request_logs
                    WHERE created_at >= NOW() - (%s * INTERVAL '1 hour')
                    GROUP BY key_name
                    ORDER BY reqs DESC
                    """,
                    (hours,),
                )
                by_key = [
                    {
                        "key_name": str(r[0]),
                        "requests": int(r[1]),
                        "errors": int(r[2]),
                        "total_tokens": int(r[3]),
                        "avg_latency_ms": int(r[4]),
                    }
                    for r in cur.fetchall()
                ]

                cur.execute(
                    """
                    SELECT
                        model,
                        COUNT(*) AS reqs,
                        COUNT(*) FILTER (WHERE status_code >= 400) AS errs,
                        COALESCE(SUM(total_tokens), 0) AS toks,
                        COALESCE(ROUND(AVG(latency_ms)), 0) AS avg_lat
                    FROM request_logs
                    WHERE created_at >= NOW() - (%s * INTERVAL '1 hour')
                      AND model <> ''
                    GROUP BY model
                    ORDER BY reqs DESC
                    """,
                    (hours,),
                )
                by_model = [
                    {
                        "model": str(r[0]),
                        "requests": int(r[1]),
                        "errors": int(r[2]),
                        "total_tokens": int(r[3]),
                        "avg_latency_ms": int(r[4]),
                    }
                    for r in cur.fetchall()
                ]

                cur.execute(
                    """
                    SELECT
                        date_trunc('hour', created_at) AS bucket,
                        COUNT(*) AS reqs,
                        COUNT(*) FILTER (WHERE status_code >= 400) AS errs,
                        COALESCE(SUM(total_tokens), 0) AS toks
                    FROM request_logs
                    WHERE created_at >= NOW() - (%s * INTERVAL '1 hour')
                    GROUP BY bucket
                    ORDER BY bucket ASC
                    """,
                    (hours,),
                )
                timeline = [
                    {
                        "bucket": _iso(r[0]),
                        "requests": int(r[1]),
                        "errors": int(r[2]),
                        "total_tokens": int(r[3]),
                    }
                    for r in cur.fetchall()
                ]

                return {
                    "window_hours": hours,
                    "summary": summary,
                    "by_key": by_key,
                    "by_model": by_model,
                    "timeline": timeline,
                }

        return await self._exec(_query)
