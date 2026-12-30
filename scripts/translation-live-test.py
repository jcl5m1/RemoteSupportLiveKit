#!/usr/bin/env python3
"""End-to-end test of a translation call through the backend (docs/13).

A synthetic Spanish-speaking person joins a translation call as the app does:
``POST /v1/translation-calls/<call>/join`` with an answer to the consent question
(#2641). The script makes no LiveKit token itself. It then

  * publishes microphone audio (edge-tts generated speech from the test corpus),
  * records the ``translation-<identity>`` feed of the other person: what the
    app user hears (a speaker never receives their own relay),
  * re-transcribes the recording with local whisper and compares it against
    the corpus reference translation.

The other person is the app (translation_mobile): open the printed link on the
emulator, and answer the question there. ``--listener`` joins a second synthetic
person instead.

    agent/.venv/bin/python scripts/translation-live-test.py              # with the app
    agent/.venv/bin/python scripts/translation-live-test.py --listener   # without

BACKEND_URL (default http://127.0.0.1:8000) is a backend with
TRANSLATION_CALLS_ENABLED=true, with the translation worker running
(``python -m agent.translation_worker start``). Use a local stack without
LiveKit Cloud. The script refuses a public backend unless APPROVED_LIVEKIT_USAGE=1
is set, after the user approved the quota.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))

from livekit import rtc  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("translation-live-test")

BACKEND_URL = os.environ.get("BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
RELAY_WAV = Path("/tmp/relay-to-app.wav")
ES_SENTENCE_IDX = [0, 7, 15]  # corpus sentences the synthetic peer speaks
SPEAK_LANGUAGE = "es"
EXPECTED_RELAY_LANGUAGE = "en"  # ENGLISH_RELAY is the default mode


def _post(call: str, name: str, consent: dict | None) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{BACKEND_URL}/v1/translation-calls/{call}/join",
        data=json.dumps({"display_name": name, "consent": consent}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "translation-live-test"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def _join(call: str, name: str) -> dict:
    """Join as a synthetic person: no person speaks, so the script agrees."""
    status, body = _post(call, name, None)
    if status != 403 or body["error"]["code"] != "consent_required":
        raise SystemExit(f"the server did not ask for consent: HTTP {status} {body}")
    version = body["error"]["details"]["consent_text_version"]
    status, body = _post(call, name, {"accepted": True, "consent_text_version": version})
    if status != 200:
        raise SystemExit(f"join failed: HTTP {status} {body}")
    return body["livekit"]


def _refuse_cloud() -> None:
    """A join starts the worker, so check before the first request."""
    host = urlsplit(BACKEND_URL).hostname or ""
    try:
        local = ipaddress.ip_address(host).is_private
    except ValueError:
        local = host == "localhost"
    if not local and os.environ.get("APPROVED_LIVEKIT_USAGE") != "1":
        raise SystemExit(f"{host} is not a local backend: ask the user before you spend quota")


async def main() -> int:
    _refuse_cloud()
    call = f"live-{int(time.time())}"
    speaker = _join(call, "Speaker")
    link = urlencode({"server": BACKEND_URL, "call": call, "name": "App", "lang": "zh"})
    logger.info("app link: translationmobile://join?%s", link)

    room = rtc.Room()
    relay_frames: list[rtc.AudioFrame] = []
    agent_joined = asyncio.Event()
    own_feed = f"translation-{speaker['identity']}"

    @room.on("track_subscribed")
    def _on_track(track: rtc.Track, pub, participant):
        if not pub.name.startswith("translation-") or pub.name == own_feed:
            return
        logger.info("subscribed to relay feed %s", pub.name)

        async def record():
            stream = rtc.AudioStream(track)
            async for ev in stream:
                relay_frames.append(ev.frame)

        asyncio.create_task(record())

    @room.on("participant_connected")
    def _on_connect(p: rtc.RemoteParticipant):
        logger.info("participant joined: %s", p.identity)
        if p.identity.startswith("agent-"):
            agent_joined.set()

    await room.connect(speaker["ws_url"], speaker["token"])
    logger.info("synthetic peer joined as %s", speaker["identity"])
    listener = rtc.Room()
    if "--listener" in sys.argv:
        creds = _join(call, "Listener")
        await listener.connect(creds["ws_url"], creds["token"])
    # A declaration is more reliable than first-utterance detection.
    await asyncio.sleep(3)
    await room.local_participant.publish_data(
        json.dumps({"preferred_language": SPEAK_LANGUAGE}).encode(),
        topic="rs.translation.control",
        reliable=True,
    )

    # Publish a mic track so the bridge has an audio publication to attach to.
    source = rtc.AudioSource(16000, 1)
    track = rtc.LocalAudioTrack.create_audio_track("mic", source)
    await room.local_participant.publish_track(
        track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )

    try:
        await asyncio.wait_for(agent_joined.wait(), timeout=90)
    except asyncio.TimeoutError:
        # The agent may have finished joining before we connected — check the
        # participant list we got at connect time.
        if any(p.identity.startswith("agent-") for p in room.remote_participants.values()):
            logger.info("agent already present in participant list")
        else:
            logger.error("translation-agent did not join within 90s")
            return 1

    # Wait for the other person; then give the bridge a moment for the feeds.
    for _ in range(120):
        if sum(not p.identity.startswith("agent-") for p in room.remote_participants.values()):
            break
        await asyncio.sleep(1)
    else:
        logger.error("no other person joined within 120 s")
        return 1
    await asyncio.sleep(8)

    from agent.translation.synthesizer import EdgeTTSSynthesizer  # noqa: PLC0415
    from tests.translation_corpus import SENTENCES  # noqa: PLC0415

    tts = EdgeTTSSynthesizer(sample_rate=16000)
    for idx in ES_SENTENCE_IDX:
        sentence = SENTENCES[SPEAK_LANGUAGE][idx]
        logger.info('speaking [%d]: "%s"', idx, sentence)
        pcm = await tts.synthesize(sentence, SPEAK_LANGUAGE)
        for off in range(0, len(pcm), 320):  # 10ms @ 16kHz PCM16
            chunk = pcm[off : off + 320].ljust(320, b"\x00")
            await source.capture_frame(
                rtc.AudioFrame(
                    data=chunk,
                    sample_rate=16000,
                    num_channels=1,
                    samples_per_channel=160,
                )
            )
        await asyncio.sleep(2.5)  # let the bridge finalize + relay

    # Translation + TTS run behind the STT final; give the relay time to
    # arrive before hanging up.
    await asyncio.sleep(float(os.environ.get("RELAY_WAIT_SECONDS", "150")))
    await listener.disconnect()
    await room.disconnect()

    if not relay_frames:
        logger.error("no relay audio received — FAIL")
        return 1

    sample_rate = relay_frames[0].sample_rate
    if any(f.sample_rate != sample_rate for f in relay_frames):
        logger.warning("mixed sample rates in recording; using %d", sample_rate)
    with wave.open(str(RELAY_WAV), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"".join(f.data for f in relay_frames))
    logger.info(
        "recorded %d frames of relay audio @%dHz -> %s",
        len(relay_frames), sample_rate, RELAY_WAV,
    )

    from faster_whisper import WhisperModel  # noqa: PLC0415

    model = WhisperModel(
        os.environ.get("TRANSLATION_TEST_WHISPER_MODEL", "small"),
        device="auto",
        compute_type="int8",
    )
    segments, info = model.transcribe(
        str(RELAY_WAV), language=EXPECTED_RELAY_LANGUAGE, vad_filter=True
    )
    heard = " ".join(s.text for s in segments).strip()
    logger.info("relay transcribed as (%s): %s", info.language, heard)

    import difflib  # noqa: PLC0415
    import re  # noqa: PLC0415

    def norm(t: str) -> str:
        t = re.sub(r"[\s.,!?;:'\"，。！？、¿¡]+", "", t.lower())
        if any("\u4e00" <= ch <= "\u9fff" for ch in t):
            from opencc import OpenCC  # noqa: PLC0415

            t = OpenCC("t2s").convert(t).replace("您", "你")
        return t

    expected = " ".join(SENTENCES[EXPECTED_RELAY_LANGUAGE][i] for i in ES_SENTENCE_IDX)
    score = difflib.SequenceMatcher(None, norm(heard), norm(expected)).ratio()
    # The app rejoins mid-run, so the feed may only carry a subset of the
    # relayed sentences — score each reference separately and count matches.
    per_sentence = [
        difflib.SequenceMatcher(
            None, norm(heard), norm(SENTENCES[EXPECTED_RELAY_LANGUAGE][i])
        ).ratio()
        for i in ES_SENTENCE_IDX
    ]
    matched = sum(1 for s in per_sentence if s >= 0.55)
    logger.info(
        "similarity vs all references: %.2f; per-sentence=%s; matched %d/%d",
        score, [round(s, 2) for s in per_sentence], matched, len(ES_SENTENCE_IDX),
    )

    # The more sentences arrive, the lower each single score: a relay with all
    # three gives about 0.5 each. The score against the full text covers that.
    ok = info.language == EXPECTED_RELAY_LANGUAGE and (score >= 0.8 or matched >= 1)
    logger.info("LIVE TEST %s", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
