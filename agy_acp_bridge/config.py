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


@dataclass(frozen=True)
class BridgeConfig:
    host: str = "127.0.0.1"
    port: int = 18080
    api_key: str = ""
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

    @classmethod
    def from_env(cls) -> BridgeConfig:
        api_key = os.environ.get("BRIDGE_API_KEY", "").strip()
        if not api_key:
            raise ValueError("BRIDGE_API_KEY must be set to a non-empty secret")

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
            api_key=api_key,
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
