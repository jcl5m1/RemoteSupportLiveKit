#!/usr/bin/env bash
# Tunnel from the production VM to Gemma on this machine (#2634).
#
# This machine opens the SSH connection, with its own key and as its own VM user
# (tunnel-setup.sh): that user has no shell, no groups and no other rights. Both
# ends are Unix sockets, so no TCP port is open for Gemma, on the VM or here.
# Runs in the foreground; testmode.sh restarts it.
set -euo pipefail
HOST=${DEPLOY_HOST:-35.253.224.64}
KEY=${GEMMA_TUNNEL_KEY:-${GEMMA_HOME:-$HOME/rs-gemma}/tunnel_ed25519}
LOCAL=${GEMMA_SOCK:-${GEMMA_HOME:-$HOME/rs-gemma}/run/llm.sock}
NAME=${GEMMA_TUNNEL_NAME:-live}   # live, or test: a folder that production does not use
DIR=/var/lib/gemma-tunnel/$NAME
OPTS=(-i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10)

# Each tunnel has its own socket file, and llm.sock is a link to the newest one.
# After a reset of this machine, the old session lives on the VM for some
# minutes. When it ends, sshd deletes its own socket file, not the new one.
# The forced command of the key makes the link; it accepts only these two words.
SOCK=llm-$(date +%s)-$$.sock
ssh "${OPTS[@]}" "gemma-tunnel@$HOST" "$NAME $SOCK"
# For the alarm about gaps (alarm.sh). testmode.sh writes the "down" line.
echo "up $(date +%s)" >>"${GEMMA_TUNNEL_LOG:-/dev/null}"
exec ssh "${OPTS[@]}" -N -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=5 -o ServerAliveCountMax=3 \
  -R "$DIR/$SOCK:$LOCAL" "gemma-tunnel@$HOST"
