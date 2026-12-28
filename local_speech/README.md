# Self-hosted speech: STT and TTS

The agent's speech-to-text normally runs on LiveKit Inference, which on the
Build plan shares a $2.50/month hard cap with the LLM and TTS. This runs
Qwen3-ASR and Whisper on our own GPU (the RTX 3090 box) behind an
OpenAI-compatible endpoint instead, plus Kokoro-82M text-to-speech
(`/v1/audio/speech`; English, Spanish, Mandarin and others, no Tagalog). The
local test environment ([scripts/testenv](../scripts/testenv/README.md)) uses
it for the agent's speech. It costs nothing per minute and, per the
[ASR benchmark](../tests/asr/ANALYSIS.md), is more accurate than the cloud
models for Mandarin and Tagalog.

| File | What |
|---|---|
| `server.py` | `POST /v1/audio/transcriptions` (WAV in, text out), `POST /v1/audio/speech` (text in, 24 kHz PCM/WAV out), `GET /v1/models`, `GET /healthz` |
| `run.sh` | creates the venv on first run (torch cu128, qwen-asr, faster-whisper, kokoro), starts the server |
| `latency_test.py` | end-to-end latency and accuracy from another machine, on the benchmark clips |
| `../agent/agent/local_stt.py`, `../agent/agent/models.py` | the agent side: `local:` STT, LLM and TTS model IDs |

## Run the server (on the GPU box)

```bash
local_speech/run.sh --host 100.87.240.10 --port 8400 --preload qwen3-asr-1.7b,whisper-large-v3-turbo
```

- Bind it to a private address. The Tailscale IP is reachable from the GX10;
  the production VM on GCP is not on the tailnet. `--api-key` adds a bearer
  token.
- Models load on first use (or at startup with `--preload`): Qwen3-ASR-1.7B
  plus Whisper Large v3 Turbo take about 6.9 GB of GPU memory together.
- `--device cpu` runs Whisper (int8) and Kokoro on the CPU. Use it on
  aarch64 (gx10): CTranslate2 has no CUDA build for aarch64. Qwen3-ASR always
  uses the GPU. The simulated caller stack (`scripts/sim-call/`) uses it.
- A model is unloaded after 15 min without requests (`--idle-unload`), because
  the GPU is shared. The next request reloads it in a few seconds.
- Requests run one at a time on the GPU.

On `28palomas-rtx3090` the test environment starts it as the systemd user
unit `rs-speech` (scripts/testenv/up.sh) and stops it after each run.

## Use it from the agent

```bash
# agent/.env
STT_MODEL=local:whisper-large-v3-turbo:tl     # or local:qwen3-asr-1.7b:zh, local:whisper-large-v3-turbo:en
LOCAL_STT_URL=http://100.87.240.10:8400
```

The server transcribes whole utterances, so the agent adds a Silero VAD
automatically. `AgentSession` turns it into a stream: VAD start/stop of speech,
then one final transcript per utterance, with no interim text. The support
transcriber does the same, through `SUPPORT_STT_MODEL` or `STT_MODEL`.

The LLM and TTS can be local too (see `agent/agent/models.py`):
`LLM_MODEL=local:<name>` with `LOCAL_LLM_URL` pointing at any OpenAI-compatible
server (the test environment runs vLLM with Qwen3-4B-Instruct), and
`TTS_MODEL=local:kokoro:<voice>` (`af_heart`, `ef_dora`, `zf_xiaobei`, ...) with
`LOCAL_TTS_URL` and `USE_DUMMY_TTS=false`. With all three local, a call spends no
LiveKit Inference quota.

## Measured (2026-10-31, GX10 → 3090 over Tailscale)

`latency_test.py`, 10 clips per language and condition. Each clip is cut where
the VAD would close the utterance (end of speech + 0.5 s). The 3090 is at
another site, with an 84 ms Tailscale ping over a direct (not relayed) path.

| Model | Audio | Error | Round trip p50 | p90 | GPU p50 | Network + queue p50 |
|---|---|---|---|---|---|---|
| Qwen3-ASR-1.7B | clean | 7.4% | 0.51 s | 1.15 s | 0.28 s | 0.20 s |
| Qwen3-ASR-1.7B | phone | 13.1% | 0.48 s | 1.13 s | 0.27 s | 0.20 s |
| Qwen3-ASR-1.7B | real | 9.6% | 1.31 s | 2.10 s | 0.71 s | 0.45 s |
| Whisper Large v3 Turbo | clean | 5.6% | 0.25 s | 0.27 s | 0.14 s | 0.11 s |
| Whisper Large v3 Turbo | phone | 12.0% | 0.26 s | 0.27 s | 0.14 s | 0.11 s |
| Whisper Large v3 Turbo | real | 8.5% | 0.31 s | 0.57 s | 0.15 s | 0.16 s |

Error is the mean over languages: WER, or CER on Simplified characters for
Mandarin. The averages hide the split the benchmark found, so pick the model
per language:

| Language (all conditions) | Qwen3-ASR-1.7B | Whisper Large v3 Turbo |
|---|---|---|
| English | 2.1% | 3.1% |
| Spanish | 1.5% | 2.6% |
| Mandarin (mainland) | **1.4%** | 3.6% |
| Mandarin (Taiwan) | 15.1% | 17.0% |
| Tagalog | 17.3% | **10.1%** |
| Taglish | 42.7% | **28.0%** |

Taiwan Mandarin is high for both because the real-speech clips (TV drama)
dominate that average.

- **The numbers agree with the benchmark,** so serving adds no accuracy loss.
  The latency after end of speech is the 0.5 s VAD wait plus the round trip:
  0.25–0.3 s for Whisper Turbo and 0.5–1.3 s for Qwen. For the cloud streaming
  models' numbers, see the batch-vs-streaming section of ANALYSIS.md.
- **Qwen ignores the language hint for Taglish.** Auto-detect and "Filipino"
  give the same 45% WER. Use Whisper for Tagalog and Taglish, and Qwen for
  Mandarin.
- **Next steps:**
  - route by caller language inside the agent instead of a fixed `STT_MODEL`;
  - try a streaming model (Qwen3-ASR via vLLM, see `tests/asr/bench_stream.py`)
    for interim text;
  - decide how production on GCP reaches the GPU: Tailscale on the VM, or a
    GPU instance.
