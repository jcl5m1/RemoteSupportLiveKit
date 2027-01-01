"""Private model child for the opt-in token launcher; takes no room settings."""

from __future__ import annotations

import argparse
import os
import re
import socket
import sys
from contextlib import nullcontext
from pathlib import Path

from .vision_pread import PreadError, PreadFailure, gb10_weight_reader, uses_pread

PUBLIC_INSTRUCTION = (
    "Answer from the camera images in one or two short sentences. "
    "If the answer isn't visible, ask for a clearer view."
)
# Private pipe, not a log record or a server health response.
CHECK_ACK = b"VISION_MODEL_WARMUP_CONFIRMED\n"

# This deliberately small stderr protocol contains numeric versions and fixed
# enums only. Importing it in the launcher never imports torch or the model.
VERSION = rb"(?:[0-9]{1,3}(?:\.[0-9]{1,3}){1,2}|unavailable)"
RUNTIME_LINE = re.compile(
    rb"VISION_MODEL_RUNTIME torch=("
    + VERSION
    + rb") cuda=("
    + VERSION
    + rb") capability=([0-9]{1,2}\.[0-9]{1,2}|unavailable)"
)
FAILURE_CODES = (
    "oom",
    "cuda_arch_or_driver",
    "model_missing",
    "model_not_read_only",
    "model_mount",
    "runtime_import",
    "model_load",
    "warmup",
    "check_report",
    "serve",
    *PreadFailure,
)
KNOWN_EXCEPTIONS = (
    FileNotFoundError,
    NotADirectoryError,
    PermissionError,
    OSError,
    ModuleNotFoundError,
    ImportError,
    RuntimeError,
    TimeoutError,
    ValueError,
    MemoryError,
)
EXCEPTION_NAMES = tuple(cls.__name__ for cls in KNOWN_EXCEPTIONS) + (
    "OutOfMemoryError",
    "AcceleratorError",
    "none",
    "other",
)
FAILURE_LINE = re.compile(
    (
        r"VISION_MODEL_FAILURE reason=("
        + "|".join(FAILURE_CODES)
        + r") exception=("
        + "|".join(EXCEPTION_NAMES)
        + r")"
    ).encode("ascii")
)


def numeric_version(value: str | None) -> str:
    match = re.match(r"([0-9]{1,3}(?:\.[0-9]{1,3}){1,2})(?=$|[+a-zA-Z-])", value or "")
    return match[1] if match else "unavailable"


def check_cuda(torch) -> bool:
    capability = "unavailable"
    try:
        if not torch.cuda.is_available() or torch.cuda.device_count() != 1:
            return False
        major, minor = torch.cuda.get_device_capability(0)
        if (
            type(major) is not int
            or type(minor) is not int
            or not (0 <= major < 100 and 0 <= minor < 100)
        ):
            return False
        capability = f"{major}.{minor}"
        return torch.cuda.is_bf16_supported(including_emulation=False)
    finally:
        print(
            f"VISION_MODEL_RUNTIME torch={numeric_version(torch.__version__)} "
            f"cuda={numeric_version(torch.version.cuda)} capability={capability}",
            file=sys.stderr,
            flush=True,
        )


def safe_exception_name(exc: Exception) -> str:
    return next((cls.__name__ for cls in KNOWN_EXCEPTIONS if type(exc) is cls), "other")


def classify_failure(stage: str, exc: Exception, torch) -> tuple[str, str]:
    kind = type(exc)
    if kind is MemoryError:
        return "oom", "MemoryError"
    if kind is getattr(torch, "OutOfMemoryError", None) or kind is getattr(
        getattr(torch, "cuda", None), "OutOfMemoryError", None
    ):
        return "oom", "OutOfMemoryError"
    name = (
        "AcceleratorError"
        if kind is getattr(torch, "AcceleratorError", None)
        else safe_exception_name(exc)
    )
    if stage in {"model_mount", "model_load"} and name in {
        "FileNotFoundError",
        "NotADirectoryError",
    }:
        return "model_missing", name
    if isinstance(exc, (RuntimeError, OSError, ImportError)):
        # Some loader/runtime failures have no dedicated exception class. Use
        # known fragments for classification only; never print the message.
        message = " ".join(arg[:4096].lower() for arg in exc.args[:4] if type(arg) is str)
        if "cuda out of memory" in message or "cuda error: out of memory" in message:
            return "oom", name
        if any(
            fragment in message
            for fragment in (
                "no kernel image is available",
                "device kernel image is invalid",
                "invalid device function",
                "cuda driver version is insufficient",
                "driver/library version mismatch",
                "found no nvidia driver",
                "unsupported toolchain",
                "not compatible with the current pytorch installation",
                "error loading libcudart",
                "libcudart.so",
                "libcuda.so",
            )
        ):
            return "cuda_arch_or_driver", name
        if stage == "model_load" and any(
            fragment in message
            for fragment in (
                "no file named",
                "does not appear to have a file named",
                "could not find a safetensors",
            )
        ):
            return "model_missing", name
    return stage, name


def report_failure(code: str, name: str = "none") -> int:
    # Failures caught here produce no traceback, paths, or arbitrary types.
    print(f"VISION_MODEL_FAILURE reason={code} exception={name}", file=sys.stderr, flush=True)
    return 1


def serve(listener: socket.socket, model) -> None:
    import uvicorn

    from .vision_model import create_app

    if listener.family != socket.AF_INET or listener.getsockname()[0] != "127.0.0.1":
        raise ValueError("expected an inherited IPv4 loopback socket")
    config = uvicorn.Config(
        create_app(model), access_log=False, log_level="critical", ws="none", proxy_headers=False
    )
    uvicorn.Server(config).run(sockets=[listener])


def start(model_dir: Path, listen_fd: int | None, *, check_fd: int | None = None) -> int:
    torch = None
    stage = "model_mount"
    try:
        if check_fd is not None:
            os.set_inheritable(check_fd, False)
        if not os.statvfs(model_dir).f_flag & os.ST_RDONLY:
            return report_failure("model_not_read_only")
        if not (model_dir / "config.json").is_file():
            return report_failure("model_missing")
        stage = "runtime_import"
        import torch

        stage = "cuda_arch_or_driver"
        if not check_cuda(torch):
            return report_failure(stage)
        stage = "model_load"
        from .vision_model import Gemma

        reader = (
            gb10_weight_reader(model_dir, torch)
            if uses_pread(torch.cuda.get_device_name(0))
            else nullcontext()
        )
        with reader:
            model = Gemma(model_dir, system_prompt=PUBLIC_INSTRUCTION, local_safetensors_only=True)
        stage = "warmup"
        model.warmup()
        if check_fd is not None:
            stage = "check_report"
            if os.write(check_fd, CHECK_ACK) != len(CHECK_ACK):
                return report_failure(stage)
            return 0
        stage = "serve"
        with socket.socket(fileno=listen_fd) as listener:
            serve(listener, model)
    except PreadError as exc:
        return report_failure(exc.reason.value)
    except Exception as exc:  # noqa: BLE001 — never print third-party messages or tracebacks.
        return report_failure(*classify_failure(stage, exc, torch))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--listen-fd", type=int)
    mode.add_argument("--check-fd", type=int)
    parser.add_argument("--model-dir", type=Path, required=True)
    args = parser.parse_args()
    return start(args.model_dir, args.listen_fd, check_fd=args.check_fd)


if __name__ == "__main__":
    raise SystemExit(main())
