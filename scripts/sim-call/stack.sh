#!/usr/bin/env bash
# shellcheck disable=SC1090,SC1091  # sources generated env files
# Local stack for the simulated caller (scripts/sim-call/README.md), for gx10
# (Linux aarch64). No LiveKit Cloud keys. All TCP listeners bind to 127.0.0.1.
# LiveKit media (UDP 50300-50400) binds to the host-only Docker bridge
# address (docker0), because WebRTC clients do not use loopback.
#
#   stack.sh setup                 install or update (idempotent)
#   stack.sh config                write the config files again (after a change here)
#   stack.sh up [core|all|SVC...]  start services and wait for health checks
#   stack.sh down [--all]          stop the services (--all also stops Postgres)
#   stack.sh status                show the services and the LLM endpoint
#   stack.sh llm up --image IMG [--config FILE|DIR] [--model-dir DIR] [--port P]
#                   [--mem N] [--container-port P] [--health PATH] [--model NAME]
#                   [--timeout S] [-- ARGS for the image]
#                                  run an LLM container on 127.0.0.1:P (default
#                                  8500) and write $SIM_HOME/gemma.env
#   stack.sh llm down|status       stop the LLM container, restore gemma.env
#
# Services: postgres livekit backend (= "core", enough for mode chat),
#           speech llm agent (mode gemma; llm only when no LLM endpoint is set).
# Units are systemd user units rs-sim-<service>; logs in $SIM_STACK/logs/.
set -euo pipefail
umask 077

SIM_HOME=${SIM_HOME:-$HOME/rs-sim}
SIM_STACK=${SIM_STACK:-$SIM_HOME/stack}
REPO=${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}
LLM_ENV=${SIM_LLM_ENV:-$SIM_HOME/gemma.env}
ENVS=$SIM_STACK/envs
LOGS=$SIM_STACK/logs
SECRETS=$SIM_STACK/secrets.env

PG_PORT=5442
LIVEKIT_PORT=7890
UDP_START=50300
UDP_END=50400
BACKEND_PORT=8110
SPEECH_PORT=8410
LLM_PORT=8411

# Local stand-in LLM (vLLM), used while no LLM endpoint is set in $LLM_ENV.
STANDIN_REPO=${STANDIN_REPO:-Qwen/Qwen3-VL-2B-Instruct}
STANDIN_NAME=${STANDIN_NAME:-standin-qwen3-vl-2b}
# On the CPU of gx10, whisper-large-v3-turbo can need more than the 10 s that the
# agent waits for a transcript. whisper-small needs about 2 s.
STT_MODEL=${SIM_STT_MODEL:-whisper-large-v3-turbo}
TTS_VOICE=af_heart
PG_CONTAINER=rs-sim-pg
# LLM container (stack.sh llm, #2421)
GEMMA_CONTAINER=rs-sim-gemma
GEMMA_STATE=$SIM_STACK/gemma
GEMMA_MARK="# written by stack.sh llm up (#2421)"
ICE_IFACE=${SIM_ICE_IFACE:-docker0}

export PATH=$HOME/.local/bin:$PATH

die() { echo "stack.sh: $*" >&2; exit 1; }

load_llm_env() {  # sets SIM_LLM_BASE_URL SIM_LLM_MODEL SIM_LLM_API_KEY SIM_LLM_VISION SIM_LLM_IMAGE
  SIM_LLM_BASE_URL="" SIM_LLM_MODEL="" SIM_LLM_API_KEY="" SIM_LLM_VISION="" SIM_LLM_IMAGE=""
  if [ -f "$LLM_ENV" ]; then
    [ "$(stat -c %a "$LLM_ENV")" = 600 ] || die "$LLM_ENV must have mode 600 (chmod 600 $LLM_ENV)"
    set -a; source "$LLM_ENV"; set +a
  fi
}

external_llm() { load_llm_env; [ -n "$SIM_LLM_BASE_URL" ]; }

wait_for() {  # name, url, timeout seconds
  local name=$1 url=$2 limit=$3 t=0
  until curl -fsS -o /dev/null "$url" 2>/dev/null; do
    if ! systemctl --user is-active --quiet "rs-sim-$name" && [ "$name" != postgres ]; then
      echo "$name: unit stopped -- tail of $LOGS/$name.log:" >&2; tail -20 "$LOGS/$name.log" >&2 || true
      return 1
    fi
    if [ $t -ge "$limit" ]; then
      echo "$name: not healthy after ${limit}s -- tail of $LOGS/$name.log:" >&2
      tail -20 "$LOGS/$name.log" >&2 || true
      return 1
    fi
    sleep 2; t=$((t + 2))
  done
  echo "$name: up"
}

unit() {  # name, workdir, env files (colon list, "" for none), command...
  local name=$1 dir=$2 envfiles=$3; shift 3
  if systemctl --user is-active --quiet "rs-sim-$name"; then echo "$name: already running"; return; fi
  systemctl --user reset-failed "rs-sim-$name" 2>/dev/null || true
  local props=(--unit "rs-sim-$name" --collect --quiet -p WorkingDirectory="$dir"
               -p StandardOutput="append:$LOGS/$name.log" -p StandardError="append:$LOGS/$name.log"
               -p UMask=0077 --setenv=PATH="$PATH" --setenv=HOME="$HOME"
               # Models are in the cache after setup; no Hugging Face calls at run time.
               --setenv=HF_HUB_OFFLINE=1 --setenv=VLLM_NO_USAGE_STATS=1 --setenv=DO_NOT_TRACK=1)
  local f
  IFS=: read -ra files <<<"$envfiles"
  for f in "${files[@]}"; do [ -n "$f" ] && props+=(-p EnvironmentFile="$f"); done
  echo "--- $(date -Is) starting" >>"$LOGS/$name.log"
  systemd-run --user "${props[@]}" "$@"
}

venv() {  # dir, then uv pip install args
  local dir=$1; shift
  [ -x "$dir/bin/python" ] || uv venv -q -p 3.12 "$dir"
  VIRTUAL_ENV=$dir uv pip install -q "$@"
}

write_config() {  # secrets (once) and the config files of the services
  mkdir -p "$SIM_STACK"
  echo "=== secrets ($SECRETS)"
  if [ ! -f "$SECRETS" ]; then
    cat >"$SECRETS" <<EOF
LIVEKIT_API_KEY=APIsim$(openssl rand -hex 4)
LIVEKIT_API_SECRET=$(openssl rand -hex 32)
SERVICE_API_KEY=$(openssl rand -hex 24)
CALLER_JWT_SECRET=$(openssl rand -hex 32)
PG_PASSWORD=$(openssl rand -hex 16)
EOF
  fi
  chmod 600 "$SECRETS"
  set -a; source "$SECRETS"; set +a

  echo "=== config files"
  # WebRTC media: libwebrtc in the clients ignores loopback interfaces, so ICE
  # cannot use 127.0.0.1. Media uses the host-only Docker bridge address
  # instead (not routed to the LAN or the tailnet). Signaling stays on 127.0.0.1.
  local ice_ip
  ice_ip=$(ip -4 -o addr show dev "$ICE_IFACE" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
  [ -n "$ice_ip" ] || die "no IPv4 address on $ICE_IFACE (set SIM_ICE_IFACE to a host-only interface)"
  cat >"$SIM_STACK/livekit.yaml" <<EOF
# Generated by scripts/sim-call/stack.sh. Signaling on 127.0.0.1, media
# (UDP) only on the host-only interface $ICE_IFACE.
port: $LIVEKIT_PORT
bind_addresses: ["127.0.0.1"]
rtc:
  # No ICE/TCP listener: it would bind all interfaces.
  tcp_port: 0
  port_range_start: $UDP_START
  port_range_end: $UDP_END
  use_external_ip: false
  node_ip: $ice_ip
  interfaces:
    includes: ["$ICE_IFACE"]
  ips:
    includes: ["$ice_ip/32"]
  # No public STUN for the clients (#2430). Without stun_servers, livekit-server
  # sends Google and Twilio STUN servers in the join response (ice_servers).
  # Nothing listens here; clients find no server-reflexive address and use the
  # host candidate on $ICE_IFACE. The server uses STUN only with use_external_ip.
  stun_servers: ["127.0.0.1:3478"]
keys:
  $LIVEKIT_API_KEY: $LIVEKIT_API_SECRET
webhook:
  api_key: $LIVEKIT_API_KEY
  urls: ["http://127.0.0.1:$BACKEND_PORT/v1/webhooks/livekit"]
logging:
  level: info
EOF
  cat >"$SIM_STACK/backend.env" <<EOF
# Generated by scripts/sim-call/stack.sh -- backend against the local sim stack
LIVEKIT_URL=ws://127.0.0.1:$LIVEKIT_PORT
LIVEKIT_API_KEY=$LIVEKIT_API_KEY
LIVEKIT_API_SECRET=$LIVEKIT_API_SECRET
DATABASE_URL=postgresql+asyncpg://rs:$PG_PASSWORD@127.0.0.1:$PG_PORT/remote_support
GCS_BUCKET=rs-sim-no-gcs
GCP_CREDENTIALS_B64=
CALLER_JWT_SECRET=$CALLER_JWT_SECRET
SERVICE_API_KEY=$SERVICE_API_KEY
FIREBASE_PROJECT_ID=rs-sim
ALLOW_DEGRADED_START=true
ALLOW_TEST_ENDPOINTS=false
OPEN_CALLS_ENABLED=true
OPEN_CALL_RECORDING_ENABLED=false
ENVIRONMENT=sim
LOCAL_STORAGE_DIR=$SIM_STACK/storage
LOCAL_STORAGE_URL=http://127.0.0.1:$BACKEND_PORT
EOF
  cat >"$SIM_STACK/agent.env" <<EOF
# Generated by scripts/sim-call/stack.sh -- agent with local STT/TTS; the LLM
# settings come from llm-agent.env (written by "stack.sh up agent").
LIVEKIT_URL=ws://127.0.0.1:$LIVEKIT_PORT
LIVEKIT_API_KEY=$LIVEKIT_API_KEY
LIVEKIT_API_SECRET=$LIVEKIT_API_SECRET
BACKEND_URL=http://127.0.0.1:$BACKEND_PORT
SERVICE_API_KEY=$SERVICE_API_KEY
STT_MODEL=local:$STT_MODEL:en
SUPPORT_STT_MODEL=local:$STT_MODEL:en
TTS_MODEL=local:kokoro:$TTS_VOICE
USE_DUMMY_TTS=false
LOCAL_STT_URL=http://127.0.0.1:$SPEECH_PORT
LOCAL_TTS_URL=http://127.0.0.1:$SPEECH_PORT
TURN_DETECTOR_VERSION=v1-mini
EOF
  chmod 600 "$SIM_STACK"/*.yaml "$SIM_STACK"/*.env
}

cmd_setup() {
  mkdir -p "$SIM_HOME" "$SIM_STACK"/{bin,envs,logs,storage} "$SIM_HOME/results"
  chmod 700 "$SIM_HOME" "$SIM_STACK" "$SIM_HOME/results"
  echo "=== LiveKit server (arm64 or amd64 binary)"
  if [ ! -x "$SIM_STACK/bin/livekit-server" ]; then
    local arch; arch=$(uname -m); [ "$arch" = aarch64 ] && arch=arm64; [ "$arch" = x86_64 ] && arch=amd64
    local url
    url=$(curl -fsSL https://api.github.com/repos/livekit/livekit/releases/latest | ARCH=$arch python3 -c '
import json, os, sys
a = os.environ["ARCH"]
print(next(x["browser_download_url"] for x in json.load(sys.stdin)["assets"] if x["name"].endswith(f"linux_{a}.tar.gz")))')
    curl -fsSL "$url" | tar xz -C "$SIM_STACK/bin" livekit-server
  fi
  "$SIM_STACK/bin/livekit-server" --version

  write_config

  echo "=== Postgres image"
  docker image inspect postgres:16-alpine >/dev/null 2>&1 || docker pull -q postgres:16-alpine

  echo "=== backend venv"
  venv "$ENVS/backend" "$REPO/backend"
  echo "=== agent venv (also runs sim_call.py)"
  venv "$ENVS/agent" "$REPO/agent" pillow numpy
  (cd "$REPO/agent" && set -a && source "$SIM_STACK/agent.env" && set +a &&
    "$ENVS/agent/bin/python" -m livekit.agents download-files >"$LOGS/agent-download-files.log" 2>&1) ||
    echo "agent download-files failed (see $LOGS/agent-download-files.log)"
  echo "=== speech venv (Whisper Turbo on CPU, Kokoro)"
  venv "$ENVS/speech" --torch-backend cu130 -r "$REPO/local_speech/requirements.txt"
  "$ENVS/speech/bin/python" -c "import en_core_web_sm" 2>/dev/null ||
    venv "$ENVS/speech" "https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl"
  touch "$ENVS/speech/.ok"  # local_speech/run.sh: the venv is ready
  echo "=== vLLM venv and stand-in model $STANDIN_REPO"
  venv "$ENVS/vllm" --torch-backend cu130 vllm
  "$ENVS/vllm/bin/hf" download "$STANDIN_REPO" >/dev/null
  echo; echo "setup done. Start with: $0 up"
}

start_postgres() {
  source "$SECRETS"
  if [ "$(docker inspect -f '{{.State.Running}}' $PG_CONTAINER 2>/dev/null)" != true ]; then
    docker rm -f $PG_CONTAINER >/dev/null 2>&1 || true
    docker run -d --name $PG_CONTAINER --log-driver none --memory 1g --label rs-sim=postgres \
      -p 127.0.0.1:$PG_PORT:5432 -e POSTGRES_USER=rs -e POSTGRES_PASSWORD="$PG_PASSWORD" \
      -e POSTGRES_DB=remote_support -v rs-sim-pg:/var/lib/postgresql/data postgres:16-alpine >/dev/null
  fi
  local t=0
  until docker exec $PG_CONTAINER pg_isready -q -U rs -d remote_support 2>/dev/null; do
    [ $t -ge 60 ] && die "postgres not ready after 60 s"
    sleep 1; t=$((t + 1))
  done
  echo "postgres: up"
}

write_llm_agent_env() {
  load_llm_env
  if [ -n "$SIM_LLM_BASE_URL" ]; then
    [ -n "$SIM_LLM_MODEL" ] || die "SIM_LLM_MODEL is not set in $LLM_ENV"
    cat >"$SIM_STACK/llm-agent.env" <<EOF
LLM_MODEL=local:$SIM_LLM_MODEL
LOCAL_LLM_URL=$SIM_LLM_BASE_URL
LOCAL_LLM_API_KEY=${SIM_LLM_API_KEY:-local}
AGENT_VISION=${SIM_LLM_VISION:-true}
SIM_LLM_IMAGE=${SIM_LLM_IMAGE:-}
EOF
  else
    cat >"$SIM_STACK/llm-agent.env" <<EOF
LLM_MODEL=local:$STANDIN_NAME
LOCAL_LLM_URL=http://127.0.0.1:$LLM_PORT/v1
LOCAL_LLM_API_KEY=local
AGENT_VISION=${SIM_LLM_VISION:-true}
EOF
  fi
  chmod 600 "$SIM_STACK/llm-agent.env"
}

cmd_up() {
  [ -f "$SECRETS" ] || die "run '$0 setup' first"
  mkdir -p "$LOGS"
  if ! grep -q '^  stun_servers:' "$SIM_STACK/livekit.yaml" 2>/dev/null; then
    # A config from before #2430 gives the clients public STUN servers.
    echo "config: livekit.yaml has no stun_servers; writing the config files again"
    write_config >/dev/null
    systemctl --user stop rs-sim-livekit 2>/dev/null || true
  fi
  local services=("$@")
  [ ${#services[@]} -gt 0 ] || services=(all)
  local expanded=() s
  for s in "${services[@]}"; do
    case $s in
      core) expanded+=(postgres livekit backend) ;;
      all) expanded+=(postgres livekit backend speech)
           external_llm || expanded+=(llm)
           expanded+=(agent) ;;
      *) expanded+=("$s") ;;
    esac
  done
  for s in "${expanded[@]}"; do
    case $s in
      postgres) start_postgres ;;
      livekit)
        unit livekit "$SIM_STACK" "" "$SIM_STACK/bin/livekit-server" --config "$SIM_STACK/livekit.yaml"
        wait_for livekit "http://127.0.0.1:$LIVEKIT_PORT" 30 ;;
      backend)
        (cd "$REPO/backend" && set -a && source "$SIM_STACK/backend.env" && set +a &&
          "$ENVS/backend/bin/alembic" upgrade head >>"$LOGS/backend.log" 2>&1) ||
          die "alembic upgrade failed (see $LOGS/backend.log)"
        unit backend "$REPO/backend" "$SIM_STACK/backend.env" "$ENVS/backend/bin/uvicorn" app.main:app \
          --host 127.0.0.1 --port $BACKEND_PORT
        wait_for backend "http://127.0.0.1:$BACKEND_PORT/healthz" 60 ;;
      speech)
        # CPU only (Whisper int8, Kokoro): it does not take the shared GPU slot.
        unit speech "$REPO/local_speech" "" heavy --class ml-cpu --mem 8G -- \
          env LOCAL_SPEECH_VENV="$ENVS/speech" "$REPO/local_speech/run.sh" --device cpu \
          --host 127.0.0.1 --port $SPEECH_PORT --models "$STT_MODEL,kokoro" --preload "$STT_MODEL,kokoro"
        wait_for speech "http://127.0.0.1:$SPEECH_PORT/healthz" 600 ;;
      llm)
        external_llm && { echo "llm: external endpoint set in $LLM_ENV, no local stand-in"; continue; }
        unit llm "$SIM_STACK" "" heavy --class gpu --mem 20G -- \
          "$ENVS/vllm/bin/vllm" serve "$STANDIN_REPO" --served-model-name "$STANDIN_NAME" \
          --host 127.0.0.1 --port $LLM_PORT --gpu-memory-utilization 0.15 \
          --max-model-len 8192 --max-num-seqs 4 --limit-mm-per-prompt '{"image": 2, "video": 0}'
        wait_for llm "http://127.0.0.1:$LLM_PORT/v1/models" 900 ;;
      agent)
        write_llm_agent_env
        unit agent "$REPO/agent" "$SIM_STACK/agent.env:$SIM_STACK/llm-agent.env" \
          "$ENVS/agent/bin/python" -m agent.main start
        sleep 5; systemctl --user is-active --quiet rs-sim-agent || die "agent failed (see $LOGS/agent.log)"
        echo "agent: up" ;;
      *) die "unknown service $s (have: core all postgres livekit backend speech llm agent)" ;;
    esac
  done
}

cmd_down() {
  local s
  for s in agent llm speech backend livekit; do
    systemctl --user stop "rs-sim-$s" 2>/dev/null || true
  done
  if [ "${1:-}" = "--all" ]; then
    docker stop $PG_CONTAINER >/dev/null 2>&1 || true
  fi
  echo "stopped"
}

cmd_status() {
  local s
  for s in livekit backend speech llm gemma agent; do
    printf '%-9s %s\n' "$s" "$(systemctl --user is-active "rs-sim-$s" 2>/dev/null || true)"
  done
  printf '%-9s %s\n' postgres "$(docker inspect -f '{{.State.Status}}' $PG_CONTAINER 2>/dev/null || echo absent)"
  if external_llm; then
    echo "LLM: external endpoint from $LLM_ENV, model $SIM_LLM_MODEL (key not shown)"
  else
    echo "LLM: local stand-in $STANDIN_REPO on 127.0.0.1:$LLM_PORT (no $LLM_ENV endpoint)"
  fi
}

# ---------------------------------------------------------------- llm container (#2421)
# The model team gives a versioned image (or we build it from their reviewed
# commit) and a configuration. We run the image on our GPU. The container
# publishes one port on 127.0.0.1 only.

LLM_KEYS=" SIM_LLM_MODEL SIM_LLM_VISION SIM_LLM_API_KEY SIM_LLM_CONTAINER_PORT SIM_LLM_HEALTH_PATH"
LLM_KEYS+=" SIM_LLM_MODEL_MOUNT SIM_LLM_CONFIG_MOUNT SIM_LLM_ARGS SIM_LLM_ENTRYPOINT SIM_LLM_SHM"
LLM_KEYS+=" SIM_LLM_READ_ONLY SIM_LLM_TMPFS SIM_LLM_USER SIM_LLM_MEM SIM_LLM_GPUS "

read_llm_config() {  # file: KEY=VALUE lines; no shell evaluation (the file comes from another team)
  local file=$1 line key val n=0
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    line=${line%$'\r'}
    case $line in ''|'#'*) continue ;; esac
    [[ $line == *=* ]] || die "$file:$n: not KEY=VALUE"
    key=${line%%=*} val=${line#*=}
    key=${key#export }
    [[ $key =~ ^[A-Z_][A-Z0-9_]*$ ]] || die "$file:$n: bad key"
    if [[ $val =~ ^\"(.*)\"$ ]] || [[ $val =~ ^\'(.*)\'$ ]]; then val=${BASH_REMATCH[1]}; fi
    if [[ $key == CONTAINER_ENV_* ]]; then
      CFG_ENV+=("${key#CONTAINER_ENV_}=$val")
    elif [[ $LLM_KEYS == *" $key "* ]]; then
      printf -v "CFG_$key" '%s' "$val"
    else
      die "$file:$n: unknown key $key (have:$LLM_KEYS CONTAINER_ENV_<NAME>)"
    fi
  done <"$file"
}

gemma_active() { systemctl --user is-active --quiet rs-sim-gemma; }

http_get() { curl -fsS --max-time 10 "$@"; }

ours_llm_env() { [ -f "$LLM_ENV" ] && grep -qxF "$GEMMA_MARK" "$LLM_ENV"; }

cmd_llm_up() {
  local image="" config="" model_dir="" port=8500 mem="" cport="" health="" model="" timeout=1800
  local extra=() have_extra=0
  while [ $# -gt 0 ]; do
    case $1 in
      --image) image=$2; shift ;;
      --config) config=$2; shift ;;
      --model-dir) model_dir=$2; shift ;;
      --port) port=$2; shift ;;
      --mem) mem=$2; shift ;;
      --container-port) cport=$2; shift ;;
      --health) health=$2; shift ;;
      --model) model=$2; shift ;;
      --timeout) timeout=$2; shift ;;
      --) shift; extra=("$@"); have_extra=1; break ;;
      *) die "llm up: unknown option $1" ;;
    esac
    shift
  done
  [ -n "$image" ] || die "llm up: give --image (a local image ID, or NAME[@sha256:...])"
  gemma_active && die "llm up: the LLM container runs already (stack.sh llm down first)"
  docker rm -f $GEMMA_CONTAINER >/dev/null 2>&1 || true

  # Configuration from the model team (optional).
  local CFG_ENV=() cfg_file="" cfg_src=""
  local CFG_SIM_LLM_MODEL="" CFG_SIM_LLM_VISION="" CFG_SIM_LLM_API_KEY="" CFG_SIM_LLM_CONTAINER_PORT=""
  local CFG_SIM_LLM_HEALTH_PATH="" CFG_SIM_LLM_MODEL_MOUNT="" CFG_SIM_LLM_CONFIG_MOUNT="" CFG_SIM_LLM_ARGS=""
  local CFG_SIM_LLM_ENTRYPOINT="" CFG_SIM_LLM_SHM="" CFG_SIM_LLM_READ_ONLY="" CFG_SIM_LLM_TMPFS=""
  local CFG_SIM_LLM_USER="" CFG_SIM_LLM_MEM="" CFG_SIM_LLM_GPUS=""
  if [ -n "$config" ]; then
    cfg_src=$(realpath -e "$config") || die "llm up: no config $config"
    if [ -d "$cfg_src" ]; then
      [ -f "$cfg_src/sim-llm.env" ] && cfg_file=$cfg_src/sim-llm.env
    elif [[ $cfg_src == *.env ]]; then
      cfg_file=$cfg_src
    fi
    [ -n "$cfg_file" ] && read_llm_config "$cfg_file"
  fi
  if [ -n "$model_dir" ]; then model_dir=$(realpath -e "$model_dir") || die "llm up: no model dir"; fi
  cport=${cport:-${CFG_SIM_LLM_CONTAINER_PORT:-8000}}
  health=${health:-${CFG_SIM_LLM_HEALTH_PATH:-/v1/models}}
  mem=${mem:-${CFG_SIM_LLM_MEM:-90}}
  mem=${mem%[gG]}
  model=${model:-$CFG_SIM_LLM_MODEL}
  local cfg_mount=${CFG_SIM_LLM_CONFIG_MOUNT:-/config} model_mount=${CFG_SIM_LLM_MODEL_MOUNT:-/models}
  [[ $port =~ ^[0-9]+$ && $cport =~ ^[0-9]+$ && $mem =~ ^[0-9]+$ && $timeout =~ ^[0-9]+$ ]] ||
    die "llm up: --port, --container-port, --mem and --timeout must be numbers"
  [[ $health == /* ]] || die "llm up: --health must start with /"
  if [ $have_extra = 0 ] && [ -n "$CFG_SIM_LLM_ARGS" ]; then read -ra extra <<<"$CFG_SIM_LLM_ARGS"; fi
  if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$port/"; then die "llm up: 127.0.0.1:$port is in use"; fi

  # Image: a local image ID (built from the reviewed commit) or a pinned
  # NAME@sha256 digest. Pull (outside the GPU slot) only if it is not local.
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    [[ $image == *@sha256:* ]] || echo "llm up: note: $image has no @sha256 digest; the image is not pinned"
    docker pull -q "$image" >/dev/null || die "llm up: no local image $image and the pull failed"
  fi
  local image_id digest
  image_id=$(docker image inspect -f '{{.Id}}' "$image")
  digest=$(docker image inspect -f '{{join .RepoDigests ","}}' "$image")

  mkdir -p "$GEMMA_STATE" "$LOGS"
  local args=(--rm --name "$GEMMA_CONTAINER" --label rs-sim=gemma --memory "${mem}g" --memory-swap "${mem}g"
              -p "127.0.0.1:$port:$cport" --cap-drop ALL --security-opt no-new-privileges
              --pids-limit 4096 --shm-size "${CFG_SIM_LLM_SHM:-8g}"
              -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e VLLM_NO_USAGE_STATS=1 -e DO_NOT_TRACK=1
              -e SGLANG_DISABLE_USAGE_STATS=1)
  local gpus=${CFG_SIM_LLM_GPUS:-all}
  [ "$gpus" = none ] || args+=(--gpus "$gpus")
  if [ "${CFG_SIM_LLM_USER:-host}" = host ]; then
    # Our UID reads our model files (mode 600) without CAP_DAC_OVERRIDE.
    args+=(--user "$(id -u):$(id -g)" -e HOME=/tmp/home)
  fi
  if [ "${CFG_SIM_LLM_READ_ONLY:-true}" = true ]; then
    args+=(--read-only)
    local t tmpfs=()
    IFS=, read -ra tmpfs <<<"${CFG_SIM_LLM_TMPFS:-/tmp}"
    for t in "${tmpfs[@]}"; do args+=(--tmpfs "$t:rw,exec,size=16g,mode=1777"); done
  fi
  if [ -n "$cfg_src" ]; then
    if [ -d "$cfg_src" ]; then args+=(-v "$cfg_src:$cfg_mount:ro")
    else args+=(-v "$cfg_src:$cfg_mount/$(basename "$cfg_src"):ro"); fi
  fi
  [ -n "$model_dir" ] && args+=(-v "$model_dir:$model_mount:ro")
  local e
  for e in "${CFG_ENV[@]}"; do args+=(-e "$e"); done
  [ -n "$CFG_SIM_LLM_ENTRYPOINT" ] && args+=(--entrypoint "$CFG_SIM_LLM_ENTRYPOINT")
  args+=("$image_id" "${extra[@]}")
  printf '%s\0' "${args[@]}" >"$GEMMA_STATE/docker-args"
  printf 'image=%s\nimage_id=%s\nport=%s\nhealth=%s\n' "$image" "$image_id" "$port" "$health" \
    >"$GEMMA_STATE/state.env"

  echo "llm: image $image ($image_id)"
  echo "llm: container $GEMMA_CONTAINER, 127.0.0.1:$port -> $cport, heavy --class gpu --mem ${mem}G"
  echo "--- $(date -Is) docker run ${args[*]}" >>"$LOGS/gemma.log"
  unit gemma "$GEMMA_STATE" "" heavy --class gpu --mem "${mem}G" -- \
    "$REPO/scripts/sim-call/stack.sh" _llm-exec
  local url="http://127.0.0.1:$port$health" waited=0
  echo "llm: waits for $url (at most ${timeout}s; heavy can wait for the GPU slot first)"
  until http_get -o /dev/null "$url" 2>/dev/null; do
    if ! gemma_active; then
      echo "llm: unit stopped -- tail of $LOGS/gemma.log:" >&2; tail -30 "$LOGS/gemma.log" >&2
      cmd_llm_down >/dev/null; return 1
    fi
    if [ $waited -ge "$timeout" ]; then
      echo "llm: not healthy after ${timeout}s -- tail of $LOGS/gemma.log:" >&2; tail -30 "$LOGS/gemma.log" >&2
      cmd_llm_down >/dev/null; return 1
    fi
    sleep 5; waited=$((waited + 5))
  done
  echo "llm: up after ${waited}s"
  if [ -z "$model" ]; then
    model=$(http_get "http://127.0.0.1:$port/v1/models" |
      python3 -c 'import json,sys; print(json.load(sys.stdin)["data"][0]["id"])') ||
      { cmd_llm_down >/dev/null; die "llm up: no model name from /v1/models (give --model)"; }
  fi
  [[ $model =~ ^[A-Za-z0-9._:/@+-]+$ ]] || { cmd_llm_down >/dev/null; die "llm up: bad model name"; }
  # Keep a gemma.env that we did not write; llm down restores it.
  if [ -f "$LLM_ENV" ] && ! ours_llm_env; then mv "$LLM_ENV" "$LLM_ENV.before-llm"; fi
  {
    echo "$GEMMA_MARK"
    echo "SIM_LLM_BASE_URL=http://127.0.0.1:$port/v1"
    echo "SIM_LLM_MODEL=$model"
    echo "SIM_LLM_VISION=${CFG_SIM_LLM_VISION:-true}"
    echo "SIM_LLM_IMAGE=${digest:-$image_id}"
    [ -z "$CFG_SIM_LLM_API_KEY" ] || printf 'SIM_LLM_API_KEY=%s\n' "$CFG_SIM_LLM_API_KEY"
  } >"$LLM_ENV.tmp"
  chmod 600 "$LLM_ENV.tmp"; mv "$LLM_ENV.tmp" "$LLM_ENV"
  echo "llm: wrote $LLM_ENV (model $model)"
  restart_agent_if_active
}

restart_agent_if_active() {  # the agent reads the LLM endpoint when it starts
  if systemctl --user is-active --quiet rs-sim-agent; then
    echo "llm: restarts the agent for the new LLM endpoint"
    systemctl --user stop rs-sim-agent
    if external_llm; then systemctl --user stop rs-sim-llm 2>/dev/null || true; cmd_up agent
    else cmd_up llm agent; fi
  fi
}

cmd_llm_exec() {  # internal: runs under heavy (HEAVY_UNIT is set) in unit rs-sim-gemma
  local args=()
  mapfile -d '' args <"$GEMMA_STATE/docker-args"
  # heavy stops the containers with this label when it stops.
  exec docker run --label "heavy.unit=${HEAVY_UNIT:?not under heavy}" "${args[@]}"
}

cmd_llm_down() {
  local was=0
  if gemma_active || docker inspect $GEMMA_CONTAINER >/dev/null 2>&1; then was=1; fi
  docker stop -t 30 $GEMMA_CONTAINER >/dev/null 2>&1 || true
  systemctl --user stop rs-sim-gemma 2>/dev/null || true
  docker rm -f $GEMMA_CONTAINER >/dev/null 2>&1 || true
  if ours_llm_env; then rm -f "$LLM_ENV"; echo "llm: removed $LLM_ENV"; fi
  if [ -f "$LLM_ENV.before-llm" ] && [ ! -f "$LLM_ENV" ]; then
    mv "$LLM_ENV.before-llm" "$LLM_ENV"; echo "llm: restored the previous $LLM_ENV"
  fi
  if [ $was = 1 ]; then echo "llm: container stopped"; restart_agent_if_active; else echo "llm: no container"; fi
}

cmd_llm_status() {
  printf '%-9s %s\n' gemma "$(systemctl --user is-active rs-sim-gemma 2>/dev/null || true)"
  local st
  st=$(docker inspect -f '{{.State.Status}}' $GEMMA_CONTAINER 2>/dev/null) || st=absent
  printf '%-9s %s\n' container "$st"
  if gemma_active && [ -f "$GEMMA_STATE/state.env" ]; then
    local line image="" image_id="" port="" health=""
    while IFS= read -r line; do
      case $line in
        image=*) image=${line#image=} ;; image_id=*) image_id=${line#image_id=} ;;
        port=*) port=${line#port=} ;; health=*) health=${line#health=} ;;
      esac
    done <"$GEMMA_STATE/state.env"
    echo "image     $image ($image_id)"
    if http_get -o /dev/null "http://127.0.0.1:$port$health" 2>/dev/null; then
      echo "health    ok (http://127.0.0.1:$port$health)"
    else
      echo "health    not ready (http://127.0.0.1:$port$health)"
    fi
  fi
  if ours_llm_env; then echo "gemma.env written by llm up"; fi
}

cmd_llm() {
  case ${1:-} in
    up) shift; cmd_llm_up "$@" ;;
    down) cmd_llm_down ;;
    status) cmd_llm_status ;;
    *) die "llm: use up, down or status" ;;
  esac
}

case ${1:-} in
  setup) shift; cmd_setup "$@" ;;
  config) shift; write_config ;;
  up) shift; cmd_up "$@" ;;
  down) shift; cmd_down "$@" ;;
  status) shift; cmd_status ;;
  llm) shift; cmd_llm "$@" ;;
  _llm-exec) cmd_llm_exec ;;
  *) sed -n '3,21p' "$0"; exit 2 ;;
esac
