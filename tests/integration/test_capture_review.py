"""A session capture sent with `proposed` waits for its writer's review where the
namespace is the writer's own: no read serves it, the writer's listing names it, a text
the writer dropped is refused when captured again, and the same text captured in a later
session folds into the waiting row. Elsewhere `proposed` is named in `ignored_args` and
the capture is served.

The extraction runs in this process, under the fake model answering one fact per
`Note <key> reads <text>.`; reads and decisions go to the server. Skips without
LOOM_BASE_URL."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from server.core import pg
from server.core.ch import get_client
from server.memory.api.models_bulk import MemorySetFromMessagesInput, MemorySetFromMessagesOutput
from server.memory.app import extraction_queue
from server.memory.app.extract.handler import handle_memory_set_from_messages
from server.memory.domain.provenance import pipeline_actor
from server.memory.domain.trust import actor_for
from server.memory.store import usage
from tests.integration._eventually import wait_until
from tests.integration.test_proposals_own import _Space, needs_own, needs_sign_in

NOTE = re.compile(r"Note (\w+) reads ([^.]+)\.")
KEPT, DROPPED = "deploy_day", "standup_time"
SAID = (
    "Note deploy_day reads deploys run on Tuesdays. Note standup_time reads standup moves to ten."
)
# The actor the server names for `_Space.agent`'s token, which the in-process capture
# writes as.
WRITER = actor_for("sa:agent", is_service_account=True)


@pytest.fixture()
def space(control_plane_url: str, mint_test_token: Callable[..., str]) -> _Space:
    return _Space(control_plane_url, mint_test_token)


@pytest.fixture
def notes(require_fake_llm: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake model of this process answers one fact for each `Note <key> reads
    <text>.` of the messages, under that key, so a test can name the keys it captures."""
    from server.llm import fake

    def _facts(user: str, *, agent_rules: bool = False) -> dict[str, Any]:
        current = user.rpartition("current_messages (extract from these):")[2]
        return {
            "facts": [
                {"key": m[1], "value": m[2], "source_message_indices": [0]}
                for m in NOTE.finditer(current)
            ]
        }

    monkeypatch.setattr(fake, "_extract_facts_from_user_prompt", _facts)


@pytest.fixture
async def connected() -> AsyncIterator[None]:
    ch = get_client()
    await ch.connect()
    if pg.enabled():
        await pg.open_pool()
    try:
        yield
    finally:
        if pg.enabled():
            await pg.close_pool()
        await ch.disconnect()


async def _capture(
    space: _Space, session: str, *, defer: bool = False, said: str = SAID
) -> MemorySetFromMessagesOutput:
    """`said` captured from `session` with `proposed`, as the space's agent writes it."""
    request = MemorySetFromMessagesInput(
        **space.scope,
        agent="a",
        session_id=session,
        proposed=True,
        defer=defer,
        messages=[{"role": "user", "content": said}],
    )
    with pipeline_actor(WRITER):
        return await handle_memory_set_from_messages(request)


async def _replay(space: _Space) -> int:
    """Run the namespace's one queued capture as the worker does; the rows it wrote."""
    [row] = await extraction_queue.claim_batch(
        limit=10,
        lease_seconds=300,
        org_filter=space.org,
        namespace_filter=space.scope["namespace"],
        exclude_orgs=(),
    )
    written = await extraction_queue.replay_row(row)
    await extraction_queue.mark_done(row, written=written)
    return written


def _waiting(space: _Space, n: int) -> dict[str, dict[str, Any]]:
    """The writer's listed captures by key, once it lists `n`."""

    def listed() -> dict[str, dict[str, Any]] | None:
        page = space.mine(space.agent)
        return {p["memory_key"]: p for p in page["proposals"]} if page["total"] == n else None

    return wait_until(listed, max_wait=15, description=f"{n} captures to be listed")


def _served(space: _Space, **more: Any) -> set[str]:
    page = space.call("memory.list", {"agent": "a", "session_id": "s1", **more}, space.agent)
    return {m["memory_key"] for m in page["entries"]}


@needs_own
async def test_a_held_capture_waits_and_a_dropped_text_is_not_proposed_again(
    notes: None, space: _Space, connected: None
) -> None:
    """Fails when a deferred capture held for review is served, is missing from its
    writer's listing, is proposed again once its writer dropped the text, or lands as a
    second waiting row when the same text is captured in a later session."""
    first = await _capture(space, "s1", defer=True)
    assert first.deferred and first.ignored_args == [], first
    assert await _replay(space) == 2
    waiting = _waiting(space, 2)
    assert {k: p["seen_count"] for k, p in waiting.items()} == {KEPT: 1, DROPPED: 1}
    assert _served(space) == set()
    assert _served(space, include_proposed=True) == {KEPT, DROPPED}

    dropped = {DROPPED: waiting[DROPPED]["content_sha256"]}
    r = space.decide("reject", dropped, space.agent)
    assert r.status_code == 200 and r.json()["results"][0]["code"] == "", r.text[:400]

    again = await _capture(space, "s2")
    assert [f.model_dump() for f in again.refused] == [
        {"memory_key": DROPPED, "verdict": "rejected_before"}
    ], again
    # The kept text folds into its waiting row: no version, nothing proposed.
    assert again.proposed == [] and [(w.memory_key, w.version) for w in again.written] == [
        (KEPT, 0)
    ], again

    # The fold's `evidence` event, buffered in this process, lands before it is counted.
    assert await usage.drain(wait_s=10)

    def seen_twice() -> dict[str, Any] | None:
        row = _waiting(space, 1)[KEPT]
        return row if row["seen_count"] == 2 else None

    wait_until(seen_twice, max_wait=30, description="the recapture to count on the waiting row")


@needs_sign_in
def test_a_namespace_not_the_writers_own_serves_the_capture(space: _Space) -> None:
    """Fails when a capture sent with `proposed` to a namespace that is not its writer's
    own is held, or when the answer does not name `proposed` as ignored."""
    body = {
        "agent": "a",
        "session_id": "s1",
        "proposed": True,
        "messages": [{"role": "user", "content": SAID}],
    }
    out = space.call("memory.set_from_messages", body, space.agent)
    assert out["written"] and out["proposed"] == [], out
    assert out["ignored_args"] == ["proposed"], out


@needs_sign_in
def test_a_capture_waits_unseen_by_all_but_its_writer(space: _Space) -> None:
    """Fails when, in a namespace that is not the caller's own, the listing, its count or
    the Review queue badge shows a writer's capture to another caller, or hides it from
    its writer. A proposal for the whole namespace stays seen by all."""
    space.propose("held", "Deploys run on Tuesdays", space.agent)
    space.propose("plain", "The release is frozen", space.other, capture=False)

    def keys(token: str) -> set[str]:
        page = space.call("memory.proposals", {}, token)
        return {p["memory_key"] for p in page["proposals"]}

    wait_until(lambda: keys(space.agent) == {"held", "plain"} or None, max_wait=15)
    for token, seen in ((space.agent, 2), (space.other, 1), (space.admin, 1)):
        assert space.call("memory.proposals", {"count_only": True}, token)["total"] == seen
        badge = space.call("conflicts.list", {"count_only": True, "fresh": True}, token)
        assert badge["proposals"] == seen, badge
    assert keys(space.other) == keys(space.admin) == {"plain"}


def _hold(space: _Space, text: str, *, pinned: bool = False) -> str:
    """The writer's live fact under `KEPT` from an earlier session; returns its id."""
    body = {"agent": "a", "memory_key": KEPT, "value": text, "session_id": "s0"}
    wrote = space.call("memory.pin" if pinned else "memory.set", body, space.agent)
    return str(wrote["memory_id"])


async def _rows(space: _Space, *ids: str) -> dict[str, dict[str, Any]]:
    """The stored head of each id: its status, what superseded it and its pin."""
    rows = await get_client().query_all(
        "SELECT toString(memory_id) AS id, status, toString(superseded_by) AS by, pinned"
        " FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND toString(memory_id) IN {ids:Array(String)}",
        params={"org": space.org, "ns": space.scope["namespace"], "ids": list(ids)},
    )
    return {r["id"]: r for r in rows}


def _siblings(waiting: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {k: p for k, p in waiting.items() if re.fullmatch(rf"{KEPT}_r[0-9a-f]{{6}}", k)}


@needs_own
async def test_a_capture_over_a_held_key_waits_beside_it_and_its_keep_replaces_it(
    notes: None, space: _Space, connected: None
) -> None:
    """Fails when a capture over a key that holds its writer's fact is refused or written
    over it, when the waiting row loses its cited turn, when the listing does not name the
    row a keep replaces, or when the keep leaves the old row served beside the new one."""
    old = _hold(space, "deploys run on Mondays")
    out = await _capture(space, "s1")
    assert out.refused == [], out
    [(sibling, row)] = _siblings(_waiting(space, 2)).items()
    assert sorted(out.proposed) == sorted([sibling, DROPPED]), out
    assert [r["memory_id"] for r in row["replaces"]] == [old], row
    assert (row["replaces_total"], row["flagged_total"]) == (1, 0), row
    assert row["replaces"][0]["value_preview"] == "deploys run on Mondays", row

    # The waiting row keeps the turn the extractor cited for it.
    links = await get_client().query_all(
        "SELECT support_type FROM loom.memory_belief_sources FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
        params={"org": space.org, "ns": space.scope["namespace"], "key": sibling},
    )
    assert [r["support_type"] for r in links] == ["extracted_from"], links

    kept = space.decide("accept", {sibling: row["content_sha256"]}, space.agent)
    assert kept.status_code == 200 and kept.json()["results"][0]["code"] == "", kept.text[:400]
    heads = await _rows(space, old, row["memory_id"])
    assert heads[row["memory_id"]]["status"] == "active", heads
    assert (heads[old]["status"], heads[old]["by"]) == ("superseded", row["memory_id"]), heads


@needs_own
async def test_two_siblings_kept_in_one_round_leave_one_served(
    notes: None, space: _Space, connected: None
) -> None:
    """Fails when two captures that replace one held row, kept in one call, leave more
    than one of the three served."""
    old = _hold(space, "deploys run on Mondays")
    await _capture(space, "s1", said="Note deploy_day reads deploys run on Tuesdays.")
    await _capture(space, "s2", said="Note deploy_day reads deploys run on Fridays.")
    siblings = _siblings(_waiting(space, 2))
    assert len(siblings) == 2, siblings
    for row in siblings.values():
        assert old in [r["memory_id"] for r in row["replaces"]], row
    hashes = {k: p["content_sha256"] for k, p in siblings.items()}
    kept = space.decide("accept", hashes, space.agent)
    assert kept.status_code == 200, kept.text[:400]
    assert {x["code"] for x in kept.json()["results"]} == {""}, kept.text[:400]
    first, last = (siblings[k]["memory_id"] for k in sorted(siblings))
    heads = await _rows(space, old, first, last)
    statuses = {i: h["status"] for i, h in heads.items()}
    assert statuses == {old: "superseded", first: "superseded", last: "active"}, statuses


@needs_own
async def test_a_rule_changed_again_replaces_the_sibling_kept_last(
    notes: None, space: _Space, connected: None
) -> None:
    """Fails when a rule changed in a second session and kept, then changed again in a
    third under the same key, leaves the third capture at that key (it holds nothing
    since the first keep), does not list the kept sibling as what it replaces, or leaves
    more than one version served once kept."""
    old = _hold(space, "deploys run on Mondays")
    await _capture(space, "s1", said="Note deploy_day reads deploys run on Tuesdays.")
    [(first_key, first)] = _siblings(_waiting(space, 1)).items()
    kept = space.decide("accept", {first_key: first["content_sha256"]}, space.agent)
    assert kept.status_code == 200 and kept.json()["results"][0]["code"] == "", kept.text[:400]

    out = await _capture(space, "s2", said="Note deploy_day reads deploys run on Fridays.")
    assert out.refused == [], out
    [(last_key, last)] = _siblings(_waiting(space, 1)).items()
    assert last_key != first_key, last
    assert [r["memory_id"] for r in last["replaces"]] == [first["memory_id"]], last
    kept = space.decide("accept", {last_key: last["content_sha256"]}, space.agent)
    assert kept.status_code == 200 and kept.json()["results"][0]["code"] == "", kept.text[:400]
    heads = await _rows(space, old, first["memory_id"], last["memory_id"])
    statuses = {i: h["status"] for i, h in heads.items()}
    assert statuses == {
        old: "superseded",
        first["memory_id"]: "superseded",
        last["memory_id"]: "active",
    }, statuses


@needs_own
async def test_a_keep_over_a_pinned_row_flags_it_and_lists_it_as_replaced_by_edit(
    notes: None, space: _Space, connected: None
) -> None:
    """Fails when a capture's keep retires its writer's pinned row, when the listing does
    not say only an edit replaces it, or when the keep leaves two unflagged live rows."""
    old = _hold(space, "deploys run on Mondays", pinned=True)
    await _capture(space, "s1", said="Note deploy_day reads deploys run on Tuesdays.")
    [(sibling, row)] = _siblings(_waiting(space, 1)).items()
    assert [(r["memory_id"], r["by_edit"]) for r in row["replaces"]] == [(old, True)], row
    assert (row["replaces_total"], row["flagged_total"]) == (1, 1), row
    kept = space.decide("accept", {sibling: row["content_sha256"]}, space.agent)
    assert kept.status_code == 200 and kept.json()["results"][0]["code"] == "", kept.text[:400]
    heads = await _rows(space, old, row["memory_id"])
    assert heads[row["memory_id"]]["status"] == "conflicted", heads
    assert (heads[old]["status"], heads[old]["pinned"]) == ("conflicted", 1), heads
