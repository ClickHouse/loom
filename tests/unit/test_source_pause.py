"""A native source's pause: a namespace admin sets `paused` alone with
`knowledge.source.update`, stored as `paused: true` in the row's options once every live
process honours it, journalled as `sync_paused`. While it holds, the sync pass and the
request worker start no turn of the source, `sync_now` is refused, a delivery's request
waits in the sync state with no marker, and the probes, the store check, the turn
backfill and the push renewal leave the source alone; list and inspect answer it paused
and its health reads `paused`. A mirrored source's copies are withheld once its last
listing passes the permission bound, which its pause's answer says. A resume goes on from
the stored cursor and marks the request that waited. The registry, the sync state, the
markers, the mirror, the clock and the upstreams are fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import machines
from server.core import governance_journal
from server.core.errors import LoomServerError
from server.core.governance_journal import Change
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import (
    scheduled_probes,
    source_push,
    source_sync,
    store_check,
    turn_backfill,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import coverage_state
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_knowledge_source_requests import _pass, _Setup
from tests.unit.test_knowledge_source_requests import setup as setup  # the fixture
from tests.unit.test_knowledge_source_sync import NS as SYNC_NS
from tests.unit.test_knowledge_source_sync import ORG as SYNC_ORG
from tests.unit.test_knowledge_source_sync import _detail, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_scheduled_probes import _add as _add_probed
from tests.unit.test_scheduled_probes import _failed, _Probes
from tests.unit.test_scheduled_probes import probes as probes  # the fixture
from tests.unit.test_source_push import env as env  # the fixture
from tests.unit.test_source_push import setup_notion
from tests.unit.test_source_recheck import _Mirror, _served, _Upstream, _uri
from tests.unit.test_source_recheck import mirror as mirror  # the fixture
from tests.unit.test_source_recheck import reader as reader  # the fixture
from tests.unit.test_source_recheck import upstream as upstream  # the fixture
from tests.unit.test_store_check import World as CheckWorld

KEY = (ORG, NS, "design-decks")
# The stored-row read the unit suite's conftest replaces (`_no_governance_reads`), put back
# where a test compares the row a write replaces.
HELD = governance_journal._held
MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
SOURCE_ID = "11111111-2222-4333-8444-555555555555"
SELECTORS = {
    "directory_subject": "admin@example.com",
    "subjects": [{"type": "person", "email": "ann@example.com"}],
}


# ---- the pause in the row ----


def _row(src: KnowledgeSource, columns: dict[str, str]) -> dict[str, Any]:
    return {
        "org": src.org,
        "namespace": src.namespace,
        "name": src.name,
        "source_id": src.source_id,
        "credential_mode": src.credential_mode,
        "access": src.access,
        "active": 1,
        **columns,
    }


def test_a_native_row_holds_the_pause_only_when_set_and_reads_it_back() -> None:
    src = KnowledgeSource(org=ORG, namespace=NS, name="drive", kind="gdrive", source_id="s1")
    off = store._raw_columns(src)
    assert json.loads(off["options_json"]) == {}
    on = dataclasses.replace(src, paused=True, discover_org_wide=True)
    columns = store._raw_columns(on)
    assert json.loads(columns["options_json"]) == {"discover_org_wide": True, "paused": True}
    assert store._source(_row(on, columns)).paused is True
    assert store._source(_row(src, off)).paused is False


def test_a_crawl_rows_pause_sits_beside_its_selectors_and_leaves_them_read() -> None:
    """Fails when the pause makes a crawl row's selectors unread, which would stop its
    crawl authority for good rather than until the resume."""
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="drive",
        kind="gdrive",
        source_id="s2",
        access=domain.MIRRORED_ACCESS,
        credential_mode="crawl",
        crawl_options=SELECTORS,
        paused=True,
    )
    columns = store._raw_columns(src)
    assert json.loads(columns["options_json"]) == {**SELECTORS, "paused": True}
    read = store._source(_row(src, columns))
    assert read.paused is True and read.crawl_options == SELECTORS


@pytest.mark.parametrize(
    ("stored", "paused"),
    [({"paused": True}, True), ({}, False)]
    + [({"paused": v}, False) for v in (False, "true", 1, None, [True])],
)
def test_only_true_pauses(stored: dict[str, Any], paused: bool) -> None:
    assert domain.paused_option(stored) is paused


def test_a_worker_rows_options_pause_nothing_here() -> None:
    """A worker row keeps its pause in its registration or assignment: a key of that
    name in its options is not the native pause."""
    row = {
        "org": ORG,
        "namespace": NS,
        "name": "worker",
        "source_id": "s3",
        "source_kind": "mcp",
        "credential_mode": "worker",
        "options_json": json.dumps({"paused": True}),
        "active": 1,
    }
    read = store._source(row)
    assert read.worker_history is not None and read.paused is False


def test_the_gate_constant_names_its_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_source_pause_gate.sql")]
    assert names == [f"{domain.SOURCE_PAUSE_MIGRATION:03d}_source_pause_gate.sql"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_paused_row_written_reads_back_whole_and_in_the_coverage_read(
    tmp_path: Path,
) -> None:
    """The real statements: a paused native row and a paused crawl row round-trip every
    field, and a read's coverage projection carries the pause and nothing else of the
    options."""
    kept: Any = KeptCH(tmp_path, ddl("knowledge_sources"))
    native = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="drive",
        kind="gdrive",
        source_id=SOURCE_ID,
        # The stored form: the folders are items, and the config keeps what is no item.
        config={"include": ["docs", "slides", "pdf", "pptx"]},
        items=domain.items_from_config("gdrive", {"folder_ids": ["1AbCdEfGhIjKlMnOp"]}),
        discover_org_wide=True,
        paused=True,
    )
    crawl = dataclasses.replace(
        native,
        name="crawl",
        source_id="66666666-7777-4888-8999-aaaaaaaaaaaa",
        access=domain.MIRRORED_ACCESS,
        credential_mode="crawl",
        crawl_options=SELECTORS,
        discover_org_wide=False,
    )
    running = dataclasses.replace(
        native, name="running", source_id="77777777-7777-4888-8999-aaaaaaaaaaaa", paused=False
    )

    async def run() -> None:
        for src in (native, crawl, running):
            await store.insert_source(src, ch=kept)
        for src in (native, crawl, running):
            read = await store.get_source(ORG, NS, src.name, ch=kept)
            assert read is not None
            # Every field but the three the server's clock stamps.
            stamped: dict[str, Any] = {"version": 0, "created_at": None, "updated_at": None}
            assert dataclasses.replace(read, **stamped) == dataclasses.replace(src, **stamped)
        covered = await store.coverage_sources_in(ORG, [NS], limit=10, ch=kept)
        assert {s.name: s.paused for s in covered} == {
            "crawl": True,
            "drive": True,
            "running": False,
        }
        assert not any(s.discover_org_wide or s.crawl_options for s in covered)

    asyncio.run(run())


# ---- knowledge.source.update ----


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Whether every live process honours the pause; each read is recorded."""
    state: dict[str, Any] = {"ready": True, "asked": []}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return bool(state["ready"]) or migration != domain.SOURCE_PAUSE_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _refused(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value


def _added(fake: _Store) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    return fake.rows[KEY]


def _no(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller holds no admin role on the namespace."""

    async def no(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(app.authz, "row_in_scope", no)


def test_update_pauses_and_resumes_and_the_same_value_writes_nothing(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    held = _added(fake)
    fake.states["design-decks"] = {"state_value": "cursor-7", "detail": json.dumps({"x": 1})}
    out = asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    # A namespace source's copies follow its card's deletion clock: no copies word.
    assert out.name == "design-decks" and out.copies == ""
    assert fake.rows[KEY].paused is True
    assert fleet["asked"] == [domain.SOURCE_PAUSE_MIGRATION]
    written = fake.rows[KEY]
    asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    assert fake.rows[KEY] is written
    asyncio.run(app.handle_knowledge_source_update(_update(paused=False)))
    assert fake.rows[KEY].paused is False
    # Every other field of the source, and its sync state, stay as they were.
    assert fake.rows[KEY] == held
    assert fake.states["design-decks"] == {
        "state_value": "cursor-7",
        "detail": json.dumps({"x": 1}),
    }


def test_a_mirrored_sources_pause_answers_that_its_copies_age_out(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    """Fails when the pause of a mirrored source says nothing of its copies, which are
    withheld once its last listing passes the permission bound, or when a resume does."""
    _added(fake)
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], access=domain.MIRRORED_ACCESS)
    out = asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    assert (fake.rows[KEY].paused, out.copies) == (True, "withheld_after_acl_bound")
    out = asyncio.run(app.handle_knowledge_source_update(_update(paused=False)))
    assert (fake.rows[KEY].paused, out.copies) == (False, "")


def test_a_mirrored_copy_is_withheld_unasked_once_its_last_listing_passes_the_bound(
    mirror: _Mirror, upstream: _Upstream, reader: None
) -> None:
    """The clock a pause leaves running: a paused source takes no listing (the sync pass
    leaves it out, above), so its last one only ages, and the read plan, which reads no
    pause, judges that listing alone. Fails when a copy is served once the start of its
    source's last listing is older than `knowledge_source_acl_stale_seconds`, or when
    the source is asked about it."""
    mirror.age = 0
    mirror.listed = timedelta(minutes=20)  # the last listing before the pause
    assert _served([1]) == ([[_uri(1)]], {})
    mirror.listed = timedelta(seconds=settings.knowledge_source_acl_stale_seconds + 1)
    assert _served([1]) == ([[]], {})
    assert upstream.verified == []


def test_a_pause_waits_for_every_process_and_a_resume_does_not(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    """Fails when a build that syncs a paused source, and whose rewrite of the row drops
    the flag, could still serve once a pause is stored, or when a resume waits on the
    rollout."""
    _added(fake)
    fleet["ready"] = False
    e = _refused(app.handle_knowledge_source_update(_update(paused=True)))
    assert (e.status_code, e.to_detail()["code"]) == (503, "OVERLOADED")
    assert e.extra["reason"] == "rollout_incomplete"
    assert fake.rows[KEY].paused is False
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], paused=True)
    asyncio.run(app.handle_knowledge_source_update(_update(paused=False)))
    assert fake.rows[KEY].paused is False


def test_it_is_sent_alone(fake: _Store, fleet: dict[str, Any]) -> None:
    _added(fake)
    e = _refused(app.handle_knowledge_source_update(_update(paused=True, include=["pdf"])))
    assert e.to_detail()["code"] == "BAD_CONFIG" and e.extra["reason"] == "paused_alone"
    assert "include" in str(e)
    assert fake.rows[KEY].paused is False and fleet["asked"] == []


@pytest.mark.parametrize("paused", [True, False], ids=["pause", "resume"])
def test_a_caller_who_is_no_namespace_admin_can_neither_pause_nor_resume(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, paused: bool
) -> None:
    _added(fake)
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], paused=not paused)
    before = fake.rows[KEY]
    _no(monkeypatch)
    e = _refused(app.handle_knowledge_source_update(_update(paused=paused)))
    assert (e.status_code, e.to_detail()["code"]) == (403, "AUTH_INSUFFICIENT")
    assert str(e.to_detail()["message"]).startswith(
        "a namespace administrator pauses and resumes a source"
    )
    assert fake.rows[KEY] is before and fleet["asked"] == []


def test_a_crawl_source_needs_its_current_operator_too(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import crawl_sources

    _added(fake)
    fake.rows[KEY] = dataclasses.replace(
        fake.rows[KEY], credential_mode="crawl", access=domain.MIRRORED_ACCESS
    )
    before = fake.rows[KEY]
    refused = LoomServerError("not the current operator")
    monkeypatch.setattr(crawl_sources, "require_operator", AsyncMock(side_effect=refused))
    with pytest.raises(LoomServerError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    assert e.value is refused and fake.rows[KEY] is before
    monkeypatch.setattr(crawl_sources, "require_operator", AsyncMock())
    asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    assert fake.rows[KEY].paused is True


def test_a_crawl_operator_is_judged_again_on_the_row_under_the_lease(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a crawl update that moves the source to another operator between the
    first read and the lease lets the previous operator pause it."""
    from server.knowledge.app import crawl_sources

    _added(fake)
    fake.rows[KEY] = dataclasses.replace(
        fake.rows[KEY], credential_mode="crawl", access=domain.MIRRORED_ACCESS
    )
    moved = dataclasses.replace(fake.rows[KEY], crawl_options=SELECTORS)
    refused = LoomServerError("not the current operator")

    async def operator(src: KnowledgeSource, **_: Any) -> None:
        if src.crawl_options == SELECTORS:
            raise refused
        fake.rows[KEY] = moved  # the transfer lands once the caller was judged

    monkeypatch.setattr(crawl_sources, "require_operator", operator)
    with pytest.raises(LoomServerError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    assert e.value is refused and fake.rows[KEY] is moved and not moved.paused


def test_the_audit_row_names_the_pause(fake: _Store, fleet: dict[str, Any]) -> None:
    _added(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    answer = out.model_dump()
    paused = app.source_update_audit_subject(_update(paused=True), answer)
    assert (paused["org"], paused["namespace"], paused["name"]) == (ORG, NS, "design-decks")
    assert paused["paused"] is True
    assert app.source_update_audit_subject(_update(paused=False), answer)["paused"] is False
    assert "paused" not in app.source_update_audit_subject(_update(), answer)


def test_a_pause_journals_a_restrictive_record_before_its_write_and_a_resume_a_widening(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the op and the store's own governed write: the row written, the record of
    the field `sync_paused` and its order against the write."""
    _added(fake)
    journal: list[Change] = []
    order: list[str] = []
    written: list[dict[str, Any]] = []

    class _Client:
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            order.append("write")
            written.extend(rows)

    async def record(changes: Any, *, pg_conn: Any = None) -> list[str]:
        changes = [changes] if isinstance(changes, Change) else list(changes)
        for c in changes:
            governance_journal.canonical(c.body)  # within the body bounds, as `record` checks
            journal.append(c)
            order.append(c.effect)
        return [c.record_id for c in changes]

    real_insert = store.insert_source

    async def insert_source(src: KnowledgeSource) -> None:
        before = fake.rows[KEY]

        async def stored(table: str, keyed: Any, pg_conn: Any) -> list[dict[str, Any]]:
            return [store._row(before, store._raw_columns(before))]

        monkeypatch.setattr(governance_journal, "_stored", stored)
        await real_insert(src)
        fake.rows[KEY] = src

    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(governance_journal, "_held", HELD)
    monkeypatch.setattr(governance_journal, "_actor", lambda: "user:ann@example.com")
    monkeypatch.setattr(store, "_default_client", lambda: _Client())
    monkeypatch.setattr(fake, "insert_source", insert_source)
    governance_journal.FAILED.clear()
    asyncio.run(app.handle_knowledge_source_update(_update(paused=True)))
    asyncio.run(app.handle_knowledge_source_update(_update(paused=False)))
    assert order == ["restrictive", "write", "write", "widening"]
    assert [json.loads(r["options_json"]).get("paused") for r in written] == [True, None]
    pause, resume = journal
    for change, value in ((pause, True), (resume, False)):
        (entry,) = change.body["rows"]
        assert entry["fields"] == {"sync_paused": {"new": value}}
        assert (change.kind, change.org, change.namespace) == ("knowledge_sources", ORG, NS)


# ---- list, inspect, sync_now ----


def test_list_and_inspect_answer_it_paused_and_its_health_paused(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(fake)
    fake.states["design-decks"] = {
        "state_value": "stamp",
        "detail": json.dumps({"status": "ok", "last_synced_at": "2020-01-01T00:00:00+00:00"}),
    }
    monkeypatch.setattr(settings, "knowledge_source_sync_enabled", True)
    listing = KnowledgeSourceListInput(org=ORG, namespace=NS)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    running = asyncio.run(app.handle_knowledge_source_list(listing)).sources[0]
    assert running.paused is False and running.sync.health == "behind"
    assert asyncio.run(app.handle_knowledge_source_inspect(body)).paused is False
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], paused=True)
    entry = asyncio.run(app.handle_knowledge_source_list(listing)).sources[0]
    assert entry.paused is True
    assert (entry.sync.health, entry.sync.lag_bound_s) == ("paused", None)
    assert asyncio.run(app.handle_knowledge_source_inspect(body)).paused is True


def test_sync_now_refuses_a_paused_source_and_records_nothing(fake: _Store) -> None:
    _added(fake)
    fake.rows[KEY] = dataclasses.replace(fake.rows[KEY], paused=True)
    before = dict(fake.states)
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    e = _refused(app.handle_knowledge_source_sync_now(body))
    assert (e.status_code, e.to_detail()["code"]) == (409, "SOURCE_PAUSED")
    assert "paused" in str(e) and fake.states == before


def test_a_paused_native_source_reads_paused_with_no_bound() -> None:
    src = KnowledgeSource(org=ORG, namespace=NS, name="drive", kind="gdrive", source_id="s1")
    now = datetime.now(UTC)
    detail = {"status": "ok", "last_synced_at": now.isoformat()}

    def state(s: KnowledgeSource) -> Any:
        return coverage_state.source_state(s, detail, now=now, sync_interval_s=900, age_factor=2)

    assert state(src).state == "current"
    paused = state(dataclasses.replace(src, paused=True))
    assert (paused.state, paused.last_synced_at, paused.lag_bound_s) == ("paused", None, None)


# ---- the sync pass and the request worker ----


def _pause(world: _World, name: str = "decks", *, paused: bool = True) -> None:
    world.sources = [
        dataclasses.replace(s, paused=paused) if s.name == name else s for s in world.sources
    ]


def _states_seen(setup: _Setup, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The cursor each turn starts from, by the stored state it is handed."""
    seen: list[str] = []

    async def turn(src: KnowledgeSource, state: dict[str, str], run: Any) -> Any:
        seen.append(state.get("state_value", ""))
        return await setup.turns(src, state, run)

    monkeypatch.setattr(source_sync, "_turn_of", lambda src: turn)
    return seen


def _op(monkeypatch: pytest.MonkeyPatch, paused: bool) -> None:
    """`knowledge.source.update` with `paused`, on the sync world's registry."""
    monkeypatch.setattr(app, "_require_source_namespace", AsyncMock())
    monkeypatch.setattr(machines, "fleet_at", AsyncMock(return_value=True))
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    body = KnowledgeSourceUpdateInput(org=SYNC_ORG, namespace=SYNC_NS, name="decks", paused=paused)
    asyncio.run(app.handle_knowledge_source_update(body))


def test_a_paused_source_takes_no_turn_and_its_resume_goes_on_from_its_cursor(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _states_seen(setup, monkeypatch)
    stored = {
        "state_value": "2026-01-01T00:00:00.000Z",
        "detail": json.dumps({"status": "ok", "file_waits": {"f1": ["r1", 1, "http_503"]}}),
    }
    setup.world.states["decks"] = dict(stored)
    _op(monkeypatch, paused=True)
    result = asyncio.run(source_sync.run_sync())
    _pass()
    assert setup.turns.ran == [] and (result.synced, result.failed) == (0, 0)
    assert setup.world.states["decks"] == stored
    _op(monkeypatch, paused=False)
    asyncio.run(source_sync.run_sync())
    assert setup.turns.ran == ["decks"] and seen == ["2026-01-01T00:00:00.000Z"]


def test_a_delivery_to_a_paused_source_waits_with_no_marker_for_its_resume(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change notification to a paused source starts a turn, or is lost
    rather than served by the first pass after the resume."""
    _pause(setup.world)
    setup.deliver()
    detail = _detail(setup.world)
    assert detail["requested_at"] and detail["push_delivered_at"]
    assert not setup.pending() and setup.markers.writes == []
    setup.clock.advance(3600)
    _pass()
    asyncio.run(source_sync.run_sync())
    assert setup.turns.ran == [] and _detail(setup.world)["requested_at"]
    _pause(setup.world, paused=False)
    asyncio.run(source_sync.run_sync())
    assert setup.turns.ran == ["decks"] and "requested_at" not in _detail(setup.world)


def test_a_resume_marks_the_request_that_waited_for_the_request_worker(
    setup: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request that waited through the pause waits on after the resume for
    the sync pass rather than the request worker's next pass."""
    _pause(setup.world)
    setup.deliver()
    assert not setup.pending() and setup.markers.writes == []
    _op(monkeypatch, paused=False)
    assert setup.pending()
    setup.clock.advance(3600)
    _pass()
    assert setup.turns.ran == ["decks"] and "requested_at" not in _detail(setup.world)


def test_a_marker_left_before_the_pause_is_cleared_with_no_turn_and_its_request_kept(
    setup: _Setup,
) -> None:
    setup.ask()
    _pause(setup.world)
    setup.clock.advance(3600)
    result, _ = _pass()
    assert setup.turns.ran == [] and result.synced == 0
    assert not setup.pending() and _detail(setup.world)["requested_at"]


def test_a_source_paused_after_the_pass_read_it_takes_no_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass turns a source on the registry row it read before the pause:
    the turn's fresh read under the sources lease decides."""
    from tests.unit.test_knowledge_source_sync import _as_the_turn_lease_is_taken

    _as_the_turn_lease_is_taken(world, monkeypatch, lambda: _pause(world))
    result = asyncio.run(source_sync.run_sync())
    assert world.requests == [] and world.upserts == []
    assert "decks" not in world.states
    assert (result.synced, result.failed) == (0, 0)


# ---- the other workers ----


def test_the_probes_leave_a_paused_source_unasked(probes: _Probes) -> None:
    _add_probed(probes.world, "paused", _failed(), paused=True)
    _add_probed(probes.world, "running", _failed())
    asyncio.run(scheduled_probes.run_once())
    assert probes.probed() == ["running"]


def test_the_store_check_asks_nothing_of_a_paused_source_and_keeps_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = CheckWorld().install(monkeypatch)
    src = w.source("board")
    w.running(src)
    w.sources[0] = dataclasses.replace(src, paused=True)
    found = asyncio.run(store_check.due_sources(refused=[]))
    assert found == store_check.Found([], [])
    w.sources[0] = src
    assert [d.src.name for d in asyncio.run(store_check.due_sources(refused=[])).due] == ["board"]


def test_the_turn_backfill_leaves_a_paused_source_for_its_resume() -> None:
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="calls",
        kind="recording",
        source_id="s1",
        config={"provider": "zoom", "ids": ["84512345678"]},
    )
    assert turn_backfill._backfilled(src) is True
    assert turn_backfill._backfilled(dataclasses.replace(src, paused=True)) is False


async def test_a_paused_sources_drive_channels_are_not_renewed(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a renewal of a paused source's change channels calls the provider;
    the first renewal after the resume watches again under the same setup."""
    await setup_notion(env)
    env.src = dataclasses.replace(env.src, kind="gdrive", paused=True)
    env.reg = dataclasses.replace(env.reg, provider="gdrive")
    token = AsyncMock(return_value="token")
    watch = AsyncMock(
        return_value={
            "id": "created",
            "token": "channel-token",
            "resource_id": "resource",
            "expiration": 4102444800.0,
            "drive_id": "",
        }
    )
    monkeypatch.setattr(source_push.gdrive, "parse_service_account", lambda key: object())
    monkeypatch.setattr(source_push.gdrive, "access_token", token)
    monkeypatch.setattr(source_push.gdrive_push, "member_drives", AsyncMock(return_value=set()))
    monkeypatch.setattr(source_push.gdrive_push, "watch", watch)
    monkeypatch.setattr(source_push.gdrive_push, "stop", AsyncMock())
    held, writes = env.reg, len(env.writes)
    await source_push._renew_drive(env.reg, initial=False)
    assert (token.await_count, watch.await_count) == (0, 0)
    assert env.reg is held and len(env.writes) == writes
    env.src = dataclasses.replace(env.src, paused=False)
    await source_push._renew_drive(env.reg, initial=False)
    assert watch.await_count == 1 and env.reg.status == "active"
