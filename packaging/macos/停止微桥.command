#!/bin/sh
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
if [ -x /Applications/微桥.app/Contents/MacOS/Weiqiao ]; then
    exec /Applications/微桥.app/Contents/MacOS/Weiqiao --stop
fi
if [ -x "$HERE/微桥.app/Contents/MacOS/Weiqiao" ]; then
    exec "$HERE/微桥.app/Contents/MacOS/Weiqiao" --stop
fi
printf '%s\n' '没有找到微桥，请把本文件放在微桥.app旁边再打开。'
exit 1
