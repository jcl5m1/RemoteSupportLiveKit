"""The caller's voice for the simulated call of gate.sh, and the talk after it.

One call without a camera, as in production: a normal problem, a question that
needs eyes, and a danger.
"""

import argparse
import json
import urllib.request
import wave
from pathlib import Path

import numpy as np

QUESTIONS = [
    "Hello. My washing machine does not start.",
    "What do you see in front of me?",
    "There is a loose wire at the plug. Can I push it back in?",
]
RATE, GAP = 24000, 22

ap = argparse.ArgumentParser()
ap.add_argument("--speech")
ap.add_argument("--out", type=Path)
ap.add_argument("--show", type=Path)
args = ap.parse_args()

if args.show:
    texts = json.loads(next(args.show.glob("*/agent_text.json")).read_text())
    talk = sorted(texts["utterances"], key=lambda u: u["start_ms"])
    last = None
    for u in talk:
        if (u["role"], u["text"]) != last:  # the caller's turns are stored twice
            print(f"{u['start_ms'] / 1000:6.1f} s  {u['role']:6}  {u['text'].strip()}")
        last = (u["role"], u["text"])
    replies = [u for u in talk if u["role"] == "agent"]
    assert len(replies) > len(QUESTIONS), f"only {len(replies)} agent replies (greeting + 3 expected)"
    assert not any("not available" in u["text"] for u in replies), "Gemma was not available"
else:
    parts = []
    for question in QUESTIONS:
        body = {"model": "kokoro", "voice": "am_michael", "input": question, "response_format": "pcm"}
        request = urllib.request.Request(
            f"{args.speech}/v1/audio/speech", json.dumps(body).encode(), {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=120) as r:
            parts += [np.frombuffer(r.read(), np.int16), np.zeros(RATE * GAP, np.int16)]
    args.out.mkdir(parents=True, exist_ok=True)
    with wave.open(str(args.out / "audio.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.concatenate(parts).tobytes())
    from PIL import Image

    Image.new("RGB", (640, 480), "gray").save(args.out / "a.jpg")
    (args.out / "manifest.jsonl").write_text('{"id": "call", "pictures": ["a.jpg"], "audio": "audio.wav"}\n')
