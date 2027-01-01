"""A qualification turn of a mirrored source whose `qualify` names an access probe: once the
harness passes `document_permissions`, the turn puts that probe, alone and with the
access list the claim named, before its listing; keeps it out of the absence check; and
its last commit says whether the put was stored. Every claim lists `qualify_canary`,
`qualify_revision` and `mail_members` among its `features`."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from loom_source_worker import sync
from loom_source_worker.conformance.fake_upstream import NO_FAULTS
from loom_source_worker.loom_client import HttpLoom, LoomError, RateLimited
from loom_source_worker.service_backend import ServiceBackend
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import ReaderError
from test_conformance_words import credentialed, credentialed_profile
from test_sync_qualification import _backend
from turn_fakes import Loom

_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
_COMMIT = jsonschema.Draft202012Validator(_WIRE["knowledge.source.worker.commit"]["input"])
_CLAIM = jsonschema.Draft202012Validator(_WIRE["knowledge.source.worker.claim"]["input"])
_FEATURES = ["budget_reservations", "contract_v2", "access_lists"]
_CANARY = {
    "document_id": "loom-canary-0123456789abcdef",
    "member": "canary-0123456789abcdef@probe.invalid",
    "group": "probe-unmapped-0123456789abcdef",
}


class _Mirrored(Loom):
    """A server that stores lists, with `team/wiki` assigned mirrored; it holds the copies
    the turn put and those in `held`, answers a put of the probe with `probe_answer`, and
    a claim with the share `budget` when one is set."""

    def __init__(self, digest: str) -> None:
        super().__init__(digest=digest)
        self.held: list[str] = []
        self.probe_answer: dict[str, Any] | Exception = {"status": "stored"}
        self.budget: dict[str, Any] | None = None

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        if answer["status"] == "claimed":
            answer["source"] |= {"access": "mirrored", "permission_lag_bound_s": 7200}
            answer["source"]["selection"] = "listed"
            if self.budget is not None:
                answer["budget"] = self.budget
        return answer

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments["document_id"] == _CANARY["document_id"]:
            self._record("put", arguments)
            if isinstance(self.probe_answer, Exception):
                raise self.probe_answer
            return {**self.probe_answer, "source_uri": "source-doc:probe"}
        return await super().put(arguments)

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("stored", arguments)
        ids = [put["document_id"] for put in self.sent("put")] + self.held
        items = [{"document_id": i, "revision": "r1", "searchable": True} for i in ids]
        return {"items": items, "next": ""}


def _report(word: str = "proven", *, read_upstream: bool = False) -> Any:
    """A harness result whose report passes, or fails, `document_permissions`; with
    `read_upstream`, made after one read of the upstream itself, as a live check makes."""

    class _Result:
        def wire(self) -> dict[str, Any]:
            return {
                "spec_digest": "ab" * 32,
                "stage": "live",
                "api_version": "v1",
                "results": [
                    {"word": "listing", "outcome": "proven", "reason": "", "fixture": "f"},
                    {"word": "document_permissions", "outcome": word, "reason": "", "fixture": "f"},
                ],
                "checks": [],
                "ran_at": "2026-03-10T12:00:00+00:00",
            }

        def proves(self, proven: str) -> bool:
            results = self.wire()["results"]
            return any(r["word"] == proven and r["outcome"] == "proven" for r in results)

    async def qualify(subject: Any, **_: Any) -> Any:
        if read_upstream:
            reader = await subject.make_reader(None, NO_FAULTS)
            with contextlib.suppress(ReaderError):
                await reader.fetch("a", deadline=asyncio.get_running_loop().time() + 60)
        return _Result()

    return qualify


async def _turn(loom: Loom, backend: ServiceBackend, digest: str) -> TurnReport:
    try:
        return await run_turn(
            loom,
            backend,
            readers=[loom.reader],
            digests=[digest],
            limits=SyncLimits(),
            now=asyncio.get_running_loop().time,
        )
    finally:
        await backend.aclose()


def _server(tmp_path: Path, reason: str = "first") -> tuple[_Mirrored, ServiceBackend, str]:
    backend, digest = _backend(tmp_path)
    loom = _Mirrored(digest)
    loom.features = _FEATURES
    loom.qualify = {"stage": "live", "reason": reason, "canary": dict(_CANARY)}
    return loom, backend, digest


@pytest.mark.parametrize("reason", ["request", "nightly"])
async def test_the_probe_is_put_alone_before_the_listing_with_the_claims_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Fails when the probe is not the turn's first put, carries more than the member and
    the group, or is reported absent; or when the last commit does not say it was
    stored. A requested and a nightly run qualify alike."""
    monkeypatch.setattr(sync.harness, "qualify", _report())
    loom, backend, digest = _server(tmp_path, reason)
    loom.held = ["gone"]  # a copy the listing no longer names
    assert (await _turn(loom, backend, digest)).outcome == "done"
    first, *listed = loom.sent("put")
    assert first["document_id"] == _CANARY["document_id"]
    assert (first["access"]["emails"], first["access"]["groups"]) == (
        [_CANARY["member"]],
        [_CANARY["group"]],
    )
    assert (first["access"]["domains"], first["access"]["anyone"]) == ([], False)
    assert [put["document_id"] for put in listed] == ["a", "b"]
    observed = [o for commit in loom.sent("commit") for o in commit["observations"]]
    assert observed == [{"document_id": "gone", "kind": "absent"}]
    last = loom.sent("commit")[-1]
    assert last["done"] and last["canary_put"] is True and "qualification" in last
    _COMMIT.validate({**last, "org": "acme"})
    assert all("canary_put" not in commit for commit in loom.sent("commit")[:-1])


@pytest.mark.parametrize(
    ("answer", "put"),
    [
        ({"status": "access_missing"}, False),
        (LoomError("VALIDATION_FAILED"), False),
    ],
)
async def test_a_probe_the_server_did_not_store_is_said_so_and_the_turn_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Any, put: bool
) -> None:
    monkeypatch.setattr(sync.harness, "qualify", _report())
    loom, backend, digest = _server(tmp_path)
    loom.probe_answer = answer
    assert (await _turn(loom, backend, digest)).outcome == "done"
    assert [p["document_id"] for p in loom.sent("put")][1:] == ["a", "b"]
    assert loom.sent("commit")[-1]["canary_put"] is put


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (RateLimited("RATE_LIMITED", 30), ""),
        (LoomError("UNAVAILABLE"), "internal"),
        # A server of the release before counts the probe toward the source's room.
        ({"status": "over_cap"}, ""),
        # The model gateway refused to embed it: the namespace's budget was spent.
        ({"status": "over_budget"}, ""),
    ],
)
async def test_a_probe_put_that_may_pass_when_asked_again_sends_no_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Any, error: str
) -> None:
    """Fails when a put of the probe that a later turn may store, such as one the server
    paced or did not answer, one over the namespace's model budget, or one a server of
    the release before kept out at the source's cap, ends the turn with a report the
    server would read as a probe the worker did not put, so a word an earlier run proved
    would be owed."""
    monkeypatch.setattr(sync.harness, "qualify", _report())
    loom, backend, digest = _server(tmp_path)
    loom.probe_answer = answer
    report = await _turn(loom, backend, digest)
    assert (report.outcome, report.error) == ("done", error)
    last = loom.sent("commit")[-1]
    assert last["done"] and "qualification" not in last and last["canary_put"] is False


@pytest.mark.parametrize("answer", [RateLimited("RATE_LIMITED", 30), LoomError("UNAVAILABLE")])
async def test_an_upstream_rate_limit_a_live_check_met_outlasts_a_probe_put_that_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: LoomError
) -> None:
    """Fails when a put of the probe that the server paced or did not answer hides the
    upstream rate limit a live check met: the last commit must still end the turn
    `rate_limited` with the upstream's answer, which the server shares with every process
    on the source's credential, and carry no report."""

    def origin(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "30"})

    monkeypatch.setattr(sync.harness, "qualify", _report(read_upstream=True))
    profile = credentialed_profile(tmp_path, origin)
    loom = _Mirrored(profile.digest)
    loom.reader, loom.features = "items", _FEATURES
    loom.qualify = {"stage": "live", "reason": "nightly", "canary": dict(_CANARY)}
    loom.budget = {"rps": 1.0, "ends_in_s": 3600}
    loom.probe_answer = answer
    report = await _turn(loom, credentialed(profile), profile.digest)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    assert [put["document_id"] for put in loom.sent("put")] == [_CANARY["document_id"]]
    last = loom.sent("commit")[-1]
    assert last["rate_limit_answers"] == [{"status": 429, "headers": {"retry-after": "30"}}]
    assert last["done"] and "qualification" not in last and last["canary_put"] is False


async def test_no_probe_for_a_report_that_does_not_pass_the_word_or_a_namespace_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a probe is put that the server will not read: for a report that does
    not pass `document_permissions`, or for a source read by every reader of its
    namespace."""
    monkeypatch.setattr(sync.harness, "qualify", _report("failed"))
    loom, backend, digest = _server(tmp_path)
    assert (await _turn(loom, backend, digest)).outcome == "done"
    assert _CANARY["document_id"] not in [p["document_id"] for p in loom.sent("put")]
    assert loom.sent("commit")[-1]["canary_put"] is False
    monkeypatch.setattr(sync.harness, "qualify", _report())
    backend, digest = _backend(tmp_path)
    plain = Loom(digest=digest)
    plain.features = _FEATURES
    plain.qualify = {"stage": "live", "reason": "first", "canary": dict(_CANARY)}
    assert (await _turn(plain, backend, digest)).outcome == "done"
    assert [p["document_id"] for p in plain.sent("put")] == ["a", "b"]
    assert "canary_put" not in plain.sent("commit")[-1]


async def test_every_claim_lists_the_turn_protocol_words_this_worker_runs() -> None:
    """Fails when a claim leaves out `mail_members`, where the server would write a mirrored
    mail source's threads with no member check and answer none of its statuses, or
    `batch_past_refusals`, where a batch would end at each entry refused for itself."""
    sent: list[dict[str, Any]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "none", "retry_after_s": 15})

    async def sleep(_: float) -> None:
        return None

    loom = HttpLoom(
        origin="https://loom.example",
        org="acme",
        token=lambda: "a-token",
        transport=httpx.MockTransport(serve),
        sleep=sleep,
    )
    await loom.claim(["pages"], ["d" * 64])
    [arguments] = sent
    assert arguments["features"] == [
        "qualify_canary",
        "qualify_revision",
        "mail_members",
        "batch_past_refusals",
    ]
    _CLAIM.validate(arguments)
