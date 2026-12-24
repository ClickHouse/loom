"""A long-tail upstream no Loom code knows, read through a spec drafted for it alone
(`fixtures/longtail/profile.json`): an HTTP API that takes OAuth client credentials and
reports its API version in a header. The spec passes `spec-check`, a turn reads the
upstream with a token the worker minted, and a turn after the upstream moved to another
version ends held. No test sends a request over the network."""

from __future__ import annotations

import asyncio
import json
import os
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from loom_source_worker import spec_check
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from mapped_fakes import Origin
from turn_fakes import Loom

PROFILE = Path(__file__).parent / "fixtures" / "longtail" / "profile.json"
SECRET = "ledger-client-secret-value"
_NOTES = {
    "n-1": "The ferrovane ledger closes at the third bell.",
    "n-2": "Ledger corrections are filed by the quartermaster.",
}


class Ledger:
    """The upstream's API at `ledger.example.com` and its token endpoint at
    `login.example.com`, one transport. The API answers only the bearer token the
    endpoint granted last, and reports `version` in `x-ledger-version`."""

    def __init__(self) -> None:
        self.version = "2026-01"
        self.granted: list[str] = []
        self.site = Origin(self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "login.example.com":
            self.granted.append(f"ledger-token-{len(self.granted) + 1}")
            grant = {"access_token": self.granted[-1], "token_type": "Bearer", "expires_in": 900}
            return httpx.Response(200, json=grant)
        if not self.granted or request.headers["authorization"] != f"Bearer {self.granted[-1]}":
            return httpx.Response(401)
        headers = {"x-ledger-version": self.version}
        path = request.url.path
        if path == "/v2/notes":
            listed = [
                {"id": note, "rev": "r1", "updated_at": "2026-03-01T10:00:00Z"} for note in _NOTES
            ]
            return httpx.Response(200, json={"notes": listed, "next": None}, headers=headers)
        note = path.removeprefix("/v2/notes/")
        body = {
            "id": note,
            "title": f"Note {note}",
            "body": _NOTES[note],
            "url": f"https://ledger.example.com/notes/{note}",
            "updated_at": "2026-03-01T10:00:00Z",
        }
        return httpx.Response(200, json=body, headers=headers)


def longtail_profile(directory: Path, **version: Any) -> bytes:
    """The fixture's profile, its secret file at `directory` and its API version's keys
    set to `version`."""
    secret = directory / "ledger-client-secret"
    if not secret.exists():
        secret.write_text(SECRET + "\n")
        os.chmod(secret, 0o400)
    document = json.loads(PROFILE.read_text())
    document["credential"]["secret_file"] = str(secret)
    document["mapping"]["api_version"].update(version)
    return json.dumps(document).encode()


async def _turn(ledger: Ledger, raw: bytes) -> tuple[Loom, TurnReport]:
    profile = parse_profile(raw, transport=ledger.site, resolve=ledger.site.resolve)
    backend = ServiceBackend([profile], {"http_mapped": partial(HttpSite, **ledger.site.options())})
    loom = Loom(reader="http_mapped", digest=profile.digest)
    loom.features = ["api_version_hold"]
    try:
        report = await run_turn(
            loom,
            backend,
            readers=backend.readers,
            digests=backend.digests,
            limits=SyncLimits(),
            now=asyncio.get_running_loop().time,
        )
    finally:
        await backend.aclose()
    return loom, report


def test_the_spec_passes_spec_check(tmp_path: Path) -> None:
    profile, findings = spec_check.check_profile(PROFILE.read_bytes())
    assert findings == [] and profile is not None
    assert profile.digest != parse_profile(longtail_profile(tmp_path, value="2026-07")).digest


async def test_a_turn_reads_the_upstream_with_a_minted_token(tmp_path: Path) -> None:
    """Fails when the worker does not mint a token before its first request, sends one
    the endpoint did not grant, asks for another API version, or misses a note."""
    ledger = Ledger()
    loom, report = await _turn(ledger, longtail_profile(tmp_path))

    assert (report.error, report.counts["uploaded"]) == ("", 2)
    assert {put["document_id"] for put in loom.sent("put")} == set(_NOTES)
    api = [r for r in ledger.site.requests if r.headers["host"] == "ledger.example.com"]
    assert ledger.granted == ["ledger-token-1"]
    assert {r.headers["authorization"] for r in api} == {"Bearer ledger-token-1"}
    assert {r.headers["x-ledger-version"] for r in api} == {"2026-01"}
    assert SECRET not in repr(loom.ops) and "ledger-token-1" not in repr(loom.ops)


async def test_an_upstream_on_another_version_holds_the_source(tmp_path: Path) -> None:
    ledger = Ledger()
    ledger.version = "2026-07"
    loom, report = await _turn(ledger, longtail_profile(tmp_path))

    assert report.error == "api_version_changed" and loom.sent("put") == []
    (last,) = [commit for commit in loom.sent("commit") if commit["done"]]
    assert (last["error"], last["observed_api_version"]) == ("api_version_changed", "2026-07")
    # The profile reviewed against the new version reads it.
    _, report = await _turn(ledger, longtail_profile(tmp_path, value="2026-07"))
    assert (report.error, report.counts["uploaded"]) == ("", 2)
