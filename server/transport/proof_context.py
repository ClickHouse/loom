"""Each HTTP request's proof context (`server.auth.dpop.ProofRequest`): its method and scope,
the scheme of its `Authorization` header and its `DPoP` headers, bound for the request so
that wherever its token is verified (`jwt.authenticate_token`), a token bound to a proof key
is checked against the proof sent with it.

A pure ASGI middleware, so the context is set in the task that runs the request; it wraps
the tenancy check, whose token verification reads it.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from server.auth import dpop


def proof_request(scope: Scope) -> dpop.ProofRequest:
    """What `scope`'s request offers to prove its token: the first `Authorization` header's
    scheme, as `bearer.bearer_token` reads the first, and every `DPoP` header."""
    scheme: str | None = None
    proofs: list[str] = []
    for name, value in scope.get("headers") or ():
        if name == b"authorization" and scheme is None:
            scheme = value.decode("latin-1").strip().partition(" ")[0].lower()
        elif name == b"dpop":
            proofs.append(value.decode("latin-1").strip())
    return dpop.ProofRequest(scope["method"], scope, scheme or "", tuple(proofs))


class ProofContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        bound = dpop.bind_request(proof_request(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            dpop.unbind_request(bound)
