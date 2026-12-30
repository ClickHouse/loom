"""Who reads a decision mined from a per-item copy, over HTTP and MCP in this process
(`_item_decisions`): the `search.query` memory section and `decision.precedents` of `eng`
fold in the mirror's decisions whose governing item's list admits the caller, served under
`eng` with `access: per_item`.

The two copies state one decision from two channels, so the mirror holds two decisions, each
with its channel's scope and its own copy as its governing item. x reads the one `A`'s list
admits, l the one `B`'s admits, and r, the bot b and x searching for l's audience read
neither. Once `A`'s list names r in x's place, r reads it and x no longer does. A mined row
carries no person's `user_id`, no label (so no item set or kept entry), and the mining
read records no item entry; the two decisions are joined by no link. What x writes into
`eng` after reading its decision, on either read, beside a copy whose list names x and r,
is stored for x alone, whom both lists name. Once `A` is deleted upstream, a later copy of
its channel that states the decision again, whose list names r, governs it in place after
a cascade sweep, so r reads it; once that copy is deleted too, the decision is retired and
read by no one. A decision mined from an observed source's copy that x's presenter set
names is read by x while x's own listing is fresh, and no longer once it aged past the
bound. A member-access chat source's copy in the mirror stays unmined, its mining on,
while its channel waits for a notice that names mining or the source's state records no
entry for the channel.

A defect these fail on: two list origins stating one decision merged under one key; a
per-item decision served to a caller its item's list does not admit, to a service token, or
to a search made for another reader's audience; one a member of its item's list is not
served; one whose hit names the mirror (its namespace, its citation, its outcome quote's
read or a `memory.get` call); one served on a list read before a change; two list origins'
decisions joined by a `restates` or `revises` link, which would name each to readers its
own list does not admit; a read of a decision that records no read of its governing item,
so a write drawn from it reaches readers that item's list leaves out; a mined row that
names a person, carries an item set or a kept entry, or whose mining recorded an item
entry; a decision whose governing item is gone that no later item of its list origin takes
over, or that is served once none is left; an observed item's decision served to a
presenter whose listing is stale; and a chat copy mined before its channel's members were
told that a model reads it.
Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.fixtures.mining_sources import mine
from tests.integration import _mirrored_copy
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    CA,
    CB,
    NOTES,
    TEXT,
    TRANSPORTS,
    ItemDecisions,
    access,
    items,
    served,
    unmined,
)
from tests.integration.per_item_world import ENG

pytestmark = pytest.mark.asyncio

# A member-access chat source of `eng` beside the mirrored one, and its workspace.
CHAT, TEAM = "team-chat", "T0ITEMS001"


def _keys_of(section: dict[str, Any]) -> list[str]:
    return [str(h["memory_key"]) for h in section.get("results") or []]


async def test_one_decision_per_list_origin_each_governed_by_its_own_copy(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when two channels stating one decision share a key or are joined by a link,
    or a mined row names a person, carries a label (an item set or a kept entry), or its
    mining recorded an item entry: its readers are its item's list alone."""
    held = await items.decisions()
    assert sorted(r["scope"] for r in held.values()) == sorted([CA, CB])
    by_scope = {r["scope"]: (key, r) for key, r in held.items()}
    assert by_scope[CA][1]["origin_item"] == items.a.uri
    assert by_scope[CB][1]["origin_item"] == items.b["source_uri"]
    assert all(r["user_id"] == "-" for r in held.values())
    assert [(r["label_set_id"], r["input_namespaces"]) for r in held.values()] == [(0, [])] * 2
    assert await items.scope_links() == []
    assert await items.item_reads() == []


@pytest.mark.parametrize("mcp", TRANSPORTS)
async def test_each_reader_is_served_only_the_decision_its_item_s_list_admits(
    items: ItemDecisions,  # noqa: F811
    mcp: bool,
) -> None:
    held = {r["scope"]: key for key, r in (await items.decisions()).items()}
    for who, scope in (("x", CA), ("l", CB)):
        section = await items.memory(who, mcp=mcp)
        assert _keys_of(section) == [held[scope]], (who, section)
        assert not section.get("abstain"), section  # the decision answers the section
        (hit,) = section["results"]
        # MCP leaves out a hit's namespace when it is the one the request read.
        assert (hit.get("namespace", ENG), hit["access"]) == (ENG, "per_item")
        precedents = (await items.precedents(who, mcp=mcp))["precedents"]
        rows = [(p["memory_key"], p.get("namespace", ENG), p["access"]) for p in precedents]
        assert rows == [(held[scope], ENG, "per_item")], (who, precedents)
    for who in ("r", "b"):
        assert _keys_of(await items.memory(who, mcp=mcp)) == []
        assert (await items.precedents(who, mcp=mcp))["precedents"] == []
    # A search made for another reader of `eng` is served no per-item copy, nor a decision
    # of one, even one that reader's item admits (`decision.precedents` takes no audience).
    assert _keys_of(await items.memory("x", mcp=mcp, audience="user:l")) == []


@pytest.mark.parametrize("read", ["precedents", "memory"])
async def test_a_write_drawn_from_a_decision_reaches_only_its_item_s_readers(
    items: ItemDecisions,  # noqa: F811
    mint_test_token: Any,
    read: str,
) -> None:
    """Fails when a read of a per-item decision leaves no read of its governing item in the
    reader's record, so what the reader then writes into `eng`, asked to be stored for the
    readers every item read admits, reaches the readers of another copy of the mirror read
    beside it, whom the decision's item's list leaves out."""
    await items.writer(mint_test_token)
    key = {r["scope"]: k for k, r in (await items.decisions()).items()}[CA]
    # Another copy of the mirror, whose list names x and r, read beside the decision.
    await items.beside("gdrive:hiring", "x", "r")
    fetched = {"namespace": ENG, "source_uri": "gdrive:hiring", "include_per_item": True}
    assert (await items.call("xw", "knowledge.get", fetched))["found"]
    if read == "precedents":
        served = [p["memory_key"] for p in (await items.precedents("xw"))["precedents"]]
    else:
        served = _keys_of(await items.memory("xw"))
    assert served == [key]
    note = {"namespace": ENG, "agent": NOTES, "memory_key": "summary", "value": "The plan."}
    out = await items.call("xw", "memory.set", {**note, "per_item_outcome": "labelled"})
    assert out["withheld"] is None, out
    assert await items.got("xw", "summary")
    # r reads the copy beside it, and the decision's item's list leaves r out.
    assert not await items.got("r", "summary")


async def test_no_served_decision_names_the_mirror(items: ItemDecisions) -> None:  # noqa: F811
    """Fails when a per-item hit's namespace, citation, quote read or next call names the
    mirror, which opens to no token."""
    section = await items.memory("x", explain=True)
    assert _keys_of(section), section
    assert items.mirror not in json.dumps(section)
    precedents = await items.precedents("x")
    assert precedents["precedents"] and items.mirror not in json.dumps(precedents)


async def test_a_list_change_moves_the_decision_to_its_new_reader(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when a decision is served on its item's list as it was read before a change."""
    held = {r["scope"]: key for key, r in (await items.decisions()).items()}
    await items.relist("r")
    assert _keys_of(await items.memory("x")) == []
    assert _keys_of(await items.memory("r")) == [held[CA]]
    assert [p["memory_key"] for p in (await items.precedents("r"))["precedents"]] == [held[CA]]


async def test_a_decision_is_read_through_its_next_item_and_by_no_one_with_none_left(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when a decision whose governing item was deleted upstream is not handed, in
    place, to the live item of its list origin that states it too, so that item's list
    reads it; or when it is served to anyone once that item is deleted too."""
    key = {r["scope"]: k for k, r in (await items.decisions()).items()}[CA]
    later = f"gdrive:restated-later#{items.a.source}"
    restated = await items.restated(later, "r", CA)
    first = await items.record(key)
    assert first["origin_item"] == items.a.uri
    await items.delete_upstream(items.a.row)
    await items.cascade()
    handed = await items.record(key)
    assert (handed["record_id"], handed["origin_item"]) == (first["record_id"], later)
    assert _keys_of(await items.memory("r")) == [key]
    assert [p["memory_key"] for p in (await items.precedents("r"))["precedents"]] == [key]
    assert _keys_of(await items.memory("x")) == []
    # With no item of it left, the decision is retired, its record with it.
    await items.delete_upstream(restated)
    await items.cascade()
    assert key not in await items.decisions()
    for who in ("x", "l", "r"):
        assert key not in _keys_of(await items.memory(who)), who
        precedents = (await items.precedents(who))["precedents"]
        assert key not in [p["memory_key"] for p in precedents], who


async def test_an_observed_item_s_decision_stops_serving_its_presenter_once_stale(
    unmined: ItemDecisions,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision mined from an observed source's copy is not served to the
    presenter its presenter set names while their own listing is fresh, or is served to
    them once that listing aged past the bound, or to a reader the set does not name."""
    from server.knowledge.domain.sources import OBSERVED_ACCESS, KnowledgeSource, mirror_uri
    from server.knowledge.store import sources
    from server.settings import settings
    from tests.integration import _lineage, _observed_copy
    from tests.integration._resources import mirrored_sources_on

    mirrored_sources_on(monkeypatch)  # an observed copy is served only on green readiness
    w = unmined
    source = _observed_copy.ObservedCopy(w.org, ENG, w.mirror, str(uuid.uuid4()), "")
    await sources.insert_source(
        KnowledgeSource(
            org=w.org,
            namespace=ENG,
            name=_observed_copy.NAME,
            kind=_observed_copy.KIND,
            source_id=source.source_id,
            access=OBSERVED_ACCESS,
            active=True,
        )
    )
    # x's set names the copy, and x presents with a listing completed a minute ago.
    copy = await _observed_copy.add_copy(source, TEXT, ["x"])
    await _observed_copy.present(copy, "x")
    uri = mirror_uri(copy.public_uri, copy.source_id)
    await _lineage.extract(w.org, w.mirror, uri)
    ((key, record),) = (await w.decisions()).items()
    assert record["origin_item"] == uri, record
    assert _keys_of(await w.memory("x")) == [key]
    assert [p["memory_key"] for p in (await w.precedents("x"))["precedents"]] == [key]
    assert _keys_of(await w.memory("l")) == []
    # x's last complete listing ages past the bound: the plan no longer admits the copy.
    bound = int(settings.knowledge_source_acl_stale_seconds)
    stale = datetime.now(UTC) - timedelta(seconds=2 * bound)
    await _observed_copy.present(copy, "x", last_complete_listing_at=stale)
    assert _keys_of(await w.memory("x")) == []
    assert (await w.precedents("x"))["precedents"] == []


async def test_a_chat_copy_waits_for_its_channel_s_notice_and_is_never_mined(
    unmined: ItemDecisions,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mining pass mines a member-access chat source's copy, its mining on,
    while the copy's channel waits for a notice that names mining, or while the source's
    state in the mirror records no entry for the channel."""
    from server.auth.context import set_current_auth
    from server.knowledge.app import sources as source_ops
    from server.knowledge.domain.sources import (
        MIRRORED_ACCESS,
        SYNC_WORKER_ACTOR,
        KnowledgeSource,
        source_id_tag,
    )
    from server.knowledge.store import decision_mining, sources
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mining_quiet_period_seconds", 0)
    w, sid = unmined, str(uuid.uuid4())
    src = KnowledgeSource(
        org=w.org,
        namespace=ENG,
        name=CHAT,
        kind="slack",
        source_id=sid,
        config={"backfill_days": 0, "team_id": TEAM},
        items=[{"type": "channel", "id": CA}],
        kind_options={"private_channels": {"access": "members"}},
        access=MIRRORED_ACCESS,
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
        mine_decisions=False,
    )
    await sources.insert_source(src)
    # The source reads CA, whose members wait for the notice that names mining, and holds
    # no entry for CB.
    entry = {"name": "design", "status": "ok", "private": "1", "mining_notice": "pending"}
    detail = {"slack_channels": {CA: entry}}
    await sources.write_state(w.org, w.mirror, sid, source_id=sid, state_value="", detail=detail)
    copies = {c: f"slack://{TEAM}/{c}/1765700000.000100#{sid}" for c in (CA, CB)}
    for channel, uri in copies.items():
        await _mirrored_copy.document(
            w.org,
            w.mirror,
            uri,
            TEXT,
            title=f"#{channel}",
            access_json=access("x", channel),
            tags=(source_id_tag(sid),),
            actor=SYNC_WORKER_ACTOR,
        )
    assert await source_ops.write_mining(src, await source_ops.merged_mining(src, None, True))
    # The pass runs as the worker does, for no caller.
    set_current_auth(None)
    result = await mine(w.org, only=CHAT)
    assert (result.mined, result.failed, result.errors) == (0, 0, [])
    rows = await decision_mining.rows_of(w.org, [(sid, w.mirror, u) for u in copies.values()])
    assert {r.source_uri: (r.state, r.reason) for r in rows.values()} == {
        copies[CA]: ("waiting", "pending_notice"),
        copies[CB]: ("waiting", "no_entry"),
    }
    assert await w.decisions() == {}
