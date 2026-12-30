#!/usr/bin/env bash
# Test of golive.sh (#2634): on, on again, rollback, and a lost SSH connection at each
# step. Runs the real script with stand-ins for ssh, sudo, docker, curl, git and the
# deploy, in a temporary folder. No network.
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T"/{bin,home}; echo "VLLM_API_KEY=fakekey" >"$T/home/api-key.env"; chmod 600 "$T/home/api-key.env"
cat >"$T/bin/ssh" <<E2
#!/bin/bash
n=\$(( \$(cat $T/n 2>/dev/null || echo 0) + 1 )); echo \$n >$T/n
if [ "\${SSHFAIL:-}" = \$n ]; then echo "ssh lost" >&2; exit 255; fi
exec bash -c "\${@: -1}"
E2
printf '#!/bin/bash\nexec "$@"\n' >"$T/bin/sudo"
printf '#!/bin/bash\ncat >/dev/null\n' >"$T/bin/curl"
printf '#!/bin/bash\ncase "$*" in *rev-parse*) echo c0ffee ;; esac\n' >"$T/bin/git"
# An image is a file with its name; "running-X" is the image of the container X.
cat >"$T/bin/docker" <<E2
#!/bin/bash
cd $T/img; f() { basename "\$1" | tr : -; }
if [ -n "\${DFAIL:-}" ] && [[ "\$*" = *"\$DFAIL"* ]]; then echo "docker fail" >&2; exit 1; fi
case "\$*" in
  *psql*) cat >/dev/null; echo "\${CALLS:-0}" ;;
  *"ps -q "*) echo "running-\${@: -1}" ;;
  "exec "*) cat >/dev/null; echo "Do not touch it." ;;
  "image inspect"*) cat "\$(f "\${@: -1}")" ;;
  "inspect "*) cat "\${@: -1}" ;;
  tag*) if [ -e "\$(f "\$2")" ]; then cat "\$(f "\$2")"; else echo "\$2"; fi >x; mv x "\$(f "\$3")" ;;
  *"up -d"*) c=\${@: -1}; cp \$c-latest running-\$c ;;
esac
E2
cat >"$T/deploy" <<E2
#!/bin/bash
[ -z "\${DEPFAIL:-}" ] || exit 1
echo gemma-agent >$T/img/agent-latest; cp $T/img/agent-latest $T/img/running-agent
echo "new-commit now" >$T/vm/deployed-agent.txt
E2
chmod +x "$T"/bin/* "$T/deploy"
export PATH="$T/bin:$PATH" GOLIVE_DIR="$T/vm" GOLIVE_DEPLOY="$T/deploy" GEMMA_HOME="$T/home" DEPLOY_KEY=/dev/null

bad=0
reset() {
  rm -rf "$T/vm" "$T/img"; mkdir "$T/vm" "$T/img"
  printf 'A=1\nLLM_MODEL=kimi\nB=2\n' >"$T/vm/agent.env"
  printf 'services:\n  agent:\n    volumes:\n      - agent_voice:/data/agent-voice\n' >"$T/vm/docker-compose.prod.yml"
  cp "$T/vm/docker-compose.prod.yml" "$T/compose"; echo "old-commit then" >"$T/vm/deployed-agent.txt"
  echo kimi-agent | tee "$T/img/agent-latest" >"$T/img/running-agent"
  echo backend-1 | tee "$T/img/backend-latest" >"$T/img/running-backend"
}
gl() { rm -f "$T/n"; "$ROOT/scripts/gemma/golive.sh" "$@" >"$T/out" 2>&1; rc=$?; }
fail() { echo "FAIL  $1: $2"; tail -5 "$T/out" | sed 's/^/        /'; bad=1; err=1; }
is_on() {
  [ "$rc" = 0 ] || fail "$1" "exit $rc"
  [ "$(cat "$T/img/running-agent")" = gemma-agent ] || fail "$1" "the old agent runs"
  [ "$(grep '^LLM_MODEL' "$T/vm/agent.env")" = LLM_MODEL=local:gemma ] || fail "$1" "settings"
  [ "$(grep -c run/gemma "$T/vm/docker-compose.prod.yml")" = 1 ] || fail "$1" "mount"
  is_saved "$1"
}
is_saved() {  # the way back is still the state before Gemma
  [ "$(cat "$T/vm/gemma.saved-env")" = LLM_MODEL=kimi ] || fail "$1" "the saved settings are wrong"
  [ "$(cat "$T/img/agent-before-gemma")" = kimi-agent ] || fail "$1" "the saved image is wrong"
}
is_back() {
  [ "$rc" = 0 ] || fail "$1" "exit $rc"
  [ "$(cat "$T/img/running-agent")" = kimi-agent ] || fail "$1" "Gemma still runs"
  [ "$(sort "$T/vm/agent.env" | tr '\n' ' ')" = "A=1 B=2 LLM_MODEL=kimi " ] || fail "$1" "settings"
  cmp -s "$T/compose" "$T/vm/docker-compose.prod.yml" || fail "$1" "compose file"
}
says() { grep -q -- "$2" "$T/out" || fail "$1" "no text '$2'"; }
ok() { [ "$err" = 1 ] || echo "ok    $1"; }

t="on, on, rollback"; err=0; reset
gl on; is_on "$t"; gl on; is_on "$t"; gl rollback; is_back "$t"; says "$t" "old-commit"; says "$t" "is lost"; ok "$t"

t="active call: nothing changes"; err=0; reset
CALLS=1 gl on; [ "$rc" != 0 ] && grep -q '=kimi' "$T/vm/agent.env" || fail "$t" "exit $rc"; ok "$t"

for i in 1 2 3 4 5 6; do
  t="first on, SSH lost at command $i, then on and rollback"; err=0; reset
  SSHFAIL=$i gl on; [ "$rc" != 0 ] || fail "$t" "the error was not seen"
  gl on; is_on "$t"; gl rollback; is_back "$t"; ok "$t"
done
for i in 1 2 3 4; do
  t="Gemma is on, on again, SSH lost at command $i: the saved state stays"; err=0; reset
  gl on; SSHFAIL=$i gl on; [ "$rc" != 0 ] || fail "$t" "the error was not seen"
  is_saved "$t"; gl rollback; is_back "$t"; ok "$t"
done
for f in "tag " "up -d"; do
  t="rollback stops at docker '$f', then on, then rollback"; err=0; reset
  gl on; DFAIL="$f" gl rollback; [ "$rc" != 0 ] || fail "$t" "the error was not seen"
  gl on; is_on "$t"; gl rollback; is_back "$t"; ok "$t"
done
for i in 1 2 3; do
  t="rollback, SSH lost at command $i, then rollback"; err=0; reset
  gl on; SSHFAIL=$i gl rollback; [ "$rc" != 0 ] || fail "$t" "the error was not seen"
  is_saved "$t"; gl rollback; is_back "$t"; ok "$t"
done
t="the deploy fails, then on, then rollback"; err=0; reset
DEPFAIL=1 gl on; [ "$rc" != 0 ] || fail "$t" "the error was not seen"
is_saved "$t"; gl on; is_on "$t"; gl rollback; is_back "$t"; ok "$t"

t="Gemma without a saved state: on refuses"; err=0; reset
gl on; rm "$T/vm/gemma.saved-env"; gl on; [ "$rc" != 0 ] || fail "$t" "exit 0"
[ ! -e "$T/vm/gemma.saved-env" ] || fail "$t" "it saved Gemma"; ok "$t"

t="new backend: rollback stops, also with --now"; err=0; reset
gl on; echo backend-2 | tee "$T/img/backend-latest" >"$T/img/running-backend"
for a in "" --now; do
  gl rollback $a; [ "$rc" != 0 ] || fail "$t" "exit 0"
  [ "$(cat "$T/img/running-agent")" = gemma-agent ] && grep -q local:gemma "$T/vm/agent.env" || fail "$t" "it changed something"
  is_saved "$t"; says "$t" "Roll back the backend first"; says "$t" "is lost"
done; ok "$t"
t="new backend: rollback with --keep-backend"; err=0
gl rollback --keep-backend; is_back "$t"; ok "$t"
t="new backend, its rollback by the given commands, then rollback"; err=0; reset
gl on; echo backend-2 | tee "$T/img/backend-latest" >"$T/img/running-backend"; gl rollback
grep '^  \(cd\|sudo\) ' "$T/out" >"$T/cmds"; (source "$T/cmds")
gl rollback; is_back "$t"; ok "$t"
t="the backend image from before Gemma is gone: rollback stops"; err=0; reset
gl on; rm "$T/img/backend-before-gemma"; gl rollback; [ "$rc" != 0 ] || fail "$t" "exit 0"; is_saved "$t"; ok "$t"
exit $bad
