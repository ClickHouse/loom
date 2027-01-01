"""`catalog_section.refresh_index` over a recorded ClickHouse that keeps the index's rows
and a counting embedder: it embeds a line only when its text, model or emitted width
changed, reuses a vector of the same text, tombstones a card no longer listed and purges
old tombstones by key and time, writes nothing for a line it could not embed, writes the
namespace's marker at each refresh, which orders the governance pass's index lane, and
reads nothing while the lease is held or the fleet is behind."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import background, governance_journal, leases
from server.core.ch import sequential_reads_active
from server.core.datetimes import utc_now
from server.core.hashing import sha256_text
from server.core.token_counter import TRUNCATION_MARK
from server.embedding import embedder as embedder_mod
from server.knowledge.app import catalog, catalog_leg, catalog_section
from server.knowledge.app.catalog import IndexLine
from server.knowledge.app.source_governance import PassReads
from server.knowledge.domain.catalog_card import (
    INDEX_INCOMPLETE,
    INDEX_LINE_MAX,
    INDEX_MARKER_TYPE,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.catalog import IndexMarker
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.embedder_tokens import TokenEmbedder, count_embed_inputs, unit_vector
from tests.unit.schema_ddl import column_names

ORG, NS = "acme", "support"
TABLE = "loom.knowledge_catalog_index"
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


@dataclass
class _IndexCH(RecordingCH):
    """The index table kept as every inserted version, newest last; a delete drops the
    versions it names."""

    stored: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.on("length(embedding) AS dim", self._final)
        self.on("GROUP BY line_sha256", self._vectors)
        self.on("GROUP BY org, namespace", self._namespaces)

    def _final(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        newest: dict[tuple[str, str], dict[str, Any]] = {}
        for r in self.stored:
            if (r["org"], r["namespace"]) == (params["org"], params["ns"]):
                newest[(r["card_type"], r["card_key"])] = r
        return [r | {"dim": len(r["embedding"])} for r in newest.values()]

    def _vectors(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        found: dict[str, list[float]] = {}
        for r in self.stored:
            if (
                r["model"] == params["model"]
                and r["line_sha256"] in params["shas"]
                and len(r["embedding"]) == params["dim"]
            ):
                found.setdefault(r["line_sha256"], r["embedding"])
        return [{"line_sha256": k, "vector": v} for k, v in found.items()]

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        await super().insert(table, rows, *a, **kw)
        self.stored += [dict(r) for r in rows]

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        governance_journal.observe_statement(sql)  # as the client reports it
        await super().execute(sql, params, **kw)
        if sql.startswith(f"DELETE FROM {TABLE}") and params is not None:
            keys = {tuple(k) for k in params["keys"]}
            self.stored = [
                r
                for r in self.stored
                if not (
                    (r["card_type"], r["card_key"]) in keys and r["written_at"] < params["cutoff"]
                )
            ]

    def _namespaces(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The newest version of each marker row: the one inserted last."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for r in self.stored:
            if r["card_type"] == params["marker"]:
                out[(r["org"], r["namespace"])] = {"at": r["written_at"], "state": r["name"]}
        return [{"org": o, "namespace": n} | got for (o, n), got in out.items()]

    def rows(self) -> list[dict[str, Any]]:
        """The lines and tombstones inserted, the namespace's marker aside (`markers`)."""
        return [r for r in self.inserted(TABLE) if r["card_type"] != INDEX_MARKER_TYPE]

    def markers(self) -> list[dict[str, Any]]:
        return [r for r in self.inserted(TABLE) if r["card_type"] == INDEX_MARKER_TYPE]


@dataclass
class _Embedder:
    model_name: str = "fake-model"
    emits: int = 3  # the width its vectors have, which the width probe reads
    calls: list[list[str]] = field(default_factory=list)
    probes: int = 0
    fails: bool = False

    async def embed(self, text: str) -> list[float]:
        self.probes += 1
        return [0.0] * self.emits

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fails:
            raise RuntimeError("the embedding provider did not answer")
        return [[float(len(t)), 1.0, 0.0, 0.5][: self.emits] for t in texts]

    def embedded(self) -> list[str]:
        return [t for call in self.calls for t in call]


@dataclass
class _World:
    ch: _IndexCH
    embedder: _Embedder
    lines: list[IndexLine]
    held: set[str] = field(default_factory=set)
    fleet: bool = True
    reads: int = 0
    inactive: bool = False  # the namespace's directory row, as read under the lease
    directory_reads: int = 0
    waits: list[float] = field(default_factory=list)  # each wait for a held lease
    freed: asyncio.Event = field(default_factory=asyncio.Event)  # a held lease's holder ended


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World(_IndexCH().install(monkeypatch), _Embedder(), [_line("handbook"), _line("chat")])

    async def index_lines(org: str, namespace: str) -> list[IndexLine]:
        w.reads += 1
        return list(w.lines)

    async def inactive_namespaces(pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        assert catalog_section.index_lease(ORG, NS) in w.held  # read under the lease
        w.directory_reads += 1
        return set(pairs) if w.inactive else set()

    async def fleet_at_cached(migration: int) -> bool:
        assert migration == catalog_store.INDEX_MIGRATION
        return w.fleet

    @asynccontextmanager
    async def cluster_lease(
        name: str, *, ttl_s: float, wait_s: float = 0.0, **_: Any
    ) -> AsyncIterator[None]:
        if name in w.held:
            if not wait_s:
                raise leases.LeaseBusy(name)
            w.waits.append(wait_s)
            await w.freed.wait()  # its holder ends within the wait
        w.held.add(name)
        try:
            yield
        finally:
            w.held.discard(name)

    monkeypatch.setattr(catalog, "index_lines", index_lines)
    monkeypatch.setattr(catalog_section.source_store, "inactive_namespaces", inactive_namespaces)
    monkeypatch.setattr(catalog_section.instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(catalog_section.leases, "cluster_lease", cluster_lease)
    monkeypatch.setattr(catalog_section, "get_embedder", lambda: w.embedder)
    # A process that did not probe at boot, as the workers child, with the configured
    # width the model emits until a case changes it.
    monkeypatch.setattr(embedder_mod, "get_embedder", lambda: w.embedder)
    monkeypatch.setattr(embedder_mod, "_probed_dim", None)
    monkeypatch.setattr(settings, "embedding_dim", 3)
    return w


def _line(name: str, said: str = "Pages the team reads.", **over: Any) -> IndexLine:
    fields: dict[str, Any] = {
        "card_type": "source",
        "card_key": name,
        "name": name,
        "line": f"{name} · gdrive · mode index — {said}",
        "source_id": f"id-{name}",
    }
    return IndexLine(**(fields | over))


async def _refresh() -> bool:
    return await catalog_section.refresh_index(ORG, NS)


def test_the_row_builder_holds_every_column_of_the_table() -> None:
    assert set(column_names("knowledge_catalog_index")) == {*catalog_store.INDEX_COLUMNS, "version"}
    row = catalog_store.index_row(ORG, NS, card_type="source", card_key="a", name="a", line="x")
    assert tuple(row) == catalog_store.INDEX_COLUMNS
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")


async def test_the_first_refresh_embeds_every_line_and_the_next_one_nothing(
    world: _World,
) -> None:
    world.lines = [_line(f"src-{i}") for i in range(catalog_section.INDEX_EMBED_BATCH + 6)]
    assert await _refresh()
    assert [len(c) for c in world.embedder.calls] == [catalog_section.INDEX_EMBED_BATCH, 6]
    rows = world.ch.rows()
    assert len(rows) == len(world.lines) and all(r["model"] == "fake-model" for r in rows)
    assert all(len(r["embedding"]) == 3 and r["line_sha256"] for r in rows)
    world.ch.calls.clear()
    world.embedder.calls.clear()
    assert await _refresh()
    assert world.embedder.calls == [] and world.ch.rows() == []


async def test_a_changed_description_embeds_its_one_line(world: _World) -> None:
    await _refresh()
    world.embedder.calls.clear()
    world.ch.calls.clear()
    world.lines = [_line("handbook", "Policies and how-to pages."), _line("chat")]
    await _refresh()
    assert world.embedder.embedded() == [world.lines[0].line]
    assert [r["card_key"] for r in world.ch.rows()] == ["handbook"]


async def test_a_line_whose_text_is_stored_reuses_its_vector(world: _World) -> None:
    await _refresh()
    world.embedder.calls.clear()
    twin = _line("copy", card_key="copy", line=world.lines[0].line)
    world.lines = [*world.lines, twin]
    await _refresh()
    assert world.embedder.calls == []
    [written] = [r for r in world.ch.rows() if r["card_key"] == "copy"]
    [first] = [r for r in world.ch.rows() if r["card_key"] == "handbook"]
    assert written["embedding"] == first["embedding"]


async def test_a_card_no_longer_listed_gets_a_tombstone(world: _World) -> None:
    await _refresh()
    world.ch.calls.clear()
    world.lines = [_line("handbook")]
    await _refresh()
    [tombstone] = world.ch.rows()
    assert (tombstone["card_key"], tombstone["removed"]) == ("chat", True)
    assert (tombstone["line"], tombstone["embedding"], tombstone["name"]) == ("", [], "")
    world.ch.calls.clear()
    await _refresh()
    assert world.ch.rows() == []  # a tombstone is written once


async def test_another_model_embeds_every_line_again(world: _World) -> None:
    await _refresh()
    world.embedder.calls.clear()
    world.embedder.model_name = "other-model"
    await _refresh()
    assert sorted(world.embedder.embedded()) == sorted(line.line for line in world.lines)


async def test_a_model_emitting_another_width_than_configured_embeds_once(
    world: _World,
) -> None:
    """Fails when a refresh in a process that did not probe at boot compares the
    stored width with the configured one rather than the width the model emits: every
    refresh would embed every line again."""
    world.embedder.emits = 4
    await _refresh()
    assert all(len(r["embedding"]) == 4 for r in world.ch.rows())
    world.embedder.calls.clear()
    world.ch.calls.clear()
    await _refresh()
    assert world.embedder.calls == [] and world.ch.rows() == []
    world.lines = [*world.lines, _line("copy", card_key="copy", line=world.lines[0].line)]
    await _refresh()
    assert world.embedder.calls == [] and world.embedder.probes == 1  # probed once
    [reused] = world.ch.rows()
    assert (reused["card_key"], len(reused["embedding"])) == ("copy", 4)


async def test_a_new_emitted_width_embeds_every_line_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _refresh()
    world.embedder.calls.clear()
    world.embedder.emits = 2
    monkeypatch.setattr(embedder_mod, "_probed_dim", None)  # a process started since
    await _refresh()
    assert sorted(world.embedder.embedded()) == sorted(line.line for line in world.lines)


async def test_past_the_namespace_bound_only_the_first_lines_are_indexed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_section, "INDEX_LINES_MAX", 2)
    world.lines = [_line("chat"), _line("handbook"), _line("chat/a", card_type="item")]
    await _refresh()
    assert sorted(r["card_key"] for r in world.ch.rows()) == ["chat", "handbook"]


async def test_a_line_past_the_embedders_limit_is_embedded_cut_and_stored_whole(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a line is sent whole to an embedder whose limit it passes: the embedder
    refuses the batch, and every refresh fails on it again, leaving that batch's lines and
    every later one unindexed. A line within INDEX_LINE_MAX characters passes the 64 tokens
    a compatible endpoint may state."""
    counted = count_embed_inputs(monkeypatch)
    embedder = TokenEmbedder(limit=64, dim=3)
    monkeypatch.setattr(catalog_section, "get_embedder", lambda: embedder)
    monkeypatch.setattr(embedder_mod, "_probed_dim", 3)
    long = _line("handbook", " ".join(f"w{i}" for i in range(60)))
    world.lines = [long, _line("chat")]
    assert len(long.line) <= INDEX_LINE_MAX and embedder.count_tokens(long.line) > 64
    assert await _refresh()
    [(sent_long, sent_short)] = embedder.calls
    assert sent_long.endswith(TRUNCATION_MARK) and embedder.count_tokens(sent_long) <= 64
    assert sent_short == world.lines[1].line
    rows = {r["card_key"]: r for r in world.ch.rows()}
    assert sorted(rows) == ["chat", "handbook"]
    # Only what is embedded is cut: the stored line and its hash are the whole line's.
    assert rows["handbook"]["line"] == long.line
    assert rows["handbook"]["line_sha256"] == sha256_text(long.line)
    assert rows["handbook"]["embedding"] == unit_vector(sent_long, 3)
    assert counted == {"cut": [{"path": "catalog"}], "refused": []}
    [marker] = world.ch.markers()
    assert marker["name"] == ""


async def test_a_failed_embed_writes_no_line_and_the_marker(world: _World) -> None:
    """Fails when a line is written without its vector, or when a namespace whose embed
    fails keeps its place at the front of the next pass's lane."""
    world.embedder.fails = True
    with pytest.raises(RuntimeError):
        await _refresh()
    assert world.ch.rows() == [] and len(world.ch.markers()) == 1


async def test_a_held_lease_returns_with_nothing_read(world: _World) -> None:
    world.held.add(catalog_section.index_lease(ORG, NS))
    assert not await _refresh()
    assert world.reads == 0 and world.ch.calls == []


async def test_changes_while_a_refresh_waits_cost_one_more_refresh(world: _World) -> None:
    """Fails when each change of a burst starts a refresh of its own, each waiting for the
    lease and then reading every card again, or when a change that came while the
    refresh waited is lost."""
    lease = catalog_section.index_lease(ORG, NS)
    world.held.add(lease)
    for _ in range(5):
        catalog_section.start_refresh(ORG, NS)
    for _ in range(5):
        await asyncio.sleep(0)
    assert world.waits == [catalog_section.INDEX_LEASE_TTL_S]  # one refresh waits
    world.lines = [*world.lines, _line("runbooks")]
    world.held.discard(lease)
    world.freed.set()
    assert await background.drain_task_sets(timeout_s=5)
    assert world.reads == 2
    assert sorted(r["card_key"] for r in world.ch.rows()) == ["chat", "handbook", "runbooks"]
    catalog_section.start_refresh(ORG, NS)  # a change after it ended starts another
    assert await background.drain_task_sets(timeout_s=5)
    assert world.reads == 3


async def test_nothing_is_read_until_the_fleet_runs_the_migration(world: _World) -> None:
    world.fleet = False
    assert not await _refresh()
    assert world.reads == 0 and world.ch.calls == []


async def test_a_refresh_past_its_stop_embeds_nothing_and_the_next_goes_on(
    world: _World,
) -> None:
    assert await catalog_section.refresh_index(ORG, NS, stop_at=0.0)
    assert world.embedder.calls == [] and world.ch.rows() == []
    await _refresh()
    assert len(world.ch.rows()) == len(world.lines)


def _tombstone(key: str, days: float) -> dict[str, Any]:
    row = catalog_store.index_row(ORG, NS, card_type="source", card_key=key, name="", removed=True)
    return dict(row) | {"written_at": utc_now() - timedelta(days=days)}


async def test_an_old_tombstone_is_purged_by_its_key_and_the_cutoff(
    world: _World, strict_guard: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a tombstone past TOMBSTONE_KEEP_DAYS stays, a younger one goes, a key
    listed again is named, the statement holds a value that is not a parameter, or the
    purge runs outside its removal path, which the governance guard counts as a bypass."""
    monkeypatch.setattr(governance_journal, "_census", frozenset({TABLE}))
    world.ch.stored = [_tombstone("old", 31), _tombstone("young", 29), _tombstone("chat", 31)]
    await _refresh()
    [purge] = world.ch.statements("DELETE FROM")
    assert purge.params["keys"] == [("source", "old")]
    cutoff = purge.params["cutoff"]
    keep = timedelta(days=catalog_section.TOMBSTONE_KEEP_DAYS)
    assert abs((utc_now() - keep) - cutoff) < timedelta(minutes=1)
    assert purge.sql == (
        f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND (card_type, card_key) IN {keys:Array(Tuple(String, String))}"
        " AND written_at < {cutoff:DateTime64(3, 'UTC')}"
    )
    left = {(r["card_key"], r["removed"]) for r in world.ch.stored}
    assert ("old", True) not in left and ("young", True) in left
    assert ("chat", False) in left  # listed again: a line, never purged


async def test_the_lines_read_and_written_are_the_namespaces_own(world: _World) -> None:
    await _refresh()
    [read] = world.ch.statements("length(embedding) AS dim")
    assert "FINAL" in read.sql and read.params["org"] == ORG and read.params["ns"] == NS
    assert {(r["org"], r["namespace"]) for r in world.ch.rows()} == {(ORG, NS)}


async def test_a_retired_namespace_gets_only_tombstones_and_its_old_ones_are_purged(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refresh of an inactive namespace reads its cards, calls the embedder,
    leaves one of its lines live, or keeps a tombstone past TOMBSTONE_KEEP_DAYS: the lines
    a build without the index left after erasing it would stay for good."""
    await _refresh()
    world.ch.stored.append(_tombstone("old", 31))
    world.ch.calls.clear()
    world.embedder.calls.clear()
    world.embedder.probes, world.reads, world.inactive = 0, 0, True
    monkeypatch.setattr(embedder_mod, "_probed_dim", None)  # a process that has not probed
    assert await catalog_section.refresh_index(ORG, NS, retired=True)
    assert world.reads == 0 and world.embedder.calls == [] and world.embedder.probes == 0
    assert sorted((r["card_key"], r["removed"]) for r in world.ch.rows()) == [
        ("chat", True),
        ("handbook", True),
    ]
    [purge] = world.ch.statements("DELETE FROM")
    assert purge.params["keys"] == [("source", "old")]
    world.ch.calls.clear()
    assert await catalog_section.refresh_index(ORG, NS, retired=True)
    assert world.ch.rows() == []  # each tombstone is written once


async def test_a_namespace_active_again_under_the_lease_is_refreshed_as_active(
    world: _World,
) -> None:
    """Fails when a refresh asked for as retired trusts the pass's earlier read of the
    directory row: a namespace restored since would have its new lines tombstoned until the
    next pass."""
    await _refresh()
    world.ch.calls.clear()
    world.reads = 0
    world.lines = [*world.lines, _line("wiki")]
    assert await catalog_section.refresh_index(ORG, NS, retired=True)
    assert world.directory_reads == 1 and world.reads == 1
    assert [(r["card_key"], r["removed"]) for r in world.ch.rows()] == [("wiki", False)]


async def test_each_refresh_writes_the_namespaces_marker_and_no_read_takes_it_as_a_card(
    world: _World,
) -> None:
    """Fails when a refresh that changes no line writes no marker, which leaves the
    namespace first in every pass's lane, when the marker holds a line or a vector, or
    when the index read takes it as a card to tombstone."""
    await _refresh()
    world.ch.calls.clear()
    await _refresh()
    [marker] = world.ch.markers()
    assert world.ch.rows() == []  # nothing changed but the marker
    assert (marker["card_key"], marker["removed"], marker["line"], marker["embedding"]) == (
        "",
        True,
        "",
        [],
    )
    have, marked = await catalog_store.read_index(ORG, NS)
    assert marked and sorted(have) == [("source", "chat"), ("source", "handbook")]


async def test_a_namespace_whose_index_holds_no_row_loses_its_marker(world: _World) -> None:
    """Fails when the marker of a retired namespace stays after its last tombstone is
    purged: the lane would visit a namespace with nothing to refresh on every pass."""
    world.ch.stored = [_tombstone("chat", 29)]
    world.inactive = True
    assert await catalog_section.refresh_index(ORG, NS, retired=True)
    assert [(r["org"], r["namespace"]) for r in world.ch.markers()] == [(ORG, NS)]
    world.ch.stored = [_tombstone("chat", 31), *world.ch.markers()]  # past its keep now
    world.ch.calls.clear()
    assert await catalog_section.refresh_index(ORG, NS, retired=True)
    tombstones, marker = world.ch.statements("DELETE FROM")
    assert tombstones.params["keys"] == [("source", "chat")]
    assert marker.params["keys"] == [(INDEX_MARKER_TYPE, "")]
    assert world.ch.markers() == [] and world.ch.stored == []
    assert await catalog_store.indexed_namespaces() == {}


async def test_a_namespace_whose_cards_cannot_be_read_waits_its_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace never indexed whose cards' read fails writes no marker, or
    sends a delete for a marker it does not have: it would come first in every pass's lane,
    ahead of the namespaces behind it. Its marker is incomplete, so the next pass takes it
    again behind those. Once its cards read as none, its marker goes, and a namespace with
    no row and no line sends nothing but its read."""
    readable = catalog.index_lines

    async def unreadable(org: str, namespace: str) -> list[IndexLine]:
        raise RuntimeError("the source registry did not answer")

    monkeypatch.setattr(catalog, "index_lines", unreadable)
    with pytest.raises(RuntimeError):
        await _refresh()
    [marker] = world.ch.markers()
    assert world.ch.statements("DELETE FROM") == [] and world.ch.rows() == []
    assert marker["name"] == INDEX_INCOMPLETE
    assert await catalog_store.indexed_namespaces() == {
        (ORG, NS): IndexMarker(marker["written_at"], complete=False)
    }
    monkeypatch.setattr(catalog, "index_lines", readable)
    world.lines = []
    world.ch.calls.clear()
    await _refresh()
    [purge] = world.ch.statements("DELETE FROM")
    assert purge.params["keys"] == [(INDEX_MARKER_TYPE, "")]
    assert world.ch.markers() == [] and world.ch.stored == []
    world.ch.calls.clear()
    await _refresh()
    [read] = world.ch.calls
    assert "length(embedding) AS dim" in read.sql


async def test_the_refresh_a_change_starts_waits_for_a_refresh_holding_the_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refresh a source's add or removal or a card's edit starts gives up on
    a held lease: the governance refresh holding it read the cards before the change and
    writes its marker after, so the change would wait a whole round of the lane."""
    lease = catalog_section.index_lease(ORG, NS)
    freed = asyncio.Event()
    waited: list[float] = []

    @asynccontextmanager
    async def cluster_lease(
        name: str, *, ttl_s: float, wait_s: float = 0.0, **_: Any
    ) -> AsyncIterator[None]:
        waited.append(wait_s)
        if name in world.held:
            if not wait_s:
                raise leases.LeaseBusy(name)
            await freed.wait()
        world.held.add(name)
        try:
            yield
        finally:
            world.held.discard(name)

    monkeypatch.setattr(catalog_section.leases, "cluster_lease", cluster_lease)
    world.held.add(lease)  # the lane's refresh of the namespace
    catalog_section.start_refresh(ORG, NS)
    await asyncio.sleep(0.05)
    assert world.reads == 0 and waited == [catalog_section.INDEX_LEASE_TTL_S]
    world.held.discard(lease)
    freed.set()
    assert await background.drain_task_sets(timeout_s=5)
    assert sorted(r["card_key"] for r in world.ch.rows()) == ["chat", "handbook"]


async def test_the_refresh_a_write_starts_reads_with_sequential_consistency(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refresh a card or registry write starts reads the index or the cards
    with plain consistency: on another replica it can read the state from before the
    write, and write a finished marker over it that leaves the change for the revisit."""
    sequential: list[tuple[str, bool]] = []
    readable, read_index = catalog.index_lines, catalog_store.read_index

    async def index_lines(org: str, namespace: str) -> list[IndexLine]:
        sequential.append(("cards", sequential_reads_active()))
        return await readable(org, namespace)

    async def index_read(org: str, namespace: str) -> Any:
        sequential.append(("index", sequential_reads_active()))
        return await read_index(org, namespace)

    monkeypatch.setattr(catalog, "index_lines", index_lines)
    monkeypatch.setattr(catalog_store, "read_index", index_read)
    catalog_section.start_refresh(ORG, NS)
    assert await background.drain_task_sets(timeout_s=5)
    assert sequential == [("index", True), ("cards", True)]
    assert world.ch.markers()[-1]["name"] == ""


async def test_the_refresh_a_write_starts_reads_as_the_orgs_own_and_not_the_writers(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refresh a card write starts belongs to no request, so its statements carry their
    own tag and the org's tenant key, and the write keeps its own. Its quota key is the one
    `customer.for_org` gives a job: the org's under the Postgres authority, none here, under
    ClickHouse alone. Fails when the refresh counts under the `-` tenant key: the refreshes
    of every org would then share the slots the tenant reserve leaves one key."""
    from server.core import ch, tenant_pool

    seen: list[tuple[str, str, str]] = []
    readable = catalog.index_lines

    async def index_lines(org: str, namespace: str) -> list[IndexLine]:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))
        return await readable(org, namespace)

    monkeypatch.setattr(catalog, "index_lines", index_lines)

    async def write() -> tuple[str, str, str]:
        ch.set_query_tag("knowledge.catalog.set req-1")
        ch.set_quota_key(f"{ORG}:alice")
        catalog_section.start_refresh(ORG, NS)
        assert await background.drain_task_sets(timeout_s=5)
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(write()) == ("knowledge.catalog.set req-1", "acme:alice", "-")
    assert seen == [(catalog_section.ROUTE, "", ORG)]


async def test_a_failed_index_read_leaves_an_incomplete_marker(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refresh whose read of the namespace's index rows raises writes no
    marker, or a finished one: the namespace's last finished marker would keep it out of
    the lane until the revisit, with the change that started the refresh unread."""

    async def unreadable(org: str, namespace: str) -> Any:
        raise RuntimeError("the index read did not answer")

    monkeypatch.setattr(catalog_store, "read_index", unreadable)
    with pytest.raises(RuntimeError):
        await _refresh()
    [marker] = world.ch.markers()
    assert (marker["name"], world.reads, world.ch.rows()) == (INDEX_INCOMPLETE, 0, [])


async def test_a_refresh_that_waited_for_the_lease_has_its_whole_embedding_time(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refresh's embedding time starts before its wait for the lease: one a
    change started behind a lane refresh that held the lease past REFRESH_BOUND_S would
    embed nothing and write a marker that sends the namespace behind the others."""
    clock = [0.0]
    monkeypatch.setattr(catalog_section, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    @asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[None]:
        clock[0] += catalog_section.REFRESH_BOUND_S + 1  # the lane's refresh held it
        world.held.add(name)
        try:
            yield
        finally:
            world.held.discard(name)

    monkeypatch.setattr(catalog_section.leases, "cluster_lease", cluster_lease)
    waited = catalog_section.INDEX_LEASE_TTL_S
    assert await catalog_section.refresh_index(ORG, NS, wait_s=waited)
    assert sorted(r["card_key"] for r in world.ch.rows()) == ["chat", "handbook"]


async def test_every_namespace_is_refreshed_within_its_share_of_passes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when passes with time for CATALOG_CONCURRENCY refreshes each take the same
    namespaces: if the refresh of a namespace whose lines did not change wrote no row, or a
    retired namespace's tombstones kept it first, the namespaces behind them would never
    be refreshed. Each refresh here takes a second and the passes run INDEX_REVISIT_S
    apart, so every namespace is due at each, and n namespaces are each refreshed within
    ceil(n / CATALOG_CONCURRENCY) passes."""
    k = catalog_leg.CATALOG_CONCURRENCY
    names = [f"ns-{i}" for i in range(2 * k + 1)]
    clock = [0.0]
    ticking = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(catalog_leg, "time", ticking)
    monkeypatch.setattr(catalog_section, "time", ticking)
    ticked = lambda: NOW + timedelta(seconds=clock[0])  # noqa: E731
    monkeypatch.setattr(catalog_store, "utc_now", ticked)
    monkeypatch.setattr(catalog_leg, "utc_now", ticked)
    monkeypatch.setattr(catalog_section, "utc_now", ticked)
    read_index, visits = catalog_store.read_index, []

    async def a_second_each(org: str, namespace: str) -> Any:
        clock[0] += 1
        visits.append(namespace)
        return await read_index(org, namespace)

    async def all_active_sources() -> list[KnowledgeSource]:
        return [
            KnowledgeSource(org=ORG, namespace=ns, name="handbook", kind="gdrive", source_id=ns)
            for ns in names
        ]

    async def inactive_namespaces(pairs: Any) -> set[tuple[str, str]]:
        return {p for p in pairs if p == (ORG, "retired")}

    monkeypatch.setattr(catalog_store, "read_index", a_second_each)
    monkeypatch.setattr(source_store, "all_active_sources", all_active_sources)
    monkeypatch.setattr(source_store, "inactive_namespaces", inactive_namespaces)
    # A namespace erased by a build without the index: its tombstone and its marker stay.
    world.ch.stored = [
        _tombstone("chat", 1) | {"namespace": "retired"},
        dict(catalog_store.index_marker(ORG, "retired", at=NOW - timedelta(days=1), complete=True)),
    ]

    async def one_pass() -> set[str]:
        visits.clear()
        clock[0] += catalog_leg.INDEX_REVISIT_S
        tally = catalog_leg.Tally()
        await catalog_leg.index_lane(PassReads(), [], stop_at=clock[0] + k - 0.5, tally=tally)
        assert tally.behind and len(visits) == k
        return set(visits)

    places = {*names, "retired"}
    share = -(-len(places) // k)
    passes = [await one_pass() for _ in range(3 * share)]
    for i in range(len(passes) - share + 1):
        assert set().union(*passes[i : i + share]) == places


@dataclass
class _Lane:
    """The real index lane over the world's one namespace, on a clock of its own: each
    pass a minute after the last, with the real INDEX_REVISIT_S."""

    world: _World
    clock: list[float]
    source: KnowledgeSource
    # the tally of the last run()
    tally: catalog_leg.Tally = field(default_factory=catalog_leg.Tally)

    async def run(self, seconds: float = 100.0) -> int:
        """How many times one pass read the namespace's cards."""
        before = self.world.reads
        self.clock[0] += 60
        self.tally = catalog_leg.Tally()
        await catalog_leg.index_lane(
            PassReads(), [], stop_at=self.clock[0] + seconds, tally=self.tally
        )
        return self.world.reads - before


@pytest.fixture
def lane(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Lane:
    clock = [0.0]
    ticking = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(catalog_leg, "time", ticking)
    monkeypatch.setattr(catalog_section, "time", ticking)
    for module in (catalog_store, catalog_leg, catalog_section):
        monkeypatch.setattr(module, "utc_now", lambda: NOW + timedelta(seconds=clock[0]))
    source = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="handbook",
        kind="gdrive",
        source_id="id-handbook",
        updated_at=NOW - timedelta(days=1),
    )
    out = _Lane(world, clock, source)

    async def all_active_sources() -> list[KnowledgeSource]:
        return [out.source]

    async def inactive_namespaces(pairs: Any) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(source_store, "all_active_sources", all_active_sources)
    monkeypatch.setattr(source_store, "inactive_namespaces", inactive_namespaces)
    return out


async def test_a_pass_counts_each_namespace_it_refreshed(lane: _Lane) -> None:
    """Fails when the lane counts its refreshes nowhere: a pass whose only work was a
    refresh would report none. A refresh that returned counts; a namespace not due and one whose
    lease another refresh holds do not."""
    assert await lane.run() == 1
    assert lane.tally.indexed == 1 and lane.tally.counts()["index_refreshed"] == 1
    assert lane.tally.any() and not lane.tally.behind
    assert await lane.run() == 0  # its marker is a minute old: not due
    assert lane.tally.indexed == 0 and not lane.tally.any()
    lane.clock[0] += catalog_leg.INDEX_REVISIT_S  # due again, its lease held elsewhere
    lane.world.held.add(catalog_section.index_lease(ORG, NS))
    assert await lane.run() == 0
    assert lane.tally.indexed == 0 and not lane.tally.any()


async def test_a_refresh_that_failed_or_stopped_at_its_bound_is_taken_again_next_pass(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refresh that raised, or stopped embedding at the pass's stop time,
    writes a marker the lane reads as a finished refresh: with the real INDEX_REVISIT_S the
    namespace would wait an hour with its lines missing. Each is refreshed on the next
    pass, and once a refresh finishes the passes after it leave the namespace alone."""
    world = lane.world
    world.embedder.fails = True
    assert await lane.run() == 1
    assert world.ch.markers()[-1]["name"] == INDEX_INCOMPLETE and world.ch.rows() == []
    assert lane.tally.indexed == 0  # it raised
    world.embedder.fails = False
    readable = catalog.index_lines

    async def slow(org: str, namespace: str) -> list[IndexLine]:
        lane.clock[0] += 2  # past the pass's stop time: no embed starts
        return await readable(org, namespace)

    monkeypatch.setattr(catalog, "index_lines", slow)
    assert await lane.run(seconds=1) == 1
    assert world.ch.markers()[-1]["name"] == INDEX_INCOMPLETE and world.ch.rows() == []
    assert lane.tally.indexed == 1  # it returned at its bound
    monkeypatch.setattr(catalog, "index_lines", readable)
    assert await lane.run() == 1
    assert world.ch.markers()[-1]["name"] == "" and len(world.ch.rows()) == 2
    assert await lane.run() == 0
    assert await lane.run() == 0


async def test_a_registry_write_while_a_refresh_reads_the_cards_brings_it_back(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the marker holds the time the refresh ended, or its start to the
    millisecond with a strict comparison: a source edited while the refresh read the cards,
    which that read may have missed, would wait INDEX_REVISIT_S. The marker holds the
    second the refresh started, so a write in that second or after brings the namespace
    back on the next pass, and one before it does not."""
    lane.clock[0] = 0.7  # the refresh starts 0.7 s into a second
    readable = catalog.index_lines

    async def edited_meanwhile(org: str, namespace: str) -> list[IndexLine]:
        lane.source = replace(lane.source, updated_at=NOW + timedelta(seconds=lane.clock[0]))
        lane.clock[0] += 5  # a slow read
        return await readable(org, namespace)

    monkeypatch.setattr(catalog, "index_lines", edited_meanwhile)
    assert await lane.run() == 1
    started = NOW + timedelta(seconds=60)  # the pass's start, to the second
    assert lane.world.ch.markers()[-1]["written_at"] == started
    assert lane.source.updated_at is not None and lane.source.updated_at >= started
    monkeypatch.setattr(catalog, "index_lines", readable)
    assert await lane.run() == 1  # the write in its second brings it back
    assert await lane.run() == 0  # nothing written since that refresh started
