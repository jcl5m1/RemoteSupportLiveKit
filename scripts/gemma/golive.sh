#!/usr/bin/env bash
# Switch the production agent to Gemma on gx10, or back (#2634).
#
#   golive.sh check      test Gemma, the tunnel and the key from the VM; no change
#   golive.sh on         check, save the present state, deploy the agent with Gemma
#   golive.sh rollback   restore the saved image, agent.env and compose file
#
# After "on", no outside LLM can be used. "rollback" restores the state before
# "on". That state used an outside LLM (Kimi): get the approval of the project
# owner first. Without it, use `testmode.sh stop`: callers then hear that the AI
# is not available.
# "check" and "on" need AI test mode (testmode.sh start).
set -euo pipefail
HOST=${DEPLOY_HOST:-35.253.224.64}
USER_=${DEPLOY_USER:-johnny_lgitech_net}
KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
DIR=/home/$USER_/remote-support
IMAGE=us-central1-docker.pkg.dev/hermes-458420/remote-support/agent
KEY_FILE=${GEMMA_HOME:-$HOME/rs-gemma}/api-key.env
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
vm() { ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=15 "$USER_@$HOST" "$@"; }

check() {
  "$ROOT/scripts/gemma/gemma.sh" health
  # The key goes through stdin on both sides.
  ( source "$KEY_FILE"; printf 'header = "Authorization: Bearer %s"\n' "$VLLM_API_KEY" ) |
    vm "curl -fsS -m 10 -K - --unix-socket '$DIR/gemma-tunnel/llm.sock' http://gemma/v1/models >/dev/null"
  echo "tunnel: the VM reaches Gemma"
}

on() {
  [ -z "$(git -C "$ROOT" status --porcelain -- agent infra)" ] || { echo "agent/ or infra/ has local changes" >&2; exit 1; }
  check
  grep -q gemma-tunnel "$ROOT/infra/docker-compose.prod.yml"
  # The VM compose file must differ from the new one only by the Gemma mount.
  vm "cat $DIR/docker-compose.prod.yml" | diff - "$ROOT/infra/docker-compose.prod.yml" || true
  vm "set -e; cd $DIR; [ ! -e agent.env.before-gemma ] || { echo 'a saved state exists: gemma is on, or run rollback' >&2; exit 1; }
      sudo cp -p agent.env agent.env.before-gemma
      sudo cp -p docker-compose.prod.yml docker-compose.prod.yml.before-gemma
      sudo docker tag $IMAGE:latest $IMAGE:before-gemma
      sudo tee docker-compose.prod.yml >/dev/null" <"$ROOT/infra/docker-compose.prod.yml"
  ( source "$KEY_FILE"
    printf '%s\n' LLM_MODEL=local:gemma LOCAL_LLM_URL=http://gemma/v1 \
      LOCAL_LLM_UDS=/run/gemma/llm.sock "LOCAL_LLM_API_KEY=$VLLM_API_KEY" ) |
    vm "set -e; cd $DIR; sudo sed -i -E '/^(LLM_MODEL|LOCAL_LLM_[A-Z_]+)=/d' agent.env
        sudo tee -a agent.env >/dev/null; sudo chmod 600 agent.env"
  "$ROOT/scripts/deploy-backend-gcp.sh" agent
  # Same check from inside the agent container, with the real settings.
  vm "sudo docker exec -i $(vm "sudo docker compose -f $DIR/docker-compose.prod.yml ps -q agent") python -" <<'PY'
import asyncio
from agent import models
from agent.config import AgentSettings

async def main():
    llm = models.make_agent_llm(AgentSettings())
    assert llm.model == "gemma", "Gemma is not configured"
    await llm._probe()
    print("agent container: Gemma answers")

asyncio.run(main())
PY
}

rollback() {
  vm "set -e; cd $DIR; [ -e agent.env.before-gemma ] || { echo 'no saved state' >&2; exit 1; }
      sudo mv agent.env.before-gemma agent.env
      sudo mv docker-compose.prod.yml.before-gemma docker-compose.prod.yml
      sudo docker tag $IMAGE:before-gemma $IMAGE:latest
      sudo docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate agent
      sudo docker compose -f docker-compose.prod.yml ps agent
      echo \"rollback before-gemma \$(date -u +%Y-%m-%dT%H:%M:%SZ)\" | sudo tee deployed-agent.txt"
}

case "${1:-}" in
  check) check ;;
  on) on ;;
  rollback) rollback ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
