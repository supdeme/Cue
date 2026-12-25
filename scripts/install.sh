#!/usr/bin/env bash
set -euo pipefail
# Cue 一键启动脚本：有 Docker 用 Docker，没有 Docker 自动走本机 Python（免装 Docker Desktop）

PORT="${CUE_PORT:-${CINEBRIDGE_PORT:-8766}}"

if [[ -f ./compose.yaml && -f ./pyproject.toml ]] && grep -q 'name = "cinebridge"' ./pyproject.toml; then
  install_dir="$PWD"
else
  CUE_REPO="${CUE_REPO:-Mukicheung/Cue}"
  [[ "$CUE_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { echo '无效仓库名称' >&2; exit 1; }
  install_dir="${CUE_INSTALL_DIR:-$HOME/cue}"
  if [[ ! -d "$install_dir" ]]; then
    command -v git >/dev/null || { echo '请先安装 Git。' >&2; exit 1; }
    echo "正在拉取 Cue 仓库..."
    git clone --depth 1 "https://github.com/$CUE_REPO.git" "$install_dir"
  fi
fi

cd "$install_dir"
url="http://127.0.0.1:${PORT}"

wait_and_open_browser() {
  local target_url="$1"
  for _ in $(seq 1 60); do
    if curl -fsS "${target_url}/healthz" >/dev/null 2>&1; then
      echo "Cue 服务已就绪：${target_url}"
      if command -v open >/dev/null 2>&1; then
        open "$target_url" >/dev/null 2>&1 || true
      fi
      return 0
    fi
    sleep 0.5
  done
  return 1
}

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  echo "检测到 Docker，正在构建并启动 Cue 容器..."
  CUE_PORT="$PORT" docker compose up -d --build --wait --wait-timeout 180
  wait_and_open_browser "$url" || true
  printf '\nCue 已启动：%s\n局域网访问：http://<本机局域网IP>:%s\n' "$url" "$PORT"
  exit 0
fi

echo "未检测到运行中的 Docker，改用本机 Python 免 Docker 启动 Cue..."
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
  echo "需要 Python 3.11 或更高版本，请先安装 Python 3（或启动 Docker）后重试。" >&2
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

VENV_DIR="$install_dir/.venv-cue"
if [[ ! -x "$VENV_DIR/bin/cinebridge" ]]; then
  echo "[1/3] 首次运行：正在创建本地独立运行环境..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
  echo "[2/3] 正在通过高速镜像安装依赖组件（约 15~30 秒）..."
  pip_fast_install "$VENV_DIR/bin/pip" -e "$install_dir"
  echo "[3/3] 依赖安装完成！"
fi

printf '\n正在启动 Cue 服务：%s（就绪后将自动打开浏览器）\n关闭此窗口将停止服务。\n\n' "$url"
(wait_and_open_browser "$url" || true) &
exec "$VENV_DIR/bin/cinebridge" serve --host 0.0.0.0 --port "$PORT"
