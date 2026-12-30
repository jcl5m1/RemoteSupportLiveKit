#!/usr/bin/env bash
# Gemma server for the production agent, on gx10 (#2634). Guide: docs/14-gemma.md
#
#   gemma.sh setup     venv, model weights and API key (no GPU use)
#   gemma.sh run       the server in the foreground (testmode.sh calls this)
#   gemma.sh health    one answer from the model; exit code 0 = good
#
# The server listens on a Unix socket in a folder with mode 700 and needs an API key. The production VM
# reaches it through the SSH tunnel of tunnel.sh.
set -euo pipefail

HOME_DIR=${GEMMA_HOME:-$HOME/rs-gemma}
# The server has no TCP port: other users of this machine could use it, and some
# paths of vLLM need no key. Only our user can open the folder of the socket.
SOCK=${GEMMA_SOCK:-$HOME_DIR/run/llm.sock}
# Google Gemma 4 26B A4B (3.8B active), quantized by NVIDIA. Apache 2.0.
MODEL=${GEMMA_MODEL:-nvidia/Gemma-4-26B-A4B-NVFP4}
REVISION=${GEMMA_REVISION:-a19cfe00be84}
VLLM_VERSION=${GEMMA_VLLM_VERSION:-0.34.0}
KV_CACHE=${GEMMA_KV_CACHE:-3G}
FRACTION=${GEMMA_GPU_FRACTION:-0.25}        # vLLM checks at the start that this much is free
CONTEXT=${GEMMA_CONTEXT:-16384}
KEY_FILE=$HOME_DIR/api-key.env             # VLLM_API_KEY=..., mode 600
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
  install -d -m 700 "$(dirname "$SOCK")"
  rm -f "$SOCK"  # left by a crash
  # The key is in the environment, not in the arguments (ps shows those).
  export HF_HOME=$HOME_DIR/hf HF_HUB_OFFLINE=1 VLLM_NO_USAGE_STATS=1 DO_NOT_TRACK=1
  exec "$HOME_DIR/venv/bin/vllm" serve "$MODEL" --revision "$REVISION" \
    --served-model-name gemma --uds "$SOCK" \
    --gpu-memory-utilization "$FRACTION" --kv-cache-memory-bytes "$KV_CACHE" --max-model-len "$CONTEXT" --max-num-seqs 4 \
    --limit-mm-per-prompt '{"image": 2, "video": 0, "audio": 0}' \
    --reasoning-parser gemma4 --disable-log-requests
}

cmd_health() {
  load_key
  # The key goes in through stdin, so ps does not show it.
  printf 'header = "Authorization: Bearer %s"\n' "$VLLM_API_KEY" |
    curl -fsS -m 10 -K - --unix-socket "$SOCK" -H 'Content-Type: application/json' \
      -d '{"model":"gemma","max_tokens":5,"messages":[{"role":"user","content":"Say OK."}]}' \
      http://gemma/v1/chat/completions >/dev/null && echo "gemma: answers"
}

case "${1:-}" in
  setup) cmd_setup ;;
  run) cmd_run ;;
  health) cmd_health ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
