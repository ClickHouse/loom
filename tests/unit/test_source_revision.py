"""A revision of an assigned source's spec, qualified under its own digest. A namespace
admin asks for it with `sync_now(qualify, profile_digest)`; the next claim of a worker
that holds both digests and lists `qualify_revision` is a turn bound to it, whose last
commit records the revision's report, contract and link pattern beside the assigned
spec's and changes nothing else. The link pattern of the assigned spec resolves links
only once its check passed under that digest. The registry, the leases and the sync
states are in memory."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

import pytest

from server.knowledge.api.models_contract import DeclaredContract
from server.knowledge.app import conformance
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.assigned_source import copy_uri
from server.knowledge.domain.source_contract import WORDS
from server.knowledge.domain.source_worker_schedule import QUALIFY_REQUESTED_KEY
from server.knowledge.domain.sources import MIRRORED_ACCESS
from tests.unit import test_source_worker_ops as ops
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_claim_qualify_turn import _passing, _Probe
from tests.unit.test_claim_qualify_turn import probe as probe  # the fixture
from tests.unit.test_source_worker_mirrored import _list, _mirrored
from tests.unit.test_source_worker_mirrored import mirror as mirror  # the fixture
from tests.unit.test_source_worker_ops import DIGEST, _claim, _done, _qualification, _World
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.test_source_worker_put_batch import _batch, _entry
from tests.unit.test_source_worker_put_batch import lane as lane  # the fixture
from tests.unit.test_sync_now_qualify import _ask, _refusal

REVISION = "cd" * 32
PATTERN = "https://notes.example.com/pages/{id}"
REVISED = {
    "data_sets": [{"name": "documents", "words": ["listing"]}],
    "lag_bounds": {"content_s": 600},
    "terms": None,
    "credential_mode": "service",
}
FEATURES = ["qualify_revision"]
HELD = [DIGEST, REVISION]
PASSED = {"outcome": "passed", "reason": "", "fixture": ""}
# What a revision turn's last commit writes; every other key stays as its claim found it.
_TURN_KEYS = {
    "turn",
    "turn_seq",
    "turn_done",
    conformance.REVISION_KEY,
    conformance.REVISION_RECORD_KEY,
    conformance.REVISION_TURN_KEY,
}


def _reported(world: _World) -> None:
    """The assigned spec's first turn, which stores its report."""
    world.assign()
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(ops.INTERVAL)


def _revision_done(claim: str, **fields: Any) -> Any:
    sent: dict[str, Any] = {
        "qualification": _qualification(REVISION),
        "revision_contract": REVISED,
        "link_pattern": PATTERN,
        "link_pattern_check": PASSED,
        **fields,
    }
    return _done(claim, **sent)


def test_profile_digest_goes_only_with_qualify(world: _World) -> None:
    world.assign()
    assert _refusal(lambda: _ask(profile_digest=REVISION)) == (
        422,
        "BAD_CONFIG",
        "profile_digest_needs_qualify",
    )
    assert world.detail() == {}


def test_a_requested_revision_is_qualified_on_a_worker_that_holds_it(world: _World) -> None:
    """Fails when the request is not recorded, when a worker that lacks the revision or
    the feature is bound to it, when the revision turn is not bound to the revision's
    digest, or when its last commit records anything as the assigned spec's or does not
    record the revision's report, contract and pattern."""
    _reported(world)
    _ask(qualify=True, profile_digest=REVISION)
    asked = world.detail()[conformance.REVISION_KEY]
    assert asked == {
        "digest": REVISION,
        "requested_at": world.now.isoformat(timespec="microseconds"),
    }
    assert world.detail()["requested_at"]
    for claim in ({"profile_digests": HELD}, {"features": FEATURES}):
        answer = _claim(**claim)
        assert answer.source.profile_digest == DIGEST and answer.source.qualify is None
        world.leases.clear()
    answer = _claim(features=FEATURES, profile_digests=HELD)
    qualify = answer.source.qualify
    assert answer.source.profile_digest == REVISION
    assert qualify is not None and (qualify.revision, qualify.reason) == (True, "request")
    assert world.detail()[conformance.REVISION_TURN_KEY]["digest"] == REVISION
    assert conformance.TURN_KEY not in world.detail()  # the build before reads it as a probe
    before = world.detail()
    world.tick(60)
    ended = _revision_done(answer.claim, checkpoint="elsewhere", contract=REVISED)
    assert ended.qualification == "stored_revision"
    after = world.detail()
    assert {k: v for k, v in after.items() if k not in _TURN_KEYS} == {
        k: v for k, v in before.items() if k not in _TURN_KEYS
    }
    assert conformance.REVISION_TURN_KEY not in after
    record = after[conformance.REVISION_RECORD_KEY]
    assert record["digest"] == REVISION and record["link_pattern"] == PATTERN
    assert record["contract"] == DeclaredContract.model_validate(REVISED).model_dump(mode="json")
    assert record["report"]["spec_digest"] == REVISION
    assert record["report"][conformance.CHECK_KEY] == PASSED
    assert after[conformance.REPORT_KEY]["spec_digest"] == DIGEST
    # The source's next turn runs under the assigned spec at once.
    again = _claim(features=FEATURES, profile_digests=HELD)
    assert again.source.profile_digest == DIGEST and again.source.qualify is None


def test_a_revision_turn_that_sent_no_report_is_tried_again_after_a_day(world: _World) -> None:
    """Fails when a revision turn whose last commit carried no report is asked again at
    once, or never; or when a new request waits for that day."""
    _reported(world)
    _ask(qualify=True, profile_digest=REVISION)
    first = _claim(features=FEATURES, profile_digests=HELD)
    assert first.source.qualify is not None and first.source.qualify.revision
    _done(first.claim)
    assert conformance.REVISION_RECORD_KEY not in world.detail()
    world.tick(ops.INTERVAL)
    assert _claim(features=FEATURES, profile_digests=HELD).source.qualify is None
    world.leases.clear()
    world.tick(conformance.RETRY_AFTER_S)
    retried = _claim(features=FEATURES, profile_digests=HELD)
    assert retried.source.qualify is not None and retried.source.qualify.revision
    assert _revision_done(retried.claim).qualification == "stored_revision"
    world.tick(ops.INTERVAL)
    _ask(qualify=True, profile_digest=REVISION)
    asked = _claim(features=FEATURES, profile_digests=HELD)
    assert asked.source.qualify is not None and asked.source.qualify.revision


def test_a_revision_turn_that_never_ends_is_tried_again_after_a_day(world: _World) -> None:
    """Fails when a revision turn whose lease ran out with no last commit, as one whose
    claim was lost or whose worker died, leaves the revision due at the next claim, which
    would hold back every turn of the assigned spec while each try ends so; or when the
    revision is never tried again."""
    _reported(world)
    _ask(qualify=True, profile_digest=REVISION)
    lost = _claim(features=FEATURES, profile_digests=HELD)
    assert lost.source.qualify is not None and lost.source.qualify.revision
    world.tick(ops.BOUND + 1)  # the turn's lease ends; no last commit came
    ordinary = _claim(features=FEATURES, profile_digests=HELD)
    assert ordinary.source.profile_digest == DIGEST and ordinary.source.qualify is None
    _done(ordinary.claim)
    world.tick(conformance.RETRY_AFTER_S)
    retried = _claim(features=FEATURES, profile_digests=HELD)
    assert retried.source.profile_digest == REVISION
    assert retried.source.qualify is not None and retried.source.qualify.revision


def test_a_mirrored_revision_turn_judges_its_access_probe(
    world: _World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a revision turn of a mirrored source names no access probe, records it
    where the build before would not read it as one, or does not judge and retire it as
    any qualification turn does; the probe's outcome goes into the revision's record."""
    src = _mirrored(world)
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(ops.INTERVAL)
    _ask(qualify=True, profile_digest=REVISION)
    answer = _claim(features=["qualify_canary", *FEATURES], profile_digests=HELD)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    assert canary is not None and answer.source.qualify.revision  # type: ignore[union-attr]
    claimed = world.detail()
    assert claimed[conformance.TURN_KEY]["canary"] == canary.model_dump()
    assert "digest" not in claimed[conformance.TURN_KEY]
    assert claimed[conformance.REVISION_TURN_KEY]["digest"] == REVISION
    ended = _revision_done(
        answer.claim, qualification=_passing(spec_digest=REVISION), canary_put=True
    )
    assert ended.qualification == "stored_revision"
    uri = copy_uri(world.rows[src.name], canary.document_id)
    assert [probed[1] for probed in probe.probed] == [uri] and probe.retired == [[uri]]
    after = world.detail()
    assert after[conformance.TURN_KEY] == {"canary": canary.model_dump()}
    record = after[conformance.REVISION_RECORD_KEY]["report"]
    permissions = next(r for r in record["results"] if r["word"] == "document_permissions")
    assert permissions["outcome"] == "proven"
    # The assigned spec's report keeps its own pass, held for no probe of its own.
    assert after[conformance.REPORT_KEY]["spec_digest"] == DIGEST


def test_a_revision_turn_puts_its_access_probe_alone(
    world: _World, library: ops._Library, mirror: Any, claims: Any, probe: _Probe
) -> None:
    """Fails when a turn bound to a revision stores any document but the access probe its
    claim named, which would be a copy read through a spec no admin approved."""
    _mirrored(world)
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(ops.INTERVAL)
    _ask(qualify=True, profile_digest=REVISION)
    answer = _claim(features=["qualify_canary", *FEATURES], profile_digests=HELD)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    assert canary is not None
    refused = ops._refused(
        lambda: ops._put(answer.claim, ops._upload(access=_list())), "VALIDATION_FAILED"
    )
    assert refused.to_detail()["reason"] == "revision_turn"
    assert library.docs == {}
    listed = _list(emails=[canary.member], groups=[canary.group])
    put = ops._put(answer.claim, ops._upload(canary.document_id, access=listed))
    assert put.status == "stored"
    # A turn of the assigned spec puts its documents.
    _revision_done(answer.claim, qualification=_passing(spec_digest=REVISION), canary_put=True)
    world.tick(ops.INTERVAL)
    ordinary = _claim(features=["qualify_canary", *FEATURES], profile_digests=HELD)
    assert ordinary.source.profile_digest == DIGEST
    assert ops._put(ordinary.claim, ops._upload(access=_list())).status == "stored"


def test_a_revision_turns_batch_puts_its_access_probe_alone(
    world: _World, lane: ops._Library, mirror: Any, claims: Any, probe: _Probe
) -> None:
    """Fails when a batch of a turn bound to a revision stores any document but the access
    probe its claim named, or goes on past the first other entry, which it refuses as
    that entry's put does."""
    src = _mirrored(world)
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(ops.INTERVAL)
    _ask(qualify=True, profile_digest=REVISION)
    answer = _claim(features=["qualify_canary", *FEATURES], profile_digests=HELD)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    assert canary is not None
    listed = _list(emails=[canary.member], groups=[canary.group])
    got = _batch(
        answer.claim,
        _entry(canary.document_id, access=listed),
        _entry("page-1", access=_list()),
        _entry("page-2", access=_list()),
    )
    assert [(r.status, r.error_code, r.reason) for r in got.results] == [
        ("stored", "", ""),
        ("failed", "VALIDATION_FAILED", "revision_turn"),
        ("not_attempted", "", ""),
    ]
    assert list(lane.docs) == [copy_uri(world.rows[src.name], canary.document_id)]


def test_an_approved_revision_that_claims_no_word_stops_naming_an_access_probe(
    world: _World, mirror: Any, probe: _Probe
) -> None:
    """Fails when an approved revision whose spec has no conformance block, whose turn
    reported that it claims no word, keeps a mirrored source's claims naming an access
    probe once UNREPORTED_TURNS of its turns ended with no report, as the turns of such a
    spec assigned directly stop."""
    _mirrored(world)
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(ops.INTERVAL)
    _ask(qualify=True, profile_digest=REVISION)
    features = ["qualify_canary", *FEATURES]
    bound = _claim(features=features, profile_digests=HELD)
    assert bound.source.qualify is not None and bound.source.qualify.revision
    unclaimed = [{"word": word, "outcome": "not_claimed"} for word in WORDS]
    ended = _done(bound.claim, qualification=_qualification(REVISION, results=unclaimed))
    assert ended.qualification == "stored_revision"
    approved = conformance.approved(world.detail(), REVISION)
    world.states["notes"]["detail"] = json.dumps(approved)
    world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200, profile_digest=REVISION)
    world.tick(conformance.RETRY_AFTER_S)
    named = []
    for _ in range(conformance.UNREPORTED_TURNS + 2):
        answer = _claim(features=features, profile_digests=[REVISION])
        qualify = answer.source.qualify
        assert qualify is not None and qualify.reason == "first"
        named.append(qualify.canary is not None)
        _done(answer.claim)
        world.tick(ops.INTERVAL)
    assert named == [True] * conformance.UNREPORTED_TURNS + [False, False]


def test_a_revision_turn_adds_nothing_to_the_sources_listing_and_records_no_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn bound to a revision, whose state keeps the counts the last turn
    of the assigned spec left, has them shown as its own running turn's while its listing
    goes on or once it ended, or folds them into the listing and records a failed pass of
    them when it lapses."""
    recorded: list[Any] = []

    async def record(records: list[Any]) -> None:
        recorded.extend(records)

    monkeypatch.setattr("server.knowledge.app.source_passes.record", record)
    world.assign()
    counts = {"listed": 5, "uploaded": 5, "pages": 2, "passed": 5}
    first = _done(
        _claim().claim,
        counts=counts,
        listing="partial",
        checkpoint="row-5",
        qualification=_qualification(),
    )
    assert first.qualification == "stored" and len(recorded) == 1
    world.tick(ops.INTERVAL)
    listing = world.detail()["listing"]
    assert (listing["base_done"], listing["ended_at"]) == (5, "")
    _ask(qualify=True, profile_digest=REVISION)
    bound = _claim(features=FEATURES, profile_digests=HELD)
    assert bound.source.profile_digest == REVISION
    assert ops._commit(bound.claim, counts={"listed": 1, "pages": 1, "passed": 1}).status == "ok"
    running = world.detail()
    # Its commit names it and keeps the last turn's counts, which name that turn.
    assert running["turn"] != running[passes.COUNTS_TURN] and running["counts"]["passed"] == 5
    assert passes.running_turn(running) is None and running["listing"] == listing
    for ended in ("", running["turn_started_at"]):
        state = {**running, "listing": {**listing, "ended_at": ended}}
        assert passes.running_turn(state) is None
    world.tick(ops.BOUND + 1)  # the revision turn's lease ends with no last commit
    ordinary = _claim(features=FEATURES, profile_digests=HELD)
    assert ordinary.source.profile_digest == DIGEST
    assert world.detail()["listing"] == listing and len(recorded) == 1


def test_a_request_for_the_assigned_spec_made_with_the_revision_goes_first(world: _World) -> None:
    _reported(world)
    _ask(qualify=True, profile_digest=REVISION)
    _ask(qualify=True)
    answer = _claim(features=FEATURES, profile_digests=HELD)
    assert answer.source.profile_digest == DIGEST
    assert answer.source.qualify is not None and not answer.source.qualify.revision


def test_a_request_no_turn_answers_holds_back_no_revision_asked_after_it(world: _World) -> None:
    """Fails when a request for the assigned spec whose turns send no report, as a spec
    with no conformance block does, keeps a revision asked for after it from being bound,
    or when the revision's turn drops that request."""
    _reported(world)
    _ask(qualify=True)
    unreported = _claim(features=FEATURES, profile_digests=HELD)
    qualify = unreported.source.qualify
    assert qualify is not None and (qualify.reason, qualify.revision) == ("request", False)
    _done(unreported.claim)
    assert world.detail()[QUALIFY_REQUESTED_KEY]  # no report answered it
    world.tick(ops.INTERVAL)
    _ask(qualify=True, profile_digest=REVISION)
    bound = _claim(features=FEATURES, profile_digests=HELD)
    assert bound.source.profile_digest == REVISION
    assert _revision_done(bound.claim).qualification == "stored_revision"
    following = _claim(features=FEATURES, profile_digests=HELD)
    assert following.source.profile_digest == DIGEST
    assert following.source.qualify is not None and following.source.qualify.reason == "request"


def test_a_report_of_another_digest_is_not_recorded(world: _World) -> None:
    _reported(world)
    _ask(qualify=True, profile_digest=REVISION)
    answer = _claim(features=FEATURES, profile_digests=HELD)
    ended = _revision_done(answer.claim, qualification=_qualification("ef" * 32))
    assert ended.qualification == "other_digest"
    assert conformance.REVISION_RECORD_KEY not in world.detail()


def test_the_assigned_specs_pattern_resolves_only_once_its_check_passed(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a done commit's pattern is not stored for the assigned digest, when it
    resolves links without a passed check under that digest, or when a pattern that
    breaks a rule of the template is stored."""
    src = world.assign()
    answer = _claim()
    _done(answer.claim, qualification=_qualification(), link_pattern=PATTERN)
    detail = world.detail()
    assert detail[conformance.PATTERN_KEY] == {"digest": DIGEST, "pattern": PATTERN}
    assert conformance.link_pattern_for(src, detail) is None  # no check came with it
    world.tick(conformance.RETRY_AFTER_S)
    answer = _claim()
    failed = {"outcome": "failed", "reason": "link_pattern:no_match", "fixture": "e0/a.json"}
    sent = {"link_pattern": PATTERN, "link_pattern_check": failed}
    _done(answer.claim, qualification=_qualification(), **sent)
    assert conformance.link_pattern_for(src, world.detail()) is None
    world.tick(conformance.RETRY_AFTER_S)
    answer = _claim()
    _done(
        answer.claim,
        qualification=_qualification(),
        link_pattern=PATTERN,
        link_pattern_check=PASSED,
    )
    assert conformance.link_pattern_for(src, world.detail()) == PATTERN
    world.tick(ops.INTERVAL)
    with caplog.at_level(logging.WARNING, logger=turns.log.name):
        _done(_claim().claim, link_pattern="https://notes.example.com/{id}/{id}")
    assert world.detail()[conformance.PATTERN_KEY] == {"digest": DIGEST, "pattern": ""}
    assert "rule=id" in caplog.text and "notes.example.com" not in caplog.text


def test_revision_due_reads_the_request_and_the_last_attempt() -> None:
    now = ops.START
    asked = now - timedelta(hours=1)
    detail: dict[str, Any] = conformance.revision_request(REVISION, asked.isoformat())

    def due(state: dict[str, Any], **changes: Any) -> str:
        fields: dict[str, Any] = {"now": now, "held": HELD, "features": FEATURES, **changes}
        return conformance.revision_due(state, DIGEST, **fields)

    assert due(detail) == REVISION
    assert due(detail, held=[DIGEST]) == "" and due(detail, features=[]) == ""
    assert conformance.revision_due(detail, REVISION, now=now, held=HELD, features=FEATURES) == ""
    assert due(detail, now=asked - timedelta(seconds=1)) == ""
    tried = {**detail[conformance.REVISION_KEY], "claimed_at": now.isoformat()}
    assert due({conformance.REVISION_KEY: tried}) == ""
    later = now + timedelta(seconds=conformance.RETRY_AFTER_S)
    assert due({conformance.REVISION_KEY: tried}, now=later) == REVISION
    record = {"digest": REVISION, "claimed_at": now.isoformat()}
    reported = {conformance.REVISION_KEY: tried, conformance.REVISION_RECORD_KEY: record}
    assert due(reported, now=later) == ""
    assert due({conformance.REVISION_KEY: {"digest": REVISION}}) == ""
    # A request for the assigned spec made with the revision's or since goes first; one
    # made before it, or after the claim, holds nothing back.
    for at, held_back in ((asked - timedelta(seconds=1), False), (asked, True), (now, True)):
        assigned = {**detail, QUALIFY_REQUESTED_KEY: at.isoformat()}
        assert due(assigned) == ("" if held_back else REVISION), at
    assert due({**detail, QUALIFY_REQUESTED_KEY: (now + timedelta(seconds=1)).isoformat()})
