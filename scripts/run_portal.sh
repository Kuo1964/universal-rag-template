#!/usr/bin/env bash
# 啟動 FlashSystem 專家系統 Web Portal（預設只綁 127.0.0.1）
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"
export PYTHONPATH="${PROJECT_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
exec "${PROJECT_ROOT}/.venv/bin/python" "${PROJECT_ROOT}/web_app.py"
