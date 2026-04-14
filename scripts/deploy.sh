#!/usr/bin/env bash
# deploy.sh — rsync irrigation-server from Mac to Jetson and restart service
# Usage: ./scripts/deploy.sh [jetson-host]   (default: "jetson" SSH alias)
set -euo pipefail

REMOTE="${1:-jetson}"
REMOTE_DIR="/home/sama/irrigation-server"
SERVICE="irrigation"

echo "==> Syncing to ${REMOTE}:${REMOTE_DIR} …"
rsync -avz --delete \
  --exclude='.git' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  --exclude='irrigation-env/' \
  --exclude='logs/' \
  --exclude='data/' \
  --exclude='.env.public' \
  --exclude='*.db' \
  --exclude='*.db-wal' \
  --exclude='*.db-shm' \
  "$(dirname "$0")/../" \
  "${REMOTE}:${REMOTE_DIR}/"

echo "==> Restarting ${SERVICE} service …"
ssh "${REMOTE}" "sudo systemctl restart ${SERVICE}"

echo "==> Service status:"
ssh "${REMOTE}" "sudo systemctl status ${SERVICE} --no-pager -l" || true

echo ""
echo "==> Live logs (Ctrl-C to stop):"
ssh "${REMOTE}" "journalctl -u ${SERVICE} -f -n 20"
