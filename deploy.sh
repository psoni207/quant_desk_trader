#!/usr/bin/env bash
set -euo pipefail

REMOTE_HOST="${REMOTE_HOST:-ubuntu@130.210.40.203}"
REMOTE_DIR="${REMOTE_DIR:-~/intraday-trade}"
SSH_KEY="${SSH_KEY:-$(ls -1 "$HOME"/Downloads/ssh-key-*.key 2>/dev/null | head -n 1)}"

if [[ -z "${SSH_KEY:-}" || ! -f "$SSH_KEY" ]]; then
  echo "ERROR: SSH key not found. Set SSH_KEY=/path/to/key.key" >&2
  exit 1
fi

echo "==> Syncing IntradayTrade source to ${REMOTE_HOST}:${REMOTE_DIR} ..."
ssh -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new "$REMOTE_HOST" "mkdir -p ${REMOTE_DIR}/data"

tar -czf - \
  --exclude='venv' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  --exclude='.DS_Store' \
  --exclude='.git' \
  --exclude='data/*.db*' \
  -C "$(cd "$(dirname "$0")" && pwd)" . \
  | ssh -i "$SSH_KEY" "$REMOTE_HOST" "tar -xzf - -C ${REMOTE_DIR}"

# Seed clean initial SQLite DB only if remote DB does not exist yet
LOCAL_DB="$(cd "$(dirname "$0")" && pwd)/data/intraday.db"
if [[ -f "$LOCAL_DB" ]]; then
  HAS_REMOTE_DB=$(ssh -i "$SSH_KEY" "$REMOTE_HOST" "test -f ${REMOTE_DIR}/data/intraday.db && echo yes || echo no")
  if [[ "$HAS_REMOTE_DB" == "no" ]]; then
    echo "==> Seeding initial clean data/intraday.db to ${REMOTE_HOST}:${REMOTE_DIR}/data/ ..."
    scp -i "$SSH_KEY" "$LOCAL_DB" "${REMOTE_HOST}:${REMOTE_DIR}/data/intraday.db"
  else
    echo "==> Preserving existing remote ${REMOTE_DIR}/data/intraday.db"
  fi
fi

echo "==> Building & starting Docker container on ${REMOTE_HOST} ..."
ssh -i "$SSH_KEY" "$REMOTE_HOST" "cd ${REMOTE_DIR} && docker compose up -d --build && docker compose ps"
