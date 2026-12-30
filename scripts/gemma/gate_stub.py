"""Stub of the Gemma server for ``gate.sh --stub``: one fixed answer, no GPU."""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Stub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))

        def chunk(key, text):
            choice = {"index": 0, "finish_reason": None, key: {"role": "assistant", "content": text}}
            return json.dumps({"id": "1", "object": "x", "created": 1, "model": "gemma", "choices": [choice]}).encode()

        self.send_response(200)
        if not body.get("stream"):
            data = chunk("message", "OK")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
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
