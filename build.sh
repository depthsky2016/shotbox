#!/bin/bash
# 从源码构建 Shotbox.app，产物在 dist/Shotbox.app。
# Build Shotbox.app from source. Output: dist/Shotbox.app
#
# 可用的环境变量：
#   PYTHON                 用哪个 Python 建 venv，默认 python3.14，找不到就用 python3
#   CODESIGN_IDENTITY      签名身份；不设就用 ad-hoc 签名（codesign --sign -）
#   SHOTBOX_BUNDLE_ID      Bundle ID，默认 dev.local.shotbox
#   SHOTBOX_FEED_URL 和 SHOTBOX_SU_PUBLIC_KEY
#                          两个都设了才会写入 Sparkle 自动更新配置；默认不带自动更新
#   SHOTBOX_TELEMETRY_ENDPOINT / SHOTBOX_OPTIN_ENDPOINT
#                          匿名统计的接收地址；默认空，自行构建的包不发送任何统计
#
# 这个脚本不会安装到 /Applications、不会结束任何进程、不会注册开机启动项。
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3.14}"
command -v "$PYTHON" >/dev/null 2>&1 || PYTHON=python3
VENV=".venv"
PY="$VENV/bin/python"

echo "▶ 1/6 建 venv 并安装构建依赖（$("$PYTHON" --version 2>&1)）"
[ -x "$PY" ] || "$PYTHON" -m venv "$VENV"
"$PY" -m pip install --quiet --upgrade pip
"$PY" -m pip install --quiet -r requirements-build.txt

echo "▶ 2/6 编译热键助手 bin/shotbox-hotkey"
swiftc -O hotkey/main.swift -o bin/shotbox-hotkey

echo "▶ 3/6 下载并校验 OCR 模型"
"$PY" ensure_ocr_models.py

echo "▶ 4/6 py2app 打包"
rm -rf build dist
"$PY" setup.py py2app
[ -d dist/Shotbox.app ] || { echo "✗ dist/Shotbox.app 没有生成"; exit 1; }

echo "▶ 5/6 签名"
xattr -cr dist/Shotbox.app
SIGN_ID="${CODESIGN_IDENTITY:--}"
codesign --force --deep --sign "$SIGN_ID" dist/Shotbox.app

echo "▶ 6/6 校验签名"
codesign --verify --deep --strict dist/Shotbox.app
if [ "$SIGN_ID" = "-" ]; then
  echo "  已用 ad-hoc 签名。每次重新构建后，系统权限（屏幕录制等）需要重新授权。"
fi

echo "✓ 完成：dist/Shotbox.app"
