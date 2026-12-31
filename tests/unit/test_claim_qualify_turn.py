"""A qualification turn of a mirrored source, from a worker that lists `qualify_canary`:
the claim names an access probe and records it, the turn's last commit has the leak probe
read it and retires it, a turn lost before its last commit has its probe retired at the
next claim, and a `none` answer names each mirrored source whose per-document permissions
wait for a person, but never a push source. The registry, the leases and the sync states
are in memory; the leak probe's own reads are `test_leak_probe.py`'s."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core.errors import LegalHoldError, LoomServerError
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerCommitInput,
)
from server.knowledge.app import conformance, legal_holds
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.domain import source_contract
from server.knowledge.domain.assigned_source import (
    PUSH_PROFILE_DIGEST,
    PUSH_READER,
    AssignedItem,
    copy_uri,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.source_contract import WordResult
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.settings import settings
from server.transport import arg_check
from tests.unit import test_source_worker_ops as ops
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_mirrored import MIRROR, _list, _mirrored
from tests.unit.test_source_worker_mirrored import mirror as mirror  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.test_source_worker_put_batch import _batch, _entry, _statuses
from tests.unit.test_source_worker_put_batch import lane as lane  # the fixture
from tests.unit.test_sync_now_qualify import _ask

CANARY = ["qualify_canary"]
# The real retirement, which the `probe` fixture replaces with a record of its calls.
_RETIRE_URIS = turns.retire_uris
_PERMISSIONS = source_contract.WORDS.index("document_permissions")


class _Probe:
    """The leak probe and the retirements of the commit, as recorded calls."""

    def __init__(self, outcome: WordResult) -> None:
        self.outcome = outcome
        self.probed: list[tuple[str, str, dict[str, str]]] = []
        self.retired: list[list[str]] = []


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> _Probe:
    fake = _Probe(WordResult("document_permissions", "proven", "", ""))

    async def run(src: Any, uri: str, canary: dict[str, str]) -> WordResult:
        fake.probed.append((src.name, uri, dict(canary)))
        return fake.outcome

    async def retire(turn: Any, uris: list[str]) -> int:
        if uris:  # a commit with no observation retires none
            fake.retired.append(list(uris))
        return 0

    monkeypatch.setattr(turns.leak_probe, "probe", run)
    monkeypatch.setattr(turns, "retire_uris", retire)
    return fake


def _passing(**changes: Any) -> dict[str, Any]:
    """A live report whose worker passed `listing` and `document_permissions`."""
    report = ops._qualification(**changes)
    report["results"][_PERMISSIONS] = {"word": "document_permissions", "outcome": "proven"}
    return report


def _permissions(world: ops._World) -> tuple[str, str]:
    stored = world.detail()[conformance.REPORT_KEY]["results"][_PERMISSIONS]
    return stored["outcome"], stored["reason"]


def test_a_mirrored_turn_names_an_access_probe_and_records_it(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a mirrored qualification turn of a worker that puts the access probe
    names none, names one no reader could hold, or is not recorded before the answer."""
    src = _mirrored(world)
    answer = ops._claim(features=CANARY)
    qualify = answer.source.qualify
    assert qualify is not None and qualify.reason == "first" and qualify.canary is not None
    canary = qualify.canary
    nonce = canary.document_id.removeprefix("loom-canary-")
    assert len(nonce) == 16 and int(nonce, 16) >= 0
    assert canary.member == f"canary-{nonce}@probe.invalid"
    assert canary.group == f"probe-unmapped-{nonce}"
    recorded = world.detail()[conformance.TURN_KEY]
    assert recorded == {
        "holder": turns._holder(answer.claim),
        "reason": "first",
        "canary": canary.model_dump(),
    }
    assert answer.claim not in str(recorded)  # the claim is a secret; its holder is not
    assert src.access == "mirrored"


def test_no_access_probe_for_a_worker_that_puts_none_or_a_namespace_source(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a worker that does not list `qualify_canary` is asked to put a probe, or
    a namespace source is; neither turn writes the sync state at its claim."""
    _mirrored(world)
    answer = ops._claim()
    assert answer.source.qualify is not None and answer.source.qualify.canary is None
    assert world.state_writes == 0
    world.rows.clear()
    world.assign("guide")
    answer = ops._claim(features=CANARY)
    assert answer.source.name == "guide"
    assert answer.source.qualify is not None and answer.source.qualify.canary is None
    assert world.state_writes == 0


def test_the_last_commit_probes_the_access_probe_and_retires_it(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when the probe does not read the copy the claim named, when its outcome is
    not the stored `document_permissions`, when the probe is not retired, or when the
    turn's last commit keeps more of its record than the probe's copy, which the next
    claim retires again and drops. A commit that does not end the turn probes nothing."""
    src = _mirrored(world)
    answer = ops._claim(features=CANARY)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    ops._commit(answer.claim, qualification=_passing())
    assert probe.probed == [] and probe.retired == []
    ops._done(answer.claim, 2, qualification=_passing(), canary_put=True)
    uri = copy_uri(world.rows[src.name], canary.document_id)
    assert probe.probed == [(src.name, uri, canary.model_dump())]
    assert probe.retired == [[uri]]
    assert _permissions(world) == ("proven", "")
    assert world.detail()[conformance.TURN_KEY] == {"canary": canary.model_dump()}
    world.tick(ops.INTERVAL)
    assert ops._claim().status == "claimed"
    assert probe.retired == [[uri], [uri]]
    assert conformance.TURN_KEY not in world.detail()


@pytest.mark.parametrize(
    ("put", "report", "stored"),
    [
        (False, "passing", ("failed", "leak_probe:not_put")),
        (True, "failing", ("failed", "grant_missing")),
        (True, "none", None),
        (True, "other_digest", None),
    ],
)
def test_a_probe_runs_only_on_a_put_probe_and_a_passing_report(
    world: ops._World,
    mirror: Any,
    probe: _Probe,
    put: bool,
    report: str,
    stored: tuple[str, str] | None,
) -> None:
    """Fails when a probe the worker did not store is read as proven, when a probe runs
    for a report that does not pass the word, or for one of another digest, which is not
    stored, or when the probe is left in the mirror."""
    _mirrored(world)
    answer = ops._claim(features=CANARY)
    sent: dict[str, Any] = {"canary_put": put}
    if report == "passing":
        sent["qualification"] = _passing()
    elif report == "failing":
        failing = ops._qualification()
        failing["results"][_PERMISSIONS] = {
            "word": "document_permissions",
            "outcome": "failed",
            "reason": "grant_missing",
        }
        sent["qualification"] = failing
    elif report == "other_digest":
        sent["qualification"] = _passing(spec_digest="cd" * 32)
    ops._done(answer.claim, **sent)
    assert probe.probed == []
    assert len(probe.retired) == 1
    if stored is None:
        assert conformance.REPORT_KEY not in world.detail()
    else:
        assert _permissions(world) == stored


@pytest.mark.parametrize("held", [2, 1])
def test_the_access_probe_takes_none_of_the_sources_room(
    world: ops._World,
    library: ops._Library,
    mirror: Any,
    claims: Any,
    probe: _Probe,
    held: int,
) -> None:
    """Fails when the access probe of a mirrored source at its cap is refused, so the
    probe could never prove the word, or when the probe takes the room of one of the
    turn's documents below the cap; the documents themselves stay within it."""
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200, max_documents=2)
    for n in range(1, held + 1):
        library.seed(src.source_id, f"page-{n}")
    answer = ops._claim(features=CANARY)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    listed = _list(emails=[canary.member], groups=[canary.group])
    put = ops._put(answer.claim, ops._upload(canary.document_id, access=listed))
    assert put.status == "stored"
    for n in range(held + 1, 4):
        upload = ops._upload(f"page-{n}", access=_list())
        assert ops._put(answer.claim, upload).status == ("stored" if n <= 2 else "over_cap")
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert probe.probed == [(src.name, put.source_uri, canary.model_dump())]
    assert _permissions(world) == ("proven", "")


@pytest.mark.parametrize("together", [True, False], ids=["one_batch", "probe_first"])
@pytest.mark.parametrize("held", [2, 1])
def test_a_batchs_access_probe_takes_none_of_the_sources_room(
    world: ops._World,
    lane: ops._Library,
    mirror: Any,
    claims: Any,
    probe: _Probe,
    held: int,
    together: bool,
) -> None:
    """Fails when a batch answers the access probe of a mirrored source at its cap
    `over_cap`, so the leak probe finds nothing stored, or counts the probe, sent in the
    same call or stored by an earlier one, against the room of the turn's documents: each
    entry answers as its put would."""
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200, max_documents=2)
    for n in range(1, held + 1):
        lane.seed(src.source_id, f"page-{n}")
    answer = ops._claim(features=CANARY)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    listed = _list(emails=[canary.member], groups=[canary.group])
    sent = _entry(canary.document_id, access=listed)
    pages = [_entry(f"page-{n}", access=_list()) for n in range(held + 1, 4)]
    room = ["stored" if n <= 2 else "over_cap" for n in range(held + 1, 4)]
    if together:
        assert _statuses(_batch(answer.claim, sent, *pages)) == ["stored", *room]
    else:
        assert _statuses(_batch(answer.claim, sent)) == ["stored"]
        assert _statuses(_batch(answer.claim, *pages)) == room
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    uri = copy_uri(world.rows[src.name], canary.document_id)
    assert probe.probed == [(src.name, uri, canary.model_dump())]
    assert _permissions(world) == ("proven", "")


def test_the_absence_share_is_measured_without_the_access_probe(
    world: ops._World,
    library: ops._Library,
    mirror: Any,
    claims: Any,
    probe: _Probe,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the access probe the turn put joins the copies an absence share is
    measured against: 3 absent of 29 copies is over a share of 0.1, and of 30 is not."""
    monkeypatch.setattr(settings, "knowledge_source_absent_share_max", 0.1)
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200, **ops.LISTED)
    for n in range(29):
        library.seed(src.source_id, f"page-{n}")
    answer = ops._claim(features=CANARY)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    listed = _list(emails=[canary.member], groups=[canary.group])
    assert ops._put(answer.claim, ops._upload(canary.document_id, access=listed)).status == (
        "stored"
    )
    absent = [{"document_id": f"page-{n}", "kind": "absent"} for n in range(3)]
    commit = ops._commit(
        answer.claim, 1, listing="complete", counts={"listed": 26}, observations=absent
    )
    assert (commit.absent_held, world.detail()["copies"]) == (3, 29)


def test_a_probe_failure_is_stored_and_owes_a_word_an_earlier_probe_proved(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when the leak probe's failure does not replace the worker's pass, or does not
    set `requalify` once an earlier run proved the word."""
    _mirrored(world)
    answer = ops._claim(features=CANARY)
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert _permissions(world) == ("proven", "")
    world.tick(2 * 86_400)
    probe.outcome = WordResult("document_permissions", "failed", "leak_probe:non_member", "")
    answer = ops._claim(features=CANARY)
    assert answer.source.qualify is not None and answer.source.qualify.reason == "nightly"
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert _permissions(world) == ("failed", "leak_probe:non_member")
    owed = conformance.requalify_of(world.detail(), ops.DIGEST)
    assert owed is not None and owed["words"] == ["document_permissions"]
    assert owed["reason"] == "nightly"


def test_a_widened_source_owes_no_word_a_probe_proved_while_no_probe_runs(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a source whose probe proved `document_permissions` owes the word once
    its access is widened to the namespace, where no turn names a probe, so its
    `requalify` could never clear."""
    _mirrored(world)
    answer = ops._claim(features=CANARY)
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert _permissions(world) == ("proven", "")
    world.assign()  # the same spec, read namespace-wide
    world.tick(2 * 86_400)
    nightly = ops._claim(features=CANARY)
    qualify = nightly.source.qualify
    assert qualify is not None and qualify.reason == "nightly" and qualify.canary is None
    ops._done(nightly.claim, qualification=_passing())
    assert _permissions(world) == ("failed", conformance.LEAK_PROBE_PENDING)
    assert conformance.REQUALIFY_KEY not in world.detail()


def test_a_widened_source_no_longer_owes_a_word_its_probe_failed(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a source that owes `document_permissions` after a failed probe still
    owes it once its access is widened to the namespace, where no turn names a probe,
    so its `requalify` and the alert on it would hold until the spec changes."""
    _mirrored(world)
    ops._done(ops._claim(features=CANARY).claim, qualification=_passing(), canary_put=True)
    world.tick(2 * 86_400)
    probe.outcome = WordResult("document_permissions", "failed", "leak_probe:non_member", "")
    failed = ops._claim(features=CANARY)
    ops._done(failed.claim, qualification=_passing(), canary_put=True)
    assert conformance.requalify_of(world.detail(), ops.DIGEST) is not None
    world.assign()  # the same spec, read namespace-wide
    world.tick(2 * 86_400)
    nightly = ops._claim(features=CANARY)
    assert nightly.source.qualify.canary is None  # type: ignore[union-attr]
    ops._done(nightly.claim, qualification=_passing())
    assert _permissions(world) == ("failed", conformance.LEAK_PROBE_PENDING)
    assert conformance.REQUALIFY_KEY not in world.detail()


@pytest.mark.parametrize(
    "reason", [conformance.LEAK_PROBE_PENDING, conformance.PROBE_UNREAD, "leak_probe:member"]
)
def test_a_report_naming_a_leak_probe_reason_is_refused(
    world: ops._World, mirror: Any, probe: _Probe, reason: str
) -> None:
    """Fails when a worker's report may fail `document_permissions` with a reason only
    the leak probe gives: read as no probe judging the word, it would owe nothing after
    a proof and keep the alert quiet. The same failure under the worker's own reason
    owes the word."""
    _mirrored(world)
    ops._done(ops._claim(features=CANARY).claim, qualification=_passing(), canary_put=True)
    world.tick(2 * 86_400)
    nightly = ops._claim(features=CANARY)
    own = _passing()
    own["results"][_PERMISSIONS] = {
        "word": "document_permissions",
        "outcome": "failed",
        "reason": reason,
    }
    writes = world.state_writes
    with pytest.raises(LoomServerError) as refused:
        ops._done(nightly.claim, qualification=own, canary_put=True)
    assert refused.value.status_code == 422
    assert world.state_writes == writes and _permissions(world) == ("proven", "")
    own["results"][_PERMISSIONS]["reason"] = "grant_missing"
    ops._done(nightly.claim, qualification=own, canary_put=True)
    owed = conformance.requalify_of(world.detail(), ops.DIGEST)
    assert owed is not None and owed["words"] == ["document_permissions"]


def test_a_spec_that_sends_no_report_stops_naming_a_probe_until_it_sends_one(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when every claim of a spec whose turns send no report names a probe and
    writes the sync state, when a turn after one whose probe's put may have been paced
    names none, or when the claims after a stored report of the spec still name none."""
    _mirrored(world)
    for turns_unreported in range(1, conformance.UNREPORTED_TURNS + 1):
        answer = ops._claim(features=CANARY)
        assert answer.source.qualify.canary is not None  # type: ignore[union-attr]
        ops._done(answer.claim)
        held = world.detail()[conformance.UNREPORTED_KEY]
        assert held == {"digest": ops.DIGEST, "turns": turns_unreported}
        world.tick(ops.INTERVAL)
    dropped = ops._claim(features=CANARY)  # drops the copy the last probed turn kept named
    assert dropped.source.qualify.canary is None  # type: ignore[union-attr]
    assert conformance.TURN_KEY not in world.detail()
    ops._done(dropped.claim)
    world.tick(ops.INTERVAL)
    writes = world.state_writes
    quiet = ops._claim(features=CANARY)
    qualify = quiet.source.qualify
    assert qualify is not None and qualify.reason == "first" and qualify.canary is None
    assert world.state_writes == writes
    ops._done(quiet.claim, qualification=_passing())
    assert conformance.UNREPORTED_KEY not in world.detail()
    world.tick(86_400)
    nightly = ops._claim(features=CANARY)
    assert nightly.source.qualify.canary is not None  # type: ignore[union-attr]


def test_an_admins_request_names_the_probe_again_after_turns_with_no_report(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a namespace admin's request leaves the access probe off after two
    probed turns ended with no report, as two puts in a row that were paced would, so the
    requested run holds `document_permissions` pending until a nightly run; when it
    leaves the count's key in the sync state rather than remove it; or when a spec that
    still sends no report gets a probe on more turns than the count allows."""
    _mirrored(world)
    for _ in range(conformance.UNREPORTED_TURNS):
        ops._done(ops._claim(features=CANARY).claim)
        world.tick(ops.INTERVAL)
    _ask(qualify=True)
    assert conformance.UNREPORTED_KEY not in world.detail()
    for _ in range(conformance.UNREPORTED_TURNS):
        asked = ops._claim(features=CANARY)
        qualify = asked.source.qualify
        assert qualify is not None and qualify.reason == "request" and qualify.canary is not None
        ops._done(asked.claim)
        world.tick(ops.INTERVAL)
    still = ops._claim(features=CANARY)
    qualify = still.source.qualify
    assert qualify is not None and qualify.reason == "request" and qualify.canary is None


def test_a_last_commit_sent_again_after_a_failed_write_probes_the_same_copy(
    world: ops._World, mirror: Any, probe: _Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a last commit retires the access probe before its state write lands, so
    the same commit sent again after that write failed reads no copy and fails the word
    `not_stored`."""
    src = _mirrored(world)
    answer = ops._claim(features=CANARY)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    written = world.write_state

    async def refused(*args: Any, **kwargs: Any) -> None:
        raise OSError("state write refused")

    monkeypatch.setattr(world, "write_state", refused)
    with pytest.raises(OSError):
        ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert probe.retired == []
    monkeypatch.setattr(world, "write_state", written)
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    uri = copy_uri(world.rows[src.name], canary.document_id)
    assert [probed[1] for probed in probe.probed] == [uri, uri]
    assert probe.retired == [[uri]]
    assert _permissions(world) == ("proven", "")


def test_a_probe_retirement_that_fails_leaves_the_last_commit_standing(
    world: ops._World, mirror: Any, probe: _Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the access probe's retirement, which runs once the state write landed,
    fails the commit or keeps the turn's lease, or when nothing retires the copy later:
    a `selected` source's listing runs no absence check."""
    src = _mirrored(world)
    answer = ops._claim(features=CANARY)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]

    async def unreadable(turn: Any, uris: list[str]) -> int:
        if uris:
            raise OSError("copies unreadable")
        return 0

    retire = turns.retire_uris
    monkeypatch.setattr(turns, "retire_uris", unreadable)
    done = ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert done.qualification == "stored" and _permissions(world) == ("proven", "")
    assert world.leases == {}
    # The commit's write keeps the copy named: the next claim retires it and drops it.
    monkeypatch.setattr(turns, "retire_uris", retire)
    world.tick(ops.INTERVAL)
    assert ops._claim().status == "claimed"
    assert probe.retired == [[copy_uri(world.rows[src.name], canary.document_id)]]
    assert conformance.TURN_KEY not in world.detail()


def test_a_lost_turns_probe_is_retired_at_the_next_claim(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when the access probe of a turn that ended without its last commit stays in
    the mirror, or its record is not replaced by the next claim's."""
    src = _mirrored(world)
    first = ops._claim(features=CANARY)
    stale = first.source.qualify.canary  # type: ignore[union-attr]
    world.tick(ops.BOUND + 1)  # the turn's lease ends; no last commit came
    second = ops._claim(features=CANARY)
    assert second.status == "claimed"
    assert probe.retired == [[copy_uri(world.rows[src.name], stale.document_id)]]
    recorded = world.detail()[conformance.TURN_KEY]
    assert recorded["holder"] == turns._holder(second.claim)
    assert recorded["canary"] == second.source.qualify.canary.model_dump()  # type: ignore[union-attr]
    # A turn that ends with no probe still drops a stale record.
    world.tick(ops.BOUND + 1)
    third = ops._claim()
    assert third.status == "claimed" and conformance.TURN_KEY not in world.detail()
    assert len(probe.retired) == 2


@pytest.mark.parametrize("kept", ["holds_unread", "hold_placed_since"])
def test_a_probe_the_holds_keep_back_stays_named_and_skips_only_its_source(
    world: ops._World,
    mirror: Any,
    library: ops._Library,
    probe: _Probe,
    monkeypatch: pytest.MonkeyPatch,
    kept: str,
) -> None:
    """Fails when an access probe whose retirement the holds kept back, because they could
    not be read or a hold placed since the read refused the delete, is forgotten (a claim
    that drops the record anyway leaves a copy nothing names again), or when those holds
    refuse the worker's whole claim: the source waits longest, so every later poll would
    meet it first and no other source of the worker would start a turn. The last commit
    stands with the copy named, the claim skips that source alone and names it blocked,
    and the claim after the holds let the delete through retires the copy."""
    monkeypatch.setattr(turns, "retire_uris", _RETIRE_URIS)
    src = _mirrored(world)
    mirror.live = MIRROR
    answer = ops._claim(features=CANARY)
    canary = answer.source.qualify.canary  # type: ignore[union-attr]
    uri = copy_uri(world.rows[src.name], canary.document_id)
    library.docs[uri] = library.docs.pop(library.seed(src.source_id, canary.document_id))
    held_documents = legal_holds.held_documents

    async def unread(org: str, namespace: str, uris: list[str]) -> dict[str, tuple[int, ...]]:
        raise HoldsUnreadable("the holds did not answer")

    async def refused(input: Any, **_: Any) -> None:
        raise LegalHoldError("held", namespace=MIRROR, held=[uri])

    if kept == "holds_unread":
        monkeypatch.setattr(legal_holds, "held_documents", unread)
    else:
        monkeypatch.setattr(ops.kh, "handle_knowledge_bulk_delete", refused)
    # The last commit hands the turn's lease to the upkeep of the mirror's access sets,
    # run beside the answer, which gives the lease up when it ends.
    beside: list[Any] = []

    async def upkeep(*_: Any, **__: Any) -> None:
        assert world.leases

    monkeypatch.setattr(turns.mirror_access_sets, "upkeep", upkeep)
    monkeypatch.setattr(turns, "create_deferred_task", lambda work, **_: beside.append(work))
    done = ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert done.qualification == "stored"
    [work] = beside
    asyncio.run(work)
    assert world.leases == {}
    named = {"canary": canary.model_dump()}
    assert world.detail()[conformance.TURN_KEY] == named and uri in library.docs
    # Another source of the worker, whose turn ends after the probe's.
    world.tick(1)
    world.assign("guide")
    other = ops._claim()
    assert other.source.name == "guide"
    ops._done(other.claim, name="guide")
    world.tick(ops.INTERVAL)
    lease = ops.domain.turn_lease_name(ops.ORG, ops.HOME, src.name)
    assert ops._claim().source.name == "guide"  # the probe's source, first, was skipped
    assert world.detail()[conformance.TURN_KEY] == named and uri in library.docs
    assert lease not in world.leases and library.deletes == []
    # A claim of that source alone starts no turn and says why.
    alone = ops._claim(namespace=ops.HOME, name=src.name)
    assert alone.status == "none"
    assert [(a.name, a.status, a.reason) for a in alone.attention] == [
        (src.name, "blocked", "holds_unreadable")
    ]
    assert world.detail()[conformance.TURN_KEY] == named and lease not in world.leases
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(ops.kh, "handle_knowledge_bulk_delete", library.bulk_delete)
    assert ops._claim(namespace=ops.HOME, name=src.name).status == "claimed"
    assert uri not in library.docs and library.deletes == [[uri]]
    assert conformance.TURN_KEY not in world.detail()


def test_a_none_answer_names_mirrored_sources_whose_permissions_wait(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a `none` answer leaves out a mirrored source whose permissions no probe
    proved while the calling worker puts no probe, or one a probe failed; or names one
    the calling worker can still prove."""
    _mirrored(world)
    held = ops._claim(features=CANARY)
    assert held.status == "claimed"
    unproven = ops._claim()
    assert unproven.status == "none"
    assert [(a.name, a.status) for a in unproven.attention] == [
        ("notes", turns.QUALIFICATION_REQUIRED)
    ]
    assert ops._claim(features=CANARY).attention == []
    probe.outcome = WordResult("document_permissions", "failed", "leak_probe:member", "")
    ops._done(held.claim, qualification=_passing(), canary_put=True)
    world.tick(60)
    ops._claim()  # the next turn holds the source
    failed = ops._claim(features=CANARY)
    assert [(a.name, a.status) for a in failed.attention] == [
        ("notes", turns.QUALIFICATION_REQUIRED)
    ]


def test_a_mirrored_push_source_another_turn_holds_answers_a_wait_and_no_attention(
    world: ops._World, mirror: Any
) -> None:
    """Fails when a named claim of a mirrored push source that another turn holds names
    the source as waiting for a person, or answers a wait longer than the shortest: its
    owner sends each access list and no probe reads one, so the claim says only when to
    try again, and the other turn may end at any moment, so its owner's session waits
    out a short retry and claims again within its own bound on waiting rather than give
    up for an idle interval."""
    world.assign(
        access=MIRRORED_ACCESS,
        permission_lag_bound_s=7200,
        reader=PUSH_READER,
        profile_digest=PUSH_PROFILE_DIGEST,
        selection="listed",
        items=(AssignedItem(id="*"),),
    )
    push = {
        "readers": [PUSH_READER],
        "profile_digests": [PUSH_PROFILE_DIGEST],
        "namespace": ops.HOME,
        "name": "notes",
    }
    assert ops._claim(**push).status == "claimed"
    held = ops._claim(**push)
    assert (held.status, held.attention) == ("none", [])
    assert held.retry_after_s == turns.MIN_RETRY_SECONDS


def test_a_claim_keeps_every_key_it_does_not_set_and_an_unknown_word_asks_nothing(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a claim that records its probe drops a stored report, a `requalify` or
    a key a later build adds, or when a word of `features` this build does not know is
    refused or read as `qualify_canary`."""
    _mirrored(world)
    kept = {
        conformance.REPORT_KEY: {"spec_digest": "ef" * 32, "stage": "live", "results": []},
        conformance.REQUALIFY_KEY: {"digest": "ef" * 32, "words": ["listing"]},
        "a_later_key": {"n": 1},
    }
    world.states["notes"] = {"state_value": "", "detail": json.dumps(kept)}
    answer = ops._claim(features=["qualify_canary", "later_word"])
    after = world.detail()
    assert {key: after[key] for key in kept} == kept
    assert set(after) - set(kept) == {conformance.TURN_KEY}
    assert answer.source.qualify.canary is not None  # type: ignore[union-attr]
    world.tick(ops.BOUND + 1)
    unknown = ops._claim(features=["later_word"])
    assert unknown.status == "claimed" and unknown.source.qualify.canary is None  # type: ignore[union-attr]


def test_a_failed_record_gives_the_lease_back_and_starts_no_turn(
    world: ops._World, mirror: Any, probe: _Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mirrored(world)
    written = world.write_state

    async def refused(*args: Any, **kwargs: Any) -> None:
        raise OSError("state write refused")

    monkeypatch.setattr(world, "write_state", refused)
    with pytest.raises(OSError):
        ops._claim(features=CANARY)
    assert world.leases == {}
    monkeypatch.setattr(world, "write_state", written)
    assert ops._claim(features=CANARY).status == "claimed"


def test_a_commit_of_another_claims_turn_probes_nothing(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a last commit probes, or clears, a probe another claim recorded: one an
    older build's claim left, which the next claim retires."""
    _mirrored(world)
    answer = ops._claim(features=CANARY)
    detail = world.detail()
    other = {**detail[conformance.TURN_KEY], "holder": "ws:" + "0" * 64}
    world.states["notes"]["detail"] = json.dumps({**detail, conformance.TURN_KEY: other})
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert probe.probed == [] and probe.retired == []
    assert _permissions(world) == ("failed", conformance.LEAK_PROBE_PENDING)
    assert world.detail()[conformance.TURN_KEY] == other


def test_a_record_of_this_claim_that_names_no_probe_probes_nothing(
    world: ops._World, mirror: Any, probe: _Probe
) -> None:
    """Fails when a last commit fails, so the turn can never end, on a record of its own
    claim that names no access probe, as a later build might write one."""
    _mirrored(world)
    answer = ops._claim(features=CANARY)
    detail = world.detail()
    bare = {k: v for k, v in detail[conformance.TURN_KEY].items() if k != "canary"}
    world.states["notes"]["detail"] = json.dumps({**detail, conformance.TURN_KEY: bare})
    ops._done(answer.claim, qualification=_passing(), canary_put=True)
    assert probe.probed == [] and probe.retired == []
    assert _permissions(world) == ("failed", conformance.LEAK_PROBE_PENDING)
    assert world.detail()[conformance.TURN_KEY] == bare


@pytest.mark.parametrize(
    ("model", "field"),
    [
        (KnowledgeSourceWorkerClaimInput, "features"),
        (KnowledgeSourceWorkerCommitInput, "canary_put"),
    ],
)
def test_the_new_fields_read_as_no_misspelling_to_the_build_before(model: Any, field: str) -> None:
    """Fails when a field a worker sends is a close match of one the build before
    declares: a replica of that build would refuse the call as a misspelling rather than
    name the field in `ignored_args`."""
    before = sorted(set(model.model_fields) - {field})
    assert arg_check.closest_field(field, before) is None
