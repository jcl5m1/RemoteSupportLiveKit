#!/usr/bin/env bash
# Start the local stack (or the named services) and wait until each is healthy.
#   scripts/testenv/up.sh                 # everything
#   scripts/testenv/up.sh postgres livekit backend
# Services run as transient systemd user units named rs-<service> (Postgres
# runs under pg_ctl); logs go to ~/rs-testenv/logs/<service>.log.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
ALL=(postgres livekit speech llm backend agent translation)
services=("$@")
[ ${#services[@]} -gt 0 ] || services=("${ALL[@]}")

wait_for() {  # name, url, timeout seconds
  local name=$1 url=$2 limit=$3 t=0
  until curl -fsS -o /dev/null "$url" 2>/dev/null; do
    if [ $t -ge "$limit" ]; then
      echo "$name: not healthy after ${limit}s -- tail of $LOGS/$name.log:" >&2
      tail -20 "$LOGS/$name.log" >&2 || true
      return 1
    fi
    sleep 2; t=$((t + 2))
  done
  echo "$name: up"
}

unit() {  # name, workdir, env file ("" for none), command...
  local name=$1 dir=$2 envfile=$3; shift 3
  if systemctl --user is-active --quiet "rs-$name"; then echo "$name: already running"; return; fi
  systemctl --user reset-failed "rs-$name" 2>/dev/null || true
  local props=(--unit "rs-$name" --collect --quiet -p WorkingDirectory="$dir"
               -p StandardOutput="append:$LOGS/$name.log" -p StandardError="append:$LOGS/$name.log"
               --setenv=PATH="$PATH" --setenv=HOME="$HOME")
  [ -n "$envfile" ] && props+=(-p EnvironmentFile="$envfile")
  echo "--- $(date -Is) starting" >>"$LOGS/$name.log"
  systemd-run --user "${props[@]}" "$@"
}

for s in "${services[@]}"; do
  case $s in
    postgres)
      pg_ctl -D "$TESTENV/pgdata" status >/dev/null 2>&1 ||
        pg_ctl -D "$TESTENV/pgdata" -l "$LOGS/postgres.log" -w start \
          -o "-p $PG_PORT -k $TESTENV/run -c listen_addresses=127.0.0.1" >/dev/null
      echo "postgres: up" ;;
    livekit)
      unit livekit "$TESTENV" "" "$TESTENV/bin/livekit-server" --config "$TESTENV/livekit.yaml"
      wait_for livekit "http://127.0.0.1:$LIVEKIT_PORT" 30 ;;
    speech)
      unit speech "$REPO/local_speech" "" env LOCAL_SPEECH_VENV="$ENVS/speech" "$REPO/local_speech/run.sh" \
        --host 127.0.0.1 --port $SPEECH_PORT --models "$STT_MODEL,kokoro" --preload "$STT_MODEL,kokoro"
      wait_for speech "http://127.0.0.1:$SPEECH_PORT/healthz" 300 ;;
    llm)
      unit llm "$TESTENV" "" "$ENVS/vllm/bin/vllm" serve "$LLM_REPO" --served-model-name "$LLM_NAME" \
        --host 127.0.0.1 --port $LLM_PORT --gpu-memory-utilization "$LLM_GPU_FRACTION" \
        --max-model-len 8192 --max-num-seqs 8 --enforce-eager
      wait_for llm "http://127.0.0.1:$LLM_PORT/v1/models" 600 ;;
    backend)
      (cd "$REPO/backend" && set -a && source "$TESTENV/backend.env" && set +a &&
        .venv/bin/alembic upgrade head >>"$LOGS/backend.log" 2>&1)
      unit backend "$REPO/backend" "$TESTENV/backend.env" "$REPO/backend/.venv/bin/uvicorn" app.main:app \
        --host 0.0.0.0 --port $BACKEND_PORT
      wait_for backend "http://127.0.0.1:$BACKEND_PORT/healthz" 60 ;;
    agent)
      unit agent "$REPO/agent" "$TESTENV/agent.env" "$REPO/agent/.venv/bin/python" -m agent.main start
      sleep 5; systemctl --user is-active --quiet rs-agent && echo "agent: up" ;;
    translation)
      unit translation "$REPO/agent" "$TESTENV/agent.env" "$REPO/agent/.venv/bin/python" -m agent.translation_worker start
      sleep 5; systemctl --user is-active --quiet rs-translation && echo "translation: up" ;;
    *) echo "unknown service $s (have: ${ALL[*]})" >&2; exit 2 ;;
  esac
done
