"""knowledge.get starts its marks read of the address beside the row's read, before it
knows that the row there is the one it serves: the marks read takes the parse record and
open marks at the address whatever label columns the document carries. A check that read
could not verify, and its `degraded` entries, reach the request only once the row at the
address is served. So a document there that the caller is not served, whose record names
a decision in a namespace whose grant cannot be read or whose decision read fails, leaves
the ledger status and the answer as an address that holds no such document does; the row
the answer serves is judged by its own marks read, and a check of its decisions that could
not verify still marks the request."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest

from server.auth import authz
from server.core import naming, request_work
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import document_reads, drafts, marks_read, source_access
from server.knowledge.app.links_read import NO_LINKS, PageLinks
from server.knowledge.domain import sections
from server.knowledge.store import documents
from server.memory.app import decision_targets
from server.observability import degradations
from server.operations.base import Role

ORG, NS, URI = "acme", "team", "runbooks/deploy.md"
SHADOW = naming.shadow_of(NS)
KEY = (NS, URI)
TEXT = "# Deploy\n"
SHA = "a" * 64
# A namespace whose grant rows cannot be read, and a decision there that a record names.
VAULT = "vault"
DECISION = f"{VAULT}/decision:{'b' * 16}"
UNREAD = "knowledge: decisions_unread (ConnectionError)"
Failing = Literal["grant", "decisions"]


def _row(namespace: str) -> documents.DocumentRow:
    return documents.DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=URI,
        doc_id="22222222-2222-4222-8222-222222222222",
        content=TEXT,
        title="Deploy",
        version=10,
        revision=3,
        content_sha256=SHA,
        ingested_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


def _record() -> dict[str, Any]:
    """The live parse record at the address, naming `DECISION` in its Rests on list."""
    return {
        "content_sha256": SHA,
        "doc_version": 10,
        "repo_ids": [],
        "scope_via": "none",
        "scope_ref": "",
        "sections": sections.to_record(sections.keyed(URI, TEXT, [])),
        "fm_links": [("decisions", DECISION)],
        "link_warnings": "[]",
    }


async def _get(
    monkeypatch: pytest.MonkeyPatch,
    *,
    recorded: bool,
    served: documents.DocumentRow | None,
    failing: Failing = "grant",
) -> tuple[KnowledgeGetOutput, bool, list[str]]:
    """The answer, whether the request was marked answered unverified, and its `degraded`
    entries, of a get of the address: `recorded`, a live parse record is at the address;
    `served`, the row the read serves; `failing`, the vault's grant read or the decision
    read. The row's read waits for the marks read of the address to end, so the reads it
    starts have run whatever the answer serves."""
    ended = asyncio.Event()
    real = marks_read.marks_for

    async def marks_for(org: str, docs: Any, **kw: Any) -> Any:
        try:
            return await real(org, docs, **kw)
        finally:
            if list(docs) == [KEY]:
                ended.set()

    async def own_row(_input: KnowledgeGetInput) -> documents.DocumentRow | None:
        await asyncio.wait_for(ended.wait(), 5)
        return served

    async def section_index(_org: str, docs: Any, **_k: Any) -> dict[Any, Any]:
        return {KEY: _record()} if recorded and KEY in docs else {}

    async def reach(_org: str, namespace: str, _role: Role = Role.VIEWER) -> bool | None:
        return None if namespace == VAULT else True

    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    monkeypatch.setattr(document_reads, "_ordinary_get_row", own_row)
    monkeypatch.setattr(marks_read.document_parses, "section_index", section_index)
    monkeypatch.setattr(marks_read.document_marks, "open_reads", AsyncMock(return_value={}))
    monkeypatch.setattr(marks_read.links_read, "page_links", AsyncMock(return_value=PageLinks({})))
    monkeypatch.setattr(marks_read.links_read, "serve", AsyncMock(return_value=NO_LINKS))
    if failing == "grant":
        monkeypatch.setattr(authz, "row_reach", reach)
    else:
        monkeypatch.setattr(
            decision_targets, "reader_view", AsyncMock(side_effect=ConnectionError("cut off"))
        )
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(drafts, "get_reads", AsyncMock(return_value=None))
    bag = request_work.begin()
    degradations.begin()
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out, bag.answered_unverified, degradations.current()


def _seen(out: KnowledgeGetOutput) -> tuple[object, ...]:
    return (out.found, out.namespace, out.content, out.rests_on, out.stale_sections)


@pytest.mark.parametrize("failing", ["grant", "decisions"])
@pytest.mark.parametrize("served", [_row(SHADOW), None], ids=["shadow_served", "none_served"])
async def test_a_record_at_an_address_whose_row_is_not_served_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, served: documents.DocumentRow | None, failing: Failing
) -> None:
    """Fails while the marks read started beside the row's read marks the request answered
    unverified, or notes `decisions_unread`, for the decision a record at the address
    names, though the answer serves the shadow's document or none: the ledger row's status
    or the answer's `degraded` would then tell a hidden document at the address from
    none."""
    hidden = await _get(monkeypatch, recorded=True, served=served, failing=failing)
    empty = await _get(monkeypatch, recorded=False, served=served, failing=failing)
    assert (hidden[1], hidden[2]) == (empty[1], empty[2]) == (False, [])
    assert _seen(hidden[0]) == _seen(empty[0])
    assert hidden[0].found is (served is not None)


async def test_the_served_row_s_unverified_check_still_marks_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row at the address is the one served: the check of the decision its record names
    that could not verify marks the request, as it fails closed, and the entry is served as
    one the caller does not read."""
    out, unverified, notes = await _get(monkeypatch, recorded=True, served=_row(NS))
    assert unverified and notes == []
    assert [(r.declared, r.state, r.readable) for r in out.rests_on or []] == [
        (DECISION, "not_linked", False)
    ]


async def test_the_served_row_s_failed_decision_read_is_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row at the address is the one served: a failed read of the decision its record
    names is noted in `degraded`, and the request is not marked."""
    _, unverified, notes = await _get(
        monkeypatch, recorded=True, served=_row(NS), failing="decisions"
    )
    assert not unverified and notes == [UNREAD]
