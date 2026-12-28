# Vision runner (host side)

This runner starts the standalone vision participant from PR 1 (`agent/README.vision-ci.md` on branch `feat/paired-camera-demo`). It runs on gx10, outside the container. It does the steps that need the LiveKit API key. The container never gets the key.

Work item: #2414.

## What it does

1. It finds the tester. The tester joins an open meeting with a one-time alias as display name. The runner lists the room participants with the LiveKit server API. The room must contain exactly one participant: an active guest with that display name. The runner uses the identity of that guest.
2. It mints a token. The token has `roomJoin`, `canSubscribe` and `canPublishData`. It has no publish permission. It has no `kind` claim. The display name is "Vision demo". The identity is `agent-vision-<random>`, never exactly `agent`. The TTL is 900 s or less.
3. It starts the container with `docker run`. The container gets only these variables: `LIVEKIT_URL`, `LIVEKIT_TOKEN`, `RS_ROOM`, `RS_PARTICIPANT_IDENTITY`, `RS_TESTER_IDENTITY`, `RS_SESSION_ID`, `MODEL_DIR`. The variables pass by name. No value is in the docker argv. `RS_SESSION_ID` is an opaque run id (`run-<hex>`), because open meetings have no backend session.

The runner never prints the token, the API key or the API secret. It prints the token claims (identity, room, TTL, grants) without the signature.

## Key and URL

The runner reads `LIVEKIT_URL`, `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` from the process environment first, then from `backend/.env`. The backend and `infra/docker-compose.yml` use the same file. Use `--env-file PATH` or `RS_BACKEND_ENV` for a different file. Do not commit the file.

## Room names

Only open-meeting rooms are supported. Give `--room call_<code>` or `--call <code>`. The code is the value from `/livekit/?call=<code>`. The runner normalizes it as the backend does: trim, lower case, 3-64 letters, digits or dashes. The room name is `call_<code>`.

## Usage

Use the backend venv, because it has `livekit-api`:

```sh
PY=backend/.venv/bin/python
R=scripts/vision-runner/run.py

# Print the tester identity (wait up to 120 s for the tester).
$PY $R find-tester --call demo-42 --alias vision-4711 --wait 120

# Mint a token and print only its claims. Without --env-out the token is discarded.
$PY $R mint --call demo-42 --tester guest-vision-4711-0a1b2c3d
# Write a docker env file (mode 0600, no overwrite). Delete it after use.
$PY $R mint --call demo-42 --tester guest-vision-4711-0a1b2c3d --env-out /tmp/vision.env

# Find, mint and run. Without --alias the runner makes one and prints it.
$PY $R start --call demo-42 --alias vision-4711 \
  --image typed-vision-ci --model-dir /data/models/gemma-4-31B-it --mem 80

# Find and mint, then print the docker argv. Docker does not run.
$PY $R start --call demo-42 --alias vision-4711 --image typed-vision-ci \
  --model-dir /data/models/gemma-4-31B-it --dry-run
```

### Steps for the tester

1. Open the phone app or one Chrome tab. Do not use both.
2. Type the alias as display name. Type the meeting code. Start the meeting. Allow the camera. Keep the camera on.
3. Wait for the operator. The operator starts the runner after you join.
4. Do not take a photo, do not switch the camera and do not tap Record.

The test time is 15 minutes minus the model load time.

## Container flags

`start` runs the container with these flags: `--rm --init --gpus 1`, `--network rs-vision` (a user bridge network; the runner makes it if necessary; no port is published), `--read-only --tmpfs /tmp`, `--memory <mem>g --memory-swap <mem>g`, `--pids-limit 512`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--label heavy.unit=$HEAVY_UNIT`, and the model directory mounted read-only at `/model`.

## heavy

If `HEAVY_UNIT` is not set, `start` runs itself again under `heavy --class gpu-llm --mem <mem>G`. The inner run finds the tester and mints the token after heavy gives the slot. Thus a long wait for the slot does not use the token time. If heavy stops the job and runs it again, the inner run mints a new token. Use `--no-heavy` to refuse a start without `HEAVY_UNIT`.

## Tests

```sh
backend/.venv/bin/python -m pytest -q scripts/vision-runner
```

The tests use a mocked LiveKit API. They need no network, no docker and no GPU. CI runs them in the backend job.

## No synthetic GPU startup check

The runner has no `gpu-check` subcommand. PR 1 at commit 4700886 has no startup-check mode or synthetic mode:

- The launcher `agent.vision_ci` takes no arguments. It needs a valid, unexpired room token before it loads the model (`Settings.from_env`).
- The model child `agent.vision_ci_model` needs `--listen-fd`, an inherited IPv4 loopback socket. It writes `VISION_MODEL_RUNTIME` and `VISION_MODEL_FAILURE` lines to stderr. It writes no line when warmup succeeds. After warmup it serves until it is stopped. Thus it does not exit with a pass result.

A check without a room and without a token needs a mode in the container. For example: `python -m agent.vision_ci_model --check --model-dir /model` that loads the model, runs the warmup, writes one fixed-format result line and exits. When PR 1 has such a mode, add `gpu-check --image IMG --model-dir DIR` here: `--network none`, read-only model mount, `--memory`, heavy wrapping, and print only the fixed-format lines.
