"""The registry row's tier columns: written as the source holds them and read back with
the row on either authority, added by both authorities' migrations, and carried by each
writer that encodes a registration's row again (an assignment changed, a worker
registration paused or given another selection) through `same_registration`, with the
row's id and creation."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import assigned_sources
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.mcp_identity import ResourceIdentity
from server.knowledge.domain.mcp_worker_source import (
    WorkerSourceConfig,
    decode_worker_source,
    encode_worker_source,
)
from server.knowledge.domain.sources import KnowledgeSource, same_registration
from server.knowledge.store import pg_sources, sources

SOURCE_ID = "00000000-0000-4000-8000-000000000001"
OVERRIDE = '{"at":"2026-01-02T03:04:05.000Z","by":"user:ann","reason":"r"}'
SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"
REGISTRANT = "sa:host-control"


def test_a_row_writes_its_tier_and_reads_it_back() -> None:
    src = KnowledgeSource(
        org="acme",
        namespace="team",
        name="docs",
        kind="gdrive",
        source_id=SOURCE_ID,
        tier="staging",
        tier_override=OVERRIDE,
    )
    row = sources._row(src, sources._raw_columns(src))
    assert (row["tier"], row["tier_override"]) == ("staging", OVERRIDE)
    back = sources._source(row)
    assert (back.tier, back.tier_override) == ("staging", OVERRIDE)
    # A new source has none, and a row with no value reads none.
    fresh = KnowledgeSource(org="acme", namespace="team", name="d", kind="gdrive", source_id="s")
    assert (fresh.tier, fresh.tier_override) == ("", "")
    assert sources._source({**row, "tier": None, "tier_override": None}).tier == ""
    assert "tier, tier_override" in sources._HISTORY_COLUMNS
    assert {"tier", "tier_override"} <= set(pg_sources.COLUMNS)


def test_both_authorities_add_the_same_columns() -> None:
    clickhouse = (SCHEMAS / "migrations" / "424_knowledge_source_tier.sql").read_text()
    postgres = (SCHEMAS / "pg_migrations" / "168_knowledge_source_tier.sql").read_text()
    for column in ("tier", "tier_override"):
        assert f"ADD COLUMN IF NOT EXISTS `{column}` " in clickhouse
        assert f"ADD COLUMN IF NOT EXISTS {column} text NOT NULL DEFAULT ''" in postgres


def test_the_next_version_of_a_registration_keeps_what_no_encoder_is_sent() -> None:
    """Fails when a field a re-encoded row cannot know is not carried from the held row:
    a dropped tier lets a held source sync, and a new id or creation moves the source out
    of an owner erasure's cutoff."""
    held = dataclasses.replace(
        _assigned(),
        source_id="00000000-0000-4000-8000-000000000009",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
        created_by="user:ann",
        tier="staging",
        tier_override=OVERRIDE,
    )
    row = same_registration(_assigned(paused=True), held)
    carried = ("source_id", "created_at", "created_by", "tier", "tier_override")
    assert [getattr(row, f) for f in carried] == [getattr(held, f) for f in carried]
    assert row.worker_history == _assigned(paused=True).worker_history


def _assigned(**config: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "version": 1,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": "ab" * 32,
        "selection": "selected",
        "changed_since": False,
        "max_documents": 2000,
        "paused": False,
        **config,
    }
    return encode_assigned_source(
        org="acme",
        namespace="fleet",
        name="notes",
        source_id=SOURCE_ID,
        worker_subject="sa:fleet:scout",
        registrant=REGISTRANT,
        access="namespace",
        config=AssignedSourceConfig(**fields),
        items=(AssignedItem(id="page-1"),),
    )


def test_a_changed_assignment_keeps_its_tier_and_override() -> None:
    """Fails when an assignment sent again, which encodes the row from what it sends,
    drops the tier a namespace admin set and so lets a held source sync."""
    held = dataclasses.replace(_assigned(), tier="staging", tier_override=OVERRIDE)
    changed = assigned_sources._change(held, _assigned(paused=True), REGISTRANT)
    assert changed is not None
    assert (changed.tier, changed.tier_override) == ("staging", OVERRIDE)
    # The tier alone is no change of the assignment: nothing is written for it.
    assert assigned_sources._change(held, _assigned(), REGISTRANT) is None


def _registration() -> KnowledgeSource:
    """A worker source registration, as its worker registers it."""
    return encode_worker_source(
        org="acme",
        namespace="team",
        name="handbook",
        source_id=UUID(int=5),
        owner="alice",
        config=WorkerSourceConfig(
            version=1,
            worker_id=UUID(int=3),
            profile_digest="b" * 64,
            approval_generation=7,
            owner_connection_id=UUID(int=4),
            owner_connection_generation=9,
            selection_generation=1,
            mode="live",
            reader_policy="owner_only",
        ),
        selection=(ResourceIdentity(type="resource", id="doc:one"),),
    )


def test_a_paused_worker_registration_keeps_its_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a worker registration's pause, which encodes the row again from its
    config and selection, drops the tier and so lets a held source sync."""
    from server.knowledge.app import connected_sources
    from server.knowledge.app import sources as source_ops

    held = dataclasses.replace(_registration(), tier="staging", tier_override=OVERRIDE)
    written: list[KnowledgeSource] = []

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> AsyncIterator[None]:
        yield

    async def insert(src: KnowledgeSource) -> None:
        written.append(src)

    monkeypatch.setattr(connected_sources, "require_operator", AsyncMock())
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "fresh_under_lease", AsyncMock(return_value=held))
    monkeypatch.setattr(source_ops.store, "insert_worker_registration", insert)
    body = KnowledgeSourceUpdateInput(org="acme", namespace="team", name="handbook", paused=True)
    asyncio.run(source_ops._set_paused(held, body, True))
    (paused,) = written
    assert decode_worker_source(paused)[0].paused is True
    assert (paused.tier, paused.tier_override) == ("staging", OVERRIDE)
