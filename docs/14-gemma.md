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
weights, Apache 2.0, text and pictures. The weights are 18.8 GB. The limit for
the full server is 28 GB. Gemma 4 31B has 62.5 GB of weights and reads all of
them for each token, so it can not stay beside other GPU work.

Thinking is off. Gemma otherwise writes its thoughts before the answer.

## Commands (on gx10)

```bash
scripts/gemma/gemma.sh setup      # environment, weights, key; no GPU use
scripts/gemma/gemma.sh install    # systemd user units
scripts/gemma/gemma.sh start      # server and tunnel, also after a reboot
scripts/gemma/gemma.sh status
~/rs-gemma/venv/bin/python scripts/gemma/bench.py --image picture.jpg
scripts/gemma/golive.sh check     # no change
scripts/gemma/golive.sh on
scripts/gemma/golive.sh rollback
```

The unit files point to the checkout from which you run `install`. Use the main
checkout, not a worktree.

`rollback` restores the state before `on`. That state used Kimi, an outside LLM.
Ask the project owner first. Without that approval, use `gemma.sh stop`: callers
then hear the message.

## GPU time

The server uses its own `heavy` class (`rs-gemma`), so it does not take the slot
of the exclusive GPU runs. It never stops their jobs. An exclusive run must
declare 72 GB or less; with 90 GB, `heavy` does not start one of the two.
During a run, both share the GPU, so answers are slower. After 4 s without a
token, the caller hears the message.

## Pictures

Production does not use the camera (`AGENT_VISION=false`). To turn it on, set
`AGENT_VISION=true` in `agent.env`. The model reads pictures already. In tests of
the model team, Gemma often did not say that a picture was not good enough. Their
two-step prompt asks for a check of the picture first. The place for it is
`SupportAgent.on_user_turn_completed`, after `CallerCamera.add_to`: ask Gemma for
the check, add its result to the turn, then let the normal answer run.
`bench.py --image` measures the added delay.
