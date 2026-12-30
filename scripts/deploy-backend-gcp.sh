#!/usr/bin/env bash
# Build and deploy the backend to the production GCP VM (remote-support-vm).
#
# The image is built on the VM itself (it is linux/amd64; dev hosts may be
# arm64 without emulation), from a tarball of backend/ + infra/Dockerfile.backend,
# then only the backend container is recreated. Postgres, Caddy, and the agent
# workers are left running.
#
# Also ensures backend.env on the VM has these settings:
#   OPEN_CALLS_ENABLED=true, OPEN_CALL_RECORDING_ENABLED=true, PUBLIC_BASE_PATH=/livekit,
#   ENVIRONMENT=production (no SQL statements in the log)
#
# Usage: scripts/deploy-backend-gcp.sh [backend|agent]   (default: backend)
#   GOOGLE_MAPS_API_KEY / GOOGLE_MAPS_MAP_ID in the environment are written to
#   the VM's backend.env too (only when set).
#   agent: same flow for the support agent worker (agent/ + infra/Dockerfile.agent),
#          recreating only the `agent` container; no env changes.
# Order: deploy the agent first, then the backend. Roll back the backend first, then
#   the agent, never only the agent (docs/runbooks/agent-worker-down.md).
#   Exception: the release with the alert for a waiting caller (#2666). First the key,
#   then the backend, then the agent; roll back the agent first (docs/15-waiting-callers.md).
# An older image starts with a newer database only if it has the check in
#   backend/alembic/env.py. If not, undo the migration first (same runbook).
# Requires: plain SSH access to the VM (no gcloud sign-in). The VM uses OS Login;
#   the OS Login key ~/.ssh/google_compute_engine does not expire, and the user
#   needs passwordless sudo on the VM. The IP is the reserved static address
#   remote-support-vm-ip. Override with:
#     DEPLOY_HOST (default 35.253.224.64)
#     DEPLOY_USER (default johnny_lgitech_net)
#     DEPLOY_KEY  (default ~/.ssh/google_compute_engine)
#   DEPLOY_VIA=gcloud uses `gcloud compute ssh/scp` instead (needs a gcloud
#   login with access to project hermes-458420).
# Deploy record (#2409): the VM file <deploy dir>/deployed-<component>.txt has
#   the deployed commit ("+dirty" if the component had local changes) and the
#   time. After a backend deploy, the script starts the GitHub workflow
#   android-build with release=true for that commit. The Android build of that
#   mobile/ tree becomes the GitHub release (/releases/latest). ANDROID_RELEASE=0
#   skips this step. The step needs the gh CLI and a commit that is on GitHub.
# Database backup (#2633): a backend deploy first makes a dump on the VM and in the
#   bucket (scripts/db-backup/). DB_BACKUP=0 skips it.
set -euo pipefail

COMPONENT=${1:-backend}
case "$COMPONENT" in
  backend|agent) ;;
  *) echo "usage: $0 [backend|agent]" >&2; exit 2 ;;
esac

PROJECT=hermes-458420
ZONE=us-central1-a
VM=remote-support-vm
IMAGE=us-central1-docker.pkg.dev/hermes-458420/remote-support/$COMPONENT:latest
PUBLIC_URL=https://remotesupport.lgitech.net

DEPLOY_VIA=${DEPLOY_VIA:-ssh}
DEPLOY_HOST=${DEPLOY_HOST:-35.253.224.64}
DEPLOY_USER=${DEPLOY_USER:-johnny_lgitech_net}
DEPLOY_KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
SSH_OPTS=(-i "$DEPLOY_KEY" -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20)
case "$DEPLOY_VIA" in
  ssh) ;;
  gcloud) GCLOUD=${GCLOUD:-$(command -v gcloud || echo "$HOME/google-cloud-sdk/bin/gcloud")} ;;
  *) echo "DEPLOY_VIA must be ssh or gcloud" >&2; exit 2 ;;
esac
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DEPLOY_COMMIT=$(git -C "$ROOT" rev-parse HEAD)
DEPLOY_DIRTY=""
[ -z "$(git -C "$ROOT" status --porcelain -- "$COMPONENT" "infra/Dockerfile.$COMPONENT")" ] || DEPLOY_DIRTY="+dirty"
TARBALL=$(mktemp --suffix=.tgz)
trap 'rm -f "$TARBALL"' EXIT

# Run a command on the VM.
gssh() {
  if [ "$DEPLOY_VIA" = gcloud ]; then
    "$GCLOUD" compute ssh "$VM" --project "$PROJECT" --zone "$ZONE" --command "$1"
  else
    # shellcheck disable=SC2029  # the command is built locally on purpose
    ssh "${SSH_OPTS[@]}" "$DEPLOY_USER@$DEPLOY_HOST" "$1"
  fi
}
# Copy a local file to a path on the VM.
gscp() {
  if [ "$DEPLOY_VIA" = gcloud ]; then
    "$GCLOUD" compute scp "$1" "$VM:$2" --project "$PROJECT" --zone "$ZONE"
  else
    scp -q "${SSH_OPTS[@]}" "$1" "$DEPLOY_USER@$DEPLOY_HOST:$2"
  fi
}

# An agent with the Gemma code (#2634) refuses each outside AI model. With the old
# settings on the VM, callers would only hear that the AI is not available.
if [ "$COMPONENT" = agent ] && [ -f "$ROOT/agent/agent/gemma.py" ]; then
  # shellcheck disable=SC2016  # the VM expands this
  found=0
  gssh 'sudo grep -q "^LLM_MODEL=local:" "$(dirname "$(sudo find /home /root -maxdepth 3 -name docker-compose.prod.yml -path "*remote-support*" | head -1)")/agent.env"' || found=$?
  if [ "$found" -gt 1 ]; then  # 1: no such line. More: ssh or grep did not work.
    echo "STOPPED: nothing was changed. agent.env on the VM could not be read (exit $found). Try again." >&2
    exit 1
  fi
  if [ "$found" = 1 ]; then
    cat >&2 <<'MSG'
REFUSED: nothing was changed.
This code uses our own Gemma, but agent.env on the VM has no "LLM_MODEL=local:" line.
After this deploy, callers would have no AI. Do one of these:
  - Switch production to Gemma:  scripts/gemma/golive.sh on   (guide: docs/14-gemma.md)
  - Production must stay on the old AI (after golive.sh rollback): do not deploy the
    agent from this code. Ask the owner of work item #2634.
MSG
    exit 1
  fi
fi

echo "==> Packaging $COMPONENT source"
tar -C "$ROOT" -czf "$TARBALL" \
  --exclude="$COMPONENT/.venv" --exclude="$COMPONENT/.env" --exclude='__pycache__' \
  --exclude='.mypy_cache' --exclude='.ruff_cache' --exclude='.pytest_cache' \
  --exclude='*.egg-info' \
  "$COMPONENT" "infra/Dockerfile.$COMPONENT"

echo "==> Copying to $VM (via $DEPLOY_VIA)"
gscp "$TARBALL" /tmp/rs-src.tgz

echo "==> Building image and restarting $COMPONENT on $VM"
# Optional settings passed through from the deploying shell, e.g.
#   GOOGLE_MAPS_API_KEY=AIza... scripts/deploy-backend-gcp.sh
EXTRA_ENV=""
for name in GOOGLE_MAPS_API_KEY GOOGLE_MAPS_MAP_ID; do
  if [ -n "${!name:-}" ]; then
    case "${!name}" in *[!A-Za-z0-9_-]*) echo "$name has unexpected characters" >&2; exit 1 ;; esac
    EXTRA_ENV="$EXTRA_ENV $name=${!name}"
  fi
done

gssh "$(cat <<EOF
set -euo pipefail
DEPLOY_DIR=\$(dirname "\$(sudo find /home /root -maxdepth 3 -name docker-compose.prod.yml -path '*remote-support*' | head -1)")
[ -n "\$DEPLOY_DIR" ] && [ "\$DEPLOY_DIR" != . ] || { echo "deploy dir not found" >&2; exit 1; }
echo "deploy dir: \$DEPLOY_DIR"
rm -rf /tmp/rs-src && mkdir -p /tmp/rs-src && tar -C /tmp/rs-src -xzf /tmp/rs-src.tgz
# Keep the running image and env for rollback. NOT for the agent after
# scripts/gemma/golive.sh on: there, only "golive.sh rollback" is valid (#2634).
#   sudo docker tag ${IMAGE%:*}:rollback $IMAGE && cp $COMPONENT.env.rollback $COMPONENT.env
#   sudo docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate $COMPONENT
sudo docker tag $IMAGE ${IMAGE%:*}:rollback
sudo cp "\$DEPLOY_DIR/$COMPONENT.env" "\$DEPLOY_DIR/$COMPONENT.env.rollback"
sudo docker build -q -t $IMAGE -f /tmp/rs-src/infra/Dockerfile.$COMPONENT /tmp/rs-src/$COMPONENT
[ "$COMPONENT" = backend ] && for kv in OPEN_CALLS_ENABLED=true OPEN_CALL_RECORDING_ENABLED=true PUBLIC_BASE_PATH=/livekit ENVIRONMENT=production $EXTRA_ENV; do
  key=\${kv%%=*}
  if sudo grep -q "^\$key=" "\$DEPLOY_DIR/backend.env"; then
    sudo sed -i "s|^\$key=.*|\$kv|" "\$DEPLOY_DIR/backend.env"
  else
    echo "\$kv" | sudo tee -a "\$DEPLOY_DIR/backend.env" >/dev/null
  fi
done
cd "\$DEPLOY_DIR"
# The backend runs the migrations at its start, so save the database first (#2633).
# A failed backup stops the deploy; the running containers stay as they are.
if [ "$COMPONENT" = backend ] && [ "${DB_BACKUP:-1}" = 1 ]; then
  sudo /usr/local/sbin/rs-db-backup backup pre-deploy
fi
if [ "${NO_CALL_BEFORE_RESTART:-}" = 1 ]; then
  n=\$(echo "select count(*) from sessions s where state = 'active' and exists (select 1 from session_participants p where p.session_id = s.id and p.role <> 'agent' and p.left_at is null)" |
    sudo docker compose -f docker-compose.prod.yml exec -T postgres psql -U rs -d remote_support -At)
  [ "\$n" = 0 ] || { echo "a call started during the build (\$n active): the $COMPONENT was not restarted" >&2; exit 1; }
fi
sudo docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate $COMPONENT
if [ "$COMPONENT" = backend ]; then
  for i in \$(seq 1 30); do
    sudo docker compose -f docker-compose.prod.yml ps backend | grep -q healthy && break
    sleep 2
  done
else
  # The agent has no healthcheck; wait for it to register with LiveKit.
  for i in \$(seq 1 30); do
    sudo docker compose -f docker-compose.prod.yml logs --since 2m agent 2>&1 | grep -q "registered worker" && break
    sleep 2
  done
  sudo docker compose -f docker-compose.prod.yml logs --since 2m agent 2>&1 | grep "registered worker" | tail -1 | cut -c1-200
fi
sudo docker compose -f docker-compose.prod.yml ps $COMPONENT
echo "$DEPLOY_COMMIT$DEPLOY_DIRTY \$(date -u +%Y-%m-%dT%H:%M:%SZ)" | sudo tee "\$DEPLOY_DIR/deployed-$COMPONENT.txt"
rm -rf /tmp/rs-src /tmp/rs-src.tgz
EOF
)"

[ "$COMPONENT" = agent ] && exit 0

echo "==> Smoke test"
curl -fsS "$PUBLIC_URL/healthz" && echo
curl -fsS -o /dev/null -w "GET /livekit/ -> %{http_code}\n" "$PUBLIC_URL/livekit/"
curl -fsS "$PUBLIC_URL/livekit/v1/calls/deploy-check" && echo

# Make the Android build of the deployed commit the GitHub release (#2409).
# A failure here does not fail the deploy.
if [ "${ANDROID_RELEASE:-1}" != 1 ]; then
  echo "==> Android release: skipped (ANDROID_RELEASE=${ANDROID_RELEASE})"
elif ! command -v gh >/dev/null; then
  echo "==> Android release: skipped (no gh CLI). Run: gh workflow run android-build.yml -f commit=$DEPLOY_COMMIT -f release=true" >&2
elif [ -z "$(git -C "$ROOT" branch -r --contains "$DEPLOY_COMMIT" 2>/dev/null)" ]; then
  echo "==> Android release: skipped ($DEPLOY_COMMIT is not on GitHub). Push it, then run: gh workflow run android-build.yml -f commit=$DEPLOY_COMMIT -f release=true" >&2
else
  [ -z "$(git -C "$ROOT" status --porcelain -- mobile)" ] || echo "warning: mobile/ has local changes; the release APK is built from $DEPLOY_COMMIT" >&2
  echo "==> Android release: start workflow android-build for $DEPLOY_COMMIT"
  gh workflow run android-build.yml --repo jcl5m1/RemoteSupportLiveKit --ref main \
    -f commit="$DEPLOY_COMMIT" -f release=true \
    || echo "warning: could not start the android-build workflow" >&2
fi
