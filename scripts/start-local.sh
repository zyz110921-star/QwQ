#!/usr/bin/env bash
# Safe local deployment (loopback only, login required, isolated data directory).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${QWQ_PORT:-8765}"
OFFLINE=0
INSTALL_ONLY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --offline) OFFLINE=1; shift ;;
    --install-only) INSTALL_ONLY=1; shift ;;
    --port) PORT="${2:?--port requires a value}"; shift 2 ;;
    *) echo "未知参数：$1（支持 --offline、--install-only、--port N）" >&2; exit 2 ;;
  esac
done

PY=""
if [[ -n "${PYTHON_BIN:-}" ]]; then
  PY="$PYTHON_BIN"
elif command -v python3.13 >/dev/null 2>&1; then PY="$(command -v python3.13)"
elif command -v python3.12 >/dev/null 2>&1; then PY="$(command -v python3.12)"
elif [[ -x /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 ]]; then
  PY=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13
else
  PY="$(command -v python3 || true)"
fi
if [[ -z "$PY" ]] || ! "$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
  echo "需要 Python 3.12+。可通过 PYTHON_BIN=/path/to/python3 指定解释器。" >&2
  exit 1
fi

VENV="$ROOT/.venv"
if [[ ! -x "$VENV/bin/python" ]]; then
  echo "创建本地虚拟环境：$VENV"
  "$PY" -m venv "$VENV"
fi
VP="$VENV/bin/python"
if ! "$VP" -c 'import cryptography' >/dev/null 2>&1; then
  if [[ "$OFFLINE" == "1" ]]; then
    if [[ ! -d "$ROOT/wheels" ]]; then
      echo "离线安装失败：缺少 wheels/ 依赖目录。请使用附带 wheels 的离线包，或在有网机器执行 python scripts/build_packages.py --offline-wheels。" >&2
      exit 1
    fi
    PIP_NO_INDEX=1 "$VP" -m pip install --no-index --find-links "$ROOT/wheels" -r "$ROOT/requirements.txt"
  else
    "$VP" -m pip install -r "$ROOT/requirements.txt"
  fi
fi

if [[ "$INSTALL_ONLY" == "1" ]]; then
  echo "依赖准备完成（未启动服务）。"
  exit 0
fi

export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1
export QWQ_DATA_DIR="${QWQ_DATA_DIR:-$ROOT/data}"
export QWQ_AUTH_DISABLED=0
export QWQ_MCP_ALLOW_MEMBERS=0
export QWQ_EXPORT_LOCAL_CORS=0
mkdir -p "$QWQ_DATA_DIR"
chmod 700 "$QWQ_DATA_DIR" 2>/dev/null || true

echo "启动本地 QwQ：http://127.0.0.1:${PORT}（多用户登录模式；未配置 API Key 时使用离线演示）"
echo "数据目录：$QWQ_DATA_DIR"
exec "$VP" "$ROOT/src/web/server.py" --host 127.0.0.1 --port "$PORT"
