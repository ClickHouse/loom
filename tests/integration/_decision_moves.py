"""In-process steps of the decision move tests: the fleet gates opened, the decisions the
extractor holds in one store of a collection, mined from the documents of one source
there, a person's pin on one of them, and a key's memory versions and records as
ClickHouse holds them.

A store here is an ordinary namespace: a move reads and writes the stores it is given,
whatever their names. Each document is stored at an address that ends in its source's id,
as a mirrored source's copies are (`mirror_uri`), so a widening takes it for the
source's."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import pytest

from server.knowledge.domain.sources import mirror_uri
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration import _versions as v

STORE = "notes-items"  # the store the source's copies were mined in
COLLECTION = "notes"  # the store the whole collection reads
SOURCE = "drive"
SOURCE_ID = "0b6f2d4e-1c3a-4e5f-8a7b-9c0d1e2f3a4b"
OTHER = "wiki"  # another source whose documents live in STORE too
OTHER_ID = "7e8f9a0b-2c3d-4e5f-9a6b-1c2d3e4f5a6b"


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
    """Every live server past the lineage marks and reading a scoped decision key."""
    from server.memory.app import decision_gates

    async def ready() -> bool:
        return True

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    v.open_gates(monkeypatch)
    monkeypatch.setattr(decision_gates, "scope_ready", ready)


async def _decided(org: str, scenario: str, source: str, source_id: str) -> str:
    """A decision the extractor holds in STORE with one live edge to a document of
    `source` (id `source_id`) stored there; its key."""
    uri = mirror_uri(f"items/{scenario}.md", source_id)
    outcome = f"We settle the {scenario} plan."
    await lineage.add(org, STORE, uri, outcome)
    key = await lineage.record_as_extractor(
        org, STORE, f"knowledge:{STORE}/{uri}#{scenario}", scenario, outcome
    )
    metadata = {"_tags": [f"source:{source}"]}
    await lineage.record_mined(org, STORE, key, STORE, uri, scenario, outcome, metadata)
    return key


async def world(org: str) -> World:
    kept = await _decided(org, "retries", SOURCE, SOURCE_ID)
    unreviewed = await _decided(org, "backups", SOURCE, SOURCE_ID)
    other = await _decided(org, "quotas", OTHER, OTHER_ID)
    await lineage.pin(org, STORE, kept)
    rows = await lineage.rows(org, STORE)
    return World(kept, unreviewed, other, {k: str(rows[k]["memory_id"]) for k in rows})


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
