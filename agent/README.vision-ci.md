# Standalone typed vision participant (opt-in)

This container joins **one existing LiveKit room**, as a participant, with a pre-issued join token. It has no API keys, admin client, service endpoint, agent dispatch, or backend integration. It publishes no audio or video. The only reply path is directed room chat to the pre-paired tester. The regular agent and local demo entrypoints do not use this mode.

## Inputs and startup

Supply exactly these application inputs:

| Name | Purpose |
| --- | --- |
| `LIVEKIT_URL` | Uncredentialed `wss://` signaling URL; explicit `ws://127.0.0.1:<port>` for local testing only. |
| `LIVEKIT_TOKEN` | Injected secret: short-lived (at most 15 minutes remaining at startup) single-room **participant** JWT. It must bind the exact room and agent identity, with `roomJoin`, `canSubscribe`, and `canPublishData` true and `canPublish` false. No administrative, inference, media-publish, or other service grants. The room server authenticates the token; the launcher only refuses unsuitable visible claims. |
| `RS_ROOM` | Exact expected room name. |
| `RS_PARTICIPANT_IDENTITY` | Exact assigned agent identity, starting with `agent`. |
| `RS_TESTER_IDENTITY` | Exact ordinary tester identity; it must not start with `agent`. |
| `RS_SESSION_ID` | Required opaque backend session ID. It is **not** a LiveKit participant SID and is not used to authorize, direct, or look up RTC traffic. |
| `MODEL_DIR` | Absolute path to a read-only, complete local copy of the official [`google/gemma-4-31B-it`](https://huggingface.co/google/gemma-4-31B-it) safetensors model and tokenizer/processor (280 visual soft tokens per image). No adapters or custom loader code. Obtain licensed model artifacts outside the container; nothing downloads at startup. |

Build from this directory for Linux with the NVIDIA Container Toolkit and a CUDA 13-compatible driver:

```sh
docker build -f Dockerfile.vision-ci -t typed-vision-ci .
```

Pass secrets via the CI runtime's environment injection. Don't pass the token as a literal Docker CLI argument or put it in an image layer. The example forwards existing variables by **name**, without putting the token value in arguments; set `MODEL_SNAPSHOT` on the host to the model directory before running. Mount the full cache if model files are symlinks into it or supply a self-contained snapshot. It must be readable by UID 65532.

```sh
docker run --rm --init --gpus 1 --read-only --tmpfs /tmp \
  --mount "type=bind,src=$MODEL_SNAPSHOT,dst=/model,readonly" \
  --env MODEL_DIR=/model --env LIVEKIT_URL --env LIVEKIT_TOKEN \
  --env RS_ROOM --env RS_PARTICIPANT_IDENTITY --env RS_TESTER_IDENTITY --env RS_SESSION_ID \
  typed-vision-ci
```

The command in an equivalent prepared environment is `python -B -u -m agent.vision_ci` from this directory. Do not publish a port. Restrict network access to the intended LiveKit signaling and media infrastructure. The model endpoint uses one private IPv4 loopback socket in the same container with no external listener; use a dedicated container network namespace rather than host or shared networking. The parent never passes the token to the model child in arguments, environment, or logs. The CI runtime, container host and anyone who can inspect the parent process environment must still be trusted; do not log environment dumps.

## Pairing and limits

1. Put only the pre-paired tester in the room, with a single unmuted camera. The launcher warms BF16 inference on a synthetic image before it connects. It verifies the actual RTC room and self identity before allowing subscription or chat.
2. It pins the sole ordinary tester's first observed RTC SID and camera. There is no API lookup or auto-pairing with anyone else. The runtime is responsible for assigning the intended identity and issuing the correct token. This does not authenticate the human behind that identity.
3. Ask a typed question after `camera_ready`. The agent uses the six samples at 0–5 seconds relative to chat arrival with at most 0.5 seconds of backoff, a 4,096-token input limit and up to 96 new tokens. It does not publish truncated replies. The local inference deadline is 25 seconds after sampling. The launcher waits at most 60 seconds for the exact tester and usable camera, and leaves on token expiry or after a maximum of 15 minutes connected.
4. Camera mute, camera loss/replacement (including two seconds without a usable frame once ready), another participant, tester departure, or an agent reconnect event ends the pairing. The launcher discards buffered frames and chat history, cancels any pending reply, and exits; it never resumes a pairing. Packets already submitted to LiveKit cannot be recalled. Hang up in the call normally; this container does not call a backend hangup endpoint. If the existing web client logs the tester's own chat to the backend, disabling recording does not turn that logging off.

Use one BF16-capable CUDA device. The weights alone are about 62 GB (58 GiB); allow additional VRAM for the processor/model overhead, six images, and generation. An **80 GiB class device** is a reasonable starting point, not a universal measured minimum. Use a short-lived token with enough time left for warmup (bounded at eight minutes), connection and testing. Use only explicitly approved test rooms and material. Startup failures are intentionally logged without credentials, chat, identities or input paths.

## Local checks

`pytest -q tests/test_vision_ci.py tests/test_vision_demo.py` runs the mock tests. With test dependencies (including `livekit-api==1.2.3`) and a local LiveKit server binary (tested with 1.14.1), the separate `python -m tests.vision_ci_smoke --livekit-server /path/to/livekit-server` harness uses a temporary localhost-only LiveKit server, locally generated disposable test tokens and a synthetic CPU model double. It does not require model weights or a GPU. The smoke harness is not shipped in the image.
