"""What a read serves of per-item content when the call does not name `include_per_item`,
for clients of this release and of the previous one.

In this process over HTTP (`per_item_writes`, `per_item_questions`): x read the copy `P`,
whose list names x and l, and wrote `kept-note` and the long `kept-long`, kept in x's own
scope; bot w's `pricing` and `roadmap` carry `P`'s item set; r reads `eng` and `P`'s list
leaves r out. A bulk read (`memory.list`, `memory.keys`, `memory.bulk_get`,
`memory.export_evidence` of links, chunks and digests) serves x's kept rows, their links
and chunks, and not w's, from a client of any release over HTTP and as an MCP tool call,
and each answer counts `P` once; `false` serves none of them and `true` all. A bulk read
that serves no row records nothing, so x's next write is stored, and so does a file's read,
a brief, the brief list, a key's backlinks, the proposals, conflicts or link suggestions
sent `own` that serves none. The previous release's SDK and
its `loom` CLI send the SDK's build, and its plugins send none. x's `memory.get` from the
previous release's SDK, or from a request that names no build, serves x's kept row and not
w's, and its `memory.search` serves neither: its ranked legs read tables that name no
writer, where `own` reads no row that carries items. Each counts `P`. This release's SDKs
and a later build are served both by each. r's reads of w's row answer as those of a key,
or a query, that matches nothing, with the count 0. A pack serves neither the copy nor a
per-item row unless asked. The previous release's plugin, polling the question its run
asked and kept for x, gets the question and, once x answers, the answer.
"""

from __future__ import annotations

from functools import partial
from typing import Any
from uuid import uuid4

import pytest

from server.memory.app import run_reads
from tests.integration.fixtures.access import previous_build, release_build
from tests.integration.per_item_entry import left_out_entry, per_item_entry
from tests.integration.per_item_questions import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    INBOX,
    Asking,
    asking,
    per_item,
    served,
    writes,
)
from tests.integration.per_item_world import ROWS, PerItemWorld
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    Writes,
    kept_entries,
    labelled_reads,
)

pytestmark = pytest.mark.asyncio

NOTE = "The list price rises four percent next quarter."
# A note long enough that its write stores chunks beside its row.
LONG = " ".join(f"Supplier {n} holds the list price through the quarter." for n in range(60))
# The rows the cases read, by key, with the user each is stored under.
KEYS = {"pricing": "-", "roadmap": "-", "kept-note": "x"}
# A line of `P`'s text, which a pack that serves `P` renders.
PRICE = "The price list."
QUESTION = "Do we hold the list price next quarter?"


# The cases read over HTTP and as MCP tool calls, whose replies leave out unset values.
_per_item = partial(per_item_entry, unset_dropped=True)
_entry = partial(left_out_entry, unset_dropped=True)


class _Bulk:
    """x's bulk reads of `eng`, each sending `include_per_item` as `asked` (None: left
    out) with `headers`, over HTTP, or with `mcp` as `loom_op` tool calls, which serve
    `memory.list` and `memory.export_evidence` alone."""

    def __init__(
        self, w: PerItemWorld, asked: Any, headers: dict[str, str], *, mcp: bool = False
    ) -> None:
        self.w, self.asked, self.headers, self.mcp = w, asked, headers, mcp

    async def ok(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        sent = body if self.asked is None else {**body, "include_per_item": self.asked}
        if not self.mcp:
            return dict(await self.w.ok("xw", op, {"namespace": ENG, **sent}, **self.headers))
        call = {"op": op, "arguments": {"org": self.w.org, "namespace": ENG, **sent}}
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": call},
        }
        headers = {
            "Authorization": f"Bearer {self.w.tokens['xw']}",
            "Mcp-Session-Id": uuid4().hex,
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        r = await self.w.http.post("/mcp", json=rpc, headers=headers)
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"])

    async def listed(self) -> set[str]:
        """The keys `memory.list` serves with every identity at `*`."""
        body = {"agent": "*", "user_id": "*", "session_id": "*"}
        entries = (await self.ok("memory.list", body)).get("entries", [])
        return {e["memory_key"] for e in entries} & set(KEYS)

    async def keyed(self) -> tuple[set[str], dict[str, Any] | None]:
        """The keys `memory.keys` names, and its entry."""
        answer = await self.ok("memory.keys", {})
        return {k["memory_key"] for k in answer.get("keys", [])} & set(KEYS), _per_item(answer)

    async def bulk(self) -> tuple[set[str], set[str], list[Any]]:
        """The keys `memory.bulk_get` serves and answers missing, one call for the keys of
        each user they are stored under, and each answer's entry."""
        found: set[str] = set()
        missing: set[str] = set()
        entries = []
        for user in sorted(set(KEYS.values())):
            keys = [k for k, u in KEYS.items() if u == user]
            body = {"agent": AGENT, "user_id": user, "memory_keys": keys}
            answer = await self.ok("memory.bulk_get", body)
            found |= set(answer.get("results", {}))
            missing |= set(answer.get("missing", []))
            entries.append(_per_item(answer))
        return found, missing, entries

    async def edges(self) -> tuple[set[tuple[str, str]], dict[str, Any] | None]:
        answer = await self.ok("memory.export_evidence", {"kind": "edges"})
        edges = answer.get("edges", [])
        return {(e["from_key"], e["to_key"]) for e in edges}, _per_item(answer)

    async def chunked(self) -> tuple[set[str], dict[str, Any] | None]:
        """The rows the exported chunks were cut from, by key, and the page's entry."""
        answer = await self.ok("memory.export_evidence", {"kind": "chunks"})
        return {c["parent_memory_key"] for c in answer.get("chunks", [])}, _per_item(answer)

    async def digested(self) -> dict[str, Any] | None:
        """The entry of the digest page: a digest stands on no labelled row, so the page
        holds none of these rows' digests, and counts what its label scope left out."""
        return _per_item(await self.ok("memory.export_evidence", {"kind": "digests"}))


async def _linked(w: PerItemWorld) -> None:
    """x's typed links from `kept-note` and from `pricing` to `anchor`, a key no row
    holds: an exported link follows the rows at its ends."""
    for key in ("kept-note", "pricing"):
        body = {"namespace": ENG, "from_key": key, "to_key": "anchor", "relation": "related_to"}
        await w.ok("xw", "memory.link", body)


async def test_a_bulk_read_serves_the_callers_own_row_from_a_client_of_any_release(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when a bulk read that does not ask serves w's rows, or not x's own with its
    links and chunks, or does not count `P` once, the same whether or not a row of it was
    asked for; or when `false` serves x's own rows, or `true` leaves w's out. The bulk
    default holds for every client build, over HTTP and as an MCP tool call."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("kept-note", NOTE)
    assert (await writes.ok("kept-long", LONG))["chunks_written"] > 0
    await _linked(w)
    for read in (
        _Bulk(w, None, {}),
        _Bulk(w, None, {"X-Loom-SDK": previous_build("loom-py")}),
        _Bulk(w, None, {"X-Loom-SDK": release_build("loom-py")}),
        _Bulk(w, None, {"X-Loom-SDK": release_build("loom-ts")}),
        _Bulk(w, None, {}, mcp=True),
    ):
        how = (read.headers, read.mcp)
        counted = _entry(None, "none", "own", 1)
        assert await read.listed() == {"kept-note"}, how
        assert await read.edges() == ({("kept-note", "anchor")}, counted), how
        assert await read.chunked() == ({"kept-long"}, counted), how
        assert await read.digested() == counted, how
        if read.mcp:
            continue  # MCP serves neither `memory.keys` nor `memory.bulk_get`
        assert await read.keyed() == ({"kept-note"}, counted), how
        found, missing, entries = await read.bulk()
        assert (found, missing) == ({"kept-note"}, {"pricing", "roadmap"}), how
        # One call per user, each counting the one document of the rows left out.
        assert entries == [counted] * 2, how

    refused = _Bulk(w, False, {})
    counted = _entry(False, "none", "none", 1)
    assert await refused.listed() == set()
    assert await refused.keyed() == (set(), counted)
    found, missing, entries = await refused.bulk()
    assert (found, missing) == (set(), set(KEYS))
    assert entries == [counted] * 2
    assert await refused.edges() == (set(), counted)
    assert await refused.chunked() == (set(), counted)
    assert await refused.digested() == counted

    asked = _Bulk(w, True, {})
    assert await asked.listed() == set(KEYS)
    # Nothing is left out, so no read counts.
    assert await asked.keyed() == (set(KEYS), None)
    found, missing, entries = await asked.bulk()
    assert (found, missing, entries) == (set(KEYS), set(), [None, None])
    assert await asked.edges() == ({("kept-note", "anchor"), ("pricing", "anchor")}, None)
    assert await asked.chunked() == ({"kept-long"}, None)
    assert await asked.digested() is None


async def test_a_read_that_serves_no_row_leaves_the_next_write_stored(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bulk read that does not ask, or a read a coding agent makes on its own
    with `include_per_item: own`, serves no row and records the label sets its scope admits
    as read: an empty list page, a `memory.bulk_get` whose keys all answer missing (w's
    `pricing` among them), a digest page, `memory.for_file` of a file no row names,
    `session.brief_get` of no brief, `memory.backlinks` of a key no row holds, and, as a
    session start asks them, an empty brief list, the counts of x's proposals and of the
    conflicts, and x's link suggestions. Under the bulk default and `own` those sets
    include `P`'s, read on x's own rows alone, so x's next `memory.set` into `eng` would be
    kept for x with `P`, though x was served no row of it."""
    w = writes.w
    # Reads record their items, as on a fleet that runs this build: this process sends no
    # heartbeat, which would say so.
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)
    bulk = {"agent": AGENT, "user_id": "-", "memory_keys": ["pricing", "absent"]}
    absent = {"agent": AGENT, "memory_key": "absent"}
    # The list goes first: each write stores a row it would serve.
    reads = {
        "after-list": (None, "memory.list", {"agent": "*", "user_id": "*", "session_id": "*"}),
        "after-bulk": (None, "memory.bulk_get", bulk),
        "after-digests": (None, "memory.export_evidence", {"kind": "digests"}),
        "after-file": ("own", "memory.for_file", {"path": "src/unnamed.py"}),
        "after-brief": ("own", "session.brief_get", {"agent": AGENT, "brief_key": "absent"}),
        "after-backlinks": ("own", "memory.backlinks", absent),
        "after-brief-list": ("own", "session.brief_list", {"agent": AGENT}),
        "after-proposals": ("own", "memory.proposals", {"count_only": True, "mine": True}),
        "after-conflicts": ("own", "conflicts.list", {"count_only": True}),
        "after-suggestions": ("own", "memory.suggestions", {"mine": True}),
    }
    # The answer fields that would hold a row each op served: a conflicts count's
    # `proposals` is a number.
    holding = {
        "memory.list": ("entries",),
        "memory.bulk_get": ("results",),
        "memory.export_evidence": ("digests",),
        "memory.for_file": ("hits",),
        "session.brief_get": ("found",),
        "memory.backlinks": ("versions", "links_in"),
        "session.brief_list": ("briefs",),
        "memory.proposals": ("proposals",),
        "conflicts.list": ("rows",),
        "memory.suggestions": ("suggestions",),
    }
    for key, (asked, op, body) in reads.items():
        answer = await _Bulk(w, asked, {}).ok(op, body)
        assert not any(answer.get(f) for f in holding[op]), answer
        wrote = await writes.ok(key, NOTE)
        (head,) = await writes.heads(key)
        assert (wrote.get("withheld"), head["namespace"], head["user_id"]) == (None, ENG, "-"), op
        assert not kept_entries(head["entries"]) and not head["item_set_id"], op


async def _got(w: PerItemWorld, who: str, key: str, **headers: str) -> dict[str, Any]:
    body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "user_id": KEYS.get(key, "-")}
    return dict(await w.ok(who, "memory.get", body, **headers))


async def _search(w: PerItemWorld, who: str, query: str, **headers: str) -> dict[str, Any]:
    body = {"namespace": ENG, "query": query, "read_scope": "namespace"}
    return dict(await w.ok(who, "memory.search", body, **headers))


async def _searched(w: PerItemWorld, who: str, query: str, **headers: str) -> set[str]:
    return {hit["memory_key"] for hit in (await _search(w, who, query, **headers))["results"]}


def _later_build(client: str) -> str:
    """The `X-Loom-SDK` value of a build of `client` later than this release's."""
    major, minor, *_ = release_build(client).split("/")[1].split(".")
    return f"{client}/{major}.{int(minor) + 1}.0"


async def test_an_earlier_clients_keyed_read_serves_its_own_row_alone(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when the previous release's SDK, or a request that names no build, is served
    w's row by `memory.get` or `memory.search`, is not served x's own by `memory.get` or is
    served it by `memory.search`, whose ranked legs name no writer and so rank none of x's
    kept rows, or is not told it left `P` out; or when this release's SDKs, or a later
    build, are not served w's row, or x's own by a search. r's `memory.get` of w's row
    answers as one of a key that holds nothing, and r's `memory.search` whose only match is
    w's row as one that matches nothing, each with the count 0."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("kept-note", NOTE)
    # An earlier client is served its own rows and told it left `P`'s rows out.
    earlier = _entry(None, "admitted", "own", 1)
    for headers in ({}, {"X-Loom-SDK": previous_build("loom-py")}):
        kept, labelled = [await _got(w, "xw", key, **headers) for key in ("kept-note", "pricing")]
        assert kept["found"] and not labelled["found"], headers
        assert _per_item(kept) == _per_item(labelled) == earlier, headers
        found = await _search(w, "xw", ROWS["pricing"], **headers)
        assert "pricing" not in {hit["memory_key"] for hit in found["results"]}, headers
        assert _per_item(found) == earlier, headers
        # The ranked legs read embeddings, which name no writer, so `own` renders there as
        # `none`: the search fails closed on x's kept row too.
        assert "kept-note" not in await _searched(w, "xw", NOTE, **headers), headers
    for build in (release_build("loom-py"), release_build("loom-ts"), _later_build("loom-py")):
        sent = {"X-Loom-SDK": build}
        got = await _got(w, "xw", "pricing", **sent)
        assert got["found"] and _per_item(got) is None, build
        assert "pricing" in await _searched(w, "xw", ROWS["pricing"], **sent), build
        assert "kept-note" in await _searched(w, "xw", NOTE, **sent), build
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "pricing", "include_per_item": True}
    assert (await w.ok("xw", "memory.get", body))["found"]
    # r's list leaves `P` out: a read of w's row answers as one that matches nothing.
    unseen = _entry(None, "admitted", "own", 0)
    labelled, nothing = [await _got(w, "r", key) for key in ("pricing", "absent")]
    assert not labelled["found"] and not nothing["found"]
    assert _per_item(labelled) == _per_item(nothing) == unseen
    matched, unmatched = [await _search(w, "r", q) for q in (ROWS["pricing"], uuid4().hex)]
    assert matched["results"] == unmatched["results"] == []
    assert _per_item(matched) == _per_item(unmatched) == unseen


async def test_a_pack_serves_per_item_content_only_when_asked(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when a pack that does not ask serves the copy `P` or x's kept row."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("kept-note", NOTE)

    async def pack(query: str, **more: Any) -> dict[str, Any]:
        body = {
            "namespace": ENG,
            "agent": AGENT,
            "user_id": "x",
            "query": query,
            "only_sections": ["memories", "knowledge"],
            "include_knowledge": True,
            **more,
        }
        return dict(await w.ok("xw", "context.pack", body))

    for query in (w.p.content, NOTE):
        unasked = await pack(query)
        assert PRICE not in unasked["rendered"] and NOTE not in unasked["rendered"]
        entry = _per_item(unasked)
        assert entry is not None and entry["served"] == {"items": "none", "rows": "none"}
    assert PRICE in (await pack(w.p.content, include_per_item=True))["rendered"]


async def test_a_previous_release_poll_gets_its_kept_question_and_its_answer(
    asking: Asking,  # noqa: F811
) -> None:
    """Fails when the previous release's plugin, which sends no `include_per_item`, polls
    the question its run asked and kept for x and is not served it, or its answer."""
    at = asking
    await at.read("x", at.w.item_p)
    asked = await at.ask(QUESTION)
    qid = asked["question_id"]
    assert asked["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, asked

    async def poll() -> dict[str, Any]:
        body = {"org": at.w.org, "namespace": ENG, "agent": AGENT, "question_id": qid}
        sent = {
            "Authorization": f"Bearer {at.w.tokens['xw']}",
            "X-Loom-SDK": previous_build("loom-py"),
        }
        r = await at.w.http.post("/v1/question.ask", json={**body, "to": INBOX}, headers=sent)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    assert (await poll())["status"] == "open"
    out = await at.answer("x", qid, note="The quarter is booked.")
    assert out.status_code == 200, out.text[:400]
    polled = await poll()
    assert polled["status"] == "answered" and polled["answer"]["note"] == "The quarter is booked."
