#!/usr/bin/env bash
# Android emulator on gx10 (aarch64) for phone tests: redroid (Android in Docker).
#
#   scripts/gx10-android/emu.sh start              # start redroid, wait for boot
#   scripts/gx10-android/emu.sh stop               # stop and remove the container (data stays)
#   scripts/gx10-android/emu.sh status             # container, binder, adb state
#   scripts/gx10-android/emu.sh install <apk>      # adb install -r -g
#   scripts/gx10-android/emu.sh launch [package]   # start the app (default net.lgitech.remotesupport)
#   scripts/gx10-android/emu.sh screenshot <file>  # PNG of the screen
#   scripts/gx10-android/emu.sh adb <args...>      # any adb command against the emulator
#
# Google's emulator has no linux-aarch64 host build, so gx10 uses redroid with
# its native arm64 image. Needs the binder kernel module once:
#   sudo bash scripts/gx10-android/setup-binder.sh
# No other sudo. adb comes from the Ubuntu arm64 packages, unpacked into
# $GX10_ANDROID (no apt install). All data lives under $GX10_ANDROID on the SSD.
set -euo pipefail

GX10_ANDROID=${GX10_ANDROID:-$HOME/gx10-android}
IMAGE=${REDROID_IMAGE:-redroid/redroid:14.0.0_64only-latest}
NAME=${REDROID_NAME:-rs-redroid}
ADB_PORT=${REDROID_ADB_PORT:-5655}                     # host port, 127.0.0.1 only
export ANDROID_ADB_SERVER_PORT=${ANDROID_ADB_SERVER_PORT:-5138}  # own adb server, not 5037
SERIAL=127.0.0.1:$ADB_PORT
DATA=$GX10_ANDROID/data
TOOLS=$GX10_ANDROID/tools
ADB_ROOT=$TOOLS/adb-root
ADB_BIN=$ADB_ROOT/usr/lib/android-sdk/platform-tools/adb
BOOT_TIMEOUT=${BOOT_TIMEOUT:-240}
WIDTH=${REDROID_WIDTH:-1080}
HEIGHT=${REDROID_HEIGHT:-2340}
DPI=${REDROID_DPI:-440}

log() { printf '[emu.sh %s] %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# adb keys go to $HOME/.android: keep them under GX10_ANDROID, not in ~.
adb() {
  HOME=$GX10_ANDROID/home LD_LIBRARY_PATH=$ADB_ROOT/usr/lib/aarch64-linux-gnu/android "$ADB_BIN" "$@"
}

ensure_adb() {
  [[ -x $ADB_BIN ]] && return
  log "unpacking adb (Ubuntu arm64 packages) into $ADB_ROOT"
  mkdir -p "$TOOLS/debs" "$ADB_ROOT" "$GX10_ANDROID/home"
  (cd "$TOOLS/debs" && apt-get download adb android-libbase android-libboringssl \
     android-libcutils android-liblog android-libziparchive >/dev/null)
  for d in "$TOOLS"/debs/*.deb; do dpkg -x "$d" "$ADB_ROOT"; done
  [[ -x $ADB_BIN ]] || die "adb not found after unpack"
}

# The host needs only the binder_linux module. On kernel 6.17 it makes no
# /dev/binder; it registers binderfs, and redroid (--privileged) mounts its own
# binderfs inside the container. So the host /dev/binderfs mount is not needed.
binder_ok() { [[ -e /dev/binder ]] || grep -qw binder /proc/filesystems; }

running() { [[ $(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null) == true ]]; }

connect() {
  adb start-server >/dev/null 2>&1
  adb connect "$SERIAL" >/dev/null 2>&1 || true
}

booted() { [[ $(adb -s "$SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r') == 1 ]]; }

cmd_start() {
  ensure_adb
  binder_ok || die "binder driver missing. Run once: sudo bash $(dirname "$0")/setup-binder.sh"
  mkdir -p "$DATA" "$GX10_ANDROID/home"
  if running; then
    log "container $NAME already running"
  else
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    local labels=()
    [[ -n ${HEAVY_UNIT:-} ]] && labels=(--label "heavy.unit=$HEAVY_UNIT")
    log "starting $IMAGE as $NAME (adb on $SERIAL)"
    # --privileged: redroid mounts its own binderfs and other filesystems.
    docker run -d --privileged --name "$NAME" --memory 8g "${labels[@]}" \
      -v "$DATA:/data" -p "127.0.0.1:$ADB_PORT:5555" \
      "$IMAGE" \
      androidboot.redroid_width="$WIDTH" androidboot.redroid_height="$HEIGHT" \
      androidboot.redroid_dpi="$DPI" androidboot.redroid_gpu_mode=guest >/dev/null
  fi
  log "waiting for boot (max ${BOOT_TIMEOUT}s)"
  local t=0
  until { connect; booted; }; do
    running || { docker logs --tail 50 "$NAME" >&2 || true; die "container exited"; }
    (( t += 3 )); (( t < BOOT_TIMEOUT )) || die "boot timeout; see: docker logs $NAME"
    sleep 3
  done
  adb -s "$SERIAL" shell 'settings put global window_animation_scale 0; settings put global transition_animation_scale 0; settings put global animator_duration_scale 0; svc power stayon true; input keyevent 82' >/dev/null 2>&1 || true
  log "booted: Android $(adb -s "$SERIAL" shell getprop ro.build.version.release | tr -d '\r'), serial $SERIAL"
}

cmd_stop() {
  if [[ -x $ADB_BIN ]]; then
    adb disconnect "$SERIAL" >/dev/null 2>&1 || true
    adb kill-server >/dev/null 2>&1 || true
  fi
  if docker rm -f "$NAME" >/dev/null 2>&1; then log "stopped $NAME (data kept in $DATA)"; else log "$NAME not running"; fi
}

cmd_status() {
  echo "image:     $IMAGE"
  local state; state=$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null) || true
  echo "container: ${state:-absent}"
  if binder_ok; then echo "binder:    ok"; else echo "binder:    MISSING (run setup-binder.sh with sudo)"; fi
  echo "data:      $DATA"
  if [[ -x $ADB_BIN ]]; then
    echo "adb:       $ADB_BIN (server port $ANDROID_ADB_SERVER_PORT)"
    if running; then
      connect
      if booted; then echo "android:   booted ($SERIAL)"; else echo "android:   not booted"; fi
    fi
  else
    echo "adb:       not unpacked yet (start does it)"
  fi
}

need_booted() { ensure_adb; running || die "$NAME not running: run '$0 start'"; connect; booted || die "android not booted"; }

cmd_install() {
  local apk=${1:?usage: $0 install <apk>}
  [[ -f $apk ]] || die "no such file: $apk"
  need_booted
  adb -s "$SERIAL" install -r -g "$apk"   # -g grants runtime permissions (no dialogs)
}

# monkey does not work on redroid (exit -5), so resolve the launcher activity.
cmd_launch() {
  local pkg=${1:-net.lgitech.remotesupport} act
  need_booted
  act=$(adb -s "$SERIAL" shell cmd package resolve-activity --brief "$pkg" | tr -d '\r' | tail -1)
  [[ $act == */* ]] || die "no launcher activity for $pkg (installed?)"
  adb -s "$SERIAL" shell am start -W -n "$act" >/dev/null
  log "launched $act"
}

cmd_screenshot() {
  local out=${1:?usage: $0 screenshot <file.png>}
  need_booted
  adb -s "$SERIAL" exec-out screencap -p >"$out"
  log "saved $out ($(stat -c %s "$out") bytes)"
}

case ${1:-} in
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  install) shift; cmd_install "$@" ;;
  launch) shift; cmd_launch "$@" ;;
  screenshot) shift; cmd_screenshot "$@" ;;
  adb) shift; ensure_adb; connect; adb -s "$SERIAL" "$@" ;;
  *) sed -n '2,16p' "$0"; exit 2 ;;
esac
