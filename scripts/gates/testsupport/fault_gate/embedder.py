"""The stub OpenAI-compatible embedder the fault gate's servers call (embedding_provider
`compatible`), so no provider is paid and F7 can take it down.

It answers the vectors of the deterministic `fake-ngram-1024` embedder, as the
tenant-isolation job's servers embed, except that a text holding a gate sentinel gets a unit
vector seeded by its first sentinel: two workload values then sit near-orthogonal in 1,024
dimensions, so the write-time conflict check neither merges nor flags one against another,
and a search for the sentinel finds its row. `mode` is `ok`, `down` (503) or `slow` (each
answer two seconds late).
"""

from __future__ import annotations

import json
import math
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from scripts.gates.testsupport.fault_gate.oracle import SENTINEL
from server.embedding.fake import FakeNGramEmbedder

DIM = 1024
SLOW_S = 2.0


def vector(text: str, ngram: FakeNGramEmbedder) -> list[float]:
    m = SENTINEL.search(text)
    if m is None:
        return ngram._embed_raw(text)
    rng = random.Random(m.group(0))
    v = [rng.gauss(0.0, 1.0) for _ in range(DIM)]
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v]


class StubEmbedder:
    """Listens on loopback for a local deployment; at a hosted rung on every address at a
    fixed port, behind the gate's Service, which the cell's embedding base URL names."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.host = host
        self.mode = "ok"
        ngram = FakeNGramEmbedder(dim=DIM)
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body: dict[str, Any] = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                if stub.mode == "down":
                    self._answer(503, {"error": {"message": "the gate holds the embedder down"}})
                    return
                if stub.mode == "slow":
                    time.sleep(SLOW_S)
                texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
                data = [
                    {"object": "embedding", "index": i, "embedding": vector(t, ngram)}
                    for i, t in enumerate(texts)
                ]
                self._answer(200, {"object": "list", "data": data, "model": body.get("model")})

            def _answer(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer((host, port), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
