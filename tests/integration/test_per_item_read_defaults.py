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
its `loom` CLI send the SDK's build, and its plugins send none. x's `memory.get` and
`memory.search` from the previous release's SDK, or from a request that names no build,
serve x's kept row and not w's, and each counts `P`. This release's SDKs and a later build
are served both by each. r's reads of w's row answer as those of a key,
or a query, that matches nothing, with the count 0. A pack serves neither the copy nor a
per-item row unless asked, and so does a pack from an SDK workflow under a consented bot's
token for x, whose run's write is kept for x only after a pack that asked. The previous
release's plugin, polling the question its run asked and kept for x, gets the question
and, once x answers, the answer. This release's memory provider recalls and reads, for x
and not for r, a row drawn from `P`.

The collection limits bound a read that asks, never one a caller makes on purpose: with
both at `off`, x's deliberate reads (`memory.search`, `memory.get`, `knowledge.get`,
`knowledge.outline` and the download of `P`, `knowledge.search`, `search.query`) from this
release's clients over HTTP, and as MCP tool calls from a client of any release, serve w's
row, x's kept row and `P`, r's none of them, and neither answer counts; the previous
release's SDK is served `P` and x's kept row, and not w's. x's agent fetches, outlines and
downloads `P` whole, and r's fetch of it answers as one of a missing document. A bot that
`P`'s list leaves out is served by the bulk reads sent `true` a row whose copy is open to
anyone, until the bulk limit is `people`, which names itself in the answer. A file's read
serves x's kept row and w's decision, each drawn from `P`, only when asked, and its
documents never a copy in `P`'s mirror that covers the file, asked or not.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from server.core.client_build import PER_ITEM_RELEASE
from server.core.datetimes import naive_utc_now
from server.core.label_scope import ItemRef
from server.knowledge.domain.access_list import AccessList, to_json
from server.memory.app import run_reads
from tests.integration import _mirrored_copy
from tests.integration._indexed_repo import Repo, index_commit, registry_snapshot
from tests.integration._memory_provider import BASE_URL as PROVIDER_URL
from tests.integration._memory_provider import MemoryProvider
from tests.integration._per_item_entry import per_item_entry, without_unset
from tests.integration._resources import grant_rows
from tests.integration.fixtures.access import expected_per_item, previous_build, release_build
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
from tests.integration.per_item_world import R1, ROWS, SHADOW, PerItemWorld, set_limits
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
# A line of `P`'s text, which any read that serves `P` holds.
PRICE = "The price list."
QUESTION = "Do we hold the list price next quarter?"
# The file x's kept row and w's decision name.
PATH = "src/pricing/quote.py"
# An address of `eng` that holds no document.
ABSENT = "gdrive:absent-copy"


# The cases read over HTTP and as MCP tool calls, whose replies leave out unset values.
_per_item = partial(per_item_entry, unset_dropped=True)


def _entry(requested: Any, items: str, rows: str, left_out: int) -> dict[str, Any]:
    return without_unset(expected_per_item(requested, items, rows, left_out))


async def _tool(
    w: PerItemWorld,
    who: str,
    name: str,
    arguments: dict[str, Any],
    headers: dict[str, str],
    *,
    toolset: str = "",
) -> dict[str, Any]:
    """The result of `who`'s MCP call of the tool `name` with `arguments`, sent with
    `headers` on a connection of `toolset`, the deployment's default when ''."""
    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    sent = {
        "Authorization": f"Bearer {w.tokens[who]}",
        "Mcp-Session-Id": uuid4().hex,
        "Accept": "application/json, text/event-stream",
        **headers,
    }
    r = await w.http.post(f"/mcp?toolset={toolset}" if toolset else "/mcp", json=rpc, headers=sent)
    assert r.status_code == 200, r.text[:400]
    return dict(r.json()["result"])


async def _call(
    w: PerItemWorld,
    who: str,
    op: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    mcp: bool = False,
) -> dict[str, Any]:
    """`who`'s call of `op` with `body` and `headers` over HTTP, or with `mcp` as a
    `loom_op` tool call, which must succeed: its answer, or the tool's structured one."""
    if not mcp:
        return dict(await w.ok(who, op, body, **headers))
    call = {"op": op, "arguments": {"org": w.org, **body}}
    result = await _tool(w, who, "loom_op", call, headers)
    assert result.get("isError") is not True, result
    return dict(result["structuredContent"])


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
        return await _call(self.w, "xw", op, {"namespace": ENG, **sent}, self.headers, mcp=self.mcp)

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


async def _got(
    w: PerItemWorld, who: str, key: str, headers: dict[str, str] | None = None, *, mcp: bool = False
) -> dict[str, Any]:
    """`who`'s `memory.get` of `key` under the user it is stored at, sent with `headers`
    over HTTP, or with `mcp` as a `loom_op` tool call."""
    body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "user_id": KEYS.get(key, "-")}
    return await _call(w, who, "memory.get", body, headers or {}, mcp=mcp)


async def _search(
    w: PerItemWorld,
    who: str,
    query: str,
    headers: dict[str, str] | None = None,
    *,
    mcp: bool = False,
) -> dict[str, Any]:
    """`who`'s `memory.search` of `eng` for `query`, sent with `headers` over HTTP, or with
    `mcp` as a `loom_op` tool call."""
    body = {"namespace": ENG, "query": query, "read_scope": "namespace"}
    return await _call(w, who, "memory.search", body, headers or {}, mcp=mcp)


async def _searched(
    w: PerItemWorld, who: str, query: str, headers: dict[str, str] | None = None
) -> set[str]:
    return {hit["memory_key"] for hit in (await _search(w, who, query, headers))["results"]}


def _later_build(client: str) -> str:
    """The `X-Loom-SDK` value of a build of `client` later than this release's."""
    major, minor, *_ = release_build(client).split("/")[1].split(".")
    return f"{client}/{major}.{int(minor) + 1}.0"


async def test_an_earlier_clients_keyed_read_serves_its_own_row_alone(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when the previous release's SDK, or a request that names no build, is served
    w's row by `memory.get` or `memory.search`, is not served x's own by either, or is not
    told it left `P` out; or when this release's SDKs, or a later build, are not served w's
    row, or x's own by a search. r's `memory.get` of w's row
    answers as one of a key that holds nothing, and r's `memory.search` whose only match is
    w's row as one that matches nothing, each with the count 0."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("kept-note", NOTE)
    # An earlier client is served its own rows and told it left `P`'s rows out.
    earlier = _entry(None, "admitted", "own", 1)
    for headers in ({}, {"X-Loom-SDK": previous_build("loom-py")}):
        kept, labelled = [await _got(w, "xw", key, headers) for key in ("kept-note", "pricing")]
        assert kept["found"] and not labelled["found"], headers
        assert _per_item(kept) == _per_item(labelled) == earlier, headers
        found = await _search(w, "xw", ROWS["pricing"], headers)
        assert "pricing" not in {hit["memory_key"] for hit in found["results"]}, headers
        assert _per_item(found) == earlier, headers
        # The ranked legs find x's own rows through the memory row each document is of.
        assert "kept-note" in await _searched(w, "xw", NOTE, headers), headers
    for build in (release_build("loom-py"), release_build("loom-ts"), _later_build("loom-py")):
        sent = {"X-Loom-SDK": build}
        got = await _got(w, "xw", "pricing", sent)
        assert got["found"] and _per_item(got) is None, build
        assert "pricing" in await _searched(w, "xw", ROWS["pricing"], sent), build
        assert "kept-note" in await _searched(w, "xw", NOTE, sent), build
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


async def _downloaded(w: PerItemWorld, who: str, headers: dict[str, str]) -> bool:
    """Whether `who`'s download of `P`, sent with `headers`, serves its text; a download it
    does not serve answers as one of an address that holds nothing."""
    params = {"org": w.org, "namespace": ENG, "source_uri": w.p.public_uri}
    sent = {"Authorization": f"Bearer {w.tokens[who]}", **headers}
    r = await w.http.get("/v1/knowledge.download", params=params, headers=sent)
    assert r.status_code in (200, 404), r.text[:400]
    return r.status_code == 200 and PRICE in r.text


def _quote_p(hits: list[dict[str, Any]]) -> bool:
    """Whether a hit of `hits` holds a line of `P`'s text."""
    return any(PRICE in str(hit.get("content") or "") for hit in hits)


async def _deliberate(
    w: PerItemWorld, who: str, headers: dict[str, str], *, mcp: bool = False
) -> tuple[dict[str, bool], list[dict[str, Any] | None]]:
    """What `who`'s deliberate reads of `eng`, none sending `include_per_item`, serve of
    w's `pricing` (A), x's `kept-note` (B) and the copy `P`, sent with `headers` over HTTP
    or, with `mcp`, as `loom_op` tool calls, which serve no download; and each read's
    per-item entry."""

    async def ok(op: str, **body: Any) -> dict[str, Any]:
        return await _call(w, who, op, {"namespace": ENG, **body}, headers, mcp=mcp)

    def keys(answer: dict[str, Any]) -> set[str]:
        return {hit["memory_key"] for hit in answer.get("results", [])}

    uri = w.p.public_uri
    answers = [
        await _search(w, who, ROWS["pricing"], headers, mcp=mcp),
        await _search(w, who, NOTE, headers, mcp=mcp),
        await _got(w, who, "pricing", headers, mcp=mcp),
        await _got(w, who, "kept-note", headers, mcp=mcp),
        await ok("knowledge.get", source_uri=uri),
        await ok("knowledge.outline", source_uri=uri),
        await ok("knowledge.search", query=w.p.content, namespace_scope="this"),
        await ok("search.query", query=w.p.content, sections=["knowledge"]),
    ]
    searched_a, searched_b, got_a, got_b, fetched, outlined, found, searched = answers
    reads = {
        "memory.search A": "pricing" in keys(searched_a),
        "memory.search B": "kept-note" in keys(searched_b),
        "memory.get A": bool(got_a.get("found")),
        "memory.get B": bool(got_b.get("found")),
        "knowledge.get P": PRICE in str(fetched.get("content") or ""),
        "knowledge.outline P": bool(outlined.get("found")),
        "knowledge.search P": _quote_p(found.get("results", [])),
        "search.query P": _quote_p(searched.get("knowledge", {}).get("results", [])),
    }
    if not mcp:
        reads["download P"] = await _downloaded(w, who, headers)
    return reads, [_per_item(answer) for answer in answers]


async def test_a_deliberate_read_serves_per_item_content_by_its_check_at_any_limit(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `P`'s collection at `recall_per_item: off` and `bulk_per_item: off`. Fails when
    a deliberate read from this release's clients over HTTP, or as an MCP tool call from a
    client of any release, does not serve x the row w wrote, x's kept row or `P`, serves r
    any of them, or counts what it left out: no limit bounds a read the caller makes on
    purpose, and such a read counts nothing. Fails too when the previous release's SDK is
    not served `P` by a knowledge read, its search or its download, or x's kept row by
    either memory read, or is served w's row by either."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("kept-note", NOTE)
    set_limits(monkeypatch, recall="off", bulk="off")
    # Each client of this release the build map names, over HTTP, and MCP tool calls with
    # no build and with the previous release's.
    current = [
        *(({"X-Loom-SDK": release_build(client)}, False) for client in sorted(PER_ITEM_RELEASE)),
        ({}, True),
        ({"X-Loom-SDK": previous_build("loom-py")}, True),
    ]
    for headers, mcp in current:
        reads, entries = await _deliberate(w, "xw", headers, mcp=mcp)
        assert reads == dict.fromkeys(reads, True), (headers, mcp)
        assert entries == [None] * len(entries), (headers, mcp)
    for headers, mcp in (({"X-Loom-SDK": release_build("loom-py")}, False), ({}, True)):
        reads, entries = await _deliberate(w, "r", headers, mcp=mcp)
        assert reads == dict.fromkeys(reads, False), (headers, mcp)
        assert entries == [None] * len(entries), (headers, mcp)
    earlier, _ = await _deliberate(w, "xw", {"X-Loom-SDK": previous_build("loom-py")})
    unserved = ("memory.search A", "memory.get A")
    assert earlier == {read: read not in unserved for read in earlier}


async def test_an_agent_reads_a_copy_whole_at_any_limit_and_a_non_reader_finds_none(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    mint_test_token: Any,
) -> None:
    """With `P`'s collection at `recall_per_item: off` and `bulk_per_item: off`, x's agent
    token, which reads as x. Fails when its `loom_fetch` of `P` does not read the copy
    whole, or its `knowledge.outline` or download of `P` does not serve it, or when r's
    `loom_fetch` of `P` answers otherwise than r's fetch of an address that holds nothing,
    but for the address, or counts what it left out."""
    w = writes.w
    set_limits(monkeypatch, recall="off", bulk="off")
    w.tokens["x-agent"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1],
        roles=["viewer"],
        subject="sa:x-agent",
        creator="x",
        reads_as_creator=True,
    )

    async def fetch(who: str, uri: str) -> dict[str, Any]:
        arguments = {"namespace": ENG, "source_uri": uri}
        return await _tool(w, who, "loom_fetch", arguments, {}, toolset="context")

    fetched = await fetch("x-agent", w.p.public_uri)
    assert fetched.get("isError") is not True, fetched
    whole = fetched["structuredContent"]
    assert whole["found"] and whole["complete"] is True and PRICE in whole["content"], whole
    body = {"namespace": ENG, "source_uri": w.p.public_uri}
    assert (await w.ok("x-agent", "knowledge.outline", body))["found"]
    assert await _downloaded(w, "x-agent", {})

    refused, absent = [await fetch("r", uri) for uri in (w.p.public_uri, ABSENT)]
    assert absent.get("isError") is not True, absent
    missing = absent["structuredContent"]
    assert not missing.get("found") and _per_item(missing) is None, missing
    # The refused fetch answers as the miss in its text and its structured content alike.
    assert json.dumps(refused).replace(w.p.public_uri, ABSENT) == json.dumps(absent), refused


async def test_a_bulk_limit_at_people_refuses_a_bot_the_items_admit(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bot b reads `eng` and `r1`, and no list of `P` names it. The copy `O`, of `P`'s
    source, is open to anyone, and bot w writes `open-note` after its run read `O`, so b's
    per-item check admits that row and no other. Fails when b's `memory.list`,
    `memory.keys` and `memory.bulk_get` sent `true` do not each serve `open-note` while
    both limits are `any`, or serve w's rows of `P` or x's kept row; or when, with the bulk
    limit at `people`, which refuses a bot, any of them serves one of those rows or its
    answer does not name the bulk limit as what left out the one copy b may read."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("kept-note", NOTE)
    copy = await _mirrored_copy.document(
        w.org,
        w.p.mirror,
        f"gdrive:faq#{w.p.source}",
        "# FAQ\n\nThe office opens at eight.\n",
        title="FAQ",
        access_json=to_json(AccessList(anyone=True)),
        tags=("source-id:" + w.p.source,),
    )
    sent = await writes.bot_run("bot-open", ItemRef(w.p.mirror, str(copy["source_uri"])))
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "open-note", "value": NOTE}
    held = (await w.ok("wr", "memory.set", body, **sent))["withheld"]
    assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), held
    stored = {**KEYS, "open-note": "-"}
    rows = set(stored)

    async def bulk() -> tuple[list[set[str]], list[dict[str, Any] | None]]:
        """The rows of `rows` each of b's three bulk reads sent `true` serves, and each
        answer's entry. Each read reaches every user's rows: `memory.list` with every
        identity at `*`, `memory.bulk_get` in one call for the keys of each user they are
        stored under."""
        asked = {"namespace": ENG, "include_per_item": True}
        every = {**asked, "agent": "*", "user_id": "*", "session_id": "*"}
        listed = await w.ok("b", "memory.list", every)
        keyed = await w.ok("b", "memory.keys", asked)
        got: list[dict[str, Any]] = []
        for user in sorted(set(stored.values())):
            keys = [k for k, u in stored.items() if u == user]
            body = {**asked, "agent": AGENT, "user_id": user, "memory_keys": keys}
            got.append(await w.ok("b", "memory.bulk_get", body))
        found = [
            {e["memory_key"] for e in listed.get("entries", [])} & rows,
            {k["memory_key"] for k in keyed.get("keys", [])} & rows,
            {key for answer in got for key in answer.get("results", {})} & rows,
        ]
        return found, [_per_item(answer) for answer in (listed, keyed, *got)]

    set_limits(monkeypatch, recall="any", bulk="any")
    found, _ = await bulk()
    assert found == [{"open-note"}] * 3
    set_limits(monkeypatch, recall="any", bulk="people")
    found, entries = await bulk()
    assert found == [set()] * 3
    # Each counts `O`, the one copy b's check admits: the list, the keys and each user's
    # `memory.bulk_get`.
    clamped = {
        **_entry(True, "admitted", "admitted", 1),
        "setting": "bulk_per_item",
        "reason": "clamped",
    }
    assert entries == [clamped] * 4, entries


async def test_a_files_rows_drawn_from_a_copy_are_served_only_when_asked(
    writes: Writes,  # noqa: F811
) -> None:
    """x's kept row and w's decision, each written after its writer read `P`, name one
    file. Fails when x's `memory.for_file` of it with `include_documents` serves either
    unless it sends `include_per_item: true`, or does not serve both when it does; or when
    r, whom `P`'s list leaves out, is served either."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("kept-file", NOTE, files=[PATH])
    sent = await writes.bot_run("bot-decision", w.item_p)
    decision = {
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "quote-decision",
        "value": "Quotes keep the list price until the quarter ends.",
        "tags": ["decision"],
        "files": [PATH],
    }
    held = (await w.ok("wr", "memory.set", decision, **sent))["withheld"]
    assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), held
    rows = {"kept-file", "quote-decision"}

    async def read(who: str, **asked: Any) -> set[str]:
        """The rows of `rows` `who`'s `memory.for_file` of the file serves."""
        body = {"namespace": ENG, "path": PATH, "include_documents": True, **asked}
        answer = await w.ok(who, "memory.for_file", body)
        return {hit["memory_key"] for hit in answer.get("hits", [])} & rows

    assert await read("xw") == set()
    assert await read("xw", include_per_item=False) == set()
    assert await read("xw", include_per_item=True) == rows
    assert await read("r", include_per_item=True) == set()


# The decision bot w writes after its run read `P`, which a pack and a file's read serve.
DECISION = "Quotes keep the list price until the quarter ends."


async def _decided(writes: Writes, run: str) -> None:  # noqa: F811
    """Bot w's decision `quote-decision` in `eng`, written by its run `run`, which read `P`:
    labelled with `P`'s item set, as a decision drawn from `P` is."""
    w = writes.w
    sent = await writes.bot_run(run, w.item_p)
    body = {
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "quote-decision",
        "value": DECISION,
        "tags": ["decision"],
        "wait_for_verdict": True,
    }
    held = (await w.ok("wr", "memory.set", body, **sent))["withheld"]
    assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), held


async def _consented(w: PerItemWorld) -> str:
    """The token a consented bot holds for x: a bot registered with `delegation:
    consented`, and the token the exchange mints it under x's consent
    (`consent.token_claims`), which reads as x within x's grants, a writer of `eng`."""
    from server.auth import consent, machines
    from server.auth.jwt import mint_token

    name, now = f"desk{uuid4().hex[:6]}", int(time.time())
    bot = {
        "name": name,
        "org": w.org,
        "ns_roles": [(ENG, "writer"), (R1, "viewer")],
        "public_keys": "",
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1,
        "max_access_token_s": machines.TOKEN_TTL,
        "platform_admin": False,
        "delegation": "consented",
        "redirect_uris": ["https://helper.example.com/back"],
    }
    await machines.save(bot, by="it", active=True)  # type: ignore[arg-type]
    roles = {ENG: "writer", R1: "viewer"}
    claims = consent.token_claims(
        "x", machines.subject(name), uuid4().hex, roles, since=now, ttl=600
    )
    return mint_token(
        "x",
        w.org,
        list(roles),
        [],
        jti=f"jti-{name}",
        credential_kind="registered_bot",
        consent_exp=now + 3600,
        **claims,
    )


async def test_a_delegated_workflows_pack_serves_a_copy_and_its_decision_only_when_asked(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consented bot's token for x, an SDK workflow's, begins a run, packs `eng` with
    `include_knowledge` and writes into `eng` in that run. Fails when a pack that does not
    ask serves `P`, w's decision drawn from `P` or x's kept row, or when the run's write
    then declaring content from outside Loom is refused or not stored in `eng` itself:
    such a write is refused after a read of anything. Fails too when a pack sent
    `include_per_item: true` in a later run does not serve `P` and the decision, or when
    that run's write is not kept in x's own scope, carrying `P`."""
    w = writes.w
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)
    set_limits(monkeypatch, recall="any", bulk="any")
    await writes.read(w.item_p)
    await writes.ok("kept-note", NOTE)
    await _decided(writes, "bot-decision")
    w.tokens["bx"] = await _consented(w)
    sdk = {"X-Loom-SDK": release_build("loom-py")}

    async def run() -> dict[str, str]:
        body = {"namespace": ENG, "agent": AGENT, "goal": "Price the open quotes."}
        return {**sdk, "X-Loom-Run-Id": str((await w.ok("bx", "run.begin", body, **sdk))["run_id"])}

    async def rendered(sent: dict[str, str], query: str, **more: Any) -> str:
        body = {
            "namespace": ENG,
            "agent": AGENT,
            "query": query,
            "only_sections": ["memories", "knowledge"],
            "include_knowledge": True,
            **more,
        }
        return str((await w.ok("bx", "context.pack", body, **sent))["rendered"])

    async def wrote(sent: dict[str, str], key: str, **more: Any) -> dict[str, Any]:
        body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": NOTE, **more}
        return dict(await w.ok("bx", "memory.set", {**body, "wait_for_verdict": True}, **sent))

    unasked = await run()
    for query, text in ((w.p.content, PRICE), (DECISION, DECISION), (NOTE, NOTE)):
        assert text not in await rendered(unasked, query), query
    assert (await wrote(unasked, "after-unasked", labels=[])).get("withheld") is None
    (head,) = await writes.heads("after-unasked")
    assert (head["namespace"], head["user_id"]) == (ENG, "-"), head
    assert not kept_entries(head["entries"]) and not head["item_set_id"], head

    asked = await run()
    assert PRICE in await rendered(asked, w.p.content, include_per_item=True)
    assert DECISION in await rendered(asked, DECISION, include_per_item=True)
    held = (await wrote(asked, "after-asked"))["withheld"]
    assert (held["reason"], held["kept_in"]) == (
        "derived_from_mirror",
        {"namespace": ENG, "user_id": "x"},
    ), held
    (head,) = await writes.heads("after-asked")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x"), head
    assert kept_entries(head["entries"]), head
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}


# A file the repository below holds, the address of the copy in `P`'s mirror that covers it
# and a line of each covering document's text.
COVERED = "src/pricing/round.py"
COVERING_COPY = "gdrive:quote-rounding"
COPY_LINE = "Quotes round half up to the cent."
OWN_LINE = "Quotes round to the cent before tax."


def _covering(line: str) -> str:
    """A document whose one section covers `COVERED`."""
    return f"# Rounding\n\n<!-- loom:covers {COVERED} -->\n\n{line}\n"


@dataclass
class Indexed:
    """A repository registered in the per-item world's org, with `COVERED` indexed at its
    trunk code namespace `trunk`, whose id is `rid`."""

    trunk: str
    rid: str


@pytest_asyncio.fixture
async def indexed(
    writes: Writes,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mint_test_token: Any,
) -> AsyncIterator[Indexed]:
    """acme/quotes-<tag> registered in the world's org with `COVERED` indexed and document
    anchors on, as `test_memory_for_file_documents.py` sets one up; x reads its trunk with
    the token `xc`."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core import grant_cache
    from server.memory.app import for_file
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    w, tag = writes.w, uuid4().hex[:6]
    remote = f"https://github.com/acme/quotes-{tag}.git"
    git = Repo(tmp_path / "quotes")
    cfg = RepoConfig(
        org=w.org,
        namespace=f"code-quotes-{tag}",
        repo=f"acme/quotes-{tag}",
        git_dir=str(git.root / ".git"),
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    # The documents read is not cut by its wall-clock bound: the case asserts what it serves.
    monkeypatch.setattr(for_file, "_DOCUMENTS_SECONDS", 30.0)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", registry_snapshot)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    head = git.commit({COVERED: "def round_quote(price):\n    return round(price, 2)\n"})
    await index_commit(w.org, cfg.namespace, git, head, [COVERED])
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    row = {"org": w.org, "namespace": cfg.namespace, "subject": "x", "role": "viewer"}
    await grant_rows(w.store, [{**row, "version": 1, "revoked_at": None, **granted}])
    grant_cache.clear()
    w.tokens["xc"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1, cfg.namespace],
        roles=["viewer"],
        subject="x",
        is_service_account=False,
        session_id=f"s-{uuid4().hex[:8]}",
        first_party=True,
    )
    try:
        yield Indexed(cfg.namespace, repo_tag(remote).removeprefix("repo:"))
    finally:
        set_registry_repos([], frozenset())


async def _published(org: str, namespace: str, uri: str, text: str, *reads: str, tag: str) -> None:
    """`text` at `uri` in `namespace`, tagged with the repository `tag`, as `knowledge.upsert`
    writes it for an author who reads `reads` besides: its sections parsed and its anchors
    resolved on the repositories the author reads."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert
    from server.operations.base import Role

    before = current_auth()
    author = AuthInfo(
        subject="author@example.com",
        org=org,
        namespaces=(namespace, *reads),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    set_current_auth(author)
    try:
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=org, namespace=namespace, source_uri=uri, content=text, tags=[tag]
            )
        )
    finally:
        set_current_auth(before)


async def test_a_files_documents_hold_no_mirrored_passage_even_when_asked(
    writes: Writes,  # noqa: F811
    indexed: Indexed,
) -> None:
    """`eng`'s own document and a copy in `P`'s mirror, whose list names x, each cover
    `COVERED`, and the copy holds the anchors of `eng`'s document, so a covering read whose
    scope held the mirror would find it. Fails when x's `memory.for_file` of the file with
    `include_documents`, sent with `include_per_item: true` or without it, serves the copy's
    address or text, or does not serve `eng`'s own document: the documents part reads the
    trunk, the session's namespace and the ones the caller took up, never a mirror."""
    from server.knowledge.store import document_anchors

    w, tag = writes.w, f"repo:{indexed.rid}"
    own = f"doc://rounding-{indexed.rid}.md"
    await _published(w.org, ENG, own, _covering(OWN_LINE), indexed.trunk, tag=tag)
    copy = f"{COVERING_COPY}#{w.p.source}"
    await _mirrored_copy.document(
        w.org,
        w.p.mirror,
        copy,
        _covering(COPY_LINE),
        title="Quote rounding",
        access_json=to_json(AccessList(emails=("x@example.com", "l@example.com"))),
        tags=("source-id:" + w.p.source, tag),
    )
    anchors = await w.store.query_all(
        f"SELECT * FROM {document_anchors.TABLE} FINAL WHERE org = {{org:String}}"
        " AND code_namespace = {cns:String} AND namespace = {ns:String}"
        " AND source_uri = {uri:String} AND tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "cns": indexed.trunk, "ns": ENG, "uri": own},
    )
    assert anchors, "eng's document anchors nothing"
    await document_anchors.insert(
        [{**row, "namespace": w.p.mirror, "source_uri": copy} for row in anchors]
    )
    found = await document_anchors.covering_candidates(
        w.org,
        indexed.trunk,
        paths=[COVERED],
        points=[],
        files=[COVERED],
        scope=[w.p.mirror],
        limit=10,
    )
    assert {str(row["source_uri"]) for row in found} == {copy}, found

    for asked in ({}, {"include_per_item": True}):
        body = {"namespace": ENG, "path": COVERED, "include_documents": True, "tags": [tag]}
        answer = await w.ok("xc", "memory.for_file", {**body, **asked})
        assert own in [d["source_uri"] for d in answer.get("documents", [])], (asked, answer)
        shown = json.dumps(answer)
        assert COVERING_COPY not in shown and COPY_LINE not in shown, asked


# The row bot w writes for x, the user the memory provider reads as, after its run read `P`.
PROVIDED = "The quote desk answers every request within one working day."


async def test_the_memory_providers_recall_and_read_serve_a_row_drawn_from_a_copy(
    writes: Writes,  # noqa: F811
) -> None:
    """This release's memory provider, which names its build and sends no
    `include_per_item`, configured for x's user in `eng`: it reads the rows of that user
    alone, so bot w's run that read `P` writes `provider-note` for x, labelled with `P`'s
    item set. Fails when the provider's `loom_recall` (`memory.search`) or `loom_read`
    (`memory.get`) on x's token does not serve the row, when either serves it on r's
    token, whom `P`'s list leaves out, or when either counts what it left out: each is a
    deliberate read of a client of this release."""
    w = writes.w
    sent = await writes.bot_run("bot-provider", w.item_p)
    body = {
        "namespace": ENG,
        "agent": AGENT,
        "user_id": "x",
        "memory_key": "provider-note",
        "value": PROVIDED,
        "wait_for_verdict": True,
    }
    held = (await w.ok("wr", "memory.set", body, **sent))["withheld"]
    assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), held
    for who, served_to in (("x", True), ("r", False)):
        provider = MemoryProvider(
            w.http,
            {
                "HERMES_LOOM_BASE_URL": PROVIDER_URL,
                "HERMES_LOOM_API_KEY": w.tokens[who],
                "HERMES_LOOM_ORG": w.org,
                "HERMES_LOOM_NAMESPACE": ENG,
                "HERMES_LOOM_USER_ID": "x",
                "HERMES_LOOM_AGENT": AGENT,
            },
        )
        recalled = await provider.call("loom_recall", {"query": PROVIDED})
        read = await provider.call("loom_read", {"memory_key": "provider-note"})
        assert "error" not in recalled and "error" not in read, (who, recalled, read)
        keys = {hit["memory_key"] for hit in recalled["results"]}
        assert ("provider-note" in keys, read.get("found") is True) == (served_to,) * 2, (
            who,
            recalled,
            read,
        )
        assert _per_item(recalled) is None and _per_item(read) is None, who
