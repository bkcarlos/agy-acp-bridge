from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from agy_acp_bridge.admin import AdminServer
from agy_acp_bridge.config import BridgeConfig
from agy_acp_bridge.server import AgyBridgeServer

FAKE_AGY_PATH = Path(__file__).resolve().parent / "fake_agy.py"
API_KEY = "test-secret-bridge-key"


def _http_request_full(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()


def _http_request(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    status, _, body = _http_request_full(url, method=method, headers=headers, payload=payload)
    return status, body


class BridgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        os.chmod(
            FAKE_AGY_PATH,
            os.stat(FAKE_AGY_PATH).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH,
        )
        self._tmpdir = tempfile.TemporaryDirectory()
        self._servers: list[AgyBridgeServer] = []

    async def asyncTearDown(self) -> None:
        for srv in self._servers:
            await srv.close()
        self._tmpdir.cleanup()

    async def _start_bridge(self, *extra_args: str) -> str:
        # Use a tiny wrapper script if python3 is needed to execute fake_agy.py reliably
        wrapper = Path(self._tmpdir.name) / f"agy-wrapper-{len(self._servers)}.sh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_AGY_PATH}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        gemini_dir = Path(self._tmpdir.name) / f"profile-{len(self._servers)}"
        cfg = BridgeConfig(
            host="127.0.0.1",
            port=0,
            api_key=API_KEY,
            agy_bin=str(wrapper),
            agy_gemini_dir=str(gemini_dir),
            agy_extra_args=extra_args,
            tool_batch_ms=20,
        )
        srv = AgyBridgeServer(cfg)
        await srv.start()
        self._servers.append(srv)
        return f"http://127.0.0.1:{srv.port}"

    async def test_health_and_auth(self) -> None:
        base = await self._start_bridge()
        status, body = await asyncio.to_thread(_http_request, f"{base}/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})

        status, _ = await asyncio.to_thread(_http_request, f"{base}/v1/models")
        self.assertEqual(status, 401)

        status, _ = await asyncio.to_thread(
            _http_request,
            f"{base}/v1/models",
            headers={"Authorization": "Bearer wrong-key"},
        )
        self.assertEqual(status, 401)

    async def test_models_discovery(self) -> None:
        base = await self._start_bridge()
        status, body = await asyncio.to_thread(
            _http_request,
            f"{base}/v1/models",
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["object"], "list")
        ids = [m["id"] for m in data["data"]]
        self.assertEqual(ids, ["gemini-4-neon", "gemini-4-hydrogen"])

    async def test_non_streaming_completion_with_image_and_system(self) -> None:
        base = await self._start_bridge()
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        payload = {
            "model": "gemini-4-hydrogen",
            "stream": False,
            "messages": [
                {"role": "system", "content": "Be concise."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe this"},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{png_b64}"},
                        },
                    ],
                },
            ],
        }
        status, body = await asyncio.to_thread(
            _http_request,
            f"{base}/v1/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {API_KEY}"},
            payload=payload,
        )
        self.assertEqual(status, 200)
        resp = json.loads(body)
        self.assertEqual(resp["model"], "gemini-4-hydrogen")
        choice = resp["choices"][0]
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertIn("model=gemini-4-hydrogen", choice["message"]["content"])
        self.assertIn("sys=Be concise.", choice["message"]["content"])
        self.assertIn("images=1", choice["message"]["content"])
        self.assertIn("echo=describe this", choice["message"]["content"])
        self.assertEqual(choice["message"]["reasoning_content"], "thinking...")
        self.assertEqual(resp["usage"]["prompt_tokens"], 15)
        self.assertEqual(resp["usage"]["completion_tokens"], 25)
        self.assertEqual(resp["usage"]["prompt_tokens_details"]["cached_tokens"], 5)

    async def test_streaming_sse_with_usage(self) -> None:
        base = await self._start_bridge()
        payload = {
            "model": "gemini-4-neon",
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "hello stream"}],
        }
        status, body = await asyncio.to_thread(
            _http_request,
            f"{base}/v1/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {API_KEY}"},
            payload=payload,
        )
        self.assertEqual(status, 200)
        events = [
            line[6:]
            for line in body.decode("utf-8").splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(events[-1], "[DONE]")
        chunks = [json.loads(e) for e in events[:-1]]
        text = "".join(
            c["choices"][0]["delta"].get("content", "")
            for c in chunks
            if c["choices"]
        )
        self.assertIn("echo=hello stream", text)
        usage_chunks = [c for c in chunks if c.get("usage")]
        self.assertEqual(len(usage_chunks), 1)
        self.assertEqual(usage_chunks[0]["usage"]["total_tokens"], 40)

    async def test_tool_calls_via_ephemeral_mcp_server(self) -> None:
        base = await self._start_bridge("--fake-mode=tool_call")
        payload = {
            "model": "gemini-4-neon",
            "stream": True,
            "messages": [{"role": "user", "content": "check weather"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "get_time",
                        "description": "Get time",
                        "parameters": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                        },
                    },
                },
            ],
        }
        status, body = await asyncio.to_thread(
            _http_request,
            f"{base}/v1/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {API_KEY}"},
            payload=payload,
        )
        self.assertEqual(status, 200)
        events = [
            line[6:]
            for line in body.decode("utf-8").splitlines()
            if line.startswith("data: ")
        ]
        self.assertEqual(events[-1], "[DONE]")
        chunks = [json.loads(e) for e in events[:-1]]
        tool_deltas = [
            tc
            for c in chunks
            if c["choices"]
            for tc in (c["choices"][0]["delta"].get("tool_calls") or [])
        ]
        self.assertEqual(len(tool_deltas), 2)
        self.assertEqual(tool_deltas[0]["function"]["name"], "get_weather")
        self.assertEqual(tool_deltas[1]["function"]["name"], "get_time")
        finish_reasons = [
            c["choices"][0]["finish_reason"]
            for c in chunks
            if c["choices"] and c["choices"][0]["finish_reason"] is not None
        ]
        self.assertEqual(finish_reasons, ["tool_calls"])

    async def test_invalid_model_and_auth_required_and_builtin_tool_refusal(self) -> None:
        base = await self._start_bridge()
        status, body = await asyncio.to_thread(
            _http_request,
            f"{base}/v1/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {API_KEY}"},
            payload={
                "model": "nonexistent-model",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("nonexistent-model", body.decode("utf-8"))

        auth_base = await self._start_bridge("--fake-mode=auth_required")
        status, body = await asyncio.to_thread(
            _http_request,
            f"{auth_base}/v1/models",
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        self.assertEqual(status, 401)
        self.assertIn("not signed in", body.decode("utf-8"))

        refuse_base = await self._start_bridge("--fake-mode=builtin_tool")
        status, body = await asyncio.to_thread(
            _http_request,
            f"{refuse_base}/v1/chat/completions",
            method="POST",
            headers={"Authorization": f"Bearer {API_KEY}"},
            payload={
                "model": "gemini-4-neon",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        self.assertEqual(status, 502)
        self.assertIn("shell_exec", body.decode("utf-8"))

    async def test_multi_api_keys_from_env_and_auth(self) -> None:
        old_key = os.environ.get("BRIDGE_API_KEY")
        old_keys = os.environ.get("BRIDGE_API_KEYS")
        try:
            os.environ["BRIDGE_API_KEY"] = "rakazo-key-1"
            os.environ["BRIDGE_API_KEYS"] = "hum:hum-key-2, vellum:vellum-key-3"
            parsed_cfg = BridgeConfig.from_env()
            self.assertEqual(
                parsed_cfg.resolved_api_keys(),
                (
                    ("default", "rakazo-key-1"),
                    ("hum", "hum-key-2"),
                    ("vellum", "vellum-key-3"),
                ),
            )

            os.environ.pop("BRIDGE_API_KEY", None)
            os.environ["BRIDGE_API_KEYS"] = "hum:hum-only-key"
            hum_only_cfg = BridgeConfig.from_env()
            self.assertEqual(
                hum_only_cfg.resolved_api_keys(),
                (("hum", "hum-only-key"),),
            )

            os.environ["BRIDGE_API_KEYS"] = "hum:"
            with self.assertRaises(ValueError):
                BridgeConfig.from_env()
        finally:
            if old_key is None:
                os.environ.pop("BRIDGE_API_KEY", None)
            else:
                os.environ["BRIDGE_API_KEY"] = old_key
            if old_keys is None:
                os.environ.pop("BRIDGE_API_KEYS", None)
            else:
                os.environ["BRIDGE_API_KEYS"] = old_keys

        wrapper = Path(self._tmpdir.name) / f"agy-wrapper-{len(self._servers)}.sh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_AGY_PATH}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        gemini_dir = Path(self._tmpdir.name) / f"profile-{len(self._servers)}"
        cfg = BridgeConfig(
            host="127.0.0.1",
            port=0,
            api_keys=(("default", "rakazo-secret"), ("hum", "hum-secret")),
            agy_bin=str(wrapper),
            agy_gemini_dir=str(gemini_dir),
            tool_batch_ms=20,
        )
        srv = AgyBridgeServer(cfg)
        await srv.start()
        self._servers.append(srv)
        base = f"http://127.0.0.1:{srv.port}"

        for key in ("rakazo-secret", "hum-secret"):
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{base}/v1/models",
                headers={"Authorization": f"Bearer {key}"},
            )
            self.assertEqual(status, 200)

        status, _ = await asyncio.to_thread(
            _http_request,
            f"{base}/v1/models",
            headers={"Authorization": "Bearer unknown-secret"},
        )
        self.assertEqual(status, 401)

    async def test_admin_ui_key_lifecycle_quotas_logs_and_playground(self) -> None:
        wrapper = Path(self._tmpdir.name) / f"agy-wrapper-{len(self._servers)}.sh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_AGY_PATH}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        gemini_dir = Path(self._tmpdir.name) / f"profile-{len(self._servers)}"
        cfg = BridgeConfig(
            host="127.0.0.1",
            port=0,
            api_keys=(("rakazo", "rakazo-secret"),),
            admin_host="127.0.0.1",
            admin_port=0,
            vouch_public_url="https://auth.wecan.wang",
            agy_bin=str(wrapper),
            agy_gemini_dir=str(gemini_dir),
            tool_batch_ms=20,
        )
        bridge = AgyBridgeServer(cfg)
        await bridge.start()
        self._servers.append(bridge)
        admin = AdminServer(bridge)
        await admin.start()
        try:
            api_base = f"http://127.0.0.1:{bridge.port}"
            admin_base = f"http://127.0.0.1:{admin.port}"

            # Health check is publicly accessible without Vouch headers
            status, body = await asyncio.to_thread(_http_request, f"{admin_base}/health")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True})

            # Static index served (without old password login form)
            status, body = await asyncio.to_thread(_http_request, f"{admin_base}/")
            self.assertEqual(status, 200)
            html = body.decode("utf-8")
            self.assertIn("AGY Bridge", html)
            self.assertNotIn("login-password", html)

            # Unauthenticated /api/me and admin API rejected with 401
            status, body = await asyncio.to_thread(_http_request, f"{admin_base}/api/me")
            self.assertEqual(status, 401)
            self.assertEqual(
                json.loads(body)["vouch_public_url"], "https://auth.wecan.wang"
            )
            status, _ = await asyncio.to_thread(_http_request, f"{admin_base}/admin/api/keys")
            self.assertEqual(status, 401)

            # Vouch Forward Auth headers (including URL-query-encoded Chinese display name)
            vouch_headers = {
                "X-User-Id": "6ac4232f-ad81-4c04-accb-1e47b30faa6e",
                "X-User-Name": "bkcarlos",
                "X-User-Display-Name": "%E5%BC%A0%E4%B8%89+Admin",
                "X-User-Email": "bkcarlos@outlook.com",
                "X-User-Role": "admin",
                "X-Vouch-App": "agy-acp-bridge",
            }
            status, body = await asyncio.to_thread(
                _http_request, f"{admin_base}/api/me", headers=vouch_headers
            )
            self.assertEqual(status, 200)
            me = json.loads(body)
            self.assertTrue(me["authenticated"])
            self.assertEqual(me["user"]["id"], "6ac4232f-ad81-4c04-accb-1e47b30faa6e")
            self.assertEqual(me["user"]["username"], "bkcarlos")
            self.assertEqual(me["user"]["display_name"], "张三 Admin")
            self.assertEqual(me["user"]["email"], "bkcarlos@outlook.com")
            self.assertEqual(me["user"]["role"], "admin")
            self.assertEqual(me["user"]["app_code"], "agy-acp-bridge")

            auth_headers = {**vouch_headers, "X-Requested-With": "fetch"}

            # Old password login endpoint removed
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/login",
                method="POST",
                headers=auth_headers,
                payload={"password": "any"},
            )
            self.assertEqual(status, 404)

            # Missing CSRF header on mutating request rejected
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/keys",
                method="POST",
                headers=vouch_headers,
                payload={"name": "hum"},
            )
            self.assertEqual(status, 403)

            # Create key with allowed_models + rate_limit_rpm=1
            status, body = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/keys",
                method="POST",
                headers=auth_headers,
                payload={
                    "name": "hum",
                    "note": "Hum music service",
                    "allowed_models": ["gemini-4-neon"],
                    "rate_limit_rpm": 1,
                },
            )
            self.assertEqual(status, 201)
            created = json.loads(body)
            hum_id = created["key"]["id"]
            hum_secret = created["secret"]
            self.assertTrue(hum_secret.startswith("sk-agy-hum-"))

            # /v1/models filtered by allowed_models
            status, body = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/models",
                headers={"Authorization": f"Bearer {hum_secret}"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                [m["id"] for m in json.loads(body)["data"]],
                ["gemini-4-neon"],
            )

            # Disallowed model returns 403
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/chat/completions",
                method="POST",
                headers={"Authorization": f"Bearer {hum_secret}"},
                payload={
                    "model": "gemini-4-hydrogen",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            self.assertEqual(status, 403)

            # Allowed model succeeds once, second call hits 429 RPM limit
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/chat/completions",
                method="POST",
                headers={"Authorization": f"Bearer {hum_secret}"},
                payload={
                    "model": "gemini-4-neon",
                    "messages": [{"role": "user", "content": "first"}],
                },
            )
            self.assertEqual(status, 200)

            status, _ = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/chat/completions",
                method="POST",
                headers={"Authorization": f"Bearer {hum_secret}"},
                payload={
                    "model": "gemini-4-neon",
                    "messages": [{"role": "user", "content": "second"}],
                },
            )
            self.assertEqual(status, 429)

            # Disable key -> 401
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/keys/{hum_id}",
                method="PATCH",
                headers=auth_headers,
                payload={"enabled": False},
            )
            self.assertEqual(status, 200)
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/models",
                headers={"Authorization": f"Bearer {hum_secret}"},
            )
            self.assertEqual(status, 401)

            # Re-enable + rotate key -> old fails, new works
            await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/keys/{hum_id}",
                method="PATCH",
                headers=auth_headers,
                payload={"enabled": True},
            )
            status, body = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/keys/{hum_id}/rotate",
                method="POST",
                headers=auth_headers,
            )
            self.assertEqual(status, 200)
            new_secret = json.loads(body)["secret"]
            self.assertNotEqual(new_secret, hum_secret)

            status, _ = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/models",
                headers={"Authorization": f"Bearer {hum_secret}"},
            )
            self.assertEqual(status, 401)
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/models",
                headers={"Authorization": f"Bearer {new_secret}"},
            )
            self.assertEqual(status, 200)

            # Admin Playground non-streaming test
            status, body = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/playground/chat",
                method="POST",
                headers=auth_headers,
                payload={
                    "model": "gemini-4-neon",
                    "stream": False,
                    "messages": [{"role": "user", "content": "playground hello"}],
                },
            )
            self.assertEqual(status, 200)
            self.assertIn("echo=playground hello", body.decode("utf-8"))

            # Admin models endpoint
            status, body = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/models",
                headers=auth_headers,
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                [m["id"] for m in json.loads(body)["models"]],
                ["gemini-4-neon", "gemini-4-hydrogen"],
            )

            # Overview & Logs reflect all activity
            status, body = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/overview?hours=24",
                headers=auth_headers,
            )
            self.assertEqual(status, 200)
            ov = json.loads(body)
            self.assertGreaterEqual(ov["stats"]["summary"]["total_requests"], 5)
            self.assertEqual(ov["runtime"]["total_keys"], 2)

            status, body = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/logs?key_name=admin-playground",
                headers=auth_headers,
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["total"], 1)

            # Delete key -> 401
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/keys/{hum_id}",
                method="DELETE",
                headers=auth_headers,
            )
            self.assertEqual(status, 200)
            status, _ = await asyncio.to_thread(
                _http_request,
                f"{api_base}/v1/models",
                headers={"Authorization": f"Bearer {new_secret}"},
            )
            self.assertEqual(status, 401)
        finally:
            await admin.close()

    async def test_admin_vouch_dev_mock_and_header_precedence(self) -> None:
        wrapper = Path(self._tmpdir.name) / f"agy-wrapper-{len(self._servers)}.sh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_AGY_PATH}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        gemini_dir = Path(self._tmpdir.name) / f"profile-{len(self._servers)}"
        cfg = BridgeConfig(
            host="127.0.0.1",
            port=0,
            api_key=API_KEY,
            admin_host="127.0.0.1",
            admin_port=0,
            vouch_dev_mock=True,
            vouch_dev_user_name="local-tester",
            vouch_dev_display_name="Local Tester",
            vouch_dev_role="admin",
            agy_bin=str(wrapper),
            agy_gemini_dir=str(gemini_dir),
            tool_batch_ms=20,
        )
        bridge = AgyBridgeServer(cfg)
        await bridge.start()
        self._servers.append(bridge)
        admin = AdminServer(bridge)
        await admin.start()
        try:
            admin_base = f"http://127.0.0.1:{admin.port}"
            status, body = await asyncio.to_thread(_http_request, f"{admin_base}/api/me")
            self.assertEqual(status, 200)
            me = json.loads(body)
            self.assertEqual(me["user"]["username"], "local-tester")
            self.assertEqual(me["user"]["display_name"], "Local Tester")

            # Explicit X-User-* headers override dev mock
            status, body = await asyncio.to_thread(
                _http_request,
                f"{admin_base}/admin/api/me",
                headers={
                    "X-User-Id": "11111111-1111-1111-1111-111111111111",
                    "X-User-Name": "realuser",
                    "X-User-Display-Name": "Real+User",
                },
            )
            self.assertEqual(status, 200)
            me2 = json.loads(body)
            self.assertEqual(me2["user"]["username"], "realuser")
            self.assertEqual(me2["user"]["display_name"], "Real User")
            self.assertEqual(me2["user"]["role"], "viewer")
            self.assertEqual(me2["user"]["permissions"], ["read"])
        finally:
            await admin.close()

    async def test_admin_rbac_roles(self) -> None:
        wrapper = Path(self._tmpdir.name) / f"agy-wrapper-{len(self._servers)}.sh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_AGY_PATH}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        gemini_dir = Path(self._tmpdir.name) / f"profile-{len(self._servers)}"
        cfg = BridgeConfig(
            host="127.0.0.1",
            port=0,
            api_key=API_KEY,
            admin_host="127.0.0.1",
            admin_port=0,
            agy_bin=str(wrapper),
            agy_gemini_dir=str(gemini_dir),
            tool_batch_ms=20,
        )
        bridge = AgyBridgeServer(cfg)
        await bridge.start()
        self._servers.append(bridge)
        admin = AdminServer(bridge)
        await admin.start()
        try:
            base = f"http://127.0.0.1:{admin.port}"

            def headers_for(role: str) -> dict[str, str]:
                return {
                    "X-User-Id": f"uid-{role}",
                    "X-User-Name": f"u_{role}",
                    "X-User-Role": role,
                    "X-Requested-With": "fetch",
                }

            # 1. viewer: read-only
            vh = headers_for("viewer")
            st, body = await asyncio.to_thread(_http_request, f"{base}/api/me", headers=vh)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["user"]["permissions"], ["read"])

            for ep in ("/admin/api/overview", "/admin/api/models", "/admin/api/keys", "/admin/api/logs"):
                st, _ = await asyncio.to_thread(_http_request, f"{base}{ep}", headers=vh)
                self.assertEqual(st, 200, f"viewer should read {ep}")

            st, _ = await asyncio.to_thread(_http_request, f"{base}/admin/api/models?refresh=1", headers=vh)
            self.assertEqual(st, 403)
            st, _ = await asyncio.to_thread(
                _http_request, f"{base}/admin/api/keys", method="POST", headers=vh, payload={"name": "k1"}
            )
            self.assertEqual(st, 403)
            st, _ = await asyncio.to_thread(
                _http_request,
                f"{base}/admin/api/playground/chat",
                method="POST",
                headers=vh,
                payload={"model": "gemini-4-neon", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(st, 403)

            # 2. user: read + playground, no key mutations or force model refresh
            uh = headers_for("user")
            st, body = await asyncio.to_thread(_http_request, f"{base}/api/me", headers=uh)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["user"]["permissions"], ["playground", "read"])

            st, body = await asyncio.to_thread(
                _http_request,
                f"{base}/admin/api/playground/chat",
                method="POST",
                headers=uh,
                payload={"model": "gemini-4-neon", "stream": False, "messages": [{"role": "user", "content": "user hi"}]},
            )
            self.assertEqual(st, 200)
            self.assertIn("echo=user hi", body.decode("utf-8"))

            st, _ = await asyncio.to_thread(_http_request, f"{base}/admin/api/models?refresh=1", headers=uh)
            self.assertEqual(st, 403)
            st, _ = await asyncio.to_thread(
                _http_request, f"{base}/admin/api/keys", method="POST", headers=uh, payload={"name": "k1"}
            )
            self.assertEqual(st, 403)

            # 3. admin: full access including key lifecycle and force refresh
            ah = headers_for("admin")
            st, _ = await asyncio.to_thread(_http_request, f"{base}/admin/api/models?refresh=1", headers=ah)
            self.assertEqual(st, 200)
            st, body = await asyncio.to_thread(
                _http_request, f"{base}/admin/api/keys", method="POST", headers=ah, payload={"name": "k-admin"}
            )
            self.assertEqual(st, 201)
            kid = json.loads(body)["key"]["id"]

            # user/viewer cannot patch, rotate, or delete created key
            for rh in (vh, uh):
                st, _ = await asyncio.to_thread(
                    _http_request, f"{base}/admin/api/keys/{kid}", method="PATCH", headers=rh, payload={"enabled": False}
                )
                self.assertEqual(st, 403)
                st, _ = await asyncio.to_thread(
                    _http_request, f"{base}/admin/api/keys/{kid}/rotate", method="POST", headers=rh
                )
                self.assertEqual(st, 403)
                st, _ = await asyncio.to_thread(
                    _http_request, f"{base}/admin/api/keys/{kid}", method="DELETE", headers=rh
                )
                self.assertEqual(st, 403)

            # 4. unknown role: fail-closed 403 on all /admin/api/*
            gh = headers_for("guest")
            st, _ = await asyncio.to_thread(_http_request, f"{base}/admin/api/overview", headers=gh)
            self.assertEqual(st, 403)
        finally:
            await admin.close()


if __name__ == "__main__":
    unittest.main()
