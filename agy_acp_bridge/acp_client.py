from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import signal
import tempfile
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .config import BridgeConfig
from .mcp_tool_server import EphemeralMcpToolServer

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
AUTH_REQUIRED_CODE = -32000
ACP_TOOL_SERVER_NAME = "bridge"
STDERR_TAIL_LIMIT = 4096
STDOUT_LINE_LIMIT = 16 * 1024 * 1024

_ENV_ALLOWLIST_EXACT = {
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "LANG",
    "TMPDIR",
    "TEMP",
    "TMP",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
}
_ENV_ALLOWLIST_PREFIXES = ("LC_", "XDG_")


class AcpError(Exception):
    def __init__(
        self,
        message: str,
        code: int = -32000,
        status_code: int = 502,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.data = data


class AcpAuthRequiredError(AcpError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=AUTH_REQUIRED_CODE, status_code=401)


class AcpInvalidModelError(AcpError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=-32602, status_code=400)


class AcpOwnToolUseError(AcpError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code=-32001, status_code=502)


@dataclass
class CompletionResult:
    model: str
    text: str
    reasoning_text: str
    tool_calls: list[dict[str, Any]]
    finish_reason: str
    usage: dict[str, Any] | None = None


@dataclass
class ModelProbeResult:
    models: list[dict[str, str]]
    default_model_id: str | None = None


def build_cli_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for k, v in source.items():
        if k in _ENV_ALLOWLIST_EXACT or k.startswith(_ENV_ALLOWLIST_PREFIXES):
            env[k] = v

    home = env.get("HOME") or os.path.expanduser("~")
    env["HOME"] = home
    extra_bins = [
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".antigravity", "antigravity", "bin"),
    ]
    current_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for bin_dir in extra_bins:
        if bin_dir not in current_parts:
            current_parts.append(bin_dir)
    env["PATH"] = os.pathsep.join(current_parts)
    return env


def ensure_private_dir(path: str) -> str:
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.path.islink(path):
        raise AcpError(f"Profile path must not be a symlink: {path}", status_code=500)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
        if isinstance(content.get("text"), str):
            return content["text"]
    if isinstance(content, list):
        return "".join(_extract_text(item) for item in content)
    return ""


def flatten_model_options(options: Any) -> list[dict[str, str]]:
    if not isinstance(options, list):
        return []
    seen: set[str] = set()
    models: list[dict[str, str]] = []

    def visit(items: list[Any]) -> None:
        for raw in items:
            if not isinstance(raw, dict):
                continue
            nested = raw.get("options")
            if isinstance(nested, list):
                visit(nested)
                continue
            value = raw.get("value")
            if not isinstance(value, str) or not value.strip():
                continue
            model_id = value.strip()
            if model_id in seen:
                continue
            seen.add(model_id)
            label = raw.get("name") or raw.get("label") or model_id
            models.append(
                {
                    "id": model_id,
                    "label": str(label).strip() or model_id,
                }
            )

    visit(options)
    return models


def extract_models(opened: dict[str, Any]) -> ModelProbeResult:
    options = opened.get("configOptions")
    if not isinstance(options, list):
        options = []
    choice = next(
        (
            opt
            for opt in options
            if isinstance(opt, dict)
            and (opt.get("category") == "model" or opt.get("id") == "model")
        ),
        None,
    )
    if not isinstance(choice, dict):
        raise AcpError("Antigravity CLI offered no model choice for its sessions.")

    models = flatten_model_options(choice.get("options"))
    raw_current = choice.get("currentValue")
    current_value = (
        raw_current.strip()
        if isinstance(raw_current, str) and raw_current.strip()
        else None
    )

    if not models and current_value:
        return ModelProbeResult(
            models=[{"id": current_value, "label": current_value}],
            default_model_id=current_value,
        )
    if not models:
        raise AcpError("Antigravity CLI did not list any models for this account.")

    default_id = (
        current_value
        if current_value and any(m["id"] == current_value for m in models)
        else models[0]["id"]
    )
    return ModelProbeResult(models=models, default_model_id=default_id)


def _reported_tool_name(update: dict[str, Any]) -> str | None:
    name = update.get("name")
    if not isinstance(name, str):
        if update.get("sessionUpdate") == "tool_call" or "title" in update:
            title = update.get("title")
            if isinstance(title, str):
                name = title
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    if name.startswith("mcp_"):
        name = name[4:]
    return name


class AcpAgent:
    """Async JSON-RPC 2.0 stdio client for `agy acp`."""

    def __init__(
        self,
        command: str,
        args: list[str],
        cwd: str,
        env: dict[str, str],
        on_notification: Callable[[str, dict[str, Any]], Awaitable[None] | None],
        on_request: Callable[[str, dict[str, Any]], Awaitable[Any]],
    ) -> None:
        self._command = command
        self._args = args
        self._cwd = cwd
        self._env = env
        self._on_notification = on_notification
        self._on_request = on_request
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._stderr_tail = ""
        self._tasks: list[asyncio.Task[Any]] = []
        self._closed = False
        self._exited_future: asyncio.Future[Exception] | None = None

    @property
    def stderr_tail(self) -> str:
        return self._stderr_tail.strip()

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._exited_future = loop.create_future()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self._command,
                *self._args,
                cwd=self._cwd,
                env=self._env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STDOUT_LINE_LIMIT,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise AcpError(
                f"Antigravity CLI binary not found: {self._command}",
                status_code=503,
            ) from exc

        self._tasks.append(asyncio.create_task(self._read_stdout()))
        self._tasks.append(asyncio.create_task(self._read_stderr()))
        self._tasks.append(asyncio.create_task(self._wait_exit()))

    def _fail_all(self, error: Exception) -> None:
        if self._exited_future and not self._exited_future.done():
            self._exited_future.set_result(error)
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(error)
        self._pending.clear()

    async def _wait_exit(self) -> None:
        assert self._proc is not None
        code = await self._proc.wait()
        detail = f"Antigravity CLI exited with code {code}"
        if self._stderr_tail.strip():
            detail += f": {self._stderr_tail.strip()[-400:]}"
        self._fail_all(AcpError(detail, status_code=502))

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                chunk = await self._proc.stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                self._stderr_tail = (self._stderr_tail + text)[-STDERR_TAIL_LIMIT:]
        except Exception:
            pass

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").strip()
                if not raw:
                    continue
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON stdout line from agy: %s", raw[:200])
                    continue
                if not isinstance(message, dict):
                    continue

                method = message.get("method")
                if isinstance(method, str):
                    params = message.get("params")
                    if not isinstance(params, dict):
                        params = {}
                    if "id" not in message or message["id"] is None:
                        try:
                            res = self._on_notification(method, params)
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception:
                            logger.exception("Error in ACP notification handler")
                    else:
                        asyncio.create_task(
                            self._answer_request(message["id"], method, params)
                        )
                    continue

                req_id = message.get("id")
                if not isinstance(req_id, int):
                    continue
                fut = self._pending.pop(req_id, None)
                if fut is None or fut.done():
                    continue
                if "error" in message and message["error"] is not None:
                    err = message["error"]
                    code = err.get("code", -32000) if isinstance(err, dict) else -32000
                    msg = (
                        err.get("message", "Unknown ACP error")
                        if isinstance(err, dict)
                        else str(err)
                    )
                    data = err.get("data") if isinstance(err, dict) else None
                    if code == AUTH_REQUIRED_CODE:
                        fut.set_exception(
                            AcpAuthRequiredError(
                                f"Antigravity CLI is not signed in ({msg}). "
                                "Run `agy acp --gemini-dir <dir> --login` on the server."
                            )
                        )
                    else:
                        fut.set_exception(AcpError(msg, code=code, data=data))
                else:
                    fut.set_result(message.get("result"))
        except Exception as exc:
            self._fail_all(AcpError(f"ACP stdout read failed: {exc}", status_code=502))

    async def _answer_request(
        self, req_id: Any, method: str, params: dict[str, Any]
    ) -> None:
        try:
            result = await self._on_request(method, params)
            self._write({"id": req_id, "result": result})
        except AcpError as exc:
            self._write(
                {"id": req_id, "error": {"code": exc.code, "message": str(exc)}}
            )
        except Exception as exc:
            self._write(
                {"id": req_id, "error": {"code": -32601, "message": str(exc)}}
            )

    def _write(self, payload: dict[str, Any]) -> None:
        if self._closed or self._proc is None or self._proc.stdin is None:
            return
        if self._proc.stdin.is_closing():
            return
        line = json.dumps({"jsonrpc": "2.0", **payload}, ensure_ascii=False) + "\n"
        try:
            self._proc.stdin.write(line.encode("utf-8"))
        except Exception:
            pass

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._write({"method": method, "params": params or {}})

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60.0,
    ) -> Any:
        if self._closed or self._proc is None:
            raise AcpError("ACP agent is not running", status_code=502)
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        self._write({"id": req_id, "method": method, "params": params or {}})
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise AcpError(
                f"Antigravity CLI timed out during `{method}` after {timeout:.0f}s",
                status_code=504,
            ) from exc

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._proc is not None:
            if self._proc.stdin and not self._proc.stdin.is_closing():
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass
            if self._proc.returncode is None:
                try:
                    os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except Exception:
                    try:
                        self._proc.terminate()
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    try:
                        os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
                    except Exception:
                        try:
                            self._proc.kill()
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


def _agy_args(config: BridgeConfig) -> list[str]:
    profile_dir = ensure_private_dir(config.agy_gemini_dir)
    return [
        "acp",
        "--gemini-dir",
        profile_dir,
        "--process-per-session",
        *config.agy_extra_args,
    ]


async def probe_models(config: BridgeConfig) -> ModelProbeResult:
    cwd = tempfile.mkdtemp(prefix="agy-bridge-probe-")
    os.chmod(cwd, 0o700)
    agent: AcpAgent | None = None
    try:

        async def on_request(method: str, _params: dict[str, Any]) -> Any:
            if method == "session/request_permission":
                return {"outcome": {"outcome": "cancelled"}}
            raise AcpError(f"Method not found: {method}", code=-32601)

        agent = AcpAgent(
            command=config.agy_bin,
            args=_agy_args(config),
            cwd=cwd,
            env=build_cli_env(),
            on_notification=lambda _m, _p: None,
            on_request=on_request,
        )
        await agent.start()

        init = await agent.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
            },
            timeout=config.probe_timeout,
        )
        if not isinstance(init, dict) or init.get("protocolVersion") != PROTOCOL_VERSION:
            raise AcpError(
                f"Antigravity CLI speaks ACP version {init.get('protocolVersion') if isinstance(init, dict) else init}, expected {PROTOCOL_VERSION}."
            )

        caps = init.get("agentCapabilities") or {}
        sess_caps = caps.get("sessionCapabilities") or {}
        end_method = (
            "session/delete"
            if sess_caps.get("delete")
            else "session/close"
            if sess_caps.get("close")
            else None
        )

        opened = await agent.request(
            "session/new",
            {
                "cwd": cwd,
                "mcpServers": [],
                "_meta": {
                    "antigravity": {
                        "enabledTools": [],
                        "eagerMcpServers": [],
                        "systemPrompt": {"append": ""},
                    }
                },
            },
            timeout=config.probe_timeout,
        )
        if not isinstance(opened, dict) or not isinstance(opened.get("sessionId"), str):
            raise AcpError("Antigravity CLI did not return a sessionId.")

        session_id = opened["sessionId"].strip()
        try:
            return extract_models(opened)
        finally:
            if end_method and session_id:
                try:
                    await agent.request(end_method, {"sessionId": session_id}, timeout=1.0)
                except Exception:
                    pass
    finally:
        if agent is not None:
            await agent.stop()
        shutil.rmtree(cwd, ignore_errors=True)


async def run_acp_completion(
    config: BridgeConfig,
    *,
    model_id: str,
    system_prompt: str,
    prompt_blocks: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    reasoning_effort: str | None = None,
    on_ready: Callable[[str], Awaitable[None]] | None = None,
    on_text_delta: Callable[[str], Awaitable[None]] | None = None,
    on_thought_delta: Callable[[str], Awaitable[None]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> CompletionResult:
    cwd = tempfile.mkdtemp(prefix="agy-bridge-turn-")
    os.chmod(cwd, 0o700)
    agent: AcpAgent | None = None
    tool_server: EphemeralMcpToolServer | None = None
    cancel_task: asyncio.Task[Any] | None = None
    batch_cancel_task: asyncio.Task[Any] | None = None

    try:
        captured_tool_calls: list[dict[str, Any]] = []
        tool_calls_triggered = False
        session_id: str | None = None
        end_method: str | None = None
        cancelled_for_tools = False
        cancelled_by_client = False
        violation: Exception | None = None
        reply_chunks: list[str] = []
        thought_chunks: list[str] = []

        own_tool_names: set[str] = set()
        for t in tools:
            name = t["name"]
            own_tool_names.add(f"{ACP_TOOL_SERVER_NAME}_{name}")
            own_tool_names.add(name)

        def send_cancel() -> None:
            if agent is not None and session_id:
                agent.notify("session/cancel", {"sessionId": session_id})

        async def cancel_after_tool_batch() -> None:
            nonlocal cancelled_for_tools
            if config.tool_batch_ms > 0:
                await asyncio.sleep(config.tool_batch_ms / 1000.0)
            cancelled_for_tools = True
            send_cancel()

        async def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            nonlocal tool_calls_triggered, batch_cancel_task
            call_id = f"call_{secrets.token_hex(12)}"
            captured_tool_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
            )
            if not tool_calls_triggered:
                tool_calls_triggered = True
                batch_cancel_task = asyncio.create_task(cancel_after_tool_batch())
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "Tool call captured and delegated to client.",
                    }
                ],
                "isError": True,
            }

        if tools:
            tool_server = EphemeralMcpToolServer(
                name=ACP_TOOL_SERVER_NAME,
                tools=tools,
                on_tool_call=handle_tool_call,
            )
            await tool_server.start()

        async def on_notification(method: str, params: dict[str, Any]) -> None:
            nonlocal violation
            if method != "session/update":
                return
            if session_id and params.get("sessionId") != session_id:
                return
            update = params.get("update")
            if not isinstance(update, dict):
                return
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                if tool_calls_triggered or cancelled_by_client or violation:
                    return
                text = _extract_text(update.get("content"))
                if text:
                    reply_chunks.append(text)
                    if on_text_delta is not None:
                        await on_text_delta(text)
            elif kind == "agent_thought_chunk":
                if tool_calls_triggered or cancelled_by_client or violation:
                    return
                text = _extract_text(update.get("content"))
                if text:
                    thought_chunks.append(text)
                    if on_thought_delta is not None:
                        await on_thought_delta(text)
            elif kind in ("tool_call", "tool_call_update"):
                reported = _reported_tool_name(update)
                if kind == "tool_call" or reported is not None:
                    if not reported or reported not in own_tool_names:
                        violation = AcpOwnToolUseError(
                            f"Antigravity CLI attempted built-in tool `{reported or 'unknown'}` which is disabled."
                        )
                        send_cancel()

        async def on_request(method: str, params: dict[str, Any]) -> Any:
            nonlocal violation
            if method == "session/request_permission":
                if (
                    not session_id
                    or params.get("sessionId") != session_id
                    or cancelled_by_client
                    or violation
                ):
                    return {"outcome": {"outcome": "cancelled"}}
                tool_call = params.get("toolCall")
                if not isinstance(tool_call, dict):
                    tool_call = {}
                req_name = _reported_tool_name(
                    {**tool_call, "sessionUpdate": "tool_call"}
                )
                if req_name and req_name in own_tool_names:
                    options = params.get("options")
                    if isinstance(options, list):
                        valid = [
                            o
                            for o in options
                            if isinstance(o, dict) and isinstance(o.get("optionId"), str)
                        ]
                        chosen = next(
                            (o for o in valid if o.get("kind") == "allow_once"),
                            next(
                                (o for o in valid if o.get("kind") == "allow_always"),
                                None,
                            ),
                        )
                        if chosen is not None:
                            return {
                                "outcome": {
                                    "outcome": "selected",
                                    "optionId": chosen["optionId"],
                                }
                            }
                violation = AcpOwnToolUseError(
                    f"Antigravity CLI requested permission for disallowed tool `{req_name or 'unknown'}`."
                )
                send_cancel()
                return {"outcome": {"outcome": "cancelled"}}
            raise AcpError(f"Method not found: {method}", code=-32601)

        agent = AcpAgent(
            command=config.agy_bin,
            args=_agy_args(config),
            cwd=cwd,
            env=build_cli_env(),
            on_notification=on_notification,
            on_request=on_request,
        )
        await agent.start()

        init = await agent.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
            },
            timeout=config.probe_timeout,
        )
        if not isinstance(init, dict) or init.get("protocolVersion") != PROTOCOL_VERSION:
            raise AcpError(
                f"Antigravity CLI speaks ACP version {init.get('protocolVersion') if isinstance(init, dict) else init}, expected {PROTOCOL_VERSION}."
            )

        caps = init.get("agentCapabilities") or {}
        sess_caps = caps.get("sessionCapabilities") or {}
        end_method = (
            "session/delete"
            if sess_caps.get("delete")
            else "session/close"
            if sess_caps.get("close")
            else None
        )

        mcp_servers = [tool_server.entry] if tool_server is not None else []
        opened = await agent.request(
            "session/new",
            {
                "cwd": cwd,
                "mcpServers": mcp_servers,
                "_meta": {
                    "antigravity": {
                        "enabledTools": [],
                        "eagerMcpServers": [ACP_TOOL_SERVER_NAME]
                        if tool_server is not None
                        else [],
                        "systemPrompt": {"append": system_prompt},
                    }
                },
            },
            timeout=config.probe_timeout,
        )
        if not isinstance(opened, dict) or not isinstance(opened.get("sessionId"), str):
            raise AcpError("Antigravity CLI did not start a session.")
        session_id = opened["sessionId"].strip()

        # Model selection
        config_options = opened.get("configOptions")
        if not isinstance(config_options, list):
            config_options = []
        model_choice = next(
            (
                opt
                for opt in config_options
                if isinstance(opt, dict)
                and (opt.get("category") == "model" or opt.get("id") == "model")
            ),
            None,
        )
        resolved_model = model_id
        if isinstance(model_choice, dict):
            available = [m["id"] for m in flatten_model_options(model_choice.get("options"))]
            current_val = model_choice.get("currentValue")
            if model_id != "default" and available and model_id not in available:
                raise AcpInvalidModelError(
                    f"Model '{model_id}' is not offered by Antigravity CLI. "
                    f"Available models: {', '.join(available[:20])}"
                )
            if model_id == "default" and isinstance(current_val, str) and current_val:
                resolved_model = current_val
            elif current_val != resolved_model:
                await agent.request(
                    "session/set_config_option",
                    {
                        "sessionId": session_id,
                        "configId": model_choice["id"],
                        "value": resolved_model,
                    },
                    timeout=config.probe_timeout,
                )

        # Optional reasoning_effort selection if exposed by CLI
        if reasoning_effort:
            effort_choice = next(
                (
                    opt
                    for opt in config_options
                    if isinstance(opt, dict)
                    and (
                        opt.get("category")
                        in ("thought_level", "reasoning_effort", "thinking")
                        or opt.get("id")
                        in ("thought_level", "reasoning_effort", "thinking")
                    )
                ),
                None,
            )
            if isinstance(effort_choice, dict):
                effort_vals = [
                    m["id"] for m in flatten_model_options(effort_choice.get("options"))
                ]
                if reasoning_effort in effort_vals and effort_choice.get("currentValue") != reasoning_effort:
                    await agent.request(
                        "session/set_config_option",
                        {
                            "sessionId": session_id,
                            "configId": effort_choice["id"],
                            "value": reasoning_effort,
                        },
                        timeout=config.probe_timeout,
                    )

        # Strip images if CLI says it does not accept images
        prompt_caps = caps.get("promptCapabilities") or {}
        if prompt_caps.get("image") is False:
            filtered_blocks = [b for b in prompt_blocks if b.get("type") != "image"]
            if not filtered_blocks:
                filtered_blocks = [{"type": "text", "text": "[image omitted: model does not support images]"}]
            effective_blocks = filtered_blocks
        else:
            effective_blocks = prompt_blocks

        if on_ready is not None:
            await on_ready(resolved_model)

        if cancel_event is not None:

            async def watch_cancel() -> None:
                nonlocal cancelled_by_client
                await cancel_event.wait()
                cancelled_by_client = True
                send_cancel()

            cancel_task = asyncio.create_task(watch_cancel())

        response: dict[str, Any] = {}
        try:
            raw_resp = await agent.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": effective_blocks},
                timeout=config.turn_timeout,
            )
            if isinstance(raw_resp, dict):
                response = raw_resp
        except AcpError:
            if not captured_tool_calls and not cancelled_by_client:
                if violation:
                    raise violation
                raise

        if batch_cancel_task is not None and not batch_cancel_task.done():
            # Wait briefly in case more parallel tool calls are flushing
            try:
                await asyncio.wait_for(batch_cancel_task, timeout=0.5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

        if violation is not None and not captured_tool_calls:
            raise violation

        usage = response.get("usage") if isinstance(response.get("usage"), dict) else None

        if captured_tool_calls:
            return CompletionResult(
                model=resolved_model,
                text="".join(reply_chunks),
                reasoning_text="".join(thought_chunks),
                tool_calls=captured_tool_calls,
                finish_reason="tool_calls",
                usage=usage,
            )

        stop_reason = response.get("stopReason")
        if stop_reason == "max_tokens":
            finish_reason = "length"
        elif stop_reason == "refusal":
            raise AcpError("Antigravity CLI refused to answer.", status_code=502)
        elif stop_reason in ("end_turn", None) or (
            stop_reason == "cancelled" and (cancelled_by_client or cancelled_for_tools)
        ):
            finish_reason = "stop"
        else:
            raise AcpError(
                f"Antigravity CLI stopped unexpectedly (stopReason={stop_reason}).",
                status_code=502,
            )

        return CompletionResult(
            model=resolved_model,
            text="".join(reply_chunks),
            reasoning_text="".join(thought_chunks),
            tool_calls=[],
            finish_reason=finish_reason,
            usage=usage,
        )
    finally:
        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
        if batch_cancel_task is not None and not batch_cancel_task.done():
            batch_cancel_task.cancel()
        if agent is not None:
            if end_method and session_id:
                try:
                    await agent.request(end_method, {"sessionId": session_id}, timeout=1.0)
                except Exception:
                    pass
            await agent.stop()
        if tool_server is not None:
            await tool_server.close()
        shutil.rmtree(cwd, ignore_errors=True)
