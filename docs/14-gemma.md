# 14 — Gemma for the production agent (#2634)

The AI of the support agent is Gemma 4 on our own machine, gx10. No production
path can call an outside LLM. Speech to text and text to speech stay on LiveKit
Cloud Inference.

## Design

```
caller -- LiveKit Cloud -- agent worker (production VM)
                             | Unix socket /run/gemma/llm.sock (mode 600)
                             | SSH tunnel, opened by gx10
                           vLLM on gx10, 127.0.0.1:8420, API key
```

**The worker stays on the VM. Only the model is on gx10.** The other option was
the full worker on gx10 with a standby worker on the VM.

| | Worker on the VM (chosen) | Worker on gx10 |
|---|---|---|
| gx10 off before a call | The worker speaks the message | LiveKit must select the standby |
| gx10 off during a call | The same worker speaks the message and keeps the context | LiveKit needs about 15 s to see the loss. A new worker starts without the context. |
| Two workers with one name | Not necessary | LiveKit has no priority between workers. It selects an available one, so the standby needs a health check of gx10. |
| Secrets on gx10 | Gemma key only | LiveKit keys and the service key |
| Delay | Measured from a container on the VM through the tunnel: 140 to 215 ms with a new connection for each request | Speech services are remote |

## When Gemma does not answer

`agent/agent/gemma.py`. No first token in 4 s (`LLM_FIRST_TOKEN_SECONDS`), or a
connection error:

1. The caller hears: "The AI assistant is not available right now. A support
   person can still help you in this call. I will tell you when the assistant is
   back." Later turns get a short message without a wait.
2. The failure log gets `agent_error`, component `llm`, code `down:<error>`.
3. The worker asks for one token each 5 s. When Gemma answers, the caller hears
   "The AI assistant is back."

A wrong setting (an outside model ID, an outside address) also gives the message.

## Security

- vLLM listens on 127.0.0.1 and refuses `/v1` requests without the key. The key
  is in `~/rs-gemma/api-key.env` (mode 600) and in the VM's `agent.env`.
- On the VM, the tunnel ends in a Unix socket, not in a TCP port. Only the
  deploy user and root can open it. The agent container mounts the folder.
- The server works offline (`HF_HUB_OFFLINE`), sends no statistics and does not
  log requests.

## Model

`nvidia/Gemma-4-26B-A4B-NVFP4`: Gemma 4 26B with 3.8B active parameters, 4-bit
weights, Apache 2.0, text and pictures. It uses 23 GB of GPU memory and starts in
45 s to 2 min. Thinking is off. Gemma otherwise writes its thoughts before the
answer.

## AI test mode (on gx10)

Gemma does not run all the time, because the GPU is shared with the model team.
Outside test mode, callers hear that the AI is not available.

```bash
scripts/gemma/gemma.sh setup        # one time: environment, weights, key
scripts/gemma/testmode.sh start     # lease, GPU slot, server, check, tunnel
scripts/gemma/testmode.sh status
scripts/gemma/testmode.sh stop
```

It ends by itself after 30 minutes without use, after 170 minutes in total, or
when another agent asks for the GPU (`wl yield gpu-gx10-645d`). It never stops a
job of another agent: when the GPU is in use, `start` fails.

### Live mode: Gemma for real callers

```bash
scripts/gemma/testmode.sh live on              # from the main checkout
scripts/gemma/testmode.sh live pause 60        # agreed window for a large job
scripts/gemma/testmode.sh live resume          # earlier than planned
scripts/gemma/testmode.sh live off             # also removes the units
scripts/gemma/alarm-remote.sh install 28palomas-rtx3090
scripts/gemma/alarm-remote.sh remove 28palomas-rtx3090
```

- **Priority:** the unit `rs-gemma-live.service` runs `heavy --prio prod`. heavy and
  its pressure governor never pause it. The self-heal loop only sends messages.
  When memory is critical, the health monitor stops other jobs first. A job with
  prio prod is its last but one choice, and then systemd starts Gemma again.
- **Slot:** Gemma has its own class (`rs-gemma`), not the `gpu` slot. A job of
  about 55 to 60 GiB can run beside it (less when other jobs run). A larger job needs an agreed window (`live pause`).
- **Restart:** after a crash, when Gemma does not answer 4 checks in a row, and at
  boot (user unit with linger). Before the start it waits for 30 GiB of free
  memory. heavy counts the GPU memory (#2736), but it does not limit it.
- **Alarm:** `alarm.sh` on gx10 asks for one token from the production server every
  3 minutes. `alarm-remote.sh` on 28palomas looks every 5 minutes if gx10 and that
  check are alive. Thus an alarm also comes when all of gx10 is off.
- **Load:** 1 to 4 calls at the same time have the same delay. With 6 to 8, the
  first sentence is up to 3 s later. With 12, the first replies fail.

What the caller hears in special cases:

- **gx10 restarts during a call:** the message, within about 4 s after the next
  question. In live mode Gemma starts by itself, and callers hear that the AI is back.
- **An agreed window** (`live pause`): the message for all of that time. Human
  support continues.

## The hidden plan before each answer

`agent/agent/plan.py`: a short request (about 0.5 s) finds the danger and the
necessary action. The answer then gets the rule for it. When this request fails or
takes longer than 1.2 s, the answer gets all rules in one text. The plan is not
spoken and not stored.

## Go-live and rollback

Take `wl lease rs-prod-deploy` first. `golive.sh` changes only its own lines in
`agent.env` and one mount in the compose file. It stops when a call is active, or
when this commit is not in main. Merge to main and run `golive.sh on` immediately
after it: an agent deploy from main between the two steps leaves callers without
an AI. After it, a normal agent deploy keeps the settings.

```bash
scripts/gemma/testmode.sh live on
scripts/gemma/golive.sh check       # Gemma, tunnel, key, no active call; no change
scripts/gemma/golive.sh on
scripts/gemma/golive.sh answer      # one answer from the production container
scripts/gemma/alarm-remote.sh install 28palomas-rtx3090
scripts/gemma/golive.sh rollback    # Kimi again (--now: also with an active call)
```

`rollback` uses the agent image from before `on`. That state used Kimi, an outside
LLM. Without the approval for that, use `testmode.sh live off`.

## Camera and safety test

Production does not use the camera (`AGENT_VISION=false`). The agent then says
that it can not see the camera. With `AGENT_VISION=true`, each caller turn has the
newest picture. The prompt (`agent/agent/vision_input.py`) is one step: say only
what is clear, else ask for one camera movement.

`scripts/gemma/eval.py` measures this with 84 synthetic cases. Run it after each
change of the prompt or the model. Use the `dev` cases for the work and the
`held` cases only for the final measurement. Then read the replies: the rules
make mistakes.

```bash
agent/.venv/bin/python scripts/gemma/eval.py --split dev --out ~/rs-gemma/eval/x.json
agent/.venv/bin/python scripts/gemma/eval.py --show ~/rs-gemma/eval/x.json --all
agent/.venv/bin/python scripts/gemma/bench.py --image picture.jpg     # speed
```

`eval.py --inference MODEL` compares with an outside model. It uses LiveKit
credit. It refuses to run until the project owner approves it.
