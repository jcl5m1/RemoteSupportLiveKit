# 14 — Gemma for the production agent (#2634)

The AI of the support agent is Gemma 4 on our own machine, gx10. No production
path can call an outside LLM. Speech to text and text to speech stay on LiveKit
Cloud Inference.

## Design

```
caller -- LiveKit Cloud -- agent worker (production VM)
                             | Unix socket /run/gemma/llm.sock (mode 600)
                             | SSH tunnel, opened by gx10, own key and VM user
                           vLLM on gx10, Unix socket, API key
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

1. The caller hears that the AI assistant is not available, and: "If you or another
   person is in danger, call the local emergency number now." When the caller tells
   about a danger, the advice for it comes first. All texts: `agent/agent/outage.py`.
   Later turns get a short message without a wait. Test: `scripts/gemma/gate.sh --outage`.
2. The failure log gets `agent_error`, component `llm`, code `down:<error>`.
3. The worker asks for one token each 5 s. When Gemma answers, the caller hears
   "The AI assistant is back."

A wrong setting (an outside model ID, an outside address) also gives the message.

## Security

- vLLM has no TCP port. It listens on `~/rs-gemma/run/llm.sock`, in a folder with
  mode 700. Some paths of vLLM need no key, and gx10 has other users, so a port on
  127.0.0.1 is not enough. The key (`~/rs-gemma/api-key.env`, mode 600, and the VM's
  `agent.env`) is the second lock.
- The tunnel uses its own SSH key and its own VM user `gemma-tunnel`
  (`scripts/gemma/tunnel-setup.sh`). That user has no password, no shell for the
  key, no groups and no sudo. The deploy user would be too strong: it is in the
  group docker, and sshd can not limit a key to one socket path.
  `tunnel-setup.sh test` proves the limits.
- On the VM, the tunnel ends in `/var/lib/gemma-tunnel/live` (mode 700). The agent
  container mounts this folder. `/var/lib/gemma-tunnel/test` is for tests.
- **After `tunnel-setup.sh remove` and `install`, make the agent container again.** The
  folder is new, but the container still has the old one, so the agent finds no AI. A
  `docker compose restart` is not sufficient. On the VM, with no active call:
  `sudo docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate agent`,
  then `golive.sh answer` on gx10. A normal restart of the tunnel does not need this.
- The server works offline (`HF_HUB_OFFLINE`), sends no statistics and does not
  log requests.

## Long calls

Gemma has 16384 tokens for the prompt and the answer. `agent/agent/fit.py` keeps a
long request within this limit: the system prompt, the caller's first words, older
words about a danger, and the newest turns. A normal call is not changed. Over 10,000
tokens, it cuts the request to about 6,000. The start of the request then stays the same
for many turns, so Gemma can use its cache. When Gemma refuses a request (HTTP 400),
this is no outage: the agent tries one time with a short text, else it asks the caller
to say it again. The failure log then gets `agent_error`, component `llm`, code
`refused:<error>`, one time until a request works again.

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
  at most 55 GiB can run beside it (decision of 2026-12-30). A larger job needs an agreed window (`live pause`).
- **Copies:** the units run copies of the scripts in `~/rs-gemma/live`. After a change
  of the scripts, run `live on` again.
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

The line of the plan is `danger | NOW or PLAN | CODE | action`:

- **The danger comes first.** Gemma names it before it selects a code. With the code
  first, it selected a near code for the wrong danger (#2788): "Leave now" for a
  break-in, first aid for burnt skin for burning fat.
- **NOW or PLAN.** A person who is on the road or the rails already must get off, and a
  person who wants to cross must stay. The same for a ladder.
- **`DANGER`** is the code when no other code fits exactly. Its text gives only the call
  advice. A new danger gets this neutral text, not the text for another danger.
- **Another person is the danger** (`THREAT`): fixed sentences, and no word from the plan
  is added. If the plan selects a code with an order to go or to stand still, and the
  patterns of `outage.py` find a dangerous person, the `THREAT` rule is used too.

`scripts/gemma/danger_check.py` tests this. It waits while a call is active.

### A danger from a person

The answer never says "Leave now": this can send the caller to the person. It is short,
because the person can hear the speaker of the phone, and it tells the caller to turn the
phone down or to use headphones. A blind caller often does not know where the person is.
Then a locked room is the first advice.

| Advice | Source |
|---|---|
| Break-in: leave safely if you can, else lock yourself in a room with a phone and call the police | [Police of Salem, New Hampshire](https://salemnh.gov/375/Home-Security) |
| Attack with a weapon: run if it is safe, else hide, lock the door, stay quiet, phone on silent | [ProtectUK](https://protectuk.police.uk/advice-and-guidance/response/run-hide-tell), [Counter Terrorism Policing](https://www.counterterrorism.police.uk/runhidetell/) |
| Call also if you cannot speak, and do not hang up | [Independent Office for Police Conduct](https://www.policeconduct.gov.uk/node/5638), [Full Fact](https://fullfact.org/crime/dial-999-silent-call-hang-up/) |

These parts are our own decision, without a source of the police that we could read: go to
other people when somebody follows you, give a robber what they want, and the volume of
the phone. How a silent emergency call works is different in each country (in the United
Kingdom: press 55 when the recorded voice asks), so the assistant does not explain it.

## Go-live and rollback

Take `wl lease rs-prod-deploy` first. `golive.sh` changes only its own lines in
`agent.env` and one mount in the compose file. It stops when a call is active, or
when this commit is not in main. Merge to main and run `golive.sh on` immediately
after it: the deploy script refuses an agent deploy while production still has the old
settings. After it, a normal agent deploy keeps the settings. When `on` stops in the
middle, repeat it or run `rollback`.

```bash
scripts/gemma/tunnel-setup.sh test  # one time before: tunnel-setup.sh install
scripts/gemma/testmode.sh live on
scripts/gemma/golive.sh check       # Gemma, tunnel, key, no active call; no change
scripts/gemma/golive.sh on
scripts/gemma/golive.sh answer      # one answer from the production container
scripts/gemma/alarm-remote.sh install 28palomas-rtx3090
scripts/gemma/golive.sh rollback    # Kimi again (--now: also with an active call)
```

`rollback` stops when the backend is newer than the saved agent, and shows how to roll back
the backend first (`--keep-backend`: go on). Each agent fix after `on` is lost.
The backend that it compares is the image `backend:before-gemma` on the VM. Since
2026-12-30 this is `a8543cb`, which differs from the saved one (`1aadc56`, still there as
`backend:1aadc56`) only in the start of the migrations. So `rollback` is one command until
the next backend deploy. After the release of #2666, use `rollback --keep-backend`
([15](15-waiting-callers.md#release)). After a later backend deploy, a person must decide if
the old agent works with the new backend.
Test after a change of the script: `scripts/gemma/test_golive.sh`.

**Only `golive.sh rollback` is a valid way back.** The rollback commands in
`deploy-backend-gcp.sh` restore an old image with the new settings, and that agent
finds no AI. After `rollback`, agent deploys from main are refused until `on` is done
again. Other agents must merge main before they deploy the agent.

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
