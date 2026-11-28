#!/bin/bash
# assets/icon.svg → Shotbox.icns（项目根）。改了图标就重跑本脚本，再 ../build.sh。
set -e
cd "$(dirname "$0")"
SVG=icon.svg
ISET=Shotbox.iconset
rm -rf "$ISET"; mkdir "$ISET"
r() { rsvg-convert -w "$1" -h "$1" "$SVG" -o "$ISET/$2"; }
r 16   icon_16x16.png
r 32   icon_16x16@2x.png
r 32   icon_32x32.png
r 64   icon_32x32@2x.png
r 128  icon_128x128.png
r 256  icon_128x128@2x.png
r 256  icon_256x256.png
r 512  icon_256x256@2x.png
r 512  icon_512x512.png
r 1024 icon_512x512@2x.png
iconutil -c icns "$ISET" -o ../Shotbox.icns
echo "→ Shotbox.icns ($(du -h ../Shotbox.icns | cut -f1))"
# 菜单栏 template 图标（单色，36px 给视网膜）
rsvg-convert -w 36 -h 36 menubar.svg -o menubar.png
echo "→ menubar.png (36px template)"
