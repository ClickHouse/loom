"""memory.get_by_id of a sensitive decision holding a pending proposed revision: the
revision's words go where the row's value goes. These tests fail when a read that leaves a
high row's value out (`omit_high_value`) serves the revision's changes or quotes with their
words, or writes a `memory.sensitive_read` row; when the audited read serves the revision
without its words; or when a high decision with no revision answers one. The decision's
people, its check flags and the text of its quote go where its value goes too."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_crud import MemoryGetByIdInput
from server.memory.api.models_trust import (
    CheckFlagOut,
    ProposedRevisionOut,
    QuoteOut,
    RevisionChange,
    RevisionSource,
)
from server.memory.app import decision_trust
from server.memory.app import handlers as mem
from server.memory.app.decision_trust import PEOPLE_WIRE, RowTrust, TrustFields
from server.memory.domain.decision_people import People, PersonRef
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
QUOTE = QuoteOut(text="we ship the beta on the 18th", speaker="Ana", turn_id=4)
# What the trust read finds of a decision that holds words beside its value: the people
# of its active record, which a copy wrote, a flagged word of its outcome and its quote.
WORDS: dict[str, Any] = {
    "people": People(
        decision_maker=PersonRef("Ana Ruiz"),
        decision_maker_basis="stated",
        owner=PersonRef("Ben Lee"),
        owner_basis="stated",
        due=date(2026, 12, 1),
        due_basis="stated",
    ),
    "people_class": "external",
    # No person confirmed who decided or who owns it.
    "lead": True,
    "check_flags": [
        CheckFlagOut(category="number", text="18", field="outcome", char_start=24, char_end=26)
    ],
    "quote": QUOTE,
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    import server.memory.store as memory_repo
    from server.observability import audit

    w = SimpleNamespace(audits=[], revision=REVISION, words={}, sensitivity="high")
    stored = _row(sensitivity="high").model_copy(
        update={"memory_type": "decision", "source_class": "derived"}
    )

    def row() -> Any:
        """The decision, stored with the sensitivity the case sets."""
        return stored.model_copy(update={"sensitivity": w.sensitivity})

    async def by_id(*_a: Any, **_k: Any) -> Any:
        return row()

    async def in_scope(*_a: Any, **_k: Any) -> bool:
        return True

    async def emit(kind: str, **_kw: Any) -> None:
        w.audits.append(kind)

    def row_trust(*_a: Any, **_kw: Any) -> Any:
        async def read() -> RowTrust:
            revision = w.revision.model_copy(deep=True) if w.revision else None
            fields = TrustFields(origin="email", proposed_revision=revision, **w.words)
            if not w.words:
                return RowTrust(fields)
            # With the guidance reads of a row read alone, neither of which answered.
            reads = decision_trust._GuidanceReads(["unknown"], ["unknown"], [None])
            return RowTrust(fields, decision_trust.guidance_head(row()), reads)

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


async def test_a_read_without_the_value_serves_no_people_check_flag_or_quoted_word(
    world: SimpleNamespace,
) -> None:
    """Fails when a read that leaves a high decision's value out, and so writes no audit
    row, serves its decision maker, owner or due date, a check flag, whose `text` is a word
    of the decision, the text of its quote, or the class of a record whose people it does
    not carry; or when its `use_guidance` names people or check flags the answer does not
    carry."""
    world.words = WORDS
    out = await _read(omit_high_value=True)
    assert out.found and out.value is None
    assert not PEOPLE_WIRE & out.model_dump(mode="json").keys()
    assert (out.check_flags, out.source_class) == ([], "derived")
    assert out.quote == QUOTE.model_copy(update={"text": ""})
    assert out.origin == "email" and out.use_guidance is not None
    assert not {"people_unconfirmed", "check_flags_open"} & set(out.use_guidance.reasons)
    assert world.audits == []


@pytest.mark.parametrize("sensitivity", ["", "medium"])
async def test_a_decision_that_is_not_high_is_served_whole_under_omit_high_value(
    world: SimpleNamespace, sensitivity: str
) -> None:
    """`omit_high_value` leaves out the value of a `high` row only. Fails when a decision
    that is not `high` loses its value, its people, a check flag, its quote's text or the
    class its record is read by under that field, or when the read writes an audit row."""
    world.words = WORDS
    world.sensitivity = sensitivity
    out = await _read(omit_high_value=True)
    assert out.found and out.value is not None and out.content_sha256 != ""
    assert (out.decision_maker, out.owner, out.due) == ("Ana Ruiz", "Ben Lee", date(2026, 12, 1))
    assert [f.text for f in out.check_flags or []] == ["18"]
    assert (out.quote, out.source_class) == (QUOTE, "external")
    assert out.use_guidance is not None
    assert {"people_unconfirmed", "check_flags_open"} <= set(out.use_guidance.reasons)
    assert world.audits == []


async def test_the_audited_read_serves_the_people_the_check_flags_and_the_quote(
    world: SimpleNamespace,
) -> None:
    """Fails when the read of a high decision that serves its value, and writes an audit
    row for it, loses the decision's people, its check flags, its quote's text or the
    class its record is read by."""
    world.words = WORDS
    out = await _read()
    assert (out.decision_maker, out.owner, out.due) == ("Ana Ruiz", "Ben Lee", date(2026, 12, 1))
    assert [f.text for f in out.check_flags or []] == ["18"]
    assert (out.quote, out.source_class) == (QUOTE, "external")
    assert out.use_guidance is not None
    assert {"people_unconfirmed", "check_flags_open"} <= set(out.use_guidance.reasons)
    assert world.audits == ["memory.sensitive_read"]
