"""The suite's clients declare session protection, as a client that honours `mirrored: true`
does: once a mirror exists the deployment's latch refuses every session-content call that
does not (docs/architecture/document-sources.md, The session rule), and any case may run
after the first mirror is made.

Every request this process sends to a Loom route (`/v1/`, `/mcp`) through httpx carries
`X-Loom-Session-Protection: v1` unless it names the header itself, and a `loom` command a
case starts declares through `LOOM_SESSION_PROTECTION=v1`. A case that tests an undeclared
client says so: the `undeclared` mark for the whole case or file, which also drops
`LOOM_SESSION_PROTECTION` from a command's environment, `undeclared()` for a block, or
`UNDECLARED` merged into one request's headers, which is removed before the request leaves.
The mark does not reach a module-scoped fixture, which is set up before it;
`conftest._undeclared_mark` says why no marked file needs it to. A marked case needs a
deployment without the latch, so `make test` and CI select those cases by the mark and run
them before any mirror is made.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

import httpx

HEADER = "X-Loom-Session-Protection"
ENV = "LOOM_SESSION_PROTECTION"
_OPT_OUT = "X-Loom-Test-Undeclared"
UNDECLARED = {_OPT_OUT: "1"}

_off = 0


@contextlib.contextmanager
def undeclared() -> Iterator[None]:
    """No request this process sends inside the block declares, but one that names the
    header itself."""
    global _off
    _off += 1
    try:
        yield
    finally:
        _off -= 1


def declare(request: httpx.Request) -> None:
    """Add the declaration to a request to a Loom route, as the suite's clients send it."""
    if request.headers.pop(_OPT_OUT, None) is not None or _off:
        return
    path = request.url.path
    if path.startswith("/v1/") or path == "/mcp" or path.startswith("/mcp/"):
        request.headers.setdefault(HEADER, "v1")


__all__ = ["ENV", "HEADER", "UNDECLARED", "declare", "undeclared"]
