"""A change of one of a source's controls over controls this build cannot read
(`source_controls.stored_for_change`): the write of its secret and author settings, its
mining options, its unfurl option or its recording links answers 409 `retention_unreadable`
with nothing written, as its opt-out reaction and its disclosure option do. A read that
failed is answered as one the same call can pass after; a row that does not decode names
the step its source takes, a retention save, or for a source that takes no retention the
build that reads the row. The one row written over controls that do not decode turns
disclosure off and carries every other column as stored (`disclosure_off_row`), also as
ClickHouse stores and serves it."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import BadConfigError, PreconditionFailedError
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import screening, source_controls
from server.knowledge.app import sources as app
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import source_controls as controls_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_knowledge_sources import (
    ATTESTED,
    FOLDER,
    NS,
    ORG,
    _Governed,
    _links_update,
    _Store,
    _switched_on,
)
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_knowledge_sources import links as links  # the fixture

UNREAD = "This source's controls store a value this server does not read, so "
SAVE_RETENTION = (
    " Save its retention again with knowledge.source.set_retention, then send the change again."
)
# Each write that carries the stored row, and what its refusal leaves as it is.
WRITES = [
    pytest.param(
        {"secret_policy": "hold"}, "its secret and author settings are unchanged", id="screening"
    ),
    pytest.param(
        {"mining": {"daily_budget_usd": 5}}, "its mining options are unchanged", id="mining"
    ),
    pytest.param(
        {"unfurl": {"hosts": ["docs.example.com"]}}, "its unfurl option is unchanged", id="unfurl"
    ),
]


@pytest.fixture
def source(fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch) -> KnowledgeSource:
    """A stored Drive source with a terms attestation, which takes retention and mining
    options, with the document screen open."""

    async def nothing() -> None:
        return None

    monkeypatch.setattr(screening, "require_open", nothing)
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id="id-design-decks",
        config={"folder_ids": [FOLDER]},
        kind_options=ATTESTED,
    )
    fake.rows[(ORG, NS, src.name)] = src
    return src


def _refused(src: KnowledgeSource, **sent: Any) -> dict[str, Any]:
    body = KnowledgeSourceUpdateInput(org=src.org, namespace=src.namespace, name=src.name, **sent)
    with pytest.raises(PreconditionFailedError) as refused:
        asyncio.run(app.handle_knowledge_source_update(body))
    return refused.value.to_detail()


# Fails when a write over a controls row that does not decode answers a 500, writes the
# row, which would replace a value this build cannot read, or names no step that lets the
# change pass.
@pytest.mark.parametrize(("sent", "unchanged"), WRITES)
def test_a_write_over_a_row_that_does_not_decode_is_refused_with_nothing_written(
    source: KnowledgeSource, governed: _Governed, sent: dict[str, Any], unchanged: str
) -> None:
    governed.controls_row(source, 0, recording_links=7)
    before = dict(governed.controls[source.name])
    detail = _refused(source, **sent)
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "retention_unreadable")
    assert detail["message"] == f"{UNREAD}{unchanged}.{SAVE_RETENTION}"
    assert "retryable" not in detail
    assert governed.count_of("insert controls") == 0
    assert governed.controls[source.name] == before


# Fails when a write whose read of the controls fails answers a 500 or writes the defaults
# over a row it never read, or when the refusal does not say that the same call can pass
# once the store answers.
@pytest.mark.parametrize(("sent", "unchanged"), WRITES)
def test_a_write_whose_controls_read_fails_is_refused_as_one_to_send_again(
    source: KnowledgeSource, governed: _Governed, sent: dict[str, Any], unchanged: str
) -> None:
    governed.fail_reads = True
    detail = _refused(source, **sent)
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "retention_unreadable")
    assert (detail["category"], detail["retryable"]) == ("dependency", True)
    assert detail["message"] == (
        f"Loom couldn't read this source's controls, so {unchanged}. Send the change again in "
        "a minute."
    )
    assert governed.count_of("insert controls") == 0


# Fails when the cases above refuse a row that decodes: the same change over one is stored.
@pytest.mark.parametrize(("sent", "unchanged"), WRITES)
def test_the_same_write_over_a_row_this_build_reads_is_stored(
    source: KnowledgeSource, governed: _Governed, sent: dict[str, Any], unchanged: str
) -> None:
    governed.controls_row(source, 0)
    body = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=source.name, **sent)
    asyncio.run(app.handle_knowledge_source_update(body))
    assert governed.count_of("insert controls") == 1


# Fails when a source that takes no retention is told to save one, which
# `knowledge.source.set_retention` refuses for it.
def test_a_source_that_takes_no_retention_waits_for_the_build_that_reads_its_row(
    source: KnowledgeSource, governed: _Governed
) -> None:
    mirrored = dataclasses.replace(source, access=MIRRORED_ACCESS)
    governed.controls_row(mirrored, 0, recording_links=7)
    with pytest.raises(PreconditionFailedError) as refused:
        asyncio.run(
            source_controls.stored_for_change(mirrored, "its opt-out reaction is unchanged")
        )
    assert refused.value.message == (
        f"{UNREAD}its opt-out reaction is unchanged. Send the change again once every Loom "
        "server runs the version that reads it."
    )
    assert "retryable" not in refused.value.to_detail()
    with pytest.raises(BadConfigError):
        source_controls.require_retention_governable(mirrored)
    source_controls.require_retention_governable(source)


# Fails when recording links whose controls turn unreadable between the update's first
# read and its write under the sources lease answer a 500, or write the switch.
def test_links_whose_controls_turn_unreadable_under_the_lease_are_refused_with_nothing_written(
    fake: _Store, links: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _switched_on(fake, links)
    real = source_controls.stored_controls
    reads: list[str] = []

    async def stored_controls(src: KnowledgeSource) -> Any:
        reads.append(src.name)
        if len(reads) > 1:  # the read under the lease
            raise ControlsUnreadable("a later build's value")
        return await real(src)

    monkeypatch.setattr(source_controls, "stored_controls", stored_controls)
    before = dict(fake.rows)
    with pytest.raises(PreconditionFailedError) as refused:
        asyncio.run(app.handle_knowledge_source_update(_links_update(recording_links=False)))
    detail = refused.value.to_detail()
    assert detail["reason"] == "retention_unreadable"
    assert detail["message"] == f"{UNREAD}its recording links are unchanged.{SAVE_RETENTION}"
    assert reads == ["weekly", "weekly"]
    assert links["writes"] == [] and fake.rows == before


# Fails when the row that turns disclosure off over controls that do not decode leaves out
# a column a controls row holds, which the insert would store as its default, decodes a
# control it carries, or when the controls read selects no value for a column it carries.
def test_the_row_that_turns_disclosure_off_carries_every_other_column_as_stored(
    source: KnowledgeSource,
) -> None:
    written = controls_store.controls_row(
        source, Controls(source.source_id), "", actor="ada", version=4
    )
    held = {"retention_days": 400_000, "secret_policy": "later-build", "mining_json": "{"}
    row = controls_store.disclosure_off_row(
        source, {**written, **held}, actor="human:ana@acme.com", version=5
    )
    assert list(row) == list(written)
    stamp = {"disclosure", "updated_by", "updated_at", "version"}
    assert {c: v for c, v in row.items() if c not in stamp} == {
        **{c: v for c, v in written.items() if c not in stamp},
        **held,
    }
    assert (row["disclosure"], row["updated_by"], row["version"]) == (
        "off",
        "human:ana@acme.com",
        5,
    )
    selected = {c.split(" AS ")[-1].strip() for c in controls_store._CONTROLS_COLUMNS.split(",")}
    assert set(written) - controls_store._ROW_KEY <= selected
    with pytest.raises(KeyError):
        controls_store.disclosure_off_row(source, {"source_id": "x"}, actor="ada", version=5)


# Fails when `knowledge.source.update` turning disclosure off over a stored row that does
# not decode sends a statement ClickHouse refuses, takes a version the next read does not
# serve, or stores a column of the row other than as the controls read answered it.
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.source_controls  # the store's own statements, not the unit stubs
async def test_off_over_a_stored_row_that_does_not_decode_reads_back_with_its_other_columns(
    fake: _Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = KeptCH(tmp_path, ddl("knowledge_source_controls"))
    monkeypatch.setattr(controls_store, "_default_client", lambda: kept)
    # The fleet reads the option, and the journal takes the change's record.
    monkeypatch.setattr(app.machines, "fleet_at", AsyncMock(return_value=True))
    monkeypatch.setattr(app.ch, "get_client", lambda: None)
    monkeypatch.setattr(app.governance_journal, "record", AsyncMock(return_value=[]))
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id="11111111-2222-4333-8444-555555555555",
        config={"folder_ids": [FOLDER]},
        kind_options=ATTESTED,
        access=MIRRORED_ACCESS,
    )
    held = {
        "recording_links": 7,
        "secret_policy": "later-build",
        "exclude_authors": ["answer_app", "a later build's author"],
        "mining_json": '{"daily_budget_usd": 5}',
    }
    fake.rows[(ORG, NS, src.name)] = src
    written = controls_store.controls_row(src, Controls(src.source_id), "", actor="ada", version=4)
    await controls_store.insert_controls([{**written, **held}])
    before = (await controls_store.read_controls(ORG, NS, [src.name]))[src.name]
    with pytest.raises(ControlsUnreadable):
        await source_controls.stored_controls(src)
    await app.handle_knowledge_source_update(
        KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=src.name, disclosure="off")
    )
    after = (await controls_store.read_controls(ORG, NS, [src.name]))[src.name]
    stamp = {"disclosure", "updated_by", "updated_at", "version"}
    assert {c: v for c, v in after.items() if c not in stamp} == {
        c: v for c, v in before.items() if c not in stamp
    }
    assert {c: after[c] for c in held} == held
    assert (before["disclosure"], after["disclosure"]) == ("", "off")
    assert (before["updated_by"], after["updated_by"]) == ("ada", app.writer_actor())
    assert int(after["version"]) > int(before["version"]) == 4
