#!/usr/bin/env python3
"""Self-hosted speech models for the support agent: STT and TTS.

OpenAI-compatible endpoints in front of local models on a GPU box, so the
agent's speech costs nothing and never touches LiveKit Inference quota:

    POST /v1/audio/transcriptions   multipart: file=<wav>, model=<id>, language=<iso>
      -> {"text": "...", "model": "...", "language": "...", "audio_s": 2.1, "compute_s": 0.08}
    POST /v1/audio/speech           JSON: {"model": "kokoro", "input": "...", "voice": "af_heart",
                                           "response_format": "pcm" | "wav"}
      -> 24 kHz 16-bit mono audio
    GET  /v1/models
    GET  /healthz

Models (``--models``, loaded on first use):
    qwen3-asr-1.7b, qwen3-asr-0.6b      Qwen3-ASR (transformers, bf16)
    whisper-large-v3-turbo, whisper-large-v3   faster-whisper (CTranslate2, fp16)
    kokoro                               Kokoro-82M TTS (en, es, zh, ja, fr, hi, it, pt; no Tagalog)

The GPU is shared, so a model is unloaded after ``--idle-unload`` seconds
without requests (default 15 min); the next request reloads it (a few seconds).
Requests run one at a time on the GPU -- enough for a handful of live calls,
since an utterance takes ~0.05-0.3 s to transcribe.

Run with run.sh (it puts the pip-installed CUDA libraries CTranslate2 needs on
the loader path). Anyone who can reach the port can use it: bind it to a
private interface (e.g. the Tailscale IP), not the internet, or set --api-key.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import hmac
import io
import logging
import threading
import time
import wave
from collections.abc import Callable
from contextlib import asynccontextmanager

import numpy as np
import uvicorn
from fastapi import FastAPI, File, Form, Header, HTTPException, Response, UploadFile
from pydantic import BaseModel

SR = 16000
log = logging.getLogger("local_stt")

# ISO-639-1 (what the agent sends) -> each family's language argument.
QWEN_LANG = {"en": "English", "zh": "Chinese", "es": "Spanish", "tl": "Filipino", "fil": "Filipino",
             "ja": "Japanese", "ko": "Korean", "fr": "French", "de": "German", "vi": "Vietnamese"}
WHISPER_LANG = {"fil": "tl"}
# "cuda" or "cpu" for Whisper and Kokoro; set by --device.
DEVICE = "cuda"


def _qwen(repo: str) -> Callable[[np.ndarray, str | None], str]:
    import torch
    from qwen_asr import Qwen3ASRModel

    m = Qwen3ASRModel.from_pretrained(repo, dtype=torch.bfloat16, device_map="cuda:0",
                                      max_inference_batch_size=1, max_new_tokens=256)

    def run(audio: np.ndarray, lang: str | None) -> str:
        return m.transcribe(audio=(audio, SR), language=QWEN_LANG.get(lang or ""))[0].text.strip()

    return run


def _whisper(repo: str) -> Callable[[np.ndarray, str | None], str]:
    from faster_whisper import WhisperModel

    # CTranslate2 has no CUDA build for aarch64 (gx10): use int8 on the CPU there.
    m = (WhisperModel(repo, device="cuda", compute_type="float16") if DEVICE == "cuda"
         else WhisperModel(repo, device="cpu", compute_type="int8"))

    def run(audio: np.ndarray, lang: str | None) -> str:
        segs, _ = m.transcribe(audio, language=WHISPER_LANG.get(lang or "", lang) or None,
                               beam_size=1, condition_on_previous_text=False)
        return "".join(s.text for s in segs).strip()

    return run


# Kokoro voice prefix -> its pipeline language code ("af_heart" -> "a").
KOKORO_LANGS = set("abefhijpz")
TTS_SR = 24000


def _kokoro() -> Callable[[str, str, float], np.ndarray]:
    from kokoro import KPipeline

    pipelines: dict[str, KPipeline] = {}

    def run(text: str, voice: str, speed: float) -> np.ndarray:
        lang = voice[:1] if voice[:1] in KOKORO_LANGS else "a"
        if lang not in pipelines:
            pipelines[lang] = KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M", device=DEVICE)
        chunks = [np.asarray(r.audio, np.float32) for r in pipelines[lang](text, voice=voice, speed=speed)
                  if r.audio is not None]
        return np.concatenate(chunks) if chunks else np.zeros(0, np.float32)

    return run


LOADERS: dict[str, Callable[[], Callable]] = {
    "kokoro": _kokoro,
    "qwen3-asr-1.7b": lambda: _qwen("Qwen/Qwen3-ASR-1.7B"),
    "qwen3-asr-0.6b": lambda: _qwen("Qwen/Qwen3-ASR-0.6B"),
    "whisper-large-v3-turbo": lambda: _whisper("mobiuslabsgmbh/faster-whisper-large-v3-turbo"),
    "whisper-small": lambda: _whisper("Systran/faster-whisper-small"),
    "whisper-large-v3": lambda: _whisper("Systran/faster-whisper-large-v3"),
}


TTS_MODELS = {"kokoro"}


class SpeechRequest(BaseModel):
    """OpenAI /v1/audio/speech body. Kokoro voices: af_heart (en), ef_dora (es), zf_xiaobei (zh), ..."""

    model: str
    input: str
    voice: str = "af_heart"
    response_format: str = "pcm"
    speed: float = 1.0


class Models:
    """Lazily loaded models, unloaded when idle. One GPU job at a time."""

    def __init__(self, enabled: list[str], idle_unload_s: float) -> None:
        self.enabled = enabled
        self.idle_unload_s = idle_unload_s
        self._loaded: dict[str, Callable] = {}
        self._last_used: dict[str, float] = {}
        self._gpu = threading.Lock()

    def run(self, model: str, *args):
        """Run one request on a model (loading it first if needed) -> (result, seconds)."""
        with self._gpu:
            if model not in self._loaded:
                t0 = time.perf_counter()
                self._loaded[model] = LOADERS[model]()
                log.info("loaded %s in %.1f s", model, time.perf_counter() - t0)
            t0 = time.perf_counter()
            result = self._loaded[model](*args)
            self._last_used[model] = time.monotonic()
            return result, time.perf_counter() - t0

    def unload_idle(self) -> None:
        with self._gpu:
            now = time.monotonic()
            idle = [m for m in self._loaded if now - self._last_used.get(m, 0) > self.idle_unload_s]
            for m in idle:
                del self._loaded[m]
                log.info("unloaded %s (idle)", m)
            if idle:
                gc.collect()
                try:
                    import torch

                    torch.cuda.empty_cache()
                except ImportError:
                    pass


def decode_wav(data: bytes) -> np.ndarray:
    """16-bit PCM WAV (any rate, mono or multi-channel) -> mono float32 at 16 kHz."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2:
                raise ValueError("expected 16-bit PCM")
            rate, ch = w.getframerate(), w.getnchannels()
            pcm = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    except (wave.Error, EOFError) as e:
        raise ValueError(f"not a WAV file: {e}") from e
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    if rate != SR and len(pcm):
        n = round(len(pcm) * SR / rate)
        pcm = np.interp(np.linspace(0, len(pcm) - 1, n), np.arange(len(pcm)), pcm).astype(np.float32)
    return pcm


def build_app(models: Models, api_key: str | None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async def janitor() -> None:  # unload idle models to free the shared GPU
            while True:
                await asyncio.sleep(30)
                await asyncio.to_thread(models.unload_idle)

        task = asyncio.create_task(janitor())
        yield
        task.cancel()

    app = FastAPI(title="local-speech", lifespan=lifespan)

    def check_key(authorization: str | None) -> None:
        if api_key and not hmac.compare_digest(authorization or "", f"Bearer {api_key}"):
            raise HTTPException(401, "bad API key")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "loaded": sorted(models._loaded)}

    @app.get("/v1/models")
    async def list_models() -> dict:
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in models.enabled]}

    @app.post("/v1/audio/transcriptions")
    async def transcriptions(
        file: UploadFile = File(...),
        model: str = Form(...),
        language: str | None = Form(None),
        authorization: str | None = Header(None),
    ) -> dict:
        check_key(authorization)
        if model not in models.enabled:
            raise HTTPException(400, f"unknown model {model!r}; have {models.enabled}")
        try:
            audio = decode_wav(await file.read())
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        lang = (language or "").split("-")[0].lower() or None
        text, compute_s = await asyncio.to_thread(models.run, model, audio, lang)
        return {"text": text, "model": model, "language": lang,
                "audio_s": round(len(audio) / SR, 3), "compute_s": round(compute_s, 4)}

    @app.post("/v1/audio/speech")
    async def speech(body: SpeechRequest, authorization: str | None = Header(None)) -> Response:
        check_key(authorization)
        if body.model not in models.enabled or body.model not in TTS_MODELS:
            raise HTTPException(400, f"unknown TTS model {body.model!r}")
        if body.response_format not in ("pcm", "wav"):
            raise HTTPException(400, "response_format must be pcm (24 kHz s16le mono) or wav")
        audio, compute_s = await asyncio.to_thread(models.run, body.model, body.input, body.voice, body.speed)
        pcm = (np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes()
        headers = {"X-Compute-Seconds": f"{compute_s:.4f}"}
        if body.response_format == "pcm":
            return Response(pcm, media_type="audio/pcm", headers=headers)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(TTS_SR)
            w.writeframes(pcm)
        return Response(buf.getvalue(), media_type="audio/wav", headers=headers)

    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host", default="127.0.0.1", help="bind address (use a private/Tailscale IP)")
    ap.add_argument("--port", type=int, default=8400)
    ap.add_argument("--models", default="qwen3-asr-1.7b,whisper-large-v3-turbo,kokoro",
                    help=f"comma list from {sorted(LOADERS)}")
    ap.add_argument("--preload", default="", help="comma list of models to load at startup")
    ap.add_argument("--idle-unload", type=float, default=900, help="seconds idle before unloading a model")
    ap.add_argument("--api-key", default=None, help="require 'Authorization: Bearer <key>'")
    ap.add_argument("--device", choices=["cuda", "cpu"], default="cuda",
                    help="device for Whisper and Kokoro (Qwen3-ASR always uses cuda)")
    args = ap.parse_args()
    global DEVICE
    DEVICE = args.device
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    enabled = [m.strip() for m in args.models.split(",") if m.strip()]
    unknown = set(enabled) - set(LOADERS)
    if unknown:
        raise SystemExit(f"unknown models: {sorted(unknown)}")
    models = Models(enabled, args.idle_unload)
    for m in filter(None, (p.strip() for p in args.preload.split(","))):
        # load + warm up
        if m in TTS_MODELS:
            models.run(m, "Hello.", "af_heart", 1.0)
        else:
            models.run(m, np.zeros(SR // 2, np.float32), "en")
    uvicorn.run(build_app(models, args.api_key), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
