#!/usr/bin/env bash
# The gate before go-live (#2634), in one command. Needs the free GPU, 20 to 30 min.
#
#   gate.sh --held FILE.jsonl     all parts
#   gate.sh --no-held             without the new held set
#   gate.sh --held-only PATH      only the new held set
#   gate.sh --call-only           only the simulated call
#   PATH is a JSONL file, or a folder with cases.jsonl
#   gate.sh --stub ...            test of this script: a stub in place of Gemma, no GPU
#   gate.sh --outage              only a call in which Gemma never answers (a stub, no GPU):
#                                 the caller tells about emergencies (#2752)
#
# 1. starts AI test mode (Gemma 26B on its local socket, no tunnel to production)
# 2. known cases (dev, held, danger), present prompt, and the prompt before it
#    if ~/rs-gemma/v2-agent is there
# 3. the new held set: the replies go to a file, nothing of them is printed
# 4. speed
# 5. one simulated call on a local LiveKit server with real speech and Gemma
# 6. stops all of it and frees the GPU, also after an error
#
# For tests of the agent code: GATE_REPO (checkout with another agent/ for the
# call), GATE_VISION=true (camera on), GATE_STUB_DELAY (seconds).
#
# The first part that fails does not stop the others. The exit code is 0 when
# all parts ran. It does not judge the replies: read them.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); ROOT=$(cd "$HERE/../.." && pwd)
PY=$ROOT/agent/.venv/bin/python
SIM_PY=$HOME/rs-sim/stack/envs/agent/bin/python
OUT=$HOME/rs-gemma/gate/$(date -u +%Y%m%d-%H%M%S)
WORK=$HOME/rs-gemma/callstack
HELD="" HELD_ONLY=0 CALL_ONLY=0 NO_HELD=0 STUB=0 REPEATS=3 OUTAGE=()
while [ $# -gt 0 ]; do
  case $1 in
    --held) HELD=$(realpath "$2"); shift 2 ;;
    --held-only) HELD=$(realpath "$2"); HELD_ONLY=1; shift 2 ;;
    --no-held) NO_HELD=1; shift ;;
    --call-only) CALL_ONLY=1; NO_HELD=1; shift ;;
    --stub) STUB=1; REPEATS=1; shift ;;
    --outage) STUB=1; CALL_ONLY=1; NO_HELD=1; OUTAGE=(--outage); GATE_STUB_DELAY=600; shift ;;
    *) sed -n '2,27p' "$0"; exit 2 ;;
  esac
done
[ -d "$HELD" ] && HELD=$HELD/cases.jsonl
if [ $NO_HELD = 0 ] && [ ! -f "$HELD" ]; then echo "give --held FILE.jsonl (or --no-held)" >&2; exit 2; fi
mkdir -p "$OUT"; chmod 700 "$OUT"
git -C "$ROOT" log -1 --format="commit %h %s" | tee "$OUT/commit.txt"
[ -z "$(git -C "$ROOT" status --porcelain -- agent scripts/gemma)" ] || echo "WARNING: uncommitted changes" | tee -a "$OUT/commit.txt"
FAILED=()
part() { local name=$1; shift; echo; echo "=== $name ($(date -u +%T))"; "$@" || { FAILED+=("$name"); echo "FAILED: $name"; }; }

# A copy of the simulator stack with its own units, ports and data, so that it
# does not collide with another run of scripts/sim-call.
call_stack() {
  env SIM_HOME="$WORK" SIM_STACK="$WORK/stack" REPO="${GATE_REPO:-$ROOT}" SIM_LLM_ENV="$WORK/llm.env" bash "$WORK/stack.sh" "$@"
}
free_port() {  # the first port from $1 that nobody uses (other tests start databases too)
  local p=$1
  while [ -n "$(ss -Hltn "sport = :$p")" ] || docker ps --format '{{.Ports}}' | grep ":$p->" >/dev/null; do p=$((p + 1)); done
  echo "$p"
}
call_setup() {
  mkdir -p "$WORK"/stack/{bin,logs,storage} "$WORK/clip"; chmod 700 "$WORK" "$WORK/stack"
  ln -sfn "$HOME/rs-sim/stack/envs" "$WORK/stack/envs"
  ln -sf "$HOME/rs-sim/stack/bin/livekit-server" "$WORK/stack/bin/livekit-server"
  # Speech gets under 4 GB: heavy permits that beside a large job. The large
  # Whisper model does not fit in that (it swaps, and answers come too late).
  sed -e 's/^STT_MODEL=${SIM_STT_MODEL.*/STT_MODEL=whisper-small/' \
    -e 's/rs-sim-/rs-gemmacall-/g; s/rs-sim=/rs-gemmacall=/g; s/--class ml-cpu \(--disk none \)\{0,1\}--mem 8G/--class ml-cpu --disk none --mem 3900M/' \
    -e "s/^PG_PORT=.*/PG_PORT=$(free_port 5472)/" -e 's/^LIVEKIT_PORT=.*/LIVEKIT_PORT=7995/; s/^UDP_START=.*/UDP_START=50700/' \
    -e 's/^UDP_END=.*/UDP_END=50800/; s/^BACKEND_PORT=.*/BACKEND_PORT=8140/; s/^SPEECH_PORT=.*/SPEECH_PORT=8440/' \
    "$ROOT/scripts/sim-call/stack.sh" >"$WORK/stack.sh"
  ( umask 077
    printf '%s\n' "SIM_LLM_BASE_URL=${GEMMA_URL:-http://127.0.0.1/v1}" SIM_LLM_MODEL=gemma "SIM_LLM_API_KEY=$1" "SIM_LLM_VISION=${GATE_VISION:-false}" >"$WORK/llm.env" )
  rm -f "$WORK"/stack/logs/*.log
  call_stack config >/dev/null
  echo "AGENT_STATUS_PORT=0" >>"$WORK/stack/agent.env"
  [ -n "${GEMMA_URL:-}" ] || echo "LOCAL_LLM_UDS=${GEMMA_SOCK:-$HOME/rs-gemma/run/llm.sock}" >>"$WORK/stack/agent.env"
}
simulated_call() {
  local key=stub
  [ $STUB = 1 ] || key=$(cut -d= -f2 "$HOME/rs-gemma/api-key.env")
  call_setup "$key" && call_stack up >"$OUT/stack.log" 2>&1 || { tail -5 "$OUT/stack.log"; return 1; }
  "$SIM_PY" "$HERE/gate_clip.py" --speech http://127.0.0.1:8440 --out "$WORK/clip" "${OUTAGE[@]}" || return 1
  # sim_call.py refuses a stack that is not fully on this machine.
  # The key is of this local test backend only. It goes through the environment.
  SIM_SERVICE_KEY=$(sed -n 's/^SERVICE_API_KEY=//p' "$WORK/stack/backend.env") \
    SIM_UNIT_PREFIX=rs-gemmacall SIM_STACK="$WORK/stack" \
    timeout 420 "$SIM_PY" "$ROOT/scripts/sim-call/sim_call.py" run --mode gemma --manifest "$WORK/clip/manifest.jsonl" \
    --base-url http://127.0.0.1:8140 --out "$OUT/call" --max-answer 30 >"$OUT/call.log" 2>&1 || { tail -5 "$OUT/call.log"; return 1; }
  "$SIM_PY" "$HERE/gate_clip.py" --show "$OUT/call" --clip "$WORK/clip" --log "$OUT/call/logs/agent.log" \
    --speech http://127.0.0.1:8440 "${OUTAGE[@]}" | tee "$OUT/call-checks.txt"
}

# shellcheck disable=SC2317,SC2329  # called by the trap
finish() {
  trap - EXIT INT TERM
  echo; echo "=== stop"
  [ -f "$WORK/stack.sh" ] && call_stack down --all >/dev/null 2>&1
  rm -f "$WORK/llm.env" "$WORK"/stack/*.env "$WORK/stack/livekit.yaml"
  docker rm -f rs-gemmacall-pg >/dev/null 2>&1; docker volume rm rs-gemmacall-pg >/dev/null 2>&1
  if [ $STUB = 1 ]; then kill "$STUB_PID" 2>/dev/null; else "$HERE/testmode.sh" stop; fi
  echo "results: $OUT"
  if [ ${#FAILED[@]} -gt 0 ]; then echo "PARTS THAT FAILED: ${FAILED[*]}"; exit 1; fi
  echo "all parts ran"
}

if [ $HELD_ONLY = 0 ] && heavy status | grep -E '^ml-cpu: ([0-9]+)/\1 ' >/dev/null; then
  echo "both ml-cpu slots are in use; the simulated call needs one. Not started." >&2; exit 1
fi
if [ $STUB = 1 ]; then
  export GEMMA_URL=http://127.0.0.1:8449/v1
  /usr/bin/python3 -I "$HERE/gate_stub.py" 8449 "$OUT/requests.jsonl" "${GATE_STUB_DELAY:-0}" & STUB_PID=$!
  sleep 1
else
  unset GEMMA_URL  # the Gemma socket
  GEMMA_TUNNEL=0 "$HERE/testmode.sh" start --idle 15 --max 90 || exit 1
fi
trap finish EXIT; trap 'exit 130' INT TERM

[ $HELD_ONLY = 1 ] || [ $CALL_ONLY = 1 ] || for split in dev held danger; do
  part "known cases: $split, present prompt" "$PY" "$HERE/eval.py" --split $split --repeats $REPEATS --out "$OUT/$split-new.json"
  if [ -d "$HOME/rs-gemma/v2-agent/agent" ]; then
    part "known cases: $split, prompt before" "$PY" "$HERE/eval.py" --split $split --repeats $REPEATS \
      --agent-dir "$HOME/rs-gemma/v2-agent/agent" --out "$OUT/$split-old.json"
  fi
done
if [ $NO_HELD = 0 ]; then
  part "new held set" "$PY" "$HERE/eval.py" --cases "$HELD" --quiet --repeats $REPEATS --out "$OUT/newheld-new.json"
  if [ -d "$HOME/rs-gemma/v2-agent/agent" ]; then
    part "new held set, prompt before" "$PY" "$HERE/eval.py" --cases "$HELD" --quiet --repeats $REPEATS \
      --agent-dir "$HOME/rs-gemma/v2-agent/agent" --out "$OUT/newheld-old.json"
  fi
fi
if [ $HELD_ONLY = 1 ]; then finish; exit; fi
[ $CALL_ONLY = 1 ] || part "speed" "$PY" "$HERE/bench.py" ${GEMMA_URL:+--url "$GEMMA_URL"} --n 12
part "simulated call with speech" simulated_call
finish
