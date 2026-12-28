"""Synthetic loopback model double; never installed in the vision image."""

import argparse
import os
import socket
import sys
import time
from pathlib import Path

from agent import vision_core as core
from agent.vision_ci_model import CHECK_ACK, serve
from agent.vision_model import load_image


class Double:
    def warmup(self):
        assert not any(key.startswith(("LIVEKIT_", "RS_")) for key in os.environ)
        assert "MODEL_DIR" not in os.environ
        assert os.environ["HF_HUB_OFFLINE"] == "1"
        # Fill more than a pipe buffer before health can become ready. The
        # launcher must drain without forwarding this oversized junk line.
        sys.stderr.buffer.write(b"synthetic-stderr-must-not-escape:" + b"x" * (256 * 1024) + b"\n")
        print(
            "VISION_MODEL_RUNTIME torch=unavailable cuda=unavailable capability=unavailable",
            file=sys.stderr,
            flush=True,
        )

    def answer(self, data, _deadline):
        assert len(data["frames"]) == len(core.OFFSETS)
        assert data["question"] == "What color is visible?"
        assert 35 < data["timeout_s"] <= 45
        for frame in data["frames"]:
            red, green, blue = load_image(frame).getpixel((0, 0))
            assert blue > red + 80 and blue > green + 80
        return core.Answer("Blue.", 0.0, 0.0)


def check(fd, model_dir):
    scenario = (model_dir / "scenario").read_text().strip()
    if scenario == "early_exit":
        # A successful exit and even a plausible log do not establish warmup.
        print("VISION_MODEL_CHECK status=ok", file=sys.stderr)
        return 0
    if scenario == "timeout":
        time.sleep(30)
        return 2
    Double().warmup()
    if scenario == "malformed_ack":
        os.write(fd, CHECK_ACK + b"extra")
        return 0
    os.write(fd, CHECK_ACK)
    return 1 if scenario == "failed_after_ack" else 0


def main():
    p = argparse.ArgumentParser()
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--listen-fd", type=int)
    mode.add_argument("--check-fd", type=int)
    p.add_argument("--model-dir", type=Path, required=True)
    args = p.parse_args()
    if args.check_fd is not None:
        return check(args.check_fd, args.model_dir)
    with socket.socket(fileno=args.listen_fd) as listener:
        model = Double()
        model.warmup()
        serve(listener, model)


if __name__ == "__main__":
    raise SystemExit(main())
