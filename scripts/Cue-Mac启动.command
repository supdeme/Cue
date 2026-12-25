#!/usr/bin/env bash
set -euo pipefail

# 双击即可在 macOS 启动 Cue（免 Docker，首次自动建环境并打开浏览器）
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PORT="${CUE_PORT:-8766}"

cd "$PROJECT_DIR"

echo "=========================================="
echo "  Cue 正在启动..."
echo "=========================================="

# 如果已在运行，直接打开浏览器
if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
  echo "Cue 已在后台运行，正在为你打开网页..."
  open "http://127.0.0.1:${PORT}"
  exit 0
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/share/mise/shims:$PATH"

PYTHON_BIN=""
for cand in python3.13 python3.12 python3.11 /opt/homebrew/bin/python3 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      PYTHON_BIN="$cand"
      break
    fi
  fi
done

if [[ -z "$PYTHON_BIN" ]]; then
  echo "本机未找到 Python 3.11+。请先到 https://www.python.org/downloads/ 安装 Python 后再双击本文件。"
  read -r -p "按回车键退出..."
  exit 1
fi

pip_fast_install() {
  local pip_bin="$1"
  shift
  local mirrors=(
    "https://pypi.tuna.tsinghua.edu.cn/simple"
    "https://mirrors.aliyun.com/pypi/simple/"
    "https://pypi.org/simple"
  )
  for mirror in "${mirrors[@]}"; do
    echo "  -> 正在连接软件源 (${mirror})..."
    if "$pip_bin" install --disable-pip-version-check --progress-bar on -i "$mirror" "$@"; then
      return 0
    fi
    echo "  -> 当前镜像响应异常，正在自动切换备用源..."
  done
  return 1
}

VENV_DIR="$PROJECT_DIR/.venv-cue"
if [[ ! -x "$VENV_DIR/bin/cinebridge" ]]; then
  echo "[1/3] 首次启动：正在创建本地独立运行环境..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
  echo "[2/3] 正在高速下载并安装 Cue 运行组件（约 15~30 秒，请保持联网）..."
  if ! pip_fast_install "$VENV_DIR/bin/pip" -e "$PROJECT_DIR"; then
    echo "依赖安装失败，请检查网络连接后重试。"
    read -r -p "按回车键退出..."
    exit 1
  fi
  echo "[3/3] 环境准备完成！"
fi

URL="http://127.0.0.1:${PORT}"
(
  for _ in $(seq 1 60); do
    if curl -fsS "${URL}/healthz" >/dev/null 2>&1; then
      echo "Cue 已就绪，正在自动打开浏览器：${URL}"
      open "$URL"
      exit 0
    fi
    sleep 0.5
  done
) &

echo "正在拉起 Cue 本地服务 (${URL})，服务就绪后将自动弹出网页..."
echo "提示：日常使用保持此窗口最小化即可；关闭此窗口会停止 Cue。"
exec "$VENV_DIR/bin/cinebridge" serve --host 127.0.0.1 --port "$PORT"
