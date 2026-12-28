#!/usr/bin/env bash
# One command to run simulated calls (scripts/sim-call/README.md).
#   run.sh --manifest FILE [--mode gemma|chat|prod] [--out DIR] [--keep-up] [sim_call.py options]
#   run.sh --mode chat --echo --manifest FILE   # self-test with the dummy echo participant
#   run.sh --mode gemma --llm-image IMG [--llm-config F|D] [--llm-model-dir D] [--llm-mem N]
#          [--llm-port P] --manifest FILE        # LLM container up before, down after (#2421)
# Modes gemma and chat: start the local stack, run, then stop the stack
# (it frees the GPU) unless --keep-up is given. Mode prod does not use the
# local stack; it needs --allow-cloud-inference (Johnny's OK first).
# --share-with USER (sim_call.py) gives USER read access to the results.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SIM_STACK=${SIM_STACK:-$HOME/rs-sim/stack}
PY=$SIM_STACK/envs/agent/bin/python
[ -x "$PY" ] || { echo "run.sh: no stack install; run $HERE/stack.sh setup first" >&2; exit 2; }

keep_up=0 echo=0 mode=gemma args=() llm=()
while [ $# -gt 0 ]; do
  case $1 in
    --keep-up) keep_up=1 ;;
    --echo) echo=1 ;;
    --mode) mode=$2; args+=("$1" "$2"); shift ;;
    --mode=*) mode=${1#--mode=}; args+=("$1") ;;
    --llm-image|--llm-config|--llm-model-dir|--llm-mem|--llm-port)
      llm+=("--${1#--llm-}" "$2"); shift ;;
    *) args+=("$1") ;;
  esac
  shift
done

cleanup() {
  [ "${echo_pid:-}" ] && kill "$echo_pid" 2>/dev/null || true
  if [ $keep_up = 0 ]; then
    [ "$mode" = prod ] || "$HERE/stack.sh" down
    [ ${#llm[@]} = 0 ] || "$HERE/stack.sh" llm down
  fi
}

if [ ${#llm[@]} -gt 0 ]; then
  [ "$mode" = gemma ] || { echo "run.sh: --llm-* options are for mode gemma" >&2; exit 2; }
  trap cleanup EXIT
  "$HERE/stack.sh" llm up "${llm[@]}"
fi
if [ "$mode" != prod ]; then
  services=all
  [ "$mode" = chat ] && services=core
  trap cleanup EXIT
  "$HERE/stack.sh" up $services
fi
umask 077
if [ $echo = 1 ]; then
  [ "$mode" = chat ] || { echo "run.sh: --echo is for mode chat" >&2; exit 2; }
  call=sim-echo-$(openssl rand -hex 4)
  "$PY" "$HERE/echo_participant.py" --call "$call" --max-seconds 900 &
  echo_pid=$!
  args+=(--call "$call")
fi
"$PY" "$HERE/sim_call.py" run "${args[@]}"
