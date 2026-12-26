"""Every cut read reply names the call that reads the rest, against a running server:
following `cut.next` as given until a reply names none serves the uncut answer, each item
once and each character of a text once, and no page says its set changed, unless its op
answers each call anew (`CHANGES_BETWEEN_CALLS`).

This module is the one entry point for that rule. It walks every read op that continues
by replaying the call from a position (`reply_offset`) on a seeded namespace, under a
budget that cuts it, and reports the ops whose seeded answer is too small to cut. It
walks the ops whose continuation is their own as named cases: `search.query` by
relevance and by date, `knowledge.search` and `knowledge.get` (a read of today, and at a
past time by characters or by passages). Of the replays, `knowledge.outline` serves its
section's text and then its outline, `skill.get` its `SKILL.md` and then its files,
`memory.history` its versions, each also over MCP, and `knowledge.query` its rows with
each row's ids on the page that holds the row (`ReplyShape.paired`). A relevance search
continues from the hits its cut parked and runs no search (`memory.search`,
`conversation.search`), and a write between its pages is not served. So do the reads
that may ask a model: `decision.precedents`, `memory.demonstrate` and `procedure.match`
from the memories their cut parked, `code.bisect_candidates` from its candidates parked
by PR number, `code.search` from its ranked pool, by cursor, and a `code.context_pack` task
briefing from the search hits its cut parked. The reads that continue by a cursor of their
own walk the same way: `knowledge.catalog` its cards and their items, `knowledge.get` with
`links` the links of an item, and `live.query` the rows of a call through the live handle
its cut stored, which the last walks through the routers in this process, beside a source
registered on the test's ClickHouse, before the handle expires.

An agent's journey over a `context` connection closes the module: a search shaped to a
table, cut and continued from its parked hits, a document excluded between a cut and its
page, an expired page, a long document paged under the connection's ceiling, the catalogue
and an item's links continued by their cursors, and a hidden option served when sent.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core.read_envelope import (
    RESUME_ARGS,
    NextCall,
    Units,
    lists_at,
    serve_units,
    value_at,
)
from server.memory.app.search_pages import PAGE_EXPIRED_REASON
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.reply_shape import OFFSET, ReplyShape
from server.settings import settings
from server.transport.next_render import Listing, render_next
from server.transport.reply_budget import CLIP_MARKER, HTTP_MEASURE, resolved_shape, shape_of
from server.transport.reply_shaping import PROJECTION_ALWAYS
from tests.fixtures.catalog import catalog_deployment
from tests.integration import _in_process
from tests.integration._catalog import sets_pending
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._links import RELATION, insert_links
from tests.integration._live_targets import LiveTargets, host
from tests.integration._payloads import _Seed, _synth_payload
from tests.integration._resources import ch_target, past_rate_limit_sync, unique_org
from tests.integration._skills import Space, folder
from tests.integration.test_live_handles import _query, _reader, _source
from tests.integration.test_parked_pages import _parked_row

# The most pages a walk follows before the test gives up.
MAX_PAGES = 40
# How long an op's calls may take to answer alike: a write of the seed's lands in the
# background, after the call that made it answered.
SETTLE_S = 10.0
# How long a parked page may take to be readable: a cut parks it by an unwaited insert.
PAGE_WAIT_S = 30.0
# The listing a continuation is followed on over MCP: it routes every read through
# `loom_op`.
TOOLSET = "core"
# The words the relevance searches look for, and what pads each text past them.
QUERY = "harbor ledger"
FILLER = "lantern quartz meadow copper violet summit ember canyon willow "


def _compact(body: Any) -> int:
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False))


@dataclass
class Tenant:
    base: str
    org: str
    ns: str
    token: str

    def send(self, op: str, body: dict[str, Any], request_id: str = "") -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token}"}
        if request_id:
            headers["X-Request-Id"] = request_id
        payload = {"org": self.org, "namespace": self.ns, **body}
        return past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=60)
        )

    def post(self, op: str, request_id: str = "", **body: Any) -> dict[str, Any]:
        r = self.send(op, body, request_id)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def mcp(
        self,
        method: str,
        params: dict[str, Any],
        budget: int | None = None,
        toolset: str = TOOLSET,
    ) -> dict[str, Any]:
        """The result of `method` on a connection of `toolset`, with `budget` as its reply
        budget when given."""
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        query = {"toolset": toolset} | ({"reply_chars": str(budget)} if budget else {})
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{self.base}/mcp", params=query, json=body, headers=headers, timeout=60
            )
        )
        assert r.status_code == 200, r.text[:400]
        assert "error" not in r.json(), r.text[:400]
        return dict(r.json()["result"])


@pytest.fixture
def tenant(control_plane_url: str, mint_test_token: Callable[..., str]) -> Tenant:
    org, ns = unique_org("continued"), f"cont-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(
        org=org, namespaces=[ns], roles=["admin", "writer"], subject="reply-continuation"
    )
    return Tenant(control_plane_url, org, ns, token)


def _least(t: Tenant, op: str, body: dict[str, Any]) -> int:
    """The least budget the server serves `body` in, from its refusal of one character."""
    refused = t.send(op, {**body, "reply_chars": 1})
    assert refused.status_code == 422, refused.text[:400]
    detail = refused.json()["detail"]
    assert detail["reason"] == "reply_budget_too_small", detail
    return int(detail["min_reply_chars"])


def _budget(
    t: Tenant, op: str, body: dict[str, Any], full: dict[str, Any] | None = None
) -> tuple[dict[str, Any], int]:
    """The uncut answer to `body` (`full` when the test read it already), and a budget
    that cuts it into three pages or more: a third of its size, or the least budget the
    server serves one item in when that is more."""
    full = t.post(op, **body) if full is None else full
    assert not full.get("cut") and not full.get("truncated"), full.get("cut")
    return full, max(_least(t, op, body), _compact(full) // 3)


def _page_expired(out: dict[str, Any]) -> bool:
    return out.get("abstain_code") == "page_expired"


def _parked_page(t: Tenant, op: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The page `arguments` name, once it is readable: a parked list lands by an unwaited
    insert."""

    def readable() -> dict[str, Any] | None:
        page = t.post(op, **arguments)
        return None if _page_expired(page) else page

    return wait_until(readable, max_wait=PAGE_WAIT_S, description=f"{op} page")


def _walk(
    t: Tenant,
    op: str,
    body: dict[str, Any],
    budget: int,
    *,
    expired: Callable[[dict[str, Any]], bool] | None = None,
    between: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Every page of `body` under `budget`, following each `cut.next` as given until a
    page names none. Each page fits the budget and says no set changed, and every cut
    names its continuation. A page `expired` says is not readable yet is read again: a
    parked list lands by an unwaited insert. `between` runs once, after the first page."""
    pages: list[dict[str, Any]] = []
    arguments = {**body, "reply_chars": budget}

    def readable() -> dict[str, Any] | None:
        page = t.post(op, **arguments)
        return None if expired is not None and expired(page) else page

    for _ in range(MAX_PAGES):
        if pages and expired is not None:
            page = wait_until(readable, max_wait=PAGE_WAIT_S, description=f"{op} page")
        else:
            page = t.post(op, **arguments)
        assert _compact(page) <= budget, (op, _compact(page), budget)
        assert not page.get("set_changed"), (op, len(pages))
        pages.append(page)
        cut = page.get("cut")
        if not cut:
            return pages
        assert cut.get("next"), f"{op}: a cut that names no continuation: {cut}"
        assert cut["next"]["op"] == op, cut["next"]
        arguments = dict(cut["next"]["arguments"])
        if between is not None and len(pages) == 1:
            between()
    pytest.fail(f"{op}: {MAX_PAGES} pages and still cut")


def _joined(pages: list[dict[str, Any]], field: str) -> str:
    """The text at the dotted path `field` of each page, joined."""
    return "".join(str(value_at(page, field) or "") for page in pages)


def _items(pages: list[dict[str, Any]], field: str) -> list[Any]:
    return [item for page in pages for item in page.get(field) or []]


def _statements(ch_client: Any, op: str, request_id: str) -> list[tuple[str, list[str]]]:
    """The finished statements of one request, as (query tag, tables read)."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT log_comment, tables FROM system.query_log WHERE type = 'QueryFinish'"
        " AND startsWith(log_comment, {tag:String})",
        parameters={"tag": f"{op} {request_id}"},
    ).result_rows
    return [(str(comment), list(tables)) for comment, tables in rows]


def _outline_document(sections: int) -> str:
    """A guide of `sections` sections under one title: each section is a chunk, so an
    entry of the outline."""
    parts = ["# Guide\n\nHow the rota runs.\n"]
    for n in range(1, sections + 1):
        said = f"The crew of shift {n:02d} opens the north gate and logs the tide. " * 3
        parts.append(f"## Shift {n:02d}\n\n{said}\n")
    return "\n".join(parts)


def _ledger_documents(t: Tenant, n: int) -> list[str]:
    """`n` documents that a lexical search for QUERY ranks in the order written: each holds
    the query's words fewer times than the one before."""
    uris = []
    for i in range(n):
        uri = f"doc://ledgers/{i:02d}"
        content = f"Harbor ledger {i:02d}. " + "harbor ledger " * (n - i) + FILLER * 6
        t.post("knowledge.upsert", source_uri=uri, title=f"Ledger {i}", content=content)
        uris.append(uri)
    return uris


def _settled(
    t: Tenant, op: str, body: dict[str, Any], hits: Callable[[dict[str, Any]], list[Any]], n: int
) -> dict[str, Any]:
    """The answer to `body` once it holds `n` hits and two answers in a row serve the same
    hits in the same order: a write is searchable once its insert lands."""
    seen: list[list[Any]] = []

    def answer() -> dict[str, Any] | None:
        out = t.post(op, **body)
        seen.append(hits(out))
        agreed = len(seen) > 1 and seen[-2] == seen[-1]
        return out if agreed and len(seen[-1]) >= n else None

    return wait_until(answer, max_wait=30, description=f"{n} {op} hits")


def _keyed(list_field: str, key: str) -> Callable[[dict[str, Any]], list[Any]]:
    return lambda out: [hit[key] for hit in out.get(list_field) or []]


# ------------------------------------------------------------- every op continued by replay


@dataclass
class Walked:
    """What the walk of every replayed op found, by op: the ops it cut and followed to
    the end, and those it reports without gating."""

    cut: list[str] = field(default_factory=list)
    too_small: list[str] = field(default_factory=list)
    unanswered: dict[str, str] = field(default_factory=dict)
    changes_between_calls: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)


# The replayed ops whose two identical calls may answer different items, each with why:
# every page continued from one says its set changed, so the walk reports it and does not
# follow it. Any other op whose calls still answer different items once the seed's writes
# have landed fails the walk. A field each call counts anew (`ReplyShape.per_call`, such as
# a brief's `age_seconds`) is no difference: the digest leaves it out, and so does the walk.
CHANGES_BETWEEN_CALLS = {
    "ops.incidents": (
        "its incidents are the deployment's state when the call reads it: a provider's or a "
        "worker's failure, or a class's failed calls, come and go between calls"
    ),
}


def _replayed_ops() -> list[Operation]:
    """The read ops whose cut continues by replaying the call."""
    return [op for op in ALL_OPERATIONS if (s := shape_of(op)) is not None and s.resume == OFFSET]


def _cut_shape(op: Operation, full: dict[str, Any]) -> ReplyShape:
    """The shape the server cuts `op`'s answer `full` by, resolved on the uncut answer: the
    list or text a default shape cuts, and the field that leads."""
    shape = shape_of(op)
    assert shape is not None
    return resolved_shape(full, shape, HTTP_MEASURE)


def _units(answer: dict[str, Any], shape: ReplyShape) -> Units:
    """The units of `answer` cut by `shape`, a shape resolved on the uncut answer."""
    lead = shape.lead[0] if shape.lead else None
    return _digested(serve_units(answer, kind=shape.kind, paths=shape.paths, lead=lead), shape)


def _digested(units: Units, shape: ReplyShape) -> Units:
    """`units` as a replay's digest reads them: without the item fields each call counts
    anew (`ReplyShape.per_call`)."""
    if not shape.per_call:
        return units
    items = [
        {k: v for k, v in item.items() if k not in shape.per_call}
        if isinstance(item, dict)
        else item
        for item in units.items
    ]
    return dataclasses.replace(units, items=items)


def _clipped_field(item: Any) -> str | None:
    """The field a cut clipped in `item`: the text that ends in the clip marker."""
    if not isinstance(item, dict):
        return None
    return next(
        (k for k, v in item.items() if isinstance(v, str) and v.endswith(CLIP_MARKER)), None
    )


def _served(pages: list[dict[str, Any]], shape: ReplyShape) -> Units:
    """The units the pages served, joined: the text pages' characters in order, and the
    items in order with an item clipped across pages put back together."""
    whole = _units({}, shape)
    text = _joined(pages, whole.field) if whole.field is not None else ""
    items: list[Any] = []
    carry: tuple[dict[str, Any], str] | None = None
    for page in pages if shape.kind == "items" else []:
        held = [item for _, got in lists_at(page, shape.paths) for item in got]
        if carry is not None and held:
            clipped, key = carry
            held[0] = {**held[0], key: clipped[key].removesuffix(CLIP_MARKER) + held[0][key]}
            carry = None
        key = _clipped_field(held[-1]) if held else None
        if key is not None:
            carry = (held.pop(), key)
        items += held
    return _digested(Units(whole.field, text, items), shape)


def _unpaired(pages: list[dict[str, Any]], full: dict[str, Any], shape: ReplyShape) -> str | None:
    """How the pages part a list paired with one the shape cuts from that list's items
    (`ReplyShape.paired`): the first page whose entries are not those of the items it holds,
    in order; None when every page keeps each entry beside its item. An item clipped across
    pages holds its entry on each of them."""
    for path, paired_list in shape.paired:
        held = value_at(full, paired_list)
        at = 0
        for n, page in enumerate(pages if isinstance(held, list) else []):
            items = value_at(page, path) or []
            if value_at(page, paired_list) != held[at : at + len(items)]:
                return f"page {n} holds {paired_list} entries apart from the {path} it holds"
            at += len(items) - (1 if items and _clipped_field(items[-1]) else 0)
    return None


def _budget_that_cuts(least: int, size: int) -> int | None:
    """A budget that cuts an answer of `size` into a few pages: a third of it, or halfway
    from the least budget the server serves it in to its size when that least is more;
    None when the least serves it whole."""
    if least >= size:
        return None
    return size // 3 if least <= size // 3 else (least + size) // 2


def _follow(t: Tenant, op: str, body: dict[str, Any], budget: int) -> list[dict[str, Any]] | str:
    """Every page of `body` under `budget`, following each `cut.next` as given, or the
    first way a page breaks the continuation."""
    pages: list[dict[str, Any]] = []
    arguments = {**body, "reply_chars": budget}
    for _ in range(MAX_PAGES):
        r = t.send(op, arguments)
        if r.status_code != 200:
            return f"page {len(pages)} answered {r.status_code}: {r.text[:200]}"
        page = r.json()
        if _compact(page) > budget:
            return f"page {len(pages)} holds {_compact(page)} characters past {budget}"
        if page.get("set_changed"):
            return f"page {len(pages)} says its set changed"
        pages.append(page)
        cut = page.get("cut")
        if not cut:
            return pages if len(pages) > 1 else "the first page was not cut"
        nxt = cut.get("next")
        if not nxt:
            return f"page {len(pages) - 1} is cut with no continuation: {cut}"
        if nxt.get("op") != op:
            return f"page {len(pages) - 1} continues with another op: {nxt}"
        arguments = dict(nxt["arguments"])
    return f"{MAX_PAGES} pages and still cut"


def _agreed(
    t: Tenant, op: Operation, body: dict[str, Any]
) -> tuple[dict[str, Any], list[Units]] | str:
    """The last answer to `body` and the units of the last two, calling again until two
    calls in a row answer alike or `SETTLE_S` passes; how a call failed when one does."""
    answer: dict[str, Any] = {}
    units: list[Units] = []
    deadline = time.monotonic() + SETTLE_S
    while len(units) < 2 or (units[-1] != units[-2] and time.monotonic() < deadline):
        if len(units) >= 2:
            time.sleep(0.5)
        r = t.send(op.name, body)
        if r.status_code != 200:
            return f"{r.status_code} {r.text[:120]}"
        answer = r.json()
        units.append(_units(answer, _cut_shape(op, answer)))
    return answer, units[-2:]


def _same_items(one: Units, two: Units) -> bool:
    """Whether `one` and `two` hold the same text and the same items in any order."""

    def held(units: Units) -> list[str]:
        return sorted(json.dumps(i, sort_keys=True, default=str) for i in units.items)

    return one.text == two.text and held(one) == held(two)


def _walk_one(t: Tenant, op: Operation, seed: _Seed, walked: Walked) -> None:
    """Walk `op` on the seeded namespace, filing it in `walked`."""
    body = _synth_payload(op.input_model, seed=seed, namespace=t.ns)
    if body is None:
        walked.unanswered[op.name] = "the seed names no value of a required field"
        return
    agreed = _agreed(t, op, body)
    if isinstance(agreed, str):
        walked.unanswered[op.name] = agreed
        return
    full, (repeated, units) = agreed
    if full.get("cut") or full.get("truncated"):
        walked.unanswered[op.name] = "the uncut answer carries a cut of its own"
        return
    if units != repeated and _same_items(units, repeated):
        walked.failures[op.name] = "two calls answer the same items in another order"
        return
    refused = t.send(op.name, {**body, "reply_chars": 1})
    detail = refused.json().get("detail") if refused.status_code == 422 else None
    if not isinstance(detail, dict) or detail.get("reason") != "reply_budget_too_small":
        walked.unanswered[op.name] = f"one character answered {refused.status_code}"
        return
    budget = _budget_that_cuts(int(detail["min_reply_chars"]), _compact(full))
    if budget is None:
        walked.too_small.append(op.name)
        return
    if units != repeated:
        if op.name in CHANGES_BETWEEN_CALLS:
            walked.changes_between_calls.append(op.name)
        else:
            walked.failures[op.name] = (
                f"its calls still answer different items after {SETTLE_S:.0f} s, so every "
                "page continued from one says its set changed"
            )
        return
    shape = _cut_shape(op, full)
    pages = _follow(t, op.name, body, budget)
    if isinstance(pages, str):
        walked.failures[op.name] = pages
        return
    served = _served(pages, shape)
    if served != units:
        walked.failures[op.name] = (
            f"{len(pages)} pages served {len(served.text)} of {len(units.text)} characters "
            f"and {len(served.items)} of {len(units.items)} items, or not as the uncut answer"
        )
        return
    apart = _unpaired(pages, full, shape)
    if apart is not None:
        walked.failures[op.name] = apart
        return
    walked.cut.append(op.name)


@pytest.fixture
def seeded(tenant: Tenant) -> tuple[Tenant, _Seed]:
    """The tenant's namespace seeded for the walk, each reference named in a `_Seed`,
    from which each op's body is built: memories, one of them written ten times, a
    document of sections and a recorded conversation."""
    seed = _Seed(tenant.org, tenant.ns, tenant.ns)
    seed.value_text, seed.entity = "north gate rota", "Acme"
    keys = [f"rota-{n:02d}" for n in range(12)]
    for n in range(10):
        said = f"The north gate rota, version {n}: the crew of Acme opens it at {n + 5} am."
        tenant.post("memory.set", agent="a", memory_key=keys[0], value=said)
    for n, key in enumerate(keys):
        said = (
            f"The north gate rota names shift {n:02d}: crew {chr(65 + n)} logs the tide "
            f"at {n + 1} past the hour and hands the key to Acme's quay office {n * 7} times."
        )
        out = tenant.post("memory.set", agent="a", memory_key=key, value=said)
        seed.keys.append(key)
        seed.memory_ids.append(str(out.get("memory_id") or ""))
    seed.document_uri, seed.document_text = "doc://walk/guide", _outline_document(12)
    tenant.post(
        "knowledge.add", source_uri=seed.document_uri, title="Guide", content=seed.document_text
    )
    tenant.post("conversation.set_logging", enabled=True)
    seed.thread_id = "walk-thread"
    for i in range(6):
        tenant.post(
            "conversation.append",
            agent="a",
            thread_id=seed.thread_id,
            msg_id=uuid.uuid4().hex,
            role="user" if i % 2 == 0 else "assistant",
            content=f"About the north gate rota, turn {i}: shift {i} hands over at the quay.",
        )
    search = {"agent": "a", "query": seed.value_text, "search_mode": "lexical", "top_k": 20}
    _settled(tenant, "memory.search", search, _keyed("results", "memory_key"), len(keys))
    return tenant, seed


def test_every_read_op_continued_by_replay_serves_each_item_once(
    seeded: tuple[Tenant, _Seed],
) -> None:
    """Every read op whose cut continues by replaying the call is read uncut until two
    calls in a row answer alike, then under a budget that cuts it, following `cut.next`
    until a page names none. Fails when a cut names no continuation, a page says its set
    changed, the pages serve an item or a character twice or never, two calls answer the
    same items in another order (a tie the op's statement leaves open), or two calls still
    answer different items once the seed's writes have landed. An op whose seeded answer
    is too small to cut, that the seed cannot address, or that `CHANGES_BETWEEN_CALLS`
    lists is reported and not gated."""
    assert set(CHANGES_BETWEEN_CALLS) <= {op.name for op in _replayed_ops()}
    t, seed = seeded
    walked = Walked()
    for op in _replayed_ops():
        _walk_one(t, op, seed, walked)
    report = json.dumps(dataclasses.asdict(walked), indent=1, sort_keys=True)
    print(report)
    assert walked.cut, f"no op was cut: {report}"
    assert not walked.failures, report


# ------------------------------------------------------------------- the named cases


def test_a_cut_unified_search_by_relevance_serves_each_hit_once(tenant: Tenant) -> None:
    """`search.query` by relevance: fails when its cut names no page of the hits it left
    out, or when following its pages serves a memory or document hit twice or never."""
    for i in range(10):
        said = f"harbor ledger note {i}: " + "harbor ledger " * (10 - i) + FILLER
        tenant.post(
            "memory.set",
            agent="a",
            memory_key=f"note-{i:02d}",
            memory_type="preference",
            value=said,
        )
    _ledger_documents(tenant, 10)

    def hits(answer: dict[str, Any]) -> list[tuple[str, str]]:
        memory = [("memory", h["memory_key"]) for h in answer["memory"].get("results") or []]
        docs = (answer.get("knowledge") or {}).get("results") or []
        return memory + [("knowledge", h["source_uri"]) for h in docs]

    body = {"query": QUERY, "top_k": 20, "namespace_scope": "this"}
    full = _settled(tenant, "search.query", body, hits, 20)
    _, budget = _budget(tenant, "search.query", body, full)
    pages = _walk(tenant, "search.query", body, budget, expired=_page_expired)
    assert len(pages) >= 3, [len(hits(page)) for page in pages]
    served = [hit for page in pages for hit in hits(page)]
    assert served == hits(full) and len(set(served)) == len(served)


def test_a_unified_listing_by_date_pages_past_top_k_and_by_its_cut(tenant: Tenant) -> None:
    """`search.query` with no word in its query lists documents newest first: fails when
    following its knowledge section's `cut.next` past `top_k`, or, under a budget that
    cuts every page, the reply's `cut.next`, serves a document twice or never."""
    start = datetime(2024, 1, 1, 9, tzinfo=UTC)
    entries = [
        {
            "source_uri": f"doc://dated/{i:02d}",
            "title": f"Dated {i}",
            "content": f"Harbor ledger {i}. " + FILLER * 4,
            "source_modified_at": (start + timedelta(days=i)).isoformat(),
        }
        for i in range(35)
    ]
    answer = tenant.post("knowledge.bulk_add", entries=entries, replace=True)
    assert "ignored_args" not in answer, answer["ignored_args"]
    newest = [entry["source_uri"] for entry in reversed(entries)]
    body = {"query": "", "uri_prefix": ["doc://dated/"], "top_k": 10, "namespace_scope": "this"}

    def docs(out: dict[str, Any]) -> list[str]:
        return [hit["source_uri"] for hit in (out.get("knowledge") or {}).get("results") or []]

    first = _settled(tenant, "search.query", body, docs, 10)
    listed, page = docs(first), first
    for _ in range(MAX_PAGES):
        call = ((page.get("knowledge") or {}).get("cut") or {}).get("next")
        if not call:
            break
        assert call["op"] == "search.query", call
        page = _parked_page(tenant, "search.query", call["arguments"])
        listed += docs(page)
    assert listed == newest

    budget = max(_least(tenant, "search.query", body), _compact(first) // 2)
    pages = _walk(tenant, "search.query", body, budget, expired=_page_expired)
    assert len(pages) >= 3 and all(page.get("cut") for page in pages[:-1])
    assert [uri for page in pages for uri in docs(page)] == newest


def test_a_cut_document_search_serves_each_hit_once(tenant: Tenant) -> None:
    """`knowledge.search`: fails when its cut names no page of the hits it left out, or
    when following its pages serves a document twice or never."""
    uris = _ledger_documents(tenant, 20)
    body = {"query": QUERY, "search_mode": "lexical", "namespace_scope": "this", "top_k": 30}
    full = _settled(tenant, "knowledge.search", body, _keyed("results", "source_uri"), 20)
    assert _keyed("results", "source_uri")(full) == uris
    _, budget = _budget(tenant, "knowledge.search", body, full)
    pages = _walk(tenant, "knowledge.search", body, budget, expired=_page_expired)
    assert len(pages) >= 3
    assert [hit["source_uri"] for hit in _items(pages, "results")] == uris


def test_a_cut_document_read_of_today_serves_each_character_once(tenant: Tenant) -> None:
    """`knowledge.get`: fails when its pages, followed by `cut.next`, do not join to the
    document's text."""
    uri = "doc://gate-log/today"
    text = "".join(f"Line {n:05d} of the north gate log.\n" for n in range(1_100))
    tenant.post("knowledge.add", source_uri=uri, title="Gate log", content=text)
    full, budget = _budget(tenant, "knowledge.get", {"source_uri": uri})
    assert full["content"] == text
    pages = _walk(tenant, "knowledge.get", {"source_uri": uri}, budget)
    assert len(pages) >= 3
    assert _joined(pages, "content") == text


@pytest.mark.parametrize("section_path", [[], ["Guide"]], ids=["outline", "section"])
def test_a_cut_outline_serves_its_section_text_and_then_each_section_once(
    tenant: Tenant, section_path: list[str]
) -> None:
    """Fails when a `knowledge.outline` cut names no continuation, or when following it
    serves a character of the section's text or an entry of the outline twice or never:
    the text comes first, by characters, then the entries."""
    uri = "doc://guide"
    tenant.post("knowledge.add", source_uri=uri, title="Guide", content=_outline_document(60))
    body = {"source_uri": uri, "section_path": section_path}
    full, budget = _budget(tenant, "knowledge.outline", body)
    assert len(full["sections"]) == 61, len(full["sections"])
    pages = _walk(tenant, "knowledge.outline", body, budget)
    assert len(pages) >= 3, [len(p["sections"]) for p in pages]
    assert _joined(pages, "section_content") == (full["section_content"] or "")
    assert _items(pages, "sections") == full["sections"]
    resumed = pages[0]["cut"]["next"]["arguments"]
    assert set(RESUME_ARGS) - {"reply_item_offset"} <= set(resumed), resumed
    assert resumed["source_uri"] == uri and resumed["section_path"] == section_path


def _published_skill(control_plane_url: str) -> tuple[Tenant, str]:
    """A reader of a namespace holding a published skill: a long `SKILL.md` and three
    files of their own."""
    space = Space(control_plane_url, "continued-skill")
    name, reviewer = space.name(), space.person("reviewer@example.test")
    steps = "".join(f"{n}. Check the north gate log for shift {n:03d}.\n" for n in range(120))
    files = [
        *folder(name, body=steps),
        *(
            {"path": f"shift-{n}.md", "text": f"Shift {n} hands over at the gate. " * 30}
            for n in range(3)
        ),
    ]
    saved = space.save(space.token("sa:skill-author"), files, expected_revision=0)
    assert space.publish(reviewer, name, saved).status_code == 200
    reader = Tenant(control_plane_url, space.org, space.ns, space.token("sa:reader", "viewer"))
    return reader, name


def test_a_cut_skill_serves_its_text_and_then_each_file_once(control_plane_url: str) -> None:
    """Fails when a `skill.get` cut with `include_files` serves a character of its
    `SKILL.md` or a file twice or never."""
    reader, name = _published_skill(control_plane_url)
    body = {"name": name, "include_files": True}
    full, budget = _budget(reader, "skill.get", body)
    assert full["found"] is True and len(full["files"]) >= 3, full.get("files")
    pages = _walk(reader, "skill.get", body, budget)
    assert len(pages) >= 3
    assert _joined(pages, "content") == full["content"]
    assert _items(pages, "files") == full["files"]


def _versions(t: Tenant, n: int) -> str:
    """A memory written `n` times; its key."""
    key = f"rota-{uuid.uuid4().hex[:6]}"
    for v in range(n):
        said = f"The north gate opens at {v:02d} past six on the rota's version {v}. " * 3
        t.post("memory.set", agent="a", memory_key=key, value=said)
    return key


def test_a_cut_memory_history_serves_every_version_once(tenant: Tenant) -> None:
    """Fails when a `memory.history` cut names no continuation, or following it serves a
    version twice or never."""
    body = {"agent": "a", "memory_key": _versions(tenant, 40)}
    full, budget = _budget(tenant, "memory.history", body)
    assert len(full["rows"]) == 40, len(full["rows"])
    pages = _walk(tenant, "memory.history", body, budget)
    assert len(pages) >= 3
    assert [row["version"] for row in _items(pages, "rows")] == [
        row["version"] for row in full["rows"]
    ]
    assert _items(pages, "rows") == full["rows"]


def _shifts_csv(rows: int) -> bytes:
    """A table of `rows` shifts, one row each. Each note is long beside the answer's
    receipt, so a budget of a third of the answer holds several rows a page."""
    lines = ["shift,crew,note"]
    for n in range(rows):
        note = f"Shift {n:03d} logs the tide at the north gate and hands the key to the quay."
        lines.append(f"{n},crew {chr(65 + n % 26)},{note} {note}")
    return ("\n".join(lines) + "\n").encode()


def _published_dataset(t: Tenant, uri: str, data: bytes) -> dict[str, str]:
    """`data`, a CSV table, uploaded and ingested at `uri`, its job run in this process
    (the server under test runs no workers): its dataset as a plan names it. Skips without
    the store the server writes to, or an extractor that reads CSV."""
    from server.knowledge.app import ingest_run
    from server.knowledge.app.extractors import available_formats
    from server.knowledge.store import ingestions

    ch_target()
    if "csv" not in asyncio.run(available_formats()):
        pytest.skip("no configured document extractor declares csv")
    upload = {
        "org": t.org,
        "namespace": t.ns,
        "filename": uri.rsplit("/", 1)[-1],
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    up = past_rate_limit_sync(
        lambda: httpx.post(
            f"{t.base}/v1/knowledge.upload",
            params=upload,
            content=data,
            headers={"Authorization": f"Bearer {t.token}"},
            timeout=60,
        )
    )
    assert up.status_code == 201, up.text[:400]
    job = t.post("knowledge.ingest", upload_id=up.json()["upload_id"], source_uri=uri)

    async def ingest() -> None:
        row = await ingestions.get_ingestion(t.org, t.ns, job["ingestion_id"])
        assert row is not None and await ingest_run.take_and_run(row) is not None

    run(ingest)
    (dataset,) = t.post("knowledge.dataset_get", source_uri=uri)["datasets"]
    return {"source_uri": uri, "dataset_id": dataset["dataset_id"]}


def test_a_cut_dataset_query_keeps_each_row_id_beside_its_row(tenant: Tenant) -> None:
    """Fails when following a `knowledge.query` cut serves a row twice or never, or when a
    page holds the ids of rows other than those it holds (`ReplyShape.paired`)."""
    dataset = _published_dataset(tenant, "doc://shifts.csv", _shifts_csv(60))
    body = {
        "datasets": [dataset],
        "select": [{"column": "shift"}, {"column": "note"}],
        "order_by": [{"by": "shift"}],
    }
    full, budget = _budget(tenant, "knowledge.query", body)
    assert len(full["rows"]) == len(full["row_ids"]) == 60, len(full["rows"])
    pages = _walk(tenant, "knowledge.query", body, budget)
    assert len(pages) >= 3
    assert _items(pages, "rows") == full["rows"]
    assert _items(pages, "row_ids") == full["row_ids"]
    shape = _cut_shape(OPERATIONS_BY_NAME["knowledge.query"], full)
    assert _unpaired(pages, full, shape) is None


# ------------------------------------------------------- reads continued by their own cursor

# The cards of the catalogue a walk reads, each a chat source of three channels.
CATALOG_CARDS = 40
# The rows of the live call a walk reads, each with 500 characters of padding.
LIVE_ROWS = 500
# The links of the item a walk reads.
LINKS = 60


def _catalog_entries(answer: dict[str, Any]) -> list[tuple[str, ...]]:
    """A catalogue page's entries in the order it serves them: each card it serves (not a
    `continued` header), then each waiting item, each item, each line and each pushed set."""
    cards = [*answer.get("sources", []), *answer.get("repository_sets", [])]
    out: list[tuple[str, ...]] = [
        ("card", c["type"], c["name"]) for c in cards if not c.get("continued")
    ]
    out += [
        ("pending", c["name"], w["item_key"]) for c in cards for w in c.get("pending_notice", [])
    ]
    out += [("item", c["name"], i["key"]) for c in cards for i in c.get("items", [])]
    out += [("line", line) for line in answer.get("summary", [])]
    out += [("pushed", s["tag"]) for s in answer.get("pushed_sets", [])]
    return out


def _catalogued(t: Tenant, cards: int) -> dict[str, Any]:
    """The uncut catalogue of `t`'s namespace once it holds `cards` chat sources of three
    channels each, written to the server's stores in this process, and once its document
    sets are counted, so every later read lists the same sets."""
    ch_target()
    run(
        lambda: catalog_deployment(
            t.org,
            t.ns,
            sources=cards,
            described_items=cards,
            undescribed_items=2 * cards,
            pushed_sets=0,
            repository_sets=0,
            follow_channels=0,
            pending=(),
        )
    )

    def counted() -> dict[str, Any] | None:
        out = t.post("knowledge.catalog")
        return None if sets_pending(out) else out

    return wait_until(counted, max_wait=60, description="the catalogue's sets are counted")


def test_a_cut_catalog_serves_each_card_and_item_once(tenant: Tenant) -> None:
    """Fails when following a `knowledge.catalog` cut serves a card, an item or a line
    twice, never, or out of the uncut answer's order."""
    full = _catalogued(tenant, CATALOG_CARDS)
    entries = _catalog_entries(full)
    assert sum(e[0] == "card" for e in entries) >= CATALOG_CARDS, entries[:5]
    _, budget = _budget(tenant, "knowledge.catalog", {}, full)
    pages = _walk(tenant, "knowledge.catalog", {}, budget)
    assert len(pages) >= 3
    assert [e for page in pages for e in _catalog_entries(page)] == entries


def _edges(graph: dict[str, Any]) -> list[tuple[str, str]]:
    return [(e["from"], e["to"]) for e in graph["edges"]]


def _hub(t: Tenant, ch_client: Any, links: int) -> str:
    """The address of an item of `t`'s namespace that states it references each of
    `links` others, every one a document of the namespace."""
    hub = "kb://boards/release.md"
    leaves = [f"kb://tasks/{n:02d}.md" for n in range(links)]
    entries = [
        {"source_uri": u, "title": f"Item {u}", "content": "A note of the release."}
        for u in (hub, *leaves)
    ]
    t.post("knowledge.bulk_add", entries=entries)
    _stated(ch_client, t.org, t.ns, hub, leaves)
    return hub


def _stated(ch_client: Any, org: str, ns: str, owner: str, targets: list[str]) -> None:
    """`owner` in `ns` states that it references each of `targets`, each link stored
    strong, as the link writer stores it, in one insert."""
    from server.core.datetimes import naive_utc_now_ms
    from server.knowledge.domain.item_links import (
        STATED_ASSERTER,
        Authority,
        Basis,
        ItemRef,
        LinkAssertion,
        Writer,
    )
    from server.knowledge.store.item_links import link_row

    writer = Writer(actor="human:ana", source_class="derived", user_id="ana")
    at = naive_utc_now_ms() - timedelta(minutes=1)
    item = ItemRef(org, ns, owner, 1)
    rows = [
        link_row(
            item,
            LinkAssertion(RELATION, owner, target, Basis.STATED, Authority.STRONG, STATED_ASSERTER),
            writer,
            asserted_at=at,
            version=n + 1,
        )
        for n, target in enumerate(targets)
    ]
    insert_links(ch_client, rows)


@pytest.mark.usefixtures("ch_target_required")
def test_a_cut_links_read_serves_each_link_once(tenant: Tenant, ch_client: Any) -> None:
    """Fails when following the continuation a `knowledge.get` with `links` names in its
    cut graph serves a link twice or never, or a page outgrows its budget."""
    body = {"source_uri": _hub(tenant, ch_client, LINKS), "links": {}}
    full = tenant.post("knowledge.get", **body)
    assert not full["graph"].get("cut") and len(full["graph"]["edges"]) == LINKS
    budget = max(_least(tenant, "knowledge.get", body), _compact(full) // 4)
    graphs: list[dict[str, Any]] = []
    arguments: dict[str, Any] = {**body, "reply_chars": budget}
    for _ in range(MAX_PAGES):
        page = tenant.post("knowledge.get", **arguments)
        assert _compact(page) <= budget, (_compact(page), budget)
        assert not page.get("cut"), page["cut"]  # the item's text fits whole
        graphs.append(page["graph"])
        cut = page["graph"].get("cut")
        if not cut:
            break
        assert cut.get("next"), f"a cut graph that names no continuation: {cut}"
        assert cut["next"]["op"] == "knowledge.get" and cut["next"]["arguments"]["links"]["cursor"]
        arguments = dict(cut["next"]["arguments"])
    else:
        pytest.fail(f"{MAX_PAGES} pages and still cut")
    assert len(graphs) >= 3
    served = [edge for graph in graphs for edge in _edges(graph)]
    assert len(served) == len(set(served)) and sorted(served) == sorted(_edges(full["graph"]))


@pytest_asyncio.fixture
async def live_router(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server in this process, with the test ClickHouse's host listed for live
    sources, which a running server reads at startup."""
    async with _in_process.served(monkeypatch, live_hosts=host()) as client:
        yield client


@pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user")
async def test_a_cut_live_query_continues_through_its_handle(
    live_router: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """Fails when following the `next` a cut `live.query` call names with its live
    handle serves a row twice or never, a page outgrows its budget, or the walk outlives
    the handle."""
    targets = LiveTargets(ch_client)
    try:
        org, _ = await _source(live_router, mint_test_token, targets)
        reader = _reader(mint_test_token, org, "reader@example.com")
        call = {"op": "analytics/events/wide", "params": {"n": LIVE_ROWS}}
        whole = await _query(
            live_router, reader, {"org": org, "reply_chars": 1_000_000, "calls": [call]}
        )
        [w] = whole["calls"]
        assert w["status"] == "ok" and not w.get("cut") and w["row_count"] == LIVE_ROWS, w
        budget = _compact(whole) // 4
        first = await _query(
            live_router, reader, {"org": org, "reply_chars": budget, "calls": [call]}
        )
        [c] = first["calls"]
        handle, nxt = c["handle"], c["cut"]["next"]
        assert handle and nxt["arguments"]["handle"] == handle["id"], c["cut"]
        rows, pages = list(c["rows"]), 1
        while nxt is not None:
            assert nxt["op"] == "live.query" and pages < MAX_PAGES, nxt
            body = {"org": org, "reply_chars": budget, **nxt["arguments"]}
            [p] = (await _query(live_router, reader, body))["calls"]
            assert p["status"] == "ok", p
            rows += p["rows"]
            pages += 1
            nxt = (p.get("cut") or {}).get("next")
        assert pages >= 3
        assert rows == w["rows"]
        assert datetime.now(UTC) < datetime.fromisoformat(handle["expires_at"])
    finally:
        targets.drop()


def _quiet_instant() -> datetime:
    """An instant in a second no write of the test shares: a retirement is recorded to
    the second."""
    time.sleep(1.05 - time.time() % 1)
    at = datetime.now(UTC)
    time.sleep(1.05 - time.time() % 1)
    return at


@pytest.mark.parametrize("at", ["revision", "known_as_of"])
def test_a_past_time_read_of_the_text_pages_it_at_the_same_instant(tenant: Tenant, at: str) -> None:
    """Fails when `chars` at a past time is refused on a document held then as its text,
    when a page's `cut.next` reads another instant, or when the pages do not join to the
    span asked."""
    uri = "doc://gate-log"
    text = "".join(f"Line {n:05d} of the north gate log.\n" for n in range(1_100))
    tenant.post("knowledge.add", source_uri=uri, title="Gate log", content=text)
    when = {"revision": 1} if at == "revision" else {"known_as_of": _quiet_instant().isoformat()}
    body = {"source_uri": uri, "chars": {"start": 100, "end": 38_100}, **when}
    full, budget = _budget(tenant, "knowledge.get", body)
    assert full["as_recorded"] == "exact" and full["content"] == text[100:38_100]
    pages = _walk(tenant, "knowledge.get", body, budget)
    assert len(pages) >= 3
    assert _joined(pages, "content") == full["content"]
    for page in pages[:-1]:
        arguments = page["cut"]["next"]["arguments"]
        assert {k: arguments.get(k) for k in when} == when, arguments
        assert arguments["reply_unit"] == "chars", arguments


def test_a_past_time_read_held_as_passages_pages_each_passage_once(tenant: Tenant) -> None:
    """Fails when a read at a past time answered as the passages of an earlier ingestion
    serves a passage twice or never across its pages, or answers `lines` or `chars`."""
    uri = "doc://rota"
    first = _outline_document(30).replace("tide", "ebb")
    tenant.post("knowledge.add", source_uri=uri, title="Rota", content=first)
    _quiet_instant()
    tenant.post("knowledge.upsert", source_uri=uri, title="Rota", content=_outline_document(5))
    body = {"source_uri": uri, "revision": 1}
    full, budget = _budget(tenant, "knowledge.get", body)
    assert full["as_recorded"] == "identified" and len(full["passages"]) == 31
    pages = _walk(tenant, "knowledge.get", body, budget)
    assert len(pages) >= 3
    assert _items(pages, "passages") == full["passages"]
    assert {page["cut"]["next"]["arguments"]["reply_unit"] for page in pages[:-1]} == {"passages"}
    for ranged in ({"lines": {"start": 1, "end": 3}}, {"chars": {"start": 0, "end": 10}}):
        refused = tenant.send("knowledge.get", {**body, **ranged})
        assert refused.status_code == 422, refused.text[:400]
        assert refused.json()["detail"]["code"] == "PAST_TIME_UNSUPPORTED", refused.text[:400]


# --------------------------------------------------------- the relevance searches that park


def test_a_cut_memory_search_continues_from_its_parked_hits(tenant: Tenant, ch_client: Any) -> None:
    """Fails when a `memory.search` cut by its budget names no page of the hits it left
    out, when following its pages serves a hit twice or never, when a memory written
    between two pages is served, or when a page runs a search."""
    for n in range(20):
        said = f"budget ledger {n:02d}: " + "budget ledger " * (24 - n) + "copper violet " * 8
        tenant.post("memory.set", agent="a", memory_key=f"ledger-{n:02d}", value=said)
    body = {
        "agent": "a",
        "query": "budget ledger",
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 20,
    }
    full = _settled(tenant, "memory.search", body, _keyed("results", "memory_key"), 20)
    order = _keyed("results", "memory_key")(full)
    _, budget = _budget(tenant, "memory.search", body, full)
    late = "ledger-late"

    def write_between() -> None:
        said = "budget ledger late: " + "budget ledger " * 40
        tenant.post("memory.set", agent="a", memory_key=late, value=said)

    pages = _walk(
        tenant, "memory.search", body, budget, expired=_page_expired, between=write_between
    )
    assert len(pages) >= 3
    for page in pages[:-1]:
        assert page["cut"]["next"]["arguments"]["page"].startswith("page/")
        assert not set(RESUME_ARGS) & set(page["cut"]["next"]["arguments"])
    served = [hit["memory_key"] for hit in _items(pages, "results")]
    assert served == order and late not in served
    _page_searches_no_index(tenant, ch_client, "memory.search", body, pages[0])


def _page_searches_no_index(
    t: Tenant, ch_client: Any, op: str, body: dict[str, Any], first: dict[str, Any]
) -> None:
    """A search and the page the cut `first` names, again, each under a request id of its
    own: the search reads the memory index, and the page reads its parked list and no
    index."""
    searched, paged = (f"walk-{uuid.uuid4().hex[:12]}" for _ in range(2))
    t.post(op, request_id=searched, **body)
    t.post(op, request_id=paged, **first["cut"]["next"]["arguments"])
    ranked = [tables for _, tables in _statements(ch_client, op, searched)]
    assert any("loom.memory_embeddings" in tables for tables in ranked), ranked
    read = [tables for _, tables in _statements(ch_client, op, paged)]
    assert any("loom.context_blobs" in tables for tables in read), read
    assert not any("loom.memory_embeddings" in tables for tables in read), read


def test_a_cut_conversation_search_continues_from_its_parked_turns(
    tenant: Tenant, ch_client: Any
) -> None:
    """Fails when a `conversation.search` cut by its budget names no page of the turns it
    left out, when following its pages serves a turn twice or never, when a turn written
    between two pages is served, or when a page runs a search."""
    tenant.post("conversation.set_logging", enabled=True)
    # Two turns a session: a search serves at most two of one session.
    for s in range(8):
        for i in range(2):
            said = f"harbor ledger {s}-{i}: " + "harbor ledger " * (16 - 2 * s - i)
            tenant.post(
                "conversation.append",
                agent="a",
                thread_id=f"thr-{s}",
                msg_id=uuid.uuid4().hex,
                role="user",
                content=said + "lantern quartz meadow " * 6,
            )
    body = {
        "agent": "a",
        "query": QUERY,
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 20,
    }
    full = _settled(tenant, "conversation.search", body, _keyed("hits", "ref"), 16)
    order = _keyed("hits", "ref")(full)
    _, budget = _budget(tenant, "conversation.search", body, full)
    late = uuid.uuid4().hex

    def write_between() -> None:
        said = "harbor ledger late: " + "harbor ledger " * 30
        tenant.post(
            "conversation.append",
            agent="a",
            thread_id="thr-late",
            msg_id=late,
            role="user",
            content=said,
        )

    pages = _walk(
        tenant,
        "conversation.search",
        body,
        budget,
        expired=lambda out: out.get("empty_note") == PAGE_EXPIRED_REASON,
        between=write_between,
    )
    assert len(pages) >= 3
    for page in pages[:-1]:
        assert page["cut"]["next"]["arguments"]["page"].startswith("page/")
    served = _items(pages, "hits")
    assert [hit["ref"] for hit in served] == order
    assert late not in {hit["msg_id"] for hit in served}

    # A search and one of its pages again, each under a request id of its own: the search
    # reads the turns, and the page reads them only by key under its page tag.
    searched, paged = (f"walk-{uuid.uuid4().hex[:12]}" for _ in range(2))
    tenant.post("conversation.search", request_id=searched, **body)
    tenant.post("conversation.search", request_id=paged, **pages[0]["cut"]["next"]["arguments"])
    turns = {"loom.conversations", "loom.memory_evidence"}
    ranked = [tag for tag, tables in _statements(ch_client, "conversation.search", searched)]
    assert any("search.page" not in tag for tag in ranked), ranked
    read = [
        tag
        for tag, tables in _statements(ch_client, "conversation.search", paged)
        if turns & set(tables)
    ]
    assert read and all("search.page" in tag for tag in read), read


# ---------------------------------------------------- the reads that may ask a model and park


def _noted_expired(op: str) -> Callable[[dict[str, Any]], bool]:
    """Whether a page of `op` says in `degraded` that it is not readable (yet)."""
    note = f"{op}: page_expired"
    return lambda out: any(str(n).startswith(note) for n in out.get("degraded") or [])


def test_a_cut_decision_precedents_continues_from_its_parked_decisions(
    tenant: Tenant, ch_client: Any
) -> None:
    """Fails when a `decision.precedents` cut by its budget names no page of the decisions
    it left out, when following its pages serves a decision twice or never, or when a page
    runs a search."""
    for n in range(12):
        tenant.post(
            "decision.record",
            agent="a",
            category="deploy",
            scenario=f"harbor ledger {n:02d}: " + "harbor ledger " * (12 - n) + FILLER,
            reasoning=f"The ledger of shift {n:02d} closes before the tide turns. " * 3,
            outcome=f"Close ledger {n:02d} at noon.",
        )
    body = {"agent": "*", "query": QUERY, "category": "deploy", "top_k": 12}
    keys = _keyed("precedents", "memory_key")
    full = _settled(tenant, "decision.precedents", body, keys, 12)
    _, budget = _budget(tenant, "decision.precedents", body, full)
    pages = _walk(
        tenant, "decision.precedents", body, budget, expired=_noted_expired("decision.precedents")
    )
    assert len(pages) >= 3
    for page in pages[:-1]:
        assert page["cut"]["next"]["arguments"]["page"].startswith("page/")
    assert [row["memory_key"] for row in _items(pages, "precedents")] == keys(full)
    _page_searches_no_index(tenant, ch_client, "decision.precedents", body, pages[0])


def test_a_cut_demonstration_continues_from_its_parked_examples(
    tenant: Tenant, ch_client: Any
) -> None:
    """Fails when a `memory.demonstrate` cut by its budget names no page of the examples it
    left out, when following its pages serves an example twice or never, when a page votes
    again, or when a page runs a search."""
    for n in range(12):
        label = "label:bug" if n % 2 else "label:feature"
        said = f"harbor ledger {n:02d}: " + "harbor ledger " * (12 - n) + FILLER * 2
        tenant.post(
            "memory.set",
            agent="a",
            memory_key=f"example-{n:02d}",
            value=said,
            tags=["example", label],
        )
    body = {"agent": "a", "query": QUERY, "k": 12, "namespace_scope": "this"}
    keys = _keyed("demonstrations", "memory_key")
    full = _settled(tenant, "memory.demonstrate", body, keys, 12)
    _, budget = _budget(tenant, "memory.demonstrate", body, full)
    pages = _walk(
        tenant,
        "memory.demonstrate",
        body,
        budget,
        expired=lambda out: out.get("abstain_reason") == "page_expired",
    )
    assert len(pages) >= 3
    for page in pages[:-1]:
        assert page["cut"]["next"]["arguments"]["page"].startswith("page/")
        # The block shows every example of the answer: a cut leaves it out.
        assert not page.get("few_shot_block"), page["few_shot_block"][:200]
    assert [ex["memory_key"] for ex in _items(pages, "demonstrations")] == keys(full)
    # The vote counted every example in the first answer: a page names none.
    assert all(not page.get("votes") for page in pages[1:])
    _page_searches_no_index(tenant, ch_client, "memory.demonstrate", body, pages[0])


def test_a_cut_procedure_match_continues_from_its_parked_procedures(
    tenant: Tenant, ch_client: Any
) -> None:
    """Fails when a `procedure.match` cut by its budget names no page of the procedures it
    left out, when following its pages serves a procedure twice or never, or when a page
    runs a search."""
    for n in range(12):
        tenant.post(
            "procedure.add",
            agent="a",
            name=f"close_ledger_{n:02d}",
            situation=f"harbor ledger {n:02d}: " + "harbor ledger " * (12 - n) + FILLER,
            steps=[f"Count the ledger of shift {n:02d}", "Sign the tally", "File the tally"],
        )
    body = {"agent": "*", "situation": QUERY, "top_k": 12, "namespace_scope": "this"}
    keys = _keyed("matches", "memory_key")
    full = _settled(tenant, "procedure.match", body, keys, 12)
    _, budget = _budget(tenant, "procedure.match", body, full)
    pages = _walk(
        tenant, "procedure.match", body, budget, expired=_noted_expired("procedure.match")
    )
    assert len(pages) >= 3
    for page in pages[:-1]:
        assert page["cut"]["next"]["arguments"]["page"].startswith("page/")
    assert [match["memory_key"] for match in _items(pages, "matches")] == keys(full)
    _page_searches_no_index(tenant, ch_client, "procedure.match", body, pages[0])


def test_a_cut_bisect_continues_from_its_parked_candidates(tenant: Tenant) -> None:
    """Fails when a `code.bisect_candidates` cut by its budget names no page of the
    candidates it left out, when its continuation carries the bisect's arguments (a build
    that cannot read the page would run the bisect again), or when following its pages
    serves a candidate twice or never."""
    from server.code.store.index import CodeRepo
    from server.code.store.index.rows import pr_history_row

    # The namespace binds no tracker, so the bisect reads the repository's own PR ledger.
    path = f"src/ledger_{uuid.uuid4().hex[:6]}.py"
    history = [
        pr_history_row(
            org=tenant.org,
            namespace=tenant.ns,
            pr_number=100 + n,
            title=f"Close the harbor ledger of shift {n:02d}",
            body_excerpt="",
            author="ledger-bot",
            files=[path],
            merged_at=datetime(2026, 3, 2 + n, 10, tzinfo=UTC),
        )
        for n in range(12)
    ]
    run(lambda: CodeRepo().insert_rows("code_pr_history", history))
    body = {
        "paths": [path],
        "after": "2026-03-01T00:00:00Z",
        "before": "2026-04-01T00:00:00Z",
        "limit": 12,
        "marks": False,
    }
    numbers = _keyed("candidates", "pr_number")
    full = _settled(tenant, "code.bisect_candidates", body, numbers, 12)
    assert full["candidates_from"] == "code_history", full.get("causes")
    _, budget = _budget(tenant, "code.bisect_candidates", body, full)
    pages = _walk(
        tenant,
        "code.bisect_candidates",
        body,
        budget,
        expired=lambda out: "page_expired" in (out.get("causes") or []),
    )
    assert len(pages) >= 3
    for page in pages[:-1]:
        arguments = page["cut"]["next"]["arguments"]
        assert set(arguments) == {"org", "namespace", "page", "reply_chars"}, arguments
    assert [c["pr_number"] for c in _items(pages, "candidates")] == numbers(full)
    assert all(page["candidates_from"] == "code_history" for page in pages[1:])


def _ledger_module(n: int) -> bytes:
    """A module of `n` functions, each about the ledger of one shift."""
    functions = [
        f"def reconcile_ledger_{i:02d}(entries):\n"
        f'    """Reconcile the {"harbor ledger " * (n - i)}entries of shift {i:02d}."""\n'
        f"    total = sum(entry.amount for entry in entries)\n"
        f"    return total - {i}\n"
        for i in range(n)
    ]
    return "\n\n".join(functions).encode()


def test_a_cut_code_search_continues_in_its_ranked_pool(tenant: Tenant) -> None:
    """Fails when a `code.search` cut by its budget names no continuation, when following
    them serves a unit of the answer twice, out of order or never, or when a continuation
    searches again."""
    from server.code.app.index.ingest import ingest_file
    from server.code.store.index import CodeRepo
    from server.embedding.fake import FakeNGramEmbedder

    health = httpx.get(f"{tenant.base}/v1/health", timeout=10).json()
    embedder = FakeNGramEmbedder(dim=int(health["embedding_dim_configured"]))
    if embedder.model_name != health.get("embedding_model"):
        pytest.skip("the server embeds with a model the test cannot index code with")
    sha = hashlib.sha1(tenant.ns.encode()).hexdigest()

    async def index() -> None:
        code = CodeRepo()
        await ingest_file(
            code,
            tenant.org,
            tenant.ns,
            path="src/ledgers.py",
            source=_ledger_module(16),
            commit_sha=sha,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
        await code.set_state(tenant.org, tenant.ns, "git_head", sha)

    run(index)
    body = {"query": "reconcile the harbor ledger entries", "top_k": 12}
    units = _keyed("results", "unit_id")
    # A unit the search ranks below its floor is not served: the walk needs a few.
    full = _settled(tenant, "code.search", body, units, 6)
    assert not full.get("abstain") and not full["route"].startswith("symbol"), full["route"]
    _, budget = _budget(tenant, "code.search", body, full)
    pages = _walk(
        tenant,
        "code.search",
        body,
        budget,
        # A cut stores its pool by an unwaited insert; a page read before it lands searches
        # again and says so.
        expired=lambda out: str(out.get("route") or "").endswith("+page_fallback"),
    )
    assert len(pages) >= 3
    for page in pages[:-1]:
        assert page["cut"]["next"]["arguments"]["cursor"], page["cut"]["next"]
        # The cut's continuation stands for the answer's own cursor.
        assert not page.get("next_cursor") and not page.get("has_more"), page.get("next_cursor")
    for page in pages[1:]:
        assert page["route"].endswith("+page"), page["route"]
        assert page["retrieval_work"]["embedding_calls"] == 0, page["retrieval_work"]
    # A continuation serves its page from the pool position after the units kept, so the
    # walk may serve past the answer's last unit.
    served = [unit["unit_id"] for unit in _items(pages, "results")]
    assert served[: len(units(full))] == units(full), served


def test_a_cut_task_briefing_is_built_again_from_its_parked_hits(tenant: Tenant) -> None:
    """Fails when a `code.context_pack` task briefing cut by its budget names no
    continuation, when a continuation names no page of the search hits its cut parked, or
    when following them serves a character of the briefing twice or never."""
    from server.code.app.index.ingest import ingest_file
    from server.code.store.index import CodeRepo
    from server.embedding.fake import FakeNGramEmbedder

    health = httpx.get(f"{tenant.base}/v1/health", timeout=10).json()
    embedder = FakeNGramEmbedder(dim=int(health["embedding_dim_configured"]))
    if embedder.model_name != health.get("embedding_model"):
        pytest.skip("the server embeds with a model the test cannot index code with")
    sha = hashlib.sha1(tenant.ns.encode()).hexdigest()

    async def index() -> None:
        code = CodeRepo()
        for n in range(6):
            await ingest_file(
                code,
                tenant.org,
                tenant.ns,
                path=f"src/ledgers_{n}.py",
                source=_ledger_module(4),
                commit_sha=sha,
                embedding_model=embedder.model_name,
                embedder=embedder,
            )
        await code.set_state(tenant.org, tenant.ns, "git_head", sha)

    run(index)
    body = {"task": "reconcile the harbor ledger entries", "include_lessons": False}

    def briefing(out: dict[str, Any]) -> list[str]:
        return str(out["context"]).splitlines() if out["source"] == "task" else []

    full = _settled(tenant, "code.context_pack", body, briefing, 3)
    _, budget = _budget(tenant, "code.context_pack", body, full)

    def expired(out: dict[str, Any]) -> bool:
        # A cut parks the hits by an unwaited insert; a page read before it lands says so.
        notes = out.get("degraded") or []
        return any(str(note).startswith("code.context_pack: page_expired") for note in notes)

    pages = _walk(tenant, "code.context_pack", body, budget, expired=expired)
    assert len(pages) >= 3
    handles = {page["cut"]["next"]["arguments"]["page"] for page in pages[:-1]}
    assert len(handles) == 1 and all(handles), handles
    assert "".join(page["context"] for page in pages) == full["context"]
    assert all(page["source"] == "task" for page in pages)


# -------------------------------------------------------------------------------- over MCP


def _mcp_pages(t: Tenant, op: str, arguments: dict[str, Any]) -> tuple[dict, list[dict]]:
    """The uncut answer of `op` called as the listing calls it, and every page of it under
    a budget of a third of its size, each continuation called as given. Fails when the
    listing shows a continuation field, a continuation names a tool the listing does not
    carry, or a cut names none."""
    tools = t.mcp("tools/list", {})["tools"]
    for tool in tools:
        properties = (tool.get("inputSchema") or {}).get("properties") or {}
        assert not set(RESUME_ARGS) & set(properties), tool["name"]
    listing = Listing(transport="mcp", tools=frozenset(tool["name"] for tool in tools), writes=True)
    call = render_next(NextCall(op=op, arguments={**arguments, "namespace": t.ns}), listing)
    assert call is not None

    def called(call: dict[str, Any], budget: int | None) -> dict[str, Any]:
        params = {"name": call["tool"], "arguments": call["arguments"]}
        result = t.mcp("tools/call", params, budget)
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"])

    full = called(call, None)
    assert not full.get("cut"), full.get("cut")
    budget = _compact(full) // 3
    pages: list[dict[str, Any]] = []
    for _ in range(MAX_PAGES):
        assert call["tool"] in listing.tools, call
        page = called(call, budget)
        pages.append(page)
        cut = page.get("cut") or {}
        if not cut:
            return full, pages
        assert cut.get("next"), f"a cut that names no continuation: {cut}"
        call = cut["next"]
    pytest.fail(f"{op}: {MAX_PAGES} pages and still cut")


def test_over_mcp_a_cut_outline_names_a_listed_tool_that_reads_the_rest(tenant: Tenant) -> None:
    """Fails when an MCP reply cut to the connection's `?reply_chars=` names a tool the
    listing does not carry, shows a continuation field in the listing, or when its
    continuations, called as given, serve an entry of the outline twice or never."""
    uri = "doc://guide"
    tenant.post("knowledge.add", source_uri=uri, title="Guide", content=_outline_document(60))
    full, pages = _mcp_pages(tenant, "knowledge.outline", {"source_uri": uri})
    assert len(pages) >= 3
    assert _items(pages, "sections") == full["sections"]


def test_over_mcp_a_cut_skill_serves_its_text_and_then_each_file_once(
    control_plane_url: str,
) -> None:
    """Fails when the MCP pages of a `skill.get` with `include_files`, each continuation
    called as given, serve a character of its `SKILL.md` or a file twice or never."""
    reader, name = _published_skill(control_plane_url)
    full, pages = _mcp_pages(reader, "skill.get", {"name": name, "include_files": True})
    assert len(pages) >= 3
    assert _joined(pages, "content") == full["content"]
    assert _items(pages, "files") == full["files"]


def test_over_mcp_a_cut_memory_history_serves_every_version_once(tenant: Tenant) -> None:
    """Fails when the MCP pages of a `memory.history`, each continuation called as given,
    serve a version twice or never."""
    key = _versions(tenant, 40)
    full, pages = _mcp_pages(tenant, "memory.history", {"agent": "a", "memory_key": key})
    assert len(pages) >= 3
    assert _items(pages, "rows") == full["rows"]


# ------------------------------------------------------------------------ an agent's journey

# The listing the journey's agent reads through.
CONTEXT = "context"
# The budget the agent's searches are cut to, and its catalogue reads.
SEARCH_CHARS = 4000
CATALOG_CHARS = 12_000
# The tables a search ranks by, which a page of its parked hits never reads.
RANKED_TABLES = frozenset({"loom.chunk_vectors", "loom.chunk_terms"})
# A document longer than any one reply of the connection: line breaks of both kinds and
# text outside ASCII, which the measure escapes, and none of the words the agent searches.
HANDBOOK = "".join(
    f"Entry {n}: the café rota notes shift {n} at the north gate.\r\n" for n in range(1, 4_000)
)[:200_000]


def _sent(result: dict[str, Any]) -> int:
    """The characters a tool result sends in its text blocks."""
    return sum(len(block.get("text", "")) for block in result["content"])


def _tool(t: Tenant, tool: str, arguments: dict[str, Any], budget: int | None = None) -> Any:
    """The result of `tool` on `t`'s `context` connection, answered without an error, and
    within `budget` when given."""
    result = t.mcp("tools/call", {"name": tool, "arguments": arguments}, budget, CONTEXT)
    assert result.get("isError") is not True, str(result)[:500]
    if budget is not None:
        assert _sent(result) <= budget, (tool, _sent(result), budget)
    return result


def _hits(answer: dict[str, Any]) -> list[str]:
    """The addresses of a search answer's document hits, in its order."""
    return [hit["source_uri"] for hit in answer["knowledge"].get("results") or []]


def _search_page(t: Tenant, arguments: dict[str, Any]) -> dict[str, Any]:
    """The search page `arguments` name, once it is readable: a cut parks its hits by an
    unwaited insert, and a read ahead of its flush answers an expired page."""

    def readable() -> dict[str, Any] | None:
        result = t.mcp("tools/call", {"name": "loom_search", "arguments": arguments}, None, CONTEXT)
        return None if result.get("isError") else result

    page = wait_until(readable, max_wait=PAGE_WAIT_S, description="the search page")
    assert _sent(page) <= arguments["reply_chars"], (_sent(page), arguments["reply_chars"])
    return dict(page["structuredContent"])


def _cut_search(t: Tenant, search: dict[str, Any]) -> dict[str, Any]:
    """The answer of `search` cut by `reply_chars` (SEARCH_CHARS), within it."""
    result = _tool(t, "loom_search", {**search, "reply_chars": SEARCH_CHARS})
    assert _sent(result) <= SEARCH_CHARS, _sent(result)
    answer = dict(result["structuredContent"])
    assert answer["cut"]["reason"] == "reply_budget", answer["cut"]
    return answer


def _withheld(page: dict[str, Any]) -> int:
    return int((page["coverage"].get("withheld") or {}).get("changed_since_page", 0))


def _source_ledgers(base: str, worker: str, org: str, n: int) -> list[str]:
    """`n` documents the worker of `org`'s source `notes` stores, which a search for QUERY
    ranks in the order written: their addresses."""
    from tests.integration.test_source_worker_turn_ch import HOME, _claimed, _upload
    from tests.integration.test_source_worker_turn_ch import _post as post_sync

    turn = _claimed(base, worker, org)
    at = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    uris = []
    for i in range(n):
        text = f"# Ledger {i}\n\nHarbor ledger {i}. " + "harbor ledger " * (n - i) + FILLER * 6
        put = post_sync(
            base, worker, "knowledge.source.worker.put", {**at, **_upload(f"page-{i}", text)}
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        uris.append(put.json()["source_uri"])
    done = post_sync(
        base,
        worker,
        "knowledge.source.worker.commit",
        {**at, "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]
    return uris


def test_an_agent_bounds_a_result_and_continues_every_cut_reply(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    worker_source_org: Any,
) -> None:
    """A reader of a namespace whose source `notes` holds eight ledgers, on a `context`
    connection, in order:

    1. a search shaped to a table of three fields and 300-character snippets answers those
       fields alone;
    2. the search cut by `reply_chars` names a parked page, which serves exactly the hits it
       left out and runs no search;
    3. a document excluded from the source between a second cut and its page is withheld
       and counted, and the rest served;
    4. a page past its lifetime is an error that says to search again, and that search
       answers;
    5. a 200,000-character document pages under the connection's ceiling until complete;
    6. the catalogue, cut by the connection's budget, continues by its cursor through
       `loom_op` and serves each card and item once;
    7. an item's 60 links, cut by `limit`, continue by their cursor and serve each link
       once;
    8. `loom_op` help names `uri_prefix`, which the search tool does not list, and a search
       that sends it is served with the prefix applied.
    """
    from tests.integration.test_source_worker_turn_ch import HOME, HOST, _assigned

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "journey"
    )
    owner = Tenant(
        control_plane_url,
        org,
        HOME,
        mint_test_token(org=org, namespaces=[HOME], roles=["admin", "writer"], subject=HOST),
    )
    agent = Tenant(
        control_plane_url,
        org,
        HOME,
        mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="journey-agent"),
    )
    uris = _source_ledgers(control_plane_url, worker, org, 8)
    search = {"query": QUERY, "top_k": 20, "sections": ["knowledge"]}

    def found() -> dict[str, Any] | None:
        answer = _tool(agent, "loom_search", search)["structuredContent"]
        return answer if set(uris) <= set(_hits(answer)) else None

    ranked = _hits(wait_until(found, max_wait=30, description="the ledgers are searchable"))

    # 1. A table of the named fields, beside what addresses each hit.
    asked = ["title", "source_link", "created_at"]
    shaped = _tool(
        agent,
        "loom_search",
        {**search, "snippet_chars": 300, "fields": asked, "format": "table"},
    )["structuredContent"]["knowledge"]
    named = [*shaped["columns"], *shaped["constants"]]
    assert "results" not in shaped and len(shaped["rows"]) == len(ranked)
    assert "title" in named and "content" not in named, named
    assert {c.split(".")[0] for c in named} <= set(asked) | PROJECTION_ALWAYS["knowledge"], named
    assert all(len(v) <= 300 for row in shaped["rows"] for v in row if isinstance(v, str))

    # 2. The cut names a parked page; its pages serve exactly the hits it left out.
    cut = _cut_search(agent, search)
    kept = _hits(cut)
    assert 0 < len(kept) < len(ranked) and kept == ranked[: len(kept)]
    call = cut["cut"]["next"]
    assert call["tool"] == "loom_search" and call["arguments"]["page"].startswith("page/")
    first_page = dict(call["arguments"])
    served = list(kept)
    while call:
        assert call["tool"] == "loom_search", call
        page = _search_page(agent, call["arguments"])
        served += _hits(page)
        call = (page.get("cut") or {}).get("next")
    assert served == ranked
    # The first page again, under a request id of its own: it reads its parked list and
    # ranks nothing.
    request_id = f"journey-{uuid.uuid4().hex[:12]}"
    again = agent.post("search.query", request_id, **first_page)
    assert _hits(again) == ranked[len(kept) : len(kept) + len(_hits(again))]
    read = [tables for _, tables in _statements(ch_client, "search.query", request_id)]
    assert any("loom.context_blobs" in tables for tables in read), read
    assert not any(RANKED_TABLES & set(tables) for tables in read), read

    # 3. A document excluded between the second cut and its page is withheld and counted.
    second = _cut_search(agent, search)
    held = _hits(second)
    assert held == ranked[: len(held)]
    dropped = ranked[len(held) :]
    excluded = next(u for u in reversed(dropped) if u in uris)
    assert owner.post("knowledge.source.exclude", name="notes", add=[excluded])["retired"] == [
        excluded
    ]
    second_page = dict(second["cut"]["next"]["arguments"])
    rest: list[str] = []
    withheld, call = 0, second["cut"]["next"]
    while call:
        page = _search_page(agent, call["arguments"])
        rest += _hits(page)
        withheld += _withheld(page)
        call = (page.get("cut") or {}).get("next")
    assert rest == [u for u in dropped if u != excluded] and withheld == 1

    # 4. A page past its lifetime: its row at a later version with a past expiry.
    row = _parked_row(ch_client, org, HOME, second_page["page"])
    ch_client.insert(
        "loom.context_blobs",
        [[*{**row, "version": row["version"] + 1, "expires_at": row["created_at"]}.values()]],
        column_names=list(row),
    )
    expired = agent.mcp(
        "tools/call", {"name": "loom_search", "arguments": second_page}, None, CONTEXT
    )
    assert expired["isError"] is True
    assert expired["structuredContent"]["abstain_code"] == "page_expired"
    assert "Run the search again without page" in expired["content"][0]["text"]
    # The search it names, sent again without its page, answers.
    assert _hits(_tool(agent, "loom_search", search)["structuredContent"])

    # 5. A long document pages under the connection's ceiling until complete.
    handbook = "kb://handbook.md"
    owner.post("knowledge.add", source_uri=handbook, title="Handbook", content=HANDBOOK)
    stored = agent.post("knowledge.get", source_uri=handbook)
    assert stored["complete"] is True and len(stored["content"]) > settings.mcp_reply_max_chars
    fetched = [_tool(agent, "loom_fetch", {"source_uri": handbook, "namespace": HOME})]
    while (nxt := (fetched[-1]["structuredContent"].get("cut") or {}).get("next")) is not None:
        assert nxt["tool"] == "loom_fetch" and len(fetched) < MAX_PAGES, nxt
        fetched.append(_tool(agent, nxt["tool"], nxt["arguments"]))
    assert len(fetched) > 1 and fetched[-1]["structuredContent"]["complete"] is True
    assert all(_sent(page) <= settings.mcp_reply_max_chars for page in fetched)
    assert "".join(p["structuredContent"]["content"] for p in fetched) == stored["content"]

    # 6. The catalogue, cut and continued by its cursor, each card and item once.
    entries = _catalog_entries(_catalogued(agent, CATALOG_CARDS))
    tool, arguments = "loom_op", {"op": "knowledge.catalog", "arguments": {}}
    answers: list[dict[str, Any]] = []
    while True:
        assert len(answers) < MAX_PAGES, "the catalogue's pages never end"
        answers.append(_tool(agent, tool, arguments, CATALOG_CHARS)["structuredContent"])
        if not (nxt := answers[-1].get("next")):
            break
        assert nxt["tool"] == "loom_op" and nxt["arguments"]["op"] == "knowledge.catalog", nxt
        assert nxt["arguments"]["arguments"]["cursor"], nxt
        tool, arguments = nxt["tool"], nxt["arguments"]
    listed = [entry for answer in answers for entry in _catalog_entries(answer)]
    assert len(answers) >= 3
    assert len(listed) == len(set(listed)) and sorted(listed) == sorted(entries)

    # 7. An item's links, cut by `limit` and continued by their cursor, each link once.
    hub = _hub(owner, ch_client, LINKS)
    whole = agent.post("knowledge.get", source_uri=hub, links={})["graph"]
    assert len(whole["edges"]) == LINKS and not whole.get("cut")
    graphs: list[dict[str, Any]] = []
    arguments = {"source_uri": hub, "namespace": HOME, "links": {"limit": 25}}
    for _ in range(MAX_PAGES):
        graph = _tool(agent, "loom_fetch", arguments)["structuredContent"]["graph"]
        graphs.append(graph)
        if not (graph_cut := graph.get("cut")):
            break
        assert graph_cut["reason"] == "limit" and graph_cut["next"]["tool"] == "loom_fetch"
        assert graph_cut["next"]["arguments"]["links"]["cursor"], graph_cut
        arguments = graph_cut["next"]["arguments"]
    else:
        pytest.fail(f"the links: {MAX_PAGES} pages and still cut")
    linked = [edge for graph in graphs for edge in _edges(graph)]
    assert len(graphs) == 3
    assert len(linked) == len(set(linked)) and sorted(linked) == sorted(_edges(whole))

    # 8. A hidden option: named by help, not listed, served when sent.
    helped = _tool(agent, "loom_op", {"op": "help", "query": "search.query"})
    [help_row] = [r for r in helped["structuredContent"]["ops"] if r["op"] == "search.query"]
    assert "uri_prefix" in help_row["optional"], help_row
    tools = {t["name"]: t for t in agent.mcp("tools/list", {}, None, CONTEXT)["tools"]}
    assert "uri_prefix" not in tools["loom_search"]["inputSchema"]["properties"]
    prefixed = [f"kb://journey/harbor-{side}.md" for side in "ab"]
    for uri in prefixed:
        said = f"Harbor ledger {uri}. " + "harbor ledger " * 3 + FILLER
        owner.post("knowledge.add", source_uri=uri, title=uri, content=said)

    def narrowed() -> dict[str, Any] | None:
        answer = _tool(agent, "loom_search", {**search, "uri_prefix": ["kb://journey/"]})
        out = dict(answer["structuredContent"])
        return out if sorted(_hits(out)) == prefixed else None

    answer = wait_until(narrowed, max_wait=30, description="the prefixed documents are found")
    assert "ignored_args" not in answer
