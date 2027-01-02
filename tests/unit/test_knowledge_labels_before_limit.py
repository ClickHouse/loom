"""Reads that cut their rows at a bound apply the caller's label condition, or what the
caller may see, before the bound, so a row the caller is not served takes none of its
places, and an answer, a count or a flag does not move with such rows. The bounded
statements run as real SQL on clickhouse-local:

- `knowledge.source.inspect`'s documents of a source whose newest copies carry a removal
  entry the caller does not hold;
- the anchors `knowledge.covering` and `memory.for_file` take of a file, where a hidden
  document's anchor is nearer than a readable one's;
- the documents `knowledge.source.locate` finds by their stored link, where a hidden
  document's older version sorts first;
- the gone label sets `namespace.worklist` lists under `label_item_gone`, where the sets
  kept for other people are found gone first.

A count that takes every copy goes only to a caller whose labels hide none: the documents a
removed source left under a name `knowledge.source.add` refuses, and those a Slack source's
opt-out confirm names.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import ShadowSet, ShadowSets
from server.core import ch, label_scope, naming
from server.core.errors import LoomServerError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
from server.knowledge.app import copy_freshness
from server.knowledge.app import sources as sources_app
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, source_tag
from server.knowledge.store import document_anchors
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import source_documents as source_documents_store
from server.knowledge.store import sources as sources_store
from server.memory.app import decision_owners, items_gone
from server.memory.app import labels as memory_labels
from server.memory.domain.worklist import Caller
from server.memory.store import label_item_upkeep as upkeep_store
from server.memory.store.label_item_upkeep import HeadRow
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_knowledge_source_slack import _added, _refusal, _update, _World
from tests.unit.test_knowledge_source_slack import (
    _chat_mined_by_default as _chat_mined_by_default,  # the fixture
)
from tests.unit.test_knowledge_source_slack import world as world  # the fixture
from tests.unit.test_knowledge_sources import _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

needs_ch = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "eng"
REMOVED = "legal#0:r"  # a removal entry the caller does not hold
# The caller's scope of the namespace: it leaves out a row that carries `REMOVED`.
LEAVES_OUT = LabelScope(targets=(NS,), unheld={NS: (REMOVED,)})
AT = datetime(2030, 1, 1)


def _scoped(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, noted: list[bool] | None = None
) -> None:
    """Every label scope the request takes is `scope`; `noted` logs, for each, whether the
    load notes what it lets in (`label_scope.noting`)."""

    async def scope_of(org: str, targets: Any) -> LabelScope:
        if noted is not None:
            noted.append(label_scope.noting())
        return scope

    monkeypatch.setattr(label_scope, "scope", scope_of)


# ---- knowledge.source.inspect's documents ----------------------------------------------

SOURCE = "wiki"


def _synced(first: int, n: int, *, removed: bool) -> str:
    """`n` documents the sync wrote under SOURCE's tag from the `first`th, each ingested a
    second after the one before, each carrying `REMOVED` when `removed`."""
    entries = f"['{REMOVED}']" if removed else "[]"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags, "
        "version, revision, actor, ingested_at, reach_removed) "
        f"SELECT '{ORG}', '{NS}', concat('https://wiki.example.com/', leftPad(toString(number), "
        f"4, '0')), 'Page', 'text', ['{source_tag(SOURCE)}'], 1, 1, '{SYNC_WORKER_ACTOR}', "
        f"toDateTime64('{AT:%Y-%m-%d %H:%M:%S}', 3) + number, {entries} "
        f"FROM numbers({first}, {n})"
    )


@needs_ch
async def test_inspect_lists_the_documents_the_caller_reads_past_hidden_newer_ones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """250 documents, the 200 newest carrying a removal the caller does not hold: inspect
    names the 50 the caller reads, newest first, rather than none."""
    local = KeptCH(tmp_path, ddl("documents"), _synced(0, 50, removed=False))
    local.create(_synced(50, 200, removed=True))
    monkeypatch.setattr(sources_store, "_default_client", lambda: local)
    monkeypatch.setattr(documents_repo, "_default_client", lambda: local)
    _scoped(monkeypatch, LEAVES_OUT)

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(copy_freshness, "served", served)
    src = cast(KnowledgeSource, SimpleNamespace(org=ORG, namespace=NS, name=SOURCE))
    listed = [str(d["source_uri"]) for d in await sources_app._served_documents(src)]
    assert listed == [f"https://wiki.example.com/{n:04}" for n in reversed(range(50))]


# ---- the anchors that cover a file -------------------------------------------------------

CNS = "acme-billing"
PATH = "src/billing.py"


def _document(uri: str, *, removed: bool) -> str:
    entries = f"['{REMOVED}']" if removed else "[]"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, revision, "
        f"actor, reach_removed) VALUES ('{ORG}', '{NS}', '{uri}', 'text', 1, 1, 'writer', "
        f"{entries})"
    )


def _anchor(uri: str, kind: str, qualified_name: str) -> str:
    return (
        "INSERT INTO loom.document_anchors (org, namespace, source_uri, anchor_key, "
        "section_key, kind, code_namespace, path, qualified_name, version) VALUES "
        f"('{ORG}', '{NS}', '{uri}', 'a1', 's', '{kind}', '{CNS}', '{PATH}', "
        f"'{qualified_name}', 1)"
    )


@needs_ch
async def test_the_covering_anchors_are_those_of_documents_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A hidden document's symbol anchor sorts before a readable one's file anchor: the
    read's one place goes to the readable document's anchor, and a plain scope reads both,
    nearest first. The scope is taken without noting what it lets in."""
    local = KeptCH(
        tmp_path,
        ddl("documents"),
        ddl("document_anchors"),
        _document("doc://hidden.md", removed=True),
        _document("doc://open.md", removed=False),
        _anchor("doc://hidden.md", "symbol", "charge"),
        _anchor("doc://open.md", "file", ""),
    )

    async def read(limit: int) -> list[str]:
        rows = await document_anchors.covering_candidates(
            ORG,
            CNS,
            paths=[PATH],
            points=[],
            files=[PATH],
            scope=[NS],
            limit=limit,
            ch=local,
        )
        return [str(r["source_uri"]) for r in rows]

    assert await read(2) == ["doc://hidden.md", "doc://open.md"]
    noted: list[bool] = []
    _scoped(monkeypatch, LEAVES_OUT, noted)
    assert await read(1) == ["doc://open.md"]
    # The read serves no document and no shadow row: its scope notes nothing on the reply.
    assert noted == [False]


# ---- the documents a stored link names --------------------------------------------------

LINK = "https://tracker.example.com/OPS-1"


def _linked(uri: str, version: int, month: int, *, removed: bool, retired: bool = False) -> str:
    """A version of the document at `uri` that stores LINK, ingested in `month` of AT's
    year, so each version stays in a partition of its own; `retired`, a deleted one."""
    entries = f"['{REMOVED}']" if removed else "[]"
    metadata = json.dumps({"source_link": LINK})  # the column `source_link` is read from
    superseded = f"'{AT.year}-{month:02}-01 00:00:00'" if retired else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, metadata, "
        "version, revision, actor, ingested_at, reach_removed, superseded_at) VALUES "
        f"('{ORG}', '{NS}', '{uri}', 'text', '{metadata}', {version}, {version}, 'writer', "
        f"'{AT.year}-{month:02}-01 00:00:00', {entries}, {superseded})"
    )


@needs_ch
async def test_the_documents_a_link_names_are_those_whose_head_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The document at the first address stores the link in a version the caller reads and
    in its newest row, which carries a removal the caller does not hold: the link's one
    place goes to the document at the next address, and a plain scope reads both."""
    local = KeptCH(
        tmp_path,
        ddl("documents"),
        _linked("doc://a.md", 1, 1, removed=False),
        _linked("doc://a.md", 2, 2, removed=True),
        _linked("doc://b.md", 1, 1, removed=False),
    )
    monkeypatch.setattr(source_documents_store, "get_client", lambda: local)

    async def read(per_link: int) -> list[str]:
        found = await source_documents_store.uris_by_link(ORG, NS, [LINK], per_link=per_link)
        return [uri for uri, _ in found]

    assert await read(2) == ["doc://a.md", "doc://b.md"]
    _scoped(monkeypatch, LEAVES_OUT)
    assert await read(1) == ["doc://b.md"]


@needs_ch
async def test_a_withheld_source_s_live_copies_take_no_place_in_a_link_s_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two live copies of a worker source past its bound and a retired one store the link
    at addresses before a readable document's: under the withhold's term the live copies
    take no place, the retired one keeps its own, and the readable document is read."""
    source_id = "00000000-0000-0000-0000-00000000000a"
    live = [assigned_uri(source_id, n) for n in ("a", "b")]
    retired = assigned_uri(source_id, "c")
    local = KeptCH(
        tmp_path,
        ddl("documents"),
        *(_linked(uri, 1, 1, removed=False) for uri in live),
        _linked(retired, 1, 1, removed=False, retired=True),
        _linked("zz://open.md", 1, 1, removed=False),
    )
    monkeypatch.setattr(source_documents_store, "get_client", lambda: local)
    held = copy_freshness.Withheld(pairs=frozenset({(NS, source_id)}))

    async def read(served: Any) -> list[str]:
        found = await source_documents_store.uris_by_link(
            ORG, NS, [LINK], per_link=2, served=served
        )
        return [uri for uri, _ in found]

    assert await read(None) == sorted([*live, retired])[:2]
    assert await read(held.sql) == sorted([retired, "zz://open.md"])


# ---- the worklist's gone label sets ------------------------------------------------------

SHADOW = naming.shadow_of(NS)


def _gone_world(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sets: dict[int, tuple[str, ...]]
) -> None:
    """The shadow's gone label sets `sets`, by id, each with its entries, found gone in id
    order, as clickhouse-local stores them; the shadow's loaded sets hold each, and each
    set's one live row is its id's."""
    found = ", ".join(
        f"('{ORG}', '{SHADOW}', {i}, toDateTime64('{AT:%Y-%m-%d %H:%M:%S}', 3) + {i}, 0)"
        for i in sets
    )
    local = KeptCH(
        tmp_path,
        ddl("label_items_gone"),
        "INSERT INTO loom.label_items_gone (org, namespace, label_set_id, found_at, removed) "
        f"VALUES {found}",
    )
    monkeypatch.setattr(ch, "get_client", lambda: local)

    async def kept_sets(org: str, person: str) -> dict[str, frozenset[int]]:
        entry = label_scope.kept_entry(person)
        return {SHADOW: frozenset(i for i, e in sets.items() if entry in e)}

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {SHADOW: ShadowSets(tuple(ShadowSet(i, e) for i, e in sets.items()))}

    async def rows_carrying(org: str, shadow: str, ids: Any, limit: int) -> list[HeadRow]:
        return [HeadRow(f"m-{i}", i, "writer", AT) for i in ids][:limit]

    async def departed_people(org: str) -> tuple[dict[str, datetime], bool]:
        return {}, False

    monkeypatch.setattr(namespace_labels, "kept_sets", kept_sets)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(upkeep_store, "rows_carrying", rows_carrying)
    monkeypatch.setattr(decision_owners, "departed_people", departed_people)
    monkeypatch.setattr(memory_labels, "request_person", lambda: "ana")
    monkeypatch.setattr(items_gone, "is_bot", lambda: False)
    monkeypatch.setattr(upkeep_store, "SETS_LISTED_MAX", 2)


def _kept(person: str) -> tuple[str, ...]:
    return ("r1#1", label_scope.kept_entry(person))


@needs_ch
async def test_a_person_s_gone_sets_are_not_capped_by_sets_kept_for_others(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Past the sets' bound of two, the sets kept for cy are found gone first: ana, who
    reads the namespace, is listed her one row, not capped."""
    sets = {1: _kept("cy"), 2: _kept("cy"), 3: _kept("cy"), 4: _kept("ana")}
    _gone_world(monkeypatch, tmp_path, sets)
    total, capped, entries = await items_gone.gone_waiting(ORG, NS, 10, Caller("viewer", "ana"))
    assert (total, capped) == (1, False)
    assert [(e.ref, e.label) for e in entries] == [("m-4", items_gone.KEPT_FOR_YOU)]


@needs_ch
async def test_an_admin_s_gone_sets_are_not_capped_by_sets_kept_for_people_still_there(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The sets kept for cy, who did not leave, are found gone first and listed to no
    admin: the admin is listed the two labelled sets after them, longest gone first, not
    capped, and capped once a third is past the bound."""
    sets = {1: _kept("cy"), 2: _kept("cy"), 3: ("r1#1",), 4: ("r2#1",)}
    _gone_world(monkeypatch, tmp_path, sets)
    total, capped, entries = await items_gone.gone_waiting(ORG, NS, 10, Caller("admin", "ana"))
    assert (total, capped) == (2, False)
    assert [(e.ref, e.state) for e in entries] == [("m-3", "labelled"), ("m-4", "labelled")]
    _gone_world(monkeypatch, tmp_path / "more", {**sets, 5: ("r3#1",)})
    total, capped, entries = await items_gone.gone_waiting(ORG, NS, 10, Caller("admin", "ana"))
    assert (total, capped) == (2, True)
    assert [e.ref for e in entries] == ["m-3", "m-4"]


# ---- the documents a removed source left, and a Slack source's opt-out confirm ---------


def _refused_add(fake: _Store, *, delete_documents: bool) -> dict[str, Any]:
    """The refusal of an add under the name of a source removed with 3 documents left,
    kept or waiting to be removed."""
    asyncio.run(sources_app.handle_knowledge_source_add(_add()))
    fake.documents["design-decks"] = 3
    removal = KnowledgeSourceRemoveInput(
        org=ORG,
        namespace=_add().namespace,
        name="design-decks",
        confirm="design-decks",
        delete_documents=delete_documents,
    )
    asyncio.run(sources_app.handle_knowledge_source_remove(removal))
    with pytest.raises(LoomServerError) as e:
        asyncio.run(sources_app.handle_knowledge_source_add(_add()))
    return e.value.to_detail()


@pytest.mark.parametrize("delete_documents", [False, True], ids=["kept", "pending"])
@pytest.mark.parametrize("hidden", [False, True], ids=["counted", "labels_hide"])
def test_an_add_refused_over_a_removed_source_s_documents_counts_them_for_a_counted_caller(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, delete_documents: bool, hidden: bool
) -> None:
    """The count takes every document under the name, one the caller's labels hide too: a
    caller whose labels may hide one is refused with no number."""
    namespace = _add().namespace
    if hidden:
        _scoped(monkeypatch, LabelScope(targets=(namespace,), unheld={namespace: (REMOVED,)}))
    detail = _refused_add(fake, delete_documents=delete_documents)
    code = "SOURCE_DELETE_PENDING" if delete_documents else "SOURCE_DOCUMENTS_KEPT"
    assert detail["code"] == code
    assert ("(3 left)" in detail["message"]) is not hidden


@pytest.mark.parametrize("hidden", [False, True], ids=["counted", "labels_hide"])
def test_an_opt_out_confirm_counts_the_documents_for_a_counted_caller(
    world: _World, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """The source's document count goes with the refusal only to a caller whose labels hide
    no copy of the namespace; any other is refused with no number and no `documents`."""
    src = _added(world)
    world.store.documents[src.name] = 1234
    if hidden:
        _scoped(
            monkeypatch, LabelScope(targets=(src.namespace,), unheld={src.namespace: (REMOVED,)})
        )
    detail = _refusal(
        sources_app.handle_knowledge_source_update(_update(optout_reaction="no_entry_sign"))
    )
    assert detail["code"] == "CONFIRM_REQUIRED" and ":no_entry_sign:" in detail["message"]
    assert ("1,234 documents" in detail["message"]) is not hidden
    assert detail.get("documents") == (None if hidden else 1234)
