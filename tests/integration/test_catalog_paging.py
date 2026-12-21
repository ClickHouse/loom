"""`knowledge.catalog` paged on the test's own ClickHouse, through the real HTTP and MCP
transports in this process on a server that requires a token. The namespace holds 16
sources: 15 chat sources of 140 channels each, 100 of the 2,100 channels described, and
a follow-mode chat source with a channel of its own that follows 500 channels, one of
them waiting for its notice; and 20 pushed sets, their catalogue rows written as a
refresh writes them. Read whole, then page by page under a reply budget, every entry
comes once and in order; a chain keeps the counts its first page read, says when the
answer changed, and is bound to its caller and its filters."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.integration._catalog import mcp, post, standing_body
from tests.integration._catalog import served as served  # the fixture
from tests.integration._resources import unique_org

OP = "knowledge.catalog"
CHATS, CHANNELS, PUSHED = 15, 140, 20
DESCRIBE_EVERY = 21  # one channel in 21 is described: 100 of the 2,100
FOLLOWED = 500  # the channels the follow-mode source follows, one of them waiting
BUDGET = 6000
# The budget of a chain that checks what its pages read, not how they are cut: fewer
# pages, each still far short of the whole answer.
WIDE = 24_000
PAGES_MAX = 1000  # a chain longer than this never ends


@dataclass
class World:
    org: str
    ns: str
    at: datetime  # when its rows were written
    chats: list[Any]


def _token(mint: Any, org: str, ns: str, subject: str = "viewer") -> str:
    return str(mint(org=org, namespaces=[ns], roles=["viewer"], subject=f"{subject}@example.com"))


def _rows(
    src: Any, at: datetime, channels: list[tuple[str, int]], waiting: tuple[str, ...] = ()
) -> list[Any]:
    """A source's generation at `at`: an item and a count row a channel, each waiting
    channel's item row, and the clocks row naming them."""
    from server.knowledge.store import catalog as store

    def row(kind: Any, **columns: Any) -> Any:
        return store.stat_row(
            src.org,
            src.namespace,
            src.source_id,
            home_namespace=src.namespace,
            source_name=src.name,
            kind=kind,
            computed_at=at,
            **columns,
        )

    out = [row("clocks", body=standing_body(at, clocks=True))]
    for cid, n in channels:
        key = f"channel:{cid}"
        out.append(row("item", item_key=key, item_name=cid.lower(), confirmation="confirmed"))
        out.append(
            row("count", item_key=key, documents=n, oldest_at=at - timedelta(days=9), newest_at=at)
        )
    for cid in waiting:
        out.append(
            row(
                "item",
                item_key=f"channel:{cid}",
                item_name=cid.lower(),
                follow_state="pending_notice",
                confirmation="pending_notice",
                pending_since=at - timedelta(hours=3),
            )
        )
    return out


def _sets(org: str, ns: str, at: datetime) -> list[Any]:
    """The namespace's pushed sets counted at `at` and the marker naming them."""
    from server.knowledge.store import catalog as store

    def row(kind: Any, **columns: Any) -> Any:
        return store.stat_row(
            org, ns, "", home_namespace=ns, source_name="", kind=kind, computed_at=at, **columns
        )

    marker = json.dumps({"sets": {"at": at.isoformat(), "digest": "s"}})
    pushed = [
        row("pushed", item_key=f"archive:part-{n:02d}", documents=500 - n * 7, newest_at=at)
        for n in range(PUSHED)
    ]
    return [*pushed, row("sets", body=marker)]


async def _source(org: str, ns: str, name: str, items: list[dict[str, Any]]) -> Any:
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name=name,
        kind="slack",
        source_id=str(uuid.uuid4()),
        items=items,
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
    )
    await sources.insert_source(src)
    return src


async def _world(org: str, ns: str) -> World:
    from server.knowledge.app import catalog_admin
    from server.knowledge.store import catalog as store

    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
    rows: list[Any] = _sets(org, ns, at)
    chats = []
    for n in range(CHATS):
        ids = [f"C{n}X{i:03d}" for i in range(CHANNELS)]
        src = await _source(org, ns, f"chat-{n:02d}", [{"type": "channel", "id": c} for c in ids])
        described = {
            f"channel:{c}": f"Topic {c}."
            for i, c in enumerate(ids)
            if (n * CHANNELS + i) % DESCRIBE_EVERY == 0
        }
        await catalog_admin.insert_add_card(src, {"item_descriptions": described})
        rows += _rows(src, at, [(c, (n * CHANNELS + i) % 23 + 1) for i, c in enumerate(ids)])
        chats.append(src)
    follow = await _source(
        org, ns, "follow", [{"type": "follow", "include": ["*"]}, {"type": "channel", "id": "F000"}]
    )
    # F000 is its own channel; F001 to F499 and the waiting W001 are the ones it follows.
    followed = [(f"F{i:03d}", i % 5 + 1) for i in range(FOLLOWED)]
    rows += _rows(follow, at, followed, waiting=("W001",))
    await store.write_stats(rows)
    return World(org, ns, at, chats)


def _entries(answer: dict[str, Any]) -> list[tuple[str, ...]]:
    """A page's entries in the order the answer serves them: each card it serves (not a
    `continued` copy), each waiting channel and item, each line and each pushed set."""
    out: list[tuple[str, ...]] = []
    for card in [*answer.get("sources", []), *answer.get("repository_sets", [])]:
        if not card.get("continued"):
            out.append(("card", card["type"], card["name"]))
        out += [("pending", card["name"], w["item_key"]) for w in card.get("pending_notice", [])]
        out += [("item", card["name"], i["key"]) for i in card.get("items", [])]
    out += [("line", line) for line in answer.get("summary", [])]
    out += [("pushed", s["tag"]) for s in answer.get("pushed_sets", [])]
    return out


async def _http_chain(client: Any, bearer: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """Every page of `body` under BUDGET, following `next` to the end."""
    pages: list[dict[str, Any]] = []
    sent = {**body, "reply_chars": BUDGET}
    for _ in range(PAGES_MAX):
        r = await post(client, bearer, sent)
        assert r.status_code == 200, r.text[:500]
        assert len(r.text) <= BUDGET, len(r.text)
        page = r.json()
        pages.append(page)
        if page["next"] is None:
            assert page["cut"] is None and not page["truncated"]
            return pages
        assert page["truncated"] and page["cut"]["next"] == page["next"]
        assert page["cut"]["reason"] == "reply_budget" and page["cut"]["remaining"] > 0
        assert page["next"]["op"] == OP and "org" not in page["next"]["arguments"]
        sent = {"org": body["org"], **page["next"]["arguments"]}
    raise AssertionError("the chain did not end")


async def _mcp_chain(client: Any, bearer: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """The pages MCP answers on a connection of `?reply_chars=BUDGET`, following each
    page's `next` as the connection names it."""
    pages: list[dict[str, Any]] = []
    tool, arguments = "loom_op", {"op": OP, "arguments": body}
    for _ in range(PAGES_MAX):
        page = await mcp(client, bearer, tool, arguments, f"?reply_chars={BUDGET}")
        pages.append(page)
        nxt = page.get("next")
        if not nxt:
            return pages
        tool, arguments = nxt["tool"], nxt["arguments"]
    raise AssertionError("the chain did not end")


def _served(pages: list[dict[str, Any]]) -> list[tuple[str, ...]]:
    return [e for page in pages for e in _entries(page)]


async def test_the_whole_answer_and_its_pages_hold_every_entry_once(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-pages"), "support"
    await _world(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns}

    r = await post(served, viewer, body)
    assert r.status_code == 200, r.text[:500]
    whole = r.json()
    assert whole["next"] is None and whole["cut"] is None
    assert whole["coverage"]["legs"] == [{"leg": "catalog", "state": "searched"}]
    entries = _entries(whole)
    cards = [e for e in entries if e[0] == "card"]
    assert [c[2] for c in cards] == [*(f"chat-{n:02d}" for n in range(CHATS)), "follow"]
    items = [i for c in whole["sources"] for i in c["items"]]
    assert len(items) == CHATS * CHANNELS + 1
    assert sum(bool(i.get("description")) for i in items) == CHATS * CHANNELS // DESCRIBE_EVERY
    # The follow-mode source: one card, its own channel, one line, and the waiting one.
    follow = next(c for c in whole["sources"] if c["name"] == "follow")
    assert [i["key"] for i in follow["items"]] == ["channel:F000"]
    assert whole["summary"] == [f"{ns}/follow: follows {FOLLOWED - 1} channels"]
    [waiting] = follow["pending_notice"]
    assert (waiting["item_key"], waiting["private"]) == ("channel:W001", False)
    assert waiting["age_s"] >= 3 * 3600
    assert [s["tag"] for s in whole["pushed_sets"]] == [f"archive:part-{n:02d}" for n in range(20)]

    pages = await _http_chain(served, viewer, body)
    assert len(pages) > 50
    served_entries = _served(pages)
    assert len(served_entries) == len(set(served_entries))
    assert sorted(served_entries) == sorted(entries)
    # The fixed order: cards, waiting, described, other items, lines, pushed sets.
    kinds = [e[0] for e in served_entries]
    assert kinds == sorted(kinds, key=["card", "pending", "item", "line", "pushed"].index)
    assert all(p.get("set_changed") is None for p in pages)

    over_mcp = await _mcp_chain(served, viewer, body)
    assert _served(over_mcp) == served_entries


async def test_one_follow_source_alone_lists_each_channel_it_reads(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-follow"), "support"
    await _world(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns, "sources": ["follow"]}

    r = await post(served, viewer, body)
    assert r.status_code == 200, r.text[:500]
    [card] = r.json()["sources"]
    keys = [i["key"] for i in card["items"]]
    assert len(keys) == FOLLOWED and len(set(keys)) == len(keys)
    assert "channel:W001" not in keys and r.json()["summary"] == []
    assert [w["item_key"] for w in card["pending_notice"]] == ["channel:W001"]
    assert r.json()["repository_sets"] == r.json()["pushed_sets"] == []

    pages = await _http_chain(served, viewer, body)
    entries = _served(pages)
    assert [e[2] for e in entries if e[0] == "item"] == keys
    assert [e for e in entries if e[0] == "pending"] == [("pending", "follow", "channel:W001")]
    two = await post(served, viewer, {**body, "sources": ["follow", "chat-00"]})
    assert two.json()["summary"] == [f"{ns}/follow: follows {FOLLOWED - 1} channels"]


async def test_a_chain_reads_the_counts_its_first_page_read(
    served: Any, mint_test_token: Any
) -> None:
    """A refresh after the first page counts one of chat-00's channels far past every
    other: the chain keeps the count its first page read, a new read the new one."""
    from server.knowledge.store import catalog as store

    org, ns = unique_org("catalog-pinned"), "support"
    world = await _world(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns, "reply_chars": WIDE}
    first = (await post(served, viewer, body)).json()
    assert first["next"] is not None

    later = datetime.now(UTC).replace(microsecond=0)
    chat = world.chats[0]
    ids = [f"C0X{i:03d}" for i in range(CHANNELS)]
    counts = [(c, 100_000 if c == "C0X022" else (i % 23) + 1) for i, c in enumerate(ids)]
    await store.write_stats(_rows(chat, later, counts))

    pages = [first]
    while pages[-1]["next"] is not None:
        r = await post(served, viewer, {"org": org, **pages[-1]["next"]["arguments"]})
        assert r.status_code == 200, r.text[:500]
        pages.append(r.json())
    assert all(p.get("set_changed") is None for p in pages)
    held = {
        i["key"]: i["documents"]
        for p in pages
        for c in p["sources"]
        if c["name"] == "chat-00"
        for i in c["items"]
    }
    assert held["channel:C0X022"] == 23  # the first page's count

    fresh = (await post(served, viewer, {"org": org, "namespace": ns})).json()
    chat0 = next(c for c in fresh["sources"] if c["name"] == "chat-00")
    undescribed = [i for i in chat0["items"] if not i.get("description")]
    assert (undescribed[0]["key"], undescribed[0]["documents"]) == ("channel:C0X022", 100_000)


async def test_a_page_after_a_source_was_added_says_the_answer_changed(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-changed"), "support"
    await _world(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns}
    first = (await post(served, viewer, {**body, "reply_chars": WIDE})).json()
    assert first["next"] is not None and first.get("set_changed") is None

    await _source(org, ns, "aaa-added", [{"type": "channel", "id": "N1"}])
    pages = [first]
    while pages[-1]["next"] is not None:
        r = await post(served, viewer, {"org": org, **pages[-1]["next"]["arguments"]})
        assert r.status_code == 200, r.text[:500]
        pages.append(r.json())
    assert all(p["set_changed"] is True for p in pages[1:])
    entries = _served(pages)
    assert len(entries) == len(set(entries))
    assert ("card", "source", "aaa-added") not in entries  # it sorts before the cursor


async def test_a_cursor_serves_only_its_caller_its_filters_and_its_org(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-cursor"), "support"
    await _world(org, ns)
    viewer = _token(mint_test_token, org, ns)
    first = (
        await post(served, viewer, {"org": org, "namespace": ns, "reply_chars": BUDGET})
    ).json()
    resume = {"org": org, **first["next"]["arguments"]}

    other = _token(mint_test_token, org, ns, subject="another-viewer")
    refused = await post(served, other, resume)
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"
    narrowed = await post(served, viewer, {**resume, "include_items": False})
    assert narrowed.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"
    forged = await post(served, viewer, {**resume, "cursor": resume["cursor"][:-6]})
    assert forged.status_code == 422 and forged.json()["detail"]["code"] == "CURSOR_INVALID"

    elsewhere = unique_org("catalog-cursor")
    theirs = _token(mint_test_token, elsewhere, ns)
    replayed = await post(served, theirs, {**resume, "org": elsewhere})
    assert replayed.status_code == 422, replayed.text[:300]
    assert replayed.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"

    # A viewer of another namespace naming this one is answered as for one nobody has.
    stranger = _token(mint_test_token, org, "elsewhere")
    named = await post(served, stranger, resume)
    absent = f"nobody-{uuid.uuid4().hex[:6]}"
    nobody = await post(served, stranger, {**resume, "namespace": absent})
    assert named.status_code == nobody.status_code != 200, named.text[:300]
    assert named.text.replace(ns, absent) == nobody.text and "chat-00" not in named.text
