# Local test environment (RTX 3090 box)

A complete copy of the system on one machine, with no cloud dependencies
except edge-tts and map tiles. It uses only local models, so tests spend no
LiveKit Cloud quota and can run as often as we like. It runs on
`28palomas-rtx3090` (`ssh jcl5m1@28palomas-rtx3090`) under `~/rs-testenv/`,
needs no sudo or Docker, and shares the GPU politely: the GPU services run only
during a test run.

| Piece | Production | Local test environment |
|---|---|---|
| LiveKit | LiveKit Cloud | self-hosted `livekit-server` (single binary), port 7880, webhooks to the local backend |
| Database | Postgres (GCP VM) | Postgres 16 from pixi, `~/rs-testenv/pgdata`, port 5432 |
| Storage | GCS | local disk (`backend/app/local_storage.py`), HMAC-signed URLs served by the backend |
| Backend | Docker on the VM | uvicorn from `backend/.venv`, port 8000, test endpoints on |
| Agent STT | LiveKit Inference (Deepgram) | Whisper Large v3 Turbo on the local speech server (`local_speech/`), port 8400 |
| Agent LLM | LiveKit Inference (Kimi K2.6) | Qwen3-4B-Instruct-2507 on vLLM, port 8401 |
| Agent TTS | LiveKit Inference (Aura-2) | Kokoro-82M on the local speech server |
| Turn detection | LiveKit Inference | on-device `v1-mini` model |
| Recording (egress) | LiveKit Cloud egress | **not available** (needs Docker); the recording e2e tests skip |
| Mobile | devices | Flutter SDK + headless Android emulator (KVM, software GPU), `flutter.sh` |

The agent picks local models through `local:` model IDs (`agent/agent/models.py`).
The generated `~/rs-testenv/agent.env` and `~/rs-testenv/backend.env` hold the
settings; secrets are in `~/rs-testenv/secrets.env` (mode 0600, created once).

## Scripts

| Script | What |
|---|---|
| `setup.sh` | install or update everything; idempotent |
| `up.sh [service ...]` | start services (`postgres livekit speech llm backend agent translation`) as systemd user units `rs-*` and wait for health checks; logs in `~/rs-testenv/logs/` |
| `down.sh [--all]` | stop the units and free the GPU (`--all` also stops Postgres) |
| `run-tests.sh [--pull] [--keep-up] [suite ...]` | run `backend agent e2e flutter` and write `~/rs-testenv/results/<time>/` (JUnit XML, logs, `summary.md`; `results/latest` links to the newest run) |
| `flutter.sh setup\|test\|stop` | Flutter / Android SDKs (`~/rs-testenv/sdk`), analyze, unit tests, debug APKs, emulator smoke test |
| `install-timer.sh [--remove]` | nightly `run-tests.sh --pull` at 03:30 (systemd user timer `rs-testenv-nightly`) |

```bash
cd ~/rs-testenv/repo
scripts/testenv/setup.sh                 # first time, or after dependency changes
scripts/testenv/run-tests.sh             # everything; stops the stack afterwards
scripts/testenv/run-tests.sh --keep-up e2e   # leave it running to poke at it
```

While the stack is up, the web client is at `http://<3090 Tailscale IP>:8000/`.

## GPU and resources

During a run: vLLM takes about 10.4 GB (`LLM_GPU_FRACTION=0.42`) and the speech
server about 3 GB (Whisper Turbo + Kokoro). Everything is stopped afterwards,
unless `--keep-up` is given. The emulator renders in software, so it uses no
GPU memory. On disk: about 11 GB of SDKs, 12 GB of pub/Gradle caches, and the
model weights in `~/.cache/huggingface`.

Each Android build of `flutter.sh` (and the integration test, which also starts
Gradle) runs under `heavy --class gradle --mem $BUILD_MEM` when `heavy` is on
the PATH or in `~/rs-testenv/bin`. Without `heavy`, the build runs directly.
`BUILD_HEAP` sets the heap of the Gradle JVM. No Gradle or Kotlin daemon stays
after a build. The measured values are in the comment in `flutter.sh`.

## Failure reports

If `AGENT_TRIGGER_URL` and `AGENT_TRIGGER_TOKEN` are set in `secrets.env`, a
failing run posts its summary to the Discord agent harness. The trigger
`remotesupport-testenv` sends it to the `ci-remotesupportlivekit` channel.

## Differences from production worth knowing

- **Answer quality:** the local LLM is much smaller than Kimi K2.6. Tests check
  that the agent answers, not how well.
- **Kokoro has no Tagalog voice.** The translation worker keeps its edge-tts
  voices (free, but online).
- **The test browser's private-network checks are relaxed** (`E2E_LOCAL_NETWORK=1`
  in `tests/e2e/conftest.py`), because LiveKit runs on a private address here.
- **`/show` may fetch the local test assets** through
  `MEDIA_CHECK_PRIVATE_URL_ALLOWLIST`. Everything else private stays blocked,
  as in production.
