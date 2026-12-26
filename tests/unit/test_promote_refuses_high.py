"""memory.promote refuses a row labelled 'high': loom.shared has no sensitivity
column, so the promoted copy would be embedded and searchable namespace-wide. It refuses a
labelled row for the same reason, with the code of every copy out of a labelled row's
namespace: loom.shared carries no label."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.app import promote
from server.memory.store import MemoryRow, shared


def _row(sensitivity: str) -> MemoryRow:
    return MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="root token sk-proj-abc",
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 9, 12, tzinfo=UTC),
        expires_at=None,
        sensitivity=sensitivity,
    )


@pytest.mark.asyncio
async def test_promoting_a_high_row_is_refused_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes: list[Any] = []

    async def _get(*_a: Any, **_k: Any) -> MemoryRow:
        return _row("high")

    async def _write(*a: Any, **_k: Any) -> None:
        writes.append(a)

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr(shared, "insert_shared_row", _write)
    monkeypatch.setattr(shared, "insert_shared_embedding", _write)
    with pytest.raises(HTTPException) as e:
        await promote.handle_memory_promote(
            MemoryPromoteInput(org="o", namespace="n", agent="a", memory_key="k")
        )
    assert e.value.status_code == 422
    assert e.value.detail["code"] == "HIGH_SENSITIVITY_PROMOTION_REFUSED"
    assert writes == []


@pytest.mark.parametrize("status", ["proposed", "rejected", "superseded"])
async def test_a_pending_proposal_cannot_be_published_to_shared_search(monkeypatch, status):
    from server.core.errors import AuthInsufficientError

    async def get(*args, **kwargs):
        return _row("").model_copy(update={"status": status, "requires_review": True})

    monkeypatch.setattr(memory_repo, "get_by_key", get)
    with pytest.raises(AuthInsufficientError):
        await promote.handle_memory_promote(
            MemoryPromoteInput(org="o", namespace="n", agent="a", memory_key="k")
        )


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_promotion_rechecks_the_source_after_preparing_its_projection(monkeypatch):
    from server.memory.store.pg_memory import AdmissionContendedError
    from server.memory.store.rows import identity_key

    source = _row("")
    changed = source.model_copy(
        update={"requires_review": True, "status": "proposed", "version": 2}
    )
    reads = iter([source, changed])
    writes = []

    async def get(*args, **kwargs):
        return next(reads)

    async def write(*args, **kwargs):
        writes.append(args)

    async def heads(*args, **kwargs):
        return {identity_key(changed): changed}

    monkeypatch.setattr(memory_repo, "get_by_key", get)
    monkeypatch.setattr("server.memory.store.reads.memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(promote, "get_embedder", lambda: None)
    monkeypatch.setattr(shared, "insert_shared_row", write)
    with pytest.raises(AdmissionContendedError):
        await promote.handle_memory_promote(
            MemoryPromoteInput(org="o", namespace="n", agent="a", memory_key="k")
        )
    assert writes == []


@pytest.mark.parametrize(
    "label",
    [
        {"namespace": "n~derived"},
        # A label set alone, with no entry beside it: no write stores one, and the check
        # refuses it all the same.
        {"label_set_id": 7},
        {"input_namespaces": ["r1#0"]},
        # A removal, which a copy into the row's own namespace would keep: promote passes
        # no destination namespace (`into=None`), since the shared layer keeps none.
        {"reach_removed": ["e1#0:everyone"]},
    ],
    ids=["shadow", "label_set", "entry", "removal"],
)
async def test_a_labelled_row_is_refused_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch, label: dict[str, Any]
) -> None:
    """Fails when a row stored in a derived shadow, or carrying a label set, a label
    entry or a removal, reaches loom.shared, which carries no label: every reader of the
    namespace would read text the label keeps from some of them. The refusal is the copy
    paths' 422 `LABELLED_COPY_REFUSED`, before the promotion's admission."""
    from server.core.errors import LabelledCopyRefusedError

    writes: list[Any] = []
    admitted: list[Any] = []

    async def _get(*_a: Any, **_k: Any) -> MemoryRow:
        return _row("").model_copy(update=label)

    async def _write(*a: Any, **_k: Any) -> None:
        writes.append(a)

    def _admission(*a: Any, **_k: Any) -> Any:
        admitted.append(a)
        raise AssertionError("a labelled row reached the promotion's admission")

    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr(shared, "insert_shared_row", _write)
    monkeypatch.setattr(shared, "insert_shared_embedding", _write)
    monkeypatch.setattr(promote, "_promotion_admission", _admission)
    with pytest.raises(LabelledCopyRefusedError) as e:
        await promote.handle_memory_promote(
            MemoryPromoteInput(org="o", namespace="n", agent="a", memory_key="k")
        )
    assert (e.value.code, e.value.status_code) == ("LABELLED_COPY_REFUSED", 422)
    assert "memory.promote" in str(e.value)
    assert (writes, admitted) == ([], [])


def test_a_row_that_cites_a_run_alone_is_no_labelled_row() -> None:
    """`derived_from_run` alone is no label: no read checks it, and the shared layer
    keeps no such column. Fails when the label check refuses such a row."""
    promote._refuse_unshareable(_row("").model_copy(update={"derived_from_run": "run-1"}))
