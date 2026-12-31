"""A rerank endpoint of the common shape, for tests: it takes {"query", "documents",
"top_n"} and answers {"results": [{"index", "relevance_score"}, ...]} in a fixed order,
the documents reversed (`fixed_order`). Its `mode` makes it slow (the answer after
`slow_s`) or broken (a 500). It keeps each body it was sent and each Authorization
header, on 127.0.0.1 and a free port.

    with serve() as fake:
        fake.url  # http://127.0.0.1:<port>/rerank
        fake.mode = "slow"
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal

Mode = Literal["ok", "slow", "broken"]


@dataclass
class FakeRerankEndpoint:
    url: str
    mode: Mode = "ok"
    slow_s: float = 1.0
    bodies: list[dict[str, Any]] = field(default_factory=list)
    authorizations: list[str] = field(default_factory=list)


def fixed_order(documents: list[str], top_n: int) -> list[dict[str, Any]]:
    """The answer to `documents`: the last first, each scored by its place (the first 1.0),
    the first `top_n` of them."""
    n = len(documents)
    places = list(reversed(range(n)))[:top_n]
    return [
        {"index": i, "relevance_score": round(1 - rank / n, 4)} for rank, i in enumerate(places)
    ]


def _handler(fake: FakeRerankEndpoint) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            fake.bodies.append(body)
            fake.authorizations.append(self.headers.get("Authorization") or "")
            if fake.mode == "slow":
                time.sleep(fake.slow_s)
            if fake.mode == "broken":
                self._send(500, {"error": "broken"})
                return
            documents = body.get("documents") or []
            self._send(200, {"results": fixed_order(documents, body.get("top_n", len(documents)))})

        def _send(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the caller stopped waiting: a slow answer it timed out on

        def log_message(self, format: str, *args: Any) -> None:
            pass  # no request lines in the test's output

    return Handler


@contextmanager
def serve() -> Iterator[FakeRerankEndpoint]:
    """The endpoint, serving on a thread until the block ends."""
    fake = FakeRerankEndpoint(url="")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(fake))
    fake.url = f"http://127.0.0.1:{server.server_address[1]}/rerank"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
