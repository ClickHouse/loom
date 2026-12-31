"""knowledge.get starts its marks read of the address beside the row's read, before it
knows that the row there is the one it serves: the marks read takes the parse record and
open marks at the address whatever label columns the document carries. What that read
notes on the request reaches it only once the row at the address is served: a check that
could not verify, its `degraded` entries, the namespaces a platform grant admitted the
caller on and the namespaces the request's audience cut. So a document there that the
caller is not served, whose record names a decision in a namespace whose grant cannot be
read, a platform grant admits or the audience cuts, or whose decision read fails, leaves
the ledger status, the audit rows, the audience cuts and the answer as an address that
holds no such document does. The row the answer serves is judged by its own marks read,
so a check of its decisions that could not verify still marks the request. The read of
the address builds its label scopes in memos of its own, so a scope that read built is
built again, and marked, for the served row's read."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, fail_closed, namespace_labels, reach
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import document_reads, drafts, marks_read, source_access
from server.knowledge.app.links_read import NO_LINKS, PageLinks
from server.knowledge.domain import sections
from server.knowledge.store import documents
from server.memory.app import decision_targets
from server.memory.store import records
from server.observability import degradations
from server.operations.base import Role

ORG, NS, URI = "acme", "team", "runbooks/deploy.md"
SHADOW = naming.shadow_of(NS)
KEY = (NS, URI)
TEXT = "# Deploy\n"
SHA = "a" * 64
# The namespace of a decision the record at the address names.
VAULT = "vault"
DECISION = f"{VAULT}/decision:{'b' * 16}"
UNREAD = "knowledge: decisions_unread (ConnectionError)"
_READER = AuthInfo(
    subject="alice", org=ORG, namespaces=(NS, VAULT), roles=(Role.VIEWER,), is_service_account=False
)
MARKS_UNREAD = "knowledge.get: marks_unread (ConnectionError)"
# What goes wrong, or is noted, in the marks read of the address: the vault's grant read
# fails, a platform grant admits the caller on the vault, the request's audience cuts it,
# the decision read fails, the read of the address's open marks fails, or a gate check
# the build of the vault's label scope makes cannot verify.
Failing = Literal["grant", "platform", "audience", "decisions", "marks", "scope"]


class _Seen(NamedTuple):
    """What a get left: its answer, whether the request was marked answered unverified,
    its `degraded` entries, the (org, namespace) pairs a platform grant admitted the caller
    on and the namespaces the request's audience cut."""

    out: KnowledgeGetOutput
    unverified: bool
    notes: list[str]
    admitted: list[tuple[str, str]]
    withheld: list[str]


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


def _install(monkeypatch: pytest.MonkeyPatch, failing: Failing) -> None:
    """The vault's check and the decision and marks reads as `failing` has them."""

    async def grant(_org: str, namespace: str, _role: Role = Role.VIEWER) -> bool | None:
        if namespace != VAULT or failing == "scope":
            return True
        if failing == "platform":
            request_work.note_platform_access(ORG, VAULT)
            return True
        if failing == "audience":
            reach.note_withheld(VAULT, "audience")
            return False
        return None  # the grant read failed

    async def open_reads(_org: str, docs: Any) -> dict[Any, Any]:
        if failing == "marks" and KEY in docs:
            raise ConnectionError("cut off")
        return {}

    async def rows_in_scope(
        org: str, namespace: str, keys: list[str], *, scope: Any, **_k: Any
    ) -> dict[str, Any]:
        # The decision rows' read takes the namespace's label scope, and finds no row.
        await records._in_scope(records._DECISION_ROWS_IN_SCOPE, org, namespace, keys, scope)
        return {}

    async def built(_reads: Any, _org: str, targets: Any, _removals: Any) -> LabelScope:
        if failing == "scope" and targets == (VAULT,):
            fail_closed.note_answered_unverified()  # a gate check of the build: unverified
        return LabelScope(targets=targets)

    async def as_built(_org: str, scope: LabelScope, **_k: Any) -> LabelScope:
        return scope

    async def labelled(_org: str) -> bool:
        return True

    monkeypatch.setattr(authz, "row_reach", grant)
    monkeypatch.setattr(marks_read.document_marks, "open_reads", open_reads)
    monkeypatch.setattr(decision_targets.records, "decision_rows_in_scope", rows_in_scope)
    # The request's label scopes, memoized for its caller (`namespace_labels.request_scope`),
    # each built from the org's removals with no row hidden.
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    monkeypatch.setattr(namespace_labels, "_removals", AsyncMock(return_value=None))
    monkeypatch.setattr(namespace_labels, "_scope", built)
    monkeypatch.setattr(namespace_labels, "_with_shadows", as_built)
    monkeypatch.setattr(
        decision_targets.records, "active_decision_records", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        decision_targets.records, "decision_record_history", AsyncMock(return_value={})
    )
    if failing == "decisions":
        monkeypatch.setattr(
            decision_targets, "reader_view", AsyncMock(side_effect=ConnectionError("cut off"))
        )


async def _get(
    monkeypatch: pytest.MonkeyPatch,
    *,
    recorded: bool,
    served: documents.DocumentRow | None,
    failing: Failing = "grant",
    shadow_recorded: bool = False,
) -> _Seen:
    """What a get of the address left: `recorded`, a live parse record is at the address;
    `served`, the row the read serves; `failing`, what goes wrong or is noted in the marks
    read of the address (`_install`); `shadow_recorded`, the shadow's document at the
    same address has a live parse record that names `DECISION` too. The row's read waits
    for the marks read of the address to end, so the reads it starts have run whatever the
    answer serves. A caller is bound for `scope`, so the request's memos are live."""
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
        found = {KEY: _record()} if recorded and KEY in docs else {}
        if shadow_recorded and (SHADOW, URI) in docs:
            found[(SHADOW, URI)] = _record()
        return found

    _install(monkeypatch, failing)
    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    monkeypatch.setattr(document_reads, "_ordinary_get_row", own_row)
    monkeypatch.setattr(marks_read.document_parses, "section_index", section_index)
    monkeypatch.setattr(marks_read.links_read, "page_links", AsyncMock(return_value=PageLinks({})))
    monkeypatch.setattr(marks_read.links_read, "serve", AsyncMock(return_value=NO_LINKS))
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(drafts, "get_reads", AsyncMock(return_value=None))
    bag = request_work.begin()
    degradations.begin()
    set_current_auth(_READER if failing == "scope" else None)
    try:
        with reach.bound(reach.Reach(org=ORG), metered=False):
            out = await document_reads.handle_knowledge_get(
                KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI)
            )
            withheld = sorted(reach.withheld_namespaces())
    finally:
        set_current_auth(None)
    return _Seen(
        out,
        bag.answered_unverified,
        degradations.current(),
        sorted(bag.platform_access),
        withheld,
    )


def _answer(out: KnowledgeGetOutput) -> tuple[object, ...]:
    return (out.found, out.namespace, out.content, out.rests_on, out.stale_sections)


def _left(seen: _Seen) -> tuple[object, ...]:
    return (seen.unverified, seen.notes, seen.admitted, seen.withheld)


@pytest.mark.parametrize(
    "failing", ["grant", "platform", "audience", "decisions", "marks", "scope"]
)
@pytest.mark.parametrize("served", [_row(SHADOW), None], ids=["shadow_served", "none_served"])
async def test_a_record_at_an_address_whose_row_is_not_served_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, served: documents.DocumentRow | None, failing: Failing
) -> None:
    """Fails while the marks read started beside the row's read leaves on the request,
    for the decision a record at the address names, an unverified mark, a
    `decisions_unread` entry, a platform grant's admission or an audience cut, though the
    answer serves the shadow's document or none: the ledger row's status, the answer's
    `degraded`, a `namespace.platform_access` audit row or the `loom.read.audience` tick
    would then tell a hidden document at the address from none. A failed read of the
    address's own marks is noted for neither."""
    hidden = await _get(monkeypatch, recorded=True, served=served, failing=failing)
    empty = await _get(monkeypatch, recorded=False, served=served, failing=failing)
    assert _left(hidden) == _left(empty) == (False, [], [], [])
    assert _answer(hidden.out) == _answer(empty.out)
    assert hidden.out.found is (served is not None)


@pytest.mark.parametrize(
    ("failing", "left"),
    [
        ("grant", (True, [], [], [])),
        ("platform", (False, [], [(ORG, VAULT)], [])),
        ("audience", (False, [], [], [VAULT])),
        ("decisions", (False, [UNREAD], [], [])),
        ("marks", (False, [MARKS_UNREAD], [], [])),
        ("scope", (True, [], [], [])),
    ],
)
async def test_the_served_row_s_marks_read_notes_what_it_noted(
    monkeypatch: pytest.MonkeyPatch, failing: Failing, left: tuple[object, ...]
) -> None:
    """The row at the address is the one served: what its marks read noted reaches the
    request. A check of the decision its record names that could not verify marks the
    request, as it fails closed, and so does a gate check of the build of its label scope
    that could not verify; a platform grant's admission is kept for its audit row; an
    audience cut is kept for the `loom.read.audience` tick; a failed decision read and a
    failed read of the marks are noted in `degraded`."""
    seen = await _get(monkeypatch, recorded=True, served=_row(NS), failing=failing)
    assert _left(seen) == left
    if failing == "grant":
        assert [(r.declared, r.state, r.readable) for r in seen.out.rests_on or []] == [
            (DECISION, "not_linked", False)
        ]


async def test_a_label_scope_the_unserved_row_s_read_built_is_built_again_for_the_served_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails while the marks read of the address builds into the request's memos: the
    shadow's document is served and its record names the decision a hidden document at the
    address names too. The vault's label scope, whose build's gate check cannot verify,
    would be built first by the read of the address, whose mark is dropped, and the
    shadow's own marks read would take it from the memo and mark nothing, where with no
    document at the address it builds the scope and marks the request."""
    hidden = await _get(
        monkeypatch, recorded=True, served=_row(SHADOW), failing="scope", shadow_recorded=True
    )
    empty = await _get(
        monkeypatch, recorded=False, served=_row(SHADOW), failing="scope", shadow_recorded=True
    )
    assert _left(hidden) == _left(empty) == (True, [], [], [])
    assert _answer(hidden.out) == _answer(empty.out)
