#!/bin/bash
# Shotbox 一键安装脚本
# 用法：curl -fsSL https://dl-box.gatheon.com/install.sh | bash
#
# 做的事：读 appcast.xml 拿最新版 DMG → 下载 → 挂载 → 装到 /Applications → 去隔离属性 → 启动
# 全程中文提示，不依赖 Homebrew；已装最新版时直接启动，不重复下载。
set -euo pipefail

APP_DISPLAY="Shotbox"
APP_BUNDLE="Shotbox.app"
APPCAST_URL="https://dl-box.gatheon.com/appcast.xml"
MIN_OS="13.0"
HOMEPAGE="https://box.gatheon.com"

BLUE='\033[0;34m'; GREEN='\033[0;32m'; RED='\033[0;31m'; NC='\033[0m'

echo -e "${BLUE}▶ ${APP_DISPLAY} 安装程序${NC}"

OS_VER="$(sw_vers -productVersion)"
if [ "$(printf '%s\n%s\n' "$MIN_OS" "$OS_VER" | sort -V | head -n1)" != "$MIN_OS" ]; then
  echo -e "${RED}✗ 需要 macOS ${MIN_OS} 及以上，当前系统 ${OS_VER}，请先升级系统${NC}"
  exit 1
fi

WORKDIR="$(mktemp -d)"
MOUNT_POINT=""
cleanup() {
  [ -n "$MOUNT_POINT" ] && hdiutil detach "$MOUNT_POINT" -quiet >/dev/null 2>&1 || true
  rm -rf "$WORKDIR"
}
trap cleanup EXIT

echo -e "${BLUE}▶ 1/5 获取最新版本信息…${NC}"
APPCAST="$(curl -fsSL "$APPCAST_URL")"
DMG_URL="$(echo "$APPCAST" | grep -o 'url="[^"]*\.dmg[^"]*"' | head -1 | sed -E 's/^url="(.*)"$/\1/')"
VERSION="$(echo "$APPCAST" | grep -o '<sparkle:shortVersionString>[^<]*' | head -1 | sed 's/<sparkle:shortVersionString>//')"

if [ -z "$DMG_URL" ]; then
  echo -e "${RED}✗ 未能获取下载地址，请手动访问 ${HOMEPAGE} 下载${NC}"
  exit 1
fi
echo -e "${GREEN}  ✓ 最新版本 v${VERSION}${NC}"

if [ -n "$VERSION" ] && [ -d "/Applications/${APP_BUNDLE}" ]; then
  CURRENT_VERSION="$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "/Applications/${APP_BUNDLE}/Contents/Info.plist" 2>/dev/null || echo "")"
  if [ "$CURRENT_VERSION" = "$VERSION" ]; then
    echo -e "${GREEN}  ✓ 已是最新版 v${VERSION}，直接启动${NC}"
    open "/Applications/${APP_BUNDLE}"
    exit 0
  fi
fi

DMG_PATH="${WORKDIR}/pkg.dmg"
echo -e "${BLUE}▶ 2/5 下载安装包…${NC}"
curl -fL --progress-bar "$DMG_URL" -o "$DMG_PATH"

echo -e "${BLUE}▶ 3/5 挂载安装包…${NC}"
PLIST_FILE="${WORKDIR}/attach.plist"
hdiutil attach -plist -nobrowse -noautoopen "$DMG_PATH" > "$PLIST_FILE"
MOUNT_POINT="$(/usr/libexec/PlistBuddy -c "Print :system-entities" "$PLIST_FILE" 2>/dev/null | awk -F'= ' '/mount-point/ {print $2}' | tail -1)"

if [ -z "$MOUNT_POINT" ] || [ ! -d "${MOUNT_POINT}/${APP_BUNDLE}" ]; then
  echo -e "${RED}✗ 安装包里没找到 ${APP_BUNDLE}${NC}"
  exit 1
fi

echo -e "${BLUE}▶ 4/5 安装到 /Applications…${NC}"
pkill -f "/Applications/${APP_BUNDLE}" 2>/dev/null || true
sleep 1
rm -rf "/Applications/${APP_BUNDLE}"
cp -R "${MOUNT_POINT}/${APP_BUNDLE}" /Applications/
xattr -dr com.apple.quarantine "/Applications/${APP_BUNDLE}" 2>/dev/null || true

hdiutil detach "$MOUNT_POINT" -quiet >/dev/null 2>&1 || true
MOUNT_POINT=""

echo -e "${BLUE}▶ 5/5 启动…${NC}"
open "/Applications/${APP_BUNDLE}"

echo ""
echo -e "${GREEN}✅ ${APP_DISPLAY} v${VERSION} 已装好${NC}"
echo -e "${BLUE}下一步：${NC}"
echo "  系统设置 → 隐私与安全性 → 屏幕录制 / 辅助功能 → 勾选 ${APP_DISPLAY}"
