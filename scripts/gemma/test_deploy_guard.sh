#!/usr/bin/env bash
# Test of the agent guard in deploy-backend-gcp.sh (#2634). Runs the real script
# with stand-ins for ssh, scp, sudo and docker in a temporary folder. No network.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T"/{bin,tmp,remote-support}; touch "$T"/remote-support/{backend.env,docker-compose.prod.yml}; echo 0 >"$T/active"
cat >"$T/bin/ssh" <<E2
#!/bin/bash
[ -z "\${SSH_LOST:-}" ] || exit 255
exec bash -c "\$(echo "\${@: -1}" | sed 's#/tmp/rs-src#$T/tmp/rs-src#g')"
E2
cat >"$T/bin/scp" <<E2
#!/bin/bash
cp "\${@: -2:1}" "\$(echo "\${@: -1}" | sed 's#^[^:]*:##; s#^/tmp#$T/tmp#')"
E2
cat >"$T/bin/sudo" <<E2
#!/bin/bash
if [ "\$1" = find ]; then echo $T/remote-support/docker-compose.prod.yml; exit; fi
exec "\$@"
E2
cat >"$T/bin/docker" <<E2
#!/bin/bash
echo "\$*" >>$T/docker.log
case "\$*" in *psql*) cat >/dev/null; cat $T/active ;; *logs*) echo "registered worker" ;; esac
E2
chmod +x "$T"/bin/*
bad=0
try() {  # name, agent.env line, active calls, want exit, want restarts, [VAR=x]
  echo "$2" >"$T/remote-support/agent.env"; echo "$3" >"$T/active"; : >"$T/docker.log"
  env PATH="$T/bin:$PATH" "${@:6}" "$ROOT/scripts/deploy-backend-gcp.sh" agent >"$T/out" 2>&1; local rc=$?
  local n; n=$(grep -c 'up -d' "$T/docker.log")
  if [ "$rc" = "$4" ] && [ "$n" = "$5" ]; then echo "ok    $1"; else echo "FAIL  $1 (exit $rc, restarts $n)"; bad=1; fi
}
try "old AI in agent.env: refused" "LLM_MODEL=moonshotai/kimi-k2.6" 0 1 0
grep -q "golive.sh on" "$T/out" || { echo "FAIL  the message does not say what to do"; bad=1; }
[ ! -s "$T/docker.log" ] || { echo "FAIL  a refused deploy changed something"; bad=1; }
try "no LLM line: refused" "LOG_LEVEL=INFO" 0 1 0
try "the VM does not answer: stopped" "LLM_MODEL=local:gemma" 0 1 0 SSH_LOST=1
grep -q "could not be read" "$T/out" && ! grep -q "no \"LLM_MODEL" "$T/out" || { echo "FAIL  the message names the wrong cause"; bad=1; }
try "Gemma in agent.env: deployed" "LLM_MODEL=local:gemma" 0 0 1
try "go-live, a call started during the build: no restart" "LLM_MODEL=local:gemma" 1 1 0 NO_CALL_BEFORE_RESTART=1
try "go-live, no call: deployed" "LLM_MODEL=local:gemma" 0 0 1 NO_CALL_BEFORE_RESTART=1
exit $bad
