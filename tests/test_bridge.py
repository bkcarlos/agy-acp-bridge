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

from agy_acp_bridge.config import BridgeConfig
from agy_acp_bridge.server import AgyBridgeServer

FAKE_AGY_PATH = Path(__file__).resolve().parent / "fake_agy.py"
API_KEY = "test-secret-bridge-key"


def _http_request(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, bytes]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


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


if __name__ == "__main__":
    unittest.main()
