from __future__ import annotations

import os
import shlex
from dataclasses import dataclass, field


def _parse_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _parse_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _parse_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be a boolean, got {raw!r}")


def _parse_api_keys(
    primary_key: str,
    extra_keys_raw: str,
    *,
    primary_name: str = "default",
    allow_empty: bool = False,
) -> tuple[tuple[str, str], ...]:
    entries: list[tuple[str, str]] = []
    if primary_key:
        entries.append((primary_name or "default", primary_key))

    if extra_keys_raw:
        unnamed_idx = 0
        for raw_item in extra_keys_raw.replace("\n", ",").split(","):
            item = raw_item.strip()
            if not item:
                continue
            if ":" in item:
                name, secret = item.split(":", 1)
                name = name.strip()
                secret = secret.strip()
                if not name or not secret:
                    raise ValueError(
                        "Each named entry in BRIDGE_API_KEYS must be 'name:secret'"
                    )
            else:
                unnamed_idx += 1
                name = f"key-{unnamed_idx}"
                secret = item
            entries.append((name, secret))

    if not entries and not allow_empty:
        raise ValueError(
            "At least one API key must be set via BRIDGE_API_KEY or BRIDGE_API_KEYS"
        )
    return tuple(entries)


@dataclass(frozen=True)
class BridgeConfig:
    host: str = "127.0.0.1"
    port: int = 18080
    api_key: str = ""
    api_keys: tuple[tuple[str, str], ...] = ()
    database_url: str = ""
    admin_host: str = "127.0.0.1"
    admin_port: int = 0
    vouch_public_url: str = "https://auth.wecan.wang"
    vouch_dev_mock: bool = False
    vouch_dev_user_id: str = "00000000-0000-0000-0000-000000000001"
    vouch_dev_user_name: str = "dev"
    vouch_dev_display_name: str = "Local Dev"
    vouch_dev_email: str = "dev@localhost"
    vouch_dev_role: str = "admin"
    vouch_dev_app: str = "agy-acp-bridge"
    agy_bin: str = "agy"
    agy_gemini_dir: str = field(
        default_factory=lambda: os.path.expanduser("~/.rakazo-antigravity")
    )
    agy_extra_args: tuple[str, ...] = ()
    model_cache_ttl: float = 300.0
    max_concurrent: int = 4
    turn_timeout: float = 300.0
    probe_timeout: float = 45.0
    tool_batch_ms: int = 80
    max_request_bytes: int = 32 * 1024 * 1024
    log_level: str = "INFO"

    def resolved_api_keys(self) -> tuple[tuple[str, str], ...]:
        if self.api_keys:
            return self.api_keys
        if self.api_key:
            return (("default", self.api_key),)
        return ()

    @classmethod
    def from_env(cls) -> BridgeConfig:
        database_url = os.environ.get("DATABASE_URL", "").strip()
        primary_key = os.environ.get("BRIDGE_API_KEY", "").strip()
        primary_name = os.environ.get("BRIDGE_PRIMARY_KEY_NAME", "default").strip() or "default"
        extra_keys_raw = os.environ.get("BRIDGE_API_KEYS", "").strip()
        resolved_keys = _parse_api_keys(
            primary_key,
            extra_keys_raw,
            primary_name=primary_name,
            allow_empty=bool(database_url),
        )

        extra_raw = os.environ.get("AGY_EXTRA_ARGS", "").strip()
        extra_args = tuple(shlex.split(extra_raw)) if extra_raw else ()

        gemini_dir = os.environ.get("AGY_GEMINI_DIR", "").strip()
        if not gemini_dir:
            gemini_dir = os.path.expanduser("~/.rakazo-antigravity")
        else:
            gemini_dir = os.path.expanduser(gemini_dir)

        return cls(
            host=os.environ.get("BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=_parse_int("BRIDGE_PORT", 18080, minimum=0),
            api_key=primary_key or (resolved_keys[0][1] if resolved_keys else ""),
            api_keys=resolved_keys,
            database_url=database_url,
            admin_host=os.environ.get("ADMIN_HOST", "127.0.0.1").strip() or "127.0.0.1",
            admin_port=_parse_int("ADMIN_PORT", 0, minimum=0),
            vouch_public_url=(
                os.environ.get("VOUCH_PUBLIC_URL", "https://auth.wecan.wang").strip().rstrip("/")
                or "https://auth.wecan.wang"
            ),
            vouch_dev_mock=_parse_bool("VOUCH_DEV_MOCK", False),
            vouch_dev_user_id=(
                os.environ.get("VOUCH_DEV_USER_ID", "00000000-0000-0000-0000-000000000001").strip()
                or "00000000-0000-0000-0000-000000000001"
            ),
            vouch_dev_user_name=os.environ.get("VOUCH_DEV_USER_NAME", "dev").strip() or "dev",
            vouch_dev_display_name=(
                os.environ.get("VOUCH_DEV_DISPLAY_NAME", "Local Dev").strip() or "Local Dev"
            ),
            vouch_dev_email=os.environ.get("VOUCH_DEV_EMAIL", "dev@localhost").strip(),
            vouch_dev_role=os.environ.get("VOUCH_DEV_ROLE", "admin").strip() or "admin",
            vouch_dev_app=(
                os.environ.get("VOUCH_DEV_APP", "agy-acp-bridge").strip() or "agy-acp-bridge"
            ),
            agy_bin=os.environ.get("AGY_BIN", "agy").strip() or "agy",
            agy_gemini_dir=gemini_dir,
            agy_extra_args=extra_args,
            model_cache_ttl=_parse_float("BRIDGE_MODEL_CACHE_TTL", 300.0, minimum=0.0),
            max_concurrent=_parse_int("BRIDGE_MAX_CONCURRENT", 4, minimum=1),
            turn_timeout=_parse_float("BRIDGE_TURN_TIMEOUT", 300.0, minimum=1.0),
            probe_timeout=_parse_float("BRIDGE_PROBE_TIMEOUT", 45.0, minimum=1.0),
            tool_batch_ms=_parse_int("BRIDGE_TOOL_BATCH_MS", 80, minimum=0),
            max_request_bytes=_parse_int(
                "BRIDGE_MAX_REQUEST_BYTES", 32 * 1024 * 1024, minimum=1024
            ),
            log_level=os.environ.get("BRIDGE_LOG_LEVEL", "INFO").strip().upper()
            or "INFO",
        )
