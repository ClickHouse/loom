"""Writes drawn from per-item reads, in this process over HTTP on a server that requires a
token (`per_item_world`).

x signs in with a writer grant on `eng` and reads copies of `P`'s mirror: each read is an
item entry under the writer identity key of x's sign-in session, as a read of the copy
records it, so x's next `memory.set` into `eng` is attributed to those items. Bot w's runs
read `r1` and copies the same way, under the run, and its token `wr` writes into `eng`
and reads `r1`. `eng` is read by x, l and r; `P`'s list names x and l, `Q`'s names x
alone. The cases read the stored rows from ClickHouse, so they skip under the Postgres
authority, as `served` does.

`Bulk` makes a reader's bulk reads of `eng`, over the rows bot w stored and x's kept row
(`PER_ITEM_KEYS`), which `Writes.link` links to a key no row holds; `administer` gives a
person an admin grant on `eng` and a token of it, as a snapshot asks.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import pytest_asyncio

from server.core.datetimes import naive_utc_now
from server.core.label_scope import ItemRef
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ITEM, ITEM_INCOMPLETE
from tests.integration._per_item_entry import per_item_entry
from tests.integration._resources import grant_rows
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    R1,
    ROWS,
    SHADOW,
    WRITER,
    PerItemWorld,
    _read,
    per_item,
    served,
)

# The sign-in session of x's writer token, whose writer identity key holds x's item reads.
SESSION = "s-per-item-writer"
KEY = f"wid:ses:{SESSION}"
X = principal_of(Claims("x", token_id="jti-x-writer", person="x"))
# The per-item rows of `eng` by the user each is stored under: bot w's, which carry `P`'s
# item set, and `kept-note`, which x writes after reading `P`, kept for x.
PER_ITEM_KEYS = {**dict.fromkeys(ROWS, "-"), "kept-note": "x"}
# The key x's links lead to, which no row holds: an exported link follows the rows at its
# ends, so a link stands for the row at its start.
ANCHOR = "anchor"


@dataclass
class Writes:
    """The per-item world, with x's writer token (`xw`)."""

    w: PerItemWorld

    async def read(self, *items: ItemRef, key: str = KEY) -> None:
        """x's reads of `items`, as item entries under x's writer identity key `key`, that
        of x's writer token's session unless named."""
        ident = run_reads.Ident(actor="x")
        rows = [
            run_reads._row(
                self.w.org,
                key,
                ITEM,
                i.mirror,
                0,
                "",
                X,
                ident,
                item=i.source_uri,
                reader_person="x",
            )
            for i in items
        ]
        await run_reads.store.insert(rows)

    async def bot_run(self, run: str, *items: ItemRef) -> dict[str, str]:
        """Bot w's run `run`, which read `r1` and `items`; the header that names it."""
        await run_reads.begin(self.w.org, run, WRITER)
        await _read(self.w.org, f"run:{run}", WRITER, R1)
        ident = run_reads.Ident(actor=WRITER.subject)
        rows = [
            run_reads._row(
                self.w.org, f"run:{run}", ITEM, i.mirror, 0, "", WRITER, ident, item=i.source_uri
            )
            for i in items
        ]
        await run_reads.store.insert(rows)
        return {"X-Loom-Run-Id": run}

    async def bot_wrote(
        self, run: str, key: str, value: str, *, item: ItemRef | None = None, **more: Any
    ) -> None:
        """Bot w's `memory.set` of `key` into `eng` with `value` and `more`, sent by its run
        `run`, which read `item` (`P` unless named): stored for the readers the item admits,
        labelled with its item set and kept for no one."""
        sent = await self.bot_run(run, item or self.w.item_p)
        body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": value, **more}
        held = (await self.w.ok("wr", "memory.set", body, **sent))["withheld"]
        assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), held

    async def seed_labelled_decision(self, key: str, namespace: str = ENG) -> None:
        """Give a labelled row the type of a stored decision for a read test.
        A new memory.set refuses to put a typed decision in a derived shadow."""
        await self.w.store.execute(
            "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
            " 'decision' AS memory_type) FROM (SELECT * FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}"
            " AND memory_key = {key:String} AND tombstoned_at IS NULL)",
            {"org": self.w.org, "ns": f"{namespace}~derived", "agent": AGENT, "key": key},
        )

    async def link(self, *keys: str) -> None:
        """x's typed links from each of `keys` in `eng` to `ANCHOR`."""
        for key in keys:
            body = {"namespace": ENG, "from_key": key, "to_key": ANCHOR, "relation": "related_to"}
            await self.w.ok("xw", "memory.link", body)

    async def served(self, who: str, key: str, **more: Any) -> bool:
        """Whether `who`'s `memory.get` of `key` in `eng` serves it, asked for every row
        `who`'s access admits: a client that sends no build reads its own alone."""
        body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "include_per_item": True}
        body |= more
        return bool((await self.w.ok(who, "memory.get", body))["found"])

    async def lose_reads(self) -> None:
        """Mark x's writer identity key as having lost item reads."""
        ident = run_reads.Ident(actor="x")
        row = run_reads._row(self.w.org, KEY, ITEM_INCOMPLETE, "", 0, "", X, ident)
        await run_reads.store.insert([row])

    async def set(self, key: str, value: str, **more: Any) -> httpx.Response:
        """x's `memory.set` of `key` into `eng`."""
        body = {"org": self.w.org, "namespace": ENG, "agent": AGENT, "memory_key": key}
        sent = {"Authorization": f"Bearer {self.w.tokens['xw']}"}
        return await self.w.http.post(
            "/v1/memory.set", json={**body, "value": value, **more}, headers=sent
        )

    async def ok(self, key: str, value: str, **more: Any) -> dict[str, Any]:
        r = await self.set(key, value, **more)
        assert r.status_code == 200, f"memory.set {key}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def heads(self, key: str) -> list[dict[str, Any]]:
        """The live rows of `key` in `eng` and its shadow: namespace, user, value (decoded
        from the JSON it is stored as), label and the item set its label set carries."""
        rows = await self.w.store.query_all(
            "SELECT m.namespace AS namespace, m.user_id AS user_id, m.value AS value,"
            " m.input_namespaces AS entries, s.item_set_id AS item_set_id"
            " FROM loom.memory AS m FINAL"
            " LEFT JOIN loom.label_sets AS s FINAL"
            " ON s.org = m.org AND s.namespace = m.namespace AND s.label_set_id = m.label_set_id"
            " WHERE m.org = {org:String} AND m.memory_key = {key:String}"
            " AND m.tombstoned_at IS NULL"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org, "key": key},
        )
        return [{**r, "value": json.loads(r["value"])} for r in rows]

    async def items_of(self, item_set_id: int) -> set[ItemRef]:
        """The items the item set `item_set_id` holds."""
        rows = await self.w.store.query_all(
            "SELECT mirror, source_uri FROM loom.label_item_sets FINAL"
            " WHERE org = {org:String} AND item_set_id = {id:UInt64}"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.w.org, "id": item_set_id},
        )
        return {ItemRef(str(r["mirror"]), str(r["source_uri"])) for r in rows}


class Bulk:
    """`who`'s bulk reads of `eng` (x's writer token's unless named), each sending
    `include_per_item` as `asked` (None: left out) with `headers`, over HTTP, or with `mcp`
    as `loom_op` tool calls, which serve `memory.list` and `memory.export_evidence` alone.
    Each read answers its `include_per_item` entry less its unset values, as an MCP reply
    sends it."""

    def __init__(
        self,
        w: PerItemWorld,
        asked: Any,
        headers: Mapping[str, str],
        *,
        who: str = "xw",
        mcp: bool = False,
    ) -> None:
        self.w, self.asked, self.headers, self.who, self.mcp = w, asked, headers, who, mcp

    async def ok(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        sent = body if self.asked is None else {**body, "include_per_item": self.asked}
        return await self.w.call(
            self.who, op, {"namespace": ENG, **sent}, self.headers, mcp=self.mcp
        )

    async def listed(self) -> set[str]:
        """The per-item keys `memory.list` serves with every identity at `*`."""
        body = {"agent": "*", "user_id": "*", "session_id": "*"}
        entries = (await self.ok("memory.list", body))["entries"]
        return {e["memory_key"] for e in entries} & PER_ITEM_KEYS.keys()

    async def keyed(self) -> tuple[set[str], dict[str, Any] | None]:
        """The per-item keys `memory.keys` names, and its entry."""
        answer = await self.ok("memory.keys", {})
        keys = {k["memory_key"] for k in answer["keys"]} & PER_ITEM_KEYS.keys()
        return keys, _entry(answer)

    async def bulk(self) -> tuple[set[str], set[str], list[dict[str, Any] | None]]:
        """The per-item keys `memory.bulk_get` serves and answers missing, one call for the
        keys of each user they are stored under, and each answer's entry."""
        found: set[str] = set()
        missing: set[str] = set()
        entries = []
        for user in sorted(set(PER_ITEM_KEYS.values())):
            keys = [k for k, u in PER_ITEM_KEYS.items() if u == user]
            body = {"agent": AGENT, "user_id": user, "memory_keys": keys}
            answer = await self.ok("memory.bulk_get", body)
            found |= set(answer["results"])
            missing |= set(answer["missing"])
            entries.append(_entry(answer))
        return found, missing, entries

    async def edges(self) -> tuple[set[tuple[str, str]], dict[str, Any] | None]:
        """The exported links, by the keys at their ends, and the page's entry."""
        answer = await self.ok("memory.export_evidence", {"kind": "edges"})
        return {(e["from_key"], e["to_key"]) for e in answer["edges"]}, _entry(answer)

    async def chunked(self) -> tuple[set[str], dict[str, Any] | None]:
        """The rows the exported chunks were cut from, by key, and the page's entry."""
        answer = await self.ok("memory.export_evidence", {"kind": "chunks"})
        return {c["parent_memory_key"] for c in answer["chunks"]}, _entry(answer)

    async def digested(self) -> dict[str, Any] | None:
        """The entry of the digest page: a digest stands on no labelled row, so the page
        holds none of these rows' digests, and counts what its label scope left out."""
        return _entry(await self.ok("memory.export_evidence", {"kind": "digests"}))


def _entry(answer: dict[str, Any]) -> dict[str, Any] | None:
    return per_item_entry(answer, unset_dropped=True)


async def administer(w: PerItemWorld, mint_test_token: Any, who: str, session: str) -> None:
    """`who`'s admin grant on `eng`, above its viewer and writer ones, and its admin token
    (`<who>a`) of the sign-in session `session`."""
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    admin = {"org": w.org, "namespace": ENG, "subject": who, "role": "admin", "version": 3}
    await grant_rows(w.store, [{**admin, "revoked_at": None, **granted}])
    w.tokens[f"{who}a"] = mint_test_token(
        org=w.org,
        namespaces=["*"],
        roles=["writer", "admin"],
        subject=who,
        is_service_account=False,
        session_id=session,
        first_party=True,
    )


async def around_a_read(writes: Writes) -> list[str]:
    """Writes into `eng` around x's read of `P`. Before it, x's plain `revised` and
    `beside`. After it, x's `labelled-note` asked labelled, `kept-note` kept for x, a
    labelled revision of `revised`, stored in the shadow, which tombstones its version in
    `eng`, and `beside` kept for x, which leaves the shared row live; then bot w's plain
    `office`, which declares no read. Returns the request ids of x's four writes after the
    read."""
    w = writes.w
    for key in ("revised", "beside"):
        await writes.ok(key, f"The {key} note.")
    await writes.read(w.item_p)
    text = "The list price rises four percent next quarter."
    after = [
        await writes.set("labelled-note", text, per_item_outcome="labelled"),
        await writes.set("kept-note", text),
        await writes.set("revised", text, per_item_outcome="labelled"),
        await writes.set("beside", text),
    ]
    assert [r.status_code for r in after] == [200] * 4, [r.text[:400] for r in after]
    assert after[-1].json()["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "office", "labels": []}
    await w.ok("w", "memory.set", {**body, "value": "The office opens at eight."})
    return [r.headers["X-Request-Id"] for r in after]


def detail(r: httpx.Response) -> dict[str, Any]:
    return dict(r.json()["detail"])


def kept_entries(entries: Sequence[str]) -> list[str]:
    return [e for e in entries if str(e).endswith("#kept")]


@pytest_asyncio.fixture
async def writes(per_item: PerItemWorld, mint_test_token: Any) -> Writes:  # noqa: F811
    """x as a writer of `eng`: a writer grant over x's viewer one, and a token of a
    sign-in session; and bot w's token that reads `r1` too (`wr`)."""
    w = per_item
    now = naive_utc_now()
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    await grant_rows(
        w.store,
        [
            {
                "org": w.org,
                "namespace": ENG,
                "subject": "x",
                "role": "writer",
                "version": 2,
                **granted,
            }
        ],
    )
    w.tokens["wr"] = mint_test_token(
        org=w.org, namespaces=[ENG, R1], roles=["writer"], subject=WRITER.subject
    )
    w.tokens["xw"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1],
        roles=["writer"],
        subject="x",
        is_service_account=False,
        session_id=SESSION,
        first_party=True,
    )
    return Writes(w)
