"""A long-tail upstream no Loom code knows, enabled end to end against ClickHouse and a
running server: its spec, drafted for it alone
(`source_worker/tests/fixtures/longtail/profile.json`), passes `spec-check`; the
profile's digest is assigned; the worker mints its token with the spec's client
credentials and puts the upstream's notes; a reader finds a seeded phrase. When the
upstream moves to another API version the source is held, with the version shown, until
the source is assigned the profile reviewed against it.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import ipaddress
import json
import os
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from loom_source_worker import spec_check
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.service_backend import ServiceBackend, parse_profile

from tests.integration._resources import unique_org
from tests.integration.test_service_worker_turn import _until_idle
from tests.integration.test_source_worker_turn_ch import HOST, _post

PROFILE = (
    Path(__file__).parents[2] / "source_worker" / "tests" / "fixtures" / "longtail" / "profile.json"
)
SERVICE = "sa:ledger-sync"
DOCS = "team-ledger"
NAME = "ledger"
QUERY = "ferrovane ledger third bell"
_NOTES = {
    "n-1": "The ferrovane ledger closes at the third bell.",
    "n-2": "Ledger corrections are filed by the quartermaster.",
}


class _Ledger(httpx.AsyncBaseTransport):
    """The upstream's API at `ledger.example.com` and its token endpoint at
    `login.example.com`: the worker's one transport, so no request leaves this process.
    The API answers only the token the endpoint granted last, and reports `version`."""

    def __init__(self) -> None:
        self.version = "2026-01"
        self.granted: list[str] = []

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        return ipaddress.IPv6Address("2600::10")

    async def sleep(self, seconds: float) -> None:
        return None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "login.example.com":
            self.granted.append(f"ledger-token-{len(self.granted) + 1}")
            grant = {"access_token": self.granted[-1], "token_type": "Bearer", "expires_in": 900}
            return httpx.Response(200, json=grant)
        if not self.granted or request.headers["authorization"] != f"Bearer {self.granted[-1]}":
            return httpx.Response(401)
        headers = {"x-ledger-version": self.version}
        if request.url.path == "/v2/notes":
            listed = [
                {"id": note, "rev": "r1", "updated_at": "2026-03-01T10:00:00Z"} for note in _NOTES
            ]
            return httpx.Response(200, json={"notes": listed, "next": None}, headers=headers)
        note = request.url.path.removeprefix("/v2/notes/")
        body = {
            "id": note,
            "title": f"Note {note}",
            "body": _NOTES[note],
            "url": f"https://ledger.example.com/notes/{note}",
            "updated_at": "2026-03-01T10:00:00Z",
        }
        return httpx.Response(200, json=body, headers=headers)


def _profile(directory: Path, version: str) -> bytes:
    """The fixture's profile, reviewed against `version`, its secret file in
    `directory`."""
    secret = directory / "ledger-client-secret"
    if not secret.exists():
        secret.write_text("ledger-client-secret-value\n")
        os.chmod(secret, 0o400)
    document = json.loads(PROFILE.read_text())
    document["credential"]["secret_file"] = str(secret)
    document["mapping"]["api_version"]["value"] = version
    return json.dumps(document).encode()


def _backend(ledger: _Ledger, raw: bytes) -> ServiceBackend:
    profile = parse_profile(raw, transport=ledger, resolve=ledger.resolve)
    site = partial(HttpSite, transport=ledger, resolve=ledger.resolve, sleep=ledger.sleep)
    return ServiceBackend([profile], {"http_mapped": site})


async def test_a_long_tail_upstream_is_enabled_from_its_spec(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the drafted spec does not pass `spec-check`, the worker does not put
    the notes it read with a minted token, a reader does not find a seeded phrase, an
    upstream on another API version is read on or not shown held, or assigning the
    profile reviewed against that version does not end the hold."""
    base = control_plane_url
    org = worker_source_org(unique_org("longtail"))
    checked, findings = spec_check.check_profile(PROFILE.read_bytes())
    assert checked is not None and findings == []

    ledger = _Ledger()
    backend = _backend(ledger, _profile(tmp_path, "2026-01"))
    (digest,) = backend.digests
    administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
    assignment = {
        "org": org,
        "namespace": DOCS,
        "name": NAME,
        "worker_subject": SERVICE,
        "reader": "http_mapped",
        "ref": "ledger",
        "generation": 1,
        "profile_digest": digest,
        "selection": "listed",
        "items": [{"id": "notes"}],
    }
    made = _post(base, administrator, "knowledge.source.worker_assign", assignment)
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
    reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

    def shown() -> dict[str, Any]:
        listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (source,) = listed.json()["sources"]
        return dict(source["sync"])

    try:
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["changed"], sync.get("api_version_held")) == ("ok", 2, None)
        assert ledger.granted == ["ledger-token-1"]
        search = {"org": org, "namespace": DOCS, "query": QUERY, "top_k": 5}
        found = _post(base, reader, "knowledge.search", search)
        assert found.status_code == 200, found.text[:300]
        ids = {
            hit["synced_from"]["document_id"]
            for hit in found.json()["results"]
            if hit.get("synced_from")
        }
        assert "n-1" in ids, found.text[:300]

        # The upstream moves to another version: the next turn holds the source.
        ledger.version = "2026-07"
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        sync_now = {"org": org, "namespace": DOCS, "name": NAME}
        asked = _post(base, writer, "knowledge.source.sync_now", sync_now)
        assert asked.status_code == 200, asked.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["reason"]) == ("blocked", "api_version_changed")
        assert sync["api_version_held"]["reported"] == "2026-07"
        assert sync["next_due_at"] == ""
        assert "ledger-token" not in json.dumps(sync)

        # A person assigns the profile reviewed against it, which ends the hold.
        await backend.aclose()
        backend = _backend(ledger, _profile(tmp_path, "2026-07"))
        (reviewed,) = backend.digests
        again = {**assignment, "profile_digest": reviewed}
        changed = _post(base, administrator, "knowledge.source.worker_assign", again)
        assert changed.status_code == 200 and changed.json()["changed"], changed.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync.get("api_version_held")) == ("ok", None)
    finally:
        await backend.aclose()
        await loom.aclose()
