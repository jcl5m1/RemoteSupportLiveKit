"""LocalSTT: spec parsing and the HTTP round trip (against a fake server)."""

from __future__ import annotations

import wave
from io import BytesIO

import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from livekit import rtc
from livekit.agents import APIConnectOptions, APIError, stt

from agent.local_stt import LocalSTT, from_spec


def test_from_spec() -> None:
    assert from_spec("deepgram/nova-3:en", "http://x") is None
    s = from_spec("local:whisper-large-v3-turbo:tl", "http://gpu:8400/")
    assert isinstance(s, LocalSTT)
    assert (s.model, s._language, s._url) == (
        "whisper-large-v3-turbo", "tl", "http://gpu:8400/v1/audio/transcriptions"
    )
    assert from_spec("local:qwen3-asr-1.7b", "http://x")._language is None


def _frame(seconds: float = 0.5, rate: int = 48000) -> rtc.AudioFrame:
    n = int(seconds * rate)
    pcm = (np.sin(np.arange(n) / 20) * 3000).astype(np.int16)
    return rtc.AudioFrame(pcm.tobytes(), rate, 1, n)


@pytest.fixture
async def fake_server():
    seen: list[dict] = []

    async def handle(request: web.Request) -> web.Response:
        form = await request.post()
        with wave.open(BytesIO(form["file"].file.read())) as w:
            seen.append({
                "model": form["model"], "language": form.get("language"),
                "rate": w.getframerate(), "frames": w.getnframes(),
                "auth": request.headers.get("Authorization"),
            })
        if form["model"] == "broken":
            return web.Response(status=500, text="boom")
        return web.json_response({"text": "hello there", "language": form.get("language")})

    app = web.Application()
    app.router.add_post("/v1/audio/transcriptions", handle)
    server = TestServer(app)
    await server.start_server()
    yield str(server.make_url("")), seen
    await server.close()


async def test_recognize_posts_wav_and_returns_final(fake_server) -> None:
    url, seen = fake_server
    s = LocalSTT(base_url=url, model="whisper-large-v3-turbo", language="tl", api_key="k")
    ev = await s.recognize([_frame(), _frame()])
    await s.aclose()
    assert ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT
    assert ev.alternatives[0].text == "hello there"
    assert seen == [{"model": "whisper-large-v3-turbo", "language": "tl", "rate": 48000,
                     "frames": 48000, "auth": "Bearer k"}]


async def test_server_error_is_an_api_error(fake_server) -> None:
    url, _ = fake_server
    s = LocalSTT(base_url=url, model="broken")
    with pytest.raises(APIError):  # retries exhausted -> surfaced as an API error
        await s.recognize([_frame()], conn_options=APIConnectOptions(max_retry=0))
    await s.aclose()
