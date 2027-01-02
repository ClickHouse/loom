"""A loopback stand-in for the provider's Messages API while the factory measures what a
session's first request holds. It runs inside the measured agent container under the
image's own Python, standard library only. It answers any side request with one fixed
short reply. It saves the main request, the one whose last user message holds the task
instruction, and never answers it, so the session ends there, before any end-of-session
hook. Nothing leaves the container: it listens on 127.0.0.1 and calls nothing.
"""

import http.server
import json
import os
import pathlib
import threading
import time

MESSAGE = {
    "id": "msg_factory_measurement",
    "type": "message",
    "role": "assistant",
    "model": "factory-measurement",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}
STREAM = (
    ("message_start", {"message": {**MESSAGE, "content": [], "stop_reason": None}}),
    ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
    ("content_block_stop", {"index": 0}),
    (
        "message_delta",
        {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": MESSAGE["usage"]},
    ),
    ("message_stop", {}),
)
lock = threading.Lock()
count = {"main": 0, "side": 0}


def user_text(body):
    """The text of the request's last user message."""
    messages = body.get("messages") if isinstance(body, dict) else None
    users = [m for m in messages or [] if isinstance(m, dict) and m.get("role") == "user"]
    content = users[-1].get("content") if users else None
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else []
    return "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))


class Handler(http.server.BaseHTTPRequestHandler):
    folder = pathlib.Path()
    instruction = ""

    def log_message(self, *_):
        pass

    def reply(self, value):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply({})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        path = self.path.split("?")[0]
        if path.endswith("/v1/messages") and self.instruction in user_text(body):
            with lock:
                number = count["main"]
                count["main"] += 1
            staged = self.folder / f".main-{number}.json"
            staged.write_bytes(raw)
            staged.rename(self.folder / f"main-{number}.json")
            # The session waits here until the controller removes the container.
            while True:
                time.sleep(3600)
        with lock:
            count["side"] += 1
            # Staged and renamed, so a copy of the folder never reads a half-written count.
            staged = self.folder / ".side-requests"
            staged.write_text(str(count["side"]))
            staged.rename(self.folder / "side-requests")
        if path.endswith("/count_tokens"):
            self.reply({"input_tokens": 1})
        elif isinstance(body, dict) and body.get("stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for event, data in STREAM:
                line = f"event: {event}\ndata: {json.dumps({'type': event, **data})}\n\n"
                self.wfile.write(line.encode())
            self.wfile.flush()
        else:
            self.reply(MESSAGE)


def main():
    Handler.folder = pathlib.Path(os.environ["FACTORY_MEASURE_DIR"])
    Handler.instruction = os.environ["FACTORY_MEASURE_INSTRUCTION"]
    port = int(os.environ["FACTORY_MEASURE_PORT"])
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    (Handler.folder / "ready").write_text("")
    server.serve_forever()


if __name__ == "__main__":
    main()
