#!/usr/bin/env bash
# AI test mode: Gemma for the production agent, on demand (#2634).
#
#   testmode.sh start [--idle MIN] [--max MIN]   default: 30 min idle, 170 min in total
#   testmode.sh stop                             stop, free the GPU and the lease
#   testmode.sh status
#   testmode.sh live on | off                    Gemma for real callers: no idle end, starts
#                                                again after a reboot or an error, with an alarm
#   testmode.sh live pause MIN | resume          an agreed window for a job over 55 GiB
#   testmode.sh live guard MIN | off             no new GPU job of heavy for this time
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
SOCK=${GEMMA_SOCK:-${GEMMA_HOME:-$HOME/rs-gemma}/run/llm.sock}
LIVE_DIR=${GEMMA_HOME:-$HOME/rs-gemma}/live   # copies of the scripts for the live units
LEASE=${GEMMA_LEASE:-gpu-gx10-645d}
# Its own name: a lease of another job with our agent name must not be renewed or
# released by this script.
AS=${GEMMA_AS:-ci-remotesupportlivekit@gx10-645d/gemma-mode}
MEM=${GEMMA_MEM:-28G}
POLL=${GEMMA_POLL:-15}
STATE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/rs-gemma-mode.state

say() { echo "$(date +%H:%M:%S) $*"; }
active() { systemctl --user is-active --quiet rs-gemma-mode.service; }
live() { systemctl --user is-active --quiet rs-gemma-live.service; }

# /health needs no answer from the model, so it does not count as use.
up() { curl -fsS -m 5 -o /dev/null --unix-socket "$SOCK" http://gemma/health 2>/dev/null; }

# Finished and running answers. The number changes only when someone uses Gemma.
used() {
  curl -fsS -m 5 --unix-socket "$SOCK" http://gemma/metrics |
    awk '/^vllm:request_success_total/ {n += $NF} /^vllm:num_requests_running/ {r += $NF} END {print n + 0, r + 0}'
}

cmd_run() {  # the systemd unit: server, tunnel and watch; systemd ends all of it
  local idle=$1 max=$2 server start last seen now u rc bad=0 limit=900
  local job=(--class gpu --max-wait 30 --name "AI test mode: Gemma for RemoteSupport (#2634)")
  if [ "$idle" = 0 ]; then
    # Production: prio prod is never paused by heavy. The class rs-gemma has its own
    # slot, so that jobs of at most 55 GiB can use the gpu slot beside it.
    job=(--class rs-gemma --prio prod --max-wait 3600 --name "prod: Gemma for RemoteSupport callers (#2634)")
    limit=4500
    # heavy counts GPU memory (#2736) but does not limit it (unified memory): look at
    # the real free memory too, before Gemma loads beside a large job.
    until [ "$(awk '/^MemAvailable/ {print int($2 / 1048576)}' /proc/meminfo)" -ge "${GEMMA_FREE_GIB:-30}" ]; do
      echo "waiting for 30 GiB of free memory" >"$STATE"; sleep 15
    done
  fi
  echo loading >"$STATE"
  heavy "${job[@]}" --disk none --mem "$MEM" -- "$HERE/gemma.sh" run &
  server=$!
  start=$(date +%s)
  until "$HERE/gemma.sh" health 2>/dev/null; do
    kill -0 $server 2>/dev/null || { echo "failed: the server ended (GPU slot in use, or see the log)" >"$STATE"; return 1; }
    [ $(($(date +%s) - start)) -lt $limit ] || { echo "failed: no answer in $((limit / 60)) min" >"$STATE"; return 1; }
    sleep 3
  done
  if [ "${GEMMA_TUNNEL:-1}" = 1 ]; then
    if [ "$idle" = 0 ]; then
      # Times of the tunnel, for the alarm about gaps (alarm.sh).
      export GEMMA_TUNNEL_LOG=${GEMMA_TUNNEL_LOG:-${GEMMA_HOME:-$HOME/rs-gemma}/tunnel.log}
      tail -n 500 "$GEMMA_TUNNEL_LOG" >"$GEMMA_TUNNEL_LOG.new" 2>/dev/null || true
      mv "$GEMMA_TUNNEL_LOG.new" "$GEMMA_TUNNEL_LOG"
      echo "start $(date +%s)" >>"$GEMMA_TUNNEL_LOG"
    fi
    (while true; do
      "$HERE/tunnel.sh" || true
      echo "down $(date +%s)" >>"${GEMMA_TUNNEL_LOG:-/dev/null}"; sleep 5
    done) &
  fi
  echo ready >"$STATE"; say "ready after $(($(date +%s) - start)) s"
  seen=$(date +%s); last=$(used)
  while sleep "$POLL"; do
    now=$(date +%s)
    kill -0 $server 2>/dev/null || { echo "failed: the server ended" >"$STATE"; return 1; }
    u=$(used) || u=$last
    if [ "$u" != "$last" ] || [ "${u##* }" != 0 ]; then seen=$now; last=$u; fi
    if [ "$idle" = 0 ]; then
      # Live: no end by time and no lease. A server that does not answer is started again.
      if up; then bad=0; else bad=$((bad + 1)); fi
      if [ $bad -ge 4 ]; then say "end: no answer from Gemma"; echo "failed: no answer" >"$STATE"; return 1; fi
      continue
    elif [ $((now - seen)) -ge $((idle * 60)) ]; then say "end: not used for $idle min"; break
    elif [ $((now - start)) -ge $((max * 60)) ]; then say "end: maximum time of $max min"; break; fi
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
  if active || live; then echo "Gemma is on already"; cmd_status; return; fi
  if up; then echo "a Gemma server answers already on $SOCK" >&2; exit 1; fi
  # Look before the lease: another job can have the slot without a lease.
  if ! heavy status | grep "^gpu: 0/" >/dev/null; then
    echo "the GPU is in use; AI test mode did not start:" >&2
    heavy status | sed -n '/^gpu:/,/^gpu-short/p' | sed '$d' >&2
    exit 1
  fi
  wl lease "$LEASE" --ttl $((max * 60 + 600)) --why "AI test mode #2634" --as "$AS"
  rm -f "$STATE"
  systemd-run --user --quiet --collect --unit rs-gemma-mode --setenv=PATH="$PATH" \
    --setenv=GEMMA_MEM="$MEM" --setenv=GEMMA_SOCK="$SOCK" --setenv=GEMMA_AS="$AS" --setenv=GEMMA_LEASE="$LEASE" --setenv=GEMMA_TUNNEL="${GEMMA_TUNNEL:-1}" --setenv=GEMMA_POLL="$POLL" \
    ${GEMMA_TUNNEL_NAME:+--setenv=GEMMA_TUNNEL_NAME="$GEMMA_TUNNEL_NAME"} \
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

cmd_live_pause() {
  live || { echo "live mode is not on" >&2; exit 1; }
  case "${1:-}" in ''|*[!0-9]*) echo "give the minutes" >&2; exit 2 ;; esac
  systemctl --user stop rs-gemma-live.service
  echo "paused until $(date -d "+$1 min" +%H:%M)" >"$STATE"
  # Comes back by itself, also when nobody thinks of it.
  systemd-run --user --quiet --collect --unit rs-gemma-resume --on-active="${1}min" \
    systemctl --user start rs-gemma-live.service
  echo "Gemma is off for $1 min. Callers hear that the AI is not available. Earlier: testmode.sh live resume"
}

# A guard for an agreed window (calls, a demo): it takes the two free GPU slots of
# heavy, so a new GPU job waits. It never stops a job: a slot in use stays in use.
# heavy stops a running job for a prod job that waits 60 s; we wait 20 s at most.
cmd_guard() {
  local min=${1:-} class
  if [ "$min" = off ]; then
    systemctl --user stop rs-gemma-guard-gpu.service rs-gemma-guard-gpu-short.service 2>/dev/null || true
    echo "guard off: GPU jobs can start"; return
  fi
  case $min in ''|*[!0-9]*) echo "give the minutes, or off" >&2; exit 2 ;; esac
  if [ "$min" -lt 1 ] || [ "$min" -gt 180 ]; then echo "1 to 180 minutes" >&2; exit 2; fi
  for class in gpu gpu-short; do
    if ! heavy status | grep "^$class: 0/" >/dev/null; then
      echo "the slot $class is in use; its job continues. Ask its owner:" >&2
      heavy status | sed -n "/^$class:/,/^[a-z-]*: /p" | sed '$d' >&2
      continue
    fi
    systemd-run --user --quiet --collect --unit "rs-gemma-guard-$class" --setenv=PATH="$PATH" \
      heavy --class "$class" --prio prod --max-wait 20 --mem 64M --disk none --gpu-mem 0 \
      --name "guard: calls use Gemma, $min min (#2789)" -- sleep "$((min * 60))"
    echo "guard on: no new job in the slot $class for $min min"
  done
}

cmd_live() {
  local units=$HOME/.config/systemd/user
  case "${1:-}" in
    on)
      if active; then echo "AI test mode is on; stop it first" >&2; exit 1; fi
      command -v heavy >/dev/null || { echo "heavy is not on the PATH" >&2; exit 1; }
      # The units use copies: work in the checkout must not break a restart.
      install -d -m 700 "$LIVE_DIR"
      install -m 755 "$HERE"/{gemma,testmode,tunnel,alarm,golive}.sh "$LIVE_DIR/"
      git -C "$HERE" log -1 --format='%H %s' >"$LIVE_DIR/commit.txt" 2>/dev/null || true
      mkdir -p "$units"
      cat >"$units/rs-gemma-live.service" <<EOF
[Unit]
Description=Gemma for RemoteSupport callers (#2634)
StartLimitIntervalSec=0

[Service]
Environment=PATH=$PATH
Environment=GEMMA_POLL=$POLL
${GEMMA_LIVE_ENV:-}
ExecStart=$LIVE_DIR/testmode.sh _live
ExecStopPost=$LIVE_DIR/testmode.sh _ended
Restart=always
RestartSec=20
TimeoutStopSec=180

[Install]
WantedBy=default.target
EOF
      cat >"$units/rs-gemma-alarm.service" <<EOF
[Unit]
Description=Alarm when Gemma does not answer the production server (#2634)

[Service]
Type=oneshot
Environment=PATH=$PATH
ExecStart=$LIVE_DIR/alarm.sh
SuccessExitStatus=1
EOF
      cat >"$units/rs-gemma-alarm.timer" <<EOF
[Unit]
Description=Check Gemma every 3 minutes (#2634)

[Timer]
# Not OnBootSec: that time is in the past here, and the check would run at once.
OnActiveSec=6min
OnUnitActiveSec=3min

[Install]
WantedBy=timers.target
EOF
      systemctl --user daemon-reload
      if [ -n "${GEMMA_LIVE_TEST:-}" ]; then  # a test: no start after a reboot, no alarm timer
        systemctl --user start rs-gemma-live.service
      else
        systemctl --user enable --now rs-gemma-live.service rs-gemma-alarm.timer
      fi
      echo "live mode is on. Gemma needs 1 to 2 min to load: testmode.sh status" ;;
    pause) cmd_live_pause "${2:-}" ;;
    guard) cmd_guard "${2:-}" ;;
    resume)
      systemctl --user stop rs-gemma-resume.timer 2>/dev/null || true
      systemctl --user start rs-gemma-live.service; echo "Gemma starts" ;;
    off)
      systemctl --user disable --now rs-gemma-alarm.timer rs-gemma-live.service 2>/dev/null || true
      systemctl --user stop rs-gemma-alarm.service rs-gemma-resume.timer 2>/dev/null || true
      rm -f "$units"/rs-gemma-{live.service,alarm.service,alarm.timer} "${ALARM_STATE:-$HOME/.local/state/rs-gemma-alarm}" "$HOME/.local/state/rs-gemma-heartbeat"
      rm -f "${ALARM_STATE:-$HOME/.local/state/rs-gemma-alarm}"-{slow,slow-sent,requests,health,gap-sent,gap-sent-late}
      systemctl --user daemon-reload
      echo "live mode is off. If production uses Gemma, callers hear that the AI is not available." ;;
    *) echo "usage: testmode.sh live on|off|pause MIN|resume|guard MIN|guard off" >&2; exit 2 ;;
  esac
}

cmd_status() {
  if live; then echo "live mode: on ($(cat "$STATE" 2>/dev/null))"; up && echo "gemma: up" || echo "gemma: not up"; return; fi
  if active; then echo "AI test mode: on ($(cat "$STATE" 2>/dev/null))"
    up && echo "gemma: up" || echo "gemma: not up"
  else echo "AI test mode: off"; fi
}

case "${1:-}" in
  start) shift; cmd_start "$@" ;;
  stop) if active; then systemctl --user stop rs-gemma-mode.service; fi; echo "AI test mode is off" ;;
  status) cmd_status ;;
  live) shift; cmd_live "$@" ;;
  _live) cmd_run 0 0 ;;
  _run) shift; cmd_run "$@" ;;
  _ended) case $(cat "$STATE" 2>/dev/null) in failed*) ;; *) echo off >"$STATE" ;; esac ;;
  _free) echo off >"$STATE"; wl unlease "$LEASE" --as "$AS" || true ;;
  *) sed -n '2,21p' "$0"; exit 2 ;;
esac
