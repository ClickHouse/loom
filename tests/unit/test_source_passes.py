"""Pass records and listing progress of document sources: the pure rules
(`server.knowledge.domain.source_passes`), the record's row and its gate
(`server.knowledge.store.source_passes`, `server.knowledge.app.source_passes.record`), and
what list, inspect and the catalogue are shown of them (`source_passes.coverage`)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import source_passes as app
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import source_passes as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names

ORG, NS = "acme", "team"
T0, T1, T2 = "2026-03-01T10:00:00+00:00", "2026-03-01T11:00:00+00:00", "2026-03-01T12:00:00+00:00"


def _source(name: str = "docs", **fields: Any) -> KnowledgeSource:
    return KnowledgeSource(ORG, NS, name, fields.pop("kind", "gdrive"), f"sid-{name}", **fields)


def _record(**fields: Any) -> passes.PassRecord:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_id": "sid-docs",
        "home_namespace": NS,
        "source_name": "docs",
        "pass_id": "p1",
        "actor": "worker:knowledge-source-sync",
        "engine": "native",
        "trigger": "schedule",
        "full": True,
        "complete": True,
        "status": "ok",
        "started_at": datetime(2026, 3, 1, 10, tzinfo=UTC),
        "ended_at": datetime(2026, 3, 1, 11, tzinfo=UTC),
        "listed": 9,
        "written": 4,
        "unchanged": 5,
        "total_estimate": 12,
    }
    return passes.PassRecord(**{**base, **fields})


def test_the_engine_names_how_a_source_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a crawl, an assigned reader or a native kind is named another engine."""
    assert passes.engine_of(_source()) == "native"
    assert passes.engine_of(_source(credential_mode="crawl")) == "crawl"
    monkeypatch.setattr(passes, "is_assigned", lambda src: True)
    for reader, engine in (("table", "table"), ("push", "push"), ("mcp_mapped", "mapped")):
        config = type("Config", (), {"reader": reader})()
        monkeypatch.setattr(passes, "decode_assigned_source", lambda src, c=config: (c, ()))
        assert passes.engine_of(_source()) == engine
    config = type("Config", (), {"reader": "pages"})()
    monkeypatch.setattr(passes, "decode_assigned_source", lambda src: (config, ()))
    assert passes.engine_of(_source()) == "worker"


def test_a_pass_status_says_how_it_ended() -> None:
    """Fails when a pass short of its listing's end reads ok, or a blocked one failed."""
    assert passes.status_of_native("ok", True) == "ok"
    assert passes.status_of_native("ok", False) == "partial"
    assert passes.status_of_native("blocked", False) == "held"
    assert passes.status_of_native("rate_limited", False) == "failed"
    assert passes.status_of_worker("timeout", "complete", 0) == "failed"
    assert passes.status_of_worker("", "complete", 3) == "held"
    assert passes.status_of_worker("", "partial", 0) == "partial"
    assert passes.status_of_worker("", "complete", 0) == "ok"


def test_a_worker_turns_counts_name_documents() -> None:
    """Fails when a refusal is not counted failed or withheld, or a count the worker did
    not send reads as one."""
    counts = {"listed": 9, "uploaded": 4, "unchanged": 3, "too_large": 1, "over_cap": 2}
    counts |= {"acl_stale": 1, "pages": None, "passed": None}
    assert passes.worker_counts(counts, 2) == {
        "listed": 9,
        "written": 4,
        "unchanged": 3,
        "retired": 2,
        "failed": 1,
        "withheld": 3,
    }
    # A worker that counts no pages: its listed documents stand for the pages' documents.
    assert passes.documents_passed(counts) == 9
    assert passes.documents_passed({"listed": 9, "passed": 6}) == 6


def test_a_listing_adds_its_turns_until_it_ends_and_the_next_starts_afresh() -> None:
    """Fails when a listing loses a turn's documents, counts a turn twice, or an ended one
    goes on."""
    first = passes.advance(
        None, started=T0, now=T1, pages=2, done=40, complete=False, total_estimate=100
    )
    assert first == passes.ListingProgress(T0, "", 2, 40, 100)
    ended = passes.advance(
        first, started=T1, now=T2, pages=1, done=20, complete=True, total_estimate=None
    )
    assert ended == passes.ListingProgress(T0, T2, 3, 60, 100)
    assert passes.ListingProgress.of({passes.LISTING: ended.stored()}) == ended
    again = passes.advance(
        ended, started=T2, now=T2, pages=1, done=5, complete=False, total_estimate=None
    )
    assert again == passes.ListingProgress(T2, "", 1, 5, None)
    # A turn of a worker that counts no pages leaves the listing's pages unknown.
    unknown = passes.advance(
        first, started=T1, now=T2, pages=None, done=5, complete=False, total_estimate=None
    )
    assert (unknown.base_pages, unknown.base_done) == (None, 45)
    assert passes.ListingProgress.of({passes.LISTING: unknown.stored()}) == unknown
    after = passes.advance(
        unknown, started=T2, now=T2, pages=3, done=5, complete=False, total_estimate=None
    )
    assert after.base_pages is None
    # A native listing counts the most documents one of its turns listed, and no pages.
    native = passes.advance_native(None, started=T0, now=T1, seen=30, carried=0, complete=False)
    native = passes.advance_native(native, started=T1, now=T2, seen=25, carried=0, complete=False)
    assert (native.base_pages, native.base_done) == (None, 30)
    assert passes.ListingProgress.of({passes.LISTING: native.stored()}) == native
    ended = passes.advance_native(native, started=T1, now=T2, seen=45, carried=0, complete=True)
    assert ended.base_done == 45
    # What a turn read where the last one stopped is added; what each lists again, once.
    walked = passes.advance_native(native, started=T1, now=T2, seen=25, carried=20, complete=False)
    assert (walked.base_pages, walked.base_done, walked.started_at) == (None, 50, T0)
    walked = passes.advance_native(walked, started=T2, now=T2, seen=40, carried=5, complete=False)
    assert (walked.base_done, walked.relisted) == (60, 35)
    # The next listing counts again what each of its turns lists again.
    again = passes.advance_native(ended, started=T2, now=T2, seen=12, carried=2, complete=False)
    assert (again.started_at, again.base_done, again.relisted) == (T2, 12, 10)


def test_a_native_turn_carries_only_what_it_read_where_the_last_one_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a chat turn's recent days, which every turn lists again, are carried, or
    a worker source whose copy the sync keeps is taken to list from its stamp; or a turn
    ends a listing with an item of its kind not read whole."""
    assert passes.documents_carried(_source(kind="slack"), seen=40, walked=15) == 15
    assert passes.documents_carried(_source(kind="notion"), seen=40, walked=0) == 0
    monkeypatch.setattr(passes, "worker_copied", lambda src: True)
    assert passes.documents_carried(_source(), seen=40, walked=0) == 40
    assert passes.listing_ended(True, passes.KindProgress())
    assert passes.listing_ended(True, passes.KindProgress(2, 2))
    assert not passes.listing_ended(True, passes.KindProgress(1, 2))
    assert not passes.listing_ended(False, passes.KindProgress(2, 2))


def test_a_worker_turn_is_folded_in_once() -> None:
    """Fails when a running turn is not shown, a lapsed one is folded twice, or an ended
    one is taken for running."""
    detail: dict[str, Any] = {
        "turn": "7.abc",
        "turn_done": False,
        passes.TURN_STARTED: T0,
        passes.TURN_ESTIMATE: 50,
        "counts": {"listed": 12, "pages": 2, "passed": 10},
    }
    running = passes.running_turn(detail)
    assert running == passes.TurnCounts("7.abc", T0, 2, 10, 50)
    folded = passes.lapsed(detail, now=T1)
    assert folded is not None
    assert folded[1] == passes.ListingProgress(T0, "", 2, 10, 50, "7.abc")
    detail[passes.LISTING] = folded[1].stored()
    assert passes.running_turn(detail) is None and passes.lapsed(detail, now=T2) is None
    # A turn that ended before a build kept a listing is not shown as running.
    assert passes.running_turn({"turn": "6.def", "turn_done": True, "counts": {}}) is None
    # A worker that counts no pages: its turn's pages are unknown, its documents listed.
    older = {"turn": "8.ghi", "turn_done": False, "counts": {"listed": 4, "pages": None}}
    assert passes.running_turn(older) == passes.TurnCounts("8.ghi", "", None, 4, None)


def test_a_kind_counts_the_items_its_listing_read_whole() -> None:
    """Fails when a stopped, archived or unfollowed channel, which no walk reads, counts, a
    channel whose walk is open counts done, or an item listed by no turn counts done."""
    chat = _source(kind="slack")
    detail = {
        "slack_channels": {
            "C1": {"walked_at": T0, "status": "ok"},
            "C2": {"status": "ok"},
            "C3": {"walked_at": T0, "status": "not_in_channel"},
            "C4": {"walked_at": T0, "follow": "waiting"},
            "C5": {"walked_at": T0, "status": "ok", "before": "1767225600.000000"},
            "C6": {"status": "archived"},
        }
    }
    assert passes.kind_progress(chat, detail) == passes.KindProgress(1, 3)
    pages = _source(
        kind="notion", items=[{"type": "page", "id": "p1"}, {"type": "database", "id": "d1"}]
    )
    listed = {passes.LISTED_ITEMS: ["page:p1", "page:gone"]}
    assert passes.kind_progress(pages, listed) == passes.KindProgress(1, 2)
    assert passes.kind_progress(_source(), {}) == passes.KindProgress()


def test_a_chat_listing_counts_the_channels_whose_walks_date_its_full_listing() -> None:
    """Fails when the channels a Slack listing counts as its items differ from those whose
    finished walks date its full listing (`full_listed_at`): a channel the follow item
    reads, which a turn whose resolution failed does not walk, or one no walk reads."""
    from types import SimpleNamespace

    from server.knowledge.app import source_sync_slack
    from server.knowledge.domain import slack

    stored = {
        "C1": {"walked_at": T1, "status": "ok"},
        "C2": {"walked_at": T0, "follow": "reading"},
        "C3": {"walked_at": "2026-01-01T00:00:00+00:00", "status": "not_in_channel"},
        "C4": {"walked_at": "2026-01-01T00:00:00+00:00", "follow": "follow_capped"},
        "C5": {"walked_at": "2026-01-01T00:00:00+00:00", "status": "archived"},
    }
    # A turn whose follow resolution failed reads its channel items alone.
    turn = SimpleNamespace(
        entries={c: slack.channel_entry(e) for c, e in stored.items()},
        items={"C1": {"type": "channel", "id": "C1"}},
    )
    assert source_sync_slack._changes_reflected(turn) == T0  # type: ignore[arg-type]
    chat = _source(kind="slack")
    assert passes.kind_progress(chat, {"slack_channels": stored}) == passes.KindProgress(2, 2)


def test_a_reader_not_shown_a_sources_counts_sees_only_what_it_may_read() -> None:
    """Fails when a mirrored source's listing reaches anyone but a platform admin, or a
    listing whose pages no turn counted shows a number of them."""
    listing = passes.ListingProgress(T0, "", 3, 60, 100)
    running = passes.TurnCounts("7.abc", T1, 1, 10, None)
    shown = passes.progress_view(
        engine="worker",
        listing=listing,
        running=running,
        kind=passes.KindProgress(),
        rate=12,
        shown=True,
        admitted_documents=None,
        now=T2,
    )
    assert (shown.pages_listed, shown.documents_done, shown.documents_total_estimate) == (
        4,
        70,
        100,
    )
    assert (shown.rate_per_hour, shown.listing_started_at, shown.listing_ended_at) == (12, T0, "")
    # The server's own sync counts no pages, whatever the engine: a worker registration
    # whose copy it keeps shows none.
    synced = passes.progress_view(
        engine="worker",
        listing=passes.advance_native(None, started=T0, now=T1, seen=30, carried=0, complete=False),
        running=None,
        kind=passes.KindProgress(),
        rate=None,
        shown=True,
        admitted_documents=None,
        now=T2,
    )
    assert (synced.pages_listed, synced.documents_done) == (None, 30)
    hidden = passes.progress_view(
        engine="native",
        listing=listing,
        running=None,
        kind=passes.KindProgress(1, 2),
        rate=12,
        shown=False,
        admitted_documents=7,
        now=T2,
    )
    assert hidden == passes.ProgressView("native", scope="admitted", documents_done=7)


def test_a_mirrored_sources_counts_stay_in_its_mirror() -> None:
    """Fails when the home namespace's record of a mirrored source carries a count."""
    record = _record()
    assert passes.copy_records(record, mirrored=False, mirror="") == [record]
    home, mirror = passes.copy_records(record, mirrored=True, mirror="mirror-1")
    assert (home.namespace, home.listed, home.written, home.total_estimate) == (NS, 0, 0, None)
    assert (home.status, home.ended_at) == (record.status, record.ended_at)
    assert (mirror.namespace, mirror.listed, mirror.home_namespace) == ("mirror-1", 9, NS)
    # A turn that did not learn its mirror leaves the home's record alone.
    assert passes.copy_records(record, mirrored=True, mirror="") == [home]


# The columns no pass fills yet, each kept at its default.
_UNFILLED = {"fields_seen", "hint_first", "poll_first"}


def test_the_row_fills_every_column() -> None:
    """Fails when the row builder and the table's columns drift apart."""
    columns = set(column_names("knowledge_source_passes"))
    assert _UNFILLED <= columns
    assert set(store.pass_row(_record())) == columns - _UNFILLED


def test_records_wait_for_the_fleet_and_never_fail_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a record is written before every replica runs the migration, or a
    failed insert raises into the turn."""
    ch = RecordingCH()
    ch.install(monkeypatch)
    counted: list[tuple[str, int]] = []
    monkeypatch.setattr(
        app.metrics, "record_source_pass_records", lambda r, n: counted.append((r, n))
    )
    fleet = {"ready": False}

    async def fleet_at(migration: int) -> bool:
        assert migration == store.PASSES_MIGRATION
        return fleet["ready"]

    monkeypatch.setattr(app.machines, "fleet_at_cached", fleet_at)
    asyncio.run(app.record([_record()]))
    assert ch.inserted("knowledge_source_passes") == [] and counted == [("waiting", 1)]
    fleet["ready"] = True
    asyncio.run(app.record([_record()]))
    [row] = ch.inserted("knowledge_source_passes")
    assert (row["pass_id"], row["agent"], row["user_id"], row["session_id"]) == (
        "p1",
        "-",
        "-",
        "-",
    )

    async def refuse(*_: Any, **__: Any) -> None:
        raise OSError("insert refused")

    monkeypatch.setattr(app.store, "insert", refuse)
    asyncio.run(app.record([_record()]))
    assert counted[-1] == ("failed", 1)


def _coverage_ch(
    monkeypatch: pytest.MonkeyPatch,
    good: list[dict[str, Any]],
    rates: list[dict[str, Any]] | None = None,
) -> RecordingCH:
    ch = RecordingCH().on("max(ended_at) AS last_ended_at", good).on("sum(written)", rates or [])
    ch.install(monkeypatch)

    async def ready(migration: int) -> bool:
        return True

    monkeypatch.setattr(app.machines, "fleet_at_cached", ready)
    return ch


def _good_row(source_id: str, namespace: str = NS) -> dict[str, Any]:
    return {
        "source_id": source_id,
        "namespace": namespace,
        "engine": "native",
        "last_ended_at": datetime(2026, 3, 1, 11),
        "pass_id": "p1",
        "started_at": datetime(2026, 3, 1, 10),
        "trigger": "request",
        "full": True,
        "listed": 9,
        "written": 4,
        "unchanged": 5,
        "retired": 0,
        "failed": 0,
        "withheld": 0,
    }


def test_list_shows_a_served_sources_progress_and_its_last_good_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source every reader sees loses its listing or its pass's counts, or a
    mirrored one shows a reader its counts."""
    _coverage_ch(monkeypatch, [_good_row("sid-docs"), _good_row("sid-private")])
    served, mirrored = _source(), _source("private", access=MIRRORED_ACCESS)
    listing = passes.ListingProgress(T0, T1, None, 9, None).stored()
    covered = asyncio.run(
        app.coverage(
            ORG,
            NS,
            [served, mirrored],
            {"docs": {passes.LISTING: listing}, "private": {}},
            platform_admin=False,
            op="knowledge.source.list",
            sync_block_shown={"docs", "private"},
        )
    )
    docs = covered["docs"]
    assert (docs.progress.scope, docs.progress.documents_done, docs.progress.listing_ended_at) == (
        "all",
        9,
        T1,
    )
    [last] = docs.last_good_pass
    assert (last.trigger, last.written, last.ended_at) == (
        "request",
        4,
        "2026-03-01T11:00:00+00:00",
    )
    private = covered["private"]
    assert private.progress.scope == "admitted"
    assert private.progress.documents_done is None
    [shown] = private.last_good_pass
    assert (shown.listed, shown.written, shown.ended_at) == (0, 0, last.ended_at)


def test_a_last_good_pass_goes_only_to_a_caller_shown_the_sources_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source whose sync block the caller is not shown answers a last good
    pass, its records are read at all, the read reaches back past its window, or the rate
    of a source whose counts the caller is not shown is read."""
    ch = _coverage_ch(monkeypatch, [_good_row("sid-docs")])
    connected = _source("private", credential_mode="connected", owner_subject="pat")
    covered = asyncio.run(
        app.coverage(
            ORG,
            NS,
            [_source(), connected],
            {},
            platform_admin=False,
            op="knowledge.source.list",
            sync_block_shown={"docs"},
        )
    )
    assert [p.pass_id for p in covered["docs"].last_good_pass] == ["p1"]
    assert covered["private"].last_good_pass == []
    [read] = ch.statements("last_ended_at")
    assert read.params["ids"] == ["sid-docs"] and "ended_at >= {since:" in read.sql
    assert read.params["since"] >= app.utc_now() - app.GOOD_WINDOW - timedelta(minutes=1)
    [rate] = ch.statements("sum(written)")
    assert rate.params["ids"] == ["sid-docs"]
    # Nobody shown a sync or the counts: no record is read.
    ch.calls.clear()
    asyncio.run(
        app.coverage(
            ORG,
            NS,
            [connected],
            {},
            platform_admin=False,
            op="knowledge.source.list",
            sync_block_shown=(),
        )
    )
    assert ch.statements("last_ended_at") == ch.statements("sum(written)") == []


def test_a_platform_admin_reads_a_mirrored_sources_progress_from_its_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a platform admin is shown a source whose copies live in the mirror with
    its home namespace's listing, its home record's zero counts as its last good pass, or
    a rate read under any namespace but the mirror's."""
    from server.knowledge.app import mirrors

    home_row = _good_row("sid-private") | {"listed": 0, "written": 0, "unchanged": 0}
    rates = [
        {"source_id": "sid-private", "namespace": "mirror-1", "written": 30},
        {"source_id": "sid-private", "namespace": NS, "written": 0},
    ]
    ch = _coverage_ch(monkeypatch, [home_row, _good_row("sid-private", "mirror-1")], rates)
    read: list[tuple[str, str, dict[str, str]]] = []

    async def live_mirror(org: str, namespace: str) -> str:
        return "mirror-1"

    async def read_states(org: str, namespace: str, names: dict[str, str]) -> dict[str, Any]:
        read.append((org, namespace, names))
        listing = passes.ListingProgress(T0, "", None, 40, None)
        return {"sid-private": {"detail": json.dumps({passes.LISTING: listing.stored()})}}

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(app.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(app.source_store, "read_states", read_states)
    mirrored = _source("private", access=MIRRORED_ACCESS)
    # The home namespace's row holds no listing of the mirror's copies.
    home = {passes.LISTING: passes.ListingProgress(T0, T1, None, 5, None).stored()}
    covered = asyncio.run(
        app.coverage(
            ORG,
            NS,
            [mirrored],
            {"private": home},
            platform_admin=True,
            op="knowledge.source.list",
            sync_block_shown={"private"},
        )
    )
    assert read == [(ORG, "mirror-1", {"sid-private": "sid-private"})]
    progress = covered["private"].progress
    assert (progress.scope, progress.documents_done, progress.listing_ended_at) == ("all", 40, "")
    assert progress.rate_per_hour == 30
    [good] = covered["private"].last_good_pass
    assert (good.listed, good.written, good.unchanged) == (9, 4, 5)
    [rows] = ch.statements("last_ended_at")
    assert rows.params["nss"] == sorted([NS, "mirror-1"])


def test_coverage_takes_the_mirror_the_request_read_and_never_shows_it_below_platform_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when coverage reads the mirror again beside the read the request made for the
    unread record (`mirror_side`), or shows a caller below platform admin a mirror's
    listing it was handed."""
    from server.knowledge.app import mirrors

    _coverage_ch(monkeypatch, [], [])

    async def live_mirror(org: str, namespace: str) -> str:
        raise AssertionError("the mirror is read once, by the request")

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    mirrored = _source("private", access=MIRRORED_ACCESS)
    listing = passes.ListingProgress(T0, "", None, 40, None)
    side = app.MirrorSide("mirror-1", {"sid-private": {passes.LISTING: listing.stored()}})

    def covered(platform_admin: bool) -> Any:
        found = asyncio.run(
            app.coverage(
                ORG,
                NS,
                [mirrored],
                {"private": {}},
                platform_admin=platform_admin,
                op="knowledge.source.list",
                sync_block_shown=(),
                side=side,
            )
        )
        return found["private"].progress

    assert covered(True).documents_done == 40
    assert covered(False).documents_done is None


def test_a_mirrored_turn_keeps_its_counts_and_listing_in_the_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's namespace row or home record carries what the
    mirror's copies counted, loses when its full listings completed, or records a pass
    complete and ok whose listing goes on."""
    from server.knowledge.app import source_sync

    writes: dict[str, dict[str, Any]] = {}

    async def write_state(org: str, namespace: str, name: str, **kw: Any) -> None:
        writes[namespace] = kw["detail"]

    monkeypatch.setattr(source_sync.store, "write_state", write_state)
    src = _source(access=MIRRORED_ACCESS)
    turn = source_sync.TurnResult(documents_seen=5, changed=3, full=True, mirror="mirror-1")
    turn.started_at = T0
    mirror_row = {"detail": json.dumps({"first_full_at": T0})}
    home, mirror = asyncio.run(source_sync._write_mirrored_state(src, {}, turn, {}, mirror_row))
    shown, kept = writes[NS], writes["mirror-1"]
    assert passes.LISTING in kept and passes.LISTING not in shown
    assert "documents_seen" not in shown and kept["documents_seen"] == 5
    assert (shown["last_full_at"], shown["first_full_at"]) == (kept["last_full_at"], T0)
    assert kept["last_full_at"] == kept["full_listed_at"]
    assert (home.namespace, home.written, mirror.namespace, mirror.written) == (
        NS,
        0,
        "mirror-1",
        3,
    )
    assert home.pass_id == mirror.pass_id == turn.pass_id
    assert (home.complete, home.status, mirror.complete, mirror.status) == (True, "ok") * 2
    # A chat turn that ends complete with a channel's walk open ends no listing.
    chat = _source(kind="slack", access=MIRRORED_ACCESS)
    walking = {"C1": {"walked_at": "", "status": "ok", "before": "1767225600.000000"}}
    turn = source_sync.TurnResult(documents_seen=5, mirror="mirror-1")
    turn.kind_state["slack_channels"] = walking
    records = asyncio.run(source_sync._write_mirrored_state(chat, {}, turn, {}, {}))
    assert [(r.complete, r.status) for r in records] == [(False, "partial")] * 2
    assert writes["mirror-1"][passes.LISTING]["ended_at"] == ""


def test_a_native_turn_that_listed_nothing_and_failed_leaves_the_listing() -> None:
    """Fails when a failed or blocked turn that listed nothing starts a listing in place
    of one that ended, or when a turn that listed documents is left out."""
    from server.knowledge.app import source_sync

    src = _source()
    ended = passes.ListingProgress(T0, T1, None, 9, None).stored()
    for status in ("credential_invalid", "blocked"):
        turn = source_sync.TurnResult()
        turn.fail(status, "the source connection is unavailable")
        detail: dict[str, Any] = {passes.LISTING: ended}
        assert not source_sync._advance_listing(src, detail, turn, T2)
        assert detail[passes.LISTING] == ended, status
    # One that failed after listing some documents starts the next listing with them.
    turn = source_sync.TurnResult(documents_seen=4)
    turn.fail("failed", "a project could not be read")
    detail = {passes.LISTING: ended}
    assert not source_sync._advance_listing(src, detail, turn, T2)
    assert passes.ListingProgress.of(detail) == passes.ListingProgress(
        T2, "", None, 4, None, relisted=4
    )


def test_a_chat_listing_goes_on_while_a_channel_walk_is_open() -> None:
    """Fails when a chat turn that ends complete with a channel's walk still open ends its
    listing or records its pass complete and ok, the recent days every turn lists again
    are added more than once, what a walk read is not added, or the listing does not end
    once every walk reached its floor."""
    from server.knowledge.app import source_sync

    src = _source(kind="slack")
    done = {"walked_at": T0, "status": "ok", "walk_documents": "20"}
    walking = {"walked_at": "", "status": "ok", "before": "1767225600.000000"}
    detail: dict[str, Any] = {}
    # Each turn lists the same 30 recent documents again and walks C2 further down.
    for started, walked, counted in ((T0, 10, "10"), (T1, 15, "25")):
        detail["slack_channels"] = {"C1": done, "C2": {**walking, "walk_documents": counted}}
        turn = source_sync.TurnResult(documents_seen=30 + walked, documents_walked=walked)
        turn.started_at = started
        assert turn.complete
        assert not source_sync._advance_listing(src, detail, turn, T2)
        record = source_sync._pass_record(src, {}, turn, T2, ended=False)
        assert (record.complete, record.status, record.listed) == (False, "partial", 30 + walked)
    assert passes.ListingProgress.of(detail) == passes.ListingProgress(
        T0, "", None, 20 + 25 + 30, None, relisted=30
    )
    finished = {"walked_at": T2, "status": "ok", "walk_documents": "30"}
    detail["slack_channels"] = {"C1": done, "C2": finished}
    last = source_sync.TurnResult(documents_seen=37, documents_walked=5)
    assert source_sync._advance_listing(src, detail, last, T2)
    assert passes.ListingProgress.of(detail) == passes.ListingProgress(
        T0, T2, None, 20 + 30 + 32, None, relisted=32
    )
    record = source_sync._pass_record(src, {}, last, T2, ended=True)
    assert (record.complete, record.status) == (True, "ok")


def test_a_chat_walk_that_starts_again_inside_a_listing_counts_its_channel_once() -> None:
    """Fails when a channel walk that starts again while the listing is open, on a full
    request or once its walk is due again, adds the channel's history to the listing a
    second time, or the listing's documents fall while it runs."""
    from server.knowledge.app import source_sync

    src = _source(kind="slack")
    detail: dict[str, Any] = {}
    below = "1767225600.000000"

    def turn(c1: dict[str, str], c2: dict[str, str], walked: int) -> passes.ListingProgress:
        detail["slack_channels"] = {"C1": c1, "C2": c2}
        result = source_sync.TurnResult(documents_seen=30 + walked, documents_walked=walked)
        result.started_at = T0
        ended = source_sync._advance_listing(src, detail, result, T2)
        listing = passes.ListingProgress.of(detail)
        assert listing is not None and bool(listing.ended_at) == ended
        return listing

    # C1's walk reached its floor with 8 documents; C2's walked 10 and goes on.
    first = turn(
        {"walked_at": T0, "walk_documents": "8"}, {"before": below, "walk_documents": "10"}, 18
    )
    assert (first.base_done, first.relisted) == (18 + 30, 30)
    # A full request starts both walks again, each counted afresh: the listing keeps what
    # it held until the new walks pass it.
    again = turn(
        {"walked_at": T0, "before": below, "walk_documents": "3"},
        {"before": below, "walk_documents": "2"},
        5,
    )
    assert again.base_done == first.base_done
    more = turn(
        {"walked_at": T1, "walk_documents": "8"}, {"before": below, "walk_documents": "22"}, 25
    )
    assert more.base_done == 8 + 22 + 30
    # The listing ends with every channel's history counted once.
    last = turn(
        {"walked_at": T1, "walk_documents": "8"}, {"walked_at": T1, "walk_documents": "32"}, 10
    )
    assert last.ended_at and (last.base_done, last.relisted) == (8 + 32 + 30, 30)
    # The next listing holds every channel's newest walk from its first turn.
    after = turn(
        {"walked_at": T1, "walk_documents": "8"}, {"walked_at": T1, "walk_documents": "32"}, 0
    )
    assert after.ended_at and (after.base_done, after.relisted) == (8 + 32 + 30, 30)
    # Any other kind adds what its turns carried.
    assert passes.walked_documents(_source(), detail) is None
