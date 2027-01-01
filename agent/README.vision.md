# Typed vision demo

These are development entrypoints. **Do not use keyed mode or supply API keys for the hosted phone test.** Use the [isolated participant with a single-room token](README.vision-ci.md) instead.

`agent-vision-demo` is an opt-in participant for **one named open call and one explicitly paired tester**. It is not a support or translation worker, does not auto-dispatch, and never calls LiveKit Inference or publishes audio/video. This is a team demo, not a caller-facing or evaluated system. For the separate pre-issued-token container, see [the standalone launcher](README.vision-ci.md).

The agent accepts only the paired browser session's chat, uses only its one unmuted camera, and sends replies only to that tester. It samples the newest frame at or before each of 0, 1, 2, 3, 4 and 5 seconds after chat arrival, with up to 0.5 s of backoff. It uses all six stills and up to four successful exchanges from that pairing. No missing frame is replaced with a later one. While an answer is pending, wait before typing again. Move the selected camera to change the view; switching or muting the camera ends the pairing.

The agent leaves if another participant appears, the tester departs or is replaced, the pinned camera is lost or replaced, or the agent reconnects. It cancels pending replies and discards history; it does not resume the old pairing. A model computation already underway may finish locally within its deadline, but the agent submits no new reply after invalidation. Packets already handed to LiveKit cannot be recalled. The agent waits at most 60 s for the exact tester and usable camera and stays at most 15 minutes per room connection.

## Local run

1. Install the agent's `vision` extra (`pip install -e '.[vision]'` in `agent/`). For the model process, use a CUDA-enabled environment with PyTorch, Transformers 5.6 (Gemma 4 support), Accelerate, Pillow, FastAPI and Uvicorn. Supply a local Gemma-4-31B-it snapshot whose processor has a 280 visual-soft-token cap, and an appropriate local system prompt file separately. Use your approved GPU scheduler/memory guard; the service keeps one BF16 model loaded, warms it on a synthetic image, and serves one request at a time on IPv4 loopback only. Do not put weights, prompts, or credentials in the repository.
2. Start a separate self-hosted LiveKit and repo backend with `OPEN_CALLS_ENABLED=true`, recording disabled, and a disposable database. Bind signaling, media and backend to loopback. With no key, the vision participant uses the repo's loopback open-call guest join endpoint.
3. Pair the browser as described below, then start the two processes from `agent/` (use your actual local ports):

```sh
python -m agent.vision_model --model-dir "$MODEL_DIR" --system-prompt-file "$PROMPT_FILE" --port "$MODEL_PORT"
python -m agent.vision_agent --call-id vision-local \
  --backend-url "http://127.0.0.1:$BACKEND_PORT" --model-url "http://127.0.0.1:$MODEL_PORT" \
  --tester-identity "$TESTER_IDENTITY" --tester-sid "$TESTER_SID"
```

Wait for `camera_ready`, then type a question in the chat panel. The log contains status and times only: frame wait, picture reading/preprocessing, generation, and total. The default inference deadline is 25 s after sampling; output is capped at 96 generated tokens and 350 characters. On timeout, missing frames, or a reply cut off by either limit, the agent sends a plain retry message instead of saving partial history. Chat and frames are held only in memory by the vision components.

For tests, `ruff check .` and `pytest -q -m 'not slow and not quota'` in `agent/` with `.[dev]` cover the network-free agent suite. `scripts/testenv/vision_smoke.py --help` describes the opt-in headless smoke: pass the localhost backend and compatible model URLs, Chromium, a local LiveKit JS UMD bundle, and an owner-only **synthetic local** keyed settings template without tester fields. The harness checks manual guest fallback, real API alias refusals and a successful keyed changed-view follow-up, then hangs up while the keyed agent is still in the room. It intercepts the existing web client's interaction-log requests for this smoke only.

## Pair from Android Chrome (keyed mode, no developer tools)

1. The operator makes a fresh random alias for this call. Use `vision-` followed by ten lowercase hex digits (e.g. construct it from `"vision-" + secrets.token_hex(5)` in Python). Share it privately with just the tester. The operator puts it in `LIVEKIT_TESTER_ALIAS` in the settings file; omit both manual tester fields. Don't put the alias in the room link or in chat.
2. The tester opens the agreed open-call link in **one Chrome tab**, replaces any saved lobby display name with that exact alias, joins, and turns on one camera. No other person or tab should join. The tester tells the operator privately when ready; no keys or session IDs change hands.
3. The operator starts `python -m agent.vision_agent --settings-file "$SETTINGS_FILE" --model-url "http://127.0.0.1:$MODEL_PORT"` from `agent/`. It checks the roster once, in only the named room, and refuses to join unless the sole participant is an active open-call guest with that exact case-sensitive name. It then pins the returned identity and SID, not the display name. Wait for `camera_ready` before typing a question in the call chat.
4. To try again after a refusal or ended pairing, check the room and alias privately. Use a fresh alias and fresh browser session for each new pairing. Remove the alias from the operator settings after use. Use an incognito tab or replace the saved display name before the next call: the web client can remember it. The alias is a temporary lobby display name, visible to participants and the existing service; it is not authentication. Never use a personal name or reuse an alias.

## Pair manually

The tester opens the chosen room in **one tab**, joins, and turns on one camera. No second tab or observer should join this test room. In the browser developer console, get the current room participant's two public RTC identifiers (not a token):

```js
const {identity, sid} = window.testState.room.localParticipant;
({identity, sid})
```

Give these two values to the operator privately. For loopback guest mode, use them as `TESTER_IDENTITY` and `TESTER_SID` in the command above. For a keyed demo, enter them in the private settings file. If the tester rejoins or switches camera, get fresh values and start a fresh session; do not reuse an old pairing.

## Keyed join (authorized test room only)

Use `--settings-file` instead of the guest arguments. Create a private regular file (mode `0600` or `0400`, outside the repo) with unquoted `NAME=value` lines: `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, and `LIVEKIT_ROOM` (the exact `call_<code>` name). Add either `LIVEKIT_TESTER_ALIAS` or both `LIVEKIT_TESTER_IDENTITY` and `LIVEKIT_TESTER_SID`, never both modes. The camera owner and chat sender must match the pinned identity and SID in either mode. The keyed agent's identity starts with `agent`, so the web client closes the room when its last human hangs up even if the agent is still present. The local keyless guest is a normal guest identity and may rely on the room's empty timeout after both participants leave.

The keyed agent mints a room-bound token with subscribe/data permissions but no audio/video publish permission. For a non-loopback `wss` URL, an authorized operator must also explicitly pass `--allow-hosted`. Do not use a real support session or enable anything solely by setting credentials. Keep the model URL loopback in both modes.

**Existing web behavior:** the open-call web client reports its own sent messages to the backend's call event log even if recording is off. Receiving a chat message updates the UI but does not report the message text. The vision participant sends replies only via the LiveKit data channel; it never calls the event endpoint. Use only synthetic/team demo material, tell participants about the web behavior, and never bring partner recordings or personal material into a hosted test.
