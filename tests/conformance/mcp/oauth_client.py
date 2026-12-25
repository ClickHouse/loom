"""The MCP client the conformance suite drives through its OAuth scenarios.

`node <suite> client --command "python tests/conformance/mcp/oauth_client.py"` runs it
with the scenario's MCP server URL as the last argument and the revision to speak in
`MCP_CONFORMANCE_PROTOCOL_VERSION`. It lists tools; on a 401 it signs in first: protected
resource metadata, then the authorization server's metadata (refused unless it names
the issuer it was read for, RFC 8414), dynamic registration, an authorization code with
PKCE, the response's `iss` judged as Loom's sign-in judges it
(`server.auth.issuer_check`, RFC 9207), then the token. It exits 1 on any refusal, before
the token request when the issuer does not hold.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import sys
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx

from server.auth.issuer_check import response_issuer_ok

REDIRECT_URI = "http://localhost:3000/callback"
_RESOURCE_METADATA = re.compile(r'resource_metadata="([^"]+)"')


class Refused(Exception):
    """The sign-in stops here: what the client was sent does not hold."""


def _stateless_call(
    client: httpx.Client, url: str, method: str, version: str, token: str = ""
) -> httpx.Response:
    """One stateless request: its revision, client and capabilities in its `_meta`, and
    the standard headers that repeat them."""
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientInfo": {"name": "loom-conformance", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": meta}}
    return client.post(url, json=body, headers=headers)


def _metadata_url(issuer: str) -> str:
    """The authorization server metadata URL for `issuer` (RFC 8414 §3.1): the well-known
    path inserted between the host and the issuer's own path."""
    parts = urlsplit(issuer)
    path = "/.well-known/oauth-authorization-server" + parts.path.rstrip("/")
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _json(response: httpx.Response, what: str) -> dict[str, Any]:
    if response.status_code >= 400:
        raise Refused(f"{what} answered {response.status_code}")
    body = response.json()
    if not isinstance(body, dict):
        raise Refused(f"{what} is not a JSON object")
    return body


def sign_in(client: httpx.Client, url: str, challenge: httpx.Response) -> str:
    """The access token for `url`, from the 401 `challenge` its server answered."""
    found = _RESOURCE_METADATA.search(challenge.headers.get("WWW-Authenticate", ""))
    if found is None:
        raise Refused("the 401 names no resource metadata")
    resource = _json(client.get(found.group(1)), "the protected resource metadata")
    servers = resource.get("authorization_servers") or []
    if not servers or not isinstance(servers[0], str):
        raise Refused("the protected resource names no authorization server")
    issuer = servers[0]
    metadata = _json(client.get(_metadata_url(issuer)), "the authorization server metadata")
    if metadata.get("issuer") != issuer:
        raise Refused("the authorization server metadata names another issuer")
    registered = _json(
        client.post(
            str(metadata["registration_endpoint"]),
            json={
                "client_name": "loom-conformance",
                "redirect_uris": [REDIRECT_URI],
                "grant_types": ["authorization_code"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "application_type": "native",
            },
        ),
        "the client registration",
    )
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    state = secrets.token_urlsafe(16)
    authorized = client.get(
        str(metadata["authorization_endpoint"]),
        params={
            "response_type": "code",
            "client_id": registered["client_id"],
            "redirect_uri": REDIRECT_URI,
            "state": state,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        },
    )
    answer = parse_qs(urlsplit(authorized.headers.get("Location", "")).query)
    if answer.get("state") != [state] or not answer.get("code"):
        raise Refused("the authorization response holds no code for this request")
    iss = answer.get("iss", [None])[0]
    advertised = metadata.get("authorization_response_iss_parameter_supported") is True
    if not response_issuer_ok(iss, expected=issuer, advertised=advertised):
        raise Refused("the authorization response names another issuer, or none")
    form = {
        "grant_type": "authorization_code",
        "code": answer["code"][0],
        "redirect_uri": REDIRECT_URI,
        "client_id": registered["client_id"],
        "code_verifier": verifier,
    }
    if registered.get("client_secret"):
        form["client_secret"] = registered["client_secret"]
    token = _json(client.post(str(metadata["token_endpoint"]), data=form), "the token request")
    return str(token["access_token"])


def main(url: str) -> int:
    version = os.environ.get("MCP_CONFORMANCE_PROTOCOL_VERSION", "2026-07-28")
    with httpx.Client(timeout=10.0, follow_redirects=False) as client:
        listed = _stateless_call(client, url, "tools/list", version)
        if listed.status_code == 401:
            try:
                token = sign_in(client, url, listed)
            except Refused as refused:
                print(f"refused: {refused}", file=sys.stderr)
                return 1
            listed = _stateless_call(client, url, "tools/list", version, token)
        return 0 if listed.status_code == 200 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[-1]))
