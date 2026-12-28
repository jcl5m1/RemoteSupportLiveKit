#!/usr/bin/env bash
# One command to run simulated calls (scripts/sim-call/README.md).
#   run.sh --manifest FILE [--mode gemma|chat|prod] [--out DIR] [--keep-up] [sim_call.py options]
#   run.sh --mode chat --echo --manifest FILE   # self-test with the dummy echo participant
# Modes gemma and chat: start the local stack, run, then stop the stack
# (it frees the GPU) unless --keep-up is given. Mode prod does not use the
# local stack; it needs --allow-cloud-inference (Johnny's OK first).
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SIM_STACK=${SIM_STACK:-$HOME/rs-sim/stack}
PY=$SIM_STACK/envs/agent/bin/python
[ -x "$PY" ] || { echo "run.sh: no stack install; run $HERE/stack.sh setup first" >&2; exit 2; }

keep_up=0 echo=0 mode=gemma args=()
while [ $# -gt 0 ]; do
  case $1 in
    --keep-up) keep_up=1 ;;
    --echo) echo=1 ;;
    --mode) mode=$2; args+=("$1" "$2"); shift ;;
    --mode=*) mode=${1#--mode=}; args+=("$1") ;;
    *) args+=("$1") ;;
  esac
  shift
done

if [ "$mode" != prod ]; then
  services=all
  [ "$mode" = chat ] && services=core
  "$HERE/stack.sh" up $services
  [ $keep_up = 1 ] || trap '"$HERE/stack.sh" down' EXIT
fi
umask 077
if [ $echo = 1 ]; then
  [ "$mode" = chat ] || { echo "run.sh: --echo is for mode chat" >&2; exit 2; }
  call=sim-echo-$(openssl rand -hex 4)
  "$PY" "$HERE/echo_participant.py" --call "$call" --max-seconds 900 &
  echo_pid=$!
  trap 'kill $echo_pid 2>/dev/null || true; [ $keep_up = 1 ] || "$HERE/stack.sh" down' EXIT
  args+=(--call "$call")
fi
"$PY" "$HERE/sim_call.py" run "${args[@]}"
