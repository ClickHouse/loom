"""A spec's link pattern on a turn's last commit, and a turn that qualifies a revision of
the spec. A server that lists `link_patterns` is sent the pattern on every done commit
and, with a report, the harness's check of it, never among the report's `checks`; an
older server is sent neither. A turn whose `qualify` names `revision` qualifies the
revision it binds, puts only the access probe, lists nothing, keeps no time for a batch,
and sends the revision's contract as `revision_contract`, never as `contract`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from conformance_fakes import PAIRS, block
from loom_source_worker import sync
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from test_sync_declared_contract import CONTRACT
from test_sync_qualify_turn import _CANARY, _Mirrored
from turn_fakes import Loom, Pages

_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
_COMMIT = jsonschema.Draft202012Validator(_WIRE["knowledge.source.worker.commit"]["input"])
_LINKS = ["budget_reservations", "contract_v2", "contract_declared", "link_patterns"]
_PATTERN = "https://wiki.example.com/pages/{id}"
_REVISED = {**CONTRACT, "lag_bounds": {"content_s": 900}}


@pytest.fixture(autouse=True)
def _no_line_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "_unavailable_logged_at", None)
    monkeypatch.setattr(sync, "_claim_failed_logged_at", {})


def _profile(tmp_path: Path, *, contract: dict[str, Any] | None, pattern: str = "") -> Any:
    """A pages profile read on a service credential whose block claims `service_auth`
    and declares `contract`, with `pattern` as its link pattern; with no `contract`, one
    with no `conformance` block."""
    token = tmp_path / "upstream-token"
    token.write_text("a-token")
    document: dict[str, Any] = {
        "reader": "pages",
        "documents": {"a": "text a", "b": "text b"},
        "origin": "https://wiki.example.com",
        "credential_file": str(token),
    }
    if contract is not None:
        document["conformance"] = {**block(PAIRS / "service_auth" / "meets"), "contract": contract}
    if pattern:
        document["link_pattern"] = pattern
    return parse_profile(json.dumps(document).encode())


async def _turn(loom: Loom, backend: ServiceBackend, digests: list[str]) -> TurnReport:
    try:
        return await run_turn(
            loom,
            backend,
            readers=[loom.reader],
            digests=digests,
            limits=SyncLimits(),
            now=asyncio.get_running_loop().time,
        )
    finally:
        await backend.aclose()


@pytest.mark.parametrize("qualify", [True, False], ids=["qualification turn", "ordinary turn"])
async def test_a_done_commit_carries_the_pattern_and_a_report_its_check(
    tmp_path: Path, qualify: bool
) -> None:
    """Fails when the pattern is not on the last commit, rides an earlier one, or its
    check is sent without a report or among the report's `checks`."""
    profile = _profile(tmp_path, contract=CONTRACT, pattern=_PATTERN)
    loom = Loom(digest=profile.digest)
    loom.features = _LINKS
    if qualify:
        loom.qualify = {"stage": "live", "reason": "first"}
    backend = ServiceBackend([profile], readers={"pages": Pages})
    assert (await _turn(loom, backend, [profile.digest])).outcome == "done"
    *earlier, last = loom.sent("commit")
    assert not any("link_pattern" in c or "link_pattern_check" in c for c in earlier)
    assert last["link_pattern"] == _PATTERN
    if qualify:
        # The block's recording holds no epoch to check the pattern on.
        assert last["link_pattern_check"] == {
            "outcome": "failed",
            "reason": "link_pattern:no_fixtures",
            "fixture": "fixtures",
        }
        assert all(check["name"] != "link_pattern" for check in last["qualification"]["checks"])
    else:
        assert "link_pattern_check" not in last and "qualification" not in last
    _COMMIT.validate({**last, "org": "acme"})


@pytest.mark.parametrize(
    "features", [None, ["budget_reservations", "contract_v2"]], ids=["none", "older server"]
)
async def test_a_server_that_does_not_store_patterns_is_sent_none(
    tmp_path: Path, features: list[str] | None
) -> None:
    profile = _profile(tmp_path, contract=CONTRACT, pattern=_PATTERN)
    loom = Loom(digest=profile.digest)
    loom.features = features
    loom.qualify = {"stage": "live", "reason": "first"}
    backend = ServiceBackend([profile], readers={"pages": Pages})
    assert (await _turn(loom, backend, [profile.digest])).outcome == "done"
    for commit in loom.sent("commit"):
        assert "link_pattern" not in commit and "link_pattern_check" not in commit


class _Proven:
    """A harness result that proves `document_permissions` and passes the link check."""

    def __init__(self, spec_digest: str) -> None:
        self._digest = spec_digest

    def wire(self) -> dict[str, Any]:
        return {
            "spec_digest": self._digest,
            "stage": "live",
            "api_version": "v1",
            "results": [
                {"word": "document_permissions", "outcome": "proven", "reason": "", "fixture": "f"}
            ],
            "checks": [],
            "ran_at": "2026-03-10T12:00:00+00:00",
        }

    def proves(self, word: str) -> bool:
        return word == "document_permissions"

    def link_pattern_check(self) -> dict[str, str]:
        return {"outcome": "passed", "reason": "", "fixture": ""}


class _Declares(Pages):
    """A pages reader that reports the table contract it reads under, as a table
    reader does."""

    def contract_summary(self) -> dict[str, Any]:
        return {
            "contract": 1,
            "kind": "table",
            "access": "per_document",
            "deletion_mode": "snapshot",
            "permission_lag_s": 3600,
            "kit": None,
        }


async def test_a_revision_turn_qualifies_the_revision_and_lists_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn bound to a revision lists or puts the source's documents, sends
    an observation or what its reader reports of itself, or sends the revision's
    contract as the source's `contract`."""
    assigned = _profile(tmp_path, contract=CONTRACT)
    revision = _profile(tmp_path, contract=_REVISED, pattern=_PATTERN)
    qualified: list[str] = []

    async def qualify(subject: Any, **_: Any) -> _Proven:
        qualified.append(subject.spec_digest)
        return _Proven(subject.spec_digest)

    monkeypatch.setattr(sync.harness, "qualify", qualify)
    loom = _Mirrored(revision.digest)
    loom.features = [*_LINKS, "access_lists"]
    loom.qualify = {"stage": "live", "reason": "request", "revision": True, "canary": _CANARY}
    loom.held = ["gone"]  # a copy an ordinary turn's absence check would report
    backend = ServiceBackend([assigned, revision], readers={"pages": _Declares})
    report = await _turn(loom, backend, sorted([assigned.digest, revision.digest]))
    assert report.outcome == "done"
    assert qualified == [revision.digest]
    assert [put["document_id"] for put in loom.sent("put")] == [_CANARY["document_id"]]
    assert not any(commit["observations"] for commit in loom.sent("commit"))
    last = loom.sent("commit")[-1]
    assert last["done"] and last["canary_put"] is True
    assert last["qualification"]["spec_digest"] == revision.digest
    assert last["revision_contract"] == _REVISED and "contract" not in last
    assert last["link_pattern"] == _PATTERN
    assert last["link_pattern_check"]["outcome"] == "passed"
    for absent in ("reader_options", "reader_stats", "fields_digest", "table_contract"):
        assert absent not in last
    _COMMIT.validate({**last, "org": "acme"})


async def test_a_revision_with_no_conformance_block_reports_that_it_claims_no_word(
    tmp_path: Path,
) -> None:
    """Fails when the turn bound to a revision whose spec has no `conformance` block sends
    no report, which leaves the revision unqualified for good, sends one that claims a
    word, or lists, puts or declares a contract for it."""
    assigned = _profile(tmp_path, contract=CONTRACT)
    revision = _profile(tmp_path, contract=None)
    loom = Loom(digest=revision.digest)
    loom.features = _LINKS
    loom.qualify = {"stage": "live", "reason": "request", "revision": True}
    backend = ServiceBackend([assigned, revision], readers={"pages": Pages})
    report = await _turn(loom, backend, sorted([assigned.digest, revision.digest]))
    assert report.outcome == "done"
    assert loom.sent("put") == []
    assert not any(commit["observations"] for commit in loom.sent("commit"))
    last = loom.sent("commit")[-1]
    sent = last["qualification"]
    assert (sent["spec_digest"], sent["stage"], sent["checks"]) == (revision.digest, "live", [])
    assert {r["outcome"] for r in sent["results"]} == {"not_claimed"}
    assert "revision_contract" not in last and "contract" not in last
    assert "link_pattern_check" not in last and last["link_pattern"] == ""
    _COMMIT.validate({**last, "org": "acme"})


@pytest.mark.parametrize(
    ("revision", "qualify_s"),
    [(True, 150.0), (False, 75.0)],
    ids=["revision turn", "qualification turn"],
)
async def test_only_a_turn_that_lists_keeps_time_for_its_last_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revision: bool, qualify_s: float
) -> None:
    """Fails when a revision turn of a server that serves put_batch, which lists nothing
    and sends no batch, qualifies in less than the 150 s of reading the shortest claim
    leaves, or when a qualification before a listing runs into the time the turn keeps
    for its last batch."""
    profile = _profile(tmp_path, contract=_REVISED)
    deadlines: list[float] = []

    async def qualify(subject: Any, *, deadline: float, **_: Any) -> _Proven:
        deadlines.append(deadline)
        return _Proven(subject.spec_digest)

    monkeypatch.setattr(sync.harness, "qualify", qualify)
    loom = Loom(digest=profile.digest)
    loom.features = [*_LINKS, sync.PUT_BATCH]
    loom.turn_ends_in_s = 180
    loom.qualify = {"stage": "live", "reason": "request", "revision": revision}
    backend = ServiceBackend([profile], readers={"pages": Pages})
    try:
        report = await run_turn(
            loom,
            backend,
            readers=[loom.reader],
            digests=[profile.digest],
            limits=SyncLimits(),
            now=lambda: 0.0,
        )
    finally:
        await backend.aclose()
    assert report.outcome == "done"
    assert deadlines == [qualify_s]
    assert bool(loom.sent("put_batch")) is not revision
