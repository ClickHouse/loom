"""`knowledge.source.held` on a mirrored or observed source: the held rows live in the
namespace's live mirror, which the registry row does not name and the handler looks up,
and the list, a release and a purge admit only the documents the caller may read now. An
item of a document it may not read is left out with no count, and named by id it answers
as an unknown id does; a check that cannot run refuses, and where it stands before the
call's writes nothing is written. The list retains one proof of the copies it lists,
once every page was read, and a release or a purge refused naming the copy (an
unconfirmed one, and one a legal hold refuses) retains the copy's proof, so each is
checked again before it is sent. A release or a purge a hold refuses after its decision
is stored admits the copy again for that proof, and names no copy it cannot admit. A
release or a purge that is not refused, a purge refused after its rewrite where the
holds cannot be read and a list that lists no copy retain none."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import request_tail
from server.core.errors import (
    HoldsUnreadableError,
    LegalHoldError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.knowledge.api.models_held import KnowledgeSourceHeldInput
from server.knowledge.app import held_items as app
from server.knowledge.app.source_access import Admitted, ReadPlan
from server.knowledge.domain import screen
from server.knowledge.domain.sources import MIRRORED_ACCESS, OBSERVED_ACCESS
from server.observability import degradations
from tests.unit.held_items_world import (
    HELD_AT,
    MIRROR,
    PLACEHOLDER,
    URI,
    World,
    head,
    row,
    source,
)

OTHER = "kb://acme/board.md"
# A copy whose held row a second page of rows holds, and a copy the caller may read whose
# held row is of an older revision.
LATER = "kb://acme/later.md"
STALE = "kb://acme/stale.md"


def _copy(mirror: str, uri: str, rewrites: int = 0) -> Admitted:
    """An admitted copy as the plan's check answers it, with the fields a proof reads: its
    head as stored after `rewrites` rewrites, each a new version and the next revision."""
    document = {
        "namespace": mirror,
        "source_uri": uri,
        "tags": [],
        "version": 50 + rewrites,
        "revision": 2 + rewrites,
        "ingested_at": HELD_AT,
    }
    return Admitted(mirror, {"namespace": mirror, "source_uri": uri}, document)


@pytest.fixture(params=[MIRRORED_ACCESS, OBSERVED_ACCESS])
def world(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> World:
    """A source whose copies live in the mirror, as the registry reads it (naming no
    mirror): every case holds for an observed source as for a mirrored one."""
    w = World().install(monkeypatch)
    w.src = source(access=request.param)
    w.mirror = MIRROR
    w.readable = {URI}

    async def prepare(org: str, namespaces: list[str], **_: Any) -> ReadPlan:
        w.log.append(("prepare", namespaces))
        return w.plan

    async def admitted(plan: ReadPlan, namespace: str, copies: list[tuple[str, str]]) -> Any:
        w.log.append(("admitted", (namespace, copies)))
        return [_copy(m, u, len(w.events("stored"))) for m, u in copies if u in w.readable]

    monkeypatch.setattr(app.source_access, "prepare", prepare)
    monkeypatch.setattr(app.source_documents, "admitted_copies", admitted)
    return w


def call(**over: Any) -> Any:
    body = {"org": "acme", "namespace": "docs", "name": "wiki", **over}
    return app.handle_knowledge_source_held(KnowledgeSourceHeldInput(**body))


async def test_the_list_reads_the_mirror_and_leaves_out_what_the_caller_may_not_read(
    world: World,
) -> None:
    world.pages = [[row(1, namespace=MIRROR), row(2, uri=OTHER, namespace=MIRROR)]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}, OTHER: {"revision": 2}}
    out = await call()
    assert [i.source_uri for i in out.items] == [URI]
    assert world.events("mirrors_of") == [["docs"]]
    assert world.events("listed")[0][0] == MIRROR
    # The source's own namespace is checked, its mirror's copies admitted.
    assert world.events("prepare") == [["docs"]]
    assert world.events("admitted") == [("docs", [(MIRROR, OTHER), (MIRROR, URI)])]


async def test_copies_the_caller_may_not_read_end_a_list_as_older_revisions_do(
    world: World,
) -> None:
    """Rows of copies the caller may not read fill every page one call reads: the answer
    lists none and says so in the note rows of older revisions give, which names no row
    and no count, and its cursor reads on past them."""
    pages = [
        [row(n, uri=OTHER, namespace=MIRROR) for n in range(i * app._PAGE, (i + 1) * app._PAGE)]
        for i in range(app._PAGES_MAX)
    ]
    world.pages = [*pages, [row(9000, namespace=MIRROR)]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}, OTHER: {"revision": 2}}
    degradations.begin()
    out = await call()
    assert out.items == [] and out.next_cursor
    assert degradations.current() == ["knowledge.source.held: list_capped"]
    degradations.begin()
    second = await call(cursor=out.next_cursor)
    assert [i.source_uri for i in second.items] == [URI] and second.next_cursor == ""
    assert degradations.current() == []


async def test_a_release_reads_the_item_in_the_mirror(world: World) -> None:
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert world.events("item") == [(MIRROR, "wiki", held["item_id"])]
    assert out.state == "released"


async def test_a_check_that_cannot_run_lists_nothing(world: World) -> None:
    world.plan.failed = True
    world.pages = [[row(1)]]
    world.labels = {URI: {"revision": 2}}
    with pytest.raises(OverloadedError) as caught:
        await call()
    assert caught.value.to_detail()["retry_after_s"] == 30


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_an_unreadable_item_answers_as_an_unknown_id_and_writes_nothing(
    world: World, action: str
) -> None:
    hidden = row(2, uri=OTHER)
    world.rows = {hidden["item_id"]: hidden}
    with pytest.raises(NotFoundError) as unreadable:
        await call(action=action, item_id=hidden["item_id"], confirm=hidden["item_id"])
    world.rows = {}
    with pytest.raises(NotFoundError) as unknown:
        await call(action=action, item_id=hidden["item_id"], confirm=hidden["item_id"])
    assert unreadable.value.to_detail() == unknown.value.to_detail()
    assert world.events("insert") == world.events("audit") == world.events("removal") == []


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_a_failed_check_on_a_release_or_purge_refuses_and_writes_nothing(
    world: World, action: str
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.plan.unread = True
    with pytest.raises(OverloadedError):
        await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    assert world.events("insert") == world.events("audit") == []


async def test_a_mirrored_source_with_no_mirror_holds_nothing(world: World) -> None:
    world.mirror = ""
    out = await call()
    assert out.items == [] and world.events("listed") == []
    with pytest.raises(NotFoundError):
        await call(action="release", item_id=row(1)["item_id"])
    assert world.events("item") == []


async def _kept_a_proof(run: Callable[[], Awaitable[Any]]) -> bool:
    """Whether the call `run` makes under a request tail retained a publication proof."""
    kept: list[bool] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        await run()
        kept.append(request_tail.retains_publication())

    async def deliver(message: dict[str, Any]) -> None:
        return None

    await request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    return kept[0]


async def test_the_list_keeps_the_proof_of_the_copies_it_lists(world: World) -> None:
    world.pages = [[row(1, namespace=MIRROR)]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}

    async def listed() -> None:
        assert [i.source_uri for i in (await call()).items] == [URI]

    assert await _kept_a_proof(listed)


@pytest.mark.parametrize("shape", ["release", "purge", "unreadable", "namespace"])
async def test_a_release_a_purge_and_an_empty_list_keep_no_proof(world: World, shape: str) -> None:
    """A release and a purge that go on to write discard the copy's proof, so they keep
    their stored answer; a list that admitted no copy and a list of a namespace source,
    whose documents every reader of the namespace reads, have no copy to prove."""
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.pages = [[held]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}
    if shape == "unreadable":
        world.readable = set()
    if shape == "namespace":
        world.src, world.mirror = source(), ""

    async def called() -> None:
        if shape in ("release", "purge"):
            out = await call(action=shape, item_id=held["item_id"], confirm=held["item_id"])
            assert out.state == ("released" if shape == "release" else "purged")
        else:
            listed = [i.source_uri for i in (await call()).items]
            assert listed == ([URI] if shape == "namespace" else [])

    assert not await _kept_a_proof(called)


def _proving(world: World) -> Any:
    """A read plan whose check answers the copies the caller may read now, as the request
    tail asks it before each frame; `proved` holds the addresses each check was asked."""
    proved: list[list[str]] = []

    async def check(candidates: list[dict[str, str]]) -> list[Admitted]:
        proved.append([c["source_uri"] for c in candidates])
        return [
            _copy(c["namespace"], c["source_uri"], len(world.events("stored")))
            for c in candidates
            if c["source_uri"] in world.readable
        ]

    return SimpleNamespace(
        check=check,
        failed=False,
        unread=False,
        current=lambda _item: True,
        current_evidence=lambda _evidence: True,
        proved=proved,
    )


@pytest.mark.parametrize("ended", [False, True])
async def test_a_listed_copy_is_proved_again_before_the_list_is_sent(
    world: World, ended: bool
) -> None:
    """The request tail checks the proof the list retained before each frame: a list whose
    caller may still read the copy is sent, and one whose caller's access to the copy
    ended after the handler's check is refused with nothing sent."""

    world.plan = _proving(world)
    world.pages = [[row(1, namespace=MIRROR)]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        out = await call()
        assert [i.source_uri for i in out.items] == [URI]
        if ended:  # the copy's access list no longer admits the caller
            world.readable.clear()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": out.model_dump_json().encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    if not ended:
        await answer
        assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
        assert URI.encode() in sent[-1]["body"]
        return
    with pytest.raises(request_tail.RequiredTailError):
        await answer
    assert sent == []


@pytest.mark.parametrize("second_page_read", [True, False])
async def test_a_list_of_two_pages_keeps_one_proof_of_the_copies_it_lists(
    world: World, monkeypatch: pytest.MonkeyPatch, second_page_read: bool
) -> None:
    """A list that reads two pages retains one proof once both were read, of the copies
    whose values it lists: a copy the caller may read whose row is of an older revision
    is not proved. When the second page's check cannot run the call raises its 503 with
    a retry time and no proof stands, so the request tail sends that answer."""
    plan = world.plan = _proving(world)
    world.readable = {URI, STALE, LATER}
    first = [
        row(1, namespace=MIRROR),
        row(2, uri=STALE, revision=1, namespace=MIRROR),
        *(row(n, uri=OTHER, namespace=MIRROR) for n in range(3, app._PAGE + 1)),
    ]
    world.pages = [first, [row(app._PAGE + 1, uri=LATER, namespace=MIRROR)]]
    world.labels = {u: {"revision": 2, "title": "Runbook"} for u in (URI, STALE, OTHER, LATER)}
    admitted = app.source_documents.admitted_copies

    async def second_cannot_run(plan: Any, namespace: str, copies: Any) -> Any:
        if world.events("admitted"):
            plan.failed = True
            return []
        return await admitted(plan, namespace, copies)

    if not second_page_read:
        monkeypatch.setattr(app.source_documents, "admitted_copies", second_cannot_run)
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        try:
            status, body = 200, (await call()).model_dump_json()
        except OverloadedError as retry:
            status, body = 503, json.dumps(retry.to_detail())
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": body.encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    await request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    assert len(world.events("listed")) == 2
    answer = json.loads(sent[-1]["body"])
    if second_page_read:
        assert sent[0]["status"] == 200
        assert [i["source_uri"] for i in answer["items"]] == [URI, LATER]
        # One proof of the two copies listed, checked before each of the two frames.
        assert plan.proved == [[URI, LATER]] * 2
    else:
        assert (sent[0]["status"], answer["retry_after_s"]) == (503, 30)
        assert plan.proved == []


@pytest.mark.parametrize(("confirmed", "ended"), [(False, False), (False, True), (True, True)])
async def test_an_unconfirmed_release_keeps_the_proof_of_the_copy_its_refusal_names(
    world: World, confirmed: bool, ended: bool
) -> None:
    """The refusal of an unconfirmed release names the copy's title and address, so the
    call retains the copy's proof and the request tail checks it before the refusal is
    sent: it is sent while the caller may read the copy, and refused with nothing sent
    once the copy's access list no longer admits the caller. A confirmed release answers
    nothing of the copy, keeps no proof and is sent."""
    world.plan = _proving(world)
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        confirm = held["item_id"] if confirmed else ""
        try:
            out = await call(action="release", item_id=held["item_id"], confirm=confirm)
            status, body = 200, out.model_dump_json()
        except ValidationError as refused:
            status, body = 422, json.dumps(refused.to_detail())
        assert (status == 200) is confirmed
        assert request_tail.retains_publication() is not confirmed
        if ended:
            world.readable.clear()
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": body.encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    if not confirmed and ended:
        with pytest.raises(request_tail.RequiredTailError):
            await answer
        assert sent == []
        return
    await answer
    detail = json.loads(sent[-1]["body"])
    if confirmed:
        assert sent[0]["status"] == 200 and URI not in str(detail)
    else:
        assert (sent[0]["status"], detail["code"]) == (422, "CONFIRM_REQUIRED")
        assert (detail["document"], detail["source_uri"]) == ("Runbook", URI)


@pytest.mark.parametrize("ended", [False, True])
async def test_a_purge_refused_by_a_legal_hold_keeps_the_proof_of_the_copy_its_refusal_names(
    world: World, ended: bool
) -> None:
    """A confirmed purge of a document a legal hold covers is refused naming the copy's
    address, so the call keeps the copy's proof past its confirm: the refusal is sent
    while the caller may read the copy, and refused with nothing sent once the copy's
    access list no longer admits the caller. Nothing is written."""
    world.plan = _proving(world)
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    world.on_hold = True
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        with pytest.raises(LegalHoldError) as refused:
            await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
        assert request_tail.retains_publication()
        if ended:
            world.readable.clear()
        body = json.dumps(refused.value.to_detail())
        await send({"type": "http.response.start", "status": 423, "headers": []})
        await send({"type": "http.response.body", "body": body.encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    if ended:
        with pytest.raises(request_tail.RequiredTailError):
            await answer
        assert sent == []
    else:
        await answer
        detail = json.loads(sent[-1]["body"])
        assert (sent[0]["status"], detail["code"]) == (423, "LEGAL_HOLD")
        assert (detail["namespace"], detail["held"]) == (MIRROR, [URI])
    assert world.events("holds") == [("acme", MIRROR, [URI], "delete", True)]
    # Refused at the first read, with the first proof kept: the copy is not admitted again.
    assert len(world.events("admitted")) == 1
    assert world.events("insert") == world.events("audit") == world.events("removal") == []


@pytest.mark.parametrize("ended", [False, True])
async def test_a_purge_refused_before_its_delete_keeps_the_proof_of_the_copy_its_refusal_names(
    world: World, ended: bool
) -> None:
    """A purge reads the mirror's holds again after its rewrite. A hold that covers the
    copy there refuses the call naming the copy's address, so the call admits the copy
    again, at the head the purge rewrote, and retains that proof: the refusal is sent
    while the caller may read the copy, and refused with nothing sent once the copy's
    access list no longer admits the caller. The decision and the masked head are stored
    and audited, and no version is deleted."""
    world.plan = _proving(world)
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.hold_after_rewrite = True
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        with pytest.raises(LegalHoldError) as refused:
            await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
        assert request_tail.retains_publication()
        if ended:
            world.readable.clear()
        body = json.dumps(refused.value.to_detail())
        await send({"type": "http.response.start", "status": 423, "headers": []})
        await send({"type": "http.response.body", "body": body.encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    if ended:
        with pytest.raises(request_tail.RequiredTailError):
            await answer
        assert sent == []
    else:
        await answer
        detail = json.loads(sent[-1]["body"])
        assert (sent[0]["status"], detail["code"]) == (423, "LEGAL_HOLD")
        assert (detail["namespace"], detail["held"]) == (MIRROR, [URI])
    # Both reads bind the mirror, where the row and the document live: the source's own
    # namespace is `docs`. Each is sent as a namespace admin's, whom the op requires.
    assert world.events("holds") == [("acme", MIRROR, [URI], "delete", True)] * 2
    ((decision,),) = world.events("insert")
    assert decision["state"] == "purged" and len(world.events("upsert")) == 1
    assert world.events("removal") == world.events("purge") == world.events("drop") == []
    assert len(world.events("audit")) == 1


@pytest.mark.parametrize("action", ["purge", "release"])
@pytest.mark.parametrize("second", ["ended", "unchecked"])
async def test_a_refusal_after_the_stored_decision_names_no_copy_it_cannot_admit_again(
    world: World, monkeypatch: pytest.MonkeyPatch, second: str, action: str
) -> None:
    """The copy a purge's second refusal names is admitted again once the head is
    rewritten, and the copy a release's refusal names once a legal hold refuses its
    document write. A caller whose access to the copy ended before that is answered as
    for an unknown id, and a check that cannot run there answers 503 with a retry time
    and says that what the call stored stands. Neither names the copy or keeps a proof.
    The decision is stored and audited; a purge's masked head is stored too, and no
    version is deleted."""
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    if action == "purge":
        world.hold_after_rewrite = True
    else:
        world.upsert_error = LegalHoldError("on hold", namespace=MIRROR, held=[URI])
    admitted = app.source_documents.admitted_copies

    async def after_the_write(plan: Any, namespace: str, copies: Any) -> Any:
        if world.events("upsert") and second == "ended":
            world.readable.clear()
        if world.events("upsert") and second == "unchecked":
            plan.unread = True
        return await admitted(plan, namespace, copies)

    monkeypatch.setattr(app.source_documents, "admitted_copies", after_the_write)
    refused: list[NotFoundError | OverloadedError] = []

    async def called() -> None:
        with pytest.raises((NotFoundError, OverloadedError)) as caught:
            await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
        refused.append(caught.value)

    assert not await _kept_a_proof(called)
    detail = refused[0].to_detail()
    assert URI not in str(detail)
    assert len(world.events("admitted")) == 2
    ((decision,),) = world.events("insert")
    assert len(world.events("upsert")) == 1 and len(world.events("audit")) == 1
    if action == "purge":
        assert world.events("holds") == [("acme", MIRROR, [URI], "delete", True)] * 2
        assert decision["state"] == "purged"
        assert world.events("removal") == world.events("purge") == world.events("drop") == []
    else:
        assert world.events("holds") == [] and decision["state"] == "released"
    if second == "unchecked":
        assert isinstance(refused[0], OverloadedError)
        assert detail["retry_after_s"] == 30 and "stored stands" in detail["message"]
        return
    world.rows = {}
    with pytest.raises(NotFoundError) as unknown:
        await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    assert isinstance(refused[0], NotFoundError) and detail == unknown.value.to_detail()


@pytest.mark.parametrize("ended", [False, True])
async def test_a_repeated_purge_refused_before_its_delete_keeps_the_proof_of_the_copy_it_names(
    world: World, ended: bool
) -> None:
    """A repeat of a purge whose row is decided and whose head is masked stores no
    decision and writes no document. A hold that covers the copy from the purge's second
    read on refuses the call naming the copy's address, so the call admits the copy
    again and retains that proof: the refusal is sent while the caller may read the
    copy, and refused with nothing sent once the copy's access list no longer admits the
    caller. No removal runs."""
    world.plan = _proving(world)
    held = row(1, namespace=MIRROR, state="purged", sealed_span="", preview="")
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {screen.mask('github_token')} here", revision=3)}
    world.hold_from_read = 2
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        with pytest.raises(LegalHoldError) as refused:
            await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
        assert request_tail.retains_publication()
        if ended:
            world.readable.clear()
        body = json.dumps(refused.value.to_detail())
        await send({"type": "http.response.start", "status": 423, "headers": []})
        await send({"type": "http.response.body", "body": body.encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    if ended:
        with pytest.raises(request_tail.RequiredTailError):
            await answer
        assert sent == []
    else:
        await answer
        detail = json.loads(sent[-1]["body"])
        assert (sent[0]["status"], detail["code"]) == (423, "LEGAL_HOLD")
        assert (detail["namespace"], detail["held"]) == (MIRROR, [URI])
    assert world.events("holds") == [("acme", MIRROR, [URI], "delete", True)] * 2
    assert len(world.events("admitted")) == 2
    assert world.events("insert") == world.events("upsert") == world.events("removal") == []


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("ended", [False, True])
async def test_a_release_a_legal_hold_refuses_keeps_the_proof_of_the_copy_its_refusal_names(
    world: World, ended: bool, repeat: bool
) -> None:
    """A confirmed release whose document write a legal hold refuses is refused naming
    the copy's address, so the call admits the copy again and retains that proof, as a
    purge does: the refusal is sent while the caller may read the copy, and refused with
    nothing sent once the copy's access list no longer admits the caller. The handler
    reads no hold for a release, and the decision is stored and audited."""
    world.plan = _proving(world)
    held = row(1, namespace=MIRROR, state="released" if repeat else "held")
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.upsert_error = LegalHoldError("on hold", namespace=MIRROR, held=[URI])
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        with pytest.raises(LegalHoldError) as refused:
            await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
        assert request_tail.retains_publication()
        if ended:
            world.readable.clear()
        body = json.dumps(refused.value.to_detail())
        await send({"type": "http.response.start", "status": 423, "headers": []})
        await send({"type": "http.response.body", "body": body.encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    if ended:
        with pytest.raises(request_tail.RequiredTailError):
            await answer
        assert sent == []
    else:
        await answer
        detail = json.loads(sent[-1]["body"])
        assert (sent[0]["status"], detail["code"]) == (423, "LEGAL_HOLD")
        assert (detail["namespace"], detail["held"]) == (MIRROR, [URI])
    assert world.events("holds") == []
    assert [d["state"] for (d,) in world.events("insert")] == ([] if repeat else ["released"])
    assert len(world.events("upsert")) == 1
    assert len(world.events("admitted")) == 2
    assert len(world.events("audit")) == 1


async def test_holds_unread_before_a_purges_delete_keep_no_proof_of_the_copy(
    world: World,
) -> None:
    """Holds that cannot be read at a purge's second read refuse the call with a 503
    that names no copy: the copy is not admitted again, the call retains no proof, and
    the refusal is sent with no check before it. The decision and the masked head are
    stored and audited, and no removal runs."""
    plan = world.plan = _proving(world)
    held = row(1, namespace=MIRROR)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.holds_unread_from = 2
    sent: list[dict[str, Any]] = []

    async def serve(scope: Any, receive: Any, send: Any) -> None:
        with pytest.raises(HoldsUnreadableError) as refused:
            await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
        assert not request_tail.retains_publication()
        body = json.dumps(refused.value.to_detail())
        await send({"type": "http.response.start", "status": 503, "headers": []})
        await send({"type": "http.response.body", "body": body.encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    await request_tail.RequestTailMiddleware(serve)({"type": "http"}, None, deliver)
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert (sent[0]["status"], json.loads(sent[-1]["body"])["code"]) == (503, "HOLDS_UNREADABLE")
    assert world.events("holds") == [("acme", MIRROR, [URI], "delete", True)] * 2
    assert len(world.events("admitted")) == 1 and plan.proved == []
    ((decision,),) = world.events("insert")
    assert decision["state"] == "purged" and len(world.events("upsert")) == 1
    assert world.events("removal") == world.events("purge") == world.events("drop") == []
    assert len(world.events("audit")) == 1
