from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections import deque
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .acp_client import (
    AcpError,
    ModelProbeResult,
    probe_models,
    run_acp_completion,
)
from .config import BridgeConfig
from .openai_translate import (
    format_completion_response,
    format_models_response,
    format_sse_chunk,
    format_sse_usage_chunk,
    format_usage,
    parse_openai_request,
)
from .storage import (
    ApiKeyRecord,
    BridgeStore,
    MemoryStore,
    PostgresStore,
    RequestLogEntry,
)

logger = logging.getLogger(__name__)

_REASON_PHRASES = {
    200: "OK",
    201: "Created",
    204: "No Content",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    409: "Conflict",
    413: "Payload Too Large",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


class _PayloadTooLargeError(Exception):
    pass


async def _read_http_request(
    reader: asyncio.StreamReader, max_body_bytes: int
) -> tuple[str, str, dict[str, str], bytes] | None:
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=30.0)
    except (ConnectionResetError, asyncio.IncompleteReadError, asyncio.TimeoutError):
        return None
    if not request_line:
        return None

    parts = request_line.decode("latin-1").strip().split(" ", 2)
    if len(parts) < 2:
        return None
    method, target = parts[0].upper(), parts[1]

    headers: dict[str, str] = {}
    while True:
        line = await asyncio.wait_for(reader.readline(), timeout=30.0)
        if not line or line in (b"\r\n", b"\n"):
            break
        decoded = line.decode("latin-1").rstrip("\r\n")
        if ":" in decoded:
            k, v = decoded.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    body = b""
    transfer_encoding = headers.get("transfer-encoding", "").lower()
    if "chunked" in transfer_encoding:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = await reader.readline()
            if not size_line:
                break
            size_str = size_line.decode("latin-1").split(";", 1)[0].strip()
            size = int(size_str, 16)
            if size == 0:
                while True:
                    trailer = await reader.readline()
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += size
            if total > max_body_bytes:
                raise _PayloadTooLargeError("Request body exceeds maximum size")
            chunks.append(await reader.readexactly(size))
            await reader.readexactly(2)
        body = b"".join(chunks)
    elif "content-length" in headers:
        length = int(headers["content-length"])
        if length < 0:
            raise ValueError("Invalid Content-Length")
        if length > max_body_bytes:
            raise _PayloadTooLargeError("Request body exceeds maximum size")
        if length > 0:
            body = await reader.readexactly(length)

    return method, target, headers, body


def _raw_response_bytes(
    status: int,
    body: bytes,
    content_type: str,
    extra_headers: list[tuple[str, str]] | dict[str, str] | None = None,
) -> bytes:
    reason = _REASON_PHRASES.get(status, "Error")
    lines = [
        f"HTTP/1.1 {status} {reason}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    if extra_headers:
        items = extra_headers.items() if isinstance(extra_headers, dict) else extra_headers
        for k, v in items:
            lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def _json_response_bytes(
    status: int,
    payload: Any,
    extra_headers: list[tuple[str, str]] | dict[str, str] | None = None,
) -> bytes:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _raw_response_bytes(
        status, body, "application/json; charset=utf-8", extra_headers=extra_headers
    )


def _openai_error(
    status: int,
    message: str,
    error_type: str = "api_error",
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    return _json_response_bytes(
        status,
        {
            "error": {
                "message": message,
                "type": error_type,
                "param": None,
                "code": None,
            }
        },
        extra_headers=extra_headers,
    )


def _encode_chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


def _extract_bearer(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


class AgyBridgeServer:
    def __init__(
        self, config: BridgeConfig, store: BridgeStore | None = None
    ) -> None:
        self.config = config
        if store is not None:
            self.store: BridgeStore = store
        elif config.database_url:
            self.store = PostgresStore(config.database_url)
        else:
            self.store = MemoryStore()
            if not config.resolved_api_keys():
                raise ValueError("At least one API key must be configured")

        self._server: asyncio.AbstractServer | None = None
        self._semaphore = asyncio.Semaphore(config.max_concurrent)
        self._model_lock = asyncio.Lock()
        self._cached_models: ModelProbeResult | None = None
        self._cached_models_at: float = 0.0
        self.port: int = config.port
        self.started_at: float = time.time()
        self.active_turns: int = 0
        self._active_by_key: dict[int, int] = {}
        self._rpm_windows: dict[int, deque[float]] = {}

    async def start(self) -> None:
        await self.store.init(seed_keys=self.config.resolved_api_keys())
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.config.host,
            port=self.config.port,
        )
        sockets = self._server.sockets
        if sockets:
            self.port = sockets[0].getsockname()[1]
        keys = await self.store.list_keys()
        key_names = ",".join(k.name for k in keys if k.enabled) or "(none)"
        logger.info(
            "agy-acp-bridge listening on http://%s:%d (store=%s, agy=%s, gemini_dir=%s, active_keys=%s)",
            self.config.host,
            self.port,
            self.store.backend_name,
            self.config.agy_bin,
            self.config.agy_gemini_dir,
            key_names,
        )

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=3.0)
            except asyncio.TimeoutError:
                pass
            self._server = None
        await self.store.close()

    def active_for_key(self, key_id: int) -> int:
        return self._active_by_key.get(key_id, 0)

    def get_runtime_status(self) -> dict[str, Any]:
        return {
            "ok": True,
            "store_backend": self.store.backend_name,
            "bridge_listen": f"{self.config.host}:{self.port}",
            "uptime_seconds": max(0, int(time.time() - self.started_at)),
            "active_turns": self.active_turns,
            "max_concurrent": self.config.max_concurrent,
            "turn_timeout": self.config.turn_timeout,
            "model_cache_ttl": self.config.model_cache_ttl,
            "cached_models_count": len(self._cached_models.models)
            if self._cached_models
            else 0,
            "active_by_key": dict(self._active_by_key),
        }

    def _check_rate_limit(self, key: ApiKeyRecord) -> int | None:
        if not key.rate_limit_rpm or key.rate_limit_rpm <= 0:
            return None
        now = time.monotonic()
        window = self._rpm_windows.setdefault(key.id, deque())
        cutoff = now - 60.0
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= key.rate_limit_rpm:
            retry_after = max(1, int(60.0 - (now - window[0])) + 1)
            return retry_after
        window.append(now)
        return None

    async def get_models(self, force_refresh: bool = False) -> ModelProbeResult:
        now = time.monotonic()
        if (
            not force_refresh
            and self._cached_models is not None
            and (now - self._cached_models_at) < self.config.model_cache_ttl
        ):
            return self._cached_models
        async with self._model_lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._cached_models is not None
                and (now - self._cached_models_at) < self.config.model_cache_ttl
            ):
                return self._cached_models
            probed = await probe_models(self.config)
            self._cached_models = probed
            self._cached_models_at = time.monotonic()
            return probed

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                req = await _read_http_request(reader, self.config.max_request_bytes)
            except _PayloadTooLargeError as exc:
                writer.write(_openai_error(413, str(exc), "invalid_request_error"))
                await writer.drain()
                return
            except ValueError as exc:
                writer.write(_openai_error(400, str(exc), "invalid_request_error"))
                await writer.drain()
                return

            if req is None:
                return

            method, target, headers, body = req
            parsed_url = urlsplit(target)
            path = parsed_url.path.rstrip("/") or "/"
            query = parse_qs(parsed_url.query)

            if path == "/health":
                if method != "GET":
                    writer.write(
                        _json_response_bytes(
                            405,
                            {"error": "Method not allowed"},
                            extra_headers={"Allow": "GET"},
                        )
                    )
                else:
                    writer.write(_json_response_bytes(200, {"ok": True}))
                await writer.drain()
                return

            token = _extract_bearer(headers.get("authorization"))
            key_record = (
                await self.store.authenticate_key(token) if token is not None else None
            )
            if key_record is None:
                writer.write(
                    _openai_error(
                        401,
                        "Invalid or missing API key.",
                        "authentication_error",
                    )
                )
                await writer.drain()
                return

            if path == "/v1/models":
                if method != "GET":
                    writer.write(_openai_error(405, "Method not allowed"))
                    await writer.drain()
                    return
                logger.info("GET /v1/models caller=%s", key_record.name)
                await self._handle_models(
                    writer, key_record=key_record, force_refresh="refresh" in query
                )
                return

            if path == "/v1/chat/completions":
                if method != "POST":
                    writer.write(_openai_error(405, "Method not allowed"))
                    await writer.drain()
                    return
                await self._handle_chat_completions(
                    reader, writer, body, key_record=key_record
                )
                return

            writer.write(_openai_error(404, f"Unknown endpoint: {path}", "not_found"))
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            logger.debug("Client disconnected during response")
        except Exception:
            logger.exception("Unhandled server error")
            try:
                writer.write(_openai_error(500, "Internal bridge error"))
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_models(
        self,
        writer: asyncio.StreamWriter,
        *,
        key_record: ApiKeyRecord,
        force_refresh: bool,
    ) -> None:
        t0 = time.monotonic()
        try:
            probed = await self.get_models(force_refresh=force_refresh)
            models = probed.models
            if key_record.allowed_models:
                allowed = set(key_record.allowed_models)
                models = [m for m in models if m.get("id") in allowed]
            writer.write(_json_response_bytes(200, format_models_response(models)))
            await writer.drain()
            await self.store.record_request(
                RequestLogEntry(
                    key_id=key_record.id,
                    key_name=key_record.name,
                    endpoint="/v1/models",
                    model="",
                    stream=False,
                    status_code=200,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
            )
        except AcpError as exc:
            logger.warning("Model probe failed: %s", exc)
            writer.write(_openai_error(exc.status_code, str(exc)))
            await writer.drain()
            await self.store.record_request(
                RequestLogEntry(
                    key_id=key_record.id,
                    key_name=key_record.name,
                    endpoint="/v1/models",
                    model="",
                    stream=False,
                    status_code=exc.status_code,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error_message=str(exc),
                )
            )

    async def _handle_chat_completions(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        body: bytes,
        *,
        key_record: ApiKeyRecord,
    ) -> None:
        t0 = time.monotonic()
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            writer.write(
                _openai_error(
                    400, f"Invalid JSON body: {exc}", "invalid_request_error"
                )
            )
            await writer.drain()
            return

        try:
            parsed = parse_openai_request(payload)
        except ValueError as exc:
            writer.write(_openai_error(400, str(exc), "invalid_request_error"))
            await writer.drain()
            return

        if key_record.allowed_models and parsed.model not in key_record.allowed_models:
            msg = (
                f"API key '{key_record.name}' is not allowed to access model "
                f"'{parsed.model}'."
            )
            writer.write(_openai_error(403, msg, "permission_error"))
            await writer.drain()
            await self.store.record_request(
                RequestLogEntry(
                    key_id=key_record.id,
                    key_name=key_record.name,
                    endpoint="/v1/chat/completions",
                    model=parsed.model,
                    stream=parsed.stream,
                    status_code=403,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error_message=msg,
                )
            )
            return

        retry_after = self._check_rate_limit(key_record)
        if retry_after is not None:
            msg = (
                f"Rate limit exceeded for API key '{key_record.name}' "
                f"({key_record.rate_limit_rpm} RPM)."
            )
            writer.write(
                _openai_error(
                    429,
                    msg,
                    "rate_limit_error",
                    extra_headers={"Retry-After": str(retry_after)},
                )
            )
            await writer.drain()
            await self.store.record_request(
                RequestLogEntry(
                    key_id=key_record.id,
                    key_name=key_record.name,
                    endpoint="/v1/chat/completions",
                    model=parsed.model,
                    stream=parsed.stream,
                    status_code=429,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error_message=msg,
                )
            )
            return

        if (
            key_record.max_concurrent is not None
            and key_record.max_concurrent > 0
            and self._active_by_key.get(key_record.id, 0) >= key_record.max_concurrent
        ):
            msg = (
                f"Concurrent request limit reached for API key '{key_record.name}' "
                f"(max {key_record.max_concurrent})."
            )
            writer.write(_openai_error(429, msg, "rate_limit_error"))
            await writer.drain()
            await self.store.record_request(
                RequestLogEntry(
                    key_id=key_record.id,
                    key_name=key_record.name,
                    endpoint="/v1/chat/completions",
                    model=parsed.model,
                    stream=parsed.stream,
                    status_code=429,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error_message=msg,
                )
            )
            return

        logger.info(
            "POST /v1/chat/completions caller=%s model=%s stream=%s",
            key_record.name,
            parsed.model,
            parsed.stream,
        )

        await self.execute_chat_completion(
            reader=reader,
            writer=writer,
            parsed=parsed,
            key_id=key_record.id,
            key_name=key_record.name,
            endpoint="/v1/chat/completions",
            started_at=t0,
        )

    async def execute_chat_completion(
        self,
        *,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        parsed: Any,
        key_id: int | None,
        key_name: str,
        endpoint: str,
        started_at: float | None = None,
    ) -> None:
        t0 = started_at if started_at is not None else time.monotonic()
        completion_id = f"chatcmpl-{secrets.token_hex(12)}"
        created = int(time.time())
        cancel_event = asyncio.Event()
        headers_sent = False
        resolved_model = parsed.model
        role_sent = False

        async def watch_disconnect() -> None:
            try:
                data = await reader.read(1)
                if data == b"":
                    cancel_event.set()
            except Exception:
                cancel_event.set()

        disconnect_task = asyncio.create_task(watch_disconnect())

        async def send_sse_headers() -> None:
            nonlocal headers_sent
            if headers_sent:
                return
            headers_sent = True
            head = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/event-stream; charset=utf-8\r\n"
                "Cache-Control: no-cache\r\n"
                "X-Accel-Buffering: no\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1")
            writer.write(head)
            await writer.drain()

        async def write_sse(chunk_bytes: bytes) -> None:
            if cancel_event.is_set() or writer.is_closing():
                return
            await send_sse_headers()
            try:
                writer.write(_encode_chunk(chunk_bytes))
                await writer.drain()
            except (ConnectionResetError, BrokenPipeError):
                cancel_event.set()

        async def on_ready(model_name: str) -> None:
            nonlocal resolved_model, role_sent
            resolved_model = model_name
            if parsed.stream:
                role_sent = True
                await write_sse(
                    format_sse_chunk(
                        completion_id,
                        created,
                        resolved_model,
                        {"role": "assistant"},
                    )
                )

        async def on_text_delta(text: str) -> None:
            if not parsed.stream:
                return
            await write_sse(
                format_sse_chunk(
                    completion_id,
                    created,
                    resolved_model,
                    {"content": text},
                )
            )

        async def on_thought_delta(text: str) -> None:
            if not parsed.stream:
                return
            await write_sse(
                format_sse_chunk(
                    completion_id,
                    created,
                    resolved_model,
                    {"reasoning_content": text},
                )
            )

        if key_id is not None:
            self._active_by_key[key_id] = self._active_by_key.get(key_id, 0) + 1
        try:
            async with self._semaphore:
                self.active_turns += 1
                try:
                    result = await run_acp_completion(
                        self.config,
                        model_id=parsed.model,
                        system_prompt=parsed.system_prompt,
                        prompt_blocks=parsed.prompt_blocks,
                        tools=parsed.tools,
                        reasoning_effort=parsed.reasoning_effort,
                        on_ready=on_ready,
                        on_text_delta=on_text_delta if parsed.stream else None,
                        on_thought_delta=on_thought_delta if parsed.stream else None,
                        cancel_event=cancel_event,
                    )
                finally:
                    self.active_turns -= 1

            usage = format_usage(result.usage)

            if parsed.stream:
                if not role_sent:
                    await write_sse(
                        format_sse_chunk(
                            completion_id,
                            created,
                            result.model,
                            {"role": "assistant"},
                        )
                    )
                if result.tool_calls:
                    for idx, tc in enumerate(result.tool_calls):
                        await write_sse(
                            format_sse_chunk(
                                completion_id,
                                created,
                                result.model,
                                {
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": {
                                                "name": tc["function"]["name"],
                                                "arguments": tc["function"]["arguments"],
                                            },
                                        }
                                    ]
                                },
                            )
                        )
                await write_sse(
                    format_sse_chunk(
                        completion_id,
                        created,
                        result.model,
                        {},
                        finish_reason=result.finish_reason,
                    )
                )
                if parsed.include_usage and usage is not None:
                    await write_sse(
                        format_sse_usage_chunk(
                            completion_id,
                            created,
                            result.model,
                            usage,
                        )
                    )
                if not cancel_event.is_set() and not writer.is_closing():
                    writer.write(_encode_chunk(b"data: [DONE]\n\n"))
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
            else:
                resp = format_completion_response(
                    completion_id=completion_id,
                    created=created,
                    model=result.model,
                    text=result.text,
                    reasoning_text=result.reasoning_text,
                    tool_calls=result.tool_calls,
                    finish_reason=result.finish_reason,
                    usage=usage,
                )
                writer.write(_json_response_bytes(200, resp))
                await writer.drain()

            prompt_t = int(usage.get("prompt_tokens", 0)) if usage else 0
            comp_t = int(usage.get("completion_tokens", 0)) if usage else 0
            cached_t = (
                int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
                if usage
                else 0
            )
            total_t = int(usage.get("total_tokens", prompt_t + comp_t)) if usage else 0
            await self.store.record_request(
                RequestLogEntry(
                    key_id=key_id,
                    key_name=key_name,
                    endpoint=endpoint,
                    model=result.model,
                    stream=parsed.stream,
                    status_code=200,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    prompt_tokens=prompt_t,
                    completion_tokens=comp_t,
                    cached_tokens=cached_t,
                    total_tokens=total_t,
                    finish_reason=result.finish_reason,
                )
            )
        except AcpError as exc:
            logger.warning("Completion failed (%d): %s", exc.status_code, exc)
            if headers_sent:
                err_payload = {
                    "error": {"message": str(exc), "type": "api_error"}
                }
                if not writer.is_closing():
                    writer.write(
                        _encode_chunk(
                            f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n".encode(
                                "utf-8"
                            )
                        )
                    )
                    writer.write(_encode_chunk(b"data: [DONE]\n\n"))
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
            else:
                writer.write(_openai_error(exc.status_code, str(exc)))
                await writer.drain()
            await self.store.record_request(
                RequestLogEntry(
                    key_id=key_id,
                    key_name=key_name,
                    endpoint=endpoint,
                    model=resolved_model,
                    stream=parsed.stream,
                    status_code=exc.status_code,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    error_message=str(exc),
                )
            )
        finally:
            if key_id is not None:
                rem = self._active_by_key.get(key_id, 1) - 1
                if rem <= 0:
                    self._active_by_key.pop(key_id, None)
                else:
                    self._active_by_key[key_id] = rem
            if not disconnect_task.done():
                disconnect_task.cancel()
                try:
                    await disconnect_task
                except asyncio.CancelledError:
                    pass
