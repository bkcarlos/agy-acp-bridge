from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

ToolCallHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


async def _read_http_request(
    reader: asyncio.StreamReader, max_body_bytes: int = 8 * 1024 * 1024
) -> tuple[str, str, dict[str, str], bytes] | None:
    try:
        request_line = await reader.readline()
    except (ConnectionResetError, asyncio.IncompleteReadError):
        return None
    if not request_line:
        return None

    parts = request_line.decode("latin-1").strip().split(" ", 2)
    if len(parts) < 2:
        return None
    method, target = parts[0].upper(), parts[1]

    headers: dict[str, str] = {}
    while True:
        line = await reader.readline()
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
                raise ValueError("MCP request body too large")
            data = await reader.readexactly(size)
            chunks.append(data)
            await reader.readexactly(2)  # CRLF
        body = b"".join(chunks)
    elif "content-length" in headers:
        length = int(headers["content-length"])
        if length > max_body_bytes:
            raise ValueError("MCP request body too large")
        if length > 0:
            body = await reader.readexactly(length)

    return method, target, headers, body


def _build_http_response(
    status: int,
    reason: str,
    body: bytes = b"",
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    lines = [f"HTTP/1.1 {status} {reason}"]
    if content_type:
        lines.append(f"Content-Type: {content_type}")
    lines.append(f"Content-Length: {len(body)}")
    lines.append("Connection: close")
    if extra_headers:
        for k, v in extra_headers.items():
            lines.append(f"{k}: {v}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return head + body


class EphemeralMcpToolServer:
    """Loopback Streamable HTTP MCP server exposing OpenAI tools to agy acp."""

    def __init__(
        self,
        name: str,
        tools: list[dict[str, Any]],
        on_tool_call: ToolCallHandler,
    ) -> None:
        self.name = name
        self._tools = list(tools)
        self._on_tool_call = on_tool_call
        self.token = secrets.token_urlsafe(32)
        self._expected_auth = f"Bearer {self.token}".encode("utf-8")
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0

    @property
    def entry(self) -> dict[str, Any]:
        return {
            "type": "http",
            "name": self.name,
            "url": f"http://127.0.0.1:{self.port}/mcp",
            "headers": [{"name": "Authorization", "value": f"Bearer {self.token}"}],
        }

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_connection,
            host="127.0.0.1",
            port=0,
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeError("Failed to bind ephemeral MCP tool server")
        self.port = sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            self._server = None

    def _authorized(self, header_value: str | None) -> bool:
        given = (header_value or "").encode("utf-8")
        return hmac.compare_digest(given, self._expected_auth)

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            req = await _read_http_request(reader)
            if req is None:
                return
            method, target, headers, body = req
            path = target.split("?", 1)[0]
            if path != "/mcp":
                writer.write(_build_http_response(404, "Not Found"))
                await writer.drain()
                return

            if not self._authorized(headers.get("authorization")):
                writer.write(
                    _build_http_response(
                        401,
                        "Unauthorized",
                        extra_headers={
                            "WWW-Authenticate": 'Bearer error="invalid_token"'
                        },
                    )
                )
                await writer.drain()
                return

            if method != "POST":
                writer.write(
                    _build_http_response(
                        405, "Method Not Allowed", extra_headers={"Allow": "POST"}
                    )
                )
                await writer.drain()
                return

            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
                writer.write(
                    _build_http_response(
                        400,
                        "Bad Request",
                        json.dumps(err).encode("utf-8"),
                        "application/json",
                    )
                )
                await writer.drain()
                return

            if isinstance(payload, list):
                responses = []
                for item in payload:
                    if isinstance(item, dict):
                        resp = await self._dispatch_rpc(item)
                        if resp is not None:
                            responses.append(resp)
                if not responses:
                    writer.write(_build_http_response(202, "Accepted"))
                else:
                    writer.write(
                        _build_http_response(
                            200,
                            "OK",
                            json.dumps(responses).encode("utf-8"),
                            "application/json",
                        )
                    )
                await writer.drain()
                return

            if not isinstance(payload, dict):
                writer.write(_build_http_response(400, "Bad Request"))
                await writer.drain()
                return

            resp = await self._dispatch_rpc(payload)
            if resp is None:
                writer.write(_build_http_response(202, "Accepted"))
            else:
                writer.write(
                    _build_http_response(
                        200,
                        "OK",
                        json.dumps(resp).encode("utf-8"),
                        "application/json",
                    )
                )
            await writer.drain()
        except Exception:
            logger.exception("Ephemeral MCP server request error")
            try:
                writer.write(_build_http_response(500, "Internal Server Error"))
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _dispatch_rpc(self, message: dict[str, Any]) -> dict[str, Any] | None:
        rpc_id = message.get("id")
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}

        # Notifications have no id
        if "id" not in message or rpc_id is None:
            return None

        if method == "initialize":
            protocol_version = params.get("protocolVersion")
            if not isinstance(protocol_version, str) or not protocol_version:
                protocol_version = "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.name, "version": "1.0.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"tools": self._tools},
            }

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(tool_name, str) or not tool_name:
                return {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32602, "message": "Missing tool name"},
                }
            if not isinstance(arguments, dict):
                arguments = {}
            try:
                result = await self._on_tool_call(tool_name, arguments)
            except Exception as exc:
                result = {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                }
            return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
