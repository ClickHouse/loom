"""In-process steps of the decision move tests: the fleet gates opened, the decisions the
extractor holds in one store of a collection, mined from the documents of one source
there, a person's pin on one of them, and a key's memory versions and records as
ClickHouse holds them. A narrowing's world holds its decisions and documents in the
collection itself.

A store here is an ordinary namespace: a move reads and writes the stores it is given,
whatever their names. Each document of a widening's world is stored at an address that
ends in its source's id, as a mirrored source's copies are (`mirror_uri`), so a widening
takes it for the source's."""

from __future__ import annotations

import asyncio
import dataclasses
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.knowledge.domain.sources import mirror_uri
from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote
from tests.integration import _lineage as lineage
from tests.integration import _versions as v

STORE = "notes-items"  # the store the source's copies were mined in
COLLECTION = "notes"  # the store the whole collection reads
SOURCE = "drive"
SOURCE_ID = "0b6f2d4e-1c3a-4e5f-8a7b-9c0d1e2f3a4b"
OTHER = "wiki"  # another source whose documents live in STORE too
OTHER_ID = "7e8f9a0b-2c3d-4e5f-9a6b-1c2d3e4f5a6b"


def copy_of(address: str) -> str:
    """The address the copy of SOURCE's document at `address` takes in a mirror, the item a
    per-item read admits a decision moved there through."""
    return mirror_uri(address, SOURCE_ID)


@dataclass(frozen=True)
class World:
    """The extractor's decisions in STORE: `kept`, which a person pinned, and
    `unreviewed`, both mined from SOURCE's documents, and `other`, mined from OTHER's;
    `ids` is each key's memory id."""

    kept: str
    unreviewed: str
    other: str
    ids: dict[str, str]


def open_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every live server past the lineage marks, reading a scoped decision key and writing
    a narrowing's key forms (`decision_gates.narrowing_keys_ready`)."""
    from server.memory.app import decision_gates

    async def ready() -> bool:
        return True

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    v.open_gates(monkeypatch)
    monkeypatch.setattr(decision_gates, "scope_ready", ready)
    monkeypatch.setattr(decision_gates, "narrowing_keys_ready", ready)


@dataclass(frozen=True)
class Narrowing:
    """The extractor's decisions in COLLECTION: `kept`, which a person pinned, stated by
    the two documents of SOURCE in `items`, `unreviewed`, stated by one other document of
    SOURCE, and `other`, mined from OTHER's; `ids` is each key's memory id."""

    kept: str
    unreviewed: str
    other: str
    items: tuple[str, str]
    ids: dict[str, str]


async def _mined(org: str, namespace: str, scenario: str, source: str, uris: list[str]) -> str:
    """A decision the extractor holds in `namespace` with one live edge to each document
    of `source` at `uris`, each stored there; its key."""
    outcome = f"We settle the {scenario} plan."
    for uri in uris:
        await lineage.add(org, namespace, uri, outcome)
    key = await lineage.record_as_extractor(
        org,
        namespace,
        f"knowledge:{namespace}/{uris[0]}#{scenario}",
        scenario,
        outcome,
        collection=COLLECTION if namespace == STORE else "",
        item=uris[0] if namespace == STORE else "",
    )
    metadata = {"_tags": [f"source:{source}"]}
    for uri in uris:
        await lineage.record_mined(org, namespace, key, namespace, uri, scenario, outcome, metadata)
    return key


async def _decided(org: str, scenario: str, source: str, source_id: str) -> str:
    """A decision the extractor holds in STORE with one live edge to a document of
    `source` (id `source_id`) stored there; its key."""
    return await _mined(
        org, STORE, scenario, source, [mirror_uri(f"items/{scenario}.md", source_id)]
    )


async def world(org: str) -> World:
    kept = await _decided(org, "retries", SOURCE, SOURCE_ID)
    unreviewed = await _decided(org, "backups", SOURCE, SOURCE_ID)
    other = await _decided(org, "quotas", OTHER, OTHER_ID)
    await lineage.pin(org, STORE, kept)
    rows = await lineage.rows(org, STORE)
    return World(kept, unreviewed, other, {k: str(rows[k]["memory_id"]) for k in rows})


async def narrowing_world(org: str) -> Narrowing:
    items = ("items/retries.md", "items/retries-notes.md")
    kept = await _mined(org, COLLECTION, "retries", SOURCE, list(items))
    unreviewed = await _mined(org, COLLECTION, "backups", SOURCE, ["items/backups.md"])
    other = await _mined(org, COLLECTION, "quotas", OTHER, ["items/quotas.md"])
    await lineage.pin(org, COLLECTION, kept)
    rows = await lineage.rows(org, COLLECTION)
    return Narrowing(kept, unreviewed, other, items, {k: str(rows[k]["memory_id"]) for k in rows})


async def versioned(
    org: str,
    scenario: str,
    said: Sequence[tuple[str, Sequence[tuple[str, str]]]],
    *,
    pinned: bool = True,
) -> tuple[str, list[str]]:
    """A decision a person pinned (unless not `pinned`, an unreviewed one) that the
    extractor holds in COLLECTION, whose versions say each outcome of `said` in turn, a day
    apart, each supported by a live edge from each (source, document) named with it: one
    edge per document, naming every version it supports. Its key and its record ids,
    oldest first."""
    from server.memory.app import decision_lineage
    from server.memory.store import memory_rows_by_identity_keys

    start = utc_now().replace(microsecond=0) - timedelta(days=len(said) + 1)
    key, ids = "", []
    supported: dict[tuple[str, str], list[str]] = {}
    for n, (outcome, docs) in enumerate(said):
        if n:
            await asyncio.sleep(1.1)  # each version written in a later second
        key = await lineage.record_as_extractor(
            org,
            COLLECTION,
            f"knowledge:{COLLECTION}/{docs[0][1]}#{scenario}",
            scenario,
            outcome,
            valid_at=start + timedelta(days=n),
        )
        rid = v.active(await v.records_of(org, COLLECTION, key))
        ids.append(rid)
        for doc in docs:
            supported.setdefault(doc, []).append(rid)
    ident = (org, COLLECTION, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    for n, ((source, uri), rids) in enumerate(supported.items()):
        fresh = decision_lineage.fresh_edge(
            org,
            row,
            doc_namespace=COLLECTION,
            source_uri=uri,
            section=scenario,
            doc_revision=1,
            doc_metadata={"_tags": [f"source:{source}"]},
            quotes=[Quote(f"We settle the {scenario} plan.", None, "", None, None, None, "")],
            check_flags=(),
        )
        said_at = start + timedelta(days=n, hours=1)
        edge = dataclasses.replace(fresh, record_ids=tuple(rids), said_at=said_at)
        await decision_lineage.record_mined(org, [(row, edge)])
    if pinned:
        await lineage.pin(org, COLLECTION, key)
    return key, ids


async def proposed(org: str, key: str, uri: str) -> str:
    """A pending proposal of the pinned decision `key` in COLLECTION that SOURCE's document
    at `uri` stated, with that document's live edge naming the proposal alone, as the
    extractor stores a later statement's change to a kept decision; its id."""
    from server.memory.app import decision_lineage
    from server.memory.store import memory_rows_by_identity_keys
    from tests.integration import _reviews as rv

    outcome = "We retry ten times."
    pid = await rv.propose(org, COLLECTION, key, outcome, said=utc_now(), uri=uri)
    ident = (org, COLLECTION, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    fresh = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=COLLECTION,
        source_uri=uri,
        section="retries",
        doc_revision=1,
        doc_metadata={"_tags": [f"source:{SOURCE}"]},
        quotes=[Quote(outcome, None, "", None, None, None, "", record_id=pid)],
        check_flags=(),
    )
    edge = dataclasses.replace(fresh, record_ids=(pid,), stance="changes")
    await decision_lineage.record_mined(org, [(row, edge)])
    return pid


async def narrow(org: str, *, mirror: str = STORE, source_id: str = SOURCE_ID) -> Any:
    """A narrowing of SOURCE, whose id is `source_id`, in COLLECTION into `mirror`, the
    collection's mirror here."""
    from server.memory.app import decision_narrowing

    async def mirror_of() -> str:
        return mirror

    return await decision_narrowing.narrow(
        org,
        collection=COLLECTION,
        mirror_of=mirror_of,
        source_name=SOURCE,
        source_id=source_id,
        change_id=f"narrowed:{org}",
        spent=lambda: False,
    )


async def versions(org: str, namespace: str, key: str, *, final: bool = True) -> list[int]:
    """The extractor's memory versions of the key in `namespace`, oldest first: one per
    version, or with `final` False every row ClickHouse holds."""
    from server.core.ch import get_client

    await lineage.projected(org, namespace)
    got = await get_client().query_all(
        f"SELECT version FROM loom.memory_versions {'FINAL' if final else ''}"
        " WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}"
        " AND user_id = '-' AND session_id = '-' AND memory_key = {key:String}"
        " ORDER BY version SETTINGS select_sequential_consistency = 1",
        {"org": org, "ns": namespace, "agent": EXTRACTOR_AGENT, "key": key},
    )
    return [int(r["version"]) for r in got]


async def records(org: str, namespace: str, key: str) -> dict[str, dict[str, Any]]:
    """record id -> the key's decision record in `namespace` (`_versions.records_of`)."""
    return await v.records_of(org, namespace, key)
