"""Self-hosted STT (``local_speech/server.py`` on a GPU box) for the agent.

Select it with ``STT_MODEL=local:<model>[:<language>]``, e.g.
``local:whisper-large-v3-turbo:tl`` or ``local:qwen3-asr-1.7b:zh``, and point
``LOCAL_STT_URL`` at the server. It costs nothing and never touches LiveKit
Inference quota (the LLM and TTS still do).

The server transcribes whole utterances, so this STT is non-streaming: the
agent's VAD (silero) cuts speech into utterances, and ``AgentSession`` wraps
it in a ``StreamAdapter``. Each final transcript arrives ~0.1-0.3 s (Whisper)
or ~0.3-1 s (Qwen) after the VAD closes the utterance; there are no interims.
"""

from __future__ import annotations

import aiohttp
from livekit import rtc
from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectionError,
    APIConnectOptions,
    APIStatusError,
    APITimeoutError,
    stt,
)
from livekit.agents.language import LanguageCode
from livekit.agents.types import NOT_GIVEN, NotGivenOr
from livekit.agents.utils import AudioBuffer

PREFIX = "local:"


class LocalSTT(stt.STT):
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        language: str | None = None,
        api_key: str | None = None,
    ) -> None:
        super().__init__(capabilities=stt.STTCapabilities(streaming=False, interim_results=False))
        self._url = base_url.rstrip("/") + "/v1/audio/transcriptions"
        self._model = model
        self._language = language
        self._api_key = api_key
        self._http: aiohttp.ClientSession | None = None

    @property
    def model(self) -> str:
        return self._model

    @property
    def provider(self) -> str:
        return "local"

    async def _recognize_impl(
        self,
        buffer: AudioBuffer,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> stt.SpeechEvent:
        lang = language if isinstance(language, str) else self._language
        form = aiohttp.FormData()
        form.add_field(
            "file", rtc.combine_audio_frames(buffer).to_wav_bytes(),
            filename="utterance.wav", content_type="audio/wav",
        )
        form.add_field("model", self._model)
        if lang:
            form.add_field("language", lang)
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        try:
            async with self._http.post(
                self._url, data=form, headers=headers,
                timeout=aiohttp.ClientTimeout(total=conn_options.timeout),
            ) as resp:
                if resp.status != 200:
                    raise APIStatusError(
                        f"local STT error: {await resp.text()}", status_code=resp.status
                    )
                body = await resp.json()
        except TimeoutError as e:
            raise APITimeoutError() from e
        except aiohttp.ClientError as e:
            raise APIConnectionError() from e
        return stt.SpeechEvent(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[
                stt.SpeechData(language=LanguageCode(body.get("language") or lang or ""),
                               text=body.get("text", ""))
            ],
        )

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.close()


def from_spec(spec: str, base_url: str, api_key: str | None = None) -> LocalSTT | None:
    """``local:<model>[:<language>]`` -> LocalSTT; any other model ID -> None."""
    if not spec.startswith(PREFIX):
        return None
    model, _, language = spec[len(PREFIX):].partition(":")
    return LocalSTT(base_url=base_url, model=model, language=language or None, api_key=api_key)
