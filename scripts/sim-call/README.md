# Simulated caller (#2417)

The simulated caller joins a call as the caller. It sends example pictures as the camera video. It records the answers. Use it for live tests of the Beacon eval examples.

The tool runs on gx10. Inputs and results stay on gx10.

## Modes

| Mode | Server | Agent | Caller sends | Tool records |
|---|---|---|---|---|
| `gemma` | local stack on gx10 | our standard agent: local Whisper STT, local Kokoro TTS, the LLM endpoint of the stack | pictures as camera, voice clip as microphone | agent voice (wav), agent text, timings |
| `prod` | production `https://remotesupport.lgitech.net/livekit` | the production agent (LiveKit Cloud Inference) | pictures as camera, voice clip as microphone | agent voice (wav), agent text, timings |
| `chat` | local stack on gx10 | an agent participant that you start (for example the vision participant, or `echo_participant.py`) | pictures as camera, typed chat | chat replies to the tester, timings |

The results of mode `gemma` show the local-model agent. They do not show the production agent. The production agent uses other STT, LLM and TTS models (LiveKit Cloud Inference).

**Mode `prod` sends the examples to production and to LiveKit Cloud Inference.** It spends LiveKit Cloud quota. Production stores the session, the transcript and the call recording. Get Johnny's OK before you use it. The tool refuses mode `prod` without `--allow-cloud-inference`. It refuses more than `--max-examples` examples (default 3). It prints the number of examples before it starts.

Modes `gemma` and `chat` refuse a backend that is not on 127.0.0.1.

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

## Limits

- Mode `gemma` shows the local-model agent, not the production agent. STT (Whisper on CPU), TTS (Kokoro) and the LLM are different. The end of turn is slower than production: Whisper is not streaming.
- In mode `prod`, the production agent does not see the pictures (vision is off in production). The pictures go to production only as caller video (and into the call recording).
- The agent sees one frame for each caller turn: the newest frame at the end of the turn. It does not see earlier pictures of the same turn.
- The agent writes each caller turn twice to the backend transcript (two event handlers in `agent/agent/main.py`). `caller_stt` uses the agent session events and has each turn one time.
- The local stack has no egress service. The backend tries to record each support session (recording is on by default) and logs an error. Nothing is recorded.
- Mode `chat` uses a new meeting for each example. The vision participant pairs with one tester and stops when the tester leaves. Run one example for each vision participant start.
- The vision runner (`scripts/vision-runner/`) mints tokens for the LiveKit server in its env file. For the local stack, use `--env-file ~/rs-sim/stack/backend.env`. Its container must reach the local LiveKit server; this is not tested.
- The answer ends when the agent is silent for `--silence` seconds. A long pause in the agent answer can end the recording early.
- The backend allows 5 new sessions each minute from one IP address. The tool waits and tries again on HTTP 429.
