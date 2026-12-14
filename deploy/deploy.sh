#!/usr/bin/env bash
set -euo pipefail

REMOTE="${1:?Usage: deploy.sh user@host}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "Syncing agy-acp-bridge to ${REMOTE}:/opt/agy-acp-bridge ..."
ssh "${REMOTE}" "mkdir -p /opt/agy-acp-bridge /root/.rakazo-antigravity && chmod 700 /root/.rakazo-antigravity"
COPYFILE_DISABLE=1 tar -C "${SCRIPT_DIR}" \
  --exclude='.git' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.DS_Store' \
  -cf - agy_acp_bridge deploy README.md \
  | ssh "${REMOTE}" "tar -C /opt/agy-acp-bridge -xf -"

ssh "${REMOTE}" "cp /opt/agy-acp-bridge/deploy/agy-acp-bridge.service /etc/systemd/system/agy-acp-bridge.service && systemctl daemon-reload && systemctl enable agy-acp-bridge && systemctl restart agy-acp-bridge && systemctl is-active agy-acp-bridge"
echo "Done."
