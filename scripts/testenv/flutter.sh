#!/usr/bin/env bash
# Local Flutter/Android test environment for mobile/ (and translation_mobile/).
#
#   scripts/testenv/flutter.sh setup   # install/verify Flutter, JDK 17, Android SDK + AVD
#   scripts/testenv/flutter.sh test    # analyze, unit tests, debug APK, emulator, integration test, screenshot
#   scripts/testenv/flutter.sh stop    # kill the emulator/adb server this script starts
#
# Everything (SDKs, pub/gradle caches, AVD, results) lives under $RS_TESTENV
# (default ~/rs-testenv), so cleanup is one `rm -rf`. User-space only: no sudo,
# no Docker. The emulator uses KVM and software rendering (swiftshader), so it
# never takes GPU memory. Self-contained env, so it can run from a systemd timer.
set -euo pipefail

RS_TESTENV=${RS_TESTENV:-$HOME/rs-testenv}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SDK=$RS_TESTENV/sdk
RESULTS=${RESULTS:-$RS_TESTENV/results/flutter}

FLUTTER_VERSION=${FLUTTER_VERSION:-3.47.9}
JDK_MAJOR=${JDK_MAJOR:-17}
ANDROID_API=${ANDROID_API:-36}
BUILD_TOOLS=${BUILD_TOOLS:-36.0.0}
SYSIMG=${SYSIMG:-"system-images;android-${ANDROID_API};google_apis;x86_64"}
AVD_NAME=${AVD_NAME:-rs-test}
EMU_PORT=${EMU_PORT:-5580}
SERIAL=emulator-$EMU_PORT
BOOT_TIMEOUT=${BOOT_TIMEOUT:-300}

# Memory of an Android build (#2673). BUILD_HEAP is the heap of the Gradle JVM.
# BUILD_MEM is the limit of the complete build under heavy. Measured on
# 2026-12-30: a clean debug build of mobile/ passes with a 3G heap. The complete
# build then has a peak of 5955 MiB, because the JVM uses about 2.5 GiB outside
# the heap. A smaller heap, a release build and translation_mobile/ are not
# measured. If a build runs out of memory, set both variables to larger values.
BUILD_HEAP=${BUILD_HEAP:-3G}
BUILD_MEM=${BUILD_MEM:-7G}
# heavy is the job queue of our computers. It must be on the PATH or in
# $RS_TESTENV/bin. Without it (CI) the builds run directly. Find it here,
# because this script sets a new PATH below. HEAVY= turns it off.
HEAVY=${HEAVY-$(PATH=$RS_TESTENV/bin:$PATH command -v heavy || true)}
USER_HOME=$HOME

# Tools that ignore ANDROID_USER_HOME (adb keys, AGP analytics) write to
# $HOME/.android: give them a HOME inside RS_TESTENV so nothing lands in ~.
export HOME=$RS_TESTENV/home
mkdir -p "$HOME"
export FLUTTER_ROOT=$SDK/flutter
export JAVA_HOME=$SDK/jdk-$JDK_MAJOR
export ANDROID_HOME=$SDK/android
export ANDROID_SDK_ROOT=$ANDROID_HOME
export ANDROID_USER_HOME=$RS_TESTENV/android-user   # debug.keystore, adb keys
export ANDROID_EMULATOR_HOME=$ANDROID_USER_HOME
export ANDROID_AVD_HOME=$ANDROID_USER_HOME/avd
export ANDROID_ADB_SERVER_PORT=${ANDROID_ADB_SERVER_PORT:-5137}  # own adb server, not the default 5037
export PUB_CACHE=$RS_TESTENV/cache/pub
export GRADLE_USER_HOME=$RS_TESTENV/cache/gradle
# Java takes user.home from passwd, not $HOME; AGP would write ~/.android/analytics.settings.
export JAVA_TOOL_OPTIONS="-Duser.home=$HOME"
export XDG_CONFIG_HOME=$RS_TESTENV/config            # flutter/dart tool settings
export FLUTTER_SUPPRESS_ANALYTICS=true
export DART_SUPPRESS_ANALYTICS=true
export CI=true
# Java Preferences (Android CLI metrics id) under RS_TESTENV instead of ~/.java.
export SDKMANAGER_OPTS="-Djava.util.prefs.userRoot=$RS_TESTENV/config/java-prefs"
export AVDMANAGER_OPTS=$SDKMANAGER_OPTS
export PATH=$FLUTTER_ROOT/bin:$PUB_CACHE/bin:$JAVA_HOME/bin:$ANDROID_HOME/cmdline-tools/latest/bin:$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:/usr/local/bin:/usr/bin:/bin

log() { printf '[flutter.sh %s] %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# ---------------------------------------------------------------- setup

install_flutter() {
  if [[ -x $FLUTTER_ROOT/bin/flutter ]] && grep -q "\"$FLUTTER_VERSION\"" "$FLUTTER_ROOT/bin/cache/flutter.version.json" 2>/dev/null; then
    log "Flutter $FLUTTER_VERSION present"; return
  fi
  log "Installing Flutter $FLUTTER_VERSION"
  local tmp; tmp=$(mktemp -d "$SDK/.dl.XXXX")
  curl -fsSL "https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/flutter_linux_${FLUTTER_VERSION}-stable.tar.xz" -o "$tmp/flutter.tar.xz"
  tar -xJf "$tmp/flutter.tar.xz" -C "$tmp"
  rm -rf "$FLUTTER_ROOT"; mv "$tmp/flutter" "$FLUTTER_ROOT"; rm -rf "$tmp"
}

install_jdk() {
  if [[ -x $JAVA_HOME/bin/java ]]; then log "JDK present: $("$JAVA_HOME/bin/java" -version 2>&1 | head -1)"; return; fi
  log "Installing Temurin JDK $JDK_MAJOR"
  local tmp; tmp=$(mktemp -d "$SDK/.dl.XXXX")
  curl -fsSL "https://api.adoptium.net/v3/binary/latest/${JDK_MAJOR}/ga/linux/x64/jdk/hotspot/normal/eclipse" -o "$tmp/jdk.tar.gz"
  tar -xzf "$tmp/jdk.tar.gz" -C "$tmp"
  rm -rf "$JAVA_HOME"; mv "$tmp"/jdk-* "$JAVA_HOME"; rm -rf "$tmp"
}

install_android() {
  if [[ ! -x $ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager ]]; then
    log "Installing Android cmdline-tools"
    local zip tmp
    zip=$(curl -fsSL https://dl.google.com/android/repository/repository2-3.xml \
      | grep -o 'commandlinetools-linux-[0-9]*_latest.zip' | sort -t- -k3 -n | tail -1)
    [[ -n $zip ]] || die "could not find cmdline-tools download"
    tmp=$(mktemp -d "$SDK/.dl.XXXX")
    curl -fsSL "https://dl.google.com/android/repository/$zip" -o "$tmp/clt.zip"
    unzip -q "$tmp/clt.zip" -d "$tmp"
    mkdir -p "$ANDROID_HOME/cmdline-tools"; rm -rf "$ANDROID_HOME/cmdline-tools/latest"
    mv "$tmp/cmdline-tools" "$ANDROID_HOME/cmdline-tools/latest"; rm -rf "$tmp"
  fi
  log "Accepting Android SDK licenses"
  { yes 2>/dev/null || true; } | sdkmanager --licenses >/dev/null 2>&1 || true
  local pkgs=(platform-tools emulator "platforms;android-${ANDROID_API}" "build-tools;${BUILD_TOOLS}" "$SYSIMG")
  local missing=() p
  for p in "${pkgs[@]}"; do [[ -d $ANDROID_HOME/${p//;//} ]] || missing+=("$p"); done
  if ((${#missing[@]})); then
    log "sdkmanager install: ${missing[*]}"
    { yes 2>/dev/null || true; } | sdkmanager --install "${missing[@]}" >/dev/null
  else
    log "Android packages present"
  fi
}

create_avd() {
  mkdir -p "$ANDROID_AVD_HOME"
  if [[ -f $ANDROID_AVD_HOME/$AVD_NAME.ini ]]; then log "AVD $AVD_NAME present"; return; fi
  log "Creating AVD $AVD_NAME ($SYSIMG)"
  echo no | avdmanager create avd -n "$AVD_NAME" -k "$SYSIMG" -d pixel_6 --force >/dev/null
  # Headless-friendly hardware: software GPU, 4 GB RAM, 4 cores, no audio.
  cat >>"$ANDROID_AVD_HOME/$AVD_NAME.avd/config.ini" <<EOF
hw.ramSize=4096
hw.cpu.ncore=4
hw.gpu.enabled=yes
hw.gpu.mode=swiftshader_indirect
hw.audioInput=no
hw.audioOutput=no
hw.keyboard=yes
disk.dataPartition.size=6G
EOF
}

configure_gradle() {
  mkdir -p "$GRADLE_USER_HOME"
  # No long-lived Gradle/Kotlin daemons left behind after a run.
  cat >"$GRADLE_USER_HOME/gradle.properties" <<EOF
org.gradle.daemon=false
kotlin.compiler.execution.strategy=in-process
# Overrides the gradle.properties of mobile/ (4G) and translation_mobile/ (8G).
# See BUILD_HEAP in flutter.sh. No heap dumps into the repo.
org.gradle.jvmargs=-Xmx$BUILD_HEAP -XX:MaxMetaspaceSize=2G
EOF
}

configure_tools() {
  mkdir -p "$PUB_CACHE" "$XDG_CONFIG_HOME" "$ANDROID_USER_HOME"
  configure_gradle
  flutter --disable-analytics >/dev/null 2>&1 || true
  flutter config --no-analytics --android-sdk "$ANDROID_HOME" --jdk-dir "$JAVA_HOME" \
    --no-enable-web --no-enable-linux-desktop --no-enable-ios --no-enable-macos-desktop >/dev/null
  flutter precache --android >/dev/null
}

cmd_setup() {
  mkdir -p "$SDK" "$RESULTS"
  # Serialize concurrent setups (e.g. scripts/testenv/setup.sh calling us while
  # a manual setup runs); each step skips work whose target already exists.
  exec 9>"$SDK/.lock"
  flock -w 3600 9 || die "timed out waiting for $SDK/.lock"
  [[ -r /dev/kvm && -w /dev/kvm ]] || die "/dev/kvm not accessible (emulator needs KVM)"
  install_jdk
  install_flutter
  install_android
  configure_tools
  create_avd
  log "versions:"
  flutter --version 2>&1 | sed 's/^/  /' >&2
  java -version 2>&1 | head -1 | sed 's/^/  /' >&2
  emulator -version 2>/dev/null | head -1 | sed 's/^/  /' >&2
  log "setup OK ($(du -sh "$SDK" | cut -f1) under $SDK)"
}

# ---------------------------------------------------------------- emulator

EMU_PID_FILE=$RS_TESTENV/run/flutter-emulator.pid

emu_start() {
  mkdir -p "$(dirname "$EMU_PID_FILE")"
  adb start-server >/dev/null
  if adb -s "$SERIAL" get-state >/dev/null 2>&1; then log "emulator $SERIAL already running"; return; fi
  log "Booting $AVD_NAME on $SERIAL (KVM, swiftshader, headless)"
  # setsid: own process group, so a stop kills qemu and its helpers together.
  setsid emulator -avd "$AVD_NAME" -port "$EMU_PORT" -no-window -no-audio -no-boot-anim \
    -gpu swiftshader_indirect -accel on -no-snapshot -no-metrics \
    >"$RESULTS/emulator.log" 2>&1 </dev/null &
  echo $! >"$EMU_PID_FILE"
  local t0=$SECONDS
  until [[ $(adb -s "$SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r') == 1 ]]; do
    kill -0 "$(cat "$EMU_PID_FILE")" 2>/dev/null || { tail -20 "$RESULTS/emulator.log" >&2; die "emulator exited"; }
    ((SECONDS - t0 < BOOT_TIMEOUT)) || die "emulator did not boot in ${BOOT_TIMEOUT}s"
    sleep 3
  done
  # Quieter, faster UI for tests; keep the screen on.
  adb -s "$SERIAL" shell 'settings put global window_animation_scale 0; settings put global transition_animation_scale 0; settings put global animator_duration_scale 0; svc power stayon true; input keyevent 82' >/dev/null 2>&1 || true
  log "emulator booted in $((SECONDS - t0))s"
}

cmd_stop() {
  if adb -s "$SERIAL" get-state >/dev/null 2>&1; then adb -s "$SERIAL" emu kill >/dev/null 2>&1 || true; fi
  if [[ -f $EMU_PID_FILE ]]; then
    local pid; pid=$(cat "$EMU_PID_FILE")
    for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    if kill -0 "$pid" 2>/dev/null; then kill -TERM -- "-$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true; sleep 3; kill -KILL -- "-$pid" 2>/dev/null || true; fi
    rm -f "$EMU_PID_FILE"
  fi
  adb kill-server >/dev/null 2>&1 || true
}

# ---------------------------------------------------------------- test

declare -a SUMMARY=()
FAILED=0

# step <name> <logfile> <cmd...>: run, time, record PASS/FAIL (never aborts the run).
step() {
  local name=$1 logf=$2; shift 2
  local t0=$SECONDS rc=0
  log "== $name"
  "$@" >"$logf" 2>&1 || rc=$?
  local dt=$((SECONDS - t0)) res=PASS
  ((rc == 0)) || { res="FAIL(rc=$rc)"; FAILED=1; tail -25 "$logf" | sed 's/^/    /' >&2; }
  SUMMARY+=("$(printf '%-34s %-12s %4ss  %s' "$name" "$res" "$dt" "${logf#"$RESULTS"/}")")
  log "   $res in ${dt}s"
  return $rc
}

# flutter test with a JSON file reporter, converted to JUnit XML; adds pass/fail counts.
flutter_test() {
  local name=$1 dir=$2; shift 2
  local json=$RESULTS/$name.json
  (cd "$dir" && flutter test --reporter expanded --file-reporter "json:$json" "$@")
}

junit_and_counts() {
  local name=$1 json=$RESULTS/$1.json
  [[ -s $json ]] || return 0
  tojunit --input "$json" --output "$RESULTS/$name.junit.xml" >/dev/null 2>&1 || true
  python3 - "$json" <<'PY'
import json, sys
tests, done = {}, {}
for line in open(sys.argv[1]):
    try: e = json.loads(line)
    except ValueError: continue
    if e.get("type") == "testStart":
        tests[e["test"]["id"]] = e["test"]["name"]
    elif e.get("type") == "testDone" and not e.get("hidden"):
        done[e["testID"]] = "skipped" if e.get("skipped") else e["result"]
ok = sum(1 for r in done.values() if r == "success")
sk = sum(1 for r in done.values() if r == "skipped")
bad = [tests.get(i, i) for i, r in done.items() if r not in ("success", "skipped")]
print(f"    tests: {ok} passed, {len(bad)} failed, {sk} skipped")
for n in bad: print(f"    FAILED: {n}")
PY
}

pub_get() { (cd "$1" && flutter pub get); }
analyze() { (cd "$1" && flutter analyze --no-fatal-infos); }

# heavy_gradle <name> <cmd...>: run a command that starts Gradle. With heavy it
# waits for the gradle slot and for free memory, and it runs with a memory
# limit. heavy also stops processes that the build leaves. heavy adds its Gradle
# flags to gradlew only, not to flutter: configure_gradle sets them for us.
# heavy gets the real HOME. In a heavy job (HEAVY_UNIT) we do not ask again.
heavy_gradle() {
  local name=$1; shift
  if [[ -z $HEAVY || -n ${HEAVY_UNIT:-} ]]; then "$@"; return; fi
  # heavy also limits the disk use: tell it which type of disk we use.
  local disk=nvme
  [[ $(lsblk -dno ROTA "$(findmnt -no SOURCE -T "$(readlink -f "$RS_TESTENV")")" 2>/dev/null) == *1* ]] && disk=hdd
  HOME=$USER_HOME "$HEAVY" --class gradle --disk "$disk" --mem "$BUILD_MEM" --name "rs-testenv: $name" -- \
    env HOME="$HOME" "$@"
}

build_apk() { (cd "$1" && heavy_gradle "${1##*/} build apk" flutter build apk --debug "${@:2}"); }

ensure_mobile_config() {
  # The Android build applies the google-services plugin, which needs
  # mobile/android/app/google-services.json (gitignored; not secret). If the
  # checkout lacks it, write a clearly fake placeholder: main.dart tolerates
  # Firebase init failure (only support sign-in needs it; meetings don't).
  local f=$REPO/mobile/android/app/google-services.json
  [[ -f $f ]] && return 0
  log "google-services.json missing: writing a placeholder (Firebase sign-in will not work)"
  cat >"$f" <<'EOF'
{
  "project_info": {"project_number": "000000000000", "project_id": "rs-testenv-placeholder", "storage_bucket": "rs-testenv-placeholder.appspot.com"},
  "client": [{
    "client_info": {"mobilesdk_app_id": "1:000000000000:android:0000000000000000", "android_client_info": {"package_name": "net.lgitech.remotesupport"}},
    "oauth_client": [],
    "api_key": [{"current_key": "placeholder-not-a-key"}],
    "services": {"appinvite_service": {"other_platform_oauth_client": []}}
  }],
  "configuration_version": "1"
}
EOF
  echo "placeholder google-services.json written by flutter.sh" >"$RESULTS/PLACEHOLDER_FIREBASE_CONFIG"
}

screenshot_app() {
  local apk=$REPO/mobile/build/app/outputs/flutter-apk/app-debug.apk
  adb -s "$SERIAL" install -r -g "$apk"     # -g grants runtime permissions (no dialogs)
  adb -s "$SERIAL" shell am force-stop net.lgitech.remotesupport || true
  adb -s "$SERIAL" logcat -c || true
  adb -s "$SERIAL" shell monkey -p net.lgitech.remotesupport -c android.intent.category.LAUNCHER 1
  local t0=$SECONDS
  # Debug builds run JIT on a software-rendered emulator: give the first frame time.
  until adb -s "$SERIAL" logcat -d -s flutter:I 2>/dev/null | grep -q 'Dart VM service\|Observatory' ; do
    ((SECONDS - t0 < 90)) || break; sleep 2
  done
  sleep "${SCREENSHOT_DELAY:-15}"
  adb -s "$SERIAL" shell pidof net.lgitech.remotesupport >/dev/null || { adb -s "$SERIAL" logcat -d >"$RESULTS/logcat-launch.txt"; echo "app not running"; return 1; }
  adb -s "$SERIAL" exec-out screencap -p >"$RESULTS/mobile_first_screen.png"
  adb -s "$SERIAL" logcat -d >"$RESULTS/logcat-launch.txt" || true
  [[ -s $RESULTS/mobile_first_screen.png ]] && file "$RESULTS/mobile_first_screen.png" 2>/dev/null || true
}

integration_test() {
  grep -q '^  integration_test:' "$REPO/mobile/pubspec.yaml" \
    || { echo "mobile/pubspec.yaml lacks the integration_test dev_dependency"; return 1; }
  (cd "$REPO/mobile" && heavy_gradle "mobile integration_test" flutter test integration_test -d "$SERIAL" \
     --reporter expanded --file-reporter "json:$RESULTS/mobile_integration.json")
}

cmd_test() {
  [[ -x $FLUTTER_ROOT/bin/flutter && -x $ANDROID_HOME/emulator/emulator && -x $JAVA_HOME/bin/java ]] \
    || die "SDKs missing: run '$0 setup' first"
  mkdir -p "$RS_TESTENV/run"
  exec 8>"$RS_TESTENV/run/flutter-test.lock"
  flock -n 8 || die "another flutter.sh test is running"
  exec 9>"$SDK/.lock"
  flock -s -w 3600 9 || die "timed out waiting for a running setup ($SDK/.lock)"
  [[ -f $ANDROID_AVD_HOME/$AVD_NAME.ini ]] || die "AVD $AVD_NAME missing: run '$0 setup'"
  rm -rf "$RESULTS"; mkdir -p "$RESULTS"
  trap cmd_stop EXIT
  local t_all=$SECONDS
  command -v tojunit >/dev/null || dart pub global activate junitreport >/dev/null 2>&1 || true
  ensure_mobile_config
  configure_gradle

  local app
  for app in mobile translation_mobile; do
    [[ -f $REPO/$app/pubspec.yaml ]] || continue
    step "$app: pub get"       "$RESULTS/${app}_pub_get.log" pub_get "$REPO/$app" || continue
    step "$app: analyze"       "$RESULTS/${app}_analyze.log" analyze "$REPO/$app" || true
    step "$app: unit tests"    "$RESULTS/${app}_unit.log"    flutter_test "${app}_unit" "$REPO/$app" || true
    SUMMARY+=("$(junit_and_counts "${app}_unit")")
    step "$app: build apk --debug" "$RESULTS/${app}_build_apk.log" build_apk "$REPO/$app" || true
  done

  if step "emulator boot" "$RESULTS/emulator_boot.log" emu_start; then
    if [[ -f $REPO/mobile/build/app/outputs/flutter-apk/app-debug.apk ]]; then
      step "mobile: install+launch+screenshot" "$RESULTS/mobile_launch.log" screenshot_app || true
    fi
    if [[ -d $REPO/mobile/integration_test ]]; then
      step "mobile: integration_test (emulator)" "$RESULTS/mobile_integration.log" integration_test || true
      SUMMARY+=("$(junit_and_counts mobile_integration)")
    fi
  fi
  cmd_stop; trap - EXIT

  {
    echo "flutter.sh test  $(date -Is)  host=$(hostname)  repo=$REPO@$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null)$(git -C "$REPO" diff --quiet 2>/dev/null || echo '+dirty')"
    echo "$(flutter --version 2>/dev/null | head -1) | $(java -version 2>&1 | head -1) | AVD $AVD_NAME: $SYSIMG"
    printf '%s\n' "${SUMMARY[@]}"
    [[ -f $RESULTS/mobile_first_screen.png ]] && echo "screenshot: $RESULTS/mobile_first_screen.png"
    echo "total: $((SECONDS - t_all))s  result: $([[ $FAILED == 0 ]] && echo PASS || echo FAIL)"
  } >"$RESULTS/summary.txt"
  cat "$RESULTS/summary.txt"
  return $FAILED
}

case ${1:-} in
  setup) cmd_setup ;;
  test)  cmd_test ;;
  stop)  cmd_stop ;;
  *) echo "usage: $0 {setup|test|stop}" >&2; exit 2 ;;
esac
