#!/usr/bin/env bash
# Switch the production agent to Gemma on gx10, or back (#2634).
#
#   golive.sh check      test Gemma, the tunnel and the key from the VM; no change
#   golive.sh on         check, save the present state, deploy the agent with Gemma
#   golive.sh answer     one answer of Gemma from the production agent container
#   golive.sh rollback [--now] [--keep-backend]
#                        the saved agent image and LLM settings again
#       --now            also with an active call; that call loses its agent
#       --keep-backend   also when the backend is newer than the saved agent. Else it
#                        stops: roll back the backend first.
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
BACKEND=${IMAGE%/agent}/backend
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

# Where production is now. An SSH error must never look like "not saved yet": the
# Gemma settings would then replace the saved state, and no rollback is possible.
#   fresh: old AI, nothing saved      saved: old AI, state saved (a stopped on/rollback)
#   on: Gemma, state saved            lost: Gemma, but no saved state
state() {
  vm "sudo sh -c 'cd $DIR && [ -r agent.env ] || exit 1
      if grep -q ^LLM_MODEL=local: agent.env; then
        if [ -e gemma.saved-env ]; then echo on; else echo lost; fi
      elif [ -e gemma.saved-env ]; then echo saved; else echo fresh; fi'"
}

# Keep the images of the agent and the backend that work together now. Only for
# "fresh", and the VM looks again itself.
save_images() {
  vm "set -e; cd $DIR
      if sudo test -e gemma.saved-env || sudo grep -q '^LLM_MODEL=local:' agent.env; then
        echo 'a state is saved already; nothing changed' >&2; exit 1; fi
      id=\$(sudo $DOCKER compose -f $COMPOSE ps -q backend); [ -n \"\$id\" ]
      img=\$(sudo $DOCKER inspect -f '{{.Image}}' \$id); [ -n \"\$img\" ]
      sudo $DOCKER tag \$img $BACKEND:before-gemma
      sudo $DOCKER tag $IMAGE:latest $IMAGE:before-gemma
      if [ -e deployed-agent.txt ]; then sudo cp deployed-agent.txt gemma.saved-commit
      else echo unknown | sudo tee gemma.saved-commit >/dev/null; fi"
}

set_gemma() {
  vm "set -e; cd $DIR
      sudo cp -p agent.env agent.env.new; sudo cp -p $COMPOSE $COMPOSE.new
      sudo sed -i '\\#:/run/gemma:ro#d' $COMPOSE.new
      sudo sed -i 's|^\\( *\\)- agent_voice:/data/agent-voice\$|&\\n\\1- $SOCKDIR:/run/gemma:ro|' $COMPOSE.new
      [ \$(grep -c ':/run/gemma:ro' $COMPOSE.new) = 1 ] || { echo 'the mount does not fit in the compose file; nothing changed' >&2; sudo rm -f *.new; exit 1; }
      sudo $DOCKER compose -f $COMPOSE.new config -q"
  ( source "$KEY_FILE"
    printf '%s\n' LLM_MODEL=local:gemma LOCAL_LLM_URL=http://gemma/v1 \
      LOCAL_LLM_UDS=/run/gemma/llm.sock "LOCAL_LLM_API_KEY=$VLLM_API_KEY" ) |
    vm "set -e; cd $DIR
        if ! sudo test -e gemma.saved-env; then
          if sudo grep -q '^LLM_MODEL=local:' agent.env; then echo 'Gemma is set; not saved' >&2; exit 1; fi
          sudo grep -E '^(LLM_MODEL|LOCAL_LLM_[A-Z_]+)=' agent.env | sudo tee gemma.saved-env.new >/dev/null || true
          sudo chmod 600 gemma.saved-env.new
          sudo mv gemma.saved-env.new gemma.saved-env
        fi
        sudo chmod 600 agent.env.new
        sudo sed -i -E '/^(LLM_MODEL|LOCAL_LLM_[A-Z_]+)=/d' agent.env.new
        [ -z \"\$(sudo tail -c1 agent.env.new)\" ] || echo | sudo tee -a agent.env.new >/dev/null
        sudo tee -a agent.env.new >/dev/null
        sudo mv $COMPOSE.new $COMPOSE; sudo mv agent.env.new agent.env"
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
  local st
  st=$(state) || { echo "the VM did not tell its state. Nothing changed. Try again." >&2; exit 1; }
  case "$st" in
    fresh) save_images; set_gemma ;;
    saved) echo "the state before Gemma is saved from an earlier try: only the settings"; set_gemma ;;
    on) echo "the settings are in place from an earlier try: deploy again" ;;
    lost) echo "Gemma is on, but there is no saved state. Use a normal agent deploy." >&2; exit 1 ;;
    *) echo "unknown state '$st' of the VM. Nothing changed." >&2; exit 1 ;;
  esac
  # NO_CALL_BEFORE_RESTART: the build takes minutes, so the deploy looks again.
  NO_CALL_BEFORE_RESTART=1 "$DEPLOY" agent && answer || {
    echo "NOT COMPLETE. Repeat 'golive.sh on', or go back with 'golive.sh rollback'." >&2; exit 1; }
}

# One answer of Gemma from inside the production agent container, with its real
# settings and the agent's own request path. No LiveKit, so no quota.
answer() {
  local id
  id=$(vm "sudo $DOCKER compose -f $DIR/$COMPOSE ps -q agent") && [ -n "$id" ] ||
    { echo "the agent container was not found" >&2; return 1; }
  vm "sudo $DOCKER exec -i $id python -" <<'PY'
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
    assert not down and "this can be risky" in text.lower(), "no good answer"


asyncio.run(main())
PY
}

rollback() {
  local now="" keep="" a info saved same
  for a in "$@"; do
    case "$a" in
      --now) now=1 ;;
      --keep-backend) keep=1 ;;
      *) echo "unknown option: $a" >&2; exit 2 ;;
    esac
  done
  [ -n "$now" ] || no_active_call
  info=$(vm "set -e; cd $DIR; sudo test -e gemma.saved-env || { echo 'no saved state' >&2; exit 1; }
      sudo $DOCKER image inspect $IMAGE:before-gemma >/dev/null
      id=\$(sudo $DOCKER compose -f $COMPOSE ps -q backend); run=; old=
      [ -z \"\$id\" ] || run=\$(sudo $DOCKER inspect -f '{{.Image}}' \$id) || run=
      old=\$(sudo $DOCKER image inspect -f '{{.Id}}' $BACKEND:before-gemma) || old=
      if [ -n \"\$run\" ] && [ \"\$run\" = \"\$old\" ]; then echo same; else echo newer; fi
      cat gemma.saved-commit 2>/dev/null || echo unknown") ||
    { echo "Nothing changed." >&2; exit 1; }
  same=$(head -1 <<<"$info"); saved=$(sed -n 2p <<<"$info")
  echo "The agent goes back to commit $saved. Each later fix of the agent is lost." >&2
  if [ "$same" != same ] && [ -z "$keep" ]; then
    cat >&2 <<MSG
STOPPED: nothing changed. The backend is not the one that worked with this old agent.
A new backend with an old agent can fail: for example, it keeps each supporter without
sign-in silent when the agent sends no heartbeat. Roll back the backend first. On the VM:
  cd $DIR
  sudo docker tag $BACKEND:before-gemma $BACKEND:latest
  sudo docker compose -f $COMPOSE up -d --no-deps --force-recreate backend
Was there a database migration? The old image possibly does not start. Before that, read
"Rollback after a database migration" in docs/runbooks/agent-worker-down.md.
Then repeat this command. To keep the new backend: add --keep-backend.
MSG
    exit 1
  fi
  vm "set -e; cd $DIR
      sudo sed -i -E '/^(LLM_MODEL|LOCAL_LLM_[A-Z_]+)=/d' agent.env
      sudo cat gemma.saved-env | sudo tee -a agent.env >/dev/null
      sudo sed -i '\\#:/run/gemma:ro#d' $COMPOSE
      sudo $DOCKER tag $IMAGE:before-gemma $IMAGE:latest
      sudo $DOCKER compose -f $COMPOSE up -d --no-deps --force-recreate agent
      sudo rm gemma.saved-env; sudo rm -f gemma.saved-commit
      sudo $DOCKER compose -f $COMPOSE ps agent
      echo \"rollback before-gemma \$(date -u +%Y-%m-%dT%H:%M:%SZ)\" | sudo tee deployed-agent.txt"
}

case "${1:-}" in
  check) check; no_active_call; echo "no active call" ;;
  on) on ;;
  answer) answer ;;
  rollback) shift; rollback "$@" ;;
  *) sed -n '2,24p' "$0"; exit 2 ;;
esac
