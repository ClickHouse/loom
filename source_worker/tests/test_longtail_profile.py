"""A long-tail upstream no Loom code knows, read through a spec drafted for it alone
(`longtail_fakes`): an HTTP API that takes OAuth client credentials and reports its API
version in a header. The spec passes `spec-check` and qualifies offline on its recorded
fixtures, a turn the server asks to qualify reads the upstream with a token the worker
minted and reports the version the spec was reviewed against, and a turn after the
upstream moved to another version ends held. The profile reviewed against the new
version, its fixtures recorded again at it, qualifies as a revision and reads the
upstream. No test sends a request over the network."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from longtail_fakes import FIXTURES, NOTES, PROFILE, SECRET, Ledger, longtail_profile
from loom_source_worker import spec_check, sync_main
from loom_source_worker.conformance.fixtures import fixtures_digest
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from turn_fakes import Loom

_PROVEN = {"listing", "service_auth"}


@pytest.fixture(autouse=True)
def _process() -> Iterator[None]:
    """What `main` sets for its process is put back: the umask and the log level."""
    package = logging.getLogger("loom_source_worker")
    level, umask = package.level, os.umask(0)
    os.umask(umask)
    yield
    os.umask(umask)
    package.setLevel(level)


async def _turn(
    ledger: Ledger, *raws: bytes, qualify: dict[str, Any] | None = None
) -> tuple[Loom, TurnReport]:
    """One turn of a worker that mounts the profiles `raws`, bound to the last."""
    profiles = [parse_profile(raw, transport=ledger, resolve=ledger.resolve) for raw in raws]
    backend = ServiceBackend(profiles, {"http_mapped": partial(HttpSite, **ledger.options())})
    loom = Loom(reader="http_mapped", digest=profiles[-1].digest)
    loom.features = ["contract_v2", "api_version_hold"]
    loom.qualify = qualify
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


def _proven(results: list[dict[str, Any]]) -> set[str]:
    return {result["word"] for result in results if result["outcome"] == "proven"}


def test_the_spec_passes_spec_check_and_pins_its_fixtures(tmp_path: Path) -> None:
    profile, findings = spec_check.check_profile(PROFILE.read_bytes())
    assert findings == [] and profile is not None and profile.conformance is not None
    assert profile.conformance.fixtures_sha256 == fixtures_digest(FIXTURES)
    assert profile.digest != parse_profile(longtail_profile(tmp_path, value="2026-07")).digest


def test_the_spec_qualifies_offline_on_its_recorded_fixtures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `qualify --offline` does not prove each word the spec claims on its
    recording, or its report names another API version than the mapping's."""
    monkeypatch.delenv(sync_main.CONFIG_VARIABLE, raising=False)
    path = tmp_path / "ledger.json"
    path.write_bytes(longtail_profile(tmp_path))
    argv = ["loom-source-sync", "qualify", "--offline", "--profile", str(path), "--json"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    assert exited.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["stage"], report["api_version"]) == ("offline", "2026-01")
    assert _proven(report["results"]) == _PROVEN


async def test_a_qualifying_turn_reads_the_upstream_with_a_minted_token(tmp_path: Path) -> None:
    """Fails when the worker does not mint a token before its first request, sends one
    the endpoint did not grant, asks for another API version, misses a note, or the
    turn's report does not prove the spec's words live for the version it was reviewed
    against."""
    ledger = Ledger()
    loom, report = await _turn(
        ledger, longtail_profile(tmp_path), qualify={"stage": "live", "reason": "first"}
    )

    assert (report.error, report.counts["uploaded"]) == ("", 2)
    assert {put["document_id"] for put in loom.sent("put")} == set(NOTES)
    api = [r for r in ledger.requests if r.headers["host"] == "ledger.example.com"]
    assert ledger.granted == ["ledger-token-1"]
    assert {r.headers["authorization"] for r in api} == {"Bearer ledger-token-1"}
    assert {r.headers["x-ledger-version"] for r in api} == {"2026-01"}
    (last,) = [commit for commit in loom.sent("commit") if commit["done"]]
    qualification = last["qualification"]
    assert (qualification["stage"], qualification["api_version"]) == ("live", "2026-01")
    assert _proven(qualification["results"]) == _PROVEN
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


async def test_the_profile_reviewed_against_a_new_version_qualifies_as_a_revision(
    tmp_path: Path,
) -> None:
    """Fails when the profile reviewed against the upstream's new version, mounted beside
    the assigned one, does not prove the spec's words live, for that version, in the turn
    bound to it, or that turn puts a document."""
    ledger = Ledger()
    ledger.version = "2026-07"
    reviewed = longtail_profile(tmp_path, value="2026-07")
    loom, report = await _turn(
        ledger,
        longtail_profile(tmp_path),
        reviewed,
        qualify={"stage": "live", "reason": "request", "revision": True},
    )

    assert report.error == "" and loom.sent("put") == []
    (last,) = [commit for commit in loom.sent("commit") if commit["done"]]
    qualification = last["qualification"]
    assert qualification["spec_digest"] == parse_profile(reviewed).digest
    assert (qualification["stage"], qualification["api_version"]) == ("live", "2026-07")
    assert _proven(qualification["results"]) == _PROVEN
    assert ledger.granted == ["ledger-token-1"]
