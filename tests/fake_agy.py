#!/usr/bin/env python3
"""Deterministic fake `agy acp` binary for offline integration testing."""

from __future__ import annotations

import json
import sys
import urllib.request
from typing import Any


def send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
    sys.stdout.flush()


def mcp_post(
    url: str, headers: dict[str, str], payload: dict[str, Any]
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


def main() -> None:
    mode = "normal"
    for arg in sys.argv[1:]:
        if arg.startswith("--fake-mode="):
            mode = arg.split("=", 1)[1]

    selected_model = "gemini-4-neon"
    mcp_entry: dict[str, Any] | None = None
    system_prompt = ""
    session_id = "sess_fake_1"

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            send(
                {
                    "id": req_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {
                            "promptCapabilities": {"image": True},
                            "sessionCapabilities": {"delete": True},
                        },
                    },
                }
            )
            continue

        if method == "session/new":
            if mode == "auth_required":
                send(
                    {
                        "id": req_id,
                        "error": {"code": -32000, "message": "Authentication required"},
                    }
                )
                continue
            servers = params.get("mcpServers") or []
            if servers:
                mcp_entry = servers[0]
            meta = (params.get("_meta") or {}).get("antigravity") or {}
            system_prompt = (meta.get("systemPrompt") or {}).get("append", "")
            send(
                {
                    "id": req_id,
                    "result": {
                        "sessionId": session_id,
                        "configOptions": [
                            {
                                "id": "model",
                                "category": "model",
                                "currentValue": selected_model,
                                "options": [
                                    {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                                    {
                                        "value": "gemini-4-hydrogen",
                                        "name": "Gemini 4 Hydrogen",
                                    },
                                ],
                            }
                        ],
                    },
                }
            )
            continue

        if method == "session/set_config_option":
            if params.get("configId") == "model":
                selected_model = params.get("value", selected_model)
            send({"id": req_id, "result": {}})
            continue

        if method == "session/prompt":
            blocks = params.get("prompt") or []
            text_joined = " ".join(
                b.get("text", "") for b in blocks if b.get("type") == "text"
            )
            image_count = sum(1 for b in blocks if b.get("type") == "image")

            if mode == "builtin_tool":
                send(
                    {
                        "method": "session/update",
                        "params": {
                            "sessionId": session_id,
                            "update": {
                                "sessionUpdate": "tool_call",
                                "name": "shell_exec",
                            },
                        },
                    }
                )
                send({"id": req_id, "result": {"stopReason": "cancelled"}})
                continue

            if mode == "tool_call" and mcp_entry is not None:
                headers = {
                    h["name"]: h["value"] for h in (mcp_entry.get("headers") or [])
                }
                url = mcp_entry["url"]
                mcp_post(
                    url,
                    headers,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    },
                )
                listed = mcp_post(
                    url,
                    headers,
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                )
                tools = listed["result"]["tools"]
                # Call first tool (and second if two tools exist to test parallel batching)
                for idx, tool in enumerate(tools[:2]):
                    mcp_post(
                        url,
                        headers,
                        {
                            "jsonrpc": "2.0",
                            "id": 10 + idx,
                            "method": "tools/call",
                            "params": {
                                "name": tool["name"],
                                "arguments": {"query": text_joined, "idx": idx},
                            },
                        },
                    )
                send(
                    {
                        "id": req_id,
                        "result": {
                            "stopReason": "cancelled",
                            "usage": {
                                "inputTokens": 20,
                                "outputTokens": 12,
                                "totalTokens": 32,
                            },
                        },
                    }
                )
                continue

            send(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "thinking..."},
                        },
                    },
                }
            )
            reply = f"model={selected_model};sys={system_prompt};images={image_count};echo={text_joined}"
            midpoint = max(1, len(reply) // 2)
            for chunk in (reply[:midpoint], reply[midpoint:]):
                if chunk:
                    send(
                        {
                            "method": "session/update",
                            "params": {
                                "sessionId": session_id,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": chunk},
                                },
                            },
                        }
                    )
            send(
                {
                    "id": req_id,
                    "result": {
                        "stopReason": "end_turn",
                        "usage": {
                            "inputTokens": 15,
                            "outputTokens": 25,
                            "totalTokens": 40,
                            "cachedReadTokens": 5,
                            "thoughtTokens": 7,
                        },
                    },
                }
            )
            continue

        if method == "session/delete":
            send({"id": req_id, "result": {}})
            continue

        if method == "session/cancel":
            continue

        if req_id is not None:
            send(
                {
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown method {method}"},
                }
            )


if __name__ == "__main__":
    main()
