"""A public client against a Loom server of its own: the https host that serves client ID
metadata documents on the loopback address, under a certificate that only that server
trusts, and the browser's and the client's steps of the authorization code flow, with a
password sign-in.

`document_host` serves the documents. `public_client_server` starts a server that requires
a token, runs the authorization code flow, lets bots read as people, and fetches documents
from that host alone: its address is in `outbound_hosts_allowlist` and in
`oauth_client_metadata_private_hosts`, and the server trusts its certificate beside those
of the environment's `SSL_CERT_FILE`, such as a cell router's. `authorize` signs a person in
and answers the page they are shown, `approve` sends their Approve and answers the code,
`tokens` the token answer for the code (`redeem` its access token alone), and `refresh` the
answer to a refresh.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from tests.integration._cell_each_fleet import tls_pair
from tests.integration._spawn import loom_server

# Where the client sends the person back. Nothing serves it: the test reads the code off
# the redirect.
RETURN = "http://127.0.0.1:9/callback"
_TIMEOUT_S = 30.0


@dataclass
class DocumentHost:
    """The documents `document_host` serves, by path, and the certificate it serves them
    under."""

    port: int
    certificate: Path
    documents: dict[str, dict[str, Any]] = field(default_factory=dict)

    def publish(self, name: str) -> str:
        """Serve the document of a public client named `name`, sending people back to
        `RETURN`; its client ID URL."""
        path = f"/clients/{name}.json"
        url = f"https://127.0.0.1:{self.port}{path}"
        self.documents[path] = {"client_id": url, "client_name": name, "redirect_uris": [RETURN]}
        return url


class _Server(ThreadingHTTPServer):
    documents: dict[str, dict[str, Any]]


class _Documents(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self) -> None:
        document = self.server.documents.get(self.path)
        body = json.dumps(document if document is not None else {}).encode()
        self.send_response(200 if document is not None else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing: the test's output stays its own."""


@contextmanager
def document_host(home: Path) -> Iterator[DocumentHost]:
    """A `DocumentHost` on a loopback port the kernel picks, under a certificate for
    127.0.0.1 written to `home`, which nothing else trusts."""
    certificate, key = tls_pair(home, "client-metadata")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    server = _Server(("127.0.0.1", 0), _Documents)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    host = DocumentHost(server.server_address[1], certificate)
    server.documents = host.documents
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    try:
        yield host
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=_TIMEOUT_S)


@contextmanager
def public_client_server(host: DocumentHost) -> Iterator[str]:
    """The base URL of a Loom server that fetches documents from `host` alone, as the
    module docstring says. It also trusts the certificates of this process's
    `SSL_CERT_FILE`, such as a cell router's."""
    trusted = host.certificate.with_name("trusted.pem")
    inherited = os.environ.get("SSL_CERT_FILE")
    texts = [p.read_text() for p in (host.certificate, *([Path(inherited)] if inherited else []))]
    trusted.write_text("".join(texts))
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_OAUTH_ENABLED": "true",
        "LOOM_AUTH_DELEGATION_ENABLED": "true",
        "LOOM_OUTBOUND_HOSTS_ALLOWLIST": "127.0.0.1",
        "LOOM_OAUTH_CLIENT_METADATA_PRIVATE_HOSTS": "127.0.0.1",
        "SSL_CERT_FILE": str(trusted),
    }
    with loom_server("public-client", env) as base:
        yield base


@dataclass(frozen=True)
class Person:
    """A person who signs in with a password: the address is their subject, and their
    account is the namespace `home` (`account_row`)."""

    org: str
    email: str
    home: str
    password: str = field(default_factory=lambda: "pw-" + secrets.token_hex(8))

    def account_row(self) -> dict[str, Any]:
        """The registry row of the person's account, as a password sign-in reads it."""
        from server.auth.passwords import hash_password

        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        return {
            "org": self.org,
            "namespace": self.home,
            "owner_email": self.email,
            "contact_email": self.email,
            "password_hash": hash_password(self.password),
            "description": "public client sign-in",
            "active": True,
            "visibility": "private",
            "created_at": now,
            "updated_at": now,
        }


@dataclass
class Flow:
    """One authorization of the client `client_id` at the server `base`: its PKCE verifier."""

    base: str
    client_id: str
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(48))

    def authorize(self, person: Person) -> httpx.Response:
        """The page `person` is shown once they sign in at the authorization endpoint."""
        challenge = hashlib.sha256(self.verifier.encode()).digest()
        form = {
            "client_id": self.client_id,
            "redirect_uri": RETURN,
            "code_challenge": base64.urlsafe_b64encode(challenge).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
            "state": "st",
            "identifier": person.email,
            "password": person.password,
            "org": person.org,
        }
        return httpx.post(f"{self.base}/oauth/authorize", data=form, timeout=_TIMEOUT_S)

    def approve(self, page: httpx.Response) -> str:
        """Approve what `page` shows; the code the browser is sent back to the client with."""
        ticket = re.search(r'name="ticket" value="([^"]+)"', page.text)
        assert ticket is not None, page.text[:600]
        decision = {"ticket": ticket.group(1), "decision": "approve"}
        r = httpx.post(f"{self.base}/oauth/authorize/approve", data=decision, timeout=_TIMEOUT_S)
        assert r.status_code == 302, r.text[:300]
        sent = urlsplit(r.headers["location"])
        assert f"{sent.scheme}://{sent.netloc}{sent.path}" == RETURN, sent
        return parse_qs(sent.query)["code"][0]

    def redeem(self, code: str) -> str:
        """The access token the client gets for `code` with its verifier alone."""
        return str(self.tokens(code)["access_token"])

    def tokens(self, code: str) -> dict[str, Any]:
        """The token answer the client gets for `code` with its verifier alone: the access
        token and, once every replica can find one, a refresh token."""
        grant = {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "code": code,
            "redirect_uri": RETURN,
            "code_verifier": self.verifier,
        }
        r = httpx.post(f"{self.base}/oauth/token", data=grant, timeout=_TIMEOUT_S)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    def refresh(self, refresh_token: str) -> httpx.Response:
        """The token endpoint's answer to the client's refresh with `refresh_token` and its
        client id alone."""
        grant = {
            "grant_type": "refresh_token",
            "client_id": self.client_id,
            "refresh_token": refresh_token,
        }
        return httpx.post(f"{self.base}/oauth/token", data=grant, timeout=_TIMEOUT_S)
