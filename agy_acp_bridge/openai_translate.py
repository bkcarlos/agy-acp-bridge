from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any

_DATA_URI_RE = re.compile(
    r"^data:(?P<mime>image/[a-zA-Z0-9.+-]+);base64,(?P<data>[A-Za-z0-9+/=\s]+)$"
)


@dataclass
class ParsedOpenAIRequest:
    model: str
    system_prompt: str
    prompt_blocks: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    stream: bool
    include_usage: bool
    reasoning_effort: str | None


def _extract_content_parts(
    content: Any,
) -> tuple[str, list[dict[str, Any]]]:
    """Return (text, image_blocks) from an OpenAI message content field."""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return str(content), []

    text_parts: list[str] = []
    images: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            text_parts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in ("text", "input_text"):
            text = part.get("text")
            if isinstance(text, str):
                text_parts.append(text)
        elif part_type == "image_url":
            image_obj = part.get("image_url")
            url = (
                image_obj.get("url")
                if isinstance(image_obj, dict)
                else image_obj
                if isinstance(image_obj, str)
                else None
            )
            if isinstance(url, str):
                match = _DATA_URI_RE.match(url.strip())
                if match:
                    raw_b64 = re.sub(r"\s+", "", match.group("data"))
                    # Validate base64 cleanly
                    try:
                        base64.b64decode(raw_b64, validate=True)
                        images.append(
                            {
                                "type": "image",
                                "mimeType": match.group("mime"),
                                "data": raw_b64,
                            }
                        )
                    except ValueError:
                        text_parts.append("[unreadable base64 image]")
                else:
                    text_parts.append(f"[image url: {url}]")
    return "\n".join(p for p in text_parts if p), images


def _format_tool_calls(tool_calls: Any) -> str:
    if not isinstance(tool_calls, list) or not tool_calls:
        return ""
    lines = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        if not isinstance(fn, dict):
            continue
        name = fn.get("name", "unknown")
        args = fn.get("arguments", "{}")
        tc_id = tc.get("id", "")
        id_suffix = f" (id={tc_id})" if tc_id else ""
        lines.append(f"[Tool Call: {name}{id_suffix}] {args}")
    return "\n".join(lines)


def _convert_openai_tools(raw_tools: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_tools, list):
        return []
    mcp_tools: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_tools:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "function":
            continue
        fn = item.get("function")
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip() or name in seen:
            continue
        seen.add(name)
        description = fn.get("description")
        parameters = fn.get("parameters")
        if not isinstance(parameters, dict):
            parameters = {"type": "object", "properties": {}}
        mcp_tools.append(
            {
                "name": name,
                "description": description if isinstance(description, str) else "",
                "inputSchema": parameters,
            }
        )
    return mcp_tools


def parse_openai_request(payload: dict[str, Any]) -> ParsedOpenAIRequest:
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object")

    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Field 'model' is required")
    model = model.strip()

    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ValueError("Field 'messages' must be a non-empty array")

    system_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role", "user")).strip().lower()
        text, images = _extract_content_parts(msg.get("content"))
        if role in ("system", "developer"):
            if text.strip():
                system_parts.append(text.strip())
            continue

        turns.append(
            {
                "role": role,
                "name": msg.get("name"),
                "tool_call_id": msg.get("tool_call_id"),
                "tool_calls": msg.get("tool_calls"),
                "text": text,
                "images": images,
            }
        )

    prompt_blocks: list[dict[str, Any]] = []

    def push_text(chunk: str) -> None:
        if not chunk:
            return
        if prompt_blocks and prompt_blocks[-1].get("type") == "text":
            prompt_blocks[-1]["text"] += "\n\n" + chunk
        else:
            prompt_blocks.append({"type": "text", "text": chunk})

    if not turns:
        push_text("Please follow the system instructions.")
    elif len(turns) == 1 and turns[0]["role"] == "user":
        push_text(turns[0]["text"] or " ")
        prompt_blocks.extend(turns[0]["images"])
    else:
        # Format multi-turn history clearly so the model sees prior assistant replies,
        # tool calls, and tool results, and knows what to respond to next.
        history_turns = turns[:-1]
        last_turn = turns[-1]

        if history_turns:
            push_text("<conversation_history>")
            for t in history_turns:
                role = t["role"]
                header = role.upper()
                if role == "tool":
                    tc_id = t.get("tool_call_id") or ""
                    t_name = t.get("name") or ""
                    meta = " ".join(
                        p
                        for p in (
                            f"name={t_name}" if t_name else "",
                            f"call_id={tc_id}" if tc_id else "",
                        )
                        if p
                    )
                    header = f"TOOL RESULT ({meta})" if meta else "TOOL RESULT"
                body_parts = []
                if t["text"]:
                    body_parts.append(t["text"])
                tc_text = _format_tool_calls(t.get("tool_calls"))
                if tc_text:
                    body_parts.append(tc_text)
                body = "\n".join(body_parts) or "(empty)"
                push_text(f"{header}:\n{body}")
                prompt_blocks.extend(t["images"])
            push_text("</conversation_history>")

        last_role = last_turn["role"]
        if last_role == "user":
            push_text(last_turn["text"] or " ")
            prompt_blocks.extend(last_turn["images"])
        elif last_role == "tool":
            tc_id = last_turn.get("tool_call_id") or ""
            t_name = last_turn.get("name") or ""
            meta = " ".join(
                p
                for p in (
                    f"name={t_name}" if t_name else "",
                    f"call_id={tc_id}" if tc_id else "",
                )
                if p
            )
            header = f"TOOL RESULT ({meta})" if meta else "TOOL RESULT"
            push_text(
                f"{header}:\n{last_turn['text'] or '(empty)'}\n\n"
                "Continue the conversation based on the tool result(s) above."
            )
            prompt_blocks.extend(last_turn["images"])
        else:
            tc_text = _format_tool_calls(last_turn.get("tool_calls"))
            body = "\n".join(p for p in (last_turn["text"], tc_text) if p) or " "
            push_text(f"{last_role.upper()}:\n{body}")
            prompt_blocks.extend(last_turn["images"])

    tools = _convert_openai_tools(payload.get("tools"))
    tool_choice = payload.get("tool_choice")
    if tool_choice == "none":
        tools = []
    elif isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        fn_obj = tool_choice.get("function")
        if isinstance(fn_obj, dict) and isinstance(fn_obj.get("name"), str):
            forced_name = fn_obj["name"]
            tools = [t for t in tools if t["name"] == forced_name]
            system_parts.append(f"You must call the `{forced_name}` tool.")

    stream = bool(payload.get("stream", False))
    stream_options = payload.get("stream_options")
    include_usage = (
        isinstance(stream_options, dict)
        and bool(stream_options.get("include_usage", False))
    )

    reasoning_effort = payload.get("reasoning_effort")
    if not isinstance(reasoning_effort, str) or not reasoning_effort.strip():
        reasoning_effort = None
    else:
        reasoning_effort = reasoning_effort.strip().lower()

    return ParsedOpenAIRequest(
        model=model,
        system_prompt="\n\n".join(system_parts),
        prompt_blocks=prompt_blocks,
        tools=tools,
        stream=stream,
        include_usage=include_usage,
        reasoning_effort=reasoning_effort,
    )


def format_usage(raw_usage: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw_usage, dict):
        return None
    prompt_tokens = raw_usage.get("inputTokens")
    completion_tokens = raw_usage.get("outputTokens")
    total_tokens = raw_usage.get("totalTokens")
    if not isinstance(prompt_tokens, int):
        prompt_tokens = 0
    if not isinstance(completion_tokens, int):
        completion_tokens = 0
    if not isinstance(total_tokens, int):
        total_tokens = prompt_tokens + completion_tokens

    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    cached = raw_usage.get("cachedReadTokens")
    if isinstance(cached, int) and cached >= 0:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    thought = raw_usage.get("thoughtTokens")
    if isinstance(thought, int) and thought >= 0:
        usage["completion_tokens_details"] = {"reasoning_tokens": thought}
    return usage


def format_models_response(models: list[dict[str, str]]) -> dict[str, Any]:
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": m["id"],
                "object": "model",
                "created": now,
                "owned_by": "google-antigravity",
                **({"name": m["label"]} if m.get("label") else {}),
            }
            for m in models
        ],
    }


def format_completion_response(
    completion_id: str,
    created: int,
    model: str,
    text: str,
    reasoning_text: str,
    tool_calls: list[dict[str, Any]],
    finish_reason: str,
    usage: dict[str, Any] | None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": text if (text or not tool_calls) else None,
    }
    if reasoning_text:
        message["reasoning_content"] = reasoning_text
    if tool_calls:
        message["tool_calls"] = tool_calls

    resp: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
    }
    if usage is not None:
        resp["usage"] = usage
    return resp


def format_sse_chunk(
    completion_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
) -> bytes:
    chunk: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }
    if usage is not None:
        chunk["usage"] = usage
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")


def format_sse_usage_chunk(
    completion_id: str,
    created: int,
    model: str,
    usage: dict[str, Any],
) -> bytes:
    chunk: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [],
        "usage": usage,
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
