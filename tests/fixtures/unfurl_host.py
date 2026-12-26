"""A host whose pages a source's items link to, for the unfurl tests: it serves a few pages
over http on 127.0.0.1 and a free port, and keeps the path of every request it was sent.

    with serve() as host:
        host.url("/text")  # http://127.0.0.1:<port>/text
        host.requests      # ["/text", ...]

The server under test lists 127.0.0.1 in LOOM_KNOWLEDGE_UNFURL_PRIVATE_HOSTS, so its
fetches may reach the loopback address over http.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# A credential-shaped value the secret screen masks or holds.
SECRET = "AKIA" + "Q7" * 8
TEXT = "The quillfen ferry log says the marrowgate sluice opens at the dusk bell."
HIDDEN = "This passage is hidden in the page and never quoted."
REFERENCE = "issue://example/app/3"
HTML = (
    "<html><head><title>Ferry notes</title></head><body>"
    "<h1>Ferry notes</h1>"
    "<p>The dusk ferry waits for the lock keeper.</p>"
    f'<p style="display:none">{HIDDEN}</p>'
    f"<p>Tracked as {REFERENCE}.</p>"
    "</body></html>"
)
DOC = "A plain page the per-item limit leaves unquoted."
_PAGES: dict[str, tuple[str, str]] = {
    "/text": ("text/plain; charset=utf-8", TEXT),
    "/html": ("text/html; charset=utf-8", HTML),
    "/doc": ("text/plain; charset=utf-8", DOC),
    "/secret": ("text/plain; charset=utf-8", f"Deploy with the key {SECRET} from the vault."),
}


@dataclass
class UnfurlHost:
    base: str = ""
    slow_s: float = 15.0  # longer than any unfurl timeout a test sets
    requests: list[str] = field(default_factory=list)

    def url(self, path: str) -> str:
        return f"{self.base}{path}"


def _handler(host: UnfurlHost) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            host.requests.append(path)
            if path == "/redirect":
                self._send(302, "text/plain", "", location=host.url("/text"))
            elif path == "/slow":
                time.sleep(host.slow_s)
                self._send(200, "text/plain", TEXT)
            elif (page := _PAGES.get(path)) is not None:
                self._send(200, *page)
            else:
                self._send(404, "text/plain", "not found")

        def _send(self, status: int, media_type: str, text: str, *, location: str = "") -> None:
            data = text.encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", media_type)
                self.send_header("Content-Length", str(len(data)))
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the fetch stopped waiting: a slow page it timed out on

        def log_message(self, format: str, *args: Any) -> None:
            pass  # no request lines in the test's output

    return Handler


@contextmanager
def serve() -> Iterator[UnfurlHost]:
    """The host, serving on a thread until the block ends."""
    host = UnfurlHost()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(host))
    host.base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield host
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
