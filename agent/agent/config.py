"""Agent worker settings.

STT and TTS are ``provider/model`` identifiers resolved through **LiveKit Cloud
Inference**, authenticated with ``LIVEKIT_API_KEY``. There are deliberately no
per-provider API keys: one vendor relationship, one bill (NFR-6). The LLM is our
own Gemma server (#2634).

Catalog verified 2026-08 against docs.livekit.io/agents/models/inference/.
Anthropic/Claude is **not** in the catalog -- an ``anthropic/*`` identifier will
not resolve. Re-verify before changing any of these; the catalog moves faster
than any doc.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    livekit_url: str
    livekit_api_key: str
    livekit_api_secret: str
    agent_name: str = "support-agent"

    # Backend
    backend_url: str = "http://localhost:8000"
    service_api_key: str

    # Models — STT and TTS via LiveKit Cloud Inference, LLM self-hosted
    stt_model: str = "deepgram/nova-3:en"
    # Our own Gemma (#2634). Only ``local:`` IDs work: agent/models.py refuses
    # each other ID, so no call can reach an outside LLM.
    llm_model: str = "local:gemma"
    # LiveKit Inference TTS format is ``provider/model:voice_id``.  The old
    # ``:en`` language suffix is not a valid voice id and causes the synthesizer
    # to emit no audio frames.  ``deepgram/aura-2:athena`` is the documented
    # sample voice for Deepgram Aura-2.
    tts_model: str = "deepgram/aura-2:athena"

    # Play tones instead of speech (dummy_tts.ToneTTS): no TTS credit, but the
    # caller hears no words. For tests only. Real speech also falls back to
    # tones for as long as the TTS model fails (models.make_agent_tts).
    use_dummy_tts: bool = False
    # The support stream uses the same model identifier but a SEPARATE STT
    # instance -- sharing one instance across two streams is not safe.
    support_stt_model: str | None = None

    # Self-hosted STT (local_speech/server.py), used when an STT model ID is
    # ``local:<model>[:<language>]`` -- e.g. ``local:whisper-large-v3-turbo:tl``.
    local_stt_url: str = "http://100.87.240.10:8400"
    local_stt_api_key: str | None = None
    # ``local:<model>`` LLM -> any OpenAI-compatible server (vLLM); ``local:``
    # TTS -> the local speech server. See agent/models.py.
    local_llm_url: str = "http://127.0.0.1:8401/v1"
    local_llm_api_key: str | None = None
    # Unix socket of the tunnel from gx10 (scripts/gemma/tunnel.sh). When set,
    # LOCAL_LLM_URL gives only the path, for example http://gemma/v1.
    local_llm_uds: str | None = None
    # Without a first token in this time, the caller hears that the AI is not
    # available (agent/gemma.py). The agent then checks Gemma at this interval.
    llm_first_token_seconds: float = 4.0
    llm_probe_seconds: float = 5.0
    llm_max_tokens: int = 300
    # A short hidden request before each answer: danger and necessary action
    # (agent/plan.py). After this time, the answer starts without it.
    llm_plan: bool = True
    llm_plan_seconds: float = 1.2
    # For a danger: a sentence at once, then an answer from hidden notes (agent/reason.py).
    # Later than llm_think_seconds after that sentence, the text of agent/plan.py is used.
    llm_think: bool = True
    llm_think_seconds: float = 4.0
    llm_temperature: float = 0.2  # low: fewer invented details
    local_tts_url: str = "http://100.87.240.10:8400"
    # End-of-turn detector: "auto" (LiveKit Inference v1, falling back to the
    # on-device model) or "v1-mini" (always on-device, needs no LiveKit Cloud).
    turn_detector_version: str = "auto"
    # Opt-in: add the newest caller camera frame to each caller turn for the
    # LLM (agent/vision_input.py). Off in production; the simulated caller
    # stack (scripts/sim-call/) turns it on. The LLM must accept images.
    agent_vision: bool = False

    @property
    def effective_support_stt_model(self) -> str:
        return self.support_stt_model or self.stt_model

    # Behaviour
    agent_wake_phrases: str = "hey assistant,hey agent,hey ai"
    heartbeat_seconds: int = 30

    # --- Failure log (#2616, agent/failures.py) -----------------------------
    # From the end of the caller's speech to the start of the agent's voice.
    slow_answer_seconds: float = 6.0
    no_answer_seconds: float = 20.0
    # Spoken feedback (agent/feedback.py). A comment ends after a silence, or at
    # the first pause after the maximum time.
    feedback_enabled: bool = True
    feedback_silence_seconds: float = 4.0
    feedback_no_speech_seconds: float = 10.0
    feedback_more_seconds: float = 6.0
    feedback_max_seconds: float = 120.0

    # --- The agent's own voice as a file (#2632, agent/voice_tap.py) ---------
    # Folder for the voice of live calls until the upload. Must be on a Docker
    # volume. Empty: the voice is not saved.
    agent_voice_dir: str = ""
    # Limits. One hour of speech is about 170 MB before compression. At a limit
    # the recording stops, the call goes on, and the failure log gets a row.
    agent_voice_max_mb: int = 350  # one call
    agent_voice_spool_max_mb: int = 2000  # all calls that wait for the upload
    agent_voice_min_free_mb: int = 1000  # free disk space that must stay

    # --- Translation bridge (agent_name="translation-agent") ----------------
    # Multilingual STT with provider-side language detection. Default is
    # AssemblyAI universal streaming multilingual: deepgram nova-3:multi is
    # NOT suitable — its multi subset excludes Chinese, and the gateway
    # rejects detect_language on it.
    translation_stt_model: str = "assemblyai/universal-streaming-multilingual"
    # Default relay mode for fresh rooms.
    translation_relay_mode: str = "ENGLISH_RELAY"
    # Comma-separated ``lang=provider/model:voice`` map; languages missing from
    # the map fall back to ``tts_model``.
    translation_tts_voices: str = "es=deepgram/aura-2:athena"
    # TTS backend for the spoken relay. "livekit" resolves voices through
    # Cloud Inference; only English deepgram/aura-2 is verified there
    # (#2620). "edge" uses edge-tts neural voices (network required); it is
    # the only backend verified to produce audio for en/zh/es/tl.
    translation_tts_backend: str = "edge"
    # Language spoken to a NATIVE_RELAY listener whose language is unknown.
    translation_fallback_language: str = "en"

    # --- Local development -------------------------------------------------
    # When true and LiveKit credentials are missing, the worker keeps the
    # container alive without connecting to LiveKit.
    allow_degraded_start: bool = False

    log_level: str = "INFO"

    @property
    def wake_phrases(self) -> tuple[str, ...]:
        return tuple(p.strip().lower() for p in self.agent_wake_phrases.split(",") if p.strip())

    @property
    def translation_voice_map(self) -> dict[str, str]:
        """Parse ``translation_tts_voices`` into a ``lang -> model:voice`` dict."""
        voices: dict[str, str] = {}
        for pair in self.translation_tts_voices.split(","):
            if "=" not in pair:
                continue
            lang, model = pair.split("=", 1)
            lang, model = lang.strip(), model.strip()
            if lang and model:
                voices[lang] = model
        return voices


@lru_cache
def get_agent_settings() -> AgentSettings:
    return AgentSettings()  # type: ignore[call-arg]
