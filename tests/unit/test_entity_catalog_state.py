"""An entity catalogue's state row on `loom.code_index_state`: a written state reads back
whole by its key and by its namespace, and across the deployment with only the fields a
pass decides on, every read keeps to the catalogue key prefix and reads the newest
version, a deployment read cut at its bound keeps the rows written last and says it was
cut, and a row this build cannot read is refused to a read that decides a write and
listed as a first run's state."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.knowledge.domain.entity_catalog import CatalogState, PartitionState
from server.knowledge.store import entity_catalog_state as store
from server.knowledge.store.source_governance import STATE_TABLE
from tests.unit.ch_fake import RecordingCH

AT = "2026-12-17T12:00:00.000Z"
STATE = CatalogState(
    spec_digest="d1",
    entity_kind="service",
    partition_column="region",
    state="stale",
    failures=2,
    last_error="row_cap",
    last_attempt_at=AT,
    last_run_at=AT,
    last_accepted_at="2026-12-17T11:00:00.000Z",
    requested=True,
    missing_since=AT,
    rows=3,
    partitions={"north": PartitionState(rows=3, baseline=4, accepted_at=AT)},
    dropped={"duplicate_key": 1, "contact": 2},
)


def _table() -> RecordingCH:
    """A client whose reads of the state table answer from the rows written to it, the
    newest of each key as `FINAL` reads them."""
    ch = RecordingCH()

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FINAL" in sql
        newest = {(r["org"], r["namespace"], r["state_key"]): r for r in ch.inserted(STATE_TABLE)}
        found = [
            r
            for r in newest.values()
            if ("org" not in params or (r["org"], r["namespace"]) == (params["org"], params["ns"]))
            and ("key" not in params or r["state_key"] == params["key"])
            and ("prefix" not in params or r["state_key"].startswith(params["prefix"]))
        ]
        if "ORDER BY updated_at DESC" in sql:
            found.sort(key=lambda r: r.get("updated_at") or datetime.min, reverse=True)
        found = found[: params.get("limit", len(found))]
        if "JSONExtract" in sql:
            # The detail is read only through its fields, never whole.
            assert sql.count("detail") == sql.count("JSONExtract")
            return [{**r, **_extracted(r["detail"])} for r in found]
        return found

    return ch.on(f"FROM {STATE_TABLE} FINAL", rows)


def _extracted(detail: str) -> dict[str, Any]:
    """A detail's fields as `JSONExtractString` and `JSONExtractBool` read them: '' and 0
    for a field that is missing or of another type, or a detail that is no JSON object."""
    try:
        doc = json.loads(detail)
    except ValueError:
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    texts = (
        "spec_digest",
        "state",
        "last_attempt_at",
        "missing_since",
        "entity_kind",
        "removed_at",
    )
    out: dict[str, Any] = {f: doc[f] if isinstance(doc.get(f), str) else "" for f in texts}
    return out | {f: int(doc.get(f) is True) for f in ("requested", "purged")}


async def test_a_written_state_reads_back_whole_by_key_namespace_and_deployment() -> None:
    """Fails when a field of the state is lost on its way through the row, a read takes
    another namespace's row or another prefix's, or a write sets the version itself."""
    ch = _table()
    await store.write_catalogue_state("acme", "eng", "inventory:services", STATE, ch=ch)
    # Another kind of state row in the same table, which no catalogue read takes.
    await ch.insert(
        STATE_TABLE,
        [{"org": "acme", "namespace": "eng", "state_key": "source:inventory", "detail": "{}"}],
    )
    row = ch.inserted(STATE_TABLE)[0]
    assert set(row) == {"org", "namespace", "state_key", "state_value", "detail", "updated_at"}
    assert (row["org"], row["namespace"], row["state_key"], row["state_value"]) == (
        "acme",
        "eng",
        "entity_catalog:inventory:services",
        "d1",
    )
    assert isinstance(row["updated_at"], datetime) and row["updated_at"].tzinfo is None
    assert CatalogState.model_validate_json(row["detail"]).model_dump() == STATE.model_dump()

    assert await store.read_state("acme", "eng", "inventory:services", ch=ch) == STATE
    assert await store.read_state("acme", "ops", "inventory:services", ch=ch) is None
    assert await store.read_namespace("acme", "eng", ch=ch) == {"inventory:services": STATE}
    assert await store.read_namespace("acme", "ops", ch=ch) == {}
    # A pass reads only the fields it decides on, never the partitions or drop counts.
    decided = CatalogState(
        spec_digest="d1",
        entity_kind="service",
        state="stale",
        last_attempt_at=AT,
        requested=True,
        missing_since=AT,
    )
    assert await store.read_all(ch=ch) == ({("acme", "eng", "inventory:services"): decided}, True)


async def test_a_rewrite_reads_as_the_newest_state() -> None:
    ch = _table()
    await store.write_catalogue_state("acme", "eng", "inventory:services", STATE, ch=ch)
    fresh = STATE.model_copy(update={"state": "fresh", "failures": 0, "spec_digest": "d2"})
    await store.write_catalogue_state("acme", "eng", "inventory:services", fresh, ch=ch)
    assert await store.read_state("acme", "eng", "inventory:services", ch=ch) == fresh
    assert ch.inserted(STATE_TABLE)[-1]["state_value"] == "d2"


async def test_a_row_this_build_cannot_read_decides_nothing_and_lists_as_a_first_run() -> None:
    """Fails when a detail a later build wrote in a shape this one refuses stops every
    read of the deployment's catalogues, or is taken for a first run's state by a read
    that decides a write: the removal guard would then accept every partition, and the
    write retire every record the run did not return."""
    ch = _table()
    await ch.insert(
        STATE_TABLE,
        [
            {"org": "acme", "namespace": "eng", "state_key": key, "detail": detail}
            for key, detail in (
                ("entity_catalog:inventory:broken", "{not json"),
                ("entity_catalog:inventory:typed", '{"failures": "many"}'),
                ("entity_catalog:inventory:empty", ""),
            )
        ],
    )
    for key in ("inventory:broken", "inventory:typed"):
        with pytest.raises(OverloadedError) as refused:
            await store.read_state("acme", "eng", key, ch=ch)
        assert refused.value.extra["reason"] == "state_unreadable"
    assert await store.read_state("acme", "eng", "inventory:empty", ch=ch) == CatalogState()
    states, whole = await store.read_all(ch=ch)
    assert (list(states.values()), whole) == ([CatalogState()] * 3, True)
    assert list((await store.read_namespace("acme", "eng", ch=ch)).values()) == [CatalogState()] * 3


async def test_a_deployment_read_past_its_bound_keeps_the_newest_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read cut at its bound passes for every row, or keeps rows a pass has
    no use for (written longest ago) in place of the catalogues that run."""
    monkeypatch.setattr(store, "STATE_SCAN_MAX", 2)
    ch = _table()
    await ch.insert(
        STATE_TABLE,
        [
            {
                "org": "acme",
                "namespace": "eng",
                "state_key": f"entity_catalog:inventory:{name}",
                "detail": "{}",
                "updated_at": datetime(2026, 12, day),
            }
            for name, day in (("removed", 1), ("recent", 17), ("newest", 18))
        ],
    )
    states, whole = await store.read_all(ch=ch)
    assert (sorted(key for _, _, key in states), whole) == (
        ["inventory:newest", "inventory:recent"],
        False,
    )
    monkeypatch.setattr(store, "STATE_SCAN_MAX", 3)
    states, whole = await store.read_all(ch=ch)
    assert (len(states), whole) == (3, True)
