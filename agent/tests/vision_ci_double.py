"""Synthetic loopback model double; never installed in the vision image."""

import argparse
import os
import socket

from agent import vision_core as core
from agent.vision_ci_model import serve
from agent.vision_model import load_image


class Double:
    def warmup(self):
        assert not any(key.startswith(("LIVEKIT_", "RS_")) for key in os.environ)
        assert "MODEL_DIR" not in os.environ
        assert os.environ["HF_HUB_OFFLINE"] == "1"

    def answer(self, data, _deadline):
        assert len(data["frames"]) == len(core.OFFSETS)
        assert data["question"] == "What color is visible?"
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
        serve(listener, Double())


if __name__ == "__main__":
    main()
