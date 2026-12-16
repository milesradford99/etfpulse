#!/bin/bash
# 在 Finder 里双击即可启动（首次需在“系统设置 › 隐私与安全性”里允许）。
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "没有找到 python3。请在终端运行 xcode-select --install 安装，或从 python.org 安装 Python 3。"
  read -r -p "按回车键退出"
  exit 1
fi
exec python3 -m etfpulse "$@"
