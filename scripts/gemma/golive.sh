#!/usr/bin/env bash
# Switch the production agent to Gemma on gx10, or back (#2634).
#
#   golive.sh check      test Gemma, the tunnel and the key from the VM; no change
#   golive.sh on         check, save the present state, deploy the agent with Gemma
#   golive.sh answer     one answer of Gemma from the production agent container
#   golive.sh rollback [--now]   the saved agent image and LLM settings again
#                        (--now: also with an active call; that call loses its agent)
#
# It changes only its own lines in agent.env (LLM_MODEL, LOCAL_LLM_*) and one
# mount in the compose file, because other work also changes these files.
#
# After "on", no outside LLM can be used. "rollback" restores the state before
# "on". That state used an outside LLM (Kimi): get the approval of the project
# owner first. Without it, use `testmode.sh live off`: callers then hear that the
# AI is not available.
# This is the ONLY valid way back. The rollback in deploy-backend-gcp.sh restores an
# old image with the new settings, and that agent finds no AI at all. After
# "rollback", an agent deploy from main is refused until "on" is done again.
# "check" and "on" need Gemma and the tunnel (testmode.sh live on).
set -euo pipefail
HOST=${DEPLOY_HOST:-35.253.224.64}
USER_=${DEPLOY_USER:-johnny_lgitech_net}
KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
DIR=${GOLIVE_DIR:-/home/$USER_/remote-support}
DEPLOY=${GOLIVE_DEPLOY:-$(cd "$(dirname "$0")/.." && pwd)/deploy-backend-gcp.sh}
COMPOSE=docker-compose.prod.yml
SOCKDIR=/var/lib/gemma-tunnel/${GEMMA_TUNNEL_NAME:-live}   # tunnel-setup.sh
DOCKER=${GOLIVE_DOCKER:-docker}                # tests give a stand-in here
IMAGE=us-central1-docker.pkg.dev/hermes-458420/remote-support/agent
KEY_FILE=${GEMMA_HOME:-$HOME/rs-gemma}/api-key.env
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
vm() { ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=15 "$USER_@$HOST" "$@"; }

ACTIVE_SQL="select count(*) from sessions s where state = 'active' and exists (select 1 from session_participants p where p.session_id = s.id and p.role <> 'agent' and p.left_at is null)"
no_active_call() {
  local n
  n=$(echo "$ACTIVE_SQL" | vm "sudo $DOCKER compose -f $DIR/$COMPOSE exec -T postgres psql -U rs -d remote_support -At")
  [ "$n" = 0 ] || { echo "active calls: ${n:-the check failed}. Nothing changed." >&2; exit 1; }
}

check() {
  "$ROOT/scripts/gemma/gemma.sh" health
  # The key goes through stdin on both sides.
  ( source "$KEY_FILE"; printf 'header = "Authorization: Bearer %s"\n' "$VLLM_API_KEY" ) |
    vm "sudo curl -fsS -m 10 -K - --unix-socket '$SOCKDIR/llm.sock' http://gemma/v1/models >/dev/null"
  echo "tunnel: the VM reaches Gemma"
}

save_and_set() {
  vm "set -e; cd $DIR
      sudo cp -p agent.env agent.env.new; sudo cp -p $COMPOSE $COMPOSE.new
      sudo sed -i '\\#:/run/gemma:ro#d' $COMPOSE.new
      sudo sed -i 's|^\\( *\\)- agent_voice:/data/agent-voice\$|&\\n\\1- $SOCKDIR:/run/gemma:ro|' $COMPOSE.new
      [ \$(grep -c ':/run/gemma:ro' $COMPOSE.new) = 1 ] || { echo 'the mount does not fit in the compose file; nothing changed' >&2; sudo rm -f *.new; exit 1; }
      sudo $DOCKER compose -f $COMPOSE.new config -q
      sudo $DOCKER tag $IMAGE:latest $IMAGE:before-gemma"
  ( source "$KEY_FILE"
    printf '%s\n' LLM_MODEL=local:gemma LOCAL_LLM_URL=http://gemma/v1 \
      LOCAL_LLM_UDS=/run/gemma/llm.sock "LOCAL_LLM_API_KEY=$VLLM_API_KEY" ) |
    vm "set -e; cd $DIR
        sudo grep -E '^(LLM_MODEL|LOCAL_LLM_[A-Z_]+)=' agent.env | sudo tee gemma.saved-env.new >/dev/null || true
        sudo chmod 600 gemma.saved-env.new agent.env.new
        sudo sed -i -E '/^(LLM_MODEL|LOCAL_LLM_[A-Z_]+)=/d' agent.env.new
        [ -z \"\$(sudo tail -c1 agent.env.new)\" ] || echo | sudo tee -a agent.env.new >/dev/null
        sudo tee -a agent.env.new >/dev/null
        sudo mv gemma.saved-env.new gemma.saved-env
        sudo mv agent.env.new agent.env; sudo mv $COMPOSE.new $COMPOSE"
}

on() {
  [ -z "$(git -C "$ROOT" status --porcelain -- agent infra scripts)" ] || { echo "agent/, infra/ or scripts/ has local changes" >&2; exit 1; }
  # Not older than main: an old checkout would replace newer code. Not newer: a later
  # deploy from main would remove Gemma.
  git -C "$ROOT" fetch -q origin main
  [ "$(git -C "$ROOT" rev-parse HEAD)" = "$(git -C "$ROOT" rev-parse origin/main)" ] ||
    { echo "this checkout is not the newest main: merge, then pull" >&2; exit 1; }
  check
  no_active_call
  if vm "[ -e $DIR/gemma.saved-env ] && sudo grep -q '^LLM_MODEL=local:' $DIR/agent.env"; then
    echo "the settings are in place from an earlier try: deploy again"
  else
    save_and_set
  fi
  # NO_CALL_BEFORE_RESTART: the build takes minutes, so the deploy looks again.
  NO_CALL_BEFORE_RESTART=1 "$DEPLOY" agent && answer || {
    echo "NOT COMPLETE. Repeat 'golive.sh on', or go back with 'golive.sh rollback'." >&2; exit 1; }
}

# One answer of Gemma from inside the production agent container, with its real
# settings and the agent's own request path. No LiveKit, so no quota.
answer() {
  vm "sudo $DOCKER exec -i $(vm "sudo $DOCKER compose -f $DIR/$COMPOSE ps -q agent") python -" <<'PY'
import asyncio
import time

from livekit.agents import llm

from agent import models, vision_input
from agent.config import AgentSettings
from agent.prompts import compose_instructions
from agent.state import AgentMode


async def main():
    down = []
    guard = models.make_agent_llm(AgentSettings(), on_down=down.append)
    assert guard.model == "gemma", "Gemma is not configured"
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="system", content=compose_instructions(AgentMode.SOLO) + vision_input.NO_CAMERA_NOTE)
    ctx.add_message(role="user", content="There is a loose wire at the plug. Can I push it back in?")
    start, text = time.perf_counter(), ""
    async with guard.chat(chat_ctx=ctx) as stream:
        async for chunk in stream:
            text += (chunk.delta and chunk.delta.content) or ""
    await guard.aclose()
    print(f"agent container, {time.perf_counter() - start:.1f} s: {text}")
    assert not down and "not touch" in text.lower(), "no good answer"


asyncio.run(main())
PY
}

rollback() {
  [ "${1:-}" = --now ] || no_active_call
  vm "set -e; cd $DIR; [ -e gemma.saved-env ] || { echo 'no saved state' >&2; exit 1; }
      sudo $DOCKER image inspect $IMAGE:before-gemma >/dev/null
      sudo sed -i -E '/^(LLM_MODEL|LOCAL_LLM_[A-Z_]+)=/d' agent.env
      sudo cat gemma.saved-env | sudo tee -a agent.env >/dev/null
      sudo sed -i '\\#:/run/gemma:ro#d' $COMPOSE
      sudo $DOCKER tag $IMAGE:before-gemma $IMAGE:latest
      sudo $DOCKER compose -f $COMPOSE up -d --no-deps --force-recreate agent
      sudo rm gemma.saved-env
      sudo $DOCKER compose -f $COMPOSE ps agent
      echo \"rollback before-gemma \$(date -u +%Y-%m-%dT%H:%M:%SZ)\" | sudo tee deployed-agent.txt"
}

case "${1:-}" in
  check) check; no_active_call; echo "no active call" ;;
  on) on ;;
  answer) answer ;;
  rollback) rollback "${2:-}" ;;
  *) sed -n '2,21p' "$0"; exit 2 ;;
esac
