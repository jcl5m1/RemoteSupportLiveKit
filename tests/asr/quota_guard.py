"""Approval gate for anything that spends finite LiveKit Cloud quota.

LiveKit Inference (cloud STT/TTS/LLM) on the free Build plan has a hard monthly
cap ($2.50 of credit: ~430 audio-minutes of Nova-3, ~1,000 of AssemblyAI
Universal-Streaming; 5 concurrent STT streams). Once it is
used up, every request -- including the production support agent's -- fails
with HTTP 429 until the 1st of the next month. So benchmark scripts must not
use it without the owner's explicit OK.

Every script that calls LiveKit Cloud inference calls require_approval() first:

- interactive terminal: shows what would be used and asks; **no answer within
  30 seconds, or anything but "yes", skips the cloud tests**;
- no terminal (cron, CI, an agent running the script): skips, because nobody
  can answer -- unless --approved-livekit-usage was passed, which the operator
  (or an agent, only after the owner approved in chat) adds deliberately.
"""

from __future__ import annotations

import select
import sys

BUILD_PLAN_CREDIT_USD = 2.50
PROMPT_TIMEOUT_S = 30

# LiveKit Inference STT, Build plan, USD per audio-minute (`lk docs pricing-info`,
# 2026-10-31). Matched by longest prefix of the model ID. Nova-3 is billed at the
# multilingual rate because the benchmark runs non-English languages.
STT_USD_PER_MIN = {
    "assemblyai/universal-3-5-pro": 0.0075,
    "assemblyai/universal-3-6-pro": 0.0075,
    "assemblyai/universal-streaming": 0.0025,  # also -multilingual
    "cartesia/ink-whisper": 0.003,
    "cartesia/ink-2": 0.009,
    "deepgram/flux-general-multi": 0.0078,
    "deepgram/flux": 0.0065,
    "deepgram/nova-2": 0.0058,
    "deepgram/nova-3-medical": 0.0077,
    "deepgram/nova-3": 0.0058,
    "google/": 0.0095,
    "inworld/": 0.0025,
    "openai/": 0.017,
    "speechmatics/": 0.005,
}
# Models not in the table are assumed to cost the most expensive listed rate.
UNKNOWN_STT_USD_PER_MIN = max(STT_USD_PER_MIN.values())


def price_per_min(model: str) -> tuple[float, bool]:
    """(USD per audio-minute, True if the price is known) for a model ID."""
    matches = [k for k in STT_USD_PER_MIN if model.startswith(k)]
    if not matches:
        return UNKNOWN_STT_USD_PER_MIN, False
    return STT_USD_PER_MIN[max(matches, key=len)], True


def estimate(minutes_by_model: dict[str, float]) -> str:
    lines, total_min, total_usd = [], 0.0, 0.0
    for model, minutes in minutes_by_model.items():
        rate, known = price_per_min(model)
        usd = minutes * rate
        total_min, total_usd = total_min + minutes, total_usd + usd
        note = "" if known else " (price unknown -- assuming the highest listed rate)"
        lines.append(f"    {model}: {minutes:.1f} min x ${rate}/min = ${usd:.3f}{note}")
    pct = 100 * total_usd / BUILD_PLAN_CREDIT_USD
    lines.append(f"    total: {total_min:.1f} audio-minutes, ${total_usd:.2f} = ~{pct:.0f}% of the "
                 f"Build plan's ${BUILD_PLAN_CREDIT_USD:.2f}/month inference credit")
    return "\n".join(lines)


def require_approval(what: str, minutes_by_model: dict[str, float], pre_approved: bool = False,
                     timeout_s: int = PROMPT_TIMEOUT_S) -> bool:
    """True only if the owner approves spending LiveKit Cloud quota.
    minutes_by_model: planned audio-minutes streamed to each STT model."""
    print(f"\n*** {what} uses finite LiveKit Cloud quota (STT audio streamed to LiveKit Inference):")
    print(estimate(minutes_by_model))
    print("*** When the quota runs out, the production support agent stops working until the 1st.")
    if pre_approved:
        print("*** Approved via --approved-livekit-usage.")
        return True
    if not sys.stdin.isatty():
        print("*** No terminal to ask for approval -> skipping the LiveKit Cloud tests. "
              "(Pass --approved-livekit-usage only after the owner has approved.)")
        return False
    print(f"*** Type 'yes' within {timeout_s} s to run them; anything else, or no answer, skips them: ",
          end="", flush=True)
    ready, _, _ = select.select([sys.stdin], [], [], timeout_s)
    answer = sys.stdin.readline().strip().lower() if ready else ""
    if answer == "yes":
        return True
    print("\n*** " + ("No answer" if not ready else "Not approved") + " -> skipping the LiveKit Cloud tests.")
    return False
