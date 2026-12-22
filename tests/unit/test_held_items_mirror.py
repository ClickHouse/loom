"""`knowledge.source.held` on a mirrored source: the held rows live in the namespace's live
mirror, which the registry row does not name and the handler looks up, and the list, a
release and a purge admit only the documents the caller may read now. An item of a
document it may not read is left out with no count, and named by id it answers as an
unknown id does; a check that cannot run refuses and writes nothing."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import NotFoundError, OverloadedError
from server.knowledge.api.models_held import KnowledgeSourceHeldInput
from server.knowledge.app import held_items as app
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.transcripts import Entry, recording_turn_map
from tests.unit.held_items_world import MIRROR, URI, VALUE, World, mirrored, row

OTHER = "kb://acme/board.md"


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
        return [
            SimpleNamespace(candidate={"namespace": m, "source_uri": u})
            for m, u in copies
            if u in w.readable
        ]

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


async def test_a_preview_names_only_the_turns_in_its_live_admitted_window(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    text, turn_map = recording_turn_map(
        [
            Entry(0, 10, "A", "First"),
            Entry(10, 20, "B", "word " * 40 + "here" + " word" * 40),
            Entry(20, 30, "C", "Last"),
        ],
        recording_start=None,
        item_time=None,
        recording_link="https://example.com/meeting",
    )
    meta = json.dumps(
        {"ingested_format": "transcript", "source_kind": "recording", "source_name": "calls"}
    )
    world.labels = {u: {"revision": 2, "metadata": meta} for u in (URI, OTHER)}
    world.pages = [
        [
            row(1, first_start=text.index("here"), preview="masked"),
            row(2, uri=OTHER),
            row(3, revision=1),
        ]
    ]
    key = (MIRROR, URI, 2)

    async def maps(org: str, keys: Any) -> Any:
        assert org == "acme" and keys == [key]
        return {key: turn_map}

    async def links(org: str, sources: Any) -> frozenset[Any]:
        assert org == "acme" and sources == {(MIRROR, "calls")}
        return frozenset()

    monkeypatch.setattr(app.discussion_hits.discussion_turns, "turn_maps_many", maps)
    monkeypatch.setattr(app.discussion_hits, "links_allowed", links)
    (item,) = (await call()).items
    assert item.discussion.speakers == ["B"]
    assert item.discussion.turns[0].char_start == turn_map.turns[1].char_start
    assert item.discussion.recording_link is None
    assert item.preview == "masked"
    assert "_cited" not in item.model_dump()


async def test_a_held_preview_masks_values_in_the_turn_map_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, turn_map = recording_turn_map(
        [Entry(0, 1, VALUE, "held")],
        recording_start=None,
        item_time=None,
        topic=f"Planning {VALUE}",
        recording_link=f"https://example.com/{VALUE}",
    )
    turn = replace(turn_map.turns[0], permalink=f"https://example.com/messages/{VALUE}")
    turn_map = replace(turn_map, turns=(turn,))
    world.labels = {
        URI: {
            "revision": 2,
            "title": f"Notes {VALUE}",
            "metadata": '{"ingested_format":"transcript"}',
        }
    }
    world.pages = [[row(first_start=0)]]

    async def maps(org: str, keys: Any) -> Any:
        return {(MIRROR, URI, 2): turn_map}

    monkeypatch.setattr(app.discussion_hits.discussion_turns, "turn_maps_many", maps)
    page = await call()
    assert VALUE not in page.model_dump_json()
    discussion = page.items[0].discussion
    assert discussion.topic.startswith("Planning ")
    assert discussion.speakers == [discussion.turns[0].speaker]
    assert discussion.recording_link is None
    assert discussion.turns[0].permalink == ""


@pytest.mark.parametrize("date", ["2026-11-03T14:00:00+00:00", "not a date"])
@pytest.mark.parametrize("as_text", [False, True])
async def test_a_preview_keeps_the_source_time_when_the_map_has_not_arrived(
    world: World, monkeypatch: pytest.MonkeyPatch, date: str, as_text: bool
) -> None:
    meta = {"source_kind": "slack", "source_modified_at": date}
    world.labels = {URI: {"revision": 2, "metadata": json.dumps(meta) if as_text else meta}}
    world.pages = [[row(first_start=0)]]

    async def maps(org: str, keys: Any) -> Any:
        assert keys == [(MIRROR, URI, 2)]
        return {}

    monkeypatch.setattr(app.discussion_hits.discussion_turns, "turn_maps_many", maps)
    (item,) = (await call()).items
    assert item.discussion.kind == "chat"
    assert item.discussion.time_precision == "section"
    assert item.discussion.turns == []
    expected = None if date == "not a date" else datetime.fromisoformat(date)
    assert item.discussion.item_time == expected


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
