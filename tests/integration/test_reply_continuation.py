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
briefing from the search hits its cut parked.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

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
from server.transport.next_render import Listing, render_next
from server.transport.reply_budget import CLIP_MARKER, HTTP_MEASURE, resolved_shape, shape_of
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._payloads import _Seed, _synth_payload
from tests.integration._resources import ch_target, past_rate_limit_sync, unique_org
from tests.integration._skills import Space, folder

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

    def mcp(self, method: str, params: dict[str, Any], budget: int | None = None) -> dict[str, Any]:
        """The result of `method` on a connection of `TOOLSET`, with `budget` as its reply
        budget when given."""
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        query = {"toolset": TOOLSET} | ({"reply_chars": str(budget)} if budget else {})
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
