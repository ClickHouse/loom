"""The fields every decision row carries on every read: where it came from (`origin`), its
outcome quote with the turn it was said in (`quote`), whether its document is gone while a
person keeps it (`source_gone`) and the words to check against the recording
(`check_flags`).

One read round per page, never per row: the edges of the extractor's rows, and for a
quote's link the facts of the documents they cite, side by side. A document in another
namespace than the decision's serves its facts and links only to a caller who may read
that namespace. Nothing here raises: a read that fails leaves its fields at their
defaults and names itself in `degraded` (`decision_trust: …`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from pydantic import BaseModel

from server.auth.authz import row_reach
from server.knowledge.app import discussion_reads
from server.knowledge.app.discussion_reads import ItemFacts
from server.memory.api.models_trust import CheckFlagOut, DecisionTrustOut, QuoteOut
from server.memory.domain.lineage import (
    EXTRACTOR_AGENT,
    REMOVAL_CAUSES,
    LineageEdge,
    MemoryKey,
    Quote,
    parse_citation,
    pick_cited,
)
from server.memory.domain.quote_turns import (
    precision_of,
    quote_link,
    quote_offset_text,
    section_window_text,
)
from server.memory.store import MemoryRow, decision_sources
from server.memory.store.reads import guidance_heads
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.base import Role

# The wire fields `trust_fields` computes; `want` names those a read serves.
TRUST_WIRE: Final = frozenset({"origin", "check_flags", "quote", "source_gone"})
# Which of a row's own edges speaks for it: live, else kept, else refused, else the first.
_EDGE_RANK: Final = {"live": 0, "kept": 1, "refused": 2}

Row = MemoryRow | Mapping[str, Any]
DocAddress = tuple[str, str]  # (doc_namespace, source_uri)


@dataclass(slots=True)
class TrustFields:
    origin: str  # meeting | chat | document | recorded
    check_flags: list[CheckFlagOut] = field(default_factory=list)
    quote: QuoteOut | None = None  # the outcome quote (the edge's first) with its turn
    source_gone: bool = False  # an edge kept with a removal cause: its document is gone


def wanted_trust_fields(fields: Iterable[str] | None) -> frozenset[str] | None:
    """The trust fields a `fields` whitelist serves; None (all) without one."""
    return TRUST_WIRE & frozenset(fields) if fields else None


def declared_trust_fields(*models: type[BaseModel]) -> frozenset[str]:
    """The trust fields the model classes declare: all a read serving them computes."""
    return TRUST_WIRE.intersection(name for m in models for name in m.model_fields)


def apply_trust(model: BaseModel, t: TrustFields | DecisionTrustOut | None) -> None:
    """Set each trust field `model` declares from `t`, a row's computed fields or a decision
    row that carries them; nothing when `t` is None."""
    if t is None:
        return
    for name in declared_trust_fields(type(model)):
        setattr(model, name, getattr(t, name))


def quote_out(
    origin: str, section: str, q: Quote, f: ItemFacts | None, *, doc_readable: bool = True
) -> QuoteOut:
    """The served form of a stored quote. `f`, the cited document's facts, gives the link
    and the recording file count; a document the caller may not read (`doc_readable`
    False) serves the decision's own copy of the words alone, no link."""
    facts = f if doc_readable else None
    files = facts.recording_files if facts else 0
    precision = precision_of(origin, q)
    meeting = origin == "meeting"
    permalink = q.permalink if doc_readable else ""
    link, link_kind = quote_link(
        origin,
        permalink=permalink,
        recording_link=facts.recording_link if facts else "",
        source_link=facts.source_link if facts else "",
    )
    # A section heading over a later recording file reads on the first file's timeline,
    # so a window is served only when the facts name one file.
    one_file = facts is not None and facts.recording_files <= 1
    return QuoteOut(
        text=q.text,
        turn_id=q.turn_id,
        speaker=q.speaker,
        offset_start_ms=q.offset_start_ms,
        offset_end_ms=q.offset_end_ms,
        said_at=q.said_at,
        permalink=permalink,
        recording_file=q.recording_file,
        recording_files=files,
        offset_text=(
            quote_offset_text(q.offset_start_ms, precision, file=q.recording_file, files=files)
            if meeting
            else ""
        ),
        link=link,
        link_kind=link_kind,
        time_precision=precision,
        section_window=(
            section_window_text(section) if meeting and q.turn_id is None and one_file else ""
        ),
    )


def _field(row: Row, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def _key(row: Row) -> MemoryKey:
    agent, user_id, session_id = (str(_field(row, n)) for n in ("agent", "user_id", "session_id"))
    return (
        str(_field(row, "namespace")),
        agent,
        user_id,
        session_id,
        str(_field(row, "memory_key")),
    )


def _mined_key(key: MemoryKey) -> bool:
    """Whether `key` is under the extractor's identity."""
    return key[1:4] == (EXTRACTOR_AGENT, "-", "-")


def _mined(row: Row) -> bool:
    return _mined_key(_key(row))


def _speaking_edge(edges: Iterable[LineageEdge]) -> LineageEdge | None:
    """The edge among `edges` that speaks for its row (`_EDGE_RANK`); None without one."""
    return min(edges, key=lambda e: _EDGE_RANK.get(e.state, len(_EDGE_RANK)), default=None)


def _own_edge(memory_id: str, edges: Sequence[LineageEdge]) -> LineageEdge | None:
    """The row's own edge (`memory_id` its own) that speaks for it; None without one."""
    return _speaking_edge(e for e in edges if e.memory_id == memory_id)


async def _bounded[T](read: Awaitable[T], timeout_s: float | None) -> T:
    return await (read if timeout_s is None else asyncio.wait_for(read, timeout_s))


async def _reads(org: str, ns: str) -> bool:
    reach = await row_reach(org, ns, Role.VIEWER)
    if reach is None:
        degradations.partial("identity", "decision_source_unverified")
    return bool(reach)


async def _document(
    org: str, ns: str, uris: set[str], *, own: bool, with_facts: bool
) -> tuple[bool, dict[str, ItemFacts]]:
    """Whether the caller may read the cited document namespace, and with `with_facts`
    the facts of its cited documents when it may. The facts add to an answer the caller
    gets either way, so a grant that cannot be read answers no and is named in `degraded`
    (`identity: decision_source_unverified`), since the answer may then be short."""
    readable = own or await _reads(org, ns)
    if not (with_facts and readable):
        return readable, {}
    try:
        return readable, await discussion_reads.item_facts(org, ns, sorted(uris))
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "item_facts_unread", e)
        return readable, {}


async def _documents(
    org: str, cited: Mapping[str, set[str]], page: set[str], *, with_facts: bool
) -> tuple[set[str], dict[DocAddress, ItemFacts]]:
    """The readable cited namespaces and the facts read, keyed by document address. A
    namespace of a row on the page is readable: the read served the caller that row."""
    found = await asyncio.gather(
        *(
            _document(org, ns, uris, own=ns in page, with_facts=with_facts)
            for ns, uris in cited.items()
        )
    )
    readable = {ns for ns, (ok, _f) in zip(cited, found, strict=True) if ok}
    facts = {
        (ns, uri): f for ns, (_ok, fs) in zip(cited, found, strict=True) for uri, f in fs.items()
    }
    return readable, facts


async def _fallback_origins(
    org: str, cites: Mapping[str, tuple[str, list[str]] | None]
) -> dict[str, str]:
    """memory_id -> origin of each extractor row with no edge, from the head of the
    document its citation names (the read the edge backfill makes); `document` when the
    citation names none."""
    by_ns: dict[str, set[str]] = {}
    for cite in cites.values():
        if cite is not None:
            by_ns.setdefault(cite[0], set()).update(cite[1])
    namespaces = sorted(by_ns)
    try:
        answers = await asyncio.gather(
            *(discussion_reads.document_origins(org, ns, sorted(by_ns[ns])) for ns in namespaces)
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "origins_unread", e)
        answers = [{} for _ in namespaces]
    heads = dict(zip(namespaces, answers, strict=True))
    out: dict[str, str] = {}
    for mid, cite in cites.items():
        known = heads.get(cite[0], {}) if cite else {}
        head = known.get(pick_cited(cite[1], known.keys())) if cite else None
        out[mid] = head[0] if head else "document"
    return out


async def trust_fields(
    org: str,
    rows: Sequence[Row],
    *,
    with_links: bool = False,
    want: frozenset[str] | None = None,
    timeout_s: float | None = None,
) -> dict[str, TrustFields]:
    """memory_id -> the trust fields of each decision among `rows` (MemoryRows, or head
    dicts with the identity tuple, `memory_id`, `memory_type` and `source_resource_id`);
    other rows are absent. `want` names the wire fields served (None: all), and a read no
    wanted field needs is skipped; `with_links` also reads the cited documents' facts for a
    meeting quote's link and recording file count. `timeout_s` bounds the read round: past
    it a read counts as failed, and an extractor row with no edge read is left out, since
    the fallback read is not made. Never raises."""
    decisions = [r for r in rows if _field(r, "memory_type") == "decision"]
    wanted = TRUST_WIRE if want is None else TRUST_WIRE & want
    if not decisions or not wanted:
        return {}
    mined = {str(_field(r, "memory_id")): r for r in decisions if _mined(r)}
    cites = {
        mid: parse_citation(str(_field(r, "source_resource_id") or "")) for mid, r in mined.items()
    }
    page = {str(_field(r, "namespace")) for r in decisions}
    # A page of recorded decisions alone reads nothing.
    edges, (readable, facts) = (
        await _read_round(
            org, mined, cites if "quote" in wanted else {}, page, with_links, timeout_s
        )
        if mined
        else ({}, (set(), {}))
    )
    own = {mid: _own_edge(mid, edges.get(_key(r), [])) for mid, r in mined.items()}
    # A row whose citation was not read is left out rather than read as a document.
    edgeless = {
        mid: cites[mid]
        for mid, e in own.items()
        if e is None and _field(mined[mid], "source_resource_id") is not None
    }
    fallback = await _fallback_origins(org, edgeless) if edgeless and timeout_s is None else {}
    out: dict[str, TrustFields] = {}
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        edge = own.get(mid)
        if mid not in mined:
            out[mid] = TrustFields(origin="recorded")
        elif edge is not None:
            out[mid] = _edge_fields(edge, facts, readable | page)
        elif mid in fallback:
            out[mid] = TrustFields(origin=fallback[mid])
    return out


async def _read_round(
    org: str,
    mined: Mapping[str, Row],
    cites: Mapping[str, tuple[str, list[str]] | None],
    page: set[str],
    with_links: bool,
    timeout_s: float | None,
) -> tuple[dict[MemoryKey, list[LineageEdge]], tuple[set[str], dict[DocAddress, ItemFacts]]]:
    """The edges of the extractor's rows and, for their quotes, the readable cited
    namespaces with the documents' facts, read side by side; a failed read answers empty."""
    cited: dict[str, set[str]] = {}
    for cite in cites.values():
        if cite is not None:
            cited.setdefault(cite[0], set()).update(cite[1])
    keys = [_key(r) for r in mined.values()]
    edges, docs = await asyncio.gather(
        _bounded(decision_sources.edges_of_decisions(org, keys), timeout_s),
        _bounded(_documents(org, cited, page, with_facts=with_links), timeout_s),
        return_exceptions=True,
    )
    if isinstance(edges, BaseException):
        degradations.partial("decision_trust", "edges_unread", edges)
        edges = {}
    if isinstance(docs, BaseException):
        # Unread is unreadable: a foreign document's facts and links are withheld.
        degradations.partial("decision_trust", "item_facts_unread", docs)
        docs = (set(), {})
    return edges, docs


def _edge_fields(
    edge: LineageEdge, facts: Mapping[DocAddress, ItemFacts], readable: set[str]
) -> TrustFields:
    """The trust fields an extractor row's own edge gives."""
    quote = (
        quote_out(
            edge.origin,
            edge.section,
            edge.quotes[0],
            facts.get(edge.address),
            doc_readable=edge.doc_namespace in readable,
        )
        if edge.quotes
        else None
    )
    gone = edge.state == "kept" and edge.cause in REMOVAL_CAUSES
    return TrustFields(origin=edge.origin, quote=quote, source_gone=gone)


async def apply_page_trust(
    org: str,
    pairs: Sequence[tuple[BaseModel, Row]],
    *,
    want: frozenset[str] | None = None,
    timeout_s: float | None = None,
) -> None:
    """Set the trust fields of each served model from its row, one `trust_fields` call
    for the page computing only the fields the models declare (and `want` names): a page
    that serves no quote reads no cited document."""
    declared = declared_trust_fields(*{type(m) for m, _r in pairs})
    want = declared if want is None else declared & want
    trust = await trust_fields(org, [r for _m, r in pairs], want=want, timeout_s=timeout_s)
    for model, row in pairs:
        apply_trust(model, trust.get(str(_field(row, "memory_id"))))


async def apply_head_trust(org: str, pairs: Sequence[tuple[BaseModel, Mapping[str, Any]]]) -> None:
    """Set the trust fields of each served decision whose row names its identity and key
    but not its head (memory.related, memory.timeline): one head read of the decision
    rows for their memory ids and citations, then one `trust_fields` call. Only the
    extractor's rows are read: a recorded decision needs nothing of its head. An
    extractor's row whose head was not read is left without them."""
    decisions = [(m, r) for m, r in pairs if r.get("memory_type") == "decision"]
    if not decisions:
        return
    keys = [(org, *_key(r)) for _m, r in decisions]
    mined = [k for k, (_m, r) in zip(keys, decisions, strict=True) if _mined(r)]
    try:
        heads = await guidance_heads(mined) if mined else {}
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "heads_unread", e)
        heads = {}
    rows: list[tuple[BaseModel, Row]] = []
    for n, ((model, r), k) in enumerate(zip(decisions, keys, strict=True)):
        head = heads.get(k, {})
        mid = str(head.get("memory_id") or f"row:{n}")
        rows.append(
            (model, {**r, "memory_id": mid, "source_resource_id": head.get("source_resource_id")})
        )
    await apply_page_trust(org, rows)


async def unread_row_origins(org: str, keys: Iterable[MemoryKey]) -> dict[MemoryKey, TrustFields]:
    """The trust fields of each extractor key among `keys` whose row was not read (a
    decision record whose writer's row is gone): the origin its speaking edge names, else
    `document`, so a mined decision never reads `recorded`. Other keys are absent. Never
    raises."""
    mined = [k for k in keys if _mined_key(k)]
    if not mined:
        return {}
    try:
        edges = await decision_sources.edges_of_decisions(org, mined)
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "edges_unread", e)
        edges = {}
    out: dict[MemoryKey, TrustFields] = {}
    for k in mined:
        edge = _speaking_edge(edges.get(k, ()))
        out[k] = TrustFields(origin=edge.origin if edge else "document")
    return out


def _reads_trust(row: MemoryRow, want: frozenset[str] | None) -> bool:
    """Whether `row_trust` reads for `row`: a mined decision whose read wants a trust field.
    A recorded decision's fields need no read."""
    return row.memory_type == "decision" and want != frozenset() and _mined(row)


def row_trust(
    org: str, row: MemoryRow, want: frozenset[str] | None = None
) -> Coroutine[Any, Any, TrustFields | None]:
    """The read of the trust fields of a row read alone (memory.get, memory.get_by_id),
    with the cited document's facts: None for a row that is no decision or a read that
    wants none of them. The request is priced as its decision shape when the call is made,
    not when the read runs: a shape noted inside a task `asyncio.gather` makes is lost to
    the request, so this is no coroutine function."""
    if _reads_trust(row, want):
        audited = current_budget_shape() == "audited"
        note_budget_shape("audited_decision" if audited else "decision")
    return _row_trust(org, row, want)


async def _row_trust(org: str, row: MemoryRow, want: frozenset[str] | None) -> TrustFields | None:
    if row.memory_type != "decision" or want == frozenset():
        return None
    return (await trust_fields(org, [row], with_links=True, want=want)).get(str(row.memory_id))


__all__ = [
    "TRUST_WIRE",
    "TrustFields",
    "apply_head_trust",
    "apply_page_trust",
    "apply_trust",
    "declared_trust_fields",
    "quote_out",
    "row_trust",
    "trust_fields",
    "unread_row_origins",
    "wanted_trust_fields",
]
