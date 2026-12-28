"""memory.get_by_id of a sensitive decision holding a pending proposed revision: the
revision's words go where the row's value goes. These tests fail when a read that leaves a
high row's value out (`omit_high_value`) serves the revision's changes or quotes with their
words, or writes a `memory.sensitive_read` row; when the audited read serves the revision
without its words; or when a high decision with no revision answers one."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_crud import MemoryGetByIdInput
from server.memory.api.models_trust import (
    ProposedRevisionOut,
    QuoteOut,
    RevisionChange,
    RevisionSource,
)
from server.memory.app import handlers as mem
from server.memory.app.decision_trust import RowTrust, TrustFields
from tests.unit.memory_store import one_holder
from tests.unit.test_memory_get_if_version import _row

MID = "11111111-1111-1111-1111-111111111111"
REVISION = ProposedRevisionOut(
    proposed_revision_id="p1",
    base_record_id="rec-1",
    said_at=datetime(2026, 11, 4, 9, 30, tzinfo=UTC),
    source=RevisionSource(title="Release thread", origin="email"),
    quotes=[QuoteOut(text="we ship on monday now", speaker="Ana")],
    changes=[RevisionChange(field="outcome", current="Ship on Friday", proposed="Ship on Monday")],
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    import server.memory.store as memory_repo
    from server.observability import audit

    w = SimpleNamespace(audits=[], revision=REVISION)
    row = _row(sensitivity="high").model_copy(update={"memory_type": "decision"})

    async def by_id(*_a: Any, **_k: Any) -> Any:
        return row

    async def in_scope(*_a: Any, **_k: Any) -> bool:
        return True

    async def emit(kind: str, **_kw: Any) -> None:
        w.audits.append(kind)

    def row_trust(*_a: Any, **_kw: Any) -> Any:
        async def read() -> RowTrust:
            revision = w.revision.model_copy(deep=True) if w.revision else None
            return RowTrust(TrustFields(origin="email", proposed_revision=revision))

        return read()

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    monkeypatch.setattr(memory_repo, "namespaces_of_id", one_holder)
    monkeypatch.setattr("server.auth.authz.row_in_scope", in_scope)
    monkeypatch.setattr("server.auth.authz.row_reach", in_scope)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(mem, "row_trust", row_trust)
    return w


def _read(**kw: Any) -> Any:
    return mem.handle_memory_get_by_id(MemoryGetByIdInput(org="acme", memory_id=MID, **kw))


async def test_a_read_without_the_value_names_the_changes_with_no_words(
    world: SimpleNamespace,
) -> None:
    out = await _read(omit_high_value=True, include_reviews=True)
    assert out.value is None and out.content_sha256 == ""
    revision = out.proposed_revision
    assert revision is not None
    assert [(c.field, c.current, c.proposed) for c in revision.changes] == [("outcome", "", "")]
    assert [(q.text, q.speaker) for q in revision.quotes] == [("", "Ana")]
    assert revision.source == REVISION.source
    assert world.audits == []


async def test_the_audited_read_serves_the_revision_whole(world: SimpleNamespace) -> None:
    out = await _read()
    assert out.content_sha256 != ""
    assert out.proposed_revision == REVISION
    assert world.audits == ["memory.sensitive_read"]


async def test_a_high_decision_with_no_revision_answers_none(world: SimpleNamespace) -> None:
    world.revision = None
    out = await _read(omit_high_value=True)
    assert out.found and out.proposed_revision is None
    assert "proposed_revision" not in out.model_dump()
    assert world.audits == []
