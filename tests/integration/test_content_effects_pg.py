"""The shard writes of the effects that write a content document's per-document tables, on a
Postgres database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-writers.md#shard-writes): each effect, run once through main's
store write and once through its shard write (`content_effects`), leaves on the shard the
rows the cutover copies of main's result, table by table, sealed columns opened and each
org's keyed HMACs checked under its own speaker key. A rewrite (a turn map's link, a
relabel, a retired or purged held value, a carried decision, a snapshot's copy or delete, a
source's retraction) does so over rows the same effects wrote. A hold, a quota or a user's
erasure refuses an effect no more than main, and a row of an address with no document
refuses the call before any row lands."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import ch, content_directory, org_quota, pg
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import ErasureRunningError
from server.knowledge.app import content_cutover, content_documents, content_effects, content_quotas
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_seal
from server.knowledge.domain.content_cutover import TYPED_FACETS
from server.knowledge.domain.content_metering import Usage
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.legal_holds import Target
from server.knowledge.store import (
    content_restores,
    datasets,
    discussion_turns,
    document_anchors,
    document_facets,
    document_links,
    document_marks,
    document_parses,
    held_items,
    item_links,
    source_keys,
)
from server.knowledge.store.document_marks import EPISODES, EVENTS, OPEN
from server.knowledge.store.pg_documents import HeadMoved
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_shard_writers_pg import (
    ARCHIVE,
    AUTHOR,
    NS,
    OTHER,
    URI,
    _entry,
    _erasure,
    _hold,
    _main_bulk,
    _main_copy,
    _main_doc,
    _rows,
    _shard_bulk,
    _shard_copy,
)

pytestmark = pytest.mark.asyncio

SOURCE = "wiki"
TURNS = TurnMap(
    kind="meeting",
    item_type="call",
    item_time=None,
    time_precision="turn",
    recording_start=None,
    recording_link="",
    topic="roadmap",
    participants=(),
    turns=(
        Turn(
            turn_id=1,
            speaker="Ana",
            speaker_ref=-1,
            offset_start_ms=0,
            offset_end_ms=900,
            said_at=None,
            char_start=0,
            char_end=12,
            permalink="",
            asr_confidence=0.5,
        ),
    ),
    low_confidence=(),
    confidence_available=True,
)
_FACETS = frozenset({"document_facets", "document_facet_items"})


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
        content_quotas._orgs.clear()
        org_quota.reset()
        try:
            yield found
        finally:
            content_quotas._orgs.clear()
            org_quota.reset()


class Orgs(NamedTuple):
    """An org whose documents main writes and the cutover copies, one whose documents
    their shard writes write, and main's version of `URI`."""

    main: str
    shard: str
    version: int


@contextmanager
def _at_mains(version: int) -> Iterator[None]:
    """A version the shard's writer writes is main's `version`, as the cutover copies main's
    versions, so a row naming main's version names the shard's: a row naming a version the
    shard does not hold is refused."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(cb, "version_past", lambda past, now_ns=None: max(version, past + 1))
        yield


async def _orgs(shards: Shards) -> Orgs:
    """`URI` and `OTHER` written in both orgs: main's through its Postgres path, the
    shard org's through its shard write, `URI` at main's version."""
    main, shard = unique_org("fx-main"), unique_org("fx-shard")
    await directory_cases.place(shard, NS, shards.pooled[0])
    version = time.time_ns()
    rows = await _main_bulk(main, version)
    with _at_mains(version):
        await _shard_bulk(shard, rows)
    return Orgs(main, shard, version)


async def _keyed(org: str) -> Callable[[Sequence[str]], list[str]]:
    async with pg.connection() as conn:
        key = await source_keys.speaker_key(conn, org)
    assert key is not None
    return lambda values: content_seal.speaker_hmacs(key, values)


async def _stored(
    org: str, namespace: str, table: str, left_out: frozenset[str]
) -> list[dict[str, Any]]:
    """`table`'s rows of the org's documents in `namespace` as their shard holds them,
    sealed columns opened, less `left_out`: a text facet's value and a turn map's speaker
    keys checked against their keyed HMACs under the org's speaker key, then left out,
    since each org keys them under its own."""
    keyed = await _keyed(org)
    out = []
    for s in await content_documents.stored_rows(org, namespace, table, [URI, OTHER]):
        row = {c: v for c, v in s.row.items() if c not in left_out}
        if table in _FACETS and row["value_type"] not in TYPED_FACETS:
            assert row.pop("value") == keyed([row["value_enc"]])[0]
        if table == "discussion_turns":
            assert row.pop("speaker_keys") == keyed(list(TURNS.speaker_keys()))
        out.append(row)
    return sorted(out, key=repr)


def _apart(found: Sequence[Mapping[str, Any]], expected: Sequence[Mapping[str, Any]]) -> Any:
    """Each pair of rows' columns whose values differ, as found and as expected."""
    return [
        {c: (f.get(c), e.get(c)) for c in f.keys() | e.keys() if f.get(c) != e.get(c)}
        for f, e in zip(found, expected, strict=False)
    ]


async def _same(
    orgs: Orgs,
    tables: Sequence[str],
    left_out: frozenset[str] = frozenset(),
    served: Callable[[Mapping[str, Any]], bool] = lambda _: True,
    namespaces: Sequence[str] = (NS,),
) -> dict[str, list[dict[str, Any]]]:
    """Cut main's `namespaces` over, then check the shard org's rows of each of `tables`
    in each that `served` keeps are those the cutover copied of main's; the shard org's
    rows, by table, of the namespaces in turn."""
    assert await content_cutover.cutover_org(orgs.main) == sorted(namespaces)
    found: dict[str, list[dict[str, Any]]] = {}
    for namespace in namespaces:
        for table in tables:
            written = await _stored(orgs.shard, namespace, table, left_out)
            copied = await _stored(orgs.main, namespace, table, left_out)
            kept, expected = [r for r in written if served(r)], [r for r in copied if served(r)]
            assert kept == expected, (table, _apart(kept, expected))
            assert copied, (namespace, table)
            found.setdefault(table, []).extend(written)
    return found


def _ids(org: str, uri: str = URI) -> dict[str, Any]:
    return {"org": org, "namespace": NS, "source_uri": uri}


def _parses(org: str, v: int, at: datetime) -> list[dict[str, Any]]:
    return [
        {
            **_ids(org),
            "doc_version": v,
            "revision": 1,
            "version": 1,
            "scope_ref": "parse ref",
            "sections": [("s1", ["Guide"], 0, 1, 0, 12, "body", "guide", "tree", "tokens")],
            "properties": {"team": "Finance"},
            "properties_skipped": ["draft"],
            "fm_links": [("derived_from", OTHER)],
            "anchor_warnings": "[]",
            "link_warnings": '[{"line": 3}]',
            "md_links": [("s1", 3, "[notes](notes)", NS, OTHER, "")],
            "parsed_at": at,
        }
    ]


def _anchors(org: str, v: int, at: datetime) -> list[dict[str, Any]]:
    return [
        {
            **_ids(org),
            "code_namespace": "code",
            "path": "src/plan.py",
            "qualified_name": "plan.ship",
            "anchor_key": "k1",
            "section_key": "s1",
            "section_path": ["Plan"],
            "channel": "inline",
            "kind": "symbol",
            "declared": "plan.ship",
            "cited_names": ["plan.ship"],
            "state": "fresh",
            "checked_at": at,
            "version": 1,
        }
    ]


_EDGE = uuid.uuid4()


def _links(org: str, v: int, at: datetime) -> list[dict[str, Any]]:
    return [
        {
            **_ids(org),
            "kind": "rests_on",
            "edge_id": _EDGE,
            "declared_by": "field",
            "target_namespace": NS,
            "target_uri": OTHER,
            "target_key": 42,
            "state": "live",
            "checked_at": at,
            "version": 1,
        }
    ]


_MARK = uuid.uuid4()


def _marks(org: str, v: int, at: datetime) -> dict[str, list[dict[str, Any]]]:
    mark = {
        **_ids(org),
        "section_key": "s1",
        "cause": "code",
        "mark_id": _MARK,
        "section_path": ["Kept"],
        "worst_state": "changed",
        "parts": '[{"part": 1}]',
        "opened_at": at,
        "changed_at": at,
        "version": 1,
    }
    event = {
        **_ids(org),
        "day": at.date(),
        "mark_id": _MARK,
        "at": at,
        "cause": "code",
        "opened_at": at,
    }
    return {
        EPISODES: [{**mark, "open": 1}],
        OPEN: [mark],
        EVENTS: [{**event, "event": "opened"}, {**event, "event": "closed"}],
    }


def _facets(org: str, v: int, at: datetime) -> list[dict[str, Any]]:
    facet = {
        **_ids(org),
        "source_name": SOURCE,
        "rule_id": "r1",
        "revision": 1,
        "explain": '{"rule": "r1"}',
        "actor": "human:ana",
        "source_class": "derived",
        "version": v,
    }
    return [
        {
            **facet,
            "field": "team",
            "value": "Finance",
            "value_type": "keyword",
            "value_number": 0.0,
        },
        {**facet, "field": "size", "value": "3", "value_type": "number", "value_number": 3.0},
    ]


def _derivations(org: str, v: int, at: datetime) -> list[dict[str, Any]]:
    return [
        {
            **_ids(org),
            "source_name": SOURCE,
            "revision": 1,
            "content_sha256": "sha",
            "state": "current",
            "counts": {"links": 1},
            "actor": "agent:deriver",
            "version": v,
        }
    ]


class Owner(NamedTuple):
    """A turn map's document row, as `discussion_turns.MapOwner` reads it."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    source_uri: str
    revision: int
    doc_id: uuid.UUID


_DOC_ID = uuid.uuid4()


def _turns(org: str, v: int, at: datetime) -> list[tuple[Owner, TurnMap]]:
    who = (AUTHOR["agent"], AUTHOR["user_id"], AUTHOR["session_id"])
    return [(Owner(org, NS, *who, URI, 1, _DOC_ID), TURNS)]


def _catalog(org: str, v: int, at: datetime) -> dict[str, Any]:
    """A catalog row at `v`, its times `at`: the same in both orgs."""
    row = datasets.dataset_row(
        **_ids(org),
        dataset_id="table-1",
        doc_version=v,
        snapshot_id=1,
        revision=1,
        table_id="t1",
        position=0,
        name="Plan",
        sheet="",
        row_start=0,
        row_end=2,
        schema="[]",
        schema_state="inferred",
        clarifications="[]",
        row_count=2,
        rejected_rows=0,
        rejected="[]",
        complete=True,
        artifact_sha256="",
        agent=AUTHOR["agent"],
        user_id=AUTHOR["user_id"],
        session_id=AUTHOR["session_id"],
        actor=AUTHOR["actor"],
        source_class=AUTHOR["source_class"],
        created_at=at,
    )
    return {**row, "updated_at": at, "version": v}


def _dataset_rows(org: str, v: int, at: datetime) -> list[dict[str, Any]]:
    """A snapshot's rows as an ingest builds them, a text and a number column each."""
    catalog = {
        **_ids(org),
        **AUTHOR,
        "dataset_id": "table-1",
        "snapshot_id": 1,
        "doc_version": v,
        "actor": "agent:importer",
    }
    typed = [
        {"row_id": 0, "s1": "a cell", "n1": Decimal("1.500000000")},
        {"row_id": 1, "s1": "another", "n1": Decimal("-2.250000000")},
    ]
    return [datasets.slot_row(catalog, values, at) for values in typed]


def _held(org: str, v: int, at: datetime) -> list[dict[str, Any]]:
    held = {
        **_ids(org),
        "kind": "email",
        "source_name": SOURCE,
        "revision": 1,
        "chunk_idx": 0,
        "state": "held",
        "held_at": at,
        "decided_by": "",
        "decided_at": None,
        "removed": 0,
        "agent": AUTHOR["agent"],
        "user_id": AUTHOR["user_id"],
        "session_id": AUTHOR["session_id"],
        "actor": "agent:screen",
        "source_class": AUTHOR["source_class"],
        "label_set_id": 7,
        "reach_removed": [],
        "label_carried": 1,
    }
    return [
        {
            **held,
            "match_hmac": f"m{n}",
            "item_id": f"i{n}",
            "placeholder_ref": f"p{n}",
            "char_starts": [n * 10],
            "preview": f"value {n}",
            "sealed_span": f"sealed {n}",
            **fields,
        }
        for n, fields in (
            (1, {}),
            (2, {}),
            (3, {"state": "released", "decided_by": "human:ana", "decided_at": at}),
            (4, {"label_set_id": 8}),
        )
    ]


Write = Callable[[Any], Awaitable[Any]]


def _each(write: Callable[[str, Sequence[Mapping[str, Any]]], Awaitable[None]]) -> Write:
    """A write of the rows of several mark tables, by table, one table at a time."""

    async def each(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
        for table, rows in tables.items():
            await write(table, rows)

    return each


class Effect(NamedTuple):
    """An effect's input for an org, main's store write of it, its shard write, the shard
    tables it writes and the columns its two writes set apart (a time each takes)."""

    build: Callable[[str, int, datetime], Any]
    main: Write
    shard: Write
    tables: tuple[str, ...]
    left_out: frozenset[str] = frozenset()


_INSERTS: Mapping[str, Effect] = {
    "parses": Effect(
        _parses, document_parses.insert, content_effects.insert_parses, ("document_parses",)
    ),
    "anchors": Effect(
        _anchors, document_anchors.insert, content_effects.insert_anchors, ("document_anchors",)
    ),
    "links": Effect(
        _links,
        document_links.insert,
        content_effects.insert_links,
        ("document_links", "document_link_targets"),
    ),
    "marks": Effect(
        _marks,
        _each(document_marks.insert),
        _each(content_effects.insert_marks),
        ("document_marks", "document_open_marks", "document_mark_events"),
    ),
    "facets": Effect(
        _facets,
        document_facets.insert_facets,
        content_effects.insert_facets,
        ("document_facets", "document_facet_items"),
    ),
    "derivations": Effect(
        _derivations,
        item_links.insert_derivations,
        content_effects.insert_derivations,
        ("item_derivations",),
    ),
    # Each write takes its own version, a clock reading.
    "turn maps": Effect(
        _turns,
        discussion_turns.write_turn_maps,
        content_effects.write_turn_maps,
        ("discussion_turns",),
        frozenset({"version"}),
    ),
    "dataset rows": Effect(
        _dataset_rows, datasets.insert_rows, content_effects.insert_dataset_rows, ("dataset_rows",)
    ),
    "catalog": Effect(
        lambda org, v, at: [_catalog(org, v, at)],
        datasets.insert_catalog,
        content_effects.insert_catalog,
        ("datasets",),
    ),
    # Each write takes a version past its namespace's newest held row.
    "held": Effect(
        _held,
        held_items.insert_held,
        content_effects.insert_held,
        ("knowledge_held_items",),
        frozenset({"version"}),
    ),
}


async def _both(orgs: Orgs, effect: Effect, at: datetime) -> None:
    """`effect` of the same input written in both orgs: main's store write in main, its
    shard write in the shard org."""
    await effect.main(effect.build(orgs.main, orgs.version, at))
    await effect.shard(effect.build(orgs.shard, orgs.version, at))


@pytest.mark.parametrize("name", sorted(_INSERTS))
async def test_an_effects_shard_write_leaves_the_rows_the_cutover_copies_of_mains(
    shards: Shards, name: str
) -> None:
    """Fails on main, which has no shard write of an effect."""
    orgs, effect = await _orgs(shards), _INSERTS[name]
    await _both(orgs, effect, naive_utc_now_ms())
    await _same(orgs, effect.tables, effect.left_out)
    if name == "held":
        [v] = {r["version"] for r in await _raw(orgs.shard, "knowledge_held_items")}
        assert v > orgs.version


async def _raw(org: str, table: str) -> list[Mapping[str, Any]]:
    return [s.row for s in await content_documents.stored_rows(org, NS, table, [URI])]


async def test_a_turn_maps_link_is_set_on_the_shard_as_main_sets_it(shards: Shards) -> None:
    orgs = await _orgs(shards)
    await _both(orgs, _INSERTS["turn maps"], naive_utc_now_ms())
    version = time.time_ns()
    link = "https://recordings.example/1"
    for org, set_link in (
        (orgs.main, discussion_turns.set_link),
        (orgs.shard, content_effects.set_link),
    ):
        await set_link(org, NS, URI, 1, link, version=version)
        # No map at another revision: nothing written.
        await set_link(org, NS, URI, 2, "https://recordings.example/2", version=version)
    [turns] = (await _same(orgs, ("discussion_turns",)))["discussion_turns"]
    assert (turns["recording_link_enc"], turns["version"]) == (link, version)


async def test_blanked_links_are_set_on_the_shard_as_main_blanks_them(shards: Shards) -> None:
    orgs = await _orgs(shards)
    await _both(orgs, _INSERTS["turn maps"], naive_utc_now_ms())
    version = time.time_ns()
    for org, set_link, blank in (
        (orgs.main, discussion_turns.set_link, discussion_turns.blank_links),
        (orgs.shard, content_effects.set_link, content_effects.blank_links),
    ):
        await set_link(org, NS, URI, 1, "https://recordings.example/1", version=version)
        await blank(org, NS, [(URI, 1), (URI, 2), (OTHER, 1)], version=version + 1)
    [turns] = (await _same(orgs, ("discussion_turns",)))["discussion_turns"]
    assert (turns["recording_link_enc"], turns["version"]) == ("", version + 1)


async def test_a_relabel_moves_the_held_rows_of_the_replaced_label_as_main_does(
    shards: Shards,
) -> None:
    orgs = await _orgs(shards)
    await _both(orgs, _INSERTS["held"], naive_utc_now_ms())
    was = {"label_set_id": 7, "reach_removed": []}
    label = {"label_set_id": 9, "reach_removed": ["team"]}
    await held_items.relabel(orgs.main, NS, URI, was=was, label=label)
    await content_effects.relabel_held(orgs.shard, NS, URI, was=was, label=label)
    found = await _same(orgs, ("knowledge_held_items",), frozenset({"version"}))
    labels = {r["placeholder_ref"]: r["label_set_id"] for r in found["knowledge_held_items"]}
    assert labels == {"p1": 9, "p2": 9, "p3": 9, "p4": 8}


async def _every_version(org: str) -> list[tuple[str, str]]:
    """Each version of the org's held rows its shard keeps, read without FINAL: its
    reference and sealed span."""
    rows = await _rows(
        await _entry(org),
        "SELECT placeholder_ref, sealed_span FROM knowledge_held_items "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "ORDER BY placeholder_ref, version",
    )
    return [(str(r["placeholder_ref"]), str(r["sealed_span"])) for r in rows]


@pytest.mark.parametrize("refs", [["p1"], []], ids=["one kept", "none kept"])
async def test_a_dropped_held_value_is_deleted_on_the_shard_as_main_deletes_it(
    shards: Shards, refs: list[str]
) -> None:
    """Fails where a shard keeps the dropped values' rows behind a tombstone, their sealed
    spans read without FINAL."""
    orgs = await _orgs(shards)
    await _both(orgs, _INSERTS["held"], naive_utc_now_ms())
    await held_items.retire_absent(orgs.main, NS, {URI: refs})
    await content_effects.retire_absent(orgs.shard, NS, {URI: refs})
    found = await _same(orgs, ("knowledge_held_items",), frozenset({"version"}))
    # A released value stays: its decision applies to the next copy of the value.
    left = [("p1", "sealed 1")] if refs else []
    assert await _every_version(orgs.shard) == [*left, ("p3", "sealed 3")]
    assert sorted(r["placeholder_ref"] for r in found["knowledge_held_items"]) == [
        ref for ref, _ in [*left, ("p3", "")]
    ]


async def test_a_purged_held_values_older_versions_leave_the_shard_as_main_deletes_them(
    shards: Shards,
) -> None:
    """A purge's decision stored over a held value, then its older versions deleted; a
    restore from a backup taken before the purge deletes them again."""
    orgs = await _orgs(shards)
    at = naive_utc_now_ms()
    await _both(orgs, _INSERTS["held"], at)
    for org, insert, drop in (
        (orgs.main, held_items.insert_held, held_items.drop_superseded),
        (orgs.shard, content_effects.insert_held, content_effects.drop_superseded),
    ):
        [row] = [r for r in _held(org, orgs.version, at) if r["match_hmac"] == "m2"]
        purged = {
            **row,
            "state": "purged",
            "preview": "",
            "sealed_span": "",
            "decided_by": "human:ana",
            "decided_at": at,
        }
        decision = await insert([purged])
        await drop(org, NS, URI, "m2", decision)
    found = await _same(orgs, ("knowledge_held_items",), frozenset({"version"}))
    states = {r["placeholder_ref"]: r["state"] for r in found["knowledge_held_items"]}
    assert states["p2"] == "purged"
    kept = await _every_version(orgs.shard)
    assert [span for ref, span in kept if ref == "p2"] == [""]

    entry = await _entry(orgs.shard)
    c = await content_directory.writer_client(entry.shard_of(content_seal.doc_address(URI)))
    # The older version a backup taken before the purge holds.
    await c.execute(
        "INSERT INTO knowledge_held_items SELECT * REPLACE "
        "('sealed 2' AS sealed_span, version - 1 AS version) FROM knowledge_held_items FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND match_hmac = 'm2'",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
        dedup=False,
    )
    assert len(await _every_version(orgs.shard)) == len(kept) + 1
    await content_restores.drop_below_purged(c, entry.org_id, entry.ns_id)
    assert await _every_version(orgs.shard) == kept


async def test_a_decision_below_its_floor_is_carried_to_it_on_the_shard_as_main_carries_it(
    shards: Shards,
) -> None:
    """Each released row below the floor stored again at the floor with no text, onto the
    floor's version; the held rows stay where they are."""
    orgs = await _orgs(shards)
    at = naive_utc_now_ms()
    for org, insert in (
        (orgs.main, held_items.insert_held),
        (orgs.shard, content_effects.insert_held),
    ):
        await insert([{**r, "revision": 0} for r in _held(org, orgs.version, at)])
    await held_items.carry_decisions(orgs.main, NS, {URI: 1})
    await content_effects.carry_decisions(orgs.shard, NS, {URI: 1})
    found = await _same(orgs, ("knowledge_held_items",), frozenset({"version"}))
    carried = {r["placeholder_ref"]: r for r in found["knowledge_held_items"]}
    assert (carried["p3"]["revision"], carried["p3"]["sealed_span"]) == (1, "")
    assert (carried["p1"]["revision"], carried["p1"]["sealed_span"]) == (0, "sealed 1")


async def test_a_snapshots_copy_leaves_the_rows_the_cutover_copies_of_mains(
    shards: Shards,
) -> None:
    """A moved document's table: its snapshot's rows copied onto the document's copy in
    another namespace, which the move wrote first."""
    orgs = await _orgs(shards)
    await directory_cases.place(orgs.shard, ARCHIVE, shards.pooled[0])
    # Copied before it holds a table, so main's copy copies none itself.
    await _main_copy(orgs.main, URI)
    moved = (await _main_doc(orgs.main, ARCHIVE)).version
    with _at_mains(moved):
        await _shard_copy(await _entry(orgs.shard), await _main_doc(orgs.main))
    at = naive_utc_now_ms()
    await _both(orgs, _INSERTS["catalog"], at)
    await _both(orgs, _INSERTS["dataset rows"], at)
    for org, copy in (
        (orgs.main, datasets.copy_snapshot),
        (orgs.shard, content_effects.copy_snapshot),
    ):
        catalog = _catalog(org, orgs.version, at)
        assert await copy(
            catalog, namespace=ARCHIVE, snapshot_id=2, doc_version=moved, actor="agent:mover"
        )
    found = await _same(orgs, ("dataset_rows",), namespaces=(ARCHIVE, NS))
    copies = sorted(
        (r["snapshot_id"], r["row_id"], r["actor"], r["n1"]) for r in found["dataset_rows"]
    )
    assert copies == [
        (1, 0, "agent:importer", Decimal("1.5")),
        (1, 1, "agent:importer", Decimal("-2.25")),
        (2, 0, "agent:mover", Decimal("1.5")),
        (2, 1, "agent:mover", Decimal("-2.25")),
    ]


async def test_a_replaced_snapshot_leaves_the_shard_as_main_deletes_it(shards: Shards) -> None:
    orgs = await _orgs(shards)
    at = naive_utc_now_ms()
    await _both(orgs, _INSERTS["dataset rows"], at)
    for org, forget in (
        (orgs.main, datasets.forget_snapshot),
        (orgs.shard, content_effects.forget_snapshot),
    ):
        catalog = {**_ids(org), "dataset_id": "table-1", "snapshot_id": 1}
        await forget(catalog)

    async def left() -> tuple[int, int]:
        on_main = await ch.get_client().query_one(
            "SELECT count() AS n FROM loom.dataset_rows WHERE org = {org:String}",
            {"org": orgs.main},
        )
        return int((on_main or {})["n"]), len(await _raw(orgs.shard, "dataset_rows"))

    # Neither delete is waited for.
    for _ in range(50):
        if await left() == (0, 0):
            break
        await asyncio.sleep(0.1)
    assert await left() == (0, 0)


_LINK_COLUMNS = (
    "namespace",
    "owner_uri",
    "asserter",
    "relation",
    "from_address",
    "to_address",
    "from_key",
    "to_key",
    "removed",
    "actor",
    "version",
)


async def _cell_links(org: str) -> list[dict[str, Any]]:
    rows = await ch.get_client().query_all(
        f"SELECT {', '.join(_LINK_COLUMNS)} FROM loom.item_links FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY owner_uri, to_key",
        {"org": org, "ns": NS},
    )
    return [dict(r) for r in rows]


async def _link(org: str, at: datetime, version: int) -> None:
    """A link `URI`'s record owns on the cell, asserted by `SOURCE`."""
    await ch.get_client().insert(
        "item_links",
        [
            {
                "org": org,
                "namespace": NS,
                "owner_uri": URI,
                "asserter": f"source:{SOURCE}",
                "relation": "mentions",
                "from_address": URI,
                "to_address": OTHER,
                "from_key": 1,
                "to_key": 2,
                "basis": "stated",
                "authority": "lead",
                "attributes": {},
                "asserted_revision": 1,
                "asserted_at": at,
                "actor": "agent:deriver",
                "source_class": "derived",
                "version": version,
            }
        ],
        settings={"async_insert": 0},
    )


@pytest.mark.parametrize("retract", [False, True])
async def test_a_sources_retraction_leaves_the_rows_the_cutover_copies_of_mains(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, retract: bool
) -> None:
    """A source's records marked pending, or its items' links, facets and records retracted,
    a page of one item at a time, in both orgs: the same rows written, the cell's link
    tombstones alike."""
    monkeypatch.setattr(content_effects, "RECORD_PAGE", 1)
    orgs = await _orgs(shards)
    at = naive_utc_now_ms()
    for name in ("facets", "derivations"):
        await _both(orgs, _INSERTS[name], at)
    now_ns = time.time_ns()
    written = []
    for org, store in ((orgs.main, item_links), (orgs.shard, content_effects)):
        await _link(org, at, orgs.version)
        if retract:
            written.append(
                await store.retract_source_rows(
                    org,
                    NS,
                    SOURCE,
                    [f"source:{SOURCE}"],
                    actor="agent:remover",
                    now_ns=now_ns,
                    links_per_item=10,
                )
            )
        else:
            written.append(
                await store.mark_source_pending(
                    org, NS, SOURCE, actor="agent:remover", now_ns=now_ns
                )
            )
    tables = ("item_derivations", "document_facets", "document_facet_items")
    found = await _same(orgs, tables if retract else tables[:1], frozenset({"removed_at"}))
    [record] = found["item_derivations"]
    assert record["state"] == ("retracted" if retract else "pending")
    main_links, shard_links = await _cell_links(orgs.main), await _cell_links(orgs.shard)
    assert shard_links == main_links
    assert [r["removed"] for r in shard_links] == [int(retract)]
    assert written[1] == written[0]


async def test_a_row_of_an_address_with_no_document_refuses_the_call_before_any_row_lands(
    shards: Shards,
) -> None:
    orgs = await _orgs(shards)
    [row] = _parses(orgs.shard, orgs.version, naive_utc_now_ms())
    with pytest.raises(HeadMoved):
        await content_effects.insert_parses([row, {**row, "source_uri": "doc://kb/nowhere"}])
    assert await content_documents.stored_rows(orgs.shard, NS, "document_parses", [URI]) == []


@pytest.mark.parametrize(
    ("scope", "value"), [("user_id", "bo"), ("namespace", NS)], ids=["user", "namespace"]
)
async def test_an_effect_is_written_under_a_hold_a_quota_and_a_held_erasure_as_on_main(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, scope: str, value: str
) -> None:
    """Main's inserts refuse none of them, and a carry adds no document and no byte: a hold
    of the documents, an org past its documents and bytes limits and a user's or the
    namespace's erasure waiting on the hold leave the effect written as main writes it."""
    orgs = await _orgs(shards)
    monkeypatch.setattr(settings, "content_org_max_bytes", 1)
    monkeypatch.setattr(settings, "content_org_max_written_bytes_per_hour", 1)
    for org in (orgs.main, orgs.shard):
        org_quota.set_limit(org, org_quota.DOCUMENTS, 1)
        await _hold(org, Target("document", URI))
        await _erasure(org, scope, value)
        await ch.get_client().insert(
            "erasure_hold_waits",
            [
                {
                    "org": org,
                    "namespace": NS,
                    "erasure_id": uuid.uuid4(),
                    "source_uri": URI,
                    "user_id": value if scope == "user_id" else "",
                    "scope_type": scope,
                    "hold_ids": [1],
                    "state": "waiting",
                    "version": time.time_ns(),
                }
            ],
        )
    # Read as a write's quota check reads it: past every limit.
    state = content_quotas._of(orgs.shard)
    state.usage = Usage(documents=2, stored_bytes=10**9, written_bytes=10**9)
    state.due = time.monotonic() + 3600
    await _both(orgs, _INSERTS["parses"], naive_utc_now_ms())
    await _same(orgs, ("document_parses",))


async def test_an_effect_in_a_namespace_an_erasure_is_dropping_is_refused(
    shards: Shards,
) -> None:
    """Refused as a writer's take refuses it; main's store has no such state."""
    orgs = await _orgs(shards)
    async with content_directory.writing() as w:
        await content_directory.set_state(w, orgs.shard, NS, "dropping")
    content_directory.forget(orgs.shard)
    with pytest.raises(ErasureRunningError):
        await content_effects.insert_parses(_parses(orgs.shard, orgs.version, naive_utc_now_ms()))
