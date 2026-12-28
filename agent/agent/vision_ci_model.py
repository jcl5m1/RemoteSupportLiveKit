"""Private model child for the opt-in token launcher; takes no room settings."""

from __future__ import annotations

import argparse
import os
import socket
from pathlib import Path

import uvicorn

from .vision_model import Gemma, create_app

PUBLIC_INSTRUCTION = (
    "Answer the chat question briefly using what you can see in the camera images. "
    "If you cannot tell, say so or ask for a better view. Do not guess."
)


def serve(listener: socket.socket, model) -> None:
    if listener.family != socket.AF_INET or listener.getsockname()[0] != "127.0.0.1":
        raise ValueError("expected an inherited IPv4 loopback socket")
    model.warmup()
    config = uvicorn.Config(
        create_app(model), access_log=False, log_level="critical", ws="none", proxy_headers=False
    )
    uvicorn.Server(config).run(sockets=[listener])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen-fd", type=int, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    args = parser.parse_args()
    if not os.statvfs(args.model_dir).f_flag & os.ST_RDONLY:
        raise SystemExit("MODEL_DIR must be mounted read-only")
    with socket.socket(fileno=args.listen_fd) as listener:
        model = Gemma(args.model_dir, system_prompt=PUBLIC_INSTRUCTION, local_safetensors_only=True)
        serve(listener, model)


if __name__ == "__main__":
    main()
