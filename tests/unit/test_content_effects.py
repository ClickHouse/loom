"""`content_effects`, the effects' shard writes, over fakes of the namespace's shards: each
insert hands its rows to the writers as the cutover hands main's rows to a shard, onto the
version the cutover would place them under, one batch per namespace, with the rows main's
views copy; a row of an ended version or of a document with none refuses the call before
anything is sent; each rewrite carries again only the rows main's statement rewrites, and
each delete is sent to the document's shard. The batch log and a forward to another
process carry every value a carried row holds: a dataset's number and a turn's unknown
confidence."""

from __future__ import annotations

import functools
import json
import math
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, NamedTuple

import httpx
import pytest

from server.core import content_directory
from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange
from server.knowledge.app import (
    content_documents,
    content_effects,
    content_writer,
    writer_client,
    writer_listener,
)
from server.knowledge.app.content_documents import Carried, Stored, Versions
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store import datasets, item_links, pg_jobs, shard_carried
from server.knowledge.store.discussion_turns import turn_row
from server.knowledge.store.document_marks import EVENTS
from server.knowledge.store.pg_datasets import JobErased
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved
from server.settings import settings
from tests.unit import schema_ddl

DIRECTORY = Directory(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 0, 1),),
    state="active",
    generation=3,
    writer_buckets=1,
    models=("m",),
)


@dataclass
class Shards:
    """What the fakes answer and what they were sent: each document's versions, each
    (content_version, revision), the state of each ended one, the stored rows by table, the
    refusals by document, each batch of carries by namespace and each statement sent to a
    shard, by its function's name."""

    versions: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    ended: dict[tuple[str, int], str] = field(default_factory=dict)
    stored: dict[str, list[Stored]] = field(default_factory=dict)
    refused: dict[str, Exception] = field(default_factory=dict)
    sent: list[tuple[str, dict[tuple[str, int], Carried]]] = field(default_factory=list)
    statements: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    def rows(self, table: str) -> list[tuple[str, int, Mapping[str, Any]]]:
        return [
            (uri, version, r)
            for _, batch in self.sent
            for (uri, version), tables in batch.items()
            for r in tables.get(table, ())
        ]


class _Readable:
    """`content_documents.Readable` over the fakes: every stored row is readable."""

    def __init__(self, found: Shards) -> None:
        self.entry = DIRECTORY
        self.found = found

    def opened(self, table: str, rows: Sequence[Mapping[str, Any]]) -> list[Stored]:
        return [Stored.of(r) for r in rows]

    async def read(self, table: str, uris: Sequence[str], read: Any) -> list[Stored]:
        return self.opened(table, await read(object(), [content_seal.doc_address(u) for u in uris]))

    async def rows(self, table: str, uris: Sequence[str]) -> list[Stored]:
        return [s for s in self.found.stored.get(table, []) if s.source_uri in uris]


@pytest.fixture
def shards(monkeypatch: pytest.MonkeyPatch) -> Shards:
    found = Shards()

    async def versions(org: str, namespace: str, uris: Sequence[str]) -> Versions:
        return Versions(
            placed={u: found.versions.get(u, []) for u in uris},
            ended={k: state for k, state in found.ended.items() if k[0] in uris},
            writers={
                (u, v): {"agent": "-", "user_id": f"writer-{v}", "session_id": "-"}
                for u in uris
                for v, _ in found.versions.get(u, [])
            },
        )

    async def carry_many(
        org: str, namespace: str, rows: Mapping[tuple[str, int], Carried]
    ) -> dict[str, Exception]:
        found.sent.append(
            (namespace, {k: {t: list(r) for t, r in v.items()} for k, v in rows.items()})
        )
        return {uri: e for uri, e in found.refused.items() if any(u == uri for u, _ in rows)}

    async def readable(org: str, namespace: str, uris: Sequence[str]) -> _Readable:
        return _Readable(found)

    async def stored_rows(
        org: str, namespace: str, table: str, uris: Sequence[str]
    ) -> list[Stored]:
        return await _Readable(found).rows(table, uris)

    async def hmacs(org: str) -> Any:
        return lambda values: [f"hmac:{v}" for v in values]

    async def entry_of(org: str, namespace: str) -> Directory:
        return DIRECTORY

    async def client(_shard: int) -> object:
        return object()

    def sent(name: str) -> Any:
        async def statement(_c: object, *args: Any, **kw: Any) -> None:
            found.statements.append((name, (*args, *kw.values())))

        return statement

    monkeypatch.setattr(content_documents, "versions", versions)
    monkeypatch.setattr(content_documents, "carry_many", carry_many)
    monkeypatch.setattr(content_documents, "readable", readable)
    monkeypatch.setattr(content_documents, "stored_rows", stored_rows)
    monkeypatch.setattr(content_documents, "entry_of", entry_of)
    monkeypatch.setattr(content_effects, "_hmacs", hmacs)
    monkeypatch.setattr(content_directory, "writer_client", client)
    for name in ("drop_absent", "drop_superseded", "drop_snapshot"):
        monkeypatch.setattr(shard_carried, name, sent(name))
    return found


# A section as a parse writes it, in its column's element order.
SECTION = ("s1", ["Intro"], 0, 1, 0, 5, "body", "intro", "tree", "tokens")
# The same section as a cell read answers it.
SECTION_READ = {
    "key": "s1",
    "path": ["Intro"],
    "ordinal": 0,
    "depth": 1,
    "start": 0,
    "end": 5,
    "body_sha256": "body",
    "anchor_id": "intro",
    "subtree_sha256": "tree",
    "token_sha256": "tokens",
}


def _parse(uri: str, doc_version: int, namespace: str = "team") -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": namespace,
        "source_uri": uri,
        "doc_version": doc_version,
        "revision": 1,
        "version": 1,
        **dict.fromkeys(
            (
                "scope_ref",
                "sections",
                "properties",
                "properties_skipped",
                "fm_links",
                "anchor_warnings",
                "link_warnings",
                "md_links",
            ),
            "",
        ),
        "sections": [SECTION],
        "fm_links": [],
        "md_links": [],
    }


async def test_rows_go_onto_the_version_the_cutover_places_them_one_batch_a_namespace(
    shards: Shards,
) -> None:
    """Fails on main, which has no `content_effects`: a row goes onto the version its
    `doc_version` names, one that names none onto the newest at its revision, else the
    newest, as the cutover places it, its sealed columns plain under their `_enc` names, a
    namespace's rows in one batch."""
    shards.versions = {"doc://a": [(5, 1), (9, 2)], "doc://b": [(4, 1), (6, 1)]}
    await content_effects.insert_parses(
        [_parse("doc://a", 5), _parse("doc://b", 4), _parse("doc://a", 9, namespace="other")]
    )
    assert [ns for ns, _ in shards.sent] == ["team", "other"]
    placed = [(uri, version) for uri, version, _ in shards.rows("document_parses")]
    assert placed == [("doc://a", 5), ("doc://b", 4), ("doc://a", 9)]
    [(_, _, row), *_] = shards.rows("document_parses")
    assert row["sections_enc"] == [SECTION_READ] and "sections" not in row
    assert "org" not in row and "namespace" not in row
    await content_effects.insert_marks(
        EVENTS, [_unnamed("doc://a", 1), _unnamed("doc://b", 1), _unnamed("doc://b", 3)]
    )
    placed = [(uri, version) for uri, version, _ in shards.rows("document_mark_events")]
    assert placed == [("doc://a", 5), ("doc://b", 6), ("doc://b", 6)]


async def test_a_named_tuple_goes_as_a_cell_read_answers_it(shards: Shards) -> None:
    """The cutover seals the elements of a named-tuple column as the cell read answers
    them, a mapping of their names; a writer's positional element goes the same way, and
    one already a mapping as it is."""
    shards.versions = {"doc://a": [(5, 1)]}
    link = ("s1", 3, "[b](b)", "team", "doc://b", "")
    row = {
        **_parse("doc://a", 5),
        "sections": [SECTION, SECTION_READ],
        "fm_links": [("derived_from", "doc://b")],
        "md_links": [link],
    }
    await content_effects.insert_parses([row])
    [(_, _, sent)] = shards.rows("document_parses")
    assert sent["sections_enc"] == [SECTION_READ, SECTION_READ]
    assert sent["fm_links_enc"] == [{"kind": "derived_from", "address": "doc://b"}]
    assert sent["md_links_enc"] == [
        dict(zip(content_effects._NAMED_TUPLES["document_parses", "md_links"], link, strict=True))
    ]


def _element_names(column_type: str) -> tuple[str, ...]:
    """The element names of an `Array(Tuple(name type, ...))` column type."""
    inner = column_type[len("Array(Tuple(") : column_type.rindex("))")]
    names, depth, start = [], 0, 0
    for i, ch in enumerate(inner + ","):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            names.append(inner[start:i].split()[0])
            start = i + 1
    return tuple(names)


def test_each_named_tuple_column_names_its_elements_as_the_cell_schema_does() -> None:
    found = {
        (table, c): _element_names(schema_ddl.columns(table)[c])
        for table, sealed in cc.SEALED_COLUMNS.items()
        for c in sealed
        if schema_ddl.columns(table)[c].startswith("Array(Tuple(")
    }
    assert found == content_effects._NAMED_TUPLES


@pytest.mark.parametrize(
    ("view", "columns", "source", "where"),
    [
        (
            "document_link_targets_mv",
            content_effects._LINK_TARGET_COLUMNS,
            "document_links",
            "WHERE target_key != 0",
        ),
        ("document_facet_items_mv", content_effects._FACET_ITEM_COLUMNS, "document_facets", ""),
    ],
)
def test_a_views_copy_takes_the_columns_and_rows_the_cell_view_copies(
    view: str, columns: tuple[str, ...], source: str, where: str
) -> None:
    """Fails when a view of the cell schema copies a column, or filters its rows, otherwise
    than the shard write that writes its copy."""
    assert tuple(schema_ddl.column_names(view)) == columns
    select = " ".join(schema_ddl.view_select(view).split())
    assert select == f"SELECT {', '.join(columns)} FROM loom.{source} {where}".strip()


async def test_a_document_with_no_version_refuses_the_call_before_anything_is_sent(
    shards: Shards,
) -> None:
    shards.versions = {"doc://a": [(5, 1)]}
    with pytest.raises(HeadMoved):
        await content_effects.insert_parses(
            [_parse("doc://a", 5), _parse("doc://a", 5, namespace="other"), _parse("doc://gone", 3)]
        )
    assert shards.sent == []


@pytest.mark.parametrize(
    ("state", "error"),
    [("taken_back", HeadMoved), ("withdrawn", HeadMoved), ("erased", DocumentErased)],
)
async def test_a_row_naming_an_ended_version_is_refused_not_placed_on_another(
    shards: Shards, state: str, error: type[Exception]
) -> None:
    """Fails when an ended version is left out of the placing: the row goes onto version 5,
    the newest left, where a catalog row keyed by version would replace version 5's own."""
    shards.versions = {"doc://a": [(5, 1), (9, 2)]}
    shards.ended = {("doc://a", 9): state}
    with pytest.raises(error):
        await content_effects.insert_parses([_parse("doc://a", 9)])
    assert shards.sent == []


async def test_a_row_naming_no_version_goes_onto_one_that_did_not_end(shards: Shards) -> None:
    """Fails where an ended version at the row's revision refuses it: version 5 is live at
    the revision of the withdrawn version 9, as a metadata edit and a recheck keep the
    revision and a batch that did not land leaves a withdrawn head."""
    shards.versions = {"doc://a": [(5, 1), (9, 1)]}
    shards.ended = {("doc://a", 9): "withdrawn"}
    await content_effects.insert_marks(EVENTS, [_unnamed("doc://a", 1), _unnamed("doc://a", 4)])
    placed = [(uri, version) for uri, version, _ in shards.rows("document_mark_events")]
    assert placed == [("doc://a", 5), ("doc://a", 5)]


async def test_a_row_naming_a_version_not_written_yet_is_refused_not_placed_on_another(
    shards: Shards,
) -> None:
    """Fails where a parse of version 9, not written yet, goes onto version 5 by its
    revision or as the newest: a re-ingest's catalog row would replace version 5's own."""
    shards.versions = {"doc://a": [(5, 1)]}
    with pytest.raises(HeadMoved):
        await content_effects.insert_parses([{**_parse("doc://a", 9), "revision": 2}])
    with pytest.raises(HeadMoved):
        await content_effects.insert_parses([_parse("doc://a", 9)])
    assert shards.sent == []


def _unnamed(uri: str, revision: int) -> dict[str, Any]:
    """A row of `uri` at `revision` that names no version."""
    row = {**_parse(uri, 0), "revision": revision}
    del row["doc_version"]
    return row


async def test_a_refusal_of_the_writer_is_raised_once_the_batch_answered(shards: Shards) -> None:
    shards.versions = {"doc://a": [(5, 1)], "doc://b": [(6, 1)]}
    shards.refused = {"doc://b": DocumentErased()}
    with pytest.raises(DocumentErased):
        await content_effects.insert_parses([_parse("doc://a", 5), _parse("doc://b", 6)])
    assert len(shards.rows("document_parses")) == 2


def _link(uri: str, target_key: int) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "source_uri": uri,
        "kind": "derived_from",
        "edge_id": uuid.uuid4(),
        "target_namespace": "team" if target_key else "",
        "target_key": target_key,
        "target_uri": "doc://t" if target_key else "",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "",
        "target_user_id": "",
        "tombstoned_at": None,
        "declared_by": "field",
        "version": 3,
    }


async def test_a_links_reverse_row_is_written_for_an_edge_that_names_a_target(
    shards: Shards,
) -> None:
    shards.versions = {"doc://a": [(5, 1)]}
    named, scrubbed = _link("doc://a", 42), _link("doc://a", 0)
    await content_effects.insert_links([named, scrubbed])
    assert len(shards.rows("document_links")) == 2
    [(_, _, target)] = shards.rows("document_link_targets")
    assert target["edge_id"] == named["edge_id"] and target["target_key"] == 42
    assert "target_uri" not in target and "declared_by" not in target


def _facet(value: str, value_type: str) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "source_uri": "doc://a",
        "field": "owner",
        "value": value,
        "value_type": value_type,
        "value_number": 0.0,
        "source_name": "rules",
        "rule_id": "r",
        "revision": 1,
        "explain": "{}",
        "removed": 0,
        "version": 3,
        "label_set_id": 4,
        "reach_removed": ["x"],
    }


async def test_a_facets_item_copy_is_written_and_a_text_value_keyed_as_the_cutover_keys_it(
    shards: Shards,
) -> None:
    shards.versions = {"doc://a": [(5, 1)]}
    await content_effects.insert_facets([_facet("ana", "person"), _facet("3", "number")])
    facets = [r for _, _, r in shards.rows("document_facets")]
    items = [r for _, _, r in shards.rows("document_facet_items")]
    assert [(r["value"], r["value_enc"]) for r in facets] == [("hmac:ana", "ana"), ("3", "3")]
    assert [(r["value"], r["value_enc"]) for r in items] == [("hmac:ana", "ana"), ("3", "3")]
    # A shard keeps no label column on either table: the head carries it.
    assert all("label_set_id" not in r and "reach_removed" not in r for r in facets + items)


async def test_each_mark_table_goes_to_its_shard_table(shards: Shards) -> None:
    shards.versions = {"doc://a": [(5, 1), (8, 2)]}
    event = {"org": "acme", "namespace": "team", "source_uri": "doc://a", "mark_id": "m"}
    await content_effects.insert_marks(EVENTS, [event])
    # A mark event names no version: it goes onto the document's newest.
    assert [(u, v) for u, v, _ in shards.rows("document_mark_events")] == [("doc://a", 8)]


async def test_held_rows_take_a_version_past_every_one_the_namespaces_shards_hold(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def newest(_c: object, org_id: int, ns_id: int) -> int:
        return 2**62

    monkeypatch.setattr(shard_carried, "newest_held_version", newest)
    shards.versions = {"doc://a": [(5, 1)]}
    held = {
        "org": "acme",
        "namespace": "team",
        "source_uri": "doc://a",
        "match_hmac": "h",
        "revision": 1,
        "preview": "a *** b",
    }
    version = await content_effects.insert_held([held])
    assert version == 2**62 + 2
    [(_, _, row)] = shards.rows("knowledge_held_items")
    assert row["version"] == version and row["preview_enc"] == "a *** b"
    assert await content_effects.insert_held([]) == 0


async def test_a_catalog_write_of_an_erased_job_raises_and_writes_nothing(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def get(org: str, namespace: str, ingestion_id: str) -> None:
        return None

    monkeypatch.setattr(pg_jobs, "get", get)
    row = {"org": "acme", "namespace": "team", "source_uri": "doc://a", "doc_version": 5}
    with pytest.raises(JobErased):
        await content_effects.insert_catalog([row], job=("acme", "team", "job-1"))
    assert shards.sent == []


def _stored(uri: str, at: int, **row: Any) -> Stored:
    return Stored(uri, at, {"source_uri": uri, **row})


def _map(uri: str, at: int, revision: int, topic: str) -> dict[str, Any]:
    return {
        "doc_key": content_seal.doc_address(uri),
        "content_version": at,
        "source_uri": uri,
        "revision": revision,
        "recording_link_enc": "",
        "topic_enc": topic,
        "version": 3,
    }


@pytest.fixture
def maps(monkeypatch: pytest.MonkeyPatch) -> list[tuple[bytes, int]]:
    """The turn maps the shard holds; the keys each read asked for."""
    stored = [_map("doc://a", 5, 1, "t"), _map("doc://a", 9, 2, "u"), _map("doc://b", 4, 1, "v")]
    asked: list[tuple[bytes, int]] = []

    async def turn_maps(
        _c: object, org_id: int, ns_id: int, keys: Sequence[tuple[bytes, int]]
    ) -> list[dict[str, Any]]:
        asked.extend(keys)
        return [m for m in stored if (m["doc_key"], m["revision"]) in set(keys)]

    monkeypatch.setattr(shard_carried, "turn_maps", turn_maps)
    return asked


async def test_a_links_new_version_reads_and_rewrites_only_the_map_at_its_revision(
    shards: Shards, maps: list[tuple[bytes, int]]
) -> None:
    await content_effects.set_link("acme", "team", "doc://a", 2, "https://rec", version=10)
    assert maps == [(content_seal.doc_address("doc://a"), 2)]
    [(uri, version, row)] = shards.rows("discussion_turns")
    assert (uri, version) == ("doc://a", 9)
    assert row == {
        "source_uri": "doc://a",
        "revision": 2,
        "recording_link_enc": "https://rec",
        "topic_enc": "u",
        "version": 10,
    }


async def test_blanked_links_are_new_versions_of_every_map_at_the_keys_in_one_batch(
    shards: Shards, maps: list[tuple[bytes, int]]
) -> None:
    """Fails on a build with no twin of `discussion_turns.blank_links`."""
    keys = [("doc://a", 1), ("doc://b", 1), ("doc://a", 7)]
    await content_effects.blank_links("acme", "team", keys, version=12)
    [(_, batch)] = shards.sent
    assert sorted(batch) == [("doc://a", 5), ("doc://b", 4)]
    rows = [r for _, _, r in shards.rows("discussion_turns")]
    assert {(r["recording_link_enc"], r["version"]) for r in rows} == {("", 12)}


def _held(ref: str, **row: Any) -> Stored:
    base = {
        "match_hmac": ref,
        "placeholder_ref": ref,
        "state": "held",
        "removed": 0,
        "preview_enc": f"preview of {ref}",
        "sealed_span": "sealed",
        "char_starts": [3],
        "label_carried": 1,
        "label_set_id": 4,
        "reach_removed": ["x"],
        "version": 7,
    }
    return _stored("doc://a", 5, **{**base, **row})


async def test_a_relabel_moves_the_held_rows_of_the_documents_label_alone(
    shards: Shards,
) -> None:
    shards.stored["knowledge_held_items"] = [
        _held("a"),
        _held("other-set", label_set_id=8),
        _held("more-removed", reach_removed=["x", "y"]),
        _held("older-build", label_carried=0),
        _held("gone", removed=1),
    ]
    was = {"label_set_id": 4, "reach_removed": ["x"]}
    label = {"label_set_id": 9, "reach_removed": []}
    await content_effects.relabel_held("acme", "team", "doc://a", was=was, label=label)
    [(_, version, row)] = shards.rows("knowledge_held_items")
    assert version == 5 and row["match_hmac"] == "a"
    assert (row["label_set_id"], row["reach_removed"], row["label_carried"]) == (9, [], 1)
    assert row["version"] == 8


async def test_a_dropped_values_held_rows_are_deleted_on_the_documents_shard(
    shards: Shards,
) -> None:
    """Fails where a shard keeps the dropped value's rows, sealed span and preview included,
    behind a tombstone."""
    await content_effects.retire_absent("acme", "team", {"doc://a": ["kept"], "doc://b": []})
    a, b = content_seal.doc_address("doc://a"), content_seal.doc_address("doc://b")
    assert shards.statements == [("drop_absent", (7, 11, {a: ["kept"], b: []}))]
    assert shards.sent == []


async def test_a_purged_values_older_versions_are_deleted_on_the_documents_shard(
    shards: Shards,
) -> None:
    await content_effects.drop_superseded("acme", "team", "doc://a", "h", 40)
    a = content_seal.doc_address("doc://a")
    assert shards.statements == [("drop_superseded", (7, 11, a, "h", 40))]


async def test_a_decision_below_its_floor_is_carried_onto_the_floors_version_with_no_text(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails on a build with no twin of `held_items.carry_decisions`: the retired-version
    purge would take the decision with its version."""
    monkeypatch.setattr("server.knowledge.app.content_effects.time.time_ns", lambda: 100)
    shards.versions = {"doc://a": [(5, 1), (9, 3)]}
    shards.stored["knowledge_held_items"] = [
        _held("released", state="released", revision=1),
        _held("purged", state="purged", revision=2, version=500),
        _held("held", revision=1),
        _held("gone", state="released", revision=1, removed=1),
        _held("at-floor", state="released", revision=3),
    ]
    await content_effects.carry_decisions("acme", "team", {"doc://a": 3})
    carried = {r["match_hmac"]: (v, r) for _, v, r in shards.rows("knowledge_held_items")}
    assert sorted(carried) == ["purged", "released"]
    for version, row in carried.values():
        assert (version, row["revision"], row["user_id"]) == (9, 3, "writer-9")
        assert (row["preview_enc"], row["sealed_span"], row["char_starts"]) == ("", "", [])
    assert (carried["released"][1]["version"], carried["purged"][1]["version"]) == (100, 501)
    shards.sent.clear()
    await content_effects.carry_decisions("acme", "team", {"doc://a": 1})
    assert shards.sent == []


async def test_a_moved_snapshot_is_its_rows_in_the_target_a_page_a_batch(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails where the copy reads every dataset row of the document and carries the
    snapshot in one batch. The copy's version in the target is written first, and the rows
    name it."""
    shards.versions = {"doc://a": [(12, 1)]}
    a = content_seal.doc_address("doc://a")
    snap = {"doc_key": a, "content_version": 5, "source_uri": "doc://a", "dataset_id": "sales"}
    stored = [
        {**snap, "snapshot_id": 3, "doc_version": 5, "row_id": n, "n1": Decimal("1.5")}
        for n in range(3)
    ]
    asked: list[tuple[Any, ...]] = []

    async def snapshot_rows(
        _c: object, org_id: int, ns_id: int, doc_key: bytes, snapshot: Any, **kw: Any
    ) -> list[dict[str, Any]]:
        asked.append((doc_key, snapshot, kw["after"]))
        past = [r for r in stored if (r["content_version"], r["row_id"]) > kw["after"]]
        return past[: kw["limit"]]

    monkeypatch.setattr(shard_carried, "snapshot_rows", snapshot_rows)
    monkeypatch.setattr(content_effects, "SNAPSHOT_PAGE", 2)
    catalog = {
        "org": "acme",
        "namespace": "team",
        "source_uri": "doc://a",
        "dataset_id": "sales",
        "snapshot_id": 3,
    }
    copied = await content_effects.copy_snapshot(
        catalog, namespace="there", snapshot_id=30, doc_version=12, actor="user:ana"
    )
    assert copied
    assert asked == [(a, ("sales", 3), (0, 0)), (a, ("sales", 3), (5, 1))]
    assert [len(batch[("doc://a", 12)]["dataset_rows"]) for _, batch in shards.sent] == [2, 1]
    assert {ns for ns, _ in shards.sent} == {"there"}
    rows = [r for _, _, r in shards.rows("dataset_rows")]
    assert [r["row_id"] for r in rows] == [0, 1, 2]
    assert {(r["snapshot_id"], r["doc_version"], r["actor"]) for r in rows} == {
        (30, 12, "user:ana")
    }
    shards.refused = {"doc://a": HeadMoved("doc://a")}
    assert not await content_effects.copy_snapshot(
        catalog, namespace="there", snapshot_id=30, doc_version=12, actor="user:ana"
    )


async def test_a_snapshots_rows_go_a_page_a_batch_and_never_in_a_commit(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails where one batch takes more of a snapshot than main inserts a statement, or a
    commit carries a snapshot's rows with its document's text."""
    shards.versions = {"doc://a": [(5, 1)]}
    monkeypatch.setattr(content_effects, "SNAPSHOT_PAGE", 2)
    rows = [
        {
            "org": "acme",
            "namespace": "team",
            "source_uri": "doc://a",
            "doc_version": 5,
            "dataset_id": "sales",
            "snapshot_id": 3,
            "row_id": n,
        }
        for n in range(3)
    ]
    with pytest.raises(ValueError):
        await content_effects.insert_dataset_rows(rows)
    with pytest.raises(ValueError):
        await content_effects.carried_rows({"dataset_rows": rows[:1]})
    assert shards.sent == []
    await content_effects.insert_dataset_rows(rows[:2])
    assert [(uri, v) for uri, v, _ in shards.rows("dataset_rows")] == [("doc://a", 5)] * 2


def _record(uri: str, state: str, version: int = 5) -> dict[str, Any]:
    return {
        "doc_key": content_seal.doc_address(uri),
        "content_version": 5,
        "org_id": 7,
        "ns_id": 11,
        "source_uri": uri,
        "source_name": "rules",
        "state": state,
        "actor": "",
        "version": version,
    }


async def test_a_retraction_marks_records_pending_then_tombstones_a_page_at_a_time(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails on main: the `current` records go `pending` first; each page's links and
    aliases are tombstoned on the cell with its records' versions, its live facets on the
    shard with their copies, and its records still `pending` go `retracted`."""
    records = {"doc://a": _record("doc://a", "current"), "doc://b": _record("doc://b", "pending")}
    cells: list[dict[str, int]] = []

    async def source_records(
        _c: object, org_id: int, ns_id: int, src: str, states: Sequence[str], **kw: Any
    ) -> list[dict[str, Any]]:
        found = sorted(
            (r for r in records.values() if r["state"] in states), key=lambda r: r["doc_key"]
        )
        return [r for r in found if r["doc_key"] > kw["after"]][: kw["limit"]]

    async def retract_owned(org: str, ns: str, owners: dict[str, int], *a: Any, **kw: Any) -> int:
        cells.append(dict(owners))
        return 3

    monkeypatch.setattr(shard_carried, "source_records", source_records)
    monkeypatch.setattr(item_links, "retract_owned", retract_owned)
    monkeypatch.setattr(content_effects, "RECORD_PAGE", 1)

    async def carry_many(
        org: str, namespace: str, rows: Mapping[tuple[str, int], Carried]
    ) -> dict[str, Exception]:
        shards.sent.append(
            (namespace, {k: {t: list(r) for t, r in v.items()} for k, v in rows.items()})
        )
        for tables in rows.values():
            for r in tables.get("item_derivations", ()):
                records[str(r["source_uri"])] = {**records[str(r["source_uri"])], **r}
        return {}

    monkeypatch.setattr(content_documents, "carry_many", carry_many)

    class Records(_Readable):
        async def rows(self, table: str, uris: Sequence[str]) -> list[Stored]:
            if table == "item_derivations":
                return [Stored.of(r) for u, r in records.items() if u in uris]
            live = _stored("doc://a", 5, field="owner", value="v", removed=0, version=2)
            return [live] if "doc://a" in uris else []

    async def readable(org: str, ns: str, uris: Sequence[str]) -> Records:
        return Records(shards)

    monkeypatch.setattr(content_documents, "readable", readable)
    written = await content_effects.retract_source_rows(
        "acme", "team", "rules", ["rules:"], actor="user:op", now_ns=100, links_per_item=10
    )
    assert [r["state"] for r in records.values()] == ["retracted", "retracted"]
    # Each page's owners with their records' versions, the one marked pending past now_ns.
    assert sorted(cells, key=str) == sorted([{"doc://a": 100}, {"doc://b": 5}], key=str)
    tombstones = [r for _, _, r in shards.rows("document_facets")]
    assert [(r["removed"], r["actor"], r["version"]) for r in tombstones] == [(1, "user:op", 100)]
    assert len(shards.rows("document_facet_items")) == 1
    # A record pending, a page's cell rows, its facet and its copy, its record retracted.
    assert written == 1 + (3 + 3) + (3 + 1)


async def test_a_replaced_snapshot_is_deleted_on_its_documents_shard(shards: Shards) -> None:
    """Fails where a replaced snapshot's rows stay under the live version."""
    catalog = {"org": "acme", "namespace": "team", "source_uri": "doc://a"}
    await content_effects.forget_snapshot({**catalog, "dataset_id": "sales", "snapshot_id": 3})
    a = content_seal.doc_address("doc://a")
    assert shards.statements == [("drop_snapshot", (7, 11, a, ("sales", 3)))]


class _Recorder:
    """A shard's writer client that records each statement and its parameters."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Mapping[str, Any]]] = []

    async def query_all(self, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return []

    async def query_one(self, sql: str, params: Mapping[str, Any]) -> None:
        self.sent.append((sql, params))

    async def execute(self, sql: str, params: Mapping[str, Any], **_: Any) -> None:
        self.sent.append((sql, params))


async def test_each_shard_statement_binds_every_parameter_it_names() -> None:
    """Fails where a statement is formatted over its own parameters' braces."""
    c: Any = _Recorder()
    key = content_seal.doc_address("doc://a")
    await shard_carried.document_rows(c, "document_anchors", 7, 11, [key])
    await shard_carried.document_rows(c, "dataset_rows", 7, 11, [key])
    await shard_carried.turn_maps(c, 7, 11, [(key, 1)])
    await shard_carried.snapshot_rows(c, 7, 11, key, ("sales", 3), after=(0, 0), limit=10)
    await shard_carried.source_records(c, 7, 11, "wiki", ["current"], after=b"", limit=10)
    await shard_carried.newest_held_version(c, 7, 11)
    await shard_carried.drop_superseded(c, 7, 11, key, "h", 40)
    await shard_carried.drop_absent(c, 7, 11, {key: ["kept"]})
    await shard_carried.drop_snapshot(c, 7, 11, key, ("sales", 3))
    assert len(c.sent) == 9
    for sql, params in c.sent:
        assert set(re.findall(r"\{(\w+):", sql)) == set(params), sql
    assert "FROM document_anchors FINAL WHERE" in c.sent[0][0]
    assert "FROM dataset_rows WHERE" in c.sent[1][0]


async def test_nothing_is_sent_for_no_rows(shards: Shards, maps: list[Any]) -> None:
    await content_effects.insert_parses([])
    await content_effects.write_turn_maps([])
    await content_effects.set_link("acme", "team", "doc://none", 1, "https://rec", version=2)
    await content_effects.blank_links("acme", "team", [], version=2)
    label = {"label_set_id": 4, "reach_removed": []}
    await content_effects.relabel_held("acme", "team", "doc://none", was=label, label=label)
    await content_effects.retire_absent("acme", "team", {})
    assert shards.sent == [] and shards.statements == []
    assert await content_effects.carried_rows({}) == {}


def test_a_sealed_column_opens_at_the_place_it_was_sealed_at() -> None:
    key = content_seal.new_document_key()
    row = {
        "doc_key": content_seal.doc_address("doc://a"),
        "content_version": 5,
        "revision": 2,
        "topic_enc": {"t": "plan"},
        "recording_link_enc": "",
    }
    sealed = cb.seal_carried("discussion_turns", row, key, 7, 11)
    assert sealed["topic_enc"] != row["topic_enc"]
    assert cb.unseal_carried("discussion_turns", sealed, key, 7, 11) == {
        **row,
        "recording_link_enc": "",
    }
    moved = {**sealed, "revision": 3}
    with pytest.raises(content_seal.SealBroken):
        cb.unseal_carried("discussion_turns", moved, key, 7, 11)


async def test_rows_before_their_document_are_built_for_its_commit_a_held_row_at_a_new_version(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def newest(_c: object, org_id: int, ns_id: int) -> int:
        return 2**62

    monkeypatch.setattr(shard_carried, "newest_held_version", newest)
    held = {"org": "acme", "namespace": "team", "source_uri": "doc://a", "preview": "a *** b"}
    built = await content_effects.carried_rows(
        {"knowledge_held_items": [held], "document_parses": [_parse("doc://b", 5)]}
    )
    assert sorted(built) == ["doc://a", "doc://b"]
    [row] = built["doc://a"]["knowledge_held_items"]
    assert (row["preview_enc"], row["version"]) == ("a *** b", 2**62 + 2)
    [parse] = built["doc://b"]["document_parses"]
    assert parse["sections_enc"] == [SECTION_READ]
    assert shards.sent == []
    with pytest.raises(ValueError):
        await content_effects.carried_rows(
            {"document_parses": [_parse("doc://a", 5), _parse("doc://a", 5, namespace="other")]}
        )


class _Owner(NamedTuple):
    """A turn map's document row (`discussion_turns.MapOwner`)."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    source_uri: str
    revision: int
    doc_id: str


def _carried_rows() -> dict[str, tuple[dict[str, Any], ...]]:
    """A turn map with a turn of no confidence and a dataset row with a number, as a carry
    holds them."""
    turns = TurnMap(
        kind="chat",
        item_type="thread",
        item_time=None,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="plan",
        participants=(),
        turns=(Turn(1, "Ana", -1, None, None, None, 0, 5, "", None),),
        low_confidence=(),
        confidence_available=False,
    )
    owner = _Owner("acme", "team", "-", "-", "-", "doc://a", 1, str(uuid.uuid4()))
    turn = cc.carried_row(
        "discussion_turns", dict(turn_row(owner, turns, version=1)), lambda v: list(v)
    )
    catalog = {
        "org": "acme",
        "namespace": "team",
        "dataset_id": "sales",
        "snapshot_id": 1,
        "source_uri": "doc://a",
        "doc_version": 5,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "",
        "source_class": "",
    }
    values = {"row_id": 0, "s1": "north", "n1": Decimal("1.500000000")}
    row = datasets.slot_row(catalog, values, datetime(2026, 1, 1))
    return {"discussion_turns": (turn,), "dataset_rows": (row,)}


def test_the_batch_log_holds_a_number_and_an_unknown_confidence() -> None:
    """Fails where the batch log refuses a Decimal."""
    rows = _carried_rows()
    back = cb.rows_of(cb.payload(rows))
    assert back["dataset_rows"][0]["n1"] == Decimal("1.500000000")
    assert math.isnan(back["discussion_turns"][0]["turn_confidence"][0])
    # A forward's JSON holds no NaN: the confidence goes tagged.
    wire = json.dumps(
        cb.entry_to_wire(cb.Entry("doc://a", cb.Op.CARRY, content_version=5, rows=rows)),
        allow_nan=False,
    )
    assert math.isnan(
        cb.entry_from_wire(json.loads(wire)).rows["discussion_turns"][0]["turn_confidence"][0]
    )
    # Refused as a malformed body, as a bad value of any other tag is.
    with pytest.raises(ValueError):
        cb.rows_of('{"dataset_rows":[{"n1":{"dec":"a number"}}]}')


async def test_a_forwarded_carry_holds_a_number_and_an_unknown_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails where a forward's body holds a float that is not finite, which httpx's `json=`
    refuses, or holds no Decimal tag: the carry of a chat turn or a dataset row fails."""
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    got: list[cb.Entry] = []

    async def write(
        org: str, namespace: str, bucket: int, entries: list[cb.Entry], *, sync: bool
    ) -> list[None]:
        got.extend(entries)
        return [None] * len(entries)

    monkeypatch.setattr(content_writer, "write", write)
    monkeypatch.setattr(content_writer, "held_bucket", lambda *_a: object())
    transport = httpx.ASGITransport(app=writer_listener.listener_app())
    monkeypatch.setattr(
        "server.knowledge.app.writer_client.httpx.AsyncClient",
        functools.partial(httpx.AsyncClient, transport=transport),
    )
    carry = cb.Entry("doc://a", cb.Op.CARRY, content_version=5, rows=_carried_rows())
    assert await writer_client.forward("10.0.0.2:7", "acme", "team", 0, [carry], sync=True) == [
        None
    ]
    [entry] = got
    assert entry.rows["dataset_rows"][0]["n1"] == Decimal("1.500000000")
    assert math.isnan(entry.rows["discussion_turns"][0]["turn_confidence"][0])
