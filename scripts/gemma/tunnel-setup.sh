#!/usr/bin/env bash
# The VM user and the SSH key of the Gemma tunnel (#2634).
#
#   tunnel-setup.sh install   key on this machine, user gemma-tunnel on the VM
#   tunnel-setup.sh test      proves what the key can not do
#   tunnel-setup.sh remove    user, folder and key away
#
# Why its own user: the deploy user is in the group docker. sshd can not limit a key
# to one socket path, so each key of that user that may forward could also open
# /var/run/docker.sock, and that is root. The user gemma-tunnel has no groups and
# no password. The key has "restrict" (no terminal, no agent, no X11), a forced
# command, and no TCP forwarding to any address.
set -euo pipefail
HOST=${DEPLOY_HOST:-35.253.224.64}
ADMIN=${DEPLOY_USER:-johnny_lgitech_net}
ADMIN_KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
KEY=${GEMMA_TUNNEL_KEY:-${GEMMA_HOME:-$HOME/rs-gemma}/tunnel_ed25519}
admin() { ssh -i "$ADMIN_KEY" -o BatchMode=yes -o ConnectTimeout=15 "$ADMIN@$HOST" "$@"; }
tun() { ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 "$@"; }

install_all() {
  [ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N '' -C "gemma-tunnel gx10 (#2634)" -f "$KEY"
  chmod 600 "$KEY"
  admin 'sudo bash -s' <<EOF
set -euo pipefail
id gemma-tunnel >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/gemma-tunnel --shell /bin/sh gemma-tunnel
passwd -l gemma-tunnel >/dev/null
chown root:root /var/lib/gemma-tunnel; chmod 755 /var/lib/gemma-tunnel
install -d -o gemma-tunnel -g gemma-tunnel -m 700 /var/lib/gemma-tunnel/live /var/lib/gemma-tunnel/test
install -d -o root -g root -m 755 /var/lib/gemma-tunnel/.ssh
cat >/usr/local/bin/gemma-tunnel-link <<'S'
#!/bin/sh
# Forced command of the Gemma tunnel key (#2634): "live|test llm-N-N.sock" only.
set -eu
set -- \${SSH_ORIGINAL_COMMAND:-}
[ \$# = 2 ] || exit 1
case \$1 in live|test) ;; *) exit 1 ;; esac
echo "\$2" | grep -qxE 'llm-[0-9]{1,12}-[0-9]{1,8}\.sock' || exit 1
cd "/var/lib/gemma-tunnel/\$1"
rm -f llm-*.sock
ln -sfn "\$2" llm.sock
S
chmod 755 /usr/local/bin/gemma-tunnel-link
echo 'restrict,port-forwarding,permitopen="127.0.0.1:1",permitlisten="127.0.0.1:1",command="/usr/local/bin/gemma-tunnel-link" $(cat "$KEY.pub")' >/var/lib/gemma-tunnel/.ssh/authorized_keys
chmod 644 /var/lib/gemma-tunnel/.ssh/authorized_keys
id gemma-tunnel
EOF
}

test_all() {
  local bad=0 out
  no() { if [ "$2" = 0 ]; then echo "FAIL  $1 works"; bad=1; else echo "ok    refused: $1"; fi; }
  tun "gemma-tunnel@$HOST" true >/dev/null 2>&1 && r=0 || r=1; no "a command" $r
  tun "gemma-tunnel@$HOST" "live ../../etc/x" >/dev/null 2>&1 && r=0 || r=1; no "a path outside the folder" $r
  tun "gemma-tunnel@$HOST" 'test llm-1-1.sock; id' >/dev/null 2>&1 && r=0 || r=1; no "a second command" $r
  out=$(tun -tt "gemma-tunnel@$HOST" </dev/null 2>&1 || true); echo "$out" | grep -E '[$#] $' >/dev/null && r=0 || r=1; no "a shell" $r
  tun -s "gemma-tunnel@$HOST" sftp </dev/null 2>/dev/null | grep . >/dev/null && r=0 || r=1; no "sftp" $r
  # Forwarding to a TCP address, to the metadata server, to docker.sock.
  for target in 127.0.0.1:22 169.254.169.254:80; do
    out=$(tun -o ExitOnForwardFailure=yes -W "$target" "gemma-tunnel@$HOST" </dev/null 2>/dev/null | head -c 20 || true)
    [ -n "$out" ] && r=0 || r=1; no "TCP to $target" $r
  done
  local s; s=$(mktemp -u); tun -N -L "$s:/var/run/docker.sock" "gemma-tunnel@$HOST" 2>/dev/null & local p=$!; sleep 4
  curl -fsS -m 5 --unix-socket "$s" http://x/version >/dev/null 2>&1 && r=0 || r=1; no "docker.sock" $r
  pkill -P $p || true; kill $p 2>/dev/null || true; rm -f "$s"   # ssh is a child of $p
  local rc=0
  timeout 8 ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -N -o ExitOnForwardFailure=yes \
    -R 0.0.0.0:18420:127.0.0.1:1 "gemma-tunnel@$HOST" >/dev/null 2>&1 || rc=$?
  [ $rc = 124 ] && r=0 || r=1; no "a TCP port on the VM" $r   # 124: the forward was accepted
  rc=0
  timeout 8 ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -N -o ExitOnForwardFailure=yes \
    -R /home/$ADMIN/remote-support/x.sock:/dev/null "gemma-tunnel@$HOST" >/dev/null 2>&1 || rc=$?
  [ $rc = 124 ] && r=0 || r=1; no "a socket in the deploy folder" $r
  rc=0
  timeout 8 ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -N -o ExitOnForwardFailure=yes \
    -R /tmp/gemma-x.sock:/dev/null "gemma-tunnel@$HOST" >/dev/null 2>&1 || rc=$?
  [ $rc != 124 ] || echo "note  a socket file in /tmp of the VM is possible (only its own user and root can open it)"
  admin 'sudo rm -f /tmp/gemma-x.sock'
  tun "$ADMIN@$HOST" true >/dev/null 2>&1 && r=0 || r=1; no "login as the deploy user" $r
  # Control: what the key must do still works.
  tun "gemma-tunnel@$HOST" "test llm-1-1.sock" && echo "ok    allowed: the link of the test folder" || bad=1
  rc=0
  timeout 8 ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -N -o ExitOnForwardFailure=yes \
    -R /var/lib/gemma-tunnel/test/llm-1-1.sock:/dev/null "gemma-tunnel@$HOST" >/dev/null 2>&1 || rc=$?
  [ $rc = 124 ] && echo "ok    allowed: a socket in its own folder" || { echo "FAIL  no socket in its own folder"; bad=1; }
  tun "gemma-tunnel@$HOST" "test llm-2-2.sock"
  return $bad
}

remove_all() {
  admin 'sudo pkill -u gemma-tunnel; sudo userdel -r gemma-tunnel; sudo rm -rf /var/lib/gemma-tunnel /usr/local/bin/gemma-tunnel-link'
  rm -f "$KEY" "$KEY.pub"
}

case "${1:-}" in
  install) install_all ;;
  test) test_all ;;
  remove) remove_all ;;
  *) sed -n '2,14p' "$0"; exit 2 ;;
esac
