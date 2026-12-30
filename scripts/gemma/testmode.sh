#!/usr/bin/env bash
# AI test mode: Gemma for the production agent, on demand (#2634).
#
#   testmode.sh start [--idle MIN] [--max MIN]   default: 30 min idle, 170 min in total
#   testmode.sh stop                             stop, free the GPU and the lease
#   testmode.sh status
#
# start takes the GPU lease and the heavy gpu slot, loads Gemma, checks one
# answer, and opens the tunnel to the VM. The agent worker on the VM then finds
# Gemma by itself within 5 s, also during a call. Outside test mode, callers
# hear that the AI is not available.
#
# It never stops the job of another agent: if the GPU is in use, start fails.
# It stops by itself when no call used Gemma for the idle time, after the
# maximum time, or when another agent asks for the GPU (wl yield).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PORT=${GEMMA_PORT:-8420}
LEASE=${GEMMA_LEASE:-gpu-gx10-645d}
# Its own name: a lease of another job with our agent name must not be renewed or
# released by this script.
AS=${GEMMA_AS:-ci-remotesupportlivekit@gx10-645d/gemma-mode}
MEM=${GEMMA_MEM:-28G}
POLL=${GEMMA_POLL:-15}
STATE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/rs-gemma-mode.state

say() { echo "$(date +%H:%M:%S) $*"; }
active() { systemctl --user is-active --quiet rs-gemma-mode.service; }

# Finished and running answers. The number changes only when someone uses Gemma.
used() {
  curl -fsS -m 5 "http://127.0.0.1:$PORT/metrics" |
    awk '/^vllm:request_success_total/ {n += $NF} /^vllm:num_requests_running/ {r += $NF} END {print n + 0, r + 0}'
}

cmd_run() {  # the systemd unit: server, tunnel and watch; systemd ends all of it
  local idle=$1 max=$2 server start last seen now u rc
  echo loading >"$STATE"
  heavy --class gpu --disk none --mem "$MEM" --max-wait 30 --name "AI test mode: Gemma for RemoteSupport (#2634)" -- \
    "$HERE/gemma.sh" run &
  server=$!
  start=$(date +%s)
  until "$HERE/gemma.sh" health 2>/dev/null; do
    kill -0 $server 2>/dev/null || { echo "failed: the server ended (GPU slot in use, or see the log)" >"$STATE"; return 1; }
    [ $(($(date +%s) - start)) -lt 900 ] || { echo "failed: no answer in 15 min" >"$STATE"; return 1; }
    sleep 3
  done
  if [ "${GEMMA_TUNNEL:-1}" = 1 ]; then
    (while true; do "$HERE/tunnel.sh" || true; sleep 5; done) &
  fi
  echo ready >"$STATE"; say "ready after $(($(date +%s) - start)) s"
  seen=$(date +%s); last=$(used)
  while sleep "$POLL"; do
    now=$(date +%s)
    kill -0 $server 2>/dev/null || { echo "failed: the server ended" >"$STATE"; return 1; }
    u=$(used) || u=$last
    if [ "$u" != "$last" ] || [ "${u##* }" != 0 ]; then seen=$now; last=$u; fi
    if [ $((now - seen)) -ge $((idle * 60)) ]; then say "end: not used for $idle min"; break; fi
    if [ $((now - start)) -ge $((max * 60)) ]; then say "end: maximum time of $max min"; break; fi
    rc=0; wl lease-check "$LEASE" --as "$AS" >/dev/null 2>&1 || rc=$?
    if [ $rc = 3 ] || [ $rc = 4 ]; then say "end: another agent asks for the GPU"; break; fi
  done
  echo ended >"$STATE"
}

cmd_start() {
  local idle=30 max=170
  while [ $# -gt 0 ]; do
    case $1 in
      --idle) idle=$2; shift 2 ;;
      --max) max=$2; shift 2 ;;
      *) echo "unknown option $1" >&2; exit 2 ;;
    esac
  done
  if active; then echo "AI test mode is on already"; cmd_status; return; fi
  if [ -n "$(ss -Hltn "sport = :$PORT")" ]; then echo "port $PORT is in use" >&2; exit 1; fi
  # Look before the lease: another job can have the slot without a lease.
  if ! heavy status | grep "^gpu: 0/" >/dev/null; then
    echo "the GPU is in use; AI test mode did not start:" >&2
    heavy status | sed -n '/^gpu:/,/^gpu-short/p' | sed '$d' >&2
    exit 1
  fi
  wl lease "$LEASE" --ttl $((max * 60 + 600)) --why "AI test mode #2634" --as "$AS"
  rm -f "$STATE"
  systemd-run --user --quiet --collect --unit rs-gemma-mode --setenv=PATH="$PATH" \
    --setenv=GEMMA_MEM="$MEM" --setenv=GEMMA_PORT="$PORT" --setenv=GEMMA_TUNNEL="${GEMMA_TUNNEL:-1}" --setenv=GEMMA_POLL="$POLL" \
    ${GEMMA_REMOTE_DIR:+--setenv=GEMMA_REMOTE_DIR="$GEMMA_REMOTE_DIR"} \
    -p TimeoutStopSec=180 -p ExecStopPost="$HERE/testmode.sh _free" "$HERE/testmode.sh" _run "$idle" "$max"
  echo "loading Gemma (about 2 min) ..."
  while true; do
    case $(cat "$STATE" 2>/dev/null) in
      ready) break ;;
      failed*) cat "$STATE" >&2; echo "log: journalctl --user -u rs-gemma-mode" >&2; exit 1 ;;
    esac
    sleep 2
    active || { echo "AI test mode did not start: $(cat "$STATE" 2>/dev/null)" >&2; exit 1; }
  done
  echo "AI test mode is ON. It ends after $idle min without use, at the latest in $max min."
}

cmd_status() {
  if active; then echo "AI test mode: on ($(cat "$STATE" 2>/dev/null))"
    # /health needs no answer from the model, so it does not count as use.
    curl -fsS -m 5 "http://127.0.0.1:$PORT/health" >/dev/null && echo "gemma: up" || echo "gemma: not up"
  else echo "AI test mode: off"; fi
}

case "${1:-}" in
  start) shift; cmd_start "$@" ;;
  stop) if active; then systemctl --user stop rs-gemma-mode.service; fi; echo "AI test mode is off" ;;
  status) cmd_status ;;
  _run) shift; cmd_run "$@" ;;
  _free) wl unlease "$LEASE" --as "$AS" || true ;;
  *) sed -n '2,17p' "$0"; exit 2 ;;
esac
