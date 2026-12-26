"""The stub OpenAI-compatible embedder the fault gate's servers call (embedding_provider
`compatible`), so no provider is paid and F7 can take it down.

It answers the vectors of the deterministic `fake-ngram-1024` embedder, as the
tenant-isolation job's servers embed, except that a text holding a gate sentinel gets a unit
vector seeded by its first sentinel: two workload values then sit near-orthogonal in 1,024
dimensions, so the write-time conflict check neither merges nor flags one against another,
and a search for the sentinel finds its row. `mode` is `ok`, `down` (503) or `slow` (each
answer two seconds late).

A local deployment's runs in a thread of the gate. At a hosted rung it serves the cell's
every embedding, about a millisecond of CPU each and a thousand a second at the rung's
load, so it runs in processes of its own that share the listening socket and the mode,
and the workload's loop keeps its CPU.
"""

from __future__ import annotations

import json
import math
import multiprocessing
import random
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from scripts.gates.testsupport.fault_gate.oracle import SENTINEL
from server.embedding.fake import FakeNGramEmbedder

DIM = 1024
SLOW_S = 2.0
MODES = ("ok", "down", "slow")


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
    fixed port, behind the gate's Service, which the cell's embedding base URL names, served
    by `processes` processes."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, processes: int = 0) -> None:
        self.host = host
        context = multiprocessing.get_context("spawn")
        # The mode's index in MODES, in memory the processes share.
        self._mode = context.RawValue("i", 0)
        self._server = _server((host, port), self._mode)
        self.port = self._server.server_address[1]
        self._processes = [
            context.Process(target=_serve, args=(self._server.socket, self._mode), daemon=True)
            for _ in range(processes)
        ]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def mode(self) -> str:
        return MODES[self._mode.value]

    @mode.setter
    def mode(self, mode: str) -> None:
        self._mode.value = MODES.index(mode)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> None:
        if not self._processes:
            self._thread.start()
        for p in self._processes:
            p.start()

    def stop(self) -> None:
        if self._thread.is_alive():
            self._server.shutdown()
        for p in self._processes:
            if p.is_alive():
                p.terminate()
                p.join(5)
        self._server.server_close()


def _serve(sock: socket.socket, mode: Any) -> None:
    """One of a hosted rung's embedder processes, on the listening socket it was given."""
    _server(sock.getsockname(), mode, sock).serve_forever()


def _server(address: Any, mode: Any, sock: socket.socket | None = None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(address, _handler(lambda: MODES[mode.value]), sock is None)
    if sock is not None:
        server.socket.close()
        server.socket = sock
    return server


def _handler(mode: Callable[[], str]) -> type[BaseHTTPRequestHandler]:
    ngram = FakeNGramEmbedder(dim=DIM)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body: dict[str, Any] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if mode() == "down":
                self._answer(503, {"error": {"message": "the gate holds the embedder down"}})
                return
            if mode() == "slow":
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

    return Handler
