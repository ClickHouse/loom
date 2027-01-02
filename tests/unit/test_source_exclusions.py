"""`knowledge.source.exclude` and what reads its list: a source's administrator names
documents by the address of the source's copy; the copy is retired at once, an upload of
a listed document stores nothing, a claim retires a copy that came back, and a list that
cannot be decoded stops the source instead of reading as empty. The registry, the sync
states, the lease table, the documents and the list rows are in memory; the list's two
statements are checked as the store sends them."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import machines, namespace_labels
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, request_work
from server.core.errors import LoomServerError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_sources import (
    KnowledgeSourceExcludeInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import catalog_tags, mirrors, served_counts, source_sync
from server.knowledge.app import source_exclusions as app
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_hmac, address_sha256, requester_hmac
from server.knowledge.domain import source_exclusions as exclusions
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_prefix, assigned_uri
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.source_exclusions import Exclusion
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import legal_holds as legal_holds_store
from server.knowledge.store import source_exclusions as exclusion_store
from server.knowledge.store import sources as source_store
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit import test_assigned_source as assigned
from tests.unit import test_source_audit_counts as audit_counts
from tests.unit import test_source_worker_ops as ops
from tests.unit.ch_fake import RecordingCH
from tests.unit.conftest import ExclusionRows
from tests.unit.legal_holds_fake import HoldsWorld
from tests.unit.principals import acting_as, principal
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

ORG, HOME, HOST = ops.ORG, ops.HOME, ops.HOST
# The real store functions: the suite's fixture answers the module's own from memory.
_READ, _WRITE = exclusion_store.read, exclusion_store.write


@pytest.fixture
def copies(world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one read of the op that the turn ops' fakes lack: the live copies at named
    addresses that are one source's own and that the label scope passed keeps, each with
    its title, the upstream's id and whether it carries a label column."""

    async def copies_named(
        org: str,
        namespace: str,
        uris: list[str],
        *,
        tag: str = "",
        prefix: str = "",
        scope: LabelScope | None,
    ) -> dict[str, source_store.NamedCopy]:
        found = {}
        for uri in uris:
            row = library.docs.get(uri)
            if row is None or row["actor"] != domain.SYNC_WORKER_ACTOR:
                continue
            if not uri.startswith(prefix) or (tag and tag not in row["tags"]):
                continue
            if scope is not None and not label_scope.admits({**row, "namespace": namespace}, scope):
                continue
            found[uri] = source_store.NamedCopy(
                row["title"],
                json.loads(row["metadata"]).get("source_document_id", ""),
                labelled=bool(row.get("label_set_id") or row.get("reach_removed")),
            )
        return found

    async def no_mirror(org: str, namespace: str) -> str:
        return ""

    world.copies_named = copies_named  # type: ignore[attr-defined]
    monkeypatch.setattr(app, "source_store", world)
    monkeypatch.setattr(mirrors, "live_mirror", no_mirror)


def _host(*roles: str) -> Any:
    """The subject that assigned the source."""
    return principal(*(roles or ("writer",)), subject=HOST, namespaces=(HOME,))


def _exclude(auth: Any = None, *, name: str = "notes", **fields: Any) -> Any:
    body = {"org": ORG, "namespace": HOME, "name": name, **fields}

    async def call() -> Any:
        with acting_as(_host() if auth is None else auth):
            return await app.handle_knowledge_source_exclude(KnowledgeSourceExcludeInput(**body))

    return asyncio.run(call())


def _refused(call: Any) -> tuple[int, str, str]:
    with pytest.raises(LoomServerError) as refused:
        call()
    detail = refused.value.to_detail()
    return refused.value.status_code, detail["code"], detail["message"]


def _reason(call: Any) -> str | None:
    """The `detail.reason` a refusal carries, which a client matches on; None for none."""
    with pytest.raises(LoomServerError) as refused:
        call()
    return refused.value.to_detail().get("reason")


def _stored(rows: ExclusionRows, name: str = "notes") -> tuple[Exclusion, ...]:
    return exclusions.decode(rows.rows[(ORG, HOME, name)][1])


def _shared(world: ops._World, name: str = "decks") -> KnowledgeSource:
    """A source every reader of the namespace reads, which the sync worker itself
    reads."""
    return world.write(
        KnowledgeSource(
            org=ORG,
            namespace=HOME,
            name=name,
            kind="gdrive",
            source_id="22222222-3333-4444-8555-000000000001",
        )
    )


def _shared_copy(library: ops._Library, src: KnowledgeSource, uri: str, title: str) -> str:
    library.docs[uri] = dict(
        documents_repo.build_document_row(
            prior=None,
            org=ORG,
            namespace=HOME,
            source_uri=uri,
            content="The text of a deck.",
            title=title,
            actor=domain.SYNC_WORKER_ACTOR,
            version=1,
            tags=[domain.source_tag(src.name)],
        )
    )
    return uri


# -- the op -----------------------------------------------------------------------------


def test_excluding_retires_the_copy_at_once(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the excluded copy is still live when the op answers, when another
    copy of the source goes with it, when the answer does not name what it retired, or
    when the list is written after the copy is retired (an upload between the two would
    read no list)."""
    src = world.assign()
    gone = library.seed(src.source_id, "page-1")
    kept = library.seed(src.source_id, "page-2")
    wrote: list[int] = []
    delete = library.bulk_delete

    async def after_the_list(input: Any, **_: Any) -> None:
        wrote.append(len(exclusion_rows.writes))
        await delete(input)

    monkeypatch.setattr(ops.kh, "handle_knowledge_bulk_delete", after_the_list)
    answer = _exclude(add=[gone])
    assert (answer.name, answer.excluded, answer.retired) == ("notes", 1, [gone])
    assert library.copies(src.source_id) == [kept]
    assert library.deletes == [[gone]] and wrote == [1]
    # One audit row for the retirement: the source, the count, why and the address's
    # keyed hash, which a document check matches; no address.
    (row,) = library.audits
    assert row["event_type"] == "knowledge.delete"
    assert row["subject"].pop("pass_id").startswith("p_")
    assert row["subject"] == {
        "source_id": src.source_id,
        "source_name": "notes",
        "documents": 1,
        "reason": "excluded",
        "mechanism": "privacy_exclusion",
        "profile_digest": ops.DIGEST,
        "address_hmacs": [address_hmac(ORG, HOME, gone)],
        "label_hmacs": [],
    }
    # An address already on the list is no error and changes nothing.
    again = _exclude(add=[gone])
    assert (again.excluded, again.retired) == (1, [])
    assert len(exclusion_rows.writes) == 1 and library.deletes == [[gone]]


def test_the_row_keeps_the_address_the_upstream_id_and_the_title(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when an entry lacks the address, the upstream's id from the copy's metadata
    or the copy's title, when the row is not stored for the source's own id, or when
    list and inspect do not show the count and the entries."""
    src = world.assign()
    first = library.seed(src.source_id, "page-1", title="Tide tables")
    second = library.seed(src.source_id, "page/2 é", title="Harbour rules")
    assert _exclude(add=[first, second]).excluded == 2
    assert exclusion_rows.rows[(ORG, HOME, "notes")][0] == src.source_id
    assert _stored(exclusion_rows) == (
        Exclusion(first, "page-1", "Tide tables"),
        Exclusion(second, "page/2 é", "Harbour rules"),
    )
    # A shared source the sync worker reads itself: the address is the upstream's id.
    decks = _shared(world)
    deck = _shared_copy(library, decks, "https://docs.example.com/d/deck-1", "Launch deck")
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _exclude(as_admin, name="decks", add=[deck]).retired == [deck]
    assert _stored(exclusion_rows, "decks") == (Exclusion(deck, deck, "Launch deck"),)
    assert deck not in library.docs

    async def shown() -> tuple[Any, Any]:
        async def accepts(org: str, namespace: str) -> None:
            return None

        async def no_plan(org: str, namespaces: list[str]) -> Any:
            return SimpleNamespace(marked=False)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source_ops, "place_refusal", accepts)
            patch.setattr(source_ops.source_access, "prepare", no_plan)
            with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
                listed = await source_ops.handle_knowledge_source_list(
                    KnowledgeSourceListInput(org=ORG, namespace=HOME)
                )
                inspected = await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
                )
        return listed, inspected

    listed, inspected = asyncio.run(shown())
    assert {entry.name: entry.excluded for entry in listed.sources} == {"notes": 2, "decks": 1}
    assert [entry.model_dump() for entry in inspected.exclusions] == [
        {"source_uri": first, "document_id": "page-1", "title": "Tide tables"},
        {"source_uri": second, "document_id": "page/2 é", "title": "Harbour rules"},
    ]
    # The list's lists were one read for both sources, not one a source.
    assert exclusion_rows.reads[-2] == (ORG, HOME, ("notes", "decks"))


def test_a_later_exclusion_removes_the_imported_copy(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when the copy read leaves out a copy an archive import wrote
    (docs/architecture/document-sources.md, "Archive import"): it carries the sync
    worker's actor and the source's tag, as a live copy does, and the job in its
    metadata."""
    chat = world.write(
        KnowledgeSource(
            org=ORG,
            namespace=HOME,
            name="chat",
            kind="slack",
            source_id="22222222-3333-4444-8555-000000000002",
        )
    )
    thread = "slack://T0123ABCD/C0123ABCD/1772355600.000000"
    _shared_copy(library, chat, thread, "#design · thread started 09:00 UTC · 1 Mar 2026")
    library.docs[thread]["metadata"] = json.dumps({"source_import_job": "ai_" + "a" * 24})
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _exclude(as_admin, name="chat", add=[thread]).retired == [thread]
    assert thread not in library.docs


def test_excluding_a_copy_under_legal_hold_writes_nothing(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the exclusion of a copy a legal hold covers writes the list or retires
    a copy: an excluded copy is deleted, so the hold refuses the whole call (423)."""
    src = world.assign()
    gone, kept = library.seed(src.source_id, "page-1"), library.seed(src.source_id, "page-2")
    holds = HoldsWorld()
    holds.seed(1, ("document", gone), ns=HOME)
    monkeypatch.setattr(legal_holds_store, "active_rows", holds.active_rows)
    status, code, _ = _refused(lambda: _exclude(add=[kept, gone]))
    assert (status, code) == (423, "LEGAL_HOLD")
    assert exclusion_rows.writes == [] and library.deletes == []
    assert library.copies(src.source_id) == [gone, kept]


def test_an_address_of_another_source_is_refused(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an address that is no live copy of this source is listed or retired:
    another source's copy, a document a member wrote at one of the source's addresses,
    an address that holds nothing; or when the refusal does not name the address or
    carry the reason `not_a_copy`, when another 422 of the op carries a reason, or when
    a call that names one such address stores the others."""
    src, other = world.assign(), world.assign("maps")
    own = library.seed(src.source_id, "page-1")
    theirs = library.seed(other.source_id, "page-9")
    written = assigned_uri(src.source_id, "page-2")
    library.docs[written] = {**library.docs[own], "source_uri": written, "actor": "wes"}
    empty = assigned_uri(src.source_id, "page-3")
    for stranger in (theirs, written, empty, "https://docs.example.com/d/deck-1"):
        status, code, message = _refused(lambda uri=stranger: _exclude(add=[own, uri]))
        assert (status, code) == (422, "VALIDATION_FAILED")
        assert domain.shown(stranger) in message and "'notes'" in message
        assert _reason(lambda uri=stranger: _exclude(add=[own, uri])) == "not_a_copy"
    assert exclusion_rows.writes == [] and library.deletes == []
    assert library.copies(src.source_id) == [own] and theirs in library.docs
    # Nothing named, more than 100 over both lists, and one address in both.
    many = [assigned_uri(src.source_id, f"page-{n}") for n in range(101)]
    for body in ({}, {"add": many[:60], "remove": many[60:]}, {"add": [own], "remove": [own]}):
        assert _refused(lambda body=body: _exclude(**body))[:2] == (422, "VALIDATION_FAILED")
        assert _reason(lambda body=body: _exclude(**body)) is None
    assert exclusion_rows.writes == []

    # A mirrored source's list names its copies in the namespace's mirror; with no
    # mirror it holds none, and an address is refused as any other.
    async def fleet_at(client: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    world.write(dataclasses.replace(_shared(world, "private"), access=domain.MIRRORED_ACCESS))
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _reason(lambda: _exclude(as_admin, name="private", add=[own])) == "not_a_copy"
    assert exclusion_rows.writes == []


# A removal entry of another namespace, which the caller's labels do not hold once it
# lapsed (`label_scope.removals_admit`).
LAPSED = "elsewhere#0:dropped"


def hiding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every request's label scope of HOME leaves out a row that carries `LAPSED`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={HOME: (LAPSED,)})

    monkeypatch.setattr(label_scope, "_loader", load)


def _answer(call: Any) -> tuple[Any, ...]:
    """What a call of the op tells its caller: its answer, or its refusal's status, code,
    message and reason; and whether it held its store figures back."""

    async def bound() -> tuple[Any, ...]:
        with request_work.bind(request_work.RequestWork()):
            try:
                out: tuple[Any, ...] = ((await call()).model_dump(mode="json"),)
            except LoomServerError as e:
                out = (e.status_code, e.to_detail())
            return (*out, request_work.store_parts_withheld())

    return asyncio.run(bound())


def _exclude_call(**fields: Any) -> Any:
    body = {"org": ORG, "namespace": HOME, "name": "notes", **fields}

    async def call() -> Any:
        with acting_as(_host()):
            return await app.handle_knowledge_source_exclude(KnowledgeSourceExcludeInput(**body))

    return call


def test_a_copy_the_caller_s_labels_hide_answers_as_no_copy(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an address whose copy carries a removal entry the caller does not hold,
    which every read of the caller leaves out, is answered otherwise than the same address
    with no copy: listed with the copy's title or upstream id, retired, or refused with
    another status, message or reason; or when the call tells the two apart by its store
    figures."""
    src = world.assign()
    kept = library.seed(src.source_id, "page-1", title="Tide tables")
    hidden = assigned_uri(src.source_id, "page-2")
    hiding(monkeypatch)
    absent = _answer(_exclude_call(add=[kept, hidden]))
    library.seed(src.source_id, "page-2", title="Payroll review", reach_removed=[LAPSED])
    present = _answer(_exclude_call(add=[kept, hidden]))
    assert present == absent
    status, detail, withheld = present
    assert (status, detail["reason"], withheld) == (422, "not_a_copy", True)
    assert exclusion_rows.writes == [] and library.deletes == []
    assert library.copies(src.source_id) == [kept, hidden]
    # Named alone, as with no copy: nothing is listed or retired.
    alone = _answer(_exclude_call(add=[hidden]))
    del library.docs[hidden]
    assert alone == _answer(_exclude_call(add=[hidden]))
    assert exclusion_rows.writes == [] and library.deletes == []


def test_a_copy_a_reader_may_not_be_served_is_listed_by_its_address_alone(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the exclusion of a copy that carries a removal entry, which a reader of
    the namespace who does not hold it is not served, stores the copy's title or upstream
    id in the list every reader of the namespace reads, or when list or inspect shows them
    to a viewer: the entry keeps the address alone, as a mirrored copy's does, and the
    copy is still retired. Also when a claim names that entry's upstream id to the worker,
    or an upload of its document stores anything: the list keeps it out by address."""
    src = world.assign()
    plain = library.seed(src.source_id, "page-1", title="Tide tables")
    marked = library.seed(src.source_id, "page/2", title="Payroll review", reach_removed=[LAPSED])
    answer = _exclude(add=[plain, marked])
    assert (answer.excluded, sorted(answer.retired)) == (2, sorted([plain, marked]))
    assert _stored(exclusion_rows) == (
        Exclusion(plain, "page-1", "Tide tables"),
        Exclusion(marked, "", ""),
    )
    assert library.copies(src.source_id) == []

    async def inspected() -> Any:
        async def accepts(org: str, namespace: str) -> None:
            return None

        async def no_plan(org: str, namespaces: list[str]) -> Any:
            return SimpleNamespace(marked=False)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source_ops, "place_refusal", accepts)
            patch.setattr(source_ops.source_access, "prepare", no_plan)
            with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
                return await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
                )

    shown = json.dumps(asyncio.run(inspected()).model_dump(mode="json"))
    assert "Payroll review" not in shown and "page/2" not in shown
    assert "Tide tables" in shown
    turn = ops._claim()
    assert turn.status == "claimed" and turn.source.excluded == ["page-1"]
    writes = library.writes
    answer = ops._put(turn.claim, ops._upload("page/2"))
    assert (answer.status, answer.source_uri) == ("unchanged", marked)
    assert library.writes == writes and library.copies(src.source_id) == []


def test_removing_the_entry_requests_a_full_turn(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a removed entry stays on the list, when no full sync request is
    recorded for the turn that brings the document back, when a turn already running
    could take that request as the one it started with, or when removing an address
    that is not listed writes anything."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    _exclude(add=[uri])
    claim = ops._claim().claim  # a turn runs while the entry is removed
    world.tick(5)
    writes = world.state_writes
    answer = _exclude(remove=[uri])
    assert (answer.excluded, answer.retired) == (0, [])
    assert _stored(exclusion_rows) == () and world.state_writes == writes + 1
    detail = world.detail()
    assert detail["full"] is True and detail["requested_at"] == world.now.isoformat(
        timespec="microseconds"
    )
    # The running turn ends and leaves the request: it was set after its claim.
    ops._done(claim)
    assert world.detail()["requested_at"] == detail["requested_at"]
    world.tick(1)
    turn = ops._claim()
    assert turn.status == "claimed" and turn.source.full is True
    # The document is stored again by that turn.
    assert ops._put(turn.claim).status == "stored"
    # An address the list does not hold: nothing is written and nothing is asked.
    lists, states = len(exclusion_rows.writes), world.state_writes
    assert _exclude(remove=[assigned_uri(src.source_id, "page-7")]).excluded == 0
    assert (len(exclusion_rows.writes), world.state_writes) == (lists, states)


def test_a_remove_during_the_turn_a_request_started_keeps_that_turn_full(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a `remove` made while a turn runs replaces the request that turn
    started with: the turn would no longer read as full, its commit that reports a
    document missing from the listing would be refused and no full listing would be
    recorded. Fails too when that `remove` starts no full turn of its own, or when a
    `remove` over a request no turn has started with keeps the older stamp."""
    src = world.assign(**ops.LISTED)
    first, second, third = (library.seed(src.source_id, f"doc-{n}") for n in (1, 2, 3))
    library.seed(src.source_id, "doc-a")
    # A full listing completed on this registration: only a request makes a turn full.
    ops._done(ops._claim().claim, counts={"listed": 4})
    _exclude(add=[first, second, third])
    world.tick(5)
    _exclude(remove=[first])
    world.tick(5)
    # No turn started with the waiting request: a second one is stamped now.
    _exclude(remove=[third])
    asked = world.detail()["requested_at"]
    assert asked == world.now.isoformat(timespec="microseconds")
    world.tick(5)
    turn = ops._claim()
    assert turn.status == "claimed" and turn.source.full is True
    world.tick(5)
    assert _exclude(remove=[second]).excluded == 0
    # The running turn started with the waiting request, which keeps its stamp.
    assert world.detail()["requested_at"] == asked
    world.tick(5)
    answer = ops._done(turn.claim, counts={"listed": 3}, observations=ops.ABSENT)
    assert (answer.status, answer.retired) == ("ok", 1)
    ended = world.detail()
    assert ended["last_full_at"] == world.now.replace(microsecond=0).isoformat()
    # The `remove` made during the turn is a full request of its own, set at its end.
    assert ended["full"] is True and "full_again" not in ended
    assert ended["requested_at"] == world.now.isoformat(timespec="microseconds")
    world.tick(1)
    following = ops._claim()
    assert following.status == "claimed" and following.source.full is True
    ops._done(following.claim, counts={"listed": 3})
    assert not {"requested_at", "full", "full_again"} & set(world.detail())
    assert ops._claim().status == "none"


@pytest.mark.parametrize("failing", ["request", "list"])
def test_a_remove_sent_again_after_a_failed_write_still_requests_the_full_turn(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """Fails when a `remove` whose full sync request or list write failed leaves the
    entry off the list with no request: the call sent again would find nothing to remove
    and ask for no turn, and the document would stay out until some other full turn."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    _exclude(add=[uri])
    world.tick(5)

    async def fails(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the write failed")

    with monkeypatch.context() as broken:
        if failing == "request":
            broken.setattr(source_ops, "request_full_turn", fails)
        else:
            broken.setattr(exclusion_store, "write", fails)
        with pytest.raises(RuntimeError):
            _exclude(remove=[uri])
    # The entry is still listed, so the call sent again has something to remove.
    assert [e.source_uri for e in _stored(exclusion_rows)] == [uri]
    world.tick(5)
    assert _exclude(remove=[uri]).excluded == 0
    assert _stored(exclusion_rows) == ()
    detail = world.detail()
    assert detail["full"] is True and detail["requested_at"] == world.now.isoformat(
        timespec="microseconds"
    )


def test_the_list_is_bounded_at_1000_entries_and_256_kib(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a list of more than 1,000 entries or more than 256 KiB is stored, when
    the refusal does not say to remove entries or carry the reason `list_full`, when the
    refused call retires a copy or records a full sync request, or when a stored list
    past either bound is read as a list."""
    src = world.assign()
    full = tuple(
        Exclusion(assigned_uri(src.source_id, f"old-{n}"), f"old-{n}", "") for n in range(1000)
    )
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode(full))
    uri = library.seed(src.source_id, "page-1")
    status, code, message = _refused(lambda: _exclude(add=[uri]))
    assert (status, code) == (422, "VALIDATION_FAILED")
    assert "1000 documents and 256 KiB" in message and message.endswith("Remove entries first.")
    assert _reason(lambda: _exclude(add=[uri])) == "list_full"
    assert exclusion_rows.writes == [] and library.copies(src.source_id) == [uri]
    # A refused call that also removes an entry asks for no full turn: nothing changed.
    second = library.seed(src.source_id, "page-2")
    states = world.state_writes
    refused = _refused(lambda: _exclude(remove=[full[0].source_uri], add=[uri, second]))
    assert refused[:2] == (422, "VALIDATION_FAILED")
    assert exclusion_rows.writes == [] and world.state_writes == states
    assert library.copies(src.source_id) == [uri, second]
    # Removing one makes room for one.
    assert _exclude(remove=[full[0].source_uri], add=[uri]).excluded == 1000
    # The byte bound, with few entries: 200 titles of 1,400 bytes are over 256 KiB.
    wide = [library.seed(src.source_id, f"wide-{n}", title="t" * 1400) for n in range(200)]
    exclusion_rows.rows.pop((ORG, HOME, "notes"))
    assert _exclude(add=wide[:100]).excluded == 100
    status, code, message = _refused(lambda: _exclude(add=wide[100:]))
    assert (status, code) == (422, "VALIDATION_FAILED") and "Remove entries first." in message
    assert _reason(lambda: _exclude(add=wide[100:])) == "list_full"
    assert len(_stored(exclusion_rows)) == 100
    assert set(wide[100:]) <= set(library.copies(src.source_id))
    # The decoder holds the same bounds: a longer stored list is unreadable, not cut.
    over = [e._asdict() for e in (*full, Exclusion("source-doc:x", "x", ""))]
    for detail in (json.dumps(over), json.dumps([{**over[0], "title": "t" * 262_144}])):
        with pytest.raises(exclusions.ExclusionsUnreadable):
            exclusions.decode(detail)
    with pytest.raises(exclusions.ExclusionsFull):
        exclusions.encode(Exclusion(*e.values()) for e in over)


def test_only_who_may_remove_the_source_changes_its_list(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a source that is not there is answered anything but not found, or when
    a caller who may not remove the source changes its list: a namespace administrator
    who did not assign an assigned source, a writer on a shared one. The namespace gate
    of the transports refuses a caller without the writer role before the handler runs
    (`tests/integration/test_source_exclusions.py`)."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    assert _refused(lambda: _exclude(name="no-such-source", add=[uri]))[:2] == (
        404,
        "SOURCE_NOT_FOUND",
    )
    # An assigned source's list is changed where the source was turned on: a namespace
    # administrator is refused by the gate a removal has.
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _refused(lambda: _exclude(as_admin, add=[uri]))[:2] == (
        403,
        "SOURCE_MANAGED_BY_REGISTRANT",
    )
    # A shared source's by a namespace administrator, not by a writer.
    decks = _shared(world)
    deck = _shared_copy(library, decks, "https://docs.example.com/d/deck-1", "Launch deck")
    as_writer = principal("writer", subject="wes", namespaces=(HOME,))
    assert _refused(lambda: _exclude(as_writer, name="decks", add=[deck]))[0] == 403
    assert exclusion_rows.writes == [] and library.deletes == []
    assert _exclude(as_admin, name="decks", add=[deck]).excluded == 1


def _audited(auth: Any, name: str = "notes", **fields: Any) -> tuple[Any, dict[str, Any]]:
    """The answer to `auth`'s exclusion, None for a request with no caller, and its audit
    subject, built in the call's request as the transport builds it."""
    op = OPERATIONS_BY_NAME["knowledge.source.exclude"]
    input = KnowledgeSourceExcludeInput(org=ORG, namespace=HOME, name=name, **fields)

    async def call() -> tuple[Any, dict[str, Any]]:
        request_work.begin()
        with acting_as(auth):
            answer = await app.handle_knowledge_source_exclude(input)
        return answer, op.audit_subject(input, answer.model_dump(mode="json"))

    return asyncio.run(call())


def test_the_op_is_audited(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when the op writes no audit row, its subject differs in any field from the
    call's, carries an address, an unkeyed hash of one, an upstream id or a title, or
    leaves out the keyed hashes of the entries listed (a document check finds the row by
    them). An address let back in that the list never held is counted and not keyed. A
    subject built where no handler noted the list's changes names none of them, nor
    `retired`."""
    op = OPERATIONS_BY_NAME["knowledge.source.exclude"]
    assert op.audit is True and op.required_role.name == "WRITER" and not op.idempotent
    src = world.assign()
    uri = library.seed(src.source_id, "page-1", title="Tide tables")
    gone = assigned_uri(src.source_id, "gone")
    answer, subject = _audited(_host(), add=[uri, uri], remove=[gone])
    assert (answer.excluded, answer.retired) == (1, [uri])
    assert subject == {
        "org": ORG,
        "namespace": HOME,
        "name": "notes",
        "reason": "other",
        "add": 1,
        "remove": 1,
        "excluded": 1,
        "retired": 1,
        "label_hmacs": [],
        "address_hmacs": [address_hmac(ORG, HOME, uri)],
        "released_hmacs": [],
    }
    stored = json.dumps(subject)
    assert uri not in stored and gone not in stored and "Tide tables" not in stored
    assert address_sha256(uri) not in stored and address_sha256(gone) not in stored
    unnoted = op.audit_subject(
        KnowledgeSourceExcludeInput(org=ORG, namespace=HOME, name="Notes", add=[uri]),
        {"name": "notes", "excluded": 1, "retired": [uri]},
    )
    assert unnoted == {
        "org": ORG,
        "namespace": HOME,
        "name": "notes",
        "reason": "other",
        "excluded": 1,
    }


def _counted(
    world: ops._World,
    library: ops._Library,
    monkeypatch: pytest.MonkeyPatch,
    lapsed: tuple[str, ...] = (audit_counts.ENTRY,),
) -> tuple[KnowledgeSource, str]:
    """An assigned source with one live copy that carries the removal entry
    `audit_counts.ENTRY`, in an org that may hold a labelled row, where the writer holds
    each lapsed removal entry `lapsed` of the namespace and the store's label check judges
    the copies by that scope; the source and the copy's address. A request with no caller
    reads the plain filter, no removal, as `namespace_labels.request_scope` answers it."""
    src = world.assign()
    uri = _seed_counted(library, src)

    async def holds(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if auth_context.current_auth() is None:
            return LabelScope(targets=names)
        return LabelScope(targets=names, lapsed_held={n: lapsed for n in names})

    async def possible(org: str) -> bool:
        return True

    async def label_hidden(
        org: str, namespace: str, uris: list[str], *, scope: Any = None, **_: Any
    ) -> set[str]:
        return {
            u
            for u in uris
            if u in library.docs
            and not label_scope.admits({**library.docs[u], "namespace": namespace}, scope)
        }

    monkeypatch.setattr(label_scope, "_loader", holds)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    monkeypatch.setattr(documents_repo, "label_hidden", label_hidden)
    return src, uri


def _seed_counted(library: ops._Library, src: KnowledgeSource) -> str:
    """A live copy of `src` that carries the removal entry `audit_counts.ENTRY`."""
    return library.seed(
        src.source_id, "page-1", title="Payroll review", reach_removed=[audit_counts.ENTRY]
    )


@pytest.mark.parametrize("reader", ["holds the removal", "removal"])
def test_an_exclusion_row_serves_retired_only_where_the_reader_s_labels_hide_none_it_counts(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
) -> None:
    """Two worlds that differ only in whether a listed document has a live copy that
    carries a removal entry, as an upload that passed its check before the document was
    listed leaves one, when the host, who holds the entry, excludes its address again.
    Fails when a reader whose label scope leaves that copy out is answered the two rows
    differently or answered `retired` at all, or is not answered the row with the list's
    entries and their keyed hashes, which every reader of the namespace is shown and a
    document check matches; or when a reader that reads every row and holds the entry is
    not answered each world's count."""
    src, uri = _counted(world, library, monkeypatch)
    assert _audited(_host(), add=[uri])[1]["retired"] == 1  # listed, and the copy retired
    absent = _audited(_host(), add=[uri])[1]
    _seed_counted(library, src)
    present = _audited(_host(), add=[uri])[1]
    assert (absent["retired"], present["retired"]) == (0, 1)
    assert {**absent, "retired": 1} == present
    audit_counts._as(monkeypatch, reader)
    seen = [
        audit_counts._read(monkeypatch, audit_counts.EXCLUDE, s, HOME) for s in (absent, present)
    ]
    if reader == "removal":
        assert seen[0] == seen[1]
        served, row_hash = seen[0]
        assert (served["retired"], served["counts_withheld"], row_hash) == (None, True, "")
        assert "label_hmacs" not in served
        assert (served["add"], served["excluded"]) == (1, 1)
        assert served["address_hmacs"] == [address_hmac(ORG, HOME, uri)]
    else:
        assert [(s["retired"], h) for s, h in seen] == [(0, "a" * 64), (1, "a" * 64)]
    # The count was taken under the entry the host holds, which the row names by its hash.
    assert present["label_hmacs"] == [served_counts.label_hmac(ORG, HOME, audit_counts.ENTRY)]


@pytest.mark.parametrize("lapsed", [(), (audit_counts.ENTRY,)], ids=["no_entry", "entry"])
@pytest.mark.parametrize("labelled", [True, False])
def test_an_exclusion_a_request_with_no_caller_sent_names_the_namespaces_lapsed_entries(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
    labelled: bool,
    lapsed: tuple[str, ...],
) -> None:
    """A request with no caller (sign-in off, a host command) has a scope that reads no
    removal, so its `retired` counts every copy it retired. Fails when its row names no
    list (null), which no reader with a caller is served however the label state moves,
    or other entries than a caller's row names, such as the none its own scope names:
    each lapsed removal entry of the namespace, read as a principal that holds none. A
    reader that holds them is served `retired`, in an org that may hold a labelled row or
    not, one that holds none of them is not, and a request with no caller is."""
    _, uri = _counted(world, library, monkeypatch)
    audit_counts._lapsed(monkeypatch, lapsed)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    _, stored = _audited(None, add=[uri])
    named = [served_counts.label_hmac(ORG, HOME, entry) for entry in lapsed]
    assert (stored["retired"], stored["label_hmacs"]) == (1, named)
    audit_counts._as(monkeypatch, "holds the removal" if lapsed else "whole", labelled=labelled)
    served, _ = audit_counts._read(monkeypatch, audit_counts.EXCLUDE, stored, HOME)
    assert served == stored
    if lapsed:
        audit_counts._as(monkeypatch, "whole", labelled=labelled)
        served, _ = audit_counts._read(monkeypatch, audit_counts.EXCLUDE, stored, HOME)
        audit_counts._withheld(audit_counts.EXCLUDE, served)
    audit_counts._as(monkeypatch, None, labelled=labelled)
    served, _ = audit_counts._read(monkeypatch, audit_counts.EXCLUDE, stored, HOME)
    assert served["retired"] == 1


def test_an_exclusion_a_request_with_no_caller_sent_names_no_entry_when_they_are_unread(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of an exclusion a request with no caller sent, where the
    namespace's lapsed entries cannot be read, names a list, which a reader holding every
    entry it names would be served, or fails the op: it names none (null), whose
    `retired` no reader with a caller is served."""

    async def unread(org: str, target: str, principals: Any) -> LabelScope:
        raise LabelStateUnavailable

    _, uri = _counted(world, library, monkeypatch)
    monkeypatch.setattr(namespace_labels, "principal_scope", unread)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    _, stored = _audited(None, add=[uri])
    assert (stored["retired"], stored["label_hmacs"]) == (1, None)
    audit_counts._as(monkeypatch, "holds the removal", labelled=False)
    served, _ = audit_counts._read(monkeypatch, audit_counts.EXCLUDE, stored, HOME)
    audit_counts._withheld(audit_counts.EXCLUDE, served)


def test_an_exclusion_past_the_bound_of_entries_names_none(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of an exclusion sent in a namespace with more lapsed removal
    entries than one row names names some of them, which would serve `retired` to a
    reader that holds those and not the rest: it names none (null), which serves the
    count to no reader with a caller in an org that may hold a labelled row."""
    many = tuple(f"ns{i}#1:everyone" for i in range(served_counts.LABELS_RECORDED_MAX))
    _, uri = _counted(world, library, monkeypatch, lapsed=(audit_counts.ENTRY, *many))
    _, stored = _audited(_host(), add=[uri])
    assert (stored["retired"], stored["label_hmacs"]) == (1, None)
    audit_counts._as(monkeypatch, "holds the removal")
    served, _ = audit_counts._read(monkeypatch, audit_counts.EXCLUDE, stored, HOME)
    audit_counts._withheld(audit_counts.EXCLUDE, served)


@pytest.mark.parametrize("reader", ["holds the removal", "whole"])
def test_an_exclusion_under_an_entry_the_namespace_no_longer_lists_serves_no_count(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
) -> None:
    """Fails when the row of an exclusion sent while a removal of the namespace had
    lapsed serves `retired` to a reader whose label state no longer lists that entry, so
    it cannot be told whether the reader held it when the copies were counted; or
    withholds it from a reader who holds it."""
    _, uri = _counted(world, library, monkeypatch)
    _, stored = _audited(_host(), add=[uri])
    audit_counts._as(monkeypatch, reader)
    served, _ = audit_counts._read(monkeypatch, audit_counts.EXCLUDE, stored, HOME)
    if reader == "whole":
        audit_counts._withheld(audit_counts.EXCLUDE, served)
    else:
        assert served["retired"] == 1


def test_a_remove_keys_only_the_entries_the_list_held(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when the audit row of a call that lets entries back in keys an address the
    list did not hold, or leaves out one it held: whoever may change a connected source's
    list could otherwise have the server key any address they guess, and a document
    check would not find the entry let back in."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    _exclude(add=[uri])
    guess = assigned_uri(src.source_id, "page-7")
    subject = _audited(_host(), remove=[uri, guess])[1]
    assert _stored(exclusion_rows) == ()
    assert (subject["remove"], subject["released_hmacs"]) == (2, [address_hmac(ORG, HOME, uri)])
    assert address_hmac(ORG, HOME, guess) not in json.dumps(subject)


def _mirrored(
    world: ops._World,
    library: ops._Library,
    monkeypatch: pytest.MonkeyPatch,
    access: str = domain.MIRRORED_ACCESS,
) -> Any:
    """A source of HOME whose copies live in the mirror (`access`, mirrored by default)
    with one copy there, every live process at the build that enforces its list, and each
    bulk delete's namespace recorded."""
    src = world.write(dataclasses.replace(_shared(world, "private"), access=access))
    address = "https://docs.example.com/d/offer-1"
    uri = domain.mirror_uri(address, src.source_id)
    _shared_copy(library, src, uri, "Offer letter")
    library.docs[uri]["tags"] = [domain.source_id_tag(src.source_id)]
    deleted_in: list[str] = []
    fleet = {"at": True}

    async def mirror(org: str, namespace: str) -> str:
        return "acl-mirror-of-home"

    async def bulk_delete(input: Any, **_: Any) -> None:
        deleted_in.append(input.namespace)
        await library.bulk_delete(input)

    async def fleet_at(client: Any, migration: int) -> bool:
        return fleet["at"]

    monkeypatch.setattr(mirrors, "live_mirror", mirror)
    monkeypatch.setattr(ops.kh, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return SimpleNamespace(src=src, address=address, uri=uri, deleted_in=deleted_in, fleet=fleet)


def test_a_mirrored_source_s_copy_is_excluded_and_retired_in_the_mirror(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's copy is looked for in the namespace, listed without
    the source's suffix, retired anywhere but in the mirror in one bulk delete, or counted
    in a knowledge.delete audit row of the namespace."""
    m = _mirrored(world, library, monkeypatch)
    audits = len(library.audits)
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    # The address as the source names it: the copy is found at its mirror address.
    answer = _exclude(as_admin, name="private", add=[m.address])
    assert answer.retired == [m.uri] and library.deletes == [[m.uri]]
    assert m.deleted_in == ["acl-mirror-of-home"] and m.uri not in library.docs
    assert [e.source_uri for e in _stored(exclusion_rows, "private")] == [m.uri]
    assert library.audits[audits:] == []


@pytest.mark.parametrize("access", sorted(domain.MIRROR_ACCESS))
def test_a_mirrored_copy_s_title_and_upstream_id_reach_no_reader_of_the_namespace(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
    access: str,
) -> None:
    """Fails when the list of a mirrored or observed source stores the copy's title or
    upstream id, or when list or inspect shows a viewer who is not an admin, whom the
    copy's access need not admit, any entry of it or their count: the mirror shows a copy
    only to the readers its access admits. Its audit row, which every reader of the
    namespace is served, holds none of the list either: no count of the addresses sent,
    of the entries or of the copies retired, no keyed hash of an address, and no label
    state of the namespace, whose removal entries judge no mirrored copy."""
    m = _mirrored(world, library, monkeypatch, access)
    library.docs[m.uri]["metadata"] = json.dumps({"source_document_id": "drive-file-77"})

    async def holds(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        return LabelScope(targets=names, lapsed_held={n: (audit_counts.ENTRY,) for n in names})

    monkeypatch.setattr(label_scope, "_loader", holds)
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    answer, subject = _audited(as_admin, name="private", add=[m.address])
    assert _stored(exclusion_rows, "private") == (Exclusion(m.uri, "", ""),)
    # The list's size is withheld from the answer and its audit row, as list withholds it.
    assert (answer.excluded, answer.retired) == (0, [m.uri])
    bare = {"org": ORG, "namespace": HOME, "name": "private", "reason": "other", "excluded": 0}
    assert subject == bare
    # Letting it back in: the row is the same.
    assert _audited(as_admin, name="private", remove=[m.address])[1] == bare
    assert _stored(exclusion_rows, "private") == ()

    async def shown() -> tuple[Any, Any]:
        async def accepts(org: str, namespace: str) -> None:
            return None

        async def no_plan(org: str, namespaces: list[str]) -> Any:
            return SimpleNamespace(marked=False)

        async def no_titles(*_: Any, **__: Any) -> list[Any]:
            return []

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source_ops, "place_refusal", accepts)
            patch.setattr(source_ops.source_access, "prepare", no_plan)
            patch.setattr(source_ops.source_titles, "collect", no_titles)
            with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
                listed = await source_ops.handle_knowledge_source_list(
                    KnowledgeSourceListInput(org=ORG, namespace=HOME)
                )
                inspected = await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="private")
                )
        return listed, inspected

    listed, inspected = asyncio.run(shown())
    assert inspected.exclusions == []
    assert {e.name: e.excluded for e in listed.sources}["private"] == 0
    answers = json.dumps([listed.model_dump(mode="json"), inspected.model_dump(mode="json")])
    for secret in ("Offer letter", "drive-file-77", m.address):
        assert secret not in answers


def test_a_mirrored_source_s_list_waits_for_every_process_to_enforce_it(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's list is changed while a process of the build before
    this one is live: that build enforces no mirrored list, so its next listing writes an
    excluded copy back, and once every process is new nothing removes it again."""
    m = _mirrored(world, library, monkeypatch)
    m.fleet["at"] = False
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    for body in ({"add": [m.address]}, {"remove": [m.address]}):
        status, code, _ = _refused(lambda body=body: _exclude(as_admin, name="private", **body))
        assert (status, code) == (503, "OVERLOADED")
        assert _reason(lambda body=body: _exclude(as_admin, name="private", **body)) == (
            "rollout_incomplete"
        )
    assert exclusion_rows.writes == [] and library.deletes == [] and m.uri in library.docs
    # A namespace source's list is enforced by both builds: served while the fleet is mixed.
    decks = _shared(world)
    deck = _shared_copy(library, decks, "https://docs.example.com/d/deck-1", "Launch deck")
    assert _exclude(as_admin, name="decks", add=[deck]).retired == [deck]


def test_a_removal_for_good_is_refused_here_before_any_read(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when `mode: privacy` reads or writes anything, or does not send the caller to
    the document rule; or when a requester that is neither an email address nor a
    principal is taken."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    status, code, message = _refused(lambda: _exclude(add=[uri], mode="privacy"))
    assert (status, code) == (422, "VALIDATION_FAILED")
    assert "knowledge.source.set_rules" in message and "loom sources rules add" in message
    assert _reason(lambda: _exclude(add=[uri], mode="privacy")) == "privacy_mode_uses_rules"
    assert _reason(lambda: _exclude(add=[uri], requester="the legal team")) == "requester_invalid"
    # The code knowledge.source.remove and set_rules answer for the same requester.
    assert _refused(lambda: _exclude(add=[uri], requester="the legal team"))[:2] == (
        422,
        "BAD_CONFIG",
    )
    assert exclusion_rows.reads == exclusion_rows.writes == [] and library.deletes == []
    assert _exclude(add=[uri], reason="legal", requester="user:Ada").retired == [uri]


def test_the_audit_row_names_a_requester_s_email_only_by_its_keyed_hash() -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.exclude"]
    body = {"org": ORG, "namespace": HOME, "name": "notes", "add": ["source-doc:1"]}
    answer = {"name": "notes", "excluded": 1, "retired": []}
    by_mail = op.audit_subject(
        KnowledgeSourceExcludeInput(**body, reason="legal", requester="Ada@Example.com"), answer
    )
    assert by_mail["reason"] == "legal"
    assert by_mail["requester"] == {"hmac": requester_hmac(ORG, HOME, "ada@example.com")}
    assert "example.com" not in json.dumps(by_mail)
    by_name = op.audit_subject(KnowledgeSourceExcludeInput(**body, requester="user:Ada"), answer)
    assert (by_name["reason"], by_name["requester"]) == ("other", "user:ada")


# -- the turn ops -------------------------------------------------------------------------


def test_an_upload_of_an_excluded_document_answers_unchanged_and_stores_nothing(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when an upload of a listed document writes a row or a chunk or calls the
    embedder, when it is answered a status a worker one release behind does not know,
    or when the list refuses a document it does not name."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    _exclude(add=[uri])
    claim = ops._claim().claim
    # A sentinel write lands first, so "nothing was written" is not an idle fake.
    assert ops._put(claim, ops._upload("page-2")).status == "stored"
    writes, embeds = library.writes, library.embedder.calls
    for upload in (ops._upload(), ops._upload(revision="r9", text=ops.TEXT + " More.")):
        answer = ops._put(claim, upload)
        assert (answer.status, answer.source_uri) == ("unchanged", uri)
    assert (library.writes, library.embedder.calls) == (writes, embeds)
    assert library.copies(src.source_id) == [assigned_uri(src.source_id, "page-2")]
    # The turn's count of copies does not take the excluded document either.
    assert ops._done(claim).status == "ok"


def test_a_claim_retires_a_held_copy_of_an_excluded_document(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a claim starts a turn while the source still holds a copy of a listed
    document (one a replica that does not read the list wrote), when it retires a copy
    the list does not name or an address outside the source's own range, or when a
    source with an empty list is read for copies."""
    src, other = world.assign(), world.assign("maps")
    uri = library.seed(src.source_id, "page-1")
    kept = library.seed(src.source_id, "page-2")
    theirs = library.seed(other.source_id, "page-1")
    _exclude(add=[uri])
    # A replica one release behind stores the document again, and a row edited by hand
    # names another source's copy.
    back = library.seed(src.source_id, "page-1")
    listed = (*_stored(exclusion_rows), Exclusion(theirs, "page-1", ""))
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode(listed))
    assert back == uri and library.copies(src.source_id) == [uri, kept]
    deletes, audits = len(library.deletes), len(library.audits)
    looked: list[tuple[str, list[str]]] = []
    held = world.assigned_held

    async def counted(org: str, namespace: str, source_id: str, uris: list[str]) -> list[str]:
        looked.append((source_id, uris))
        return list(await held(org, namespace, source_id, uris))

    world.assigned_held = counted  # type: ignore[method-assign]
    turns = ops._claims()
    assert set(turns) == {"notes", "maps"}
    assert library.copies(src.source_id) == [kept] and theirs in library.docs
    assert library.deletes[deletes:] == [[uri]]
    assert [row["subject"]["reason"] for row in library.audits[audits:]] == ["excluded"]
    # Only the listed address of the source's own range was looked at, and the source
    # with no list was not read for copies.
    assert looked == [(src.source_id, [uri])]


def test_an_undecodable_list_blocks_the_claim(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a list row that does not decode is read as an empty list: the source
    is claimed, an upload in a running turn is stored, or list and inspect do not say
    `blocked` with the reason; and when writing the list again does not clear it."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    for broken in ("{not json", '{"source_uri": "x"}', '[{"source_uri": "x"}]', "[1]"):
        exclusion_rows.rows.clear()
        world.tick(30)
        claim = ops._claim().claim
        exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, broken)
        # A turn already running stores nothing more, and its lease is given back.
        ops._refused(lambda claim=claim: ops._put(claim, ops._upload("page-2")), "CLAIM_LOST")
        assert world.leases == {} and library.copies(src.source_id) == [uri]
        # No turn starts, the lease the poll took is given back, and the poll names why.
        answer = ops._claim()
        assert answer.status == "none" and world.leases == {}
        assert [(a.name, a.status, a.reason) for a in answer.attention] == [
            ("notes", "blocked", "exclusions_unreadable")
        ]
    # A list that names no source is not one any writer leaves.
    exclusion_rows.rows[(ORG, HOME, "notes")] = ("", exclusions.encode([Exclusion(uri, "x", "")]))
    assert ops._claim().status == "none"

    async def shown() -> tuple[Any, Any]:
        async def accepts(org: str, namespace: str) -> None:
            return None

        async def no_plan(org: str, namespaces: list[str]) -> Any:
            return SimpleNamespace(marked=False)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(source_ops, "place_refusal", accepts)
            patch.setattr(source_ops.source_access, "prepare", no_plan)
            with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
                listed = await source_ops.handle_knowledge_source_list(
                    KnowledgeSourceListInput(org=ORG, namespace=HOME)
                )
                inspected = await source_ops.handle_knowledge_source_inspect(
                    KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
                )
        return listed.sources[0], inspected

    for entry in asyncio.run(shown()):
        sync = entry.sync
        assert (sync.status, sync.reason, sync.next_due_at) == (
            "blocked",
            "exclusions_unreadable",
            "",
        )
    listed, inspected = asyncio.run(shown())
    assert listed.excluded == 0 and inspected.exclusions == []
    # Writing the list again with the op clears it: the list is what the call adds.
    assert _exclude(add=[uri]).excluded == 1
    assert _stored(exclusion_rows) == (Exclusion(uri, "page-1", ""),)
    assert ops._claim().status == "claimed"
    assert asyncio.run(shown())[0].sync.status != "blocked"


def test_an_exclude_between_claim_and_put_leaves_no_copy(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Three orders of one exclusion against one turn's upload of the document: before
    the upload, after it, and inside it, after the upload read the list and before its
    rows landed. Fails when a copy of the document is live after the source's next
    claim."""
    src = world.assign()
    uri = assigned_uri(src.source_id, "page-1")

    def fresh() -> str:
        """A turn on a source that holds one copy of the document and lists nothing."""
        library.docs.clear()
        library.chunked.clear()
        exclusion_rows.rows.clear()
        library.embedder.during = None
        world.leases.clear()
        world.states.clear()
        library.seed(src.source_id, "page-1")
        return str(ops._claim().claim)

    def after_the_next_claim(claim: str) -> None:
        ops._done(claim, listing="partial")  # the source is due again at once
        assert ops._claim().status == "claimed"
        assert library.copies(src.source_id) == [], "a copy of an excluded document is live"

    upload = ops._upload(revision="r2")
    # The exclusion first: the upload stores nothing.
    claim = fresh()
    _exclude(add=[uri])
    assert ops._put(claim, upload).status == "unchanged"
    assert library.copies(src.source_id) == []
    after_the_next_claim(claim)
    # The upload first: the exclusion retires what it stored.
    claim = fresh()
    assert ops._put(claim, upload).status == "stored"
    assert _exclude(add=[uri]).retired == [uri]
    assert library.copies(src.source_id) == []
    after_the_next_claim(claim)
    # The exclusion inside the upload, which read an empty list: its rows land over the
    # retired copy, and the claim retires them.
    claim = fresh()
    library.embedder.during = lambda: _run_inside(lambda: _exclude(add=[uri]))
    assert ops._put(claim, upload).status == "stored"
    assert len(_stored(exclusion_rows)) == 1 and library.copies(src.source_id) == [uri]
    after_the_next_claim(claim)


def test_the_claim_answer_carries_the_upstream_ids(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a claimed turn does not name the upstream ids of the source's list,
    when it names an address in their place, when it names the id of an entry whose
    address is not the one the source uploads that id to (the engine would skip a
    document an upload stores), when a source with no list answers anything but an
    empty one, or when the claim reads the list twice."""
    src, other = world.assign(), world.assign("maps")
    first = library.seed(src.source_id, "page-1")
    second = library.seed(src.source_id, "page/2 é")
    theirs = library.seed(other.source_id, "page-9")
    _exclude(add=[first, second])
    # A row edited by hand names another source's copy, and an address with no id.
    listed = (
        *_stored(exclusion_rows),
        Exclusion(theirs, "page-9", ""),
        Exclusion(assigned_uri(src.source_id, "page-3"), assigned_uri(src.source_id, "page-3"), ""),
    )
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode(listed))
    reads = len(exclusion_rows.reads)
    answers = {}
    while (answer := ops._claim()).status == "claimed":
        answers[answer.source.name] = answer.source
    assert answers["notes"].excluded == ["page-1", "page/2 é"]
    assert answers["maps"].excluded == []
    # One read of the list a claimed source: the one that retires its held copies.
    assert exclusion_rows.reads[reads:] == [(ORG, HOME, ("maps",)), (ORG, HOME, ("notes",))]
    assert theirs in library.docs
    wire = OPERATIONS_BY_NAME["knowledge.source.worker.claim"].output_model.model_json_schema()
    assert wire["$defs"]["KnowledgeSourceWorkerTurn"]["properties"]["excluded"]["maxItems"] == (
        exclusions.MAX_ENTRIES
    )


def test_a_list_changed_between_two_claims_is_read_fresh_each_turn(
    world: ops._World, library: ops._Library, copies: None, exclusion_rows: ExclusionRows
) -> None:
    """Three turns of one source with the list changed between them: an entry added,
    then the first one removed. Fails when a turn answers the list an earlier claim
    read, in either direction."""
    src = world.assign()
    first = library.seed(src.source_id, "page-1")
    second = library.seed(src.source_id, "page-2")

    def turn() -> list[str]:
        """The list a new turn of the source answers; the turn ends at once."""
        world.tick(30)
        answer = ops._claim()
        assert answer.status == "claimed"
        ops._done(answer.claim, listing="partial")  # the source is due again at once
        return list(answer.source.excluded)

    _exclude(add=[first])
    assert turn() == ["page-1"]
    _exclude(add=[second])
    assert turn() == ["page-1", "page-2"]
    _exclude(remove=[first])
    assert turn() == ["page-2"]
    _exclude(remove=[second])
    assert turn() == []


def test_a_native_source_does_not_write_an_excluded_page(
    world: ops._World,
    library: ops._Library,
    copies: None,
    exclusion_rows: ExclusionRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn of a source the sync worker reads itself stores a page on the
    source's list, refuses a page the list does not name, reads a list that does not
    decode as an empty one, can no longer retire a copy at a listed address, or reads a
    list for a mirrored source, which has none."""
    src = _shared(world)
    page = _shared_copy(library, src, "https://pages.example.com/rota", "Rota")
    other = "https://pages.example.com/tides"
    as_admin = principal("admin", subject="ada", namespaces=(HOME,))
    assert _exclude(as_admin, name="decks", add=[page]).retired == [page]
    wrote: list[str] = []
    deleted: list[str] = []

    async def upsert(request: Any, **_: Any) -> None:
        wrote.append(request.source_uri)

    async def delete(request: Any, **_: Any) -> Any:
        deleted.append(request.source_uri)
        return SimpleNamespace(deleted=library.docs.pop(request.source_uri, None) is not None)

    async def no_audit(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", delete)
    monkeypatch.setattr(source_sync.audit, "emit", no_audit)
    monkeypatch.setattr(catalog_tags, "trunk_repo_tag", lambda _src: "")

    async def write(uri: str, source: KnowledgeSource = src) -> bool:
        item = {"id": uri, "name": "A page", "modifiedTime": "2026-01-02T03:04:05Z"}
        return await source_sync.write_document(
            source, item, uri, "The text of a page.", ingested_format="markdown"
        )

    # A sentinel write lands first, so "nothing was written" is not an idle fake.
    assert asyncio.run(write(other)) and wrote == [other]
    # The check before the fetch and the one before the write both refuse the page.
    assert not asyncio.run(source_sync._may_write(src, page))
    assert not asyncio.run(write(page)) and wrote == [other]
    assert asyncio.run(source_sync._may_write(src, other))
    # A copy at a listed address, which a replica that does not read the list wrote, is
    # still the source's to retire.
    _shared_copy(library, src, page, "Rota")
    lookup = Decided("lookup")
    assert asyncio.run(source_sync.retire(src, page, decided=lookup)) and deleted == [page]
    # A list that does not decode is never read as empty: the write is refused, as a
    # failure the turn records, for a page the list may or may not name.
    exclusion_rows.rows[(ORG, HOME, "decks")] = (src.source_id, "{not json")
    with pytest.raises(exclusions.ExclusionsUnreadable):
        asyncio.run(write(other))
    assert wrote == [other]
    # Off the list the page is written again.
    assert _exclude(as_admin, name="decks", remove=[page]).excluded == 0
    assert asyncio.run(write(page)) and wrote == [other, page]
    # A mirrored source's turn reads its list too.
    mirrored = dataclasses.replace(
        src, name="private", access=domain.MIRRORED_ACCESS, mirror="mirror-of-private"
    )
    reads = len(exclusion_rows.reads)
    assert asyncio.run(write(page, mirrored)) and len(exclusion_rows.reads) == reads + 1


def _run_inside(call: Any) -> None:
    """Run `call`, which starts its own event loop, from inside a running one: on a
    thread, to its end."""
    failed: list[BaseException] = []

    def run() -> None:
        try:
            call()
        except BaseException as e:  # noqa: BLE001 — the test's thread reports it
            failed.append(e)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    assert not failed, failed


# -- removal ------------------------------------------------------------------------------


def test_removing_the_source_removes_its_list(
    registry: assigned._Registry, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a removed source leaves its list's entries stored, when a source added
    later under the same name reads the removed one's list, or when removing a source
    that has no list writes a row."""
    assert (assigned.ORG, assigned.HOME) == (ORG, HOME)
    assigned._assign()
    src = registry.rows["notes"]
    entry = Exclusion(assigned_uri(src.source_id, "page-1"), "page-1", "Tide tables")
    detail = exclusions.encode([entry])
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, detail)
    assigned._remove()
    assert registry.rows["notes"].active is False
    assert exclusion_rows.rows[(ORG, HOME, "notes")] == ("", "")
    assert exclusion_rows.writes == [(ORG, HOME, "notes", "", "")]
    # A list a failed write left behind names the removed source's id: the source that
    # takes the name next reads none.
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, detail)
    registry.queue.clear()  # the removed source's copies are retired: its name is free
    assigned._assign()
    later = registry.rows["notes"]
    assert later.source_id != src.source_id
    assert asyncio.run(app.held(later)) == ()
    assert asyncio.run(app.held(src)) == (entry,)
    # A source without a list: its removal reads the row and writes none.
    exclusion_rows.rows.clear()
    writes = len(exclusion_rows.writes)
    assigned._remove()
    assert len(exclusion_rows.writes) == writes


def test_a_source_retired_with_its_namespace_leaves_no_list(
    registry: assigned._Registry, exclusion_rows: ExclusionRows
) -> None:
    """Fails when a source retired because its namespace goes away keeps the titles of
    its excluded documents, or when its list is written empty before its row is
    inactive."""
    assigned._assign()
    src = registry.rows["notes"]
    entry = Exclusion(assigned_uri(src.source_id, "page-1"), "page-1", "Tide tables")
    exclusion_rows.rows[(ORG, HOME, "notes")] = (src.source_id, exclusions.encode([entry]))
    write = exclusion_rows.write
    active: list[bool] = []

    async def after_the_row(*args: Any, **kwargs: Any) -> None:
        active.append(registry.rows["notes"].active)
        await write(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(exclusion_store, "write", after_the_row)
        assert asyncio.run(source_ops.deactivate_namespace_sources(ORG, HOME)) == ["notes"]
    assert exclusion_rows.rows[(ORG, HOME, "notes")] == ("", "") and active == [False]


# -- the statements -----------------------------------------------------------------------


def test_the_list_is_one_row_read_by_key() -> None:
    """Fails when the read leaves `(org, namespace)` or the row's key, reads without
    `FINAL` or a `LIMIT`, sends a statement for no source, or the write stores the list
    anywhere but the source's own row."""
    ch = RecordingCH().on(
        "FROM loom.code_index_state",
        [
            {
                "state_key": "knowledge_source_exclusions:notes",
                "state_value": "id-1",
                "detail": "[]",
            }
        ],
    )
    found = asyncio.run(_READ(ORG, HOME, ["notes", "decks", "notes"], ch=ch))
    assert found == {"notes": exclusion_store.StoredList("id-1", "[]")}
    (statement,) = ch.statements()
    assert statement.sql == (
        "SELECT state_key, state_value, detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND state_key IN {keys:Array(String)} LIMIT {limit:UInt32}"
    )
    assert statement.params == {
        "org": ORG,
        "ns": HOME,
        "keys": ["knowledge_source_exclusions:decks", "knowledge_source_exclusions:notes"],
        "limit": 2,
    }
    assert asyncio.run(_READ(ORG, HOME, [], ch=ch)) == {} and len(ch.statements()) == 1
    asyncio.run(_WRITE(ORG, HOME, "notes", source_id="id-1", detail="[]", ch=ch))
    assert ch.inserted("loom.code_index_state") == [
        {
            "org": ORG,
            "namespace": HOME,
            "state_key": "knowledge_source_exclusions:notes",
            "state_value": "id-1",
            "detail": "[]",
        }
    ]


def test_the_named_copies_are_read_at_their_addresses() -> None:
    """Fails when the read of the copies an exclusion names leaves `(org, namespace)`,
    the sync's actor, the live rows or the source's own range or tag, reads a document's
    text, reads with no `LIMIT`, does not read the label columns that say whether a copy
    is labelled, or keeps a copy the caller's label scope leaves out."""
    prefix = assigned_prefix("00000000-0000-0000-0000-000000000001")
    held = prefix + "a" * 64
    ch = RecordingCH().on(
        "FROM loom.documents",
        [
            {
                "source_uri": held,
                "title": "Tide tables",
                "document_id": "page-1",
                "label_set_id": 0,
                "reach_removed": [],
            }
        ],
    )
    found = asyncio.run(
        source_store.copies_named(
            ORG, HOME, [held, prefix + "b" * 64, held], prefix=prefix, scope=None, ch=ch
        )
    )
    assert found == {held: source_store.NamedCopy("Tide tables", "page-1", labelled=False)}
    (statement,) = ch.statements()
    assert "label_set_id, reach_removed" in statement.sql
    assert "content" not in statement.sql.replace("content_sha256", "")
    documents = statement.sql.split("FROM loom.documents FINAL", 1)[1]
    for predicate in (
        "WHERE org = {org:String} AND namespace = {ns:String}",
        "source_uri IN {uris:Array(String)}",
        "startsWith(source_uri, {prefix:String})",
        "({tag:String} = '' OR has(tags, {tag:String}))",
        "actor = {actor:String} AND superseded_at IS NULL",
        "LIMIT {limit:UInt32}",
    ):
        assert predicate in documents, predicate
    assert statement.params == {
        "org": ORG,
        "ns": HOME,
        "uris": sorted({held, prefix + "b" * 64}),
        "prefix": prefix,
        "tag": "",
        "actor": domain.SYNC_WORKER_ACTOR,
        "limit": 2,
    }
    assert (
        asyncio.run(source_store.copies_named(ORG, HOME, [], tag="source:decks", scope=None, ch=ch))
        == {}
    )
    assert len(ch.statements()) == 1
    # A copy that carries a removal entry: labelled, kept by a scope that holds the entry
    # and left out by one that does not, judged as a row of the namespace read.
    marked = RecordingCH().on(
        "FROM loom.documents",
        [
            {
                "source_uri": held,
                "title": "Tide tables",
                "document_id": "page-1",
                "label_set_id": 0,
                "reach_removed": [LAPSED],
            }
        ],
    )

    def named(scope: LabelScope) -> dict[str, source_store.NamedCopy]:
        return asyncio.run(
            source_store.copies_named(ORG, HOME, [held], prefix=prefix, scope=scope, ch=marked)
        )

    assert named(LabelScope(targets=(HOME,))) == {
        held: source_store.NamedCopy("Tide tables", "page-1", labelled=True)
    }
    assert named(LabelScope(targets=(HOME,), unheld={HOME: (LAPSED,)})) == {}
    assert named(LabelScope(targets=("other",), unheld={"other": (LAPSED,)})) == {}


def test_the_decoder_refuses_what_the_encoder_does_not_write() -> None:
    """Fails when a row with an extra or missing field, a value that is not text, an
    entry without an address or two entries at one address reads as a list, or an empty
    row does not read as no list."""
    entry = Exclusion("source-doc:a", "page-1", "Tide tables")
    assert exclusions.decode("") == () and exclusions.encode([]) == ""
    assert exclusions.decode(exclusions.encode([entry])) == (entry,)
    good = entry._asdict()
    for bad in (
        {**good, "extra": ""},
        {k: v for k, v in good.items() if k != "title"},
        {**good, "document_id": 7},
        {**good, "source_uri": ""},
        "source-doc:a",
    ):
        with pytest.raises(exclusions.ExclusionsUnreadable):
            exclusions.decode(json.dumps([bad]))
    for detail in (json.dumps([good, good]), json.dumps({"entries": [good]}), "null", "0"):
        with pytest.raises(exclusions.ExclusionsUnreadable):
            exclusions.decode(detail)
    # An address listed twice keeps its first entry; a removed one can be added again.
    other = Exclusion("source-doc:a", "page-1", "Renamed")
    assert exclusions.changed((entry,), [other], []) == (entry,)
    assert exclusions.changed((entry,), [other], ["source-doc:a"]) == (other,)
