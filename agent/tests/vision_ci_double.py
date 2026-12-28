"""Synthetic loopback model double; never installed in the vision image."""

import argparse
import os
import socket
import sys

from agent import vision_core as core
from agent.vision_ci_model import serve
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


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--listen-fd", type=int, required=True)
    p.add_argument("--model-dir", required=True)
    args = p.parse_args()
    with socket.socket(fileno=args.listen_fd) as listener:
        model = Double()
        model.warmup()
        serve(listener, model)


if __name__ == "__main__":
    main()
