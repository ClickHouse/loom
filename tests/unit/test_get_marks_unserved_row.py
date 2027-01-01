"""knowledge.get starts its marks read of the address beside the row's read, before it
knows that the row there is the one it serves: the marks read takes the parse record and
open marks at the address whatever label columns the document carries. What that read
notes on the request reaches it only once the row at the address is served: a check that
could not verify, its `degraded` entries, the namespaces a platform grant admitted the
caller on, the namespaces the request's audience cut, the mark of a read of a mirror,
and what it notes for the run's record of the reply's reads.
So a document there that the caller is not served, whose record names a decision in a
namespace whose grant cannot be read, a platform grant admits, the audience cuts or whose
check reads a mirror, or whose decision read fails, leaves the ledger status, the audit
rows, the audience cuts, the mirror mark and the answer as an address that holds no such
document does. The row the answer serves is judged by its own marks read, so a check of
its decisions that could not verify still marks the request. The read of the address
builds its label scopes in memos of its own and reads login handles and collection
limits in copies of the request's, so a scope it built is built again, and marked, for the
served row's read, and a login handle or a limit whose read failed in it is read again. It
asks no source whether the caller may still read a copy past its recheck age: the served
row's own read asks, so the source is asked, and its answer kept, as often as with no
document at the address."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple, get_args
from unittest.mock import AsyncMock

import pytest

from server.auth import aliases, authz, fail_closed, namespace_labels, reach
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import diagnostics, label_scope, naming, per_item_scope, request_work
from server.core.fresh import Fresh, FreshUnavailable
from server.core.label_scope import LabelScope
from server.identity.app import per_item_limits
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import (
    document_reads,
    drafts,
    marks_read,
    permission_recheck,
    source_access,
)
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
# A per-item copy in the vault's mirror that the vault's item check rechecks with its
# source, being past its recheck age.
COPY = {"namespace": "vault~items", "source_uri": "items/1"}
# What goes wrong, or is noted, in the marks read of the address: the vault's grant read
# fails, a platform grant admits the caller on the vault, the request's audience cuts it,
# the decision read fails, the read of the address's open marks fails, a gate check the
# build of the vault's label scope makes cannot verify, the vault's check reads a mirror,
# it reads, while the store cannot answer, the caller's login handle, its collection's
# limits or the source's recheck of `COPY`, or it rechecks `COPY` as a copy outside a
# mirror, which no source is asked about.
Failing = Literal[
    "grant",
    "platform",
    "audience",
    "decisions",
    "marks",
    "scope",
    "mirror",
    "login",
    "limits",
    "recheck",
    "unasked",
]
FAILING: tuple[Failing, ...] = get_args(Failing)


class _Seen(NamedTuple):
    """What a get left: its answer, whether the request was marked answered unverified,
    its `degraded` entries, the (org, namespace) pairs a platform grant admitted the caller
    on, the namespaces the request's audience cut, whether it was marked as one that
    read a mirror, what each ask of `COPY`'s source got, each a leg that files a
    `live.leg` audit row, how many marks reads of the address ran, and what the run's
    record of the reply's reads takes (`request_work.collect_served`), which the transport
    also names the reply's shadows by (`label_scope.present_answer`)."""

    out: KnowledgeGetOutput
    unverified: bool
    notes: list[str]
    admitted: list[tuple[str, str]]
    withheld: list[str]
    mirrored: bool
    asked: list[str]
    reads: int
    served: request_work.Served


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


def _install(
    monkeypatch: pytest.MonkeyPatch,
    failing: Failing,
    up: asyncio.Event,
    asked: list[str],
    *,
    shadows: bool = False,
) -> None:
    """The vault's check and the decision and marks reads as `failing` has them; the
    directory answers a login handle, the registry the collection's limits and the
    source a recheck once `up` is set. Each ask of the source goes to `asked`. With
    `shadows`, each label scope reads one label set of each of its targets' shadows."""

    async def grant(_org: str, namespace: str, _role: Role = Role.VIEWER) -> bool | None:
        if namespace != VAULT or failing == "scope":
            return True
        if failing == "platform":
            request_work.note_platform_access(ORG, VAULT)
            return True
        if failing == "audience":
            reach.note_withheld(VAULT, "audience")
            return False
        if failing == "mirror":
            request_work.mark_mirrored()  # its item checks read a mirror
            return True
        if failing in ("login", "limits"):
            try:
                if failing == "login":
                    await reach.login_handle(ORG, "alice")
                else:  # the item check's read of the limits (`refused_collections`)
                    await per_item_limits.limits_for(ORG, [VAULT])
            except ConnectionError:
                return None
            return True
        if failing in ("recheck", "unasked"):
            # The item check confirms the copy (`ReadPlan.confirm`); one its source does
            # not admit now is withheld, and the vault's items read as unreachable.
            deadline = time.monotonic() + 30
            outcomes = await permission_recheck.recheck(
                ORG, [(VAULT, COPY)], auth=None, deadline=deadline
            )
            return outcomes == ["admits"]
        return None  # the grant read failed

    async def canonical_subject(_org: str, subject: str) -> str:
        if not up.is_set():
            raise ConnectionError("cut off")
        return subject

    async def read_limits(_org: str, collections: Any) -> dict[str, Any]:
        if not up.is_set():
            raise ConnectionError("cut off")
        return {ns: {} for ns in collections}

    async def verify(_item: Any, _reach: Any, **_k: Any) -> Fresh | FreshUnavailable:
        answered = up.is_set()
        asked.append("answered" if answered else "unavailable")
        if not answered:
            return FreshUnavailable(reason="unavailable")
        return Fresh.model_construct(state="present")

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
        if not shadows:
            return scope
        return LabelScope(
            targets=scope.targets, shadows={naming.shadow_of(t): (5,) for t in scope.targets or ()}
        )

    async def labelled(_org: str) -> bool:
        return True

    monkeypatch.setattr(authz, "row_reach", grant)
    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    monkeypatch.setattr(per_item_limits.namespaces_repo, "per_item_limits", read_limits)
    item = SimpleNamespace(mirrored=failing != "unasked", copy_namespace=COPY["namespace"])
    monkeypatch.setattr(permission_recheck.fresh, "item_of", lambda *_a: item)
    monkeypatch.setattr(permission_recheck.fresh, "verify", verify)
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


# Two live documents in the shadow that replace the address, each by a replaces edge naming
# it, with the label set the caller reads each in and the edge's version: the newer edge's
# document is the replacer a get of the address names.
REPLACERS = {(SHADOW, "runbooks/deploy-2.md"): (9, 2), (SHADOW, "runbooks/deploy-3.md"): (11, 1)}


def _replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    """The address's links as `REPLACERS` has them: the marks read's links read and a get's
    reverse read find both edges, and the label check of the replacers keeps both with
    their label sets, which the links are served under (`links_read.serve`)."""
    links = marks_read.links_read
    edges = [
        {
            "edge_id": f"edge-{version}",
            "kind": "replaces",
            "namespace": ns,
            "source_uri": uri,
            "target_namespace": NS,
            "target_uri": URI,
            "target_key": "",
            "version": version,
            "tombstoned_at": None,
        }
        for (ns, uri), (_, version) in REPLACERS.items()
    ]
    judged = links._Replacers(
        hidden=frozenset(),
        readable=frozenset(REPLACERS),
        live={at: "Deploy" for at in REPLACERS},
        labels={at: {"label_set_id": s, "reach_removed": None} for at, (s, _) in REPLACERS.items()},
    )
    monkeypatch.setattr(links, "page_links", AsyncMock(return_value=PageLinks({}, edges)))
    monkeypatch.setattr(links, "_naming", AsyncMock(return_value=edges))
    monkeypatch.setattr(links, "_replacers", AsyncMock(return_value=judged))


async def _get(
    monkeypatch: pytest.MonkeyPatch,
    *,
    recorded: bool,
    served: documents.DocumentRow | None,
    failing: Failing = "grant",
    shadow_recorded: bool = False,
    shadows: bool = False,
    replaced: bool = False,
) -> _Seen:
    """What a get of the address left: `recorded`, a live parse record is at the address;
    `served`, the row the read serves; `failing`, what goes wrong or is noted in the marks
    read of the address (`_install`); `shadow_recorded`, the shadow's document at the
    same address has a live parse record that names `DECISION` too; `shadows`, each label
    scope reads a set of each target's shadow (`_install`); `replaced`, documents in the
    shadow replace the address (`_replaced`), else the address has no links. The row's read waits
    for the marks read of the address to end, so the reads it starts have run whatever the
    answer serves, and the directory answers once it ended. A caller is bound for `scope`
    and with `shadows`, so the request's memos are live and its label scopes are noted."""
    ended = asyncio.Event()
    reads: list[None] = []
    real = marks_read.marks_for

    async def marks_for(org: str, docs: Any, **kw: Any) -> Any:
        try:
            return await real(org, docs, **kw)
        finally:
            if list(docs) == [KEY]:
                reads.append(None)
                ended.set()

    async def own_row(_input: KnowledgeGetInput) -> documents.DocumentRow | None:
        await asyncio.wait_for(ended.wait(), 5)
        return served

    async def section_index(_org: str, docs: Any, **_k: Any) -> dict[Any, Any]:
        found = {KEY: _record()} if recorded and KEY in docs else {}
        if shadow_recorded and (SHADOW, URI) in docs:
            found[(SHADOW, URI)] = _record()
        return found

    asked: list[str] = []
    _install(monkeypatch, failing, ended, asked, shadows=shadows)
    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    monkeypatch.setattr(document_reads, "_ordinary_get_row", own_row)
    monkeypatch.setattr(marks_read.document_parses, "section_index", section_index)
    if replaced:
        _replaced(monkeypatch)
    else:
        monkeypatch.setattr(
            marks_read.links_read, "page_links", AsyncMock(return_value=PageLinks({}))
        )
        monkeypatch.setattr(marks_read.links_read, "serve", AsyncMock(return_value=NO_LINKS))
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(drafts, "get_reads", AsyncMock(return_value=None))
    bag = request_work.begin()
    degradations.begin()
    if failing == "limits":
        # A bound scope: the request's plans share each read of a collection's limits.
        per_item_scope.bind(per_item_scope.UNBOUND)
    set_current_auth(_READER if failing == "scope" or shadows else None)
    try:
        with (
            reach.bound(reach.Reach(org=ORG), metered=False),
            request_work.collect_served() as record,
        ):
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
        bag.mirror_marked,
        asked,
        len(reads),
        record,
    )


def _answer(out: KnowledgeGetOutput) -> tuple[object, ...]:
    return (out.found, out.namespace, out.content, out.rests_on, out.stale_sections)


def _left(seen: _Seen) -> tuple[object, ...]:
    return (seen.unverified, seen.notes, seen.admitted, seen.withheld, seen.mirrored)


@pytest.mark.parametrize("failing", FAILING)
@pytest.mark.parametrize("served", [_row(SHADOW), None], ids=["shadow_served", "none_served"])
async def test_a_record_at_an_address_whose_row_is_not_served_marks_nothing(
    monkeypatch: pytest.MonkeyPatch, served: documents.DocumentRow | None, failing: Failing
) -> None:
    """Fails while the marks read started beside the row's read leaves on the request,
    for the decision a record at the address names, an unverified mark, a
    `decisions_unread` entry, a platform grant's admission, an audience cut or the mark of
    a read of a mirror, though the answer serves the shadow's document or none: the ledger
    row's status, the answer's `degraded`, a `namespace.platform_access` audit row, the
    `loom.read.audience` tick, or the marked answer's ledger row and its refusal inside an
    MCP batch, would then tell a hidden document at the address from none. A failed read
    of the address's own marks is noted for neither, and no source is asked about a copy
    for it: the ask's `live.leg` audit row would tell it too."""
    hidden = await _get(monkeypatch, recorded=True, served=served, failing=failing)
    empty = await _get(monkeypatch, recorded=False, served=served, failing=failing)
    assert _left(hidden) == _left(empty) == (False, [], [], [], False)
    assert _answer(hidden.out) == _answer(empty.out)
    assert hidden.asked == empty.asked == []
    assert hidden.out.found is (served is not None)


@pytest.mark.parametrize("served", [_row(SHADOW), None], ids=["shadow_served", "none_served"])
async def test_a_record_at_an_address_whose_row_is_not_served_records_none_of_its_shadows(
    monkeypatch: pytest.MonkeyPatch, served: documents.DocumentRow | None
) -> None:
    """Fails while the marks read started beside the row's read notes on the run's record
    of the reply's reads the shadows its label scopes let in (`Served.admitted`), though
    the answer serves the shadow's document or none: only the decision a record at the
    address names makes it build the vault's scope, and the vault's shadow would then be
    one whose sets a reply that noted no row of its own records for its run, and one whose
    name the reply is rewritten by (`label_scope.present_answer`). The record and the
    reply are those of an address that holds no such document."""
    hidden = await _get(monkeypatch, recorded=True, served=served, failing="platform", shadows=True)
    empty = await _get(monkeypatch, recorded=False, served=served, failing="platform", shadows=True)
    assert hidden.served == empty.served
    assert naming.shadow_of(VAULT) not in hidden.served.admitted
    shown = [label_scope.present_answer(s.out, s.served.admitted) for s in (hidden, empty)]
    assert shown[0] == shown[1]


@pytest.mark.document_anchors  # a get of a deleted address reads its replacer
async def test_a_get_that_serves_no_row_records_the_replacer_it_names_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails while the marks read started beside the row's read notes on the run's record
    of the reply's reads every replacer of every edge naming the address that the caller
    reads (`links_read.serve`, `_Replacers.note_served`), though the answer serves no row
    and names one replacer alone (`links_read.replacers`): the record would take the other
    replacer's label set, which also decides whether the ledger row keeps its arguments
    (`request_work.touched_labelled`). With or without a hidden document at the address,
    the record takes the named replacer's set."""
    seen = [
        await _get(monkeypatch, recorded=r, served=None, failing="platform", replaced=True)
        for r in (True, False)
    ]
    named = (SHADOW, REPLACERS[(SHADOW, "runbooks/deploy-2.md")][0])
    for s in seen:
        assert s.out.replaced_by is not None
        assert s.out.replaced_by.source_uri == "runbooks/deploy-2.md"
        assert (s.served.aside, s.served.label_sets) == ({NS}, {named})
    assert seen[0].served == seen[1].served


async def test_the_served_row_s_marks_read_records_the_shadows_its_scopes_let_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row at the address is the one served: the vault's shadow, which its marks read's
    label scope of the decision's namespace lets in, reaches the run's record of the
    reply's reads with the target's own, as for any read the answer serves."""
    seen = await _get(monkeypatch, recorded=True, served=_row(NS), failing="platform", shadows=True)
    assert seen.served.admitted == {SHADOW: {5}, naming.shadow_of(VAULT): {5}}


@pytest.mark.parametrize(
    ("failing", "left"),
    [
        ("grant", (True, [], [], [], False)),
        ("platform", (False, [], [(ORG, VAULT)], [], False)),
        ("audience", (False, [], [], [VAULT], False)),
        ("decisions", (False, [UNREAD], [], [], False)),
        ("marks", (False, [MARKS_UNREAD], [], [], False)),
        ("scope", (True, [], [], [], False)),
        ("mirror", (False, [], [], [], True)),
        ("login", (True, [], [], [], False)),
        ("limits", (True, [], [], [], False)),
        ("recheck", (False, [], [], [], False)),
        ("unasked", (False, [], [], [], False)),
    ],
)
async def test_the_served_row_s_marks_read_notes_what_it_noted(
    monkeypatch: pytest.MonkeyPatch, failing: Failing, left: tuple[object, ...]
) -> None:
    """The row at the address is the one served: what its marks read noted reaches the
    request. A check of the decision its record names that could not verify marks the
    request, as it fails closed, and so does a gate check of the build of its label scope
    that could not verify, and so does a check whose read of the login handle or of the
    limits failed; a platform grant's admission is kept for its audit row; an audience cut
    is kept for the `loom.read.audience` tick; a read of a mirror marks the request; a
    failed decision read and a failed read of the marks are noted in `degraded`. A check
    that left the copy's source unasked has the marks read again once the row is served,
    after the row's read, and that read asks it; a copy no source is asked about leaves
    nothing due, and the marks are read once."""
    seen = await _get(monkeypatch, recorded=True, served=_row(NS), failing=failing)
    assert _left(seen) == left
    assert seen.asked == (["answered"] if failing == "recheck" else [])
    assert seen.reads == (2 if failing == "recheck" else 1)
    if failing == "grant":
        assert [(r.declared, r.state, r.readable) for r in seen.out.rests_on or []] == [
            (DECISION, "not_linked", False)
        ]


@pytest.mark.parametrize(
    ("failing", "unverified", "asked"),
    [
        ("scope", True, []),
        ("login", False, []),
        ("limits", False, []),
        ("recheck", False, ["answered"]),
    ],
    ids=["scope", "login", "limits", "recheck"],
)
async def test_what_the_unserved_row_s_read_learned_is_learned_again_for_the_served_row(
    monkeypatch: pytest.MonkeyPatch, failing: Failing, unverified: bool, asked: list[str]
) -> None:
    """Fails while the marks read of the address builds into the request's memos, reads
    the request's login handles or collection limits, or asks a source about a copy: the
    shadow's document is served and its record names the decision a hidden document at
    the address names too. `scope`: the vault's label scope,
    whose build's gate check cannot verify, would be built first by the read of the
    address, whose mark is dropped, and the shadow's own marks read would take it from the
    memo and mark nothing, where with no document at the address it builds the scope and
    marks the request. `login`: the read of the address would read the caller's login
    handle while the directory cannot be read, and the shadow's own marks read would take
    that failure and mark the request, where with no document at the address it reads the
    handle once the directory answers; `limits` likewise for the collection's limits.
    `recheck`: the read of the address would ask the copy's source while it cannot answer,
    filing a `live.leg` row and keeping `unavailable` for the request, and the shadow's own
    check would take that outcome and withhold the copy, where with no document at the
    address it asks the source once it answers."""
    hidden = await _get(
        monkeypatch, recorded=True, served=_row(SHADOW), failing=failing, shadow_recorded=True
    )
    empty = await _get(
        monkeypatch, recorded=False, served=_row(SHADOW), failing=failing, shadow_recorded=True
    )
    assert _left(hidden) == _left(empty) == (unverified, [], [], [], False)
    assert _answer(hidden.out) == _answer(empty.out)
    assert hidden.asked == empty.asked == asked


async def test_a_held_mirror_mark_reads_as_made_inside_its_block_alone() -> None:
    """A read inside `mirror_marks_held` that reads a mirror turns private on it and drops
    its diagnostics as it would unheld (`mirror_marked`, `diagnostics.public_diagnostics`),
    and the call and its HTTP request are marked only once the block's record is given
    back."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        owner = request_work.http_owner_bag()
        assert owner is not None and diagnostics.public_diagnostics()
        with request_work.mirror_marks_held() as held:
            assert request_work.mark_mirrored()
            assert request_work.mirror_marked() and held.marked
            assert not diagnostics.public_diagnostics()
        assert diagnostics.public_diagnostics()
        assert not request_work.mirror_marked() and not bag.mirror_marked
        assert not owner.mirror_marked
        # A `mirror_marks_unnoted` block inside keeps its mark off the record too.
        with request_work.mirror_marks_held() as again, request_work.mirror_marks_unnoted():
            assert request_work.mark_mirrored()
        assert not again.marked and not bag.mirror_marked and not owner.mirror_marked
