"""A collection's per-item limits over HTTP against a server that requires sign-in, on a
mirrored copy of the collection's own source whose list names one person. A pack that
asks for per-item content serves the passage to that person while the recall limit
admits them; `people` refuses an agent, and the agent's answer names the limit with
nothing it may read left out; `off` refuses the person too, whose answer counts the
passage left out, but never their dashboard session, which takes no limit and answers no
entry; '' takes the deployment default again.

A row whose label carries a copy's item, served in this process (`per_item_writes`), is
read by the readers the copy's list admits under `any`. Under `off` a reader's
`memory.list`, `memory.keys`, `memory.bulk_get`, automatic `memory.get` and the memory
stack leave it out, except for the person who wrote it and for a dashboard session, a
bulk read that does not ask for per-item content serves it to its writer alone, and an
agent's pack leaves the copy out, while the agent's own `memory.get` and `knowledge.get`
still serve both; `people` serves them to a person again, and to a token that reads as its
person. A pack the limit refuses records no read of what it left out: the caller's next
write stays in its own namespace.

A defect these fail on: a limit a read does not apply, one that binds a dashboard session,
a caller's own rows or a read an agent calls itself, a bulk read that serves the rows by
leaving the field out, an entry that does not name the limit that refused the call, a
count of what the caller may not read or one that records it as read, and a cleared limit
that keeps refusing."""

from __future__ import annotations

import os
from typing import Any
from uuid import uuid4

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration.per_item_world import ROWS as STORED
from tests.integration.per_item_world import PerItemWorld, email
from tests.integration.per_item_writes import AGENT as WRITER_AGENT
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    R1,
    Writes,
    kept_entries,
    labelled_reads,
    per_item,
    served,
    writes,
)

OWNER = "source-owner"
AGENT = "agent-reader"


def _per_item(answer: dict[str, Any]) -> dict[str, Any] | None:
    """The answer's `include_per_item` entry of `applied`; None when it has none."""
    found = [e for e in answer.get("applied") or [] if e["field"] == "include_per_item"]
    assert len(found) <= 1, found
    return found[0] if found else None


async def test_a_recall_limit_binds_agents_and_people_and_never_a_dashboard_session() -> None:
    base = os.environ.get("LOOM_BASE_URL") or pytest.skip("LOOM_BASE_URL not set")
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth import sign_in_client
    from server.auth.jwt import mint_token
    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.knowledge.domain.access_list import AccessList
    from server.settings import settings
    from tests.integration import _mirrored_copy

    assert settings.auth_actually_required(), "Run signed mirror HTTP cases in the auth-on profile"

    org, collection = unique_org("per-item-limits"), f"col-docs-{uuid4().hex[:6]}"
    secret = f"the vault code {uuid4().hex} opens the west archive"

    def token(subject: str, role: str, **claims: Any) -> str:
        return mint_token(
            subject,
            org,
            [collection],
            [role],
            ttl_seconds=600,
            session_id=str(uuid4()),
            **claims,
        )

    admin = token("curator@example.com", "admin", is_service_account=False)
    # The copy's list names the person; the agent reads the collection and not the copy.
    person = token(OWNER, "viewer", is_service_account=False)
    dashboard = token(
        OWNER, "viewer", is_service_account=False, sign_in_client=sign_in_client.DASHBOARD
    )
    agent = token(AGENT, "viewer")
    ch = get_client()
    set_query_tag("test.per_item_limits")
    try:
        await ch.connect()
        async with httpx.AsyncClient(base_url=base, timeout=30) as client:

            async def call(bearer: str, op: str, **fields: Any) -> dict[str, Any]:
                response = await client.post(
                    f"/v1/{op}",
                    json={"org": org, "namespace": collection, **fields},
                    headers={"Authorization": "Bearer " + bearer},
                )
                assert response.status_code == 200, f"{op}: {response.text[:400]}"
                return response.json()

            async def limit(value: str) -> None:
                stored = await call(admin, "collection.settings_set", recall_per_item=value)
                assert stored["recall_per_item"] == value, stored

            async def pack(bearer: str) -> dict[str, Any]:
                return await call(
                    bearer,
                    "context.pack",
                    agent="reader",
                    query=secret,
                    include_knowledge=True,
                    include_per_item=True,
                )

            # A collection admits a reader by its grant, beside the token's claim.
            await call(admin, "collection.create")
            for subject in (OWNER, AGENT):
                await call(admin, "grants.create", subject=subject, role="viewer")
            await _mirrored_copy.install(
                org, collection, secret, AccessList(owner=OWNER), embed=secret
            )
            unclamped = {
                "field": "include_per_item",
                "requested": True,
                "served": {"items": "admitted", "rows": "admitted"},
                "setting": None,
                "reason": "left_out",
                "left_out": 0,
            }
            clamped = {**unclamped, "setting": "recall_per_item", "reason": "clamped"}

            # `people` admits the person and refuses the agent, which may read nothing.
            await limit("people")
            asked = await pack(person)
            assert secret in asked["rendered"]
            assert _per_item(asked) == unclamped
            refused = await pack(agent)
            assert secret not in refused["rendered"]
            assert _per_item(refused) == clamped

            # `off` refuses the person too, and counts the passage they may read.
            await limit("off")
            refused = await pack(person)
            assert secret not in refused["rendered"]
            assert _per_item(refused) == {**clamped, "left_out": 1}
            # A dashboard session takes no limit, so it counts nothing.
            unlimited = await pack(dashboard)
            assert secret in unlimited["rendered"]
            assert _per_item(unlimited) is None

            # '' reads the deployment default, `any` unless a platform admin narrows it.
            await limit("")
            again = await pack(person)
            assert secret in again["rendered"]
            assert _per_item(again) == unclamped
    finally:
        try:
            await ch.disconnect()
        finally:
            await pg.close_pool()


# The rows the row cases read, each with what its `memory.get` names beside the key: bot w's
# row and x's labelled row carry `P`'s item, and x's kept row carries it with x's own entry.
ROWS = {"pricing": {}, "labelled-note": {}, "kept-note": {"user_id": "x"}}
NOTE = "The list price rises four percent next quarter."
# A line of `P`'s text, which a pack that serves `P` renders.
PRICE = "The price list."


def _limit(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Both deployment defaults at `value`. They bind `eng`, which `P`'s mirror mirrors and
    which sets no limit of its own: the bulk one on `memory.list`, the recall one on a pack
    and on a read marked automatic."""
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_bulk_per_item_default", value)
    monkeypatch.setattr(settings, "knowledge_recall_per_item_default", value)


async def _pack(
    w: PerItemWorld, who: str, query: str, section: str = "knowledge"
) -> dict[str, Any]:
    """`who`'s pack of `eng` for `query`, asking for per-item content: its `section` alone,
    by default the knowledge, where a copy's passage is served, which only that section
    reads."""
    body = {
        "namespace": ENG,
        "agent": WRITER_AGENT,
        "query": query,
        "only_sections": [section],
        "include_knowledge": section == "knowledge",
        "include_per_item": True,
    }
    return dict(await w.ok(who, "context.pack", body))


async def test_a_limit_leaves_out_the_rows_that_carry_its_items_except_their_writers(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """x read the copy `P`, whose list names x and l, then wrote `labelled-note`, labelled
    for `P`'s readers, and `kept-note`, kept for x. x's agent token reads as x. Fails when
    a refused limit serves such a row, when it hides a row from the person who wrote it,
    when it binds a dashboard session or a read the agent calls itself, when a bulk read
    that leaves the field out serves one, or when `people` refuses a token that reads as
    its person; or when a `memory.list` under `off` does not name the bulk limit and count
    `P` once, the same whether or not a row of it matched, or x's pack of the rows does
    not name the recall limit."""
    from server.auth import sign_in_client
    from server.auth.jwt import mint_token

    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("labelled-note", NOTE, per_item_outcome="labelled")
    await writes.ok("kept-note", NOTE)
    w.tokens["l-dashboard"] = mint_token(
        "l",
        w.org,
        [ENG, R1],
        ["viewer"],
        ttl_seconds=600,
        is_service_account=False,
        session_id=f"s-{uuid4().hex[:8]}",
        first_party=True,
        sign_in_client=sign_in_client.DASHBOARD,
    )
    w.tokens["x-agent"] = mint_token(
        "sa:x-agent",
        w.org,
        [ENG, R1],
        ["viewer"],
        ttl_seconds=600,
        creator="x",
        reads_as_creator=True,
    )

    async def got(who: str, *, automatic: bool = True) -> set[str]:
        """The rows `who`'s `memory.get` of each key serves, a read marked automatic unless
        `automatic` is False."""
        mark = {"X-Loom-Read": "automatic"} if automatic else {}
        found = set()
        for key, more in ROWS.items():
            body = {"namespace": ENG, "agent": WRITER_AGENT, "memory_key": key, **more}
            answer = await w.ok(who, "memory.get", {**body, "include_per_item": True}, **mark)
            if answer["found"]:
                found.add(key)
        return found

    def asking(body: dict[str, Any], asked: bool) -> dict[str, Any]:
        """`body` sending `include_per_item: true`, or leaving the field out."""
        return {**body, "include_per_item": True} if asked else body

    async def list_answer(
        who: str, *, asked: bool = True, order: str = "recency", **more: Any
    ) -> dict[str, Any]:
        """`who`'s `memory.list` answer in `order`, asking for per-item content unless
        `asked` is False."""
        body = {"namespace": ENG, "agent": WRITER_AGENT, "sort_by": order, **more}
        return dict(await w.ok(who, "memory.list", asking(body, asked)))

    async def listed(who: str, *, asked: bool = True, order: str = "recency") -> set[str]:
        """The rows of `ROWS` `who`'s `memory.list` serves in `order`, asking as
        `list_answer` does."""
        entries = (await list_answer(who, asked=asked, order=order))["entries"]
        return {e["memory_key"] for e in entries} & set(ROWS)

    async def keyed(who: str) -> set[str]:
        """The rows of `ROWS` `who`'s `memory.keys` names, asking for per-item content:
        the set an exporter checks the pages of `listed` against."""
        body = {"namespace": ENG, "include_per_item": True}
        return {k["memory_key"] for k in (await w.ok(who, "memory.keys", body))["keys"]} & set(ROWS)

    async def bulk(who: str, *, asked: bool = True) -> set[str]:
        """The rows of `ROWS` `who`'s `memory.bulk_get` serves, one call for the keys of
        each user they are stored under, asking as `listed` does."""
        found: set[str] = set()
        for user in {more.get("user_id", "-") for more in ROWS.values()}:
            keys = [key for key, more in ROWS.items() if more.get("user_id", "-") == user]
            body = {"namespace": ENG, "agent": WRITER_AGENT, "user_id": user, "memory_keys": keys}
            answer = await w.ok(who, "memory.bulk_get", asking(body, asked))
            found |= set(answer["results"])
        return found

    async def stacked(who: str) -> set[str]:
        """The rows of `ROWS` the pinned and recent sections of `who`'s `memory.stack`
        serve, a read marked automatic that asks for per-item content."""
        body = {"namespace": ENG, "agent": WRITER_AGENT, "include_per_item": True}
        answer = await w.ok(who, "memory.stack", body, **{"X-Loom-Read": "automatic"})
        sections = ("pinned", "recent_recall")
        return {e["memory_key"] for e in answer["entries"] if e["section"] in sections} & set(ROWS)

    async def fetched(who: str) -> bool:
        """Whether `who`'s `knowledge.get` of `P`, unmarked, serves it."""
        body = {"namespace": ENG, "source_uri": w.p.public_uri, "include_per_item": True}
        return bool((await w.ok(who, "knowledge.get", body))["found"])

    labelled = {"pricing", "labelled-note"}
    _limit(monkeypatch, "any")
    assert await got("xw") == set(ROWS)
    assert await got("l") == labelled
    assert labelled <= await listed("l")
    assert await bulk("l") == labelled
    assert labelled <= await stacked("xw")

    # `off` refuses every caller: l reads none of the rows, and x only the two it wrote.
    _limit(monkeypatch, "off")
    assert await got("xw") == {"labelled-note", "kept-note"}
    # Each listing names the bulk limit and counts `P` once, whichever rows carry it and
    # whether or not one of them matched.
    clamped = {
        "field": "include_per_item",
        "requested": True,
        "served": {"items": "admitted", "rows": "admitted"},
        "setting": "bulk_per_item",
        "reason": "clamped",
        "left_out": 1,
    }
    for order in ("recency", "score"):
        assert "pricing" not in await listed("xw", order=order)
        assert "labelled-note" in await listed("xw", order=order)
        for who in ("xw", "l"):
            assert _per_item(await list_answer(who, order=order)) == clamped, (who, order)
        for prefix in ("pricing", "no-such-key"):
            answer = await list_answer("l", order=order, prefix=prefix)
            assert _per_item(answer) == clamped, (order, prefix)
    # x's pack of the rows serves none of another writer's, and names the recall limit.
    packed = await _pack(w, "xw", STORED["pricing"], section="memories")
    assert STORED["pricing"] not in packed["rendered"]
    assert _per_item(packed) == {**clamped, "setting": "recall_per_item"}
    assert await keyed("xw") == {"labelled-note", "kept-note"}
    assert await bulk("xw") == {"labelled-note", "kept-note"}
    # The memory stack serves x's own row of the refused collection, and not another's.
    stack = await stacked("xw")
    assert "labelled-note" in stack and "pricing" not in stack
    assert await got("l") == set()
    assert not await listed("l")
    assert await keyed("l") == set()
    assert await bulk("l") == set()
    # x's agent token wrote none of them, and its pack leaves `P` out.
    assert await got("x-agent") == set()
    assert not await listed("x-agent")
    assert await keyed("x-agent") == set()
    assert await bulk("x-agent") == set()
    # A bulk read that does not ask serves its caller's own rows alone: none of these.
    for who in ("l", "x-agent"):
        assert not await listed(who, asked=False)
        assert await bulk(who, asked=False) == set()
    assert PRICE not in (await _pack(w, "x-agent", w.p.content))["rendered"]
    # A read the agent calls itself takes no limit.
    assert await got("x-agent", automatic=False) == set(ROWS)
    assert await fetched("x-agent")
    # A dashboard session takes no limit.
    assert await got("l-dashboard") == labelled
    assert labelled <= await listed("l-dashboard")

    # `people` admits a person, and a token that reads as its person.
    _limit(monkeypatch, "people")
    assert await got("l") == labelled
    assert labelled <= await listed("l")
    assert await got("x-agent") == set(ROWS)
    assert PRICE in (await _pack(w, "x-agent", w.p.content))["rendered"]


async def test_a_clamped_pack_records_no_read_of_what_it_left_out(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r, whom `P`'s list leaves out, writes into `eng` and may read the copy `R`, whose
    list names r alone, so no label set of `eng~derived` carries an item r may read. r's
    pack under `off` leaves `R` out and counts it, and r's next `memory.set` into `eng` is
    stored there with no label. Fails when counting what a limit left out records it as
    read, which keeps the caller's next write out of its own namespace."""
    from server.auth.jwt import mint_token
    from server.core.datetimes import naive_utc_now
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.memory.app import run_reads
    from tests.integration import _mirrored_copy
    from tests.integration._resources import grant_rows

    w = writes.w
    rota = "# Rota\n\nThe night rota starts at ten.\n"
    await _mirrored_copy.document(
        w.org,
        w.p.mirror,
        f"gdrive:rota#{w.p.source}",
        rota,
        title="Rota",
        access_json=to_json(AccessList(emails=(email("r"),))),
        tags=("source-id:" + w.p.source,),
    )
    granted = {"status": "active", "granted_by": "ops", "revoked_at": None}
    grant = {"org": w.org, "namespace": ENG, "subject": "r", "role": "writer", "version": 2}
    await grant_rows(w.store, [{**grant, **granted, "granted_at": naive_utc_now()}])
    w.tokens["rw"] = mint_token(
        "r",
        w.org,
        [ENG, R1],
        ["writer"],
        ttl_seconds=600,
        is_service_account=False,
        session_id=f"s-{uuid4().hex[:8]}",
        first_party=True,
    )
    # Reads record their items, as on a fleet that runs this build: this process sends no
    # heartbeat, which would say so.
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)

    _limit(monkeypatch, "off")
    clamped = await _pack(w, "rw", rota)
    assert "night rota" not in clamped["rendered"]
    entry = _per_item(clamped)
    assert entry is not None and (entry["reason"], entry["setting"], entry["left_out"]) == (
        "clamped",
        "recall_per_item",
        1,
    ), clamped.get("applied")
    body = {"namespace": ENG, "agent": WRITER_AGENT, "memory_key": "after-clamp", "value": NOTE}
    wrote = await w.ok("rw", "memory.set", body)
    (head,) = await writes.heads("after-clamp")
    assert (wrote["withheld"], head["namespace"], head["user_id"]) == (None, ENG, "-")
    assert not kept_entries(head["entries"])
