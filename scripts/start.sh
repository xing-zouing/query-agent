#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -d ".venv" ]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
fi

if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  cp .env.example .env
  echo "[AISQL] 已从 .env.example 创建 .env（无 API Key 时使用离线模式）"
fi

python -m scripts.bootstrap "$@"

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"
exec uvicorn app.main:app --host "$HOST" --port "$PORT"
