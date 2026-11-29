#!/usr/bin/env bash
# Runs inside the headless sway session started by smoke_wayland.sh.
set -u
cd "$(dirname "$0")/.."
export APPIMAGE_EXTRACT_AND_RUN=1
export HOME="$(mktemp -d)"
echo "WAYLAND_DISPLAY=$WAYLAND_DISPLAY DISPLAY=${DISPLAY:-} SWAYSOCK=${SWAYSOCK:-}"
"$PWD/dist/Pixbot-Linux.AppImage" --pet > build/smoke/wayland-pet.log 2>&1 &
PET=$!
sleep 25
grim build/smoke/wayland-1.png
sleep 4
grim build/smoke/wayland-2.png
kill $PET 2>/dev/null; sleep 1; pkill -f Pixbot 2>/dev/null
python3 linux/smoke_wayland_check.py build/smoke/wayland-1.png build/smoke/wayland-2.png \
  build/smoke/wayland-pet.log
echo $? > build/smoke/wayland.done
