"""A `memory.set` that keeps its key's text and sends no `entities` takes the head's
entities, so the entity extractor does not send the same text to its model again. One
that changes the text, sends `entities` or writes the row 'high' stores what it did
before. CH-free: the version row is built by memory.set's phase 6, and the extractor's
reads, write and model are fakes."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import set_commit
from server.memory.app import write as mw
from server.memory.domain.entity_sentinels import NONE_SENTINEL, PARSE_FAILED_SENTINEL
from server.memory.store.rows import identity_key
from server.memory.workers import entity_extractor as ee
from tests.unit.test_entity_extract_batched import _Model, _model
from tests.unit.test_rmt_write_is_typed import _every_column_row

TEXT = "Alice runs service-1 on the staging cluster."
MOVED = "Alice moved service-2 to production."


def _head(entities: list[str], key: str = "k", sensitivity: str = "") -> Any:
    return _every_column_row().model_copy(
        update={
            "memory_key": key,
            "memory_type": "semantic",
            "value": TEXT,
            "content_sha256": sha256_value(TEXT),
            "entities": entities,
            "sensitivity": sensitivity,
        }
    )


def _set_row(head: Any, value: str, *, sensitivity: str = "", **fields: Any) -> dict[str, Any]:
    """The version row memory.set builds over `head` for `value`."""
    inp = MemorySetInput(
        org=head.org,
        namespace=head.namespace,
        agent=head.agent,
        user_id=head.user_id,
        session_id=head.session_id,
        memory_key=head.memory_key,
        memory_type=head.memory_type,
        value=value,
        **fields,
    )
    w = set_commit._SetWrite(input=inp, version=10, retyped_from="", existing=head, expires_at=None)
    w.serialized_value, w.new_sha = f'"{value}"', sha256_value(value)
    w.effective_sensitivity = sensitivity
    mw._set_build_memory_row(w)
    return w.memory_row


@pytest.mark.parametrize(
    "entities", [["alice", "staging cluster"], [NONE_SENTINEL], [PARSE_FAILED_SENTINEL]]
)
def test_a_set_of_the_heads_text_takes_its_entities(entities: list[str]) -> None:
    row = _set_row(_head(entities), TEXT, tags=["reviewed"])
    assert row["content_sha256"] == sha256_value(TEXT)
    assert row["entities"] == entities


def test_a_set_that_changes_the_text_stores_none() -> None:
    assert _set_row(_head(["alice", "staging cluster"]), MOVED)["entities"] == []


def test_a_set_that_sends_entities_stores_its_own() -> None:
    row = _set_row(_head(["alice", "staging cluster"]), TEXT, entities=["Service-1"])
    assert row["entities"] == ["service-1"]


def test_a_high_set_of_the_heads_text_takes_none() -> None:
    """The extractor never reads a 'high' row, and its graph keeps only the entities its
    writer declares: a name the model read out of the text is not carried onto it."""
    row = _set_row(_head(["alice", "staging cluster"]), TEXT, sensitivity="high")
    assert row["entities"] == []


def test_a_first_write_stores_none() -> None:
    inp = MemorySetInput(org="o", namespace="n", agent="a", memory_key="k", value=TEXT)
    w = set_commit._SetWrite(input=inp, version=1, retyped_from="", existing=None, expires_at=None)
    w.serialized_value, w.new_sha = f'"{TEXT}"', sha256_value(TEXT)
    mw._set_build_memory_row(w)
    assert w.memory_row["entities"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_the_extractor_sends_only_a_changed_text_to_its_model(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Two keys tagged at TEXT: one set again with TEXT and a new tag, the other with new
    text. The candidate read keeps a version row while its `entities` are empty, as
    `find_unentitied_memories` does."""
    written = [
        (_set_row(_head(["alice"], key="same"), TEXT, tags=["reviewed"]), TEXT),
        (_set_row(_head(["alice"], key="moved"), MOVED), MOVED),
    ]
    candidates = [
        {
            **{c: row[c] for c in ("org", "namespace", "agent", "user_id", "session_id")},
            **{c: row[c] for c in ("memory_key", "memory_type", "version", "content_sha256")},
            "value": value,
            "redacted_at": None,
        }
        for row, value in written
        if not row["entities"]
    ]

    async def find(**kw: Any) -> list[dict[str, Any]]:
        return candidates

    async def apply(items: Any, **kw: Any) -> dict[str, int]:
        return {"memory": len(items)}

    async def under_cap(pairs: Any) -> dict[Any, bool]:
        return dict.fromkeys(pairs, False)

    async def heads(keys: Any) -> dict[Any, Any]:
        """The Postgres mode: the authority serves each row at the version written."""
        return {identity_key(row): {"version": 10, "redacted_at": None} for row, _ in written}

    if postgres:
        from server.core import pg
        from server.memory.store import pg_memory

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(memory_repo, "find_unentitied_memories", find)
    monkeypatch.setattr(memory_repo, "apply_entities_batch", apply)
    monkeypatch.setattr(ee, "namespaces_over_cap", under_cap)
    monkeypatch.setattr(ee, "emit_worker_cost_event_for", lambda **kw: None)
    monkeypatch.setattr(ee, "_heal_due", lambda: False)
    model = _model(monkeypatch, _Model())
    # One row fills the pass: no backlog read.
    result = await ee.run_pass(ee.EntityExtractorConfig(batch_size=1))
    assert model.calls == [[MOVED]]
    assert [(e["memory_key"], e["entities"]) for e in result.extracted] == [
        ("moved", ["service-2"])
    ]
