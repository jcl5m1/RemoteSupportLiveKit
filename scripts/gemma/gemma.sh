#!/usr/bin/env bash
# Gemma server for the production agent, on gx10 (#2634). Guide: docs/14-gemma.md
#
#   gemma.sh setup     venv, model weights and API key (no GPU use)
#   gemma.sh install   write the systemd user units (does not start them)
#   gemma.sh start | stop | status
#   gemma.sh run       the server in the foreground (the unit calls this)
#   gemma.sh health    one answer from the model; exit code 0 = good
#
# The server listens on 127.0.0.1 only and needs an API key. The production VM
# reaches it through the SSH tunnel of tunnel.sh.
set -euo pipefail

HOME_DIR=${GEMMA_HOME:-$HOME/rs-gemma}
PORT=${GEMMA_PORT:-8420}
# Google Gemma 4 26B A4B (3.8B active), quantized by NVIDIA. Apache 2.0.
MODEL=${GEMMA_MODEL:-nvidia/Gemma-4-26B-A4B-NVFP4}
REVISION=${GEMMA_REVISION:-a19cfe00be84}
VLLM_VERSION=${GEMMA_VLLM_VERSION:-0.34.0}
KV_CACHE=${GEMMA_KV_CACHE:-3G}
FRACTION=${GEMMA_GPU_FRACTION:-0.25}        # vLLM checks at the start that this much is free
MEM=${GEMMA_MEM:-28G}                      # memory limit for heavy
CONTEXT=${GEMMA_CONTEXT:-16384}
KEY_FILE=$HOME_DIR/api-key.env             # VLLM_API_KEY=..., mode 600
UNITS=$HOME/.config/systemd/user
HERE=$(cd "$(dirname "$0")" && pwd)
export PATH=$HOME/.local/bin:$PATH

die() { echo "gemma.sh: $*" >&2; exit 1; }

load_key() {
  [ -f "$KEY_FILE" ] || die "no API key; run '$0 setup' first"
  [ "$(stat -c %a "$KEY_FILE")" = 600 ] || die "$KEY_FILE must have mode 600"
  # shellcheck source=/dev/null
  set -a; source "$KEY_FILE"; set +a
  [ -n "${VLLM_API_KEY:-}" ] || die "$KEY_FILE has no VLLM_API_KEY"
}

cmd_setup() {
  mkdir -p "$HOME_DIR"; chmod 700 "$HOME_DIR"
  if [ ! -f "$KEY_FILE" ]; then
    (umask 077; echo "VLLM_API_KEY=$(openssl rand -hex 32)" >"$KEY_FILE")
  fi
  [ -x "$HOME_DIR/venv/bin/python" ] || uv venv -q --python 3.12 "$HOME_DIR/venv"
  uv pip install -q --python "$HOME_DIR/venv/bin/python" --torch-backend cu130 "vllm==$VLLM_VERSION"
  HF_HOME=$HOME_DIR/hf "$HOME_DIR/venv/bin/hf" download "$MODEL" --revision "$REVISION" >/dev/null
  echo "setup done: $(du -shL "$HOME_DIR/hf" | cut -f1) of weights in $HOME_DIR/hf"
}

cmd_run() {
  load_key
  # The key is in the environment, not in the arguments (ps shows those).
  export HF_HOME=$HOME_DIR/hf HF_HUB_OFFLINE=1 VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1
  exec "$HOME_DIR/venv/bin/vllm" serve "$MODEL" --revision "$REVISION" \
    --served-model-name gemma --host 127.0.0.1 --port "$PORT" \
    --gpu-memory-utilization "$FRACTION" --kv-cache-memory-bytes "$KV_CACHE" --max-model-len "$CONTEXT" --max-num-seqs 4 \
    --limit-mm-per-prompt '{"image": 2, "video": 0, "audio": 0}' \
    --reasoning-parser gemma4 --disable-log-requests
}

cmd_install() {
  local heavy; heavy=$(command -v heavy) || die "heavy is not on the PATH"
  mkdir -p "$UNITS"
  # The class rs-gemma is separate from class gpu: the exclusive GPU runs keep
  # their slot. heavy starts the server only when its memory fits.
  cat >"$UNITS/rs-gemma.service" <<EOF
[Unit]
Description=Gemma for the RemoteSupport production agent (#2634)
StartLimitIntervalSec=0

[Service]
Environment=PATH=$(dirname "$heavy"):$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=HEAVY_SLOTS=rs-gemma=1
ExecStart=$heavy --class rs-gemma --mem $MEM --prio prod --preempt never --max-wait 86400 --name "prod: Gemma for RemoteSupport calls (#2634)" -- $HERE/gemma.sh run
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
EOF
  cat >"$UNITS/rs-gemma-tunnel.service" <<EOF
[Unit]
Description=SSH tunnel: Gemma on gx10 to the RemoteSupport VM (#2634)
StartLimitIntervalSec=0

[Service]
ExecStart=$HERE/tunnel.sh
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  echo "installed: rs-gemma.service, rs-gemma-tunnel.service (not started)"
}

cmd_health() {
  load_key
  # The key goes in through stdin, so ps does not show it.
  printf 'header = "Authorization: Bearer %s"\n' "$VLLM_API_KEY" |
    curl -fsS -m 10 -K - -H 'Content-Type: application/json' \
      -d '{"model":"gemma","max_tokens":5,"messages":[{"role":"user","content":"Say OK."}]}' \
      "http://127.0.0.1:$PORT/v1/chat/completions" >/dev/null && echo "gemma: answers"
}

case "${1:-}" in
  setup) cmd_setup ;;
  install) cmd_install ;;
  run) cmd_run ;;
  start) systemctl --user enable --now rs-gemma.service rs-gemma-tunnel.service ;;
  stop) systemctl --user disable --now rs-gemma-tunnel.service rs-gemma.service ;;
  status) systemctl --user --no-pager status rs-gemma.service rs-gemma-tunnel.service | head -40 || true
          cmd_health || echo "gemma: no answer" ;;
  health) cmd_health ;;
  *) sed -n '2,12p' "$0"; exit 2 ;;
esac
