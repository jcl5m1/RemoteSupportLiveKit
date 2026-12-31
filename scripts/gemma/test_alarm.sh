#!/usr/bin/env bash
# Test of alarm.sh (#2634, #2789): no answer, slow answers, our own tests, gaps of the
# tunnel. Runs the real script with stand-ins for ssh, curl and nvidia-smi, in a
# temporary folder. No network and no request to Gemma.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir "$T/bin"; echo "VLLM_API_KEY=fakekey" >"$T/api-key.env"
# ssh: psql gives CALLS, curl gives the seconds in the file "time" (no file: no answer).
cat >"$T/bin/ssh" <<E2
#!/bin/bash
case "\$*" in
  *psql*) cat >/dev/null; [ "\${CALLS:-0}" = lost ] && exit 255; echo "\${CALLS:-0}" ;;
  *"sudo curl"*) cat >/dev/null; [ -e $T/time ] || exit 7
    n=\$(cat $T/n); echo \$((n + 1)) >$T/n; cat $T/time ;;
  *) echo yes ;;
esac
E2
cat >"$T/bin/curl" <<E2
#!/bin/bash
echo "vllm:request_success_total{finished_reason=\"stop\"} \$(cat $T/n).0"
echo "vllm:num_requests_running{} \${RUNNING:-0}.0"
E2
printf '#!/bin/bash\n[ -z "${JOB:-}" ] || echo "$JOB, 9000 MiB"\n' >"$T/bin/nvidia-smi"
printf '#!/bin/bash\necho "$2" >>%s/sent\n' "$T" >"$T/bin/fake-send"
chmod +x "$T"/bin/*
export PATH="$T/bin:$PATH" GEMMA_HOME="$T" XDG_RUNTIME_DIR="$T" DEPLOY_KEY=/dev/null
export ALARM_CMD=fake-send ALARM_STATE="$T/st/alarm" ALARM_HEARTBEAT="$T/st/beat" RETRY_SECONDS=0

bad=0
reset() { rm -rf "$T/st" "$T/sent" "$T/tunnel.log" "$T/rs-gemma-mode.state"; echo 10 >"$T/n"; echo 0.4 >"$T/time"; err=0; t=$1; }
check() { "$ROOT/scripts/gemma/alarm.sh" >"$T/out" 2>&1; }
checks() { local i; for ((i = 0; i < $1; i++)); do check; done; }
other() { echo $(($(cat "$T/n") + 5)) >"$T/n"; }   # requests of someone else
fail() { echo "FAIL  $t: $1"; sed 's/^/        /' "$T/out" "$T/sent" 2>/dev/null; bad=1; err=1; }
sent() { local n; n=$(cat "$T/sent" 2>/dev/null | wc -l); [ "$n" = "$1" ] || fail "$n messages, not $1"; }
says() { grep -q -- "$1" "$T/sent" 2>/dev/null || fail "no text '$1'"; }
ok() { [ "$err" = 1 ] || echo "ok    $t"; }

reset "fast answers: no message"; checks 5; sent 0; grep -q '^ok ' "$T/st/beat" || fail heartbeat; ok
reset "no answer: one alarm, then a message that it is back"
rm "$T/time"; checks 2; sent 1; says "does not answer"; echo 0.4 >"$T/time"; check; sent 2; says "answers the production server again"; ok
reset "a paused window: no check"; echo "paused until 10:00" >"$T/rs-gemma-mode.state"; rm "$T/time"; check; sent 0; ok

reset "two slow checks: no alarm"; echo 3.5 >"$T/time"; checks 2; echo 0.4 >"$T/time"; check; echo 3.5 >"$T/time"; checks 2; sent 0; ok
reset "three slow checks: one alarm, with the other GPU job"
echo 3.5 >"$T/time"; export JOB=$$; checks 5; unset JOB; sent 1; says "Gemma is slow"; says "9000 MiB"; ok
t="fast again: a message after three fast checks"; err=0
echo 0.4 >"$T/time"; checks 2; sent 1; check; sent 2; says "fast again"; ok
reset "slow because of our own tests: no alarm"
echo 3.5 >"$T/time"; check; for _ in 1 2 3 4; do other; check; done; sent 0; ok
reset "slow, a request of our tests runs now: no alarm"
echo 3.5 >"$T/time"; check; RUNNING=2 checks 4; sent 0; ok
reset "slow with a call: alarm"
echo 3.5 >"$T/time"; check; for _ in 1 2; do other; CALLS=1 check; done; sent 1; ok
reset "slow, the number of calls is not known: alarm"
echo 3.5 >"$T/time"; check; for _ in 1 2; do other; CALLS=lost check; done; sent 1; ok

gap() { local now; now=$(date +%s); echo "down $((now + 1))"; echo "up $((now + 1 + $1))"; }
reset "an old gap before the first check: no message"
printf 'down 1000\nup 1900\n' >"$T/tunnel.log"; checks 2; sent 0; ok
reset "the gap of 12-30 (85 s in the log): one message"
check; gap 85 >"$T/tunnel.log"; check; sent 1; says "down 1 time(s)"; says "about 100 s"; sleep 1; checks 2; sent 1; ok
reset "a short break (10 s): no message"; check; gap 10 >"$T/tunnel.log"; check; sent 0; ok
reset "a stop and a new start of the unit: no message"
check; { gap 200 | head -1; echo "start 1"; gap 200 | tail -1; } >"$T/tunnel.log"; check; sent 0; ok
exit $bad
