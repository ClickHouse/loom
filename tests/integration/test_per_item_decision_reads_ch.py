"""A collection's per-item decisions on the reads that fold them in, over HTTP and MCP in
this process (`_item_decisions`): the mirror of `eng` holds the decision `A`'s list admits x
to and the one `B`'s list admits l to, mined with the fake model.

x reads its decision by key under `eng` with `access: per_item`, its history, and its place
in a list that folds per-item decisions in with `mirror_cursor`, none of them naming the
mirror, but cannot update it by id with a writer grant, which answers as an id nobody
holds. r, a person neither list names, and x asking for l's decision get the answer of a
key nobody holds, with no mark, statement or byte read the unknown key's answer lacks
(`Server-Timing`). A list folds none in for r and answers the same whether its filters
match them or not, a list of 1 whose read of five of them comes back full included, while
x pages through the four it is admitted to once three more channels state the decision
under lists naming x. A list without `include_per_item` counts in `applied` the decisions
the caller is admitted to: one for x, none for r. x's `knowledge.get` of `A` with `links`
lists the `decided_in` link `A` runs to its decision, shown under `eng` with `access:
per_item`; r's of a later copy of `A`'s channel whose list names r alone, which states the
decision too and runs its own link to it, lists no link, node, degree that counts it or
name of it until `A`'s list names r. Once the decision is `high`, the audit rows of x's
reads of it by key and by id are listed by `audit.list` of `eng` to x alone, never to r, l
or an admin of every namespace, none of whom the item's list names. Reading a per-item
decision by id, and by key for callers outside the lists, is in
tests/integration/test_leakage_per_item_decisions.py.

Skips without LOOM_CH_HOST, and under the Postgres authority.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.knowledge.domain.addresses import canonical, decision_address
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _versions as v
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    CA,
    CB,
    UNKNOWN_ID,
    ItemDecisions,
    items,
    masked,
    served,
    store_parts,
    unmined,
    warmed,
)
from tests.integration._per_item_entry import per_item_entry
from tests.integration.per_item_world import ENG

pytestmark = pytest.mark.asyncio

# The channels of three more copies whose lists name x, each stating the decision again:
# with `A`, four decisions x is admitted to, more than the read of the mirror a list of 1
# makes (twice its limit).
MORE = ("C0ITEMCCCC", "C0ITEMDDDD", "C0ITEMEEEE")
# The address a reader of `eng` names a later copy of `A`'s channel by, whose list names r
# alone and which states the decision again.
RESTATED = "gdrive:restated-r"


def _keyed(held: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Each list origin's decision key."""
    return {str(r["scope"]): key for key, r in held.items()}


def _per_item_keys(listed: dict[str, Any]) -> list[str]:
    """The keys of a list's entries served as per-item decisions."""
    return sorted(e["memory_key"] for e in listed["entries"] if e.get("access") == "per_item")


async def test_a_listed_reader_reads_its_per_item_decision_and_its_history_by_key(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when x is not served its decision or its history by key over HTTP and MCP
    with `access: per_item`, when the answer names the mirror or keeps a label view, which
    would, or when r, or x asking for l's decision, is answered other than as for a key
    nobody holds, over HTTP or MCP: marked as having read a mirror, or with other store
    parts in `Server-Timing` (statements counted, bytes read) than the unknown key's
    answer."""
    held = await items.decisions()
    keyed = _keyed(held)
    asked = {"namespace": ENG, "agent": EXTRACTOR_AGENT, "memory_key": keyed[CA]}
    for mcp in (False, True):
        answer = await items.call("x", "memory.get", asked, mcp=mcp)
        assert (answer["found"], answer["access"]) == (True, "per_item"), answer
        assert answer.get("label") is None, answer
        assert items.mirror not in json.dumps(answer), answer
        history = await items.call("x", "memory.history", asked, mcp=mcp)
        assert history["access"] == "per_item", history
        assert held[keyed[CA]]["memory_id"] in {r["memory_id"] for r in history["rows"]}
        assert items.mirror not in json.dumps(history), history
    for who, key in (("r", keyed[CA]), ("x", keyed[CB])):
        refused = {**asked, "memory_key": key}
        unknown = {**asked, "memory_key": key[:-4] + "ffff"}
        for op in ("memory.get", "memory.history"):
            for call in (items.send, items.rpc):
                got = await warmed(call, who, op, refused)
                nobody = await warmed(call, who, op, unknown)
                shown = (who, op, call.__name__)
                assert masked(got, key) == masked(nobody, unknown["memory_key"]), shown
                assert store_parts(got) == store_parts(nobody), shown


async def test_a_listed_writer_cannot_update_its_per_item_decision_by_id(
    items: ItemDecisions,  # noqa: F811
    mint_test_token: Any,
) -> None:
    """Fails when x, a writer of `eng` whom the item's list names, updates its per-item
    decision by id, or is answered other than as for an id nobody holds: a per-item
    decision changes only through its review."""
    await items.writer(mint_test_token)
    memory_id = next(r["memory_id"] for r in (await items.decisions()).values() if r["scope"] == CA)
    change = {"value": "Ship on Monday."}
    got = await items.send("xw", "memory.update_by_id", {"memory_id": memory_id, **change})
    nobody = await items.send("xw", "memory.update_by_id", {"memory_id": UNKNOWN_ID, **change})
    assert masked(got, memory_id) == masked(nobody, UNKNOWN_ID)
    assert got.json().get("updated") is not True, got.text[:400]
    read = await items.call("xw", "memory.get_by_id", {"memory_id": memory_id})
    assert read["found"] is True and "Ship on Monday." not in json.dumps(read), read


async def test_a_list_folds_in_each_reader_s_own_decision_and_counts_none_for_others(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when a list with `include_per_item` and `mirror_cursor` does not fold in, for x
    and for l, the decision each one's list admits alone, without naming the mirror, or its
    next page folds one in again; or folds one in for r, or answers r otherwise where
    decisions it is refused match its filters than where none do, a count of them, a mark
    of a mirror read or the statements and bytes of `Server-Timing` included; or when a
    list without the option counts them for r, or not for x."""
    keyed = _keyed(await items.decisions())
    listing = {"namespace": ENG, "agent": "*", "memory_type": "decision"}
    folding = {**listing, "include_per_item": True, "mirror_cursor": ""}
    for who, scope in (("x", CA), ("l", CB)):
        for mcp in (False, True):
            answer = await items.call(who, "memory.list", folding, mcp=mcp)
            assert _per_item_keys(answer) == [keyed[scope]], (who, answer)
            assert all(e.get("label") is None for e in answer["entries"]), answer
            assert items.mirror not in json.dumps(answer), answer
    cursor = (await items.call("x", "memory.list", folding))["next_mirror_cursor"]
    after = await items.call("x", "memory.list", {**folding, "mirror_cursor": cursor})
    assert _per_item_keys(after) == [], after
    assert _per_item_keys(await items.call("r", "memory.list", folding)) == []
    for call in (items.send, items.rpc):
        matched = await warmed(call, "r", "memory.list", {**folding, "prefix": "decision:"})
        unmatched = await warmed(call, "r", "memory.list", {**folding, "prefix": "nothing/"})
        assert masked(matched) == masked(unmatched), call.__name__
        assert store_parts(matched) == store_parts(unmatched), call.__name__
    counted = {
        who: per_item_entry(await items.call(who, "memory.list", listing)) for who in ("x", "r")
    }
    assert counted["x"] is not None and counted["x"]["left_out"] == 1, counted
    assert counted["r"] is not None and counted["r"]["left_out"] == 0, counted


async def test_a_full_read_of_refused_decisions_leaves_a_list_as_without_them(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when a list of 1 that folds answers r, whom no item's list names, otherwise
    where its filters match five decisions it is refused than where they match none: a
    read of them that came back full and cut r's page or set `truncated` would let r count
    them by varying `limit`. Or when x does not page through the four its items' lists
    admit it to once, each page bounded by its full read."""
    for n, origin in enumerate(MORE):
        await items.restated(f"gdrive:restated-{n}#{items.a.source}", "x", origin)
    keyed = _keyed(await items.decisions())
    mine = sorted(keyed[scope] for scope in (CA, *MORE))
    assert len(keyed) == 5, keyed
    folding = {
        "namespace": ENG,
        "agent": "*",
        "memory_type": "decision",
        "include_per_item": True,
        "mirror_cursor": "",
        "limit": 1,
    }
    for call in (items.send, items.rpc):
        matched = await warmed(call, "r", "memory.list", {**folding, "prefix": "decision:"})
        unmatched = await warmed(call, "r", "memory.list", {**folding, "prefix": "nothing/"})
        assert masked(matched) == masked(unmatched), call.__name__
        assert store_parts(matched) == store_parts(unmatched), call.__name__
    seen: list[str] = []
    asked: dict[str, Any] = {**folding, "prefix": "decision:", "offset": 0}
    for _ in range(len(mine) + 1):
        page = await items.call("x", "memory.list", asked)
        seen += _per_item_keys(page)
        if not page["truncated"]:
            break
        asked["offset"] += page["rows_read"]
        asked["mirror_cursor"] = page["next_mirror_cursor"]
    assert sorted(seen) == mine, seen


async def test_audit_filters_that_exclude_sensitive_reads_keep_database_counts(
    items: ItemDecisions,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filter that cannot match a sensitive read keeps the count of a public query."""
    from server.insights.app import audit

    gate = audit.gate_row

    async def counted_gate(op_name: str) -> None:
        await gate(op_name)
        # Page reads are private. Count one statement outside the scan even on a
        # warm cache, so an absent count means the request withheld it.
        await audit.get_client().query_one("SELECT 1")

    monkeypatch.setattr(audit, "gate_row", counted_gate)
    for who, filters in (
        ("r", {"event_type": "memory.set"}),
        ("r", {"resolver_memory_ids": ["missing"]}),
        ("r", {"term_kind": "entity_type"}),
        ("admin", {"document": items.a.uri}),
    ):
        page = await items.send(who, "audit.list", {"namespace": ENG, **filters})
        assert page.status_code == 200 and store_parts(page), filters
    for private in ({}, {"event_type": "memory.sensitive_read"}):
        page = await items.send("r", "audit.list", {"namespace": ENG, **private})
        assert page.status_code == 200 and not store_parts(page), private


async def test_the_audit_rows_of_a_sensitive_per_item_read_are_listed_to_its_readers_alone(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when the `memory.sensitive_read` rows of x's reads of its `high` per-item
    decision, by key and by id, are listed by `audit.list` of `eng` to r, a viewer of `eng`
    whom no item's list names, to l, whom only the other item's list names, or to an admin
    of every namespace, or their key or id named to any of them. Or when x is not listed
    both rows, or is served the mirror's name or the item's entry. Database counts
    must be absent whether the query matches a hidden read or no rows at all."""
    from server.memory.store import lifecycle

    held = await items.decisions()
    key = _keyed(held)[CA]
    memory_id = held[key]["memory_id"]
    assert await lifecycle.write_versions_by_ids(
        items.org, [memory_id], lambda _r: {"sensitivity": "high"}, namespace=items.mirror
    )
    listing = {"namespace": ENG, "event_type": "memory.sensitive_read", "limit": 100}
    readers = ("r", "l", "admin")
    for who in readers:
        before = await items.send(who, "audit.list", listing)
        assert before.status_code == 200 and not before.json()["rows"]
        assert not store_parts(before), who
    asked = {"namespace": ENG, "agent": EXTRACTOR_AGENT, "memory_key": key}
    assert (await items.call("x", "memory.get", asked))["found"] is True
    assert (await items.call("x", "memory.get_by_id", {"memory_id": memory_id}))["found"]
    listed: dict[str, Any] = {}
    for _ in range(25):
        listed = await items.call("x", "audit.list", listing)
        if len(listed["rows"]) >= 2:
            break
        await asyncio.sleep(0.2)
    subjects = [json.loads(r["subject"]) for r in listed["rows"]]
    assert sorted((s["memory_key"], s["memory_id"]) for s in subjects) == [(key, memory_id)] * 2
    assert all("row_labels" not in s for s in subjects), subjects
    assert items.mirror not in json.dumps(listed), listed
    for who in readers:
        response = await items.send(who, "audit.list", listing)
        assert response.status_code == 200
        refused = response.json()
        assert refused["rows"] == [], (who, refused)
        assert not store_parts(response), who
        assert key not in json.dumps(refused) and memory_id not in json.dumps(refused), who
    all_types = await items.send("r", "audit.list", {"namespace": ENG})
    assert all_types.status_code == 200 and not store_parts(all_types)


async def test_a_decided_in_link_to_a_per_item_decision_reaches_only_a_reader_its_item_admits(
    items: ItemDecisions,  # noqa: F811
) -> None:
    """Fails when x's `knowledge.get` of `A` with `links` does not list `A`'s `decided_in`
    link to the decision `A`'s list admits x to, its node shown under `eng` with `access:
    per_item` and naming no mirror; or when r's of a copy of `A`'s channel whose list names
    r alone, which states the decision too and runs its own stored link to it, lists that
    link, the decision's node, a degree that counts it or any address or key of it; or
    when the same read does not list the link once `A`'s list names r."""
    key = next(k for k, r in (await items.decisions()).items() if r["scope"] == CA)
    stored = f"{RESTATED}#{items.a.source}"
    await items.restated(stored, "r", CA)
    owner = decision_address(items.mirror, key)
    linked = (await v.links_of(items.org, items.mirror, key)).get("decided_in")
    assert linked == sorted((canonical(uri), owner) for uri in (items.a.uri, stored)), linked
    shown = decision_address(ENG, key)
    asked: dict[str, Any] = {
        "namespace": ENG,
        "include_per_item": True,
        "links": {"relations": ["decided_in"], "authority": "all"},
    }
    of_a = {**asked, "source_uri": items.a.public_uri}
    graph = (await items.call("x", "knowledge.get", of_a))["graph"]
    edges = [(e["from"], e["to"], e["relation"]) for e in graph["edges"]]
    assert edges == [(items.a.public_uri, shown, "decided_in")], graph
    (node,) = [n for n in graph["nodes"] if n["address"] == shown]
    assert (node["kind"], node["namespace"], node["access"]) == ("decision", ENG, "per_item")
    assert items.mirror not in json.dumps(graph), graph
    of_restated = {**asked, "source_uri": RESTATED}
    got = await items.call("r", "knowledge.get", of_restated)
    graph = got["graph"]
    assert got["found"] is True and [n["address"] for n in graph["nodes"]] == [RESTATED], got
    assert graph["edges"] == [] and graph["nodes"][0]["degree"] == 0, graph
    assert items.mirror not in json.dumps(graph), graph
    dumped = json.dumps(got)
    assert [name for name in (key, shown, owner) if name in dumped] == [], got
    # Once `A`'s list names r, the same read lists the link: it was refused, not missing.
    await items.relist("r")
    graph = (await items.call("r", "knowledge.get", of_restated))["graph"]
    edges = [(e["from"], e["to"], e["relation"]) for e in graph["edges"]]
    assert edges == [(RESTATED, shown, "decided_in")], graph
