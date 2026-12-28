#!/usr/bin/env bash
set -euo pipefail

# 双击即可在 macOS 启动 Cue（免 Docker、免 Xcode、无 Python 自动绿色配齐环境并打开浏览器）
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
export CUE_PORT="${CUE_PORT:-8766}"

cd "$PROJECT_DIR"

echo "=========================================="
echo "  Cue 正在启动..."
echo "=========================================="

if ! bash "$SCRIPT_DIR/install.sh"; then
  echo ""
  echo "启动遇到问题，请检查网络连接后重试。"
  read -r -p "按回车键退出..."
  exit 1
fi
