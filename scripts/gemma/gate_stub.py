"""Stub of the Gemma server for ``gate.sh --stub``: one fixed answer, no GPU.

    gate_stub.py PORT [REQUEST_LOG [SECONDS_BEFORE_THE_FIRST_WORD]]

The log has one line for each streamed request: time, number of pictures, and
the last words of the caller (synthetic calls only).
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Stub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))

        def chunk(key, text):
            choice = {"index": 0, "finish_reason": None, key: {"role": "assistant", "content": text}}
            return json.dumps({"id": "1", "object": "x", "created": 1, "model": "gemma", "choices": [choice]}).encode()

        if not body.get("stream"):
            time.sleep(float(sys.argv[3]) if len(sys.argv) > 3 else 0)
        self.send_response(200)
        if not body.get("stream"):
            data = chunk("message", "OK")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if len(sys.argv) > 2:
            parts = [c for m in body["messages"] if isinstance(m["content"], list) for c in m["content"]]
            said = [m["content"] for m in body["messages"] if m["role"] == "user"][-1:]
            text = " ".join(c.get("text", "") for c in said[0]) if said and isinstance(said[0], list) else "".join(said)
            line = {"t": time.time(), "pictures": sum(c["type"] == "image_url" for c in parts), "said": text}
            with open(sys.argv[2], "a") as f:
                f.write(json.dumps(line) + "\n")
        if len(sys.argv) > 3:
            time.sleep(float(sys.argv[3]))
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for word in ["I", "am", "the", "stub.", "I", "cannot", "see", "that."]:
            self.wfile.write(b"data: " + chunk("delta", word + " ") + b"\n\n")
            self.wfile.flush()
            time.sleep(0.01)
        self.wfile.write(b"data: [DONE]\n\n")
        self.close_connection = True

    def log_message(self, *_):
        pass


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Stub).serve_forever()
