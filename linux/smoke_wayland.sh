#!/usr/bin/env bash
# CI check for Wayland: starts a headless sway desktop (with XWayland), runs Pixbot in it,
# takes screenshots with grim and checks he shows up on a see-through overlay (no black box).
#   Usage: bash linux/smoke_wayland.sh      (needs: sway, grim, xwayland)
set -u
cd "$(dirname "$0")/.."
ROOT="$PWD"
mkdir -p build/smoke
export XDG_RUNTIME_DIR="$(mktemp -d)"
chmod 700 "$XDG_RUNTIME_DIR"
export WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 WLR_RENDERER=pixman WLR_HEADLESS_OUTPUTS=1
CONF="$XDG_RUNTIME_DIR/sway.conf"
cat > "$CONF" <<EOF
output * bg #3CA05A solid_color
output HEADLESS-1 mode 1600x900
xwayland enable
exec bash "$ROOT/linux/smoke_wayland_inner.sh" > "$ROOT/build/smoke/wayland-inner.log" 2>&1
EOF
sway -c "$CONF" > build/smoke/sway.log 2>&1 &
SWAY=$!
for _ in $(seq 1 90); do
  [ -f build/smoke/wayland.done ] && break
  sleep 1
done
kill $SWAY 2>/dev/null
cat build/smoke/wayland-inner.log
if [ ! -f build/smoke/wayland.done ]; then
  echo "::error::Wayland test did not finish"; tail -40 build/smoke/sway.log; exit 1
fi
exit "$(cat build/smoke/wayland.done)"
