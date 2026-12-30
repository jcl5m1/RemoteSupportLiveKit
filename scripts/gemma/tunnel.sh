#!/usr/bin/env bash
# Tunnel from the production VM to Gemma on this machine (#2634).
#
# This machine opens the SSH connection. On the VM, the end of the tunnel is a
# Unix socket (mode 600) in a folder that only the agent container mounts. No
# TCP port is open for Gemma, on the VM or here.
# Runs in the foreground; rs-gemma-tunnel.service restarts it.
set -euo pipefail
HOST=${DEPLOY_HOST:-35.253.224.64}
USER_=${DEPLOY_USER:-johnny_lgitech_net}
KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
PORT=${GEMMA_PORT:-8420}
DIR=${GEMMA_REMOTE_DIR:-/home/$USER_/remote-support/gemma-tunnel}
OPTS=(-i "$KEY" -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10)

# sshd does not replace an old socket file (StreamLocalBindUnlink=no).
ssh "${OPTS[@]}" "$USER_@$HOST" "install -d -m 700 '$DIR' && rm -f '$DIR/llm.sock'"
exec ssh "${OPTS[@]}" -N -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=5 -o ServerAliveCountMax=3 \
  -R "$DIR/llm.sock:127.0.0.1:$PORT" "$USER_@$HOST"
