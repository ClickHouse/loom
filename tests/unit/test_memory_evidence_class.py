"""How a writer knows a memory (`evidence_class`): a set states it for its new value, an
update keeps the row's unless it sends one, every version row carries it, and nothing
but '' is stored before every live process stores the column."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime

import pytest

from server.core.ifc import PROVENANCE_MIGRATION
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.api.models_crud import MemoryGetOutput, MemorySetInput, MemoryUpdateByIdInput
from server.memory.app import provenance
from server.memory.store import rows
from server.memory.store.rows import MemoryRow, build_memory_version_row, build_revision_row
from tests.unit.schema_ddl import columns, view_select

NOW = datetime(2031, 1, 2, 3, 4, tzinfo=UTC).replace(tzinfo=None)


def _row(**over: object) -> MemoryRow:
    fields: dict[str, object] = {
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_id": "00000000-0000-4000-8000-000000000001",
        "memory_key": "policy",
        "memory_type": "semantic",
        "value": "Refunds take five days.",
        "version": 1,
        "confidence": 1.0,
        "pinned": False,
        "expires_at": None,
        "created_at": NOW,
        "evidence_class": "reported",
    }
    return MemoryRow(**(fields | over))


def test_the_write_inputs_take_a_class_and_refuse_another() -> None:
    base = {"org": "acme", "namespace": "team", "agent": "a", "memory_key": "k", "value": "v"}
    assert MemorySetInput(**base).evidence_class == ""
    assert MemorySetInput(**base, evidence_class="firsthand").evidence_class == "firsthand"
    assert MemoryUpdateByIdInput(org="acme", memory_id="m").evidence_class is None
    bulk = MemoryBulkSetInput(
        org="acme",
        namespace="team",
        agent="a",
        entries=[{"memory_key": "k", "value": "v", "evidence_class": "inferred"}],
    )
    assert bulk.entries[0].evidence_class == "inferred"
    with pytest.raises(ValueError, match="evidence_class"):
        MemorySetInput(**base, evidence_class="rumour")


def test_a_carried_version_keeps_the_class() -> None:
    assert build_memory_version_row(_row(), version=2)["evidence_class"] == "reported"


def test_a_revision_states_its_own_class() -> None:
    assert build_revision_row(_row(), {"value": "x", "version": 2})["evidence_class"] == ""
    sent = build_revision_row(_row(), {"value": "x", "version": 2, "evidence_class": "firsthand"})
    assert sent["evidence_class"] == "firsthand"


def test_the_class_leaves_the_recovery_hash_as_it_was() -> None:
    assert rows.memory_head_state(_row()) == rows.memory_head_state(_row(evidence_class=""))


def test_memory_versions_carries_the_column() -> None:
    assert columns("memory_versions")["evidence_class"] == columns("memory")["evidence_class"]
    m = re.fullmatch(r"SELECT(.*?)FROM loom\.memory", view_select("memory_versions_mv"), re.S)
    assert m and "evidence_class" in {t.strip() for t in m.group(1).split(",")}


@pytest.mark.parametrize(
    ("ready", "stored", "cleared"), [(True, "reported", ""), (False, None, None)]
)
def test_a_class_is_stored_only_once_every_process_stores_it(
    monkeypatch: pytest.MonkeyPatch, ready: bool, stored: str | None, cleared: str | None
) -> None:
    """Before then a write states no class, so a revision keeps the row's (None)."""

    async def fleet(_: int) -> bool:
        return ready

    monkeypatch.setattr(provenance, "fleet_at_cached", fleet)
    assert asyncio.run(provenance.stored_evidence_class("reported")) == stored
    assert asyncio.run(provenance.stored_evidence_class(None)) is None
    assert asyncio.run(provenance.stored_evidence_class("")) == cleared


def test_a_read_answers_the_class_and_leaves_out_an_unstated_one() -> None:
    stated = MemoryGetOutput(found=True, evidence_class="inferred").model_dump()
    assert stated["evidence_class"] == "inferred"
    assert "evidence_class" not in MemoryGetOutput(found=True).model_dump()


def test_a_restatement_that_states_no_class_keeps_the_live_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import write

    async def fleet(_: int) -> bool:
        return True

    monkeypatch.setattr(provenance, "fleet_at_cached", fleet)
    body = MemorySetInput(
        org="acme",
        namespace="team",
        agent="a",
        memory_key="policy",
        value="Refunds take five days.",
    )
    live = _row(evidence_class="firsthand")
    assert asyncio.run(write._evidence_class(body, live)) == "firsthand"
    assert asyncio.run(write._evidence_class(body, None)) == ""  # a new value states none
    stated = body.model_copy(update={"evidence_class": "reported"})
    assert asyncio.run(write._evidence_class(stated, live)) == "reported"


def test_before_every_process_stores_the_class_a_restatement_keeps_the_live_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import write

    async def fleet(_: int) -> bool:
        return False

    monkeypatch.setattr(provenance, "fleet_at_cached", fleet)
    body = MemorySetInput(
        org="acme",
        namespace="team",
        agent="a",
        memory_key="policy",
        value="Refunds take five days.",
        evidence_class="reported",
    )
    assert asyncio.run(write._evidence_class(body, _row(evidence_class="firsthand"))) == "firsthand"
    assert asyncio.run(write._evidence_class(body, None)) == ""


@pytest.mark.parametrize("ready", [True, False])
async def test_a_bulk_relabel_keeps_the_class_and_the_batch_reads_the_gate_once(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    """An entry that repeats the live value with a new label (here a pin) and states no
    class keeps the class that value holds, as memory.set's restatement does; a new value
    states its own. However many entries and pins, the batch reads the class's gate once,
    and no other gate (the one the pins' maker is stored under) more than once."""
    from tests.unit.test_bulk_rows_carry_labels import _build, _stored

    reads: list[int] = []

    async def fleet(migration: int) -> bool:
        reads.append(migration)
        return ready

    monkeypatch.setattr(provenance, "fleet_at_cached", fleet)
    value = "Alice lives in Berlin"
    state = await _build(
        monkeypatch,
        _stored(value, evidence_class="firsthand"),
        {"memory_key": "k", "value": value, "pinned": True},
        {"memory_key": "j", "value": "Bob lives in Rome", "pinned": True},
        {"memory_key": "i", "value": "Cleo lives in Oslo", "evidence_class": "reported"},
    )
    stored = {r["memory_key"]: r["evidence_class"] for r in state.memory_rows}
    assert stored == {"k": "firsthand", "j": "", "i": "reported" if ready else ""}
    assert reads.count(PROVENANCE_MIGRATION) == 1 and len(reads) == len(set(reads))
