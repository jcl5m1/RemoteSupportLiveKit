#!/usr/bin/env bash
# Deploy our own call recorder (recorder/, #2635) to the production VM, or
# change its mode. Runbook: docs/runbooks/recorder.md
#
#   scripts/deploy-recorder-gcp.sh                build and start the recorder
#   scripts/deploy-recorder-gcp.sh mode           show the mode
#   scripts/deploy-recorder-gcp.sh mode cloud     LiveKit egress records (default)
#   scripts/deploy-recorder-gcp.sh mode both      both record, for a comparison
#   scripts/deploy-recorder-gcp.sh mode own       the recorder records, LiveKit is the fallback
#
# A change of the mode restarts the backend. It refuses if a call is active;
# FORCE=1 skips this check. Needs the same SSH access as deploy-backend-gcp.sh.
set -euo pipefail

HOST=${DEPLOY_USER:-johnny_lgitech_net}@${DEPLOY_HOST:-35.253.224.64}
SSH=(-i "${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}" -o BatchMode=yes -o ConnectTimeout=20)
ROOT=$(cd "$(dirname "$0")/.." && pwd)
IMAGE=us-central1-docker.pkg.dev/hermes-458420/remote-support/recorder
DIR=remote-support

vm() { ssh "${SSH[@]}" "$HOST" "set -euo pipefail; cd $DIR; $1"; }

if [ "${1:-}" = mode ]; then
  mode=${2:-}
  if [ -z "$mode" ]; then
    vm "sudo grep '^RECORDER_MODE=' backend.env || echo 'RECORDER_MODE=cloud (default)'"
    exit 0
  fi
  case "$mode" in cloud|both|own) ;; *) echo "mode: cloud, both or own" >&2; exit 2 ;; esac
  active=$(vm "sudo docker exec remote-support-postgres-1 psql -U rs -d remote_support -At -c \
    \"SELECT count(*) FROM sessions s WHERE state = 'active' AND EXISTS (SELECT 1 FROM session_participants p \
      WHERE p.session_id = s.id AND p.role <> 'agent' AND p.left_at IS NULL)\"")
  if [ "$active" != 0 ] && [ "${FORCE:-0}" != 1 ]; then
    echo "$active call(s) active. Try again later." >&2
    exit 1
  fi
  if [ "$mode" != cloud ]; then
    vm "sudo docker ps --filter name=remote-support-recorder-1 --filter status=running -q | grep -q ." ||
      { echo "the recorder does not run; deploy it first" >&2; exit 1; }
  fi
  vm "sudo sed -i '/^RECORDER_MODE=/d' backend.env
    echo 'RECORDER_MODE=$mode' | sudo tee -a backend.env
    sudo docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate backend
    for i in \$(seq 1 30); do
      sudo docker compose -f docker-compose.prod.yml ps backend | grep -q '(healthy)' && exit 0
      sleep 2
    done
    echo 'the backend is not healthy' >&2; exit 1"
  exit 0
fi
[ $# = 0 ] || { sed -n '2,14p' "$0"; exit 2; }

commit=$(git -C "$ROOT" rev-parse HEAD)
[ -z "$(git -C "$ROOT" status --porcelain -- recorder infra/Dockerfile.recorder infra/docker-compose.recorder.yml)" ] || commit+="+dirty"
"$ROOT/recorder/build.sh" amd64
tar -C "$ROOT" -cz recorder/bin/recorder recorder/mux.py recorder/requirements.txt recorder/.dockerignore \
  infra/Dockerfile.recorder infra/docker-compose.recorder.yml |
  ssh "${SSH[@]}" "$HOST" "rm -rf /tmp/rs-rec && mkdir /tmp/rs-rec && tar -C /tmp/rs-rec -xz"
vm "
  # Rollback: docker tag $IMAGE:rollback $IMAGE:latest, then the 'up' command below.
  ! sudo docker image inspect $IMAGE:latest >/dev/null 2>&1 || sudo docker tag $IMAGE:latest $IMAGE:rollback
  sudo docker build -q -t $IMAGE:latest -f /tmp/rs-rec/infra/Dockerfile.recorder /tmp/rs-rec/recorder
  cp /tmp/rs-rec/infra/docker-compose.recorder.yml .
  sudo sh -c 'umask 077; grep ^SERVICE_API_KEY= backend.env > recorder.env'
  sudo docker compose -f docker-compose.prod.yml -f docker-compose.recorder.yml up -d --no-deps --force-recreate recorder
  echo '$commit' \$(date -u +%Y-%m-%dT%H:%M:%SZ) | sudo tee deployed-recorder.txt
  rm -rf /tmp/rs-rec
  sleep 8
  test \"\$(sudo docker inspect -f '{{.State.Status}} {{.RestartCount}}' remote-support-recorder-1)\" = 'running 0'
  sudo docker logs --tail 5 remote-support-recorder-1
"
echo "recorder deployed"
