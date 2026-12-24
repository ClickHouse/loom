"""`knowledge.source.held` on a mirrored source: the held rows live in the namespace's live
mirror, which the registry row does not name and the handler looks up, and the list, a
release and a purge admit only the documents the caller may read now. An item of a
document it may not read is left out with no count, and named by id it answers as an
unknown id does; a check that cannot run refuses and writes nothing. The list retains
the proof of the copies it lists, so they are checked again before the list is sent; a
release, a purge and a list that admitted no copy retain none."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import request_tail
from server.core.errors import NotFoundError, OverloadedError
from server.knowledge.api.models_held import KnowledgeSourceHeldInput
from server.knowledge.app import held_items as app
from server.knowledge.app.source_access import Admitted, ReadPlan
from tests.unit.held_items_world import (
    HELD_AT,
    MIRROR,
    PLACEHOLDER,
    URI,
    World,
    head,
    mirrored,
    row,
    source,
)

OTHER = "kb://acme/board.md"


def _copy(mirror: str, uri: str) -> Admitted:
    """An admitted copy as the plan's check answers it, with the fields a proof reads."""
    document = {
        "namespace": mirror,
        "source_uri": uri,
        "tags": [],
        "version": 50,
        "revision": 2,
        "ingested_at": HELD_AT,
    }
    return Admitted(mirror, {"namespace": mirror, "source_uri": uri}, document)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)
    w.src = mirrored()
    w.mirror = MIRROR
    w.readable = {URI}

    async def prepare(org: str, namespaces: list[str], **_: Any) -> ReadPlan:
        w.log.append(("prepare", namespaces))
        return w.plan

    async def admitted(plan: ReadPlan, namespace: str, copies: list[tuple[str, str]]) -> Any:
        w.log.append(("admitted", (namespace, copies)))
        return [_copy(m, u) for m, u in copies if u in w.readable]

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
    """A write's read of the copy retains no proof, so a release and a purge keep their
    stored answer; a list that admitted no copy and a list of a namespace source, whose
    documents every reader of the namespace reads, have no copy to prove."""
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


@pytest.mark.parametrize("ended", [False, True])
async def test_a_listed_copy_is_proved_again_before_the_list_is_sent(
    world: World, ended: bool
) -> None:
    """The request tail checks the proof the list retained before each frame: a list whose
    caller may still read the copy is sent, and one whose caller's access to the copy
    ended after the handler's check is refused with nothing sent."""

    async def check(candidates: list[dict[str, str]]) -> list[Admitted]:
        return [
            _copy(c["namespace"], c["source_uri"])
            for c in candidates
            if c["source_uri"] in world.readable
        ]

    world.plan = SimpleNamespace(  # type: ignore[assignment]
        check=check,
        failed=False,
        unread=False,
        current=lambda _item: True,
        current_evidence=lambda _evidence: True,
    )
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
