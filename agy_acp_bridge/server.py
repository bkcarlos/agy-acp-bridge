from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import time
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

logger = logging.getLogger(__name__)

_REASON_PHRASES = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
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


def _json_response_bytes(
    status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None
) -> bytes:
    reason = _REASON_PHRASES.get(status, "Error")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    lines = [
        f"HTTP/1.1 {status} {reason}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    if extra_headers:
        for k, v in extra_headers.items():
            lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def _openai_error(status: int, message: str, error_type: str = "api_error") -> bytes:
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
    )


def _encode_chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


class AgyBridgeServer:
    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self._expected_auth = f"Bearer {config.api_key}".encode("utf-8")
        self._server: asyncio.AbstractServer | None = None
        self._semaphore = asyncio.Semaphore(config.max_concurrent)
        self._model_lock = asyncio.Lock()
        self._cached_models: ModelProbeResult | None = None
        self._cached_models_at: float = 0.0
        self.port: int = config.port

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.config.host,
            port=self.config.port,
        )
        sockets = self._server.sockets
        if sockets:
            self.port = sockets[0].getsockname()[1]
        logger.info(
            "agy-acp-bridge listening on http://%s:%d (agy=%s, gemini_dir=%s)",
            self.config.host,
            self.port,
            self.config.agy_bin,
            self.config.agy_gemini_dir,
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

    def _authorized(self, header: str | None) -> bool:
        given = (header or "").encode("utf-8")
        return hmac.compare_digest(given, self._expected_auth)

    async def _get_models(self, force_refresh: bool = False) -> ModelProbeResult:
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

            if not self._authorized(headers.get("authorization")):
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
                await self._handle_models(writer, force_refresh="refresh" in query)
                return

            if path == "/v1/chat/completions":
                if method != "POST":
                    writer.write(_openai_error(405, "Method not allowed"))
                    await writer.drain()
                    return
                await self._handle_chat_completions(reader, writer, body)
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
        self, writer: asyncio.StreamWriter, *, force_refresh: bool
    ) -> None:
        try:
            probed = await self._get_models(force_refresh=force_refresh)
            writer.write(
                _json_response_bytes(200, format_models_response(probed.models))
            )
            await writer.drain()
        except AcpError as exc:
            logger.warning("Model probe failed: %s", exc)
            writer.write(_openai_error(exc.status_code, str(exc)))
            await writer.drain()

    async def _handle_chat_completions(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        body: bytes,
    ) -> None:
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

        try:
            async with self._semaphore:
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
        finally:
            if not disconnect_task.done():
                disconnect_task.cancel()
                try:
                    await disconnect_task
                except asyncio.CancelledError:
                    pass
