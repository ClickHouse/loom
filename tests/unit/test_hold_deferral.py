"""A retirement a legal hold keeps back is recorded: a `deferred` removal record, one per
address and cause, which the release leg runs once nothing holds the document.

Row 1: a sync's retirement of what the store reports gone. Row 2: the address a written
document moved away from. Row 4: the retirement queue's copies by reason, and a worker
commit's reported ones. Row 7: the privacy purge. (Row 3, a removed source's documents,
is in tests/unit/test_source_sync_holds.py, and row 11, a revalidation pass's retirement
of a copy its upstream answered gone, in tests/unit/test_revalidation_pass.py.)
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import document_removals, legal_holds, source_retirements, source_sync
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.removals import Decided, deferral_id, deferred_ns
from server.knowledge.store import source_retirements as queue
from tests.unit.hold_deferral_fakes import NS, ORG, Deletes, Records, held_on, retirement, run
from tests.unit.hold_deferral_fakes import records as records  # the fixture
from tests.unit.hold_deferral_fakes import source as _source
from tests.unit.hold_deferral_fakes import sync as sync  # the fixture
from tests.unit.purge_worker_fakes import FakeClock, FakeHolds, FakePurge, FakeRemovals, install

HELD, FREE = "kb://eng/held.md", "kb://eng/free.md"
LOOKUP = Decided("lookup")
_WAITING_ON_HOLD = document_removals.waiting_on_hold  # before a fixture fakes it


def _listing(monkeypatch: pytest.MonkeyPatch, deletes: Deletes) -> None:
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)


def _absent(listed: dict[str, str], asked: list[str]) -> Any:
    async def gone(file_id: str) -> bool:
        asked.append(file_id)
        return True

    # The turn's read of every copy, which absence is found in.
    copies = [{"source_uri": HELD, "file_id": "f-held"}, {"source_uri": FREE, "file_id": "f-free"}]
    turn = source_sync.TurnResult(copies=copies)
    asyncio.run(source_sync.retire_absent(_source(), listed, gone, run(), turn))
    return turn


# ---- row 1: the store reports a document gone ----


def test_a_held_document_the_store_reports_gone_is_deferred_once(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    deletes = Deletes(set())
    _listing(monkeypatch, deletes)
    sync["held"] = held_on(HELD)
    asked: list[str] = []
    turn = _absent({}, asked)
    assert asked == ["f-held", "f-free"] and deletes.deleted == [FREE]
    assert (turn.removed, turn.deferred) == (1, 1)
    (call,) = records.deferrals
    assert call["cause"] == "store_retired" and call["docs"] == {HELD: (7,)}
    asked.clear()
    turn = _absent({}, asked)
    assert asked == ["f-free"] and len(records.deferrals) == 1 and turn.deferred == 0


def test_the_deferred_addresses_are_read_on_every_call(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    _listing(monkeypatch, Deletes(set()))
    _absent({"f-held": HELD, "f-free": FREE}, [])
    _absent({"f-held": HELD, "f-free": FREE}, [])
    assert records.uri_reads == 2  # an empty held set too: a release leaves records


def test_a_relisted_item_cancels_its_deferral(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    _listing(monkeypatch, Deletes(set()))
    records.add(HELD, "store_retired")
    records.add(HELD, "source_retired")  # another cause stays
    _absent({"f-held": HELD, "f-free": FREE}, [])
    assert [r.state for r in records.rows] == ["cancelled", "deferred"]
    (read,) = records.where_reads
    assert (read["cause"], read["kind"], read["source_name"]) == (
        "store_retired",
        "restorable",
        "weekly",
    )


def test_a_relisted_item_keeps_the_deferral_its_keep_out_wrote(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    """Fails when a complete listing that names a kept-out document at its own address
    cancels the deferral the keep-out wrote: the store still has the document, and that is
    no reason to keep its copy past the hold."""
    _listing(monkeypatch, Deletes(set()))
    records.add(HELD, "store_retired", mechanism="erasure")
    _absent({"f-held": HELD, "f-free": FREE}, [])
    assert [r.state for r in records.rows] == ["deferred"]


def test_a_moved_held_document_is_deferred_without_a_lookup(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    deletes = Deletes(set())
    _listing(monkeypatch, deletes)
    sync["held"] = held_on(HELD)
    asked: list[str] = []
    _absent({"f-held": "kb://eng/renamed.md", "f-free": FREE}, asked)
    assert asked == [] and deletes.deleted == []
    assert records.deferrals[0]["docs"] == {HELD: (7,)}


def test_unread_holds_defer_and_retire_nothing(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    deletes = Deletes(set())
    _listing(monkeypatch, deletes)
    sync["held"] = None
    _absent({}, [])
    assert deletes.deleted == [] and records.deferrals == []


# ---- row 2: the address a written document moved away from ----


def _moved(
    sync: dict[str, Any], deletes: Deletes, monkeypatch: pytest.MonkeyPatch, *uris: str
) -> tuple[source_sync.TurnResult, source_sync.Retired]:
    """`retire_confirmed` over `uris` (HELD by default): the turn, and what it did."""
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    turn, got = source_sync.TurnResult(), source_sync.Retired()
    asyncio.run(source_sync.retire_confirmed(_source(), uris or [HELD], run(), turn, into=got))
    return turn, got


def test_a_held_prior_address_is_deferred_not_retired(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    sync["held"] = held_on(HELD, no=9)
    deletes = Deletes(set())
    turn, _ = _moved(sync, deletes, monkeypatch)
    assert deletes.deleted == [] and turn.deferred == 1
    assert records.deferrals[0]["docs"] == {HELD: (9,)}
    assert records.deferrals[0]["cause"] == "store_retired"


def test_a_prior_address_held_through_another_source_tag_is_deferred(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    sync["held"] = HeldSet({"board": (4,)}, {})

    async def source_tags_of(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        return {u: (frozenset({"weekly", "board"}), "") for u in uris}

    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    _moved(sync, Deletes(set()), monkeypatch)
    assert records.deferrals[0]["docs"] == {HELD: (4,)}


@pytest.mark.parametrize(("fresh", "nos"), [({HELD: (11,)}, (11,)), (None, ())])
def test_a_hold_landing_before_the_retire_defers_it(
    sync: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    records: Records,
    fresh: dict[str, tuple[int, ...]] | None,
    nos: tuple[int, ...],
) -> None:
    real = legal_holds.held_documents

    async def held_documents(org: str, ns: str, uris: list[str], *, held: Any = None) -> Any:
        if held is not None:
            return await real(org, ns, uris, held=held)
        if fresh is None:
            raise HoldsUnreadable("ReadTimeout")
        return fresh

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    turn, _ = _moved(sync, Deletes({HELD}), monkeypatch)  # the backstop refuses
    assert turn.deferred == 1 and records.deferrals[0]["docs"] == {HELD: nos}


def test_a_refused_unheld_address_is_not_recorded(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    async def not_ours(src: Any, uri: str) -> bool:
        return False

    monkeypatch.setattr(source_sync, "_free", not_ours)
    turn, answer = _moved(sync, Deletes(set()), monkeypatch)
    assert records.deferrals == [] and (turn.removed, turn.deferred) == (0, 0)
    assert answer == source_sync.Retired(1)  # done with, and neither retired nor deferred


def test_held_addresses_are_deferred_in_one_write_and_the_others_retired(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    other = "kb://eng/held-too.md"
    sync["held"] = held_on(HELD, other)
    deletes = Deletes(set())
    turn, answer = _moved(sync, deletes, monkeypatch, HELD, FREE, other)
    (call,) = records.deferrals
    assert call["docs"] == {HELD: (7,), other: (7,)} and deletes.deleted == [FREE]
    assert (turn.removed, turn.deferred) == (1, 2)
    assert answer == source_sync.Retired(3, {FREE}, {HELD, other})


def test_held_addresses_past_a_page_are_deferred_a_page_at_a_time(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    monkeypatch.setattr(document_removals, "MAX_ADDRESSES", 2)
    held = [f"kb://eng/held-{i}.md" for i in range(3)]
    sync["held"] = held_on(*held)
    turn, answer = _moved(sync, Deletes(set()), monkeypatch, *held)
    assert [list(call["docs"]) for call in records.deferrals] == [held[:2], held[2:]]
    assert (turn.deferred, answer) == (3, source_sync.Retired(3, deferred=set(held)))


def test_an_address_whose_retirement_waits_on_the_hold_is_left_as_it_is(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    """Fails when a retirement confirmed again writes a second deferral, and its audit
    row, for an address whose retirement already waits on the hold, or counts it."""
    sync["held"] = held_on(HELD)
    records.add(HELD, "store_retired")
    deletes = Deletes(set())
    turn, answer = _moved(sync, deletes, monkeypatch)
    assert records.deferrals == [] and deletes.deleted == []
    assert (turn.deferred, answer) == (0, source_sync.Retired(1))
    # Only the held address is asked about, never every deferred address of the source.
    assert records.waiting_reads == [[HELD]] and records.uri_reads == 0


@pytest.mark.parametrize(("head_after_ns", "again"), [(-1, False), (0, True), (10**9, True)])
def test_an_address_written_again_since_its_deferral_is_deferred_again(
    sync: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    records: Records,
    head_after_ns: int,
    again: bool,
) -> None:
    """The head is written `head_after_ns` after the millisecond of the address's deferral.
    Fails when a deferral the address was written again since, which the hold's release
    cancels, is taken as waiting: the copy confirmed gone or moved once more stays live
    after the release."""
    records.add(HELD, "store_retired")
    deferral = replace(records.rows[-1], changed_at=datetime(2026, 6, 1, 12, tzinfo=UTC))

    async def deferred_of(org: str, ns: str, hashes: list[str], *, source_name: str) -> Any:
        assert hashes == [address_sha256(HELD)] and source_name == "weekly"
        return [deferral]

    async def head_facts(org: str, ns: str, keys: Any) -> dict[str, HeadFacts]:
        version = deferred_ns(deferral) + head_after_ns
        return {HELD: HeadFacts(version, False, None, "-", "d1", 1, {}, ())}

    monkeypatch.setattr(document_removals, "waiting_on_hold", _WAITING_ON_HOLD)
    monkeypatch.setattr(document_removals.store, "deferred_of", deferred_of)
    monkeypatch.setattr(document_removals.document_state, "head_facts", head_facts)
    sync["held"] = held_on(HELD)
    turn, answer = _moved(sync, Deletes(set()), monkeypatch)
    assert [call["docs"] for call in records.deferrals] == ([{HELD: (7,)}] if again else [])
    deferred = {HELD} if again else set()
    assert (turn.deferred, answer) == (int(again), source_sync.Retired(1, deferred=deferred))


def test_a_failed_later_page_still_counts_what_the_earlier_ones_did(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, records: Records
) -> None:
    """Fails when a store failure on a later page drops from the turn's counts, or from
    the caller's record, the addresses earlier pages already retired or deferred."""
    monkeypatch.setattr(document_removals, "MAX_ADDRESSES", 1)
    sync["held"] = held_on(HELD)
    deletes = Deletes(set())
    real = source_sync._retire_page

    async def second_page_fails(src: Any, uris: Any, **kw: Any) -> Any:
        if uris[0] != FREE:
            raise ConnectionError("store down")
        return await real(src, uris, **kw)

    monkeypatch.setattr(source_sync, "_retire_page", second_page_fails)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    turn, got = source_sync.TurnResult(), source_sync.Retired()
    uris = [HELD, FREE, "kb://eng/free-too.md"]
    with pytest.raises(ConnectionError):
        asyncio.run(source_sync.retire_confirmed(_source(), uris, run(), turn, into=got))
    assert deletes.deleted == [FREE] and (turn.removed, turn.deferred) == (1, 1)
    assert (got.retired, got.deferred) == ({FREE}, {HELD})


# ---- row 4: the retirement queue, and a worker commit's reports ----


@pytest.fixture
def copies(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"held": {"kb://eng/b.md": (7,)}, "sent": []}

    async def held_documents(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, ...]]:
        return {u: n for u, n in state["held"].items() if u in uris}

    async def bulk_delete(input: Any, *, review_route: str = "") -> None:
        state["sent"].append(list(input.source_uris))

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(source_retirements.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(source_retirements.audit, "emit", nothing)
    return state


@pytest.mark.parametrize(
    ("reason", "cause", "change_id", "mechanism"),
    [
        (queue.REMOVED, "source_retired", "retirement_queue", "source_removed"),
        (queue.EXPIRED, "copy_expired", "retirement_queue", "revocation"),
        (queue.REVOKED, "copy_expired", "retirement_queue", "revocation"),
        (queue.REPORTED, "store_retired", "", "feed"),
    ],
)
def test_a_held_copy_is_deferred_by_its_reason(
    copies: dict[str, Any],
    records: Records,
    reason: str,
    cause: str,
    change_id: str,
    mechanism: str,
) -> None:
    item = retirement(reason)
    decided = source_retirements.decided_of(item, None)
    memo = source_retirements.Deferrals.of(item, decided)
    uris = ["kb://eng/a.md", "kb://eng/b.md"]
    # Settled: one copy retired, the held one deferred.
    assert asyncio.run(source_retirements.retire_listed(item, uris, decided=decided, records=memo))
    assert copies["sent"] == [["kb://eng/a.md"]]
    (call,) = records.deferrals
    assert (call["cause"], call["change_id"], call["docs"], call["decided"]) == (
        cause,
        change_id,
        {"kb://eng/b.md": (7,)},
        Decided(mechanism),  # type: ignore[arg-type]
    )


def test_a_page_every_copy_of_which_is_held_is_settled(
    copies: dict[str, Any], records: Records
) -> None:
    """Fails when a page whose every copy a hold keeps, each with its deferral, answers
    unsettled: a worker commit that reports a held copy would then be refused until the
    hold's release."""
    item = retirement(queue.REPORTED)
    decided = source_retirements.decided_of(item, None)
    memo = source_retirements.Deferrals.of(item, decided)
    page = ["kb://eng/b.md"]
    assert asyncio.run(source_retirements.retire_listed(item, page, decided=decided, records=memo))
    assert copies["sent"] == []
    (call,) = records.deferrals
    assert (call["docs"], call["cause"], call["change_id"]) == (
        {"kb://eng/b.md": (7,)},
        "store_retired",
        "",
    )


def test_unread_holds_keep_every_listed_copy_and_say_so(
    copies: dict[str, Any], records: Records, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page whose holds cannot be read deletes a copy, writes a deferral or
    answers settled: a reported copy has no queue entry, so its caller must refuse."""

    async def unread(*_: Any) -> dict[str, tuple[int, ...]]:
        raise HoldsUnreadable("the holds did not answer")

    monkeypatch.setattr(legal_holds, "held_documents", unread)
    item = retirement(queue.REPORTED)
    decided = source_retirements.decided_of(item, None)
    memo = source_retirements.Deferrals.of(item, decided)
    uris = ["kb://eng/a.md", "kb://eng/b.md"]
    settled = asyncio.run(
        source_retirements.retire_listed(item, uris, decided=decided, records=memo)
    )
    assert not settled and copies["sent"] == [] and records.deferrals == []


def test_an_excluded_copy_writes_no_record() -> None:
    from server.knowledge.store.source_retirements import EXCLUDED

    item = retirement(EXCLUDED)
    decided = source_retirements.decided_of(item, None)
    assert decided == Decided("privacy_exclusion")
    assert source_retirements.Deferrals.of(item, decided) is None


def test_two_passes_over_one_held_copy_write_one_record(
    copies: dict[str, Any], records: Records
) -> None:
    item = retirement(queue.REMOVED)
    decided = source_retirements.decided_of(item, None)
    for _ in range(2):
        memo = source_retirements.Deferrals.of(item, decided)
        for page in (["kb://eng/a.md", "kb://eng/b.md"], ["kb://eng/c.md"]):
            asyncio.run(source_retirements.retire_listed(item, page, decided=decided, records=memo))
    assert len(records.deferrals) == 1
    assert len(records.where_reads) == 2  # one read per item per pass, whatever its pages


def test_one_record_per_address_and_cause(records: Records) -> None:
    async def go() -> None:
        for cause in ("store_retired", "store_retired", "source_retired"):
            await document_removals.defer_restorable(
                ORG,
                NS,
                {HELD: (7,)},
                cause=cause,
                source_name="weekly",
                pass_id="p",
                actor="a",
                decided=LOOKUP,
            )
        await document_removals.defer_restorable(
            ORG,
            NS,
            {FREE: (7,)},
            cause="store_retired",
            source_name="weekly",
            pass_id="p",
            actor="a",
            decided=LOOKUP,
        )

    asyncio.run(go())
    keys = sorted((r.source_uri, r.removal_id) for r in records.rows)
    assert keys == [
        (FREE, deferral_id("store_retired")),
        (HELD, deferral_id("source_retired")),
        (HELD, "hold:store_retired"),
    ]


# ---- row 7: the privacy purge ----


def _purge_world(
    monkeypatch: pytest.MonkeyPatch, holds: FakeHolds
) -> tuple[FakeRemovals, FakePurge, Any]:
    clock = FakeClock()
    removals = FakeRemovals(clock)
    purge = FakePurge(clock)
    removals.add_removed("o", "n", ["u1", "u2"], clock.now())
    driver = install(monkeypatch, removals=removals, purge=purge, clock=clock, holds=holds)
    return removals, purge, driver


def test_the_purge_defers_a_record_a_hold_covers_by_any_head_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holds = FakeHolds(
        holds={("o", "n"): HeldSet({"B": (9,)}, {})}, tags={"u1": ["source:A", "source:B"]}
    )
    removals, purge, driver = _purge_world(monkeypatch, holds)
    ran = asyncio.run(driver())
    assert [c["uris"] for c in purge.calls] == [["u2"]]
    assert ("deferred", ["u1"]) in removals.states
    assert ran.public["deferred"] == 1 and ran.public["purged"] == 1
    (deferred,) = [kw for rows, kw in driver.audits if kw["event_type"].endswith("deferred")]
    assert deferred["actor"] == "worker:knowledge-document-purge"


def test_a_batch_that_raises_counts_what_a_hold_deferred_first_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holds = FakeHolds(holds={("o", "n"): HeldSet({"B": (9,)}, {})}, tags={"u1": ["source:B"]})
    removals, purge, driver = _purge_world(monkeypatch, holds)
    purge.failing = {"o"}
    ran = asyncio.run(driver())
    assert ("deferred", ["u1"]) in removals.states
    assert ran.outcome["deferred"] == 1 and ran.outcome["left"] == 1
    assert ran.failures == ["document purge batch"]


@pytest.mark.parametrize("failing", ["the second hold's write", "the audit row"])
def test_a_batch_that_raises_while_it_defers_counts_the_records_it_wrote_deferred(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Each hold's records are counted deferred once written, before the next hold's and
    the audit row, so a batch that raises between them counts them deferred, not left."""
    holds = FakeHolds(
        holds={("o", "n"): HeldSet({"A": (8,), "B": (9,)}, {})},
        tags={"u1": ["source:A"], "u2": ["source:B"]},
    )
    removals, purge, driver = _purge_world(monkeypatch, holds)

    async def set_state(org: str, ns: str, records: Any, state: str, **kw: Any) -> Any:
        if records[0].source_uri == "u2":
            raise RuntimeError("the write did not answer")
        return await removals.set_state(org, ns, records, state, **kw)

    async def audit_removed(rows: Any, **kw: Any) -> None:
        raise RuntimeError("the audit write did not answer")

    if failing == "the audit row":
        monkeypatch.setattr(document_removals.removal_audit, "audit_removed", audit_removed)
    else:
        monkeypatch.setattr(document_removals, "set_state", set_state)
    ran = asyncio.run(driver())
    written = 2 if failing == "the audit row" else 1
    assert ("deferred", ["u1"]) in removals.states and purge.calls == []
    assert ran.outcome["deferred"] == written and ran.outcome["left"] == 2 - written
    assert ran.failures == ["document purge batch"]


def test_unread_holds_purge_nothing_in_the_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    holds = FakeHolds(unreadable={("o", "n")})
    removals, purge, driver = _purge_world(monkeypatch, holds)
    ran = asyncio.run(driver())
    assert purge.calls == [] and ran.public["deferred"] == 2
    assert all(r.state == "removed" for _, _, r in removals.records)
    # The batch says why it counts them deferred: the revocation leg counts none of them.
    group = [r for _, _, r in removals.records]
    batch = asyncio.run(document_removals.purge_batch("o", "n", group, "p_again"))
    assert (batch.holds_unread, batch.deferred, batch.group) == (True, 2, [])
