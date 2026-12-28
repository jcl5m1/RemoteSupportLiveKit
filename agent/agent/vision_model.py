"""Run a single warm, loopback-only Gemma vision service. No LiveKit credentials needed."""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import logging
import math
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from PIL import Image

if __package__:
    from . import vision_core as core
else:
    # Also usable with a local model loader that invokes this file as a script.
    import vision_core as core

MAX_MODEL_SECONDS = 60.0
MAX_REPLY_TOKENS = 96
MAX_INPUT_TOKENS = 4096
MAX_SOFT_TOKENS = 280
MAX_BODY_BYTES = 12 * 1024 * 1024
logger = logging.getLogger(core.AGENT_NAME)


def text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def messages(system: str, history: list[list[str]], question: str) -> list[dict]:
    content = [{"role": "system", "content": [text_part(system)]}]
    for user, reply in history:
        content.extend(
            [
                {"role": "user", "content": [text_part(user)]},
                {"role": "assistant", "content": [text_part(reply)]},
            ]
        )
    # Keep the header and first label together: Gemma trims text parts individually.
    parts = [text_part(f"{core.HEADER}\n{core.LABELS[0]}\n"), {"type": "image"}]
    for label in core.LABELS[1:]:
        parts.extend([text_part(f"\n{label}\n"), {"type": "image"}])
    parts.append(text_part("\n" + question))
    content.append({"role": "user", "content": parts})
    return content


def valid_text(value: object, max_length: int) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def valid_request(data: object) -> bool:
    if not isinstance(data, dict) or set(data) != {"question", "history", "frames", "timeout_s"}:
        return False
    history, frames, timeout = (data[k] for k in ("history", "frames", "timeout_s"))
    return (
        valid_text(data["question"], core.MAX_QUESTION_CHARS)
        and isinstance(history, list)
        and len(history) <= core.MAX_HISTORY_TURNS
        and all(
            isinstance(turn, list)
            and len(turn) == 2
            and valid_text(turn[0], core.MAX_QUESTION_CHARS)
            and valid_text(turn[1], core.MAX_ANSWER_CHARS)
            for turn in history
        )
        and isinstance(frames, list)
        and len(frames) == len(core.OFFSETS)
        and all(isinstance(frame, str) and frame for frame in frames)
        and type(timeout) in {int, float}
        and 0 < timeout <= MAX_MODEL_SECONDS
    )


def load_image(encoded: str) -> Image.Image:
    raw = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(raw), formats=["JPEG"]) as image:
        if image.width * image.height > core.MAX_FRAME_PIXELS:
            raise ValueError("frame too large")
        return image.convert("RGB")


class Gemma:
    def __init__(
        self,
        model_dir: Path,
        system_file: Path | None = None,
        *,
        system_prompt: str | None = None,
        local_safetensors_only: bool = False,
    ):
        import torch
        from transformers import AutoModelForImageTextToText, AutoProcessor

        if (system_file is None) == (system_prompt is None):
            raise ValueError("supply one system prompt")
        self.system = system_file.read_text(encoding="utf-8") if system_file else system_prompt
        if not self.system or not self.system.strip():
            raise ValueError("missing system prompt")
        torch.set_num_threads(2)
        if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
            raise RuntimeError("exactly one CUDA device is required")
        if local_safetensors_only and not torch.cuda.is_bf16_supported(including_emulation=False):
            raise RuntimeError("native CUDA BF16 is required")
        self.torch = torch
        processor_options = {"trust_remote_code": False} if local_safetensors_only else {}
        self.processor = AutoProcessor.from_pretrained(
            model_dir, local_files_only=True, **processor_options
        )
        if self.processor.image_processor.max_soft_tokens != MAX_SOFT_TOKENS:
            raise ValueError("expected the 280-soft-token Gemma processor")
        self.model = AutoModelForImageTextToText.from_pretrained(
            model_dir,
            local_files_only=True,
            dtype=torch.bfloat16,
            low_cpu_mem_usage=True,
            device_map={"": 0},
            **(processor_options | {"use_safetensors": True} if local_safetensors_only else {}),
        ).eval()
        if self.model.config.model_type != "gemma4" or self.model.num_parameters() < 30e9:
            raise ValueError("expected Gemma 4 31B")
        if local_safetensors_only and (
            self.model.config.text_config.max_position_embeddings
            < MAX_INPUT_TOKENS + MAX_REPLY_TOKENS
            or self.model.get_input_embeddings().weight.dtype != torch.bfloat16
            or any(p.device != torch.device("cuda:0") for p in self.model.parameters())
        ):
            raise ValueError("insufficient context or unexpected model placement")
        torch.cuda.synchronize()

    def answer(self, data: dict, deadline: float) -> core.Answer:
        from transformers import StoppingCriteria

        class Deadline(StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                return time.monotonic() >= deadline

        started = time.monotonic()
        prefix = self.processor.apply_chat_template(
            messages(self.system, data["history"], data["question"]),
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        if prefix.count(self.processor.image_token) != len(core.OFFSETS):
            raise ValueError("wrong number of prompt images")
        frames = [load_image(encoded) for encoded in data["frames"]]
        inputs = self.processor(text=[prefix], images=frames, return_tensors="pt", truncation=False)
        count = inputs["input_ids"].shape[-1]
        if count > MAX_INPUT_TOKENS:
            raise ValueError("context too large")
        inference_started = time.monotonic()
        if inference_started >= deadline:
            raise TimeoutError
        with self.torch.inference_mode():
            output = self.model.generate(
                **inputs.to("cuda"),
                do_sample=False,
                max_new_tokens=MAX_REPLY_TOKENS,
                stopping_criteria=[Deadline()],
            )
        new_ids = output[0, count:].cpu()
        completion = self.processor.tokenizer.decode(new_ids, skip_special_tokens=True).strip()
        self.torch.cuda.synchronize()
        finished = time.monotonic()
        if finished >= deadline:
            raise TimeoutError
        return bounded_answer(
            completion, len(new_ids), inference_started - started, finished - inference_started
        )

    def warmup(self) -> None:
        with io.BytesIO() as file:
            Image.new("RGB", (640, 480), "blue").save(file, format="JPEG")
            encoded = base64.b64encode(file.getvalue()).decode("ascii")
        answer = self.answer(
            {
                "question": "What color is shown? Answer briefly.",
                "history": [],
                "frames": [encoded] * len(core.OFFSETS),
            },
            deadline=time.monotonic() + MAX_MODEL_SECONDS,
        )
        if not answer.text:
            raise RuntimeError("empty warmup output")


def bounded_answer(text: str, n_tokens: int, read_s: float, generate_s: float) -> core.Answer:
    # Reaching the token cap is conservatively treated as truncation, even if
    # the last token was EOS. Never send a partial reply to the room or history.
    truncated = n_tokens >= MAX_REPLY_TOKENS or len(text) > core.MAX_ANSWER_CHARS
    return core.Answer("" if truncated else text, read_s, generate_s, truncated=truncated)


@contextmanager
def reservation(lock: threading.Lock):
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


def create_app(model: Gemma) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    lock = threading.Lock()

    def run(data: dict) -> JSONResponse:
        # The lock lives in the worker thread, so disconnect/cancellation of the
        # HTTP request cannot make a second generation overlap the first one.
        with reservation(lock) as acquired:
            if not acquired:
                return JSONResponse({"error": "busy"}, status_code=503)
            try:
                result = model.answer(data, time.monotonic() + data["timeout_s"])
            except TimeoutError:
                return JSONResponse({"error": "timeout"}, status_code=504)
            except Exception as exc:  # noqa: BLE001 — model errors may contain input.
                logger.warning("model_request_failed type=%s", type(exc).__name__)
                return JSONResponse({"error": "inference_failed"}, status_code=422)
        if (not result.truncated and not result.text) or not all(
            math.isfinite(t) and t >= 0 for t in (result.read_s, result.generate_s)
        ):
            return JSONResponse({"error": "empty_or_invalid_answer"}, status_code=422)
        return JSONResponse(
            {
                "text": "" if result.truncated else result.text,
                "read_s": result.read_s,
                "generate_s": result.generate_s,
                "truncated": result.truncated,
            }
        )

    @app.get("/health")
    async def health():
        return {"ready": True}

    @app.post("/answer")
    async def answer(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_BODY_BYTES:
                return JSONResponse({"error": "request_too_large"}, status_code=413)
            raw.extend(chunk)
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            data = None
        if not valid_request(data):
            return JSONResponse({"error": "invalid_request"}, status_code=422)
        return await asyncio.to_thread(run, data)

    return app


def main() -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--system-prompt-file", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        model = Gemma(args.model_dir, args.system_prompt_file)
        model.warmup()
    except Exception as exc:  # noqa: BLE001 — keep local paths out of logs.
        logger.error("startup_failed type=%s", type(exc).__name__)
        return 1
    logger.info("model_warmup_complete")
    uvicorn.run(create_app(model), host="127.0.0.1", port=args.port, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
