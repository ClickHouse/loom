"""The upgrade's pass over the document namespaces from before the staging build
(`server/knowledge/app/vector_index_upgrade.py`): on clickhouse-local over the production
tables, and under the Postgres authority over its fake state table."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core import ch as ch_module
from server.core import org_registry
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods, pg_state
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_upgrade as upgrade
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.observability import audit
from server.settings import settings
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    KeptCH,
    ddl,
    ddl_less_vector_codec,
    migration,
)
from tests.unit.pg_state_fake import FakePg

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, OTHER, MODEL = "acme", "globex", "m"
ACTOR = DOCUMENT_INDEX.actor
STAGING = f"{DOCUMENT_INDEX.staging_migration:03d}_vector_staging_tables.sql"
# When the ledger recorded the staging table's migration, and a time before and after.
APPLIED, BEFORE, AFTER = "2031-06-01 00:00:00", "2031-05-01 00:00:00", "2031-07-01 00:00:00"
APPLIED_S, BEFORE_S = 1_938_038_400, 1_935_360_000
SHADOW, MIRROR = "docs~derived", "acl-" + "0" * 24
KEPT = {vi.SOURCE: vi.UPGRADE}


@pytest.fixture(autouse=True)
def emitted(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Every org takes work, every live server runs the staging migration, and the audit
    rows land in a list."""
    upgrade.reset()
    emitted: list[dict[str, Any]] = []

    async def emit(event_type: str, **row: Any) -> str:
        emitted.append({"event_type": event_type, **row})
        return ""

    async def refused() -> list[str]:
        return []

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == DOCUMENT_INDEX.staging_migration
        return True

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(settings, "knowledge_vector_index_min_chunks", 2)
    yield emitted
    upgrade.reset()
    index_state._cache.clear()


def _chunk(org: str, ns: str, idx: int, created_at: str, **over: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "source_uri": "doc://a",
        "chunk_idx": idx,
        "content": f"chunk {idx}",
        "doc_version": 1,
        "embedding_model": MODEL,
        "embedding_dim": 3,
        "embedding": [0.5, 0.5, 0.5],
        "created_at": created_at,
        **over,
    }


async def _deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger: bool) -> KeptCH:
    """The chunks of two orgs, the state table with an admin's methods, and the ledger,
    with the staging migration's row when `ledger`. No memory state table: a statement
    on it raises."""
    ch = KeptCH(
        tmp_path,
        ddl_less_vector_codec("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_vector_state"),
        *migration("000_migrations.sql"),
    )
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    monkeypatch.setattr(upgrade, "get_client", lambda: ch)
    rows = [
        # Two chunks before the cutoff, one of them hidden: under the minimum.
        _chunk(ORG, "old", 0, BEFORE),
        _chunk(ORG, "old", 1, BEFORE, hidden=1),
        # Past the minimum, one chunk after the cutoff.
        _chunk(ORG, "big", 0, BEFORE),
        _chunk(ORG, "big", 1, AFTER),
        _chunk(ORG, "new", 0, AFTER),
        _chunk(ORG, "new", 1, AFTER),
        _chunk(ORG, "scanned", 0, BEFORE),
        _chunk(ORG, "exact", 0, BEFORE),
        _chunk(ORG, SHADOW, 0, BEFORE),
        _chunk(ORG, MIRROR, 0, BEFORE),
        _chunk(OTHER, "old", 0, BEFORE),
    ]
    await ch.insert("loom.chunks", rows)
    await index_state.write_method(DOCUMENT_INDEX, ORG, "scanned", vi.BRUTE_FORCE, actor="user:ada")
    await index_state.write_method(DOCUMENT_INDEX, ORG, "exact", "exact", actor="user:ada")
    if ledger:
        for name, at in ((STAGING, AFTER), ("000_migrations.sql", BEFORE), (STAGING, APPLIED)):
            await ch.execute(
                "INSERT INTO loom._migrations (filename, checksum, applied_at) "
                "VALUES ({f:String}, repeat('0', 64), {at:String})",
                {"f": name, "at": at},
            )
    return ch


async def _methods(ch: KeptCH, org: str = ORG) -> dict[str, tuple[str, dict[str, Any], str]]:
    rows = await ch.query_all(
        "SELECT namespace, value, detail, actor FROM loom.chunk_vector_state FINAL "
        "WHERE org = {org:String} AND slot = 'method'",
        {"org": org},
    )
    return {r["namespace"]: (r["value"], json.loads(r["detail"]), r["actor"]) for r in rows}


async def _marker(ch: KeptCH, org: str) -> tuple[str, dict[str, Any]] | None:
    row = await ch.query_one(
        "SELECT value, detail FROM loom.chunk_vector_state FINAL "
        "WHERE org = {org:String} AND namespace = '' AND slot = {slot:String}",
        {"org": org, "slot": methods.UPGRADE_SLOT},
    )
    return None if row is None else (row["value"], json.loads(row["detail"]))


async def _pass() -> dict[str, int]:
    return await upgrade.run_once(model=lambda: MODEL, check_stop=lambda: None, note_failure=_noted)


@needs_clickhouse
async def test_the_pass_keeps_each_namespace_from_before_the_cutoff_with_no_method(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: list[dict[str, Any]]
) -> None:
    """A namespace with a chunk older than the staging migration's first ledger row and no
    `method` row is kept on the scan, and reads source `upgrade`; one set by an admin, a
    newer one, a shadow and a mirror are not, and no build is queued. Each org gets its
    marker with its counts, and the audit row with them."""
    ch = await _deployment(tmp_path, monkeypatch, ledger=True)
    assert await repo.staging_applied_at() == APPLIED_S

    assert await _pass() == {"upgrade.kept": 3, "upgrade.orgs": 2}

    upgraded = (vi.CODES_FIRST, KEPT, ACTOR)
    assert await _methods(ch) == {
        "old": upgraded,
        "big": upgraded,
        "scanned": (vi.BRUTE_FORCE, {}, "user:ada"),
        "exact": ("exact", {}, "user:ada"),
    }
    assert await _methods(ch, OTHER) == {"old": upgraded}
    slots = await ch.query_all("SELECT DISTINCT slot FROM loom.chunk_vector_state")
    assert {r["slot"] for r in slots} == {vi.METHOD, methods.UPGRADE_SLOT}
    assert await _marker(ch, ORG) == ("done", {"kept": 2, "past_min": 1})
    assert await _marker(ch, OTHER) == ("done", {"kept": 1, "past_min": 0})
    assert [(e["event_type"], e["org"], e["namespace"], e["subject"]) for e in emitted] == [
        (upgrade.KEPT_EVENT, ORG, "-", {"kept": 2, "past_min": 1}),
        (upgrade.KEPT_EVENT, OTHER, "-", {"kept": 1, "past_min": 0}),
    ]
    assert {e["actor"] for e in emitted} == {ACTOR}

    values = await index_state.fresh_slot_values(DOCUMENT_INDEX, ORG)
    sources = {ns: methods.method_from(values, ns, "documents").source for ns in _NAMESPACES}
    assert sources == {
        "old": "upgrade",
        "big": "upgrade",
        "new": "default",
        "scanned": "override",
        "exact": "override",
    }
    big = methods.method_from(values, "big", "documents")
    assert (big.configured, big.serving, big.phase) == ("codes_first", "codes_first", "ready")

    # Every org is marked: the next pass writes nothing, and this process reads the orgs
    # again only after the idle wait.
    written = await ch.query_one("SELECT count() AS n FROM loom.chunk_vector_state")
    assert await _pass() == {}
    monkeypatch.setattr(repo, "unlisted_orgs", _unread)
    assert await _pass() == {}
    assert await ch.query_one("SELECT count() AS n FROM loom.chunk_vector_state") == written


_NAMESPACES = ("old", "big", "new", "scanned", "exact")


async def _unread(*_: Any, **__: Any) -> Any:
    raise AssertionError("read")


@needs_clickhouse
async def test_a_pass_that_stopped_before_the_marker_counts_the_rows_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: list[dict[str, Any]]
) -> None:
    """The org's rows were written and its marker was not: the next turn writes no row a
    namespace holds, an admin's set since included, and counts the upgrade's."""
    ch = await _deployment(tmp_path, monkeypatch, ledger=True)
    detail = upgrade.KEPT_DETAIL
    await index_state.write_unset_methods(
        DOCUMENT_INDEX, ORG, ["old", "big"], vi.CODES_FIRST, detail=detail, actor=ACTOR
    )
    await index_state.write_method(DOCUMENT_INDEX, ORG, "big", vi.HNSW, actor="user:ada")
    before = await ch.query_one("SELECT count() AS n FROM loom.chunk_vector_state")

    assert await upgrade.keep(ORG, APPLIED_S, model=MODEL) == 1

    after = await ch.query_one("SELECT count() AS n FROM loom.chunk_vector_state")
    assert after["n"] == before["n"] + 1  # the marker alone
    assert (await _methods(ch))["big"] == (vi.HNSW, {}, "user:ada")
    assert await _marker(ch, ORG) == ("done", {"kept": 1, "past_min": 0})


@needs_clickhouse
async def test_nothing_is_written_before_the_ledger_or_the_fleet_runs_the_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, emitted: list[dict[str, Any]]
) -> None:
    ch = await _deployment(tmp_path, monkeypatch, ledger=False)
    held = await ch.query_one("SELECT count() AS n FROM loom.chunk_vector_state")
    assert await repo.staging_applied_at() is None
    assert await _pass() == {}

    async def below(ch: Any, migration: int) -> bool:
        return False

    monkeypatch.setattr(machines, "fleet_at", below)
    monkeypatch.setattr(repo, "staging_applied_at", _unread)
    assert await _pass() == {}
    assert await ch.query_one("SELECT count() AS n FROM loom.chunk_vector_state") == held
    assert emitted == []


@needs_clickhouse
async def test_the_statements_read_the_namespaces_and_orgs_they_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _deployment(tmp_path, monkeypatch, ledger=True)
    assert await repo.unlisted_orgs([]) == [ORG, OTHER]
    assert await repo.unlisted_orgs([ORG]) == [OTHER]
    assert await repo.namespaces_before(ORG, APPLIED_S) == ["big", "exact", "old", "scanned"]
    # A chunk's time is before a cutoff a second after it, and not before itself.
    assert await repo.namespaces_before(ORG, BEFORE_S + 1) == ["big", "exact", "old", "scanned"]
    assert await repo.namespaces_before(ORG, BEFORE_S) == []
    names = ["old", "big", "new", "scanned"]
    assert await repo.count_past(ORG, names, model=MODEL, rows=2) == 2  # big, new
    assert await repo.count_past(ORG, names, model=MODEL, rows=1) == 4
    assert await repo.count_past(ORG, names, model="other", rows=1) == 0
    assert await repo.count_past(ORG, [], model=MODEL, rows=0) == 0


# --- Under the Postgres authority ---


async def test_under_postgres_the_pass_writes_the_held_rows_of_no_namespace(
    monkeypatch: pytest.MonkeyPatch, emitted: list[dict[str, Any]]
) -> None:
    """The statement writes a namespace's row only where none is held: a graph keeps its
    graph, a row the upgrade wrote is counted again, and the marker is the org's row."""
    db = FakePg(lambda: 1_000).install(monkeypatch)
    db.put(ORG, "graph", vi.METHOD, vi.HNSW)
    db.put(ORG, "earlier", vi.METHOD, vi.CODES_FIRST, KEPT)
    counted: list[list[str]] = []

    async def before(org: str, cutoff: int, **_: Any) -> list[str]:
        assert (org, cutoff) == (ORG, APPLIED_S)
        return ["earlier", "graph", "old"]

    async def past(org: str, namespaces: list[str], *, model: str, rows: int, **_: Any) -> int:
        counted.append(list(namespaces))
        return 1

    async def no_width(spec: vi.IndexSpec, **_: Any) -> int:
        return 0

    monkeypatch.setattr(repo, "namespaces_before", before)
    monkeypatch.setattr(repo, "count_past", past)
    monkeypatch.setattr(index_state, "declared_width", no_width)

    assert await upgrade.keep(ORG, APPLIED_S, model=MODEL) == 2

    assert counted == [["earlier", "old"]]
    assert db.statements(pg_state.WRITE_UNSET_METHODS) == [pg_state.WRITE_UNSET_METHODS]
    assert {k: (r["value"], r["detail"]) for k, r in db.rows.items()} == {
        (ORG, "graph", vi.METHOD): (vi.HNSW, {}),
        (ORG, "earlier", vi.METHOD): (vi.CODES_FIRST, KEPT),
        (ORG, "old", vi.METHOD): (vi.CODES_FIRST, KEPT),
        (ORG, methods.ORG_WIDE, methods.UPGRADE_SLOT): ("done", {"kept": 2, "past_min": 1}),
    }
    assert db.rows[(ORG, "old", vi.METHOD)]["actor"] == ACTOR
    values = await index_state.fresh_slot_values(DOCUMENT_INDEX, ORG)
    assert values.by_upgrade == {("earlier", vi.METHOD), ("old", vi.METHOD)}
    assert methods.method_from(values, "graph", "documents").source == "override"
    assert [e["subject"] for e in emitted] == [{"kept": 2, "past_min": 1}]


async def test_an_org_with_nothing_to_keep_gets_its_marker_and_no_audit_row(
    monkeypatch: pytest.MonkeyPatch, emitted: list[dict[str, Any]]
) -> None:
    db = FakePg().install(monkeypatch)

    async def none(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(repo, "namespaces_before", none)
    monkeypatch.setattr(repo, "count_past", _unread)
    assert await upgrade.keep(ORG, APPLIED_S, model=MODEL) == 0
    assert db.rows[(ORG, "", methods.UPGRADE_SLOT)]["detail"] == {"kept": 0, "past_min": 0}
    assert emitted == []


# --- The pass ---


async def test_an_org_that_takes_no_work_or_whose_turn_fails_waits_for_a_later_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused org is not visited; one org's failure is noted and the others are
    marked; a stop asked for ends the pass before the next org."""
    turns: list[str] = []
    noted: list[str] = []

    async def due() -> tuple[int, list[str]]:
        refused = await org_registry.work_refused()
        return APPLIED_S, [o for o in ("a", "b", "c") if org_registry.takes_work(o, refused)]

    async def keep(org: str, cutoff: int, *, model: str) -> int:
        turns.append(org)
        if org == "a":
            raise RuntimeError("unreadable")
        return 2

    async def refused() -> list[str]:
        return ["c"]

    monkeypatch.setattr(upgrade, "due", due)
    monkeypatch.setattr(upgrade, "keep", keep)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    out = await upgrade.run_once(
        model=lambda: MODEL,
        check_stop=lambda: None,
        note_failure=lambda e, what: noted.append(what),
    )
    assert out == {"upgrade.errors": 1, "upgrade.kept": 2, "upgrade.orgs": 1}
    assert (turns, noted) == (["a", "b"], ["vector index upgrade"])

    class Stop(Exception):
        pass

    def stop() -> None:
        if turns:
            raise Stop

    turns.clear()
    with pytest.raises(Stop):
        await upgrade.run_once(model=lambda: MODEL, check_stop=stop, note_failure=lambda e, w: None)
    assert turns == ["a"]


def _unnamed() -> str:
    raise AssertionError("the model is read for an org's turn alone")


async def test_an_unread_upgrade_costs_the_builds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass answers its error, and reads no embedder model."""
    noted: list[str] = []

    async def unreadable() -> None:
        raise ConnectionError("down")

    monkeypatch.setattr(upgrade, "due", unreadable)
    out = await upgrade.run_once(
        model=_unnamed, check_stop=lambda: None, note_failure=lambda e, what: noted.append(what)
    )
    assert (out, noted) == ({"upgrade.errors": 1}, ["vector index upgrade"])

    async def marked() -> tuple[int, list[str]]:
        return APPLIED_S, []

    monkeypatch.setattr(upgrade, "due", marked)
    assert await upgrade.run_once(model=_unnamed, check_stop=_unnamed, note_failure=_noted) == {}


def _noted(e: BaseException, what: str) -> None:
    raise AssertionError(f"{what}: {e}")
