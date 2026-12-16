"""`speaker_saga.after_mined`: after a document's decisions are mined, a namespace with
no suppression entry costs one keyed read, and a document that is no meeting or chat
never fails its mining over entries that cannot be read."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from server.erasure.app import speaker_entries, speaker_saga
from server.knowledge.app import document_state, speaker_documents
from server.knowledge.app.document_state import HeadFacts

URI = "gdrive://acme/files/f1"


def _facts(metadata: dict[str, Any], *, deleted: bool = False) -> HeadFacts:
    return HeadFacts(1, deleted, None, "-", "d1", 1, metadata, ())


@dataclass
class Reads:
    facts: dict[str, HeadFacts] = field(default_factory=dict)  # what head_facts answers
    heads: list[str] = field(default_factory=list)
    loads: list[str] = field(default_factory=list)


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> Reads:
    r = Reads()

    async def head_facts(org: str, ns: str, uris: list[str]) -> dict[str, HeadFacts]:
        r.heads.extend(uris)
        return {u: r.facts[u] for u in uris if u in r.facts}

    async def load_current(org: str, ns: str, uris: list[str]) -> dict[str, Any]:
        r.loads.extend(uris)
        return {}

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(speaker_documents, "load_current", load_current)
    return r


async def test_no_entry_costs_no_head_read(reads: Reads) -> None:
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert reads.heads == []
    assert reads.loads == []


async def _unreadable(org: str, ns: str) -> Any:
    raise RuntimeError("store down")


@pytest.mark.parametrize(
    "facts",
    [
        None,
        _facts({"ingested_format": "markdown"}),
        _facts({"ingested_format": "transcript"}, deleted=True),
    ],
)
async def test_unreadable_entries_never_fail_a_document_that_is_no_live_discussion(
    reads: Reads, monkeypatch: pytest.MonkeyPatch, facts: HeadFacts | None
) -> None:
    monkeypatch.setattr(speaker_entries, "active_entries", _unreadable)
    if facts is not None:
        reads.facts[URI] = facts
    assert await speaker_saga.after_mined("o", "eng", URI) == 0
    assert reads.loads == []


async def test_unreadable_entries_fail_a_meeting(
    reads: Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_entries, "active_entries", _unreadable)
    reads.facts[URI] = _facts({"ingested_format": "transcript"})
    with pytest.raises(speaker_saga.suppression.SuppressionUnreadable):
        await speaker_saga.after_mined("o", "eng", URI)
