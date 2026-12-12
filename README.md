# agy-acp-bridge

A zero-dependency Python 3 `asyncio` bridge that exposes Google's official Antigravity CLI (`agy acp`) as an OpenAI-compatible HTTP API (`/v1/models`, `/v1/chat/completions`) for self-hosted Rakazo Docker deployments.

## Features

- Pure Python 3 standard library (no `pip` or `npm` dependencies required)
- `GET /health` health check
- `GET /v1/models` backed by live `agy acp` model discovery with TTL caching
- `POST /v1/chat/completions` with streaming SSE (`stream: true`), non-streaming JSON, token usage reporting, and base64 image inputs (`image_url`)
- OpenAI function `tools` bridged to `agy acp` via an ephemeral per-request loopback Streamable HTTP MCP server (`enabledTools: []` keeps `agy`'s own built-in tools disabled)
- Constant-time Bearer token authentication and Docker-bridge-only binding by default

## Quick Start

1. Install and sign in to Antigravity CLI with a dedicated profile directory:

```bash
curl -fsSL https://antigravity.google/cli/install.sh | bash
mkdir -p -m 700 "$HOME/.rakazo-antigravity"
"$HOME/.local/bin/agy" acp --gemini-dir "$HOME/.rakazo-antigravity" --login
```

2. Run the bridge:

```bash
BRIDGE_API_KEY="replace-with-random-secret" \
BRIDGE_HOST="127.0.0.1" \
BRIDGE_PORT="18080" \
AGY_BIN="$HOME/.local/bin/agy" \
AGY_GEMINI_DIR="$HOME/.rakazo-antigravity" \
python3 -m agy_acp_bridge
```

3. Run unit tests:

```bash
python3 -m unittest discover -s tests -v
```

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `BRIDGE_HOST` | `127.0.0.1` | Listen address (use Docker gateway e.g. `172.18.0.1` on Linux server) |
| `BRIDGE_PORT` | `18080` | Listen port |
| `BRIDGE_API_KEY` | *(required)* | Bearer token required on `/v1/*` endpoints |
| `AGY_BIN` | `agy` | Path to the `agy` binary |
| `AGY_GEMINI_DIR` | `~/.rakazo-antigravity` | Dedicated Gemini profile directory for `--gemini-dir` |
| `BRIDGE_MODEL_CACHE_TTL` | `300` | Seconds to cache discovered models from `agy acp` |
| `BRIDGE_MAX_CONCURRENT` | `4` | Max concurrent `agy acp` turns |
| `BRIDGE_TURN_TIMEOUT` | `300` | Per-turn timeout in seconds |
| `BRIDGE_TOOL_BATCH_MS` | `80` | Window in ms to collect parallel tool calls before cancelling the ACP turn |
| `BRIDGE_LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
