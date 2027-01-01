"""Loopback vision client shared by the opt-in launchers."""

from __future__ import annotations

import asyncio
import base64
import io
import math
import time

import httpx
from livekit import rtc
from PIL import Image

from . import vision_core as core


def encode_frames(frames: tuple[rtc.VideoFrame, ...]) -> list[str]:
    encoded = []
    for frame in frames:
        image = Image.frombytes("RGB", (frame.width, frame.height), bytes(frame.data))
        with io.BytesIO() as out:
            image.save(out, format="JPEG", quality=94, subsampling=0)
            encoded.append(base64.b64encode(out.getvalue()).decode("ascii"))
    return encoded


class ModelClient:
    def __init__(self, http: httpx.AsyncClient, url: str, timeout_s: float):
        self.http = http
        self.url = core.loopback_url(url, {"http"})
        self.timeout_s = timeout_s

    async def answer(self, history, question, frames) -> core.Answer:
        start = time.monotonic()
        encoded = await asyncio.to_thread(encode_frames, frames)
        elapsed = time.monotonic() - start
        # Leave a small window for delivering the server's deadline response.
        server_budget = self.timeout_s - elapsed - min(0.5, self.timeout_s / 4)
        if server_budget <= 0:
            raise TimeoutError
        try:
            response = await self.http.post(
                f"{self.url}/answer",
                json={
                    "history": history,
                    "question": question,
                    "frames": encoded,
                    "timeout_s": server_budget,
                },
                timeout=self.timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise TimeoutError from exc
        if response.status_code == 504:
            raise TimeoutError
        response.raise_for_status()
        result = response.json()
        times = (result["read_s"], result["generate_s"])
        if not all(type(t) in {float, int} and math.isfinite(t) and t >= 0 for t in times):
            raise ValueError("invalid model timing")
        if type(result.get("truncated")) is not bool or not isinstance(result.get("text"), str):
            raise ValueError("invalid model completion status")
        return core.Answer(result["text"], elapsed + times[0], times[1], result["truncated"])
