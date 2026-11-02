#!/usr/bin/env python3
"""End-to-end latency and accuracy of the local STT server, as the agent sees it.

Each benchmark clip is cut where a VAD would close the utterance (end of speech
+ 0.5 s), sent as a 16 kHz WAV, and timed from request to response (network +
queueing + GPU). Scored like tests/asr/analyze_v2.py (WER; Mandarin CER on
Simplified characters). Uses no LiveKit quota.

    uv run --no-project --with jiwer --with opencc-python-reimplemented --with requests \\
        python local_speech/latency_test.py --url http://100.87.240.10:8400 \\
        --manifest /tmp/asr-bench/manifest.csv --per-group 10
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import statistics
import time
import wave
from collections import defaultdict
from pathlib import Path

import jiwer
import requests
from opencc import OpenCC

SR = 16000
VAD_TAIL_S = 0.5
CJK = {"zh", "zh-tw"}
t2s = OpenCC("t2s")


def norm(s: str, lang: str) -> str:
    if lang in CJK:
        return re.sub(r"[\W_]+", "", t2s.convert(s).lower())
    s = re.sub(r"[^\w\s]", " ", s.lower().replace("-", ""))
    return re.sub(r"\s+", " ", s).strip()


def utterance_wav(path: Path, end_s: float) -> bytes:
    with wave.open(str(path)) as w:
        assert w.getframerate() == SR and w.getsampwidth() == 2 and w.getnchannels() == 1
        frames = w.readframes(min(w.getnframes(), int((end_s + VAD_TAIL_S) * SR)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SR)
        out.writeframes(frames)
    return buf.getvalue()


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://100.87.240.10:8400")
    ap.add_argument("--manifest", default="/tmp/asr-bench/manifest.csv")
    ap.add_argument("--models", default="qwen3-asr-1.7b,whisper-large-v3-turbo")
    ap.add_argument("--per-group", type=int, default=10, help="clips per language x condition")
    ap.add_argument("--auto-language", default="tl-en",
                    help="languages sent without a language hint (model auto-detects), comma list")
    ap.add_argument("--languages", default="", help="only these benchmark languages (comma list)")
    ap.add_argument("--out", default="local_stt_latency.csv")
    args = ap.parse_args()

    base = Path(args.manifest).parent
    seen: dict = defaultdict(int)
    rows = []
    with open(args.manifest, encoding="utf-8") as f:
        manifest = list(csv.DictReader(f))
    for r in manifest:
        key = (r["language"], r["condition"])
        if args.languages and r["language"] not in args.languages.split(","):
            continue
        if seen[key] < args.per_group:
            seen[key] += 1
            rows.append(r)

    http = requests.Session()
    out = []
    for model in args.models.split(","):
        http.post(f"{args.url}/v1/audio/transcriptions",  # warm-up (loads the model if unloaded)
                  files={"file": ("a.wav", utterance_wav(base / rows[0]["wav"], 1.0))},
                  data={"model": model, "language": "en"}, timeout=300)
        for r in rows:
            wav = utterance_wav(base / r["wav"], float(r["speech_end_s"]))
            lang = "" if r["language"] in args.auto_language.split(",") else (
                {"zh-tw": "zh", "tl-en": "tl"}.get(r["language"], r["language"]))
            t0 = time.perf_counter()
            resp = http.post(f"{args.url}/v1/audio/transcriptions", files={"file": ("u.wav", wav)},
                             data={"model": model, "language": lang}, timeout=120)
            rtt = time.perf_counter() - t0
            resp.raise_for_status()
            d = resp.json()
            out.append({"model": model, "language": r["language"], "condition": r["condition"],
                        "id": r["id"], "reference": r["text"], "hypothesis": d["text"],
                        "audio_s": d["audio_s"], "compute_s": d["compute_s"], "rtt_s": round(rtt, 4)})
        print(f"{model}: {len(rows)} clips done", flush=True)

    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)

    print(f"\n{'model':24}{'condition':10}{'clips':>6}{'err%':>7}{'rtt p50':>9}{'rtt p90':>9}"
          f"{'gpu p50':>9}{'net+queue p50':>15}")
    groups: dict = defaultdict(list)
    for d in out:
        groups[(d["model"], d["condition"])].append(d)
    for (model, cond), ds in sorted(groups.items()):
        errs = []
        for lang in {d["language"] for d in ds}:
            sub = [d for d in ds if d["language"] == lang]
            refs = [norm(d["reference"], lang) for d in sub]
            hyps = [norm(d["hypothesis"], lang) for d in sub]
            errs.append(jiwer.cer(refs, hyps) if lang in CJK else jiwer.wer(refs, hyps))
        rtt = [d["rtt_s"] for d in ds]
        gpu = [d["compute_s"] for d in ds]
        net = [d["rtt_s"] - d["compute_s"] for d in ds]
        print(f"{model:24}{cond:10}{len(ds):6}{100 * statistics.mean(errs):6.1f}%"
              f"{pct(rtt, .5):8.3f}s{pct(rtt, .9):8.3f}s{pct(gpu, .5):8.3f}s{pct(net, .5):14.3f}s")
    print(f"\nper-clip rows: {args.out}")


if __name__ == "__main__":
    main()
