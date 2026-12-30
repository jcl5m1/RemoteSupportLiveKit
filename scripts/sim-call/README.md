# Simulated caller (#2417)

The simulated caller joins a call as the caller. It sends example pictures as the camera video. It records the answers. Use it for live tests of the Beacon eval examples.

The tool runs on gx10. Inputs and results stay on gx10.

## Modes

| Mode | Server | Agent | Caller sends | Tool records |
|---|---|---|---|---|
| `gemma` | local stack on gx10 | our standard agent: local Whisper STT, local Kokoro TTS, the LLM endpoint of the stack | pictures as camera, voice clip as microphone | agent voice (wav), agent text, timings |
| `prod` | production `https://remotesupport.lgitech.net/livekit` | the production agent (LiveKit Cloud Inference) | pictures as camera, voice clip as microphone | agent voice (wav), agent text, timings |
| `chat` | local stack on gx10 | an agent participant that you start (for example the vision participant, or `echo_participant.py`) | pictures as camera, typed chat | chat replies to the tester, timings |
| `external` | local stack on gx10 | an external agent (the Gemma job of the model team) that joins with the token in `run.env` | `--agent-io chat` (default): pictures as camera, typed chat. `--agent-io voice`: pictures as camera, voice clip as microphone | chat: chat replies to the tester. voice: agent voice (wav), agent text streams and chat. Timings. |

The results of mode `gemma` show the local-model agent. They do not show the production agent. The production agent uses other STT, LLM and TTS models (LiveKit Cloud Inference).

**Mode `prod` sends the examples to production and to LiveKit Cloud Inference.** It spends LiveKit Cloud quota. Production stores the session, the transcript and the call recording. Get Johnny's OK before you use it. The tool refuses mode `prod` without `--allow-cloud-inference`. It refuses more than `--max-examples` examples (default 3). It prints the number of examples before it starts.

Modes `gemma`, `chat` and `external` refuse a backend that is not on 127.0.0.1.

## Quick start

```bash
cd ~/rs-sim/repo                         # the stack install uses this checkout
scripts/sim-call/stack.sh setup          # first time only (about 15 min)
scripts/sim-call/run.sh --manifest ~/rs-sim/fixtures/agent_manifest.jsonl
```

`run.sh` starts the stack, runs the examples, and stops the stack. Give `--keep-up` to keep the stack running for more runs. Stop it later with `scripts/sim-call/stack.sh down`.

More commands:

```bash
scripts/sim-call/stack.sh status                      # services and the LLM endpoint
scripts/sim-call/stack.sh up                          # all services (mode gemma)
scripts/sim-call/stack.sh up core                     # Postgres, LiveKit, backend (mode chat)
scripts/sim-call/stack.sh down                        # stop all services (Postgres continues)
scripts/sim-call/stack.sh down --all                  # also stop Postgres
scripts/sim-call/stack.sh llm up --image ID --config DIR --model-dir DIR   # LLM container
scripts/sim-call/stack.sh llm down                    # stop it, restore gemma.env

PY=~/rs-sim/stack/envs/agent/bin/python
S=scripts/sim-call/sim_call.py
$PY $S make-fixtures --out ~/rs-sim/fixtures          # synthetic examples (speech service must run)
$PY $S run --mode gemma --example ~/rs-sim/ex/kettle  # one example folder
$PY $S run --mode gemma --manifest FILE --only ex-7   # one example of a manifest
$PY $S compare ~/rs-sim/results/A ~/rs-sim/results/B --out ~/rs-sim/results/cmp
scripts/sim-call/run.sh --mode chat --echo --manifest ~/rs-sim/fixtures/chat_manifest.jsonl
```

`run.sh` and `sim_call.py run` exit with 0 when all examples have an answer, 1 when one or more examples have no answer, and 2 on a usage error or a refused run.

## Inputs

### Manifest

A manifest is JSONL (one object on each line) or JSON (a list, or `{"examples": [...]}`). Paths are relative to the manifest folder.

```json
{"id": "kettle-01", "pictures": ["kettle.jpg"], "audio": "kettle.ogg", "text": "My kettle does not turn on."}
{"id": "router-02", "pictures": ["a.jpg", "b.jpg"], "picture_seconds": [3.0], "audio": "router.wav"}
{"id": "chat-01", "pictures": ["red.png", "green.png"], "chat": ["What do you see?", "And now?"]}
```

| Field | Modes | Meaning |
|---|---|---|
| `id` | all | Example ID. It is the name of the result folder. Default: `example-000`, `example-001`, ... |
| `pictures` or `picture` | all | One or more picture files (jpg, png, webp, bmp). |
| `audio` (or `voice`) | gemma, prod | The voice clip (wav, mp3, ogg, opus, m4a, flac, webm). The tool decodes it with ffmpeg. |
| `picture_seconds` | gemma, prod | Seconds for each picture from the start of the clip. The last value applies to the remaining pictures. Default: the pictures share the clip time equally. The last picture stays on. |
| `text` | gemma, prod | Reference text. The tool does not send it. It copies it to `result.json`. |
| `chat` | chat | The typed messages. Message 1 goes with picture 1, message 2 with picture 2. The last picture stays for more messages. |

### Example folder

`--example DIR` (you can give it more than one time) reads a folder: all picture files in name order, one voice clip, and an optional `example.json` with `id`, `text`, `chat` and `picture_seconds`.

## What the tool does

### Modes `gemma` and `prod`

1. It creates a session and accepts the consent, as the phone app does (`POST /v1/sessions`, `POST /v1/sessions/<id>/consent`). The backend creates the LiveKit room and dispatches the standard agent.
2. It joins the room as the caller. It publishes the picture as a camera track (5 frames/s, one layer, longer side at most 1280 px). It publishes a microphone track with silence.
3. It waits until the agent greeting ends (at most `--greeting-wait`, 20 s).
4. It plays the voice clip on the microphone in real time. It changes the pictures on the schedule.
5. It records the agent audio. It stops when the agent has answered and is silent for `--silence` (4 s), or `--max-answer` (60 s) after the clip.

With `--then-audio FILE`, the caller says a second clip after the answer (for example spoken feedback). `--max-call S` ends the call after S seconds in all cases. In mode `prod`, the limit is always 60 s or less. The tool also ends the call after an error, and `call_ended` in `result.json` shows that the backend accepted the end.
6. It ends the session (`POST /v1/sessions/<id>/end`).

The agent sees the pictures only when vision is on (`AGENT_VISION=true`, see below). The stack turns it on. Production has vision off.

### Mode `chat`

1. It joins an open meeting as a guest, as the phone app does (`POST /v1/calls/<code>/join`). The display name is `--alias`. The default meeting code is new and random. Give `--call CODE` to join a known meeting.
2. It publishes the camera track. It publishes no microphone.
3. It waits until an agent participant (identity `agent...` or kind agent) is in the room (`--agent-wait`, 60 s).
4. For each message: it shows the picture, waits 1.5 s, and sends the message on data topic `chat` (`{"text", "name", "ts"}`) to the agent participants only. It holds the picture for at least 6 s and waits for a reply (`--reply-timeout`, 75 s).
5. It records the chat replies from agent participants.

The tool does not send its chat to the backend. (The phone app and the web client send each typed message to `POST /v1/calls/<code>/events`.) With `--print-only` it writes no files and prints the JSON summary.

For a self-test, `run.sh --mode chat --echo` starts `echo_participant.py`. The echo participant replies with the main colour of the newest camera frame. It uses no model.

### Mode `external` (#2430)

The external agent is a job of another OS user (the model team, user `arnab`). It joins our local room as the agent. We do not dispatch a local support agent.

Steps:

```bash
S=scripts/sim-call/sim_call.py
$PY $S hold                    # 1. hold the GPU (heavy slot and worklog lease)
$PY $S hold status             #    "slot and lease held" and the lease end (UTC)
scripts/sim-call/run.sh --mode external --keep-up \
    --manifest ~/rs-sim/fixtures/chat_manifest.jsonl --only synthetic-chat   # 2. one run (chat)
$PY $S hold renew              #    the lease ends after 3 h; renew it if necessary
$PY $S release                 # 3. after the exit mail of the model team
```

#### The GPU hold

The hold is separate from the caller run. Only `release` ends it. The caller leaving does not end it, and no timer ends it.

- `hold` starts a heavy placeholder job: `heavy --class gpu --mem 90G -- sleep infinity` (`--gpu-mem` changes the memory). It runs in the systemd user unit `rs-sim-gpu-hold`, so it continues after the shell closes. heavy can wait for memory or for the GPU. The command prints the heavy messages while it waits (at most `--wait`, 3600 s). Log: `~/rs-sim/gpu-hold/heavy.log`.
- When heavy gives the slot, `hold` takes the worklog lease: `wl lease gpu-gx10-645d --ttl 10800 --prio user-test`. `--as NAME` (or `$WL_AS`) sets the worklog identity.
- `hold status` exits with 0 only when the slot and the lease are both held. It prints the earliest expiry: the end of the lease. The slot has no expiry.
- `hold renew` takes the lease again for 3 h and prints the new end.
- `release` removes the lease (only if we hold it) and stops the unit. heavy then stops the placeholder and frees the slot.
- State: `~/rs-sim/gpu-hold/` (mode 700).

`run --mode external` refuses to write `run.env` when the slot or the lease is not held. It checks before the run and again before it writes the file. `--no-gpu-hold` skips the check. Use it only for local tests with the stand-in agent.

Use `--keep-up` when other services or jobs use the stack. Without it, `run.sh` stops the stack after the run.

#### Agent input and output (`--agent-io`)

| `--agent-io` | Caller | Agent token | The example needs |
|---|---|---|---|
| `chat` (default) | the chat flow of mode `chat`: pictures as camera, the `chat` messages on data topic `chat` to the agent, no microphone. The tool records the chat replies of the agent. | no publish: subscribe and data only (the grants of the vision runner) | `chat` messages |
| `voice` | the voice flow of mode `gemma`: pictures as camera, the voice clip as microphone. The tool records the agent voice. | subscribe, data, and publish of the microphone source only | a voice clip |

#### What the run does

1. It joins a new open meeting as the tester (`POST /v1/calls/<code>/join`). The backend creates the room. Open meetings have no agent dispatch, so no local support agent joins. `run.sh` starts only the core services (Postgres, LiveKit, backend).
2. It publishes the camera track. With `--agent-io voice`, it also publishes a microphone track with silence.
3. It writes `run.env` (see below). It prints the path and the token claims. It does not print the token.
4. It waits until the external agent (the identity in `run.env`) is in the room: `--agent-wait`, default 600 s in this mode.
5. It waits `--settle` seconds (default 3; the tool refuses less than 3). The agent subscribes to our tracks in this time.
6. `--agent-io chat`: for each message, it shows the picture, waits `--settle` seconds, sends the message to the external agent only, and waits for a chat reply (`--reply-timeout`, 75 s), as in mode `chat`. `--agent-io voice`: it waits for the end of a greeting (`--greeting-wait`, 20 s), plays the voice clip and records the answer, as in mode `gemma`.
7. It leaves the room and deletes `run.env`. Our caller leaving ends the run. The tool also deletes `run.env` on an error, on Ctrl-C (exit 130) and on SIGTERM (exit 143).

The tool runs exactly one example in this mode. It refuses more (use `--only ID` or one `--example`). It refuses to start when `run.env` exists already (another run, or a run that did not end clean).

An example is `ok` when each chat message got a reply (`chat`), or when the agent answered by voice after the clip (`voice`; the agent text is optional). The tool takes it from the `lk.agent.session` events, the `lk.transcription` text streams, or chat data messages of the agent.

#### run.env

The default folder is `~/rs-sim/arnab-run` (`--run-env-dir`). Make it one time:

```bash
mkdir -m 700 ~/rs-sim/arnab-run
setfacl -m u:arnab:rx,d:u:arnab:r,d:g::-,d:o::- ~/rs-sim/arnab-run
setfacl -m u:arnab:x ~ ~/rs-sim                # traverse only
```

The tool does not change the ACL of the folder. It writes the file atomically: a temporary file `.run.env.<random>.tmp` in the same folder (mode 600), then `setfacl -m u:arnab:r` on it, then a check of the ACL with `getfacl`, then a rename to `run.env`. The explicit `setfacl` is necessary: with the default ACL only, the mask comes from the group bits of mode 600, and `arnab` gets no read. The result:

```
user::rw-
user:arnab:r--
group::---
mask::r--
other::---
```

`ls -l` shows `-rw-r-----+`: the group bits show the ACL mask. The owning group has no access (`group::---`). `--run-env-user` changes the user.

The file has these lines (`KEY=VALUE`, in this order):

| Key | Value |
|---|---|
| `LIVEKIT_URL` | the local LiveKit server, `ws://127.0.0.1:7890` |
| `LIVEKIT_TOKEN` | the room token (see below) |
| `RS_ROOM` | the room, `call_sim-ext-<random>` |
| `RS_PARTICIPANT_IDENTITY` | the identity of the external agent, `agent-ext-<random>` |
| `RS_TESTER_IDENTITY` | the identity of our caller (`guest-...`) |
| `RS_SESSION_ID` | `run-<uuid>` (open meetings have no backend session) |

#### The token and its grants

The token follows the rules of `scripts/vision-runner/run.py` (`mint_token`): it is bound to the one room, the ttl is at most 900 s (`--token-ttl`), it has no kind claim, and it sets a display name ("External agent"). The tool refuses an agent wait longer than the ttl. A connected participant stays connected after the ttl.

| Grant | `chat` | `voice` | Why |
|---|---|---|---|
| `roomJoin`, `room` | the one room | the one room | the agent joins only this room |
| `canSubscribe` | yes | yes | the agent sees the camera (and hears the caller) |
| `canPublishData` | yes | yes | chat replies; text streams and agent session events |
| `canPublish` | no | yes, with `canPublishSources: ["microphone"]` | `chat`: the agent answers in chat only; the grants are exactly those of the vision runner (a unit test compares the claims). `voice`: the agent answers by voice; it cannot publish camera or screen share. |
| `canUpdateOwnMetadata` | no | no | as the backend tokens: no client sets its own metadata or attributes |
| `roomAdmin`, `roomCreate`, `roomList`, `roomRecord` | no | no | the agent does not manage rooms |
| kind | none (standard) | none (standard) | our local agent gets kind `agent` from the agent dispatch of the worker framework (livekit-agents asks the server for the job token). An external job has no dispatch. Our tool finds the agent by its identity (`agent...`). The agent framework does not need the kind: the room input of livekit-agents accepts standard and SIP participants, and our caller is standard. |

Note for livekit-agents users: the agent sets its state as the participant attribute `lk.agent.state`. Without `canUpdateOwnMetadata`, the server drops this change and livekit-agents logs an error. Our tool does not use the attribute. The agent session events give the state.

The live test checked the grants with the stand-in. `chat`: a microphone track and a camera track were refused (no publish confirmation). `voice`: the microphone track was accepted, a camera track was refused, and an attribute change was dropped.

#### Network: no public STUN

The local LiveKit server gives the clients no public STUN or TURN server. Without `rtc.stun_servers`, livekit-server 1.14 sends `stun:global.stun.twilio.com:3478`, `stun:stun.l.google.com:19302` and `stun:stun1.l.google.com:19302` in the join response (`ice_servers`). `stack.sh` sets `stun_servers: ["127.0.0.1:3478"]`. Nothing listens there. The join response now has only `stun:127.0.0.1:3478`. The clients use the host candidate on docker0. The LiveKit client SDK (Rust FFI) has no STUN servers of its own: it uses the `ice_servers` of the join response. `stack.sh up` writes the config again when `livekit.yaml` has no `stun_servers` line (`stack.sh config` does it on request).

#### Self-test with a stand-in agent

```bash
mkdir -m 700 ~/rs-sim/test-run-env                 # not the folder of the real agent
scripts/sim-call/run.sh --mode external --echo --no-gpu-hold --keep-up \
    --run-env-dir ~/rs-sim/test-run-env --manifest ~/rs-sim/fixtures/chat_manifest.jsonl
scripts/sim-call/run.sh --mode external --agent-io voice --echo --no-gpu-hold --keep-up \
    --run-env-dir ~/rs-sim/test-run-env --example ~/rs-sim/ex/kettle
```

`--echo` starts `echo_participant.py --run-env <folder>/run.env`. The stand-in waits for `run.env` and joins with its token. If the token cannot publish, it answers each chat message with the main colour of the newest camera frame, and it checks that a microphone track is refused. If the token can publish, it answers each caller turn with a 1.5 s tone (microphone) and a chat reply. It tries a camera track and an attribute change, and prints that the server refuses them. It uses no model. Use a test folder for `--run-env-dir`: the real external agent can watch `~/rs-sim/arnab-run`.

### Spoken feedback (`feedback_call.py`, #2617)

`feedback_call.py` makes calls with several voice turns and checks the feedback
dialog. It needs the local stack without a GPU: the dialog uses no LLM, and
`--stub-llm` gives fixed answers for the other turns.

```bash
$PY scripts/sim-call/feedback_call.py --stub-llm 18499 &
printf 'SIM_LLM_BASE_URL=http://127.0.0.1:18499/v1\nSIM_LLM_MODEL=stub\nSIM_LLM_VISION=false\n' > ~/stub-llm.env
chmod 600 ~/stub-llm.env
export SIM_STT_MODEL=whisper-small      # faster on the CPU; then run "stack.sh config"
SIM_LLM_ENV=~/stub-llm.env scripts/sim-call/stack.sh up
$PY scripts/sim-call/feedback_call.py                  # all cases; --case NAME for one
```

Each case prints `ok` or `FAIL`. The result folder has the transcript, the stored
row and the agent audio.

## Results

The default result folder is `~/rs-sim/results/<YYMMDD_HHMMSS>/`. Folders have mode 700. Files have mode 600.

| File | Content |
|---|---|
| `run.json` | mode, backend, number of examples, number of examples with an answer |
| `<id>/result.json` | one example: `ok`, `error`, `answer_text`, `caller_stt`, `timings`, picture switches, input names and SHA-256, models |
| `<id>/agent_audio.wav` | modes gemma and prod: all agent audio from the start of the call (48 kHz, mono, 16 bit). Silence fills the gaps, so times in the file are times in the call. |
| `<id>/agent_text.json` | modes gemma and prod: `answers` (agent text after the clip), `utterances` (backend transcript: caller and agent), `agent_session_events` (decoded `lk.agent.session` events of the agent), `data_messages` |
| `compare.json`, `compare.md` | from `sim_call.py compare`: the answers and the times of each example in each run, side by side |

Timings in `result.json` are seconds:

| Key | Meaning |
|---|---|
| `clip_start_s`, `clip_end_s` | from the call start |
| `caller_turn_final_after_clip_end_s` | the agent has the final caller transcript (STT and end of turn) |
| `agent_speaking_after_clip_end_s` | the agent starts to speak (agent state event) |
| `answer_audio_after_clip_end_s` | the first agent audio above -40 dBFS after the clip, as received by the tool |
| `answer_text_after_clip_end_s` | the agent answer text is complete (end of the spoken answer) |
| `first_reply_after_send_s` | mode chat: the first reply after the first message |

The agent text comes from the agent session events (live). If there are no events, it comes from the backend transcript. The agent sends the transcript every 2 s.

An example is `ok` when the agent answered by voice and by text (modes gemma and prod), or when each chat message got a reply (mode chat).

## The local stack

`stack.sh` installs and runs the stack under `~/rs-sim/stack/` (mode 700). It needs no LiveKit Cloud keys and no sudo.

| Service | Unit | Address | Notes |
|---|---|---|---|
| Postgres 16 | Docker container `rs-sim-pg` (`--memory 1g`) | 127.0.0.1:5442 | data in Docker volume `rs-sim-pg` |
| LiveKit server 1.14 | `rs-sim-livekit` | 127.0.0.1:7890 (signaling) | media: UDP 50300-50400 on the docker0 address only |
| backend | `rs-sim-backend` | 127.0.0.1:8110 | open meetings on, recording off, test endpoints off |
| speech (Whisper Turbo int8, Kokoro) | `rs-sim-speech` in `heavy --class ml-cpu --mem 8G` | 127.0.0.1:8410 | CPU only |
| stand-in LLM (vLLM, Qwen3-VL-2B-Instruct) | `rs-sim-llm` in `heavy --class gpu --mem 20G` | 127.0.0.1:8411 | only when no LLM endpoint is set |
| LLM container of the model team (`stack.sh llm`) | `rs-sim-gemma` in `heavy --class gpu --mem 90G`, Docker container `rs-sim-gemma` | 127.0.0.1:8500 | only after `stack.sh llm up` |
| agent | `rs-sim-agent` | none | `AGENT_VISION=true` |

Logs are in `~/rs-sim/stack/logs/`. Secrets are in `~/rs-sim/stack/secrets.env` (mode 600). The services run with `HF_HUB_OFFLINE=1`.

WebRTC clients do not use loopback interfaces. Thus LiveKit media cannot use 127.0.0.1. The stack uses the address of `docker0` (a host-only bridge, 172.17.0.1 on gx10) for media. Set `SIM_ICE_IFACE` to use a different interface, then run `stack.sh setup` again.

### The LLM endpoint

The agent LLM is an OpenAI-compatible endpoint. Put it in `~/rs-sim/gemma.env` (mode 600; the stack refuses other modes). Do not commit this file. The tool does not log the key.

```bash
SIM_LLM_BASE_URL=http://127.0.0.1:8500/v1     # OpenAI-compatible base URL
SIM_LLM_MODEL=gemma-4-31b-it                  # model name of the server
SIM_LLM_API_KEY=...                           # optional
SIM_LLM_VISION=true                           # send camera frames (default true)
```

Without `SIM_LLM_BASE_URL`, the stack starts the local stand-in (Qwen3-VL-2B-Instruct). The stand-in is small. Its answers are much worse than the answers of a large model. Use it to test the tool, not to judge answers. After you change the file, restart the agent: `stack.sh down` and `stack.sh up`.

With vision on, the agent adds the newest camera frame (JPEG, longer side at most 1024 px) to each caller turn. It also adds a note to the system prompt: it can see the camera. The LLM endpoint gets the frames and the transcript text. It does not get audio.

### The LLM container of the model team (`stack.sh llm`, #2421)

The model team gives a versioned container image and a configuration for their model. We run the image on our GPU (gx10). We do not use a shared remote service. The model team gives no registry image: we build the image from their reviewed commit and give its local image ID.

```bash
docker build -t gemma-sim:<commit> <checkout of the reviewed commit>   # gives a local image ID
scripts/sim-call/stack.sh llm up --image <image ID or NAME@sha256:...> \
    --config ~/rs-sim/llm-config --model-dir /path/to/weights
scripts/sim-call/stack.sh llm status
scripts/sim-call/stack.sh llm down
```

`llm up` does these steps:

1. It reads the configuration (see below). Command-line options override it.
2. It uses the local image. It pulls the image only if it is not local. It writes the image ID and the repository digest to `gemma.env`, and the sim-call results show them in `models.llm_image`.
3. It runs the container in the systemd user unit `rs-sim-gemma` under `heavy --class gpu --mem <N>G` (default 90, enough for a 31B BF16 model). The container has the label `heavy.unit=$HEAVY_UNIT`, so `heavy stop` also stops the container.
4. It waits for the health path (default 30 min, `--timeout S`).
5. It writes `~/rs-sim/gemma.env` (mode 600): `SIM_LLM_BASE_URL=http://127.0.0.1:<port>/v1` and `SIM_LLM_MODEL` (from the configuration, `--model`, or the first model of `/v1/models`). It moves a `gemma.env` that it did not write to `gemma.env.before-llm`.
6. If the agent runs, it restarts the agent for the new endpoint.

`llm down` stops the container and the unit. It removes the `gemma.env` that `llm up` wrote and restores `gemma.env.before-llm`.

The container gets these settings:

| Setting | Value |
|---|---|
| Ports | one port: `-p 127.0.0.1:<port>:<container port>` (default 8500 -> 8000). No other ports. |
| Memory | `--memory <N>g --memory-swap <N>g` and `heavy --mem <N>G` |
| GPU | `--gpus all` (`SIM_LLM_GPUS`; `none` for a CPU image) |
| User | our UID and GID (`--user 1000:1000`, `HOME=/tmp/home`). Thus the container reads our model files (mode 600) without extra capabilities. `SIM_LLM_USER=image` keeps the user of the image. |
| Privileges | `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit 4096` |
| File system | `--read-only` and a tmpfs on `/tmp` (`SIM_LLM_TMPFS`, comma list). `SIM_LLM_READ_ONLY=false` if the image must write elsewhere. |
| Mounts | the configuration read-only at `/config`, the model folder read-only at `/models` |
| Environment | `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, no usage statistics (vLLM, SGLang) |

The configuration is a folder with the file `sim-llm.env`, or one `*.env` file. stack.sh reads only `KEY=VALUE` lines. It does not run the file as a shell script. It refuses unknown keys.

| Key | Default | Meaning |
|---|---|---|
| `SIM_LLM_MODEL` | first model of `/v1/models` | the served model name (`--model`) |
| `SIM_LLM_CONTAINER_PORT` | 8000 | the port of the server in the container (`--container-port`) |
| `SIM_LLM_HEALTH_PATH` | `/v1/models` | the health path (`--health`) |
| `SIM_LLM_ARGS` | the image default | the arguments for the image entrypoint, split on spaces (no quotes). Arguments after `--` on the command line override them. |
| `SIM_LLM_ENTRYPOINT` | the image default | another entrypoint |
| `SIM_LLM_MEM` | 90 | memory limit in GiB (`--mem`) |
| `SIM_LLM_VISION` | true | send camera frames to the model |
| `SIM_LLM_API_KEY` | none | goes to `gemma.env` if the server needs a key |
| `SIM_LLM_MODEL_MOUNT`, `SIM_LLM_CONFIG_MOUNT` | `/models`, `/config` | the mount points in the container |
| `SIM_LLM_SHM` | 8g | `--shm-size` |
| `SIM_LLM_READ_ONLY`, `SIM_LLM_TMPFS`, `SIM_LLM_USER`, `SIM_LLM_GPUS` | true, `/tmp`, host, all | see the table above |
| `CONTAINER_ENV_<NAME>` | | sets `<NAME>` in the container |

Example (the test of #2421: Qwen3-VL-2B on a local SGLang image):

```bash
SIM_LLM_MODEL=standin-qwen3-vl-2b
SIM_LLM_MEM=20
SIM_LLM_ARGS=python3 -m sglang.launch_server --model-path /models/models--Qwen--Qwen3-VL-2B-Instruct/snapshots/<hash> --served-model-name standin-qwen3-vl-2b --host 0.0.0.0 --port 8000 --mem-fraction-static 0.15 --context-length 8192 --disable-cuda-graph
```

The model folder must hold all files of the model. Symbolic links to files outside the folder do not work in the container. (A Hugging Face cache with a shared blob store needs the full `hub` folder as `--model-dir`.)

`run.sh` can start and stop the container around a batch:

```bash
scripts/sim-call/run.sh --mode gemma --llm-image <image ID> --llm-config ~/rs-sim/llm-config \
    --llm-model-dir /path/to/weights --manifest FILE
```

The options are `--llm-image`, `--llm-config`, `--llm-model-dir`, `--llm-mem` and `--llm-port`. `run.sh` starts the container first, then the stack. After the run, it stops the stack, then the container. With `--keep-up`, both continue to run.

## Share results with another OS user (#2421)

`--share-with USER` gives the OS user USER read access to the result folder of the run. It uses POSIX ACLs (`setfacl`):

- the result folder and all its files: `u:USER:rX` (read; folders also traverse)
- each parent folder up to the home folder: `u:USER:x` (traverse only; USER cannot list them or read other files)

Nothing else changes. The tool records the shares in `~/rs-sim/shares.json`.

```bash
scripts/sim-call/run.sh --manifest FILE --share-with arnab
$PY $S share ~/rs-sim/results/<run> --user arnab     # share a run later
$PY $S unshare ~/rs-sim/results/<run> --user arnab   # remove the access
```

The tool refuses a folder outside the home folder, a folder without `run.json` or `compare.json`, a symbolic link, root and our own user. `unshare` removes the entries of USER from the run folder. It removes the traverse entries from the parent folders when no other shared run of USER needs them, and it removes empty ACLs. It does not remove a traverse entry that was there before the first share.

USER reads the results at the full path, for example `/home/jcl5m1/rs-sim/results/<run>/`. Files that the tool writes after the share have no entry for USER. Share again after you add files (for example `compare`).

### Inputs from another OS user

The requester can keep the inputs in their own home folder. The requester gives our OS user (`jcl5m1`) read access:

```bash
setfacl -R -m u:jcl5m1:rX /home/<requester>/sim-inputs        # the input folder
setfacl -m u:jcl5m1:x /home/<requester>                        # traverse only
```

Then give the manifest path: `run.sh --manifest /home/<requester>/sim-inputs/manifest.jsonl`. The tool only reads the inputs. It writes the results in our home folder.

## Local-only check and deletion (#2628)

Modes `gemma`, `chat` and `external` start with a check. The run stops, before it sends anything, if LiveKit, a webhook, STT, LLM, TTS, the turn detector, the database or the storage is not on 127.0.0.1. The check reads the config files and the environment of the running backend and agent. `TURN_DETECTOR_VERSION` must be `v1-mini`: `auto` asks LiveKit Cloud first. In mode `external`, the check does not see the agent of the other team.

The tool moves the service log lines of the run into `logs/` in the run folder.

```bash
$PY $S check-local                                   # only the check
$PY $S delete ~/rs-sim/results/<run> --yes           # delete the run
```

`delete` removes the database rows, the stored files, all service logs of the stack, the shares and the run folder. Stop the LLM container first (`stack.sh llm down`); its log goes with it. `delete` does not remove copies that another user made, and it does not remove the input examples.

## Limits

- Mode `gemma` shows the local-model agent, not the production agent. STT (Whisper on CPU), TTS (Kokoro) and the LLM are different. The end of turn is slower than production: Whisper is not streaming.
- In mode `prod`, the production agent does not see the pictures (vision is off in production). The pictures go to production only as caller video (and into the call recording).
- The agent sees one frame for each caller turn: the newest frame at the end of the turn. It does not see earlier pictures of the same turn.
- The agent writes each caller turn twice to the backend transcript (two event handlers in `agent/agent/main.py`). `caller_stt` uses the agent session events and has each turn one time.
- The local stack has no egress service. The backend tries to record each support session (recording is on by default) and logs an error. Nothing is recorded.
- Mode `chat` uses a new meeting for each example. The vision participant pairs with one tester and stops when the tester leaves. Run one example for each vision participant start.
- The vision runner (`scripts/vision-runner/`) mints tokens for the LiveKit server in its env file. For the local stack, use `--env-file ~/rs-sim/stack/backend.env`. Its container must reach the local LiveKit server; this is not tested.
- The answer ends when the agent is silent for `--silence` seconds. A long pause in the agent answer can end the recording early.
- `stack.sh llm` was tested with a stand-in (Qwen3-VL-2B on a local SGLang image, 20 GiB). It was not tested with the Gemma image or Gemma weights.
- The LLM container is on the default Docker bridge. It can open outgoing connections. The offline variables stop Hugging Face downloads, but they do not block the network.
- The port publish uses 127.0.0.1 only. Docker adds firewall rules for it. Hosts on the same network cannot connect (Docker 28 and later drop direct routes to the container address).
- Result sharing was tested with getfacl only. Our user cannot run commands as the user `test` (sudo needs a password).
- Mode `external` was tested with the stand-in agent as our own user. Our user cannot run commands as `arnab`. The read access of `arnab` to `run.env` was checked with `getfacl` only.
- Mode `external` needs the external agent on the same host: `LIVEKIT_URL` is on 127.0.0.1, and media uses the docker0 address. A job in a Docker container on the default bridge can reach the docker0 address for media, but not 127.0.0.1 for signaling.
- The backend allows 5 new sessions each minute from one IP address. The tool waits and tries again on HTTP 429.
