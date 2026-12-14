from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlsplit

from .acp_client import AcpError
from .config import BridgeConfig
from .openai_translate import parse_openai_request
from .server import (
    AgyBridgeServer,
    _PayloadTooLargeError,
    _json_response_bytes,
    _raw_response_bytes,
    _read_http_request,
)

logger = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).resolve().parent / "web"
_KEY_ID_RE = re.compile(r"^/admin/api/keys/(\d+)$")
_KEY_ROTATE_RE = re.compile(r"^/admin/api/keys/(\d+)/rotate$")

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "admin": frozenset({"read", "playground", "manage_keys", "refresh_models"}),
    "user": frozenset({"read", "playground"}),
    "viewer": frozenset({"read"}),
}


@dataclass(frozen=True)
class VouchUser:
    id: str
    username: str
    display_name: str
    email: str
    role: str
    app_code: str

    def permissions(self) -> frozenset[str]:
        return ROLE_PERMISSIONS.get(self.role.lower(), frozenset())

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "email": self.email,
            "role": self.role,
            "app_code": self.app_code,
            "permissions": sorted(self.permissions()),
        }


def extract_vouch_user(
    headers: dict[str, str], config: BridgeConfig
) -> VouchUser | None:
    """Extract and decode Vouch Forward Auth X-User-* headers (with optional dev mock)."""
    lowered = {k.lower(): v for k, v in headers.items()}
    user_id = lowered.get("x-user-id", "").strip()
    if not user_id:
        if config.vouch_dev_mock:
            return VouchUser(
                id=config.vouch_dev_user_id,
                username=config.vouch_dev_user_name,
                display_name=config.vouch_dev_display_name,
                email=config.vouch_dev_email,
                role=config.vouch_dev_role.lower(),
                app_code=config.vouch_dev_app,
            )
        return None

    username = lowered.get("x-user-name", "").strip()
    raw_display = lowered.get("x-user-display-name", "")
    display_name = unquote_plus(raw_display).strip() or username
    role = (lowered.get("x-user-role", "").strip() or "viewer").lower()

    return VouchUser(
        id=user_id,
        username=username,
        display_name=display_name,
        email=lowered.get("x-user-email", "").strip(),
        role=role,
        app_code=lowered.get("x-vouch-app", "").strip(),
    )


class AdminServer:
    def __init__(self, bridge: AgyBridgeServer) -> None:
        self.bridge = bridge
        self.config = bridge.config
        self._server: asyncio.AbstractServer | None = None
        self.port: int = self.config.admin_port

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.config.admin_host,
            port=self.config.admin_port,
        )
        sockets = self._server.sockets
        if sockets:
            self.port = sockets[0].getsockname()[1]
        if self.config.vouch_dev_mock:
            logger.warning(
                "VOUCH_DEV_MOCK is enabled (user=%s, role=%s); NEVER use in production!",
                self.config.vouch_dev_user_name,
                self.config.vouch_dev_role,
            )
        logger.info(
            "agy-acp-bridge admin UI listening on http://%s:%d (Vouch Forward Auth)",
            self.config.admin_host,
            self.port,
        )

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=3.0)
            except asyncio.TimeoutError:
                pass
            self._server = None

    def _extract_user(self, headers: dict[str, str]) -> VouchUser | None:
        return extract_vouch_user(headers, self.config)

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: Any,
        extra_headers: list[tuple[str, str]] | dict[str, str] | None = None,
    ) -> None:
        writer.write(_json_response_bytes(status, payload, extra_headers=extra_headers))
        await writer.drain()

    async def _serve_static(
        self, writer: asyncio.StreamWriter, filename: str, content_type: str
    ) -> None:
        file_path = _WEB_DIR / filename
        if not file_path.is_file():
            await self._send_json(writer, 404, {"error": "Asset not found"})
            return
        data = file_path.read_bytes()
        headers = [
            ("Cache-Control", "no-cache"),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "same-origin"),
        ]
        writer.write(_raw_response_bytes(200, data, content_type, extra_headers=headers))
        await writer.drain()

    @staticmethod
    def _parse_json_body(body: bytes) -> dict[str, Any]:
        if not body:
            return {}
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object")
        return data

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                req = await _read_http_request(reader, self.config.max_request_bytes)
            except _PayloadTooLargeError as exc:
                await self._send_json(writer, 413, {"error": str(exc)})
                return
            except ValueError as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return

            if req is None:
                return

            method, target, headers, body = req
            parsed_url = urlsplit(target)
            path = parsed_url.path.rstrip("/") or "/"
            query = parse_qs(parsed_url.query)

            if path == "/health":
                if method != "GET":
                    await self._send_json(writer, 405, {"error": "Method not allowed"})
                    return
                await self._send_json(writer, 200, {"ok": True})
                return

            if method == "GET" and path == "/":
                await self._serve_static(writer, "index.html", "text/html; charset=utf-8")
                return
            if method == "GET" and path == "/styles.css":
                await self._serve_static(writer, "styles.css", "text/css; charset=utf-8")
                return
            if method == "GET" and path == "/app.js":
                await self._serve_static(
                    writer, "app.js", "application/javascript; charset=utf-8"
                )
                return

            if path in ("/api/me", "/admin/api/me"):
                if method != "GET":
                    await self._send_json(writer, 405, {"error": "Method not allowed"})
                    return
                user = self._extract_user(headers)
                if user is None:
                    await self._send_json(
                        writer,
                        401,
                        {
                            "error": "未登录或会话已过期",
                            "vouch_public_url": self.config.vouch_public_url,
                        },
                    )
                    return
                await self._send_json(
                    writer,
                    200,
                    {
                        "authenticated": True,
                        "user": user.to_dict(),
                        "vouch_public_url": self.config.vouch_public_url,
                    },
                )
                return

            if not path.startswith("/admin/api/"):
                await self._send_json(writer, 404, {"error": f"Not found: {path}"})
                return

            user = self._extract_user(headers)
            if user is None:
                await self._send_json(
                    writer,
                    401,
                    {
                        "error": "未登录或会话已过期",
                        "vouch_public_url": self.config.vouch_public_url,
                    },
                )
                return

            if method in ("POST", "PATCH", "PUT", "DELETE"):
                if headers.get("x-requested-with", "").lower() != "fetch":
                    await self._send_json(
                        writer, 403, {"error": "Missing X-Requested-With header"}
                    )
                    return

            if not user.has_permission("read"):
                await self._send_json(
                    writer,
                    403,
                    {"error": f"当前角色 ({user.role}) 无访问权限"},
                )
                return

            if path == "/admin/api/overview":
                if method != "GET":
                    await self._send_json(writer, 405, {"error": "Method not allowed"})
                    return
                hours_raw = (query.get("hours") or ["24"])[0]
                try:
                    hours = max(1, min(24 * 30, int(hours_raw)))
                except ValueError:
                    hours = 24
                runtime = self.bridge.get_runtime_status()
                stats = await self.bridge.store.get_stats(hours=hours)
                keys = await self.bridge.store.list_keys()
                runtime["total_keys"] = len(keys)
                runtime["enabled_keys"] = sum(1 for k in keys if k.enabled)
                await self._send_json(
                    writer,
                    200,
                    {"runtime": runtime, "stats": stats},
                )
                return

            if path == "/admin/api/models":
                if method != "GET":
                    await self._send_json(writer, 405, {"error": "Method not allowed"})
                    return
                refresh = (query.get("refresh") or [""])[0] in ("1", "true", "yes")
                if refresh and not user.has_permission("refresh_models"):
                    await self._send_json(
                        writer,
                        403,
                        {"error": "权限不足：仅 admin 角色可强制刷新模型列表"},
                    )
                    return
                try:
                    probed = await self.bridge.get_models(force_refresh=refresh)
                    await self._send_json(
                        writer,
                        200,
                        {
                            "default_model": probed.default_model_id,
                            "models": [
                                {
                                    "id": m.get("id", ""),
                                    "name": m.get("label") or m.get("name") or m.get("id", ""),
                                    "description": m.get("description", ""),
                                }
                                for m in probed.models
                            ],
                        },
                    )
                except AcpError as exc:
                    await self._send_json(writer, exc.status_code, {"error": str(exc)})
                return

            if path == "/admin/api/keys":
                if method == "GET":
                    keys = await self.bridge.store.list_keys()
                    await self._send_json(
                        writer,
                        200,
                        {
                            "keys": [
                                rec.to_public_dict(
                                    active_concurrent=self.bridge.active_for_key(rec.id)
                                )
                                for rec in keys
                            ]
                        },
                    )
                    return
                if method == "POST":
                    if not user.has_permission("manage_keys"):
                        await self._send_json(
                            writer,
                            403,
                            {"error": "权限不足：仅 admin 角色可创建 API Key"},
                        )
                        return
                    try:
                        data = self._parse_json_body(body)
                        allowed_models = data.get("allowed_models")
                        if allowed_models is not None and not isinstance(allowed_models, list):
                            raise ValueError("allowed_models must be a list of strings")
                        rpm = _optional_int(data.get("rate_limit_rpm"), "rate_limit_rpm")
                        conc = _optional_int(data.get("max_concurrent"), "max_concurrent")
                        rec, secret = await self.bridge.store.create_key(
                            name=str(data.get("name") or ""),
                            note=str(data.get("note") or ""),
                            allowed_models=allowed_models,
                            rate_limit_rpm=rpm,
                            max_concurrent=conc,
                            enabled=bool(data.get("enabled", True)),
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                        await self._send_json(writer, 400, {"error": str(exc)})
                        return
                    logger.info(
                        "POST /admin/api/keys actor=%s role=%s key=%s",
                        user.username,
                        user.role,
                        rec.name,
                    )
                    await self._send_json(
                        writer,
                        201,
                        {"key": rec.to_public_dict(), "secret": secret},
                    )
                    return
                await self._send_json(writer, 405, {"error": "Method not allowed"})
                return

            m_rotate = _KEY_ROTATE_RE.match(path)
            if m_rotate:
                if method != "POST":
                    await self._send_json(writer, 405, {"error": "Method not allowed"})
                    return
                if not user.has_permission("manage_keys"):
                    await self._send_json(
                        writer,
                        403,
                        {"error": "权限不足：仅 admin 角色可轮换 API Key"},
                    )
                    return
                key_id = int(m_rotate.group(1))
                rotated = await self.bridge.store.rotate_key(key_id)
                if rotated is None:
                    await self._send_json(writer, 404, {"error": "API key not found"})
                    return
                rec, secret = rotated
                logger.info(
                    "POST /admin/api/keys/%d/rotate actor=%s role=%s key=%s",
                    key_id,
                    user.username,
                    user.role,
                    rec.name,
                )
                await self._send_json(
                    writer,
                    200,
                    {
                        "key": rec.to_public_dict(
                            active_concurrent=self.bridge.active_for_key(rec.id)
                        ),
                        "secret": secret,
                    },
                )
                return

            m_key = _KEY_ID_RE.match(path)
            if m_key:
                key_id = int(m_key.group(1))
                if method == "PATCH":
                    if not user.has_permission("manage_keys"):
                        await self._send_json(
                            writer,
                            403,
                            {"error": "权限不足：仅 admin 角色可修改 API Key"},
                        )
                        return
                    try:
                        data = self._parse_json_body(body)
                        allowed_models = data.get("allowed_models")
                        if allowed_models is not None and not isinstance(allowed_models, list):
                            raise ValueError("allowed_models must be a list of strings")
                        rpm_set = "rate_limit_rpm" in data
                        rpm = (
                            _optional_int(data.get("rate_limit_rpm"), "rate_limit_rpm")
                            if rpm_set
                            else None
                        )
                        conc_set = "max_concurrent" in data
                        conc = (
                            _optional_int(data.get("max_concurrent"), "max_concurrent")
                            if conc_set
                            else None
                        )
                        updated = await self.bridge.store.update_key(
                            key_id,
                            name=str(data["name"]) if "name" in data else None,
                            enabled=bool(data["enabled"]) if "enabled" in data else None,
                            allowed_models=allowed_models,
                            rate_limit_rpm=rpm,
                            rate_limit_rpm_set=rpm_set,
                            max_concurrent=conc,
                            max_concurrent_set=conc_set,
                            note=str(data["note"]) if "note" in data else None,
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                        await self._send_json(writer, 400, {"error": str(exc)})
                        return
                    if updated is None:
                        await self._send_json(writer, 404, {"error": "API key not found"})
                        return
                    logger.info(
                        "PATCH /admin/api/keys/%d actor=%s role=%s key=%s",
                        key_id,
                        user.username,
                        user.role,
                        updated.name,
                    )
                    await self._send_json(
                        writer,
                        200,
                        {
                            "key": updated.to_public_dict(
                                active_concurrent=self.bridge.active_for_key(updated.id)
                            )
                        },
                    )
                    return
                if method == "DELETE":
                    if not user.has_permission("manage_keys"):
                        await self._send_json(
                            writer,
                            403,
                            {"error": "权限不足：仅 admin 角色可删除 API Key"},
                        )
                        return
                    deleted = await self.bridge.store.delete_key(key_id)
                    if not deleted:
                        await self._send_json(writer, 404, {"error": "API key not found"})
                        return
                    logger.info(
                        "DELETE /admin/api/keys/%d actor=%s role=%s",
                        key_id,
                        user.username,
                        user.role,
                    )
                    await self._send_json(writer, 200, {"ok": True})
                    return
                await self._send_json(writer, 405, {"error": "Method not allowed"})
                return

            if path == "/admin/api/logs":
                if method != "GET":
                    await self._send_json(writer, 405, {"error": "Method not allowed"})
                    return
                key_name = (query.get("key_name") or [""])[0].strip() or None
                model = (query.get("model") or [""])[0].strip() or None
                status_group = (query.get("status") or [""])[0].strip() or None
                try:
                    limit = max(1, min(200, int((query.get("limit") or ["50"])[0])))
                except ValueError:
                    limit = 50
                try:
                    offset = max(0, int((query.get("offset") or ["0"])[0]))
                except ValueError:
                    offset = 0
                logs, total = await self.bridge.store.query_logs(
                    key_name=key_name,
                    model=model,
                    status_group=status_group,
                    limit=limit,
                    offset=offset,
                )
                await self._send_json(
                    writer,
                    200,
                    {"logs": logs, "total": total, "limit": limit, "offset": offset},
                )
                return

            if path == "/admin/api/playground/chat":
                if method != "POST":
                    await self._send_json(writer, 405, {"error": "Method not allowed"})
                    return
                if not user.has_permission("playground"):
                    await self._send_json(
                        writer,
                        403,
                        {"error": f"权限不足：当前角色 ({user.role}) 无权使用在线测试台"},
                    )
                    return
                try:
                    payload = self._parse_json_body(body)
                    if payload.get("stream", True):
                        payload["stream"] = True
                        payload.setdefault("stream_options", {})["include_usage"] = True
                    parsed = parse_openai_request(payload)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    await self._send_json(writer, 400, {"error": str(exc)})
                    return
                logger.info(
                    "POST /admin/api/playground/chat actor=%s role=%s model=%s stream=%s",
                    user.username,
                    user.role,
                    parsed.model,
                    parsed.stream,
                )
                await self.bridge.execute_chat_completion(
                    reader=reader,
                    writer=writer,
                    parsed=parsed,
                    key_id=None,
                    key_name="admin-playground",
                    endpoint="admin-playground",
                )
                return

            await self._send_json(writer, 404, {"error": f"Unknown endpoint: {path}"})
        except (ConnectionResetError, BrokenPipeError):
            logger.debug("Admin client disconnected during response")
        except Exception:
            logger.exception("Unhandled admin server error")
            try:
                await self._send_json(writer, 500, {"error": "Internal admin error"})
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def _optional_int(value: Any, field_name: str) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer") from exc
    if parsed < 0:
        raise ValueError(f"{field_name} must be >= 0")
    return parsed if parsed > 0 else None
