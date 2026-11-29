#!/bin/bash
# 离线验收检查：不触网、不读真实凭据、不发消息/电话。
set -euo pipefail
cd "$(dirname "$0")/../.."
PY="$(pwd)/.venv/bin/python"
[ -x "$PY" ] || PY=python3
exec "$PY" artifacts/review-2026-11-24/check_chat_id_classification.py "$@"
