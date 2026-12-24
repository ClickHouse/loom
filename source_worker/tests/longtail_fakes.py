"""A long-tail upstream no Loom code knows, and the spec drafted for it alone
(`fixtures/longtail/profile.json`): an HTTP API at `ledger.example.com` that takes OAuth
client credentials from its token endpoint at `login.example.com`, reports its API version
in a header and lists its notes one a page. The spec claims `listing` and `service_auth`
on the recording under `fixtures/longtail/fixtures`. The worker's tests and the
integration test load this one module, so both read the same upstream; it imports
nothing from the worker's tests."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
from typing import Any

import httpx

LONGTAIL = Path(__file__).parent / "fixtures" / "longtail"
PROFILE = LONGTAIL / "profile.json"
FIXTURES = LONGTAIL / "fixtures"
SECRET = "ledger-client-secret-value"
NOTES = {
    "n-1": "The ferrovane ledger closes at the third bell.",
    "n-2": "Ledger corrections are filed by the quartermaster.",
}


class Ledger(httpx.AsyncBaseTransport):
    """The upstream's API and its token endpoint, one transport, so no request leaves
    the process. The API answers only the bearer token the endpoint granted last, and
    reports `version` in `x-ledger-version`. Every request is kept in `requests`."""

    def __init__(self) -> None:
        self.version = "2026-01"
        self.granted: list[str] = []
        self.requests: list[httpx.Request] = []

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        return ipaddress.IPv6Address("2600::10")

    async def sleep(self, seconds: float) -> None:
        return None

    def options(self) -> dict[str, Any]:
        """The reader class options that send through this upstream."""
        return {"transport": self, "resolve": self.resolve, "sleep": self.sleep}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers["host"] == "login.example.com":
            self.granted.append(f"ledger-token-{len(self.granted) + 1}")
            grant = {"access_token": self.granted[-1], "token_type": "Bearer", "expires_in": 900}
            return httpx.Response(200, json=grant)
        if not self.granted or request.headers["authorization"] != f"Bearer {self.granted[-1]}":
            return httpx.Response(401)
        headers = {"x-ledger-version": self.version}
        if request.url.path == "/v2/notes":
            ids = list(NOTES)
            at = ids.index(request.url.params.get("cursor", ids[0]))
            listed = [{"id": ids[at], "rev": "r1", "updated_at": "2026-03-01T10:00:00Z"}]
            following = ids[at + 1] if at + 1 < len(ids) else None
            return httpx.Response(200, json={"notes": listed, "next": following}, headers=headers)
        note = request.url.path.removeprefix("/v2/notes/")
        body = {
            "id": note,
            "title": f"Note {note}",
            "body": NOTES[note],
            "url": f"https://ledger.example.com/notes/{note}",
            "updated_at": "2026-03-01T10:00:00Z",
        }
        return httpx.Response(200, json=body, headers=headers)


def longtail_profile(directory: Path, **version: Any) -> bytes:
    """The drafted profile as a worker mounts it: its secret file in `directory`, its
    recorded fixtures where they are, and its API version's keys set to `version`."""
    secret = directory / "ledger-client-secret"
    if not secret.exists():
        secret.write_text(SECRET + "\n")
        os.chmod(secret, 0o400)
    document = json.loads(PROFILE.read_text())
    document["credential"]["secret_file"] = str(secret)
    document["conformance"]["fixtures"] = str(FIXTURES.resolve())
    document["mapping"]["api_version"].update(version)
    return json.dumps(document).encode()
