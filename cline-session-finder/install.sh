#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="$HOME/.local/bin"
TARGET_BIN="$TARGET_DIR/csf"

mkdir -p "$TARGET_DIR"
cp "$SCRIPT_DIR/csf.py" "$TARGET_BIN"
chmod +x "$TARGET_BIN"

echo "[OK] 已安装 csf 到: $TARGET_BIN"
if [[ ":$PATH:" != *":$TARGET_DIR:"* ]]; then
  echo ""
  echo "[提示] $TARGET_DIR 尚未加入 PATH，请将下面这行加入 ~/.bashrc 或 ~/.zshrc："
  echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
else
  echo "[OK] 可直接运行: csf --help"
fi
