#!/usr/bin/env bash
set -euo pipefail

APP_URL="${1:-http://localhost:8001}"

echo "Starting Cloudflare quick tunnel for ${APP_URL}"
exec cloudflared tunnel --url "${APP_URL}"

