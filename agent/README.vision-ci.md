# Standalone typed vision participant (opt-in)

This container joins **one open meeting with exactly one human tester** using a pre-issued join token. This is not the two-client phone/browser connectivity test or a support session. Do not dispatch a support agent. It has no API keys, admin client, service endpoint, agent dispatch, or backend integration. It publishes no audio or video. The only reply path is directed room chat to the pre-paired tester. The regular agent and local demo entrypoints do not use this mode.

## Inputs and startup

Supply exactly these application inputs:

| Name | Purpose |
| --- | --- |
| `LIVEKIT_URL` | Uncredentialed `wss://` signaling URL; explicit `ws://127.0.0.1:<port>` for local testing only. |
| `LIVEKIT_TOKEN` | Injected secret: short-lived (at most 15 minutes remaining at startup) single-room **participant** JWT. It must bind the exact room and agent identity, with `roomJoin`, `canSubscribe`, and `canPublishData` true and `canPublish` false. No administrative, inference, media-publish, or other service grants. The room server authenticates the token; the launcher only refuses unsuitable visible claims. |
| `RS_ROOM` | Exact expected room name. |
| `RS_PARTICIPANT_IDENTITY` | Unique identity such as `agent-vision-<random>`. It must start with `agent` but must not be the reserved identity `agent`. |
| `RS_TESTER_IDENTITY` | The exact non-agent identity obtained by the host after the tester joins. This is not the display name. |
| `RS_SESSION_ID` | An opaque run ID assigned by the runner. Open meetings have no backend session ID. This is **not** a LiveKit participant SID or an authorization or routing input. |
| `MODEL_DIR` | Absolute path to a read-only, complete local copy of the official [`google/gemma-4-31B-it`](https://huggingface.co/google/gemma-4-31B-it) safetensors model and tokenizer/processor (280 visual soft tokens per image). No adapters or custom loader code. Obtain licensed model artifacts outside the container; nothing downloads at startup. |

Build from this directory for Linux with the NVIDIA Container Toolkit and a CUDA 13-compatible driver:

```sh
docker build -f Dockerfile.vision-ci -t typed-vision-ci .
```

The build uses a multi-architecture base image digest and a wheel-only, hash-checked lock. The two supported targets currently resolve identically. To update after editing `requirements.vision-ci.txt`, use uv 0.14.0 in a clean environment and review both resolutions:

```sh
for arch in aarch64 x86_64; do
  uv pip compile --no-config --no-header --no-annotate --no-emit-index-url \
    --only-binary :all: --python-version 3.13.15 --python-platform "${arch}-manylinux_2_36" \
    --generate-hashes -o "vision-${arch}.lock" requirements.vision-ci.txt
done
cmp vision-aarch64.lock vision-x86_64.lock && cp vision-aarch64.lock requirements.vision-ci.lock
```

If they differ, stop and review the platform differences rather than using one target's lock for both. The run example below is a starting point; the runner can add resource limits, job labels and private bridge networking. Do not publish ports.

Pass secrets via the CI runtime's environment injection. Don't pass the token as a literal Docker CLI argument or put it in an image layer. The example forwards existing variables by **name**, without putting the token value in arguments; set `MODEL_SNAPSHOT` on the host to the model directory before running. Mount the full cache if model files are symlinks into it or supply a self-contained snapshot. It must be readable by UID 65532.

```sh
docker run --rm --init --gpus 1 --read-only --tmpfs /tmp \
  --mount "type=bind,src=$MODEL_SNAPSHOT,dst=/model,readonly" \
  --env MODEL_DIR=/model --env LIVEKIT_URL --env LIVEKIT_TOKEN \
  --env RS_ROOM --env RS_PARTICIPANT_IDENTITY --env RS_TESTER_IDENTITY --env RS_SESSION_ID \
  typed-vision-ci
```

The command in an equivalent prepared environment is `python -B -u -m agent.vision_ci` from this directory. Do not publish a port. Restrict network access to the intended LiveKit signaling and media infrastructure. The model endpoint uses one private IPv4 loopback socket in the same container with no external listener; use a dedicated container network namespace rather than host or shared networking. The parent never passes the token to the model child in arguments, environment, or logs. The CI runtime, container host and anyone who can inspect the parent process environment must still be trusted; do not log environment dumps.

## Offline GPU startup check (no room)

On an approved GPU runner with the image and official model snapshot already available locally, run:

```sh
docker run --rm --init --pull never --network none --gpus 1 --read-only --tmpfs /tmp \
  --mount "type=bind,src=$MODEL_SNAPSHOT,dst=/model,readonly" \
  --env MODEL_DIR=/model typed-vision-ci --check
```

The direct entrypoint from `agent/` is `python -B -u -m agent.vision_ci --check`. Use the container command for network isolation. Set only the absolute, read-only `MODEL_DIR` as a launcher input: any `LIVEKIT_*` or `RS_*` variable, even empty, is refused. There is no room, token, listener, model download, or chat output. Use one native-BF16 CUDA device and the same memory sizing as room mode below.

The check loads the same model and runs the same inference warmup using six synthetic camera frames. The parent allows eight minutes for child startup, model loading, warmup and exit; synthetic inference has its existing 60-second deadline. The worker is reaped, with a short terminate/kill grace on failure or interruption. On success, stderr includes `model_runtime torch=<version> cuda=<version> capability=<major.minor>` and stdout contains exactly `VISION_MODEL_CHECK status=ok` with exit 0. Failures return nonzero with `model_check_failed reason=<code>` on stderr and, when available, an allowlisted `model_startup_failed` reason. This verifies startup and warmup, not room connectivity, chat quality, or production inference latency.

## Phone test and host pairing

1. Agree privately on a fresh meeting code and a one-time display alias. Use a consenting tester and synthetic, nonpersonal props. **The phone app and web client both log the tester's own typed messages to the backend, even with recording off.**
2. Join **before** the runner starts the container. Use the phone app **or** one Chrome tab, never both. In the app, enter the agreed display name and meeting code, tap **Start meeting**, allow camera access and keep the app open with the camera on. Model startup can take several minutes. Wait for the operator to confirm `camera_ready` in the launcher log before typing your question. Do not open the meeting link on a second device. During the test, do not take a photo, switch cameras or tap **Record**. Camera changes can terminate pairing; recording uses quota.
3. Outside the container, the trusted operator lists participants in the named room only. Require exactly one active, ordinary guest with the exact one-time alias. Abort on mismatch or ambiguity. Use that guest's current RTC identity as `RS_TESTER_IDENTITY`; never ask the tester to retrieve it. A rejoin creates a new identity and needs a new run. An alias is not authentication.
4. The host mints a separate token with the grants above, **not** a normal guest token with media publish permission. Omit the participant `kind` claim. Assign a friendly name such as `Vision demo` so chat does not display the raw identity. Only the resulting short-lived participant token goes to the container; no lookup or signing credentials do.

## Pairing and limits

1. The launcher warms BF16 inference on a synthetic image before it connects. It verifies the actual RTC room and self identity before allowing subscription or chat.
2. It pins the sole ordinary tester's first observed RTC SID and camera. There is no API lookup or auto-pairing with anyone else. The runtime is responsible for assigning the intended identity and issuing the correct token. This does not authenticate the human behind that identity.
3. Ask a typed question after `camera_ready`. The agent uses the six samples at 0–5 seconds relative to chat arrival with at most 0.5 seconds of backoff, a 4,096-token input limit and up to 96 new tokens. It does not publish truncated replies. The container allows 45 seconds for inference after sampling. It waits at most 60 seconds for the exact tester and usable camera. The test lasts at most the remaining token lifetime: for a fresh 15-minute token, subtract model load, warmup and connection time. The launcher reports whole seconds remaining after warmup and leaves on expiry.
4. Camera mute, camera loss/replacement (including two seconds without a usable frame once ready), another participant, tester departure, or an agent reconnect event ends the pairing. The launcher discards buffered frames and chat history and cancels any pending reply immediately; it never resumes a pairing. If camera unpublish, unsubscribe, or end-of-stream arrives first during hang-up, it waits at most three seconds, within the original room and token deadlines, for the pinned tester's RTC departure. It exits successfully only on that confirmed departure, not on camera loss alone. Packets already submitted to LiveKit cannot be recalled. Hang up in the call normally; this container does not call a backend hangup endpoint.

Use one BF16-capable CUDA device. The weights alone are about 62 GB (58 GiB); allow additional VRAM for the processor/model overhead, six images, and generation. An **80 GiB class device** is a reasonable starting point, not a universal measured minimum. On NVIDIA GB10 (identified by the standalone `GB10` token in the CUDA device name), both modes read BF16 tensors on demand during model construction to avoid retaining whole shard mappings. Other CUDA devices keep the standard loader. The GB10 reader requires the indexed BF16 checkpoint and the pinned Transformers/Safetensors interface; incomplete reads or an interface mismatch fail startup rather than falling back. Budget **75 GiB of incremental unified-memory use** and require **90 GiB host `MemAvailable` sustained for 60 seconds** before starting. The sizing run measured a 63.3 GiB incremental load peak; allow for other CPU and GPU work sharing that memory. Use a short-lived token with enough time left for warmup (bounded at eight minutes), connection and testing. Use only explicitly approved test rooms and material. Startup failures are intentionally logged without credentials, chat, identities or input paths.

## Local checks

`pytest -q tests/test_vision_ci.py tests/test_vision_demo.py` runs the mock tests. With test dependencies (including `livekit-api==1.2.3`) and a local LiveKit server binary (tested with 1.14.1), the separate `python -m tests.vision_ci_smoke --livekit-server /path/to/livekit-server` harness uses a temporary localhost-only LiveKit server, locally generated disposable test tokens and a synthetic CPU model double. It does not require model weights or a GPU. The smoke harness is not shipped in the image.
