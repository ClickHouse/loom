"""Audit / curation surfaces for memory.

- history         — full version trail of one memory_key (incl. tombstoned/redacted)
- timeline        — temporal-window query across the identity tuple
- redact          — scrub a historical row, preserving the version chain
- import_curated  — split a curated markdown doc into per-section memories
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from fastapi import HTTPException

from server.core import (
    audit_label,
    governance_journal,
    label_scope,
    namespace_write_marks,
    naming,
    per_item_scope,
    pg,
    request_work,
)
from server.core.background import gather_or_cancel, gather_pair_or_cancel
from server.core.ch import CHClient, get_client
from server.core.cursors import (
    decode_bound_cursor,
    encode_bound_cursor,
    not_issued,
    sent_instant,
)
from server.core.datetimes import as_aware_utc, naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    ChecksRequiredError,
    QuotaExceededError,
    caller_text,
)
from server.core.hashing import sha256_value
from server.core.hashing import sha256_value_json as _content_sha256_of_stored
from server.core.naming import named
from server.core.past_time import bound_time, record_bound_ns
from server.core.read_envelope import NextCall
from server.core.repo_base import _CHClient, query_all_sliced
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_narrowed, request_scope
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    scope_and,
    scope_where,
)
from server.knowledge.app.resting_documents import NONE_RESTING, resting_documents
from server.memory.api.models_bulk import (
    MemoryImportCuratedInput,
    MemoryImportCuratedOutput,
    MemoryImportCuratedRow,
)
from server.memory.api.models_crud import MemoryRedactInput, MemoryRedactOutput, MemorySetInput
from server.memory.api.models_temporal import (
    HeldFor,
    MemoryBacklinksInput,
    MemoryBacklinksOutput,
    MemoryDigestsInput,
    MemoryDigestsOutput,
    MemoryHistoryInput,
    MemoryHistoryOutput,
    MemoryOutlineInput,
    MemoryOutlineOutput,
    MemoryTimelineInput,
    MemoryTimelineOutput,
    _BacklinkDigest,
    _BacklinkEdge,
    _BacklinkRelated,
    _BacklinkVersion,
    _DigestRow,
    _MemoryHistoryRow,
    _MemoryTimelineEntry,
    _OutlineCommunity,
    _OutlineHub,
    _OutlineSession,
)
from server.memory.app import decision_history, decision_mirror, entity_communities, webhooks
from server.memory.app import identity as identity_app
from server.memory.app.decision_trust import apply_head_trust
from server.memory.app.filled_pages import filled
from server.memory.app.labels import is_kind_row
from server.memory.app.link_ends import unserved_ends
from server.memory.app.past_time import HistoryGuard, history_guard
from server.memory.app.provenance import writer_actor
from server.memory.app.read_coverage import present_read_coverage
from server.memory.app.read_receipts import note_selected
from server.memory.app.search.evidence_support import key_support_count
from server.memory.app.upstream_worklist import (
    counted_edges_into,
    dependents_total,
    held_dependents,
)
from server.memory.domain import protection, trust
from server.memory.domain.decision_schema import (
    SCHEMA_NAME,
    is_decision,
    is_decision_key,
    without_people_tags,
)
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.past_time import is_correction, retirement_time, world_start
from server.memory.domain.promotion_source import promotion_source
from server.memory.domain.provenance import CURATED_DOC_UNNAMED, copied_of, fenced_class
from server.memory.domain.record_kinds import KINDS, SET_ASIDE_NOTE
from server.memory.domain.redaction_lineage import (
    REDACTED_VALUE,
    is_content_hash,
    records_of_versions,
    same_text,
)
from server.memory.domain.sensitivity import (
    ATTRIBUTE_TAG_PREFIX,
    SENSITIVITY_TAG_PREFIX,
    listed_text,
    value_reads_high,
)
from server.memory.domain.suite_gate import served_hash
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.webhook_events import memory_change
from server.memory.store import conflicts as conflicts_repo
from server.memory.store import operator_edges as operator_edges_repo
from server.memory.store import protection_gate, record_query
from server.memory.store.history import HistoryTarget, HistoryVersion, key_versions
from server.memory.store.rows import Identity, IdentityKey, MemoryRow
from server.observability import audit as _audit
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

if TYPE_CHECKING:
    from server.memory.store.change_requests import KeptAsks

_CURATED_KEY_SLUG = re.compile(r"[^a-z0-9]+")

log = logging.getLogger(__name__)


def _slugify_for_memory_key(heading: str) -> str:
    """Heading → memory_key. Lowercase, non-alnum → _, trim _."""
    s = heading.lower().strip()
    s = _CURATED_KEY_SLUG.sub("_", s).strip("_")
    return s[:80] or "section"


def _split_curated_doc(content: str, heading_level: int) -> list[tuple[str, str]]:
    """Split markdown into (heading, body) sections at the given heading
    level. Headings BELOW the split level are kept inline as part of
    the body; headings ABOVE prefix the most recent section's heading
    (`Parent / Child`). Pre-heading prologue (anything before the first
    matching heading) lands under heading 'preface' so nothing is lost.
    """
    lines = content.splitlines()
    sections: list[tuple[str, list[str]]] = []
    current_heading = "preface"
    current_body: list[str] = []
    parent_chain: list[str] = []

    for line in lines:
        stripped = line.lstrip()
        # Track higher-level headings (above the split point) so we
        # can prefix them onto the next at-level heading we see.
        if stripped.startswith("#") and " " in stripped:
            hashes = stripped.split(" ", 1)[0]
            if all(c == "#" for c in hashes):
                depth = len(hashes)
                if depth < heading_level:
                    parent_chain = parent_chain[: depth - 1]
                    parent_chain.append(stripped[len(hashes) :].strip())
                    continue
                if depth == heading_level:
                    if current_body or current_heading != "preface":
                        sections.append((current_heading, current_body))
                    raw = stripped[len(hashes) :].strip()
                    current_heading = " / ".join(parent_chain + [raw]) if parent_chain else raw
                    current_body = []
                    continue
        current_body.append(line)

    if current_body or current_heading != "preface":
        sections.append((current_heading, current_body))

    # Drop empty preface
    result: list[tuple[str, str]] = []
    for h, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if not body and h == "preface":
            continue
        result.append((h, body))
    return result


async def handle_memory_digests(input: MemoryDigestsInput) -> MemoryDigestsOutput:
    """Session digests of a namespace, oldest session first.

    A digest is the one derived row loom writes on every ingest; serving it on the wire lets a
    caller audit its fidelity to the turns it compresses without database access.
    `session_id` "*" or "-" lists all."""
    from server.core.ch import get_client as _get_client

    ch = _get_client()
    where = "org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL"
    params: dict[str, Any] = {"o": input.org, "n": input.namespace, "lim": int(input.limit) + 1}
    if named(input.session_id, wildcard=True):
        where += " AND session_id = {s:String}"
        params["s"] = input.session_id
    where += scope_and(request_scope(), params)
    from server.memory.store.summary_pages import verified_summary_page

    rows = await verified_summary_page(
        ch, org=input.org, namespace=input.namespace, where=where, params=params, limit=input.limit
    )
    page = rows[: int(input.limit)]
    # Checking every digest's text is CPU work; it runs off the event loop.
    return MemoryDigestsOutput(
        rows=await asyncio.to_thread(_digest_rows, page),
        truncated=len(rows) > len(page),
    )


def _digest_rows(page: list[dict[str, Any]]) -> list[_DigestRow]:
    return [
        _DigestRow(
            session_id=str(r.get("session_id") or ""),
            summary_text=listed_text(r.get("summary_text")),
            # a digest an earlier build wrote may still hold a high shape as a key fact
            key_facts=[str(k) for k in (r.get("key_facts") or []) if not value_reads_high(k)],
            derived_from=[str(k) for k in (r.get("derived_from") or [])],
            valid_at=r.get("valid_at"),
            created_at=r.get("created_at"),
            version=int(r.get("version") or 0),
            # the class `verified_summary_page` draws from the digest's sources
            source_class=str(r["source_class"]),
        )
        for r in page
    ]


def _headline(text: Any, limit: int = 160) -> str:
    """The first sentence or line of a digest, clipped."""
    t = " ".join(listed_text(text).split())
    for sep in (". ", "; ", " — "):
        i = t.find(sep)
        if 0 < i < limit:
            return t[: i + (1 if sep == ". " else 0)].strip()
    return t[:limit].rstrip()


def _day(v: Any) -> str:
    return str(v or "")[:10]


async def _outline_rows_by_type(ch: CHClient, org: str, namespace: str) -> dict[str, int]:
    """The outline's live rows the request may read, by memory type."""
    params: dict[str, Any] = {"o": org}
    names = await label_scope.where(
        params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    counts = await ch.query_all(
        "SELECT memory_type, count() AS c FROM loom.memory FINAL "
        f"WHERE org = {{o:String}} AND {names} AND tombstoned_at IS NULL "
        "AND status = 'active' AND memory_key NOT LIKE 'chunk:%' GROUP BY memory_type",
        params,
    )
    return {str(r["memory_type"]): int(r["c"]) for r in counts}


async def _outline_profile_chars(ch: CHClient, org: str, namespace: str, user_id: str) -> int:
    """The length of the user's newest live profile row the request may read."""
    params: dict[str, Any] = {"o": org, "u": user_id}
    names = await label_scope.where(
        params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    prof = await ch.query_all(
        "SELECT length(value) AS chars FROM loom.memory FINAL "
        f"WHERE org = {{o:String}} AND {names} AND user_id = {{u:String}} "
        "AND memory_type = 'profile' AND tombstoned_at IS NULL "
        "ORDER BY created_at DESC LIMIT 1",
        params,
    )
    return int((prof or [{}])[0].get("chars") or 0)


async def handle_memory_outline(input: MemoryOutlineInput) -> MemoryOutlineOutput:
    """A namespace's table of contents from structure alone, with no model call. Its hubs
    are ranked from `loom.entity_degree` and tested against the rows that name them
    (`graph_entities.hubs`)."""
    from server.core.ch import get_client as _get_client

    ch = _get_client()
    base = {"o": input.org, "n": input.namespace}
    # The rows by type, the digests and the profile prune by the names and apply the label
    # condition to the rows they read: the scope and the org decide the store figures first.
    label = await request_work.scope_and_withhold(input.org, [input.namespace])
    rows_by_type = await _outline_rows_by_type(ch, input.org, input.namespace)
    sessions: list[_OutlineSession] = []
    sessions_total = 0
    if int(input.sessions_limit) > 0:
        from server.memory.store.summary_pages import verified_summary_page

        digests = await verified_summary_page(
            ch,
            org=input.org,
            namespace=input.namespace,
            where="org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
            params=base,
            limit=input.sessions_limit,
            order="newest",
        )
        if label.leaves_out(input.namespace):
            # A count of every live digest would tell this caller of those that repeat a row
            # it does not read: it counts the digests it reads, to one past the page.
            sessions_total = len(digests)
        else:
            total = await ch.query_all(
                "SELECT count() AS c FROM loom.session_summaries FINAL "
                "WHERE org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL",
                base,
            )
            sessions_total = int((total or [{}])[0].get("c") or 0)
        page = digests[: int(input.sessions_limit)]
        # Checking every digest's text is CPU work; it runs off the event loop.
        headlines = await asyncio.to_thread(
            lambda: [_headline(r.get("summary_text")) for r in page]
        )
        for r, headline in zip(page, headlines, strict=True):
            sessions.append(
                _OutlineSession(
                    session_id=str(r.get("session_id") or ""),
                    date=_day(r.get("d")),
                    headline=headline,
                    key_facts=int(r.get("kf") or 0),
                    rows=int(r.get("df") or 0),
                    source_class=str(r["source_class"]),
                )
            )
    hubs: list[_OutlineHub] = []
    if int(input.hubs_limit) > 0:
        from server.memory.app import graph_entities

        # The degree ranks; a hub is listed only while a live row names it in a pair.
        deg = await graph_entities.hubs(
            ch, org=input.org, namespace=input.namespace, limit=int(input.hubs_limit)
        )
        hubs = [_OutlineHub(entity=str(r["entity"]), degree=int(r.get("degree") or 0)) for r in deg]
    communities: list[_OutlineCommunity] = []
    if int(input.communities_limit) > 0:
        comms = await entity_communities.outline_communities(
            ch, org=input.org, namespace=input.namespace, limit=int(input.communities_limit)
        )
        communities = [
            _OutlineCommunity(
                community_id=int(r["community_id"]),
                label=str(r.get("label") or ""),
                size=int(r.get("size") or 0),
                computed_at=str(r.get("last_computed") or ""),
            )
            for r in comms
        ]
    profile_chars = 0
    if named(input.user_id):
        profile_chars = await _outline_profile_chars(ch, input.org, input.namespace, input.user_id)
    return MemoryOutlineOutput(
        rows_by_type=rows_by_type,
        sessions=sessions,
        sessions_total=sessions_total,
        hubs=hubs,
        communities=communities,
        profile_chars=profile_chars,
    )


async def handle_memory_backlinks(input: MemoryBacklinksInput) -> MemoryBacklinksOutput:
    """What points at one memory: version chain, digests whose lineage names it, typed links
    in and out, the links of the memories resting on it, evidence count, the memories
    sharing its entities and, for a decision key, the documents resting on it. Eight
    indexed reads, no model call, and the classes of the sharing memories' keys: one read
    of the namespace's version history per form field's worth of keys, which finds a key's
    identities by its `by_key` projection, not a prefix of the table's sort key
    (`_key_classes`). A digest is listed only while `memory.digests` would serve it
    (`verified_summary_page`, which reads its source rows), and a link only beside the items
    at both its ends (`link_ends.unserved_ends`, which reads their rows and the digests of
    the sessions they name). The key is checked first: one the label scope leaves out is
    answered as one nothing names, `found` false and nothing listed or counted, after the
    reads of such a key: each read sends its statements through a client that finds nothing
    (`_FindsNothing`), so none reads on from a row it found, and the statements sent after
    the key check are those of a key nothing names. Each list of links reads on past the
    links it leaves out, the two side by side (`filled_pages.filled`). The evidence count
    counts the distinct turns named by the live links of the live memories at the key the
    request is served, and none of another row of the key
    (`evidence_support.key_support_count`). A decision key adds the resting documents'
    reads (the reverse link table's prefix, a readability read per namespace, the readable
    ones' heads, the listed ones' titles and, where a field class is hidden from the
    request, the item values of the titled ones). Like memory.export_evidence it reads the
    whole namespace: a request bound below it is refused, by the transports first
    (`read_scope.honours_read_scope`). With `dependents_only` it reads the key check and
    the count alone (`_dependents_alone`)."""
    from server.core.ch import get_client as _get_client
    from server.memory.store.summary_pages import verified_summary_page

    if request_narrowed():
        raise AuthInsufficientError(
            "memory.backlinks reads the whole namespace; call it with a namespace-scoped token"
        )
    if input.dependents_only:
        return MemoryBacklinksOutput(
            memory_key=input.memory_key, dependents_total=await _dependents_alone(input)
        )
    ch: _CHClient = _get_client()
    # A key the caller is not served is answered as one nothing names, whatever it holds:
    # its lists and counts would tell of it, and so would an answer that stopped here.
    if input.memory_key in await unserved_ends(input.org, input.namespace, [input.memory_key]):
        ch = _FindsNothing(ch)
    base = {"o": input.org, "n": input.namespace, "k": input.memory_key}
    lim = int(input.limit)

    async def served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # The link table is read by namespace name alone: a link is listed only beside the
        # items at both its ends, this key and the other.
        unserved = await unserved_ends(
            input.org, input.namespace, {str(r["memory_key"]) for r in rows}
        )
        return [r for r in rows if str(r["memory_key"]) not in unserved]

    async def links(direction: Literal["in", "out"]) -> list[dict[str, Any]]:
        async def read(after: tuple[str, str, str] | None, size: int) -> list[dict[str, Any]]:
            return await operator_edges_repo.key_links(
                input.org,
                input.namespace,
                input.memory_key,
                direction=direction,
                limit=size,
                after=after,
                ch=ch,
            )

        # Read on past the links left out, so a list holds `limit` links while that many
        # are served, and its length says nothing of those left out.
        listed, _ = await filled(read, served, _link_at, None, lim, op="memory.backlinks")
        return listed

    links_in, links_out = await gather_or_cancel(links("in"), links("out"))
    versions = await key_versions(input.org, input.namespace, input.memory_key, limit=lim, ch=ch)
    digests = await verified_summary_page(
        ch,
        org=input.org,
        namespace=input.namespace,
        where="org = {o:String} AND namespace = {n:String} AND tombstoned_at IS NULL "
        "AND has(derived_from, {k:String})",
        params=base,
        limit=lim,
        order="newest",
    )
    evidence_count = await key_support_count(input.org, input.namespace, input.memory_key, ch=ch)
    from server.memory.app import graph_support
    from server.memory.store import graph_reads

    # A memory is listed only while a live row under its key names the shared entity,
    # once the relink pass has gone past the namespace, and none to a request that reads
    # none of the namespace's graph.
    related: list[dict[str, Any]] = []
    if not await graph_support.withheld(input.org, [input.namespace]):
        related = await ch.query_all(
            graph_reads.sharing_memories_sql(
                supported=await graph_support.applies(input.org, input.namespace)
            ),
            {"org": input.org, "ns": input.namespace, "k": input.memory_key, "lim": lim},
        )
    classes = await _key_classes(
        ch, input.org, input.namespace, [str(r.get("memory_key") or "") for r in related]
    )
    resting = NONE_RESTING
    if is_decision_key(input.memory_key):
        try:
            resting = await resting_documents(
                input.org, input.namespace, [input.memory_key], cap=lim, ch=ch
            )
        except Exception as e:  # noqa: BLE001 — backlinks are best effort per part
            log.warning("memory.backlinks: resting documents not read: %s", e)
            degradations.partial("memory.backlinks", "resting_documents_unread", e)
    return MemoryBacklinksOutput(
        memory_key=input.memory_key,
        found=bool(versions),
        versions=[
            _BacklinkVersion(
                version=int(r.get("version") or 0),
                status=str(r.get("status") or ""),
                created_at=str(r.get("created_at") or ""),
            )
            for r in versions
        ],
        digests=[
            _BacklinkDigest(session_id=str(r.get("session_id") or ""), date=_day(r.get("d")))
            for r in digests[:lim]
        ],
        links_in=[
            _BacklinkEdge(
                memory_key=str(r.get("memory_key") or ""),
                relation=str(r.get("relation") or ""),
                created_at=str(r.get("created_at") or ""),
            )
            for r in links_in
        ],
        links_out=[
            _BacklinkEdge(
                memory_key=str(r.get("memory_key") or ""),
                relation=str(r.get("relation") or ""),
                created_at=str(r.get("created_at") or ""),
            )
            for r in links_out
        ],
        dependents_total=await dependents_total(
            input.org, input.namespace, input.memory_key, scope=request_scope(), ch=ch
        ),
        evidence_count=evidence_count,
        related=[
            _BacklinkRelated(
                memory_key=str(r.get("memory_key") or ""),
                shared_entities=[str(e) for e in (r.get("shared") or [])],
                # A key whose rows are gone is read as copied.
                source_class=classes.get(str(r.get("memory_key") or ""), "imported"),
            )
            for r in related
        ],
        resting_documents=resting.listed,
        resting_documents_total=resting.total,
    )


class _FindsNothing:
    """`ch` as the reads of `memory.backlinks` take it for a key the request is not served:
    each statement goes out as it would and finds no row, so each read goes on as for a key
    nothing names, and none reads on from a row it found (the other ends of its links, a
    digest's sources, the sharing memories' classes, a dependent's versions, a resting
    document's heads). A write goes out as it is."""

    def __init__(self, ch: _CHClient) -> None:
        self._ch = ch

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
        await self._ch.query_one(sql, params)

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        await self._ch.query_all(sql, params, **kw)
        return []

    async def execute(self, sql: str, *args: Any, **kw: Any) -> int:
        return await self._ch.execute(sql, *args, **kw)

    async def insert(self, table: str, rows: list[dict[str, Any]], *args: Any, **kw: Any) -> None:
        await self._ch.insert(table, rows, *args, **kw)


async def _dependents_alone(input: MemoryBacklinksInput) -> int:
    """`dependents_total` of `memory.backlinks` with nothing else read: the key check and
    the edges into the key side by side, then the versions at the edges' source keys for a
    key the caller is served. A key it is not is counted 0, as the whole answer counts it,
    and the edges read for it are dropped, so the statements sent are those of a key
    nothing names, whose edges read finds none."""
    unserved, edges = await gather_pair_or_cancel(
        unserved_ends(input.org, input.namespace, [input.memory_key]),
        counted_edges_into(input.org, input.namespace, input.memory_key),
    )
    if input.memory_key in unserved:
        return 0
    return await held_dependents(input.org, input.namespace, edges, scope=request_scope())


def _link_at(row: dict[str, Any]) -> tuple[str, str, str]:
    """A backlinks link's place in its list, the cursor `operator_edges.key_links` reads
    past."""
    return str(row["created_at"]), str(row["memory_key"]), str(row["relation"])


async def _key_classes(ch: _CHClient, org: str, namespace: str, keys: list[str]) -> dict[str, str]:
    """The class each of `keys` is listed with (`provenance.copied_of`): copied when any
    version under it in the namespace is (`graph_reads.KEY_CLASSES_SQL`). A key with no
    version is absent. A keyed read per form field's worth of keys: the graph statement
    that lists the keys reads no memory row."""
    from server.memory.store import graph_reads

    params = {"org": org, "ns": namespace, "keys": sorted(set(keys))}
    rows = await query_all_sliced(ch, graph_reads.KEY_CLASSES_SQL, params, "keys")
    return {str(r["memory_key"]): copied_of(*map(str, r["classes"])) for r in rows}


# The most versions one further reading of a history page takes.
# not a setting: it is the largest `limit` the wire model admits for one page.
_HISTORY_READ_MAX = 500
# The characters of a redaction's reason and of its actor its mark keeps (`reason|actor`).
REASON_MAX = 512  # not a setting: `loom restore-carry` splits a stored mark by it
REDACTED_BY_MAX = 128  # not a setting: as `REASON_MAX`


def _history_cursor_scope(input: MemoryHistoryInput) -> list[str]:
    """What a cursor of this request is bound to: the op, the identity, the key and the
    period as sent. A cursor reads back only under them."""
    return [
        "memory.history",
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.session_id,
        input.memory_key,
        sent_instant(input.since),
        sent_instant(input.until),
    ]


def _history_below(input: MemoryHistoryInput) -> int | None:
    """The version a page continues below: the last one the page before covered."""
    if input.cursor is None:
        return None
    _, extra = decode_bound_cursor(input.cursor, _history_cursor_scope(input))
    if not extra.isdigit():
        raise not_issued()
    return int(extra)


def _served_sha256(r: HistoryVersion) -> str:
    """The hash of the value the version serves: what memory.get answers for it as the
    head, and what a required suite's results for a restore of it are recorded under.
    Under ClickHouse an object is served as its JSON column renders it (`SERVED_VALUE`),
    without a null member or an empty object, with a whole float as an integer and a
    dotted key nested, so the hash of the stored text can differ. Under Postgres a head
    serves its stored text (`served_row_value`)."""
    return served_hash({"value": r.value, "value_json": r.value_json})


# Tags that say what a version's text holds: the note a person wrote about the row, and
# the labels a write sets from the text. A write takes a caller's tag for the label it
# would set whatever its case and the whitespace around it
# (`sensitivity.sensitivity_tags`), so a tag is one of these when it holds a prefix
# anywhere, in lower case.
_ABOUT_THE_TEXT: Final = (SET_ASIDE_NOTE, SENSITIVITY_TAG_PREFIX, ATTRIBUTE_TAG_PREFIX)


def _tags_without_text(r: HistoryVersion, guard: HistoryGuard) -> list[str]:
    """The tags of a revision memory.history lists without its text: every tag but its
    set-aside note, free text a person wrote about the row, its `sensitivity:` and
    `attribute:` labels, which a write sets from the text, and, of a key with a `high`
    version, its people tags, which name the owner and the decision maker as the text
    does."""
    tags = [t for t in r.tags if not any(p in t.lower() for p in _ABOUT_THE_TEXT)]
    return without_people_tags(tags) if guard.high_key(r) else tags


def history_row(r: HistoryVersion, guard: HistoryGuard, readable: set[str]) -> _MemoryHistoryRow:
    """`r` as memory.history lists it: its text as `guard` serves it, and the ids its
    `conflict_with` holds among `readable`, those the caller may read. A revision listed
    without its text is listed without its rejection reason, its lock reason, the hash its
    attestation names and the tags `_tags_without_text` drops, each taken from that text
    or written about it. `verified_sha256` is served where it names the text the revision
    serves, which is where memory.get reads the revision, as the head, as `human` or
    `process`: a revision carries its attestation forward (`rows.ATTESTATION_RESETS`), so
    it can store the hash of an earlier text. Who attested and when, and the lock's mode
    and end, are served on every revision."""
    import server.memory.store as memory_repo

    withheld = guard.withholds(r)
    valid_from, valid_basis = world_start(r)
    written_at = _version_time(r.version)
    # A redacted revision serves no rejection reason (a redaction by a build one release
    # behind leaves it stored), lock reason or attested hash. Neither does one whose value
    # the read found no row of.
    text_served = bool(r.value) and not withheld and r.redacted_at is None
    sha = _served_sha256(r) if r.value and not withheld else ""
    attested = text_served and trust.attests(r.verified_by, r.verified_sha256, sha)
    return _MemoryHistoryRow(
        memory_id=r.memory_id,
        version=r.version,
        value=None if withheld else memory_repo.read_memory_value(r.value),
        confidence=float(r.confidence),
        source_trace=trace_body(r.source_trace),
        pinned=bool(r.pinned),
        created_at=r.created_at,
        expires_at=r.expires_at,
        tombstoned_at=r.tombstoned_at,
        redacted_at=guard.redacted_at(r),
        redaction_reason=guard.redaction_reason(r),
        content_sha256=sha,
        withheld="refused" if guard.refused(r) else None,
        actor=r.actor,
        source_class=fenced_class(r.source_class),
        agent=r.agent,
        written_at=written_at,
        status=r.status,
        rejection_reason=(r.rejection_reason or None)
        if r.status == "rejected" and text_served
        else None,
        conflict_with=[p for p in r.conflict_with if str(p) in readable],
        tags=list(r.tags) if text_served else _tags_without_text(r, guard),
        verified_at=r.verified_at,
        verified_by=r.verified_by,
        verified_sha256=r.verified_sha256 if attested else "",
        lock_mode=r.lock_mode,
        lock_reason=r.lock_reason if text_served else "",
        lock_until=r.lock_until,
        valid_from=valid_from,
        valid_basis=valid_basis,
        valid_to=None if r.valid_to is None else as_aware_utc(r.valid_to),
        # A tombstone records a delete, dated by `tombstoned_at`, whatever it carries.
        retired_at=None
        if r.tombstoned_at is not None
        else retirement_time(r.version, r.invalid_at),
        amend=is_correction(str(r.source_trace or "")),
        held_for=None
        if written_at is None
        else HeldFor(
            start=as_aware_utc(written_at),
            end=None if r.next_version is None else bound_time(r.next_version),
        ),
    )


async def _audit_high_history(
    input: MemoryHistoryInput,
    rows: list[HistoryVersion],
    guard: HistoryGuard,
    decided: decision_history.DecisionHistory,
    namespace: str,
    governed_by: str = "",
) -> None:
    """Every served version of a row with any 'high' version is audited under `namespace`,
    as memory.get audits the head: the version before a sweep labelled the row holds the
    same value unlabelled. So is every decision version of such a row whose statement is
    served, on the page's rows or not (`decision_history.audit_subjects`). `governed_by`:
    the item of `input`'s namespace, a mirror, that a per-item decision read there governs
    from, which each subject names by its keyed hash (`decision_mirror.item_hmac`) so only
    a reader the decision is served to is served it (`audit_label.per_item_field`)."""
    import server.memory.store as memory_repo

    high_ids = {str(r.memory_id) for r in rows if r.sensitivity == "high"}
    plain_ids = {str(r.memory_id) for r in rows} - high_ids
    high_ids |= await memory_repo.high_memory_ids(
        input.org, input.namespace, input.memory_key, sorted(plain_ids)
    )
    served = [
        r
        for r in rows
        # a redacted or withheld version served no value
        if str(r.memory_id) in high_ids and r.redacted_at is None and not guard.withholds(r)
    ]

    item_hmac = decision_mirror.item_hmac(input.namespace, governed_by)
    audited: list[dict[str, Any]] = [
        {
            "memory_key": input.memory_key,
            "memory_id": str(r.memory_id),
            "version": r.version,
            **audit_label.per_item_field(r, namespace, input.namespace, item_hmac),
        }
        for r in served
    ]
    if decided.memory_id in high_ids:
        named = {r.version for r in served if str(r.memory_id) == decided.memory_id}
        # a version's subject carries the label of the row its versions are served under
        head = next(r for r in rows if str(r.memory_id) == decided.memory_id)
        labels = audit_label.per_item_field(head, namespace, input.namespace, item_hmac)
        audited += [
            {**subject, **labels}
            for subject in decision_history.audit_subjects(input.memory_key, decided, named)
        ]
    if audited:
        note_budget_shape("audited")
    await _audit.emit_many(
        "memory.sensitive_read",
        org=input.org,
        namespace=namespace,
        actor=writer_actor(input.agent),
        subjects=audited,
    )


async def _lost_versions(
    input: MemoryHistoryInput, rows: Sequence[HistoryVersion]
) -> list[tuple[str, int]]:
    """The (memory_id, version) of each of `rows`, read from ClickHouse's history, that
    the Postgres authority lost (`pg_memory.held_revisions`): a commit a failover lost,
    which the history lists no more than a read of the key serves it. Each version is
    looked for under the namespace it is stored in, a labelled one's derived shadow. No
    version is lost on the ClickHouse authority."""
    from server.memory.store import pg_memory

    if not rows or not pg.enabled():
        return []
    held = await pg_memory.held_revisions(
        input.org,
        input.memory_key,
        [
            (
                r.namespace,
                r.memory_id,
                r.agent,
                r.user_id,
                r.session_id,
                r.version,
            )
            for r in rows
        ],
    )
    return [(r.memory_id, r.version) for r in rows if (r.memory_id, r.version) not in held]


async def handle_memory_history(input: MemoryHistoryInput) -> MemoryHistoryOutput:
    """Version history of one memory_key, newest-first, including
    tombstoned/redacted rows — the audit trail. Read from the append-only mirror
    loom.memory_versions; the RMT rows in loom.memory are not a history — a merge keeps only
    the head. Under Postgres it waits until ClickHouse holds the namespace's committed rows
    that the caller's label scope admits, a write that answered at its commit among them,
    reads sequentially when the barrier says so, and leaves out the versions the authority
    lost (`_lost_versions`).

    `since` and `until` keep the revisions recorded in that period, and `cursor`
    continues below the last revision the page before covered. Every page passes the
    guards (`history_guard`). A page whose revisions the guards all hide reads on, and
    `next_cursor` is set only by a page that lists a revision, so a key the guards hide
    answers every page as a key that was never written. The first page of a decision key
    also lists the decision's versions (`decision_history.versions`).

    The namespace's rows are read first: a kept per-item decision a widening moved into
    it keeps its key and id there, and its copy in the mirror waits for its purge. A
    per-item decision's key the namespace holds no revision of (`_holds_revision`), on
    any page and in any period, is then read in the namespace's mirror once the list of
    the item it governs from admits the caller (`decision_mirror.admitted_item`), its cursor
    bound to the call as sent, audited under the namespace naming that item, with
    `access: per_item`, and its sources named by that item alone
    (`decision_history.versions`). Check for a live mirror first so the database
    counts cannot distinguish a hidden revision from a missing key. Only admit a
    mirror copy after ruling out a revision in the collection. Admission marks the
    answer `mirrored` and notes the item as served.
    """
    out = await _memory_history(input)
    if out.rows:
        return out
    mirror = await decision_mirror.mirror_for_key(input.org, input.namespace, input.memory_key)
    if not mirror or await _holds_revision(input):
        return out
    item = await decision_mirror.admitted_item(input.org, input.namespace, mirror, input.memory_key)
    if not item:
        return out
    in_mirror = input.model_copy(update={"namespace": mirror})
    out = await _memory_history(in_mirror, sent=input, governed_by=item)
    out.access = decision_mirror.PER_ITEM
    return out


async def _holds_revision(input: MemoryHistoryInput) -> bool:
    """Whether the namespace holds a revision of the key that the caller's label scope
    reads, whatever the call's period, cursor or guards: one read of its newest. A key it
    holds answers from the namespace on every page, never from a mirror copy."""
    import server.memory.store as memory_repo

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    newest = await memory_repo.list_history(
        identity, input.memory_key, limit=1, scope=request_scope()
    )
    return bool(newest)


async def _memory_history(
    input: MemoryHistoryInput,
    *,
    sent: MemoryHistoryInput | None = None,
    governed_by: str = "",
) -> MemoryHistoryOutput:
    """`handle_memory_history` of the namespace's rows. `sent`: the call as sent, when
    `input` reads its rows in a per-item decision's mirror: the page's cursor is bound to
    it and its sensitive reads are audited under its namespace. `governed_by`: the item of
    that mirror the decision governs from, the one document its sources are named by and
    the item its sensitive reads' audit rows name."""
    from contextlib import nullcontext

    import server.memory.store as memory_repo
    from server.core.ch import sequential_reads
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    started_s = int(time.time())
    asked = sent or input
    cursor_scope = _history_cursor_scope(asked)
    below = _history_below(asked)
    after_ns = None if input.since is None else record_bound_ns(input.since)
    through_ns = None if input.until is None else record_bound_ns(input.until)
    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = await pg_validation.caller_scope(input.org, [input.namespace])
    sequential = await pg_validation.admit(
        input.org, [input.namespace], owed=pg_memory.MEMORY_ROW, scope=scope
    )
    reach = input.limit
    lost: list[tuple[str, int]] = []
    while True:
        with sequential_reads() if sequential else nullcontext():
            rows = await memory_repo.list_history(
                identity,
                input.memory_key,
                # A read after lost versions were found takes as many more rows: a run
                # of them longer than the page is passed in a few reads, not one per page.
                limit=min(reach + 1 + len(lost), _HISTORY_READ_MAX + 1),
                scope=request_scope(),
                after_ns=after_ns,
                through_ns=through_ns,
                below=below,
                without=lost,
            )
        if found := await _lost_versions(input, rows):
            # Read again without them: the versions on either side of a lost one are
            # then compared with each other, and the page is filled from what is left.
            lost += found
            continue
        more, rows = len(rows) > reach, rows[:reach]
        guard = await history_guard(input.org, input.namespace, input.memory_key, rows, started_s)
        listed = [r for r in rows if not guard.hides(r)]
        if listed or not more:
            break
        below, reach = rows[-1].version, _HISTORY_READ_MAX
    last = rows[-1].version if rows else 0
    if len(listed) > input.limit:
        # A further reading takes more revisions than the page holds.
        more, listed = True, listed[: input.limit]
        last = listed[-1].version
    for r in listed:  # the run's record takes each listed version's label columns
        request_work.note_served_row(
            r.namespace or input.namespace,
            label_set_id=r.label_set_id,
            reach_removed=r.reach_removed,
        )
    next_cursor = None
    if more and listed:
        next_cursor = encode_bound_cursor(cursor_scope, bound_time(last), str(last))
    # A decision's versions come with the first page of the whole history alone, under the
    # checks its rows passed, read as its rows were: they are ordered by said time, which a
    # period of record time does not bound.
    decided = decision_history.NO_HISTORY
    if input.cursor is None and input.since is None and input.until is None:
        with sequential_reads() if sequential else nullcontext():
            decided = await decision_history.versions(
                input.org, input.namespace, input.memory_key, listed, guard, item=governed_by
            )
    await _audit_high_history(input, listed, guard, decided, asked.namespace, governed_by)
    # A row a revision names in `conflict_with` that the caller may not read is not named,
    # as conflicts.list leaves it out.
    readable = await conflicts_repo.ids_in_scope(
        get_client(),
        input.org,
        input.namespace,
        [str(p) for r in listed for p in r.conflict_with],
        request_scope(),
    )
    output = MemoryHistoryOutput(
        rows=[history_row(r, guard, readable) for r in listed],
        next_cursor=next_cursor,
        coverage=present_read_coverage(len(listed)),
        decision_versions=list(decided.versions),
    )
    output._cursor_below = lambda version: encode_bound_cursor(
        cursor_scope, bound_time(version), str(version)
    )
    return output


def history_resume(args: Mapping[str, Any], out: MemoryHistoryOutput, kept: int) -> NextCall | None:
    """The `memory.history` call that reads the rows below the last one a reply cut to its
    budget kept of `out`, whose first `kept` items in serve order are the decision's
    versions and then the rows. A cut that kept no row reads them from the newest, with no
    versions, as every page with a cursor does; None when `out` lists no row."""
    if out._cursor_below is None or not out.rows:
        return None
    rows = kept - len(out.decision_versions)
    below = out.rows[rows - 1].version if rows > 0 else out.rows[0].version + 1
    return NextCall(op="memory.history", arguments={**args, "cursor": out._cursor_below(below)})


# When a timeline row happened: its stated start, else its write, except that a fact
# that ended before it was written, with no start, happened at its end.
_EVENT_AT = (
    "if(valid_at IS NULL AND valid_to < created_at, valid_to, coalesce(valid_at, created_at))"
)


async def fetch_timeline(
    *,
    org: str,
    namespace: str,
    entities: Sequence[str] = (),
    tags: list[str] | None = None,
    memory_key_prefix: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
    top_k: int = 50,
    order: str = "desc",
    scope: ReadFilters,
    memory_type: str = "",
    total: bool = True,
    ch: CHClient | None = None,
) -> list[dict[str, Any]]:
    """CH query behind `memory.timeline`. Returns raw rows ordered by when each
    happened (`_EVENT_AT`); `since`/`until` filter on the same time; `entities` are the
    stored names a row may name (`EntityIdentity.matching`); `memory_type`, when set, the
    one type read. Serves what every other read serves: deleted, expired and retired
    (superseded, duplicate, proposed, rejected) rows are left out. Each row carries
    `total_matching` unless `total` is false.

    No scope check here — the empty-filter refusal lives in the wire handler;
    an all-empty scope yields an unscoped query the caller must not make.
    """
    ch = ch or get_client()
    params: dict[str, Any] = {"org": org}
    where_clauses = [
        "org = {org:String}",
        await label_scope.where(
            params, org=org, targets=[namespace], table="loom.memory_embeddings"
        ),
        "embedding_dim > 0",  # embed-pending placeholders excluded
        "scope = 'private'",
        # The latest version of a deleted row keeps its vector, so tombstoned_at is
        # the only thing that says it is gone.
        "tombstoned_at IS NULL",
        "(expires_at IS NULL OR expires_at > now())",
        served_status_sql(),
    ]
    where_clauses.extend(scope_where(scope, params))
    if entities:
        where_clauses.append("hasAny(entities, {entity:Array(String)})")
        params["entity"] = list(entities)
    if tags:
        where_clauses.append("hasAny(tags, {tags:Array(String)})")
        params["tags"] = list(tags)
    if memory_key_prefix:
        where_clauses.append("startsWith(memory_key, {prefix:String})")
        params["prefix"] = memory_key_prefix
    if memory_type:
        where_clauses.append("memory_type = {memory_type:String}")
        params["memory_type"] = memory_type
    if since is not None:
        where_clauses.append(f"{_EVENT_AT} >= {{since:DateTime}}")
        params["since"] = since
    if until is not None:
        where_clauses.append(f"{_EVENT_AT} <= {{until:DateTime}}")
        params["until"] = until

    order_dir = "DESC" if order == "desc" else "ASC"
    params["lim"] = int(top_k)

    # The names a row holds, for the identity entry, only when an entity filter already
    # reads the column.
    named = ", entities" if entities else ""
    # count() OVER () returns the total matching alongside the top_k page, so count + page
    # is one round-trip. The window holds every matching row before the LIMIT, so a read
    # that wants no total leaves it out and keeps only the top rows.
    counted = ",\n        count() OVER () AS total_matching" if total else ""
    sql = f"""
    SELECT
        memory_key, memory_type, content_excerpt, version, source_class,
        valid_at, created_at, namespace, agent, user_id, session_id{named},
        label_set_id, reach_removed, {_EVENT_AT} AS event_at{counted}
    FROM loom.memory_embeddings FINAL
    WHERE {" AND ".join(where_clauses)}
    -- created_at is second-precision; tie-break by version (nanosecond write
    -- order) so same-second events still order by when they happened, not by
    -- memory_key alphabetically.
    ORDER BY {_EVENT_AT} {order_dir}, version {order_dir}
    LIMIT {{lim:UInt32}}
    """
    return await ch.query_all(sql, params=params)


async def handle_memory_timeline(input: MemoryTimelineInput) -> MemoryTimelineOutput:
    """Memories about an entity (or tag/key-prefix scope) in temporal
    order — answers "what happened with X over time", which vector search
    structurally can't (cosine has no ordering). Query lives in
    `fetch_timeline`.
    """
    if not (input.entity or input.tags or input.memory_key_prefix):
        # Refuse a full-table scan. Caller must scope the query.
        raise HTTPException(
            status_code=400,
            detail={
                "code": "TIMELINE_REQUIRES_FILTER",
                "message": "Provide at least one of entity / tags / memory_key_prefix",
            },
        )

    identity = None
    entities: tuple[str, ...] = ()
    if input.entity:
        identity = await identity_app.resolve(
            input.org, input.namespace, [input.entity], op="memory.timeline"
        )
        identity_app.note_capped("memory.timeline", identity, [input.entity])
        entities = identity.matching(input.entity)
        if not entities:
            # a person hides the name (or it has no canonical form): it matches no row
            return MemoryTimelineOutput(events=[], identity=identity.block() or None)
    scope = request_scope()
    timeline = functools.partial(
        fetch_timeline,
        org=input.org,
        entities=entities,
        tags=list(input.tags),
        memory_key_prefix=input.memory_key_prefix,
        since=input.since,
        until=input.until,
        order=input.order,
        scope=scope,
    )
    # The namespace's per-item decisions are read beside its own events. `gather_or_cancel`
    # takes awaitables of one type: the results are typed apart.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        timeline(namespace=input.namespace, top_k=int(input.top_k)),
        _per_item_events(input, timeline),
    )
    rows: list[dict[str, Any]]
    legs: _PerItemEvents
    rows, legs = await gather_or_cancel(*reads)
    mirror, per_item = legs
    total = (int(rows[0]["total_matching"]) if rows else 0) + len(per_item)
    if per_item:
        # Merged, never cutting the namespace's events: a timeline has no pages to keep in
        # order, so a caller admitted to none of them answers as for a namespace without.
        desc = input.order == "desc"
        rows = sorted([*rows, *per_item], key=_event_key, reverse=desc)[: int(input.top_k)]
    served_per_item = {id(r) for r in per_item}
    for r in rows:  # the run's record takes each served row's label columns
        request_work.note_served_row(
            str(r["namespace"]),
            label_set_id=r.get("label_set_id"),
            reach_removed=r.get("reach_removed"),
        )

    # An event's receipt takes the version of the search document read here. The statement
    # selects no hash: a redacted row's stored hash is the removed text's.
    note_selected(input.namespace, [r for r in rows if id(r) not in served_per_item])
    if mirror:
        note_selected(mirror, [r for r in rows if id(r) in served_per_item])
    events = [
        _MemoryTimelineEntry(
            memory_key=str(r["memory_key"]),
            memory_type=str(r["memory_type"]),
            content_excerpt=str(r["content_excerpt"]),
            valid_at=r.get("valid_at"),
            created_at=r["created_at"],
            # A per-item decision is shown under the namespace asked, never its mirror.
            namespace=input.namespace if id(r) in served_per_item else str(r["namespace"]),
            source_class=copied_of(str(r.get("source_class") or "")),
            access=decision_mirror.PER_ITEM if id(r) in served_per_item else "",
        )
        for r in rows
    ]
    await apply_head_trust(input.org, list(zip(events, rows, strict=True)))
    for event in events:
        if event.access:
            # The read reads no quoted document, so no quote is known said in its item.
            decision_mirror.withhold_words(event)
    block = None
    if identity is not None:
        matched = {e for r in rows for e in r.get("entities") or ()}
        block = identity.block(scope=scope, matched=matched) or None
    return MemoryTimelineOutput(events=events, total_matching=total, identity=block)


class _PerItemEvents(NamedTuple):
    """The per-item decisions a timeline folds in: the namespace's mirror ('' for none)
    and the events of those the caller is admitted to."""

    mirror: str = ""
    rows: Sequence[dict[str, Any]] = ()


def _event_key(row: Mapping[str, Any]) -> tuple[datetime, int]:
    """A timeline event's place in its order: when it happened, then its write."""
    return (row["event_at"], int(row["version"]))


def _event_memory_key(row: Mapping[str, Any]) -> str:
    """A timeline event's key."""
    return str(row["memory_key"])


async def _per_item_events(
    input: MemoryTimelineInput, timeline: Callable[..., Awaitable[list[dict[str, Any]]]]
) -> _PerItemEvents:
    """The per-item decisions a timeline folds in, for a request that serves per-item
    content: of the first `leg_size(top_k)` matching decisions of the namespace's mirror in
    the timeline's order, read with the same filters and no total, those the list of the
    item each governs from admits the caller to, checked at once
    (`decision_mirror.read_leg`). The read never cuts the namespace's events, so a caller
    admitted to none answers as for a namespace without them. An admitted decision past
    the read is not served, though it might place among `top_k`, and the refused ones
    take places in the read: whether such a decision is served tells a caller admitted to
    it how many refused decisions match ahead of it, up to the read's size. Nothing for a
    namespace with no live mirror read through its items, and for a caller whose read plan
    binds no source, which reads none of the mirror. A failed read serves none, noted
    `item_decisions_dropped`, so the namespace's own events are served alone."""
    if per_item_scope.current().items is not per_item_scope.Items.ADMITTED:
        return _PerItemEvents()
    try:
        return await _admitted_events(input, timeline)
    except Exception as e:  # noqa: BLE001 — an additive leg never fails the caller
        degradations.partial("memory.timeline", decision_mirror.DROPPED, e)
        return _PerItemEvents()


async def _admitted_events(
    input: MemoryTimelineInput, timeline: Callable[..., Awaitable[list[dict[str, Any]]]]
) -> _PerItemEvents:
    """`_per_item_events` for a request that serves per-item content, which raises what a
    read of the mirror raises."""
    mirror = await decision_mirror.item_mirror(input.org, input.namespace)
    if not mirror:
        return _PerItemEvents()

    async def read(n: int) -> list[dict[str, Any]]:
        return await timeline(namespace=mirror, top_k=n, memory_type="decision", total=False)

    leg = await decision_mirror.read_leg(
        input.org, input.namespace, mirror, int(input.top_k), read, _event_memory_key
    )
    return _PerItemEvents(mirror, [r for r in leg.rows if _event_memory_key(r) in leg.admitted])


async def handle_memory_redact(input: MemoryRedactInput) -> MemoryRedactOutput:
    """Scrub the text of a historical memory version in place, and every
    derived copy of it (see `memory_repo.redaction` for the columns).

    Refuses the live head: the caller must memory.delete first, so this audit-time op
    scrubs no live version. It deletes the operands stated beside the redacted text at
    the key and those stored with no content hash, the live head's among the latter,
    unless the live head still holds the redacted text (`redaction.derived_fact_scrub`),
    and logs how many. A lock on the memory's key, under either of its names, or on a
    profile key built from it, refuses the whole redact. A version the caller's label
    scope of its target does not admit is scrubbed all the same and answered as a missing
    one, with no announcement.
    """
    import server.memory.store as memory_repo

    version = int(input.version)  # the validator took a decimal string to an int
    target = await memory_repo.find_history_target(input.org, input.memory_id, version)
    if target is None:
        return MemoryRedactOutput(redacted=False)
    # Addressed by org-wide id: ADMIN on the row's namespace is checked here (the
    # transport had no namespace to bind), on the target of a version stored in its
    # derived shadow, which no token reaches; the call is filed there.
    from server.auth.authz import row_in_scope
    from server.operations.base import Role as _Role

    home = naming.target_of(target.namespace)
    if not await row_in_scope(input.org, home, _Role.ADMIN, files_row=True):
        return MemoryRedactOutput(redacted=False)
    admitted = await label_scope.admits_row(input.org, home, target)
    # The scrub writes no version row, so the call's audit rows name the version only to
    # its label's readers through this note; the read leaves none out.
    await audit_label.note_admitted(input.org, home, target)

    async def redaction() -> MemoryRedactOutput:
        await gate_row("memory.redact")
        return await redact_version(
            input.org,
            target,
            version,
            memory_id=input.memory_id,
            reason=input.reason or "",
            redacted_by=input.redacted_by or "",
            announce=admitted,
        )

    if admitted:
        return await redaction()
    # A version the caller's labels hide is scrubbed all the same, and answered as a
    # missing one, as memory.delete removes a version it does not serve: a policy's denial,
    # a refusal, a failure or a degradation note would tell the caller that the version
    # exists. The log names the version for an operator to scrub it again.
    with degradations.scoped():
        try:
            await redaction()
        except Exception as e:  # noqa: BLE001 — the answer must not reveal a hidden version
            log.warning(
                "memory.redact of version %s of memory %s in org %s, which the caller is "
                "not served, failed: %s",
                version,
                input.memory_id,
                input.org,
                error_summary(e),
            )
    return MemoryRedactOutput(redacted=False)


def redaction_removal(
    org: str, target: HistoryTarget, memory_id: str, version: int
) -> AbstractAsyncContextManager[list[str]]:
    """The removal path `memory.redact` for the scrub of `version` of the memory
    `memory_id` at `target`: one record, written before the block's first write, that
    names the version's agent, user and session, the writing principal and the target
    of its namespace, the name a caller addresses whichever name the version is stored
    under, as a delete's record names it; then the block's writes as quorum writes."""
    who = (target.namespace, target.agent, target.user_id, target.session_id)
    return redaction_removal_of(org, *who, memory_id, version)


def redaction_removal_of(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_id: str,
    version: int,
) -> AbstractAsyncContextManager[list[str]]:
    """`redaction_removal` of a version named by its identity, for `loom restore-carry`'s
    scrub of a version a restored copy lacks, which holds no row of it to read a target
    from."""
    return governance_journal.removal(
        "memory.redact",
        org=org,
        namespace=naming.target_of(namespace),
        body={"ids": [memory_id], "version": version},
        actor=writer_actor(),
        agent=agent,
        user_id=user_id,
        session_id=session_id,
    )


def _key_identity(org: str, target: HistoryTarget) -> Identity:
    return Identity(
        org=org,
        namespace=target.namespace,
        agent=target.agent,
        user_id=target.user_id,
        session_id=target.session_id,
    )


class KeyHeads(NamedTuple):
    """The live heads of a redacted version's key: `stored` under the name the version is
    stored under, `other` under the other of the key's names (`naming.key_names`)."""

    stored: MemoryRow | None
    other: MemoryRow | None

    def by_name(self) -> dict[str, MemoryRow]:
        """The heads that are not redacted, by the name each is stored under."""
        return {h.namespace: h for h in self if h is not None and h.redacted_at is None}


async def live_heads(org: str, target: HistoryTarget) -> KeyHeads:
    """The live heads of `target`'s key under both of its names, as a redaction reads the
    head it refuses and the locks that refuse it: in one statement, whatever the caller
    may read (`live_heads_of_key`), read strong. The target is found over every version,
    so the heads are too. A head left out here would let a redact hit live data or pass a
    lock."""
    import server.memory.store as memory_repo

    heads = await memory_repo.live_heads_of_key(
        _key_identity(org, target), target.memory_key, scope=WHOLE_NAMESPACE, strong=True
    )
    by_name = {head.namespace: head for head in heads}
    other = naming.other_key_name(target.namespace)
    return KeyHeads(by_name.get(target.namespace), by_name.get(other))


def refuses_head(head: MemoryRow | None, version: int) -> bool:
    """Whether a redaction of `version` refuses the key's live `head`: all versions of a
    memory share one memory_id, so it is a version comparison, and scrubbing the head's
    version would destroy live data."""
    return head is not None and head.version == version


async def redact_version(
    org: str,
    target: HistoryTarget,
    version: int,
    *,
    memory_id: str,
    reason: str,
    redacted_by: str,
    gated: bool = True,
    stated_only: bool = False,
    announce: bool = True,
    keep_requests: bool = False,
) -> MemoryRedactOutput:
    """`redact_version_with_copies`, its answer alone."""
    out, _ = await redact_version_with_copies(
        org,
        target,
        version,
        memory_id=memory_id,
        reason=reason,
        redacted_by=redacted_by,
        gated=gated,
        announce=announce,
        stated_only=stated_only,
        keep_requests=keep_requests,
    )
    return out


async def redact_version_with_copies(
    org: str,
    target: HistoryTarget,
    version: int,
    *,
    memory_id: str,
    reason: str,
    redacted_by: str,
    gated: bool = True,
    scrub_head: bool = False,
    announce: bool = True,
    restored: bool = False,
    shared_carried: Sequence[tuple[str, int, int]] = (),
    shared_bounds: Sequence[tuple[str, int, int]] = (),
    kept_records: Collection[str] = (),
    shared_used: set[tuple[str, int]] | None = None,
    requests_through: datetime | None = None,
    requests_kept: KeptAsks | None = None,
    shared_promoted_by: int | None = None,
    shared_kept: Collection[tuple[str, int]] | None = None,
    reason_mark: str = "",
    stated_only: bool = False,
    keep_requests: bool = False,
) -> tuple[MemoryRedactOutput, tuple[int, ...]]:
    """`memory.redact` of `target`'s `version` once the caller may: the scrub of the
    version, its copies on the key and the profile versions built from it, their derived
    rows, the link and kind suggestions bound to its text, what agents asked to change on
    the memory, and the caches and precedents quoting them. With `gated` False (`loom
    reconcile` running a recorded redaction again, a person erasure) no lock refuses it:
    the redaction was allowed when it was made. The live head is refused, unless
    `scrub_head`: `loom restore-carry` in a restored copy whose head is the redacted
    version again, the write that replaced it lost with the restore, scrubs it in place
    with its derived rows. With `announce` False (a version the caller is not served, and
    `loom restore-carry` for every redaction it carries, whose receivers heard of it when
    it was made) no webhook hears of it, as `memory.delete` announces no version it does
    not serve. With `restored` (`loom restore-carry` again) the key's memory.set chunks are
    judged by the copy's heads, not by the chunks it holds live, which a backup that copied
    the chunk table after the memory tables holds of a later write (`_copy_set_chunks`),
    `shared_carried` names shared copies of the key the copy may hold no row of and
    `shared_bounds` every scrubbed copy of the key the record names, with the store's bound,
    `shared_kept` the copies the store holds unscrubbed, which stay, and
    `shared_promoted_by` the version stamp past which a copy of the text the record names
    neither way is a later promotion, which stays too (`_scrub_shared_copies`, which puts
    in `shared_used` those it takes), and `kept_records` the typed records of the key the
    store's redaction kept, though the copy's history may lack the version they were
    written with (`_purge_kind_records`), `reason_mark` the store's mark, `reason|actor` as
    it holds it, written in place of the one `reason` and `redacted_by` join, and
    `requests_through` bounds the change requests deleted to those asked by then, less the
    rows the store holds on each key the call purges (`requests_kept`).
    With `stated_only` (a person erasure's scrub of a version of a decision it keeps, and
    its replay) only a typed record that states a redacted version's text is purged: the
    erasure judged each record of the decision by its own texts, emptied those it scrubbed
    and keeps the others as written, one stamped in the redacted version's span included.
    With `keep_requests` (a decision move's redaction of the history of a row kept under its
    source's derived shadow) the key's change requests stay: the move's purge carries each
    one the store it moves the decision to lacks, then deletes them, under its own check.
    Returns the answer and the later versions of the key scrubbed with the named one,
    which `loom restore-carry` ends with it."""
    import server.memory.store as memory_repo

    identity = _key_identity(org, target)
    # A hashed search row stamped after this is a newer write's, unless it carries the
    # redacted text.
    through = memory_repo.next_version()
    heads = await live_heads(org, target)
    head = heads.stored
    if refuses_head(head, version) and not scrub_head:
        return MemoryRedactOutput(redacted=False, refused_head=True), ()
    if gated:
        # Scrubbing a historical version of a locked key is a deletion of its
        # evidence: both lock modes refuse it, on the key's head under either name.
        from server.memory.domain import lock as _lock

        for locked in heads:
            # Judged by the caller's scope of the target, which reads the key's head under
            # either name.
            hidden = await label_scope.hides(org, naming.target_of(target.namespace), locked)
            _lock.assert_unlocked(locked, "delete", op="memory.redact", hidden=hidden)
    # A lock on a profile key built from this memory refuses the redact before
    # anything is scrubbed, as a lock on the memory's own key does.
    profiles = await _profiles_built_from(org, target, memory_id, gated=gated)
    # A live head's link inputs, which the scrubs below read, need the code registry:
    # refuse before the first mutation while it is unread, so nothing is half scrubbed.
    from server.code.domain.index.repos import require_registry_read

    require_registry_read()

    async with redaction_removal(org, target, memory_id, version):
        # What the scrub takes with it, a person's text built from it too.
        with protection.exempt("redaction"):
            return await _scrub_version(
                org,
                target,
                version,
                memory_id=memory_id,
                identity=identity,
                heads=heads,
                profiles=profiles,
                through=through,
                reason=reason,
                redacted_by=redacted_by,
                announce=announce,
                restored=restored,
                shared_carried=shared_carried,
                shared_bounds=shared_bounds,
                kept_records=kept_records,
                shared_used=shared_used,
                requests_through=requests_through,
                requests_kept=requests_kept,
                shared_promoted_by=shared_promoted_by,
                shared_kept=shared_kept,
                reason_mark=reason_mark,
                stated_only=stated_only,
                keep_requests=keep_requests,
            )


async def _scrub_version(
    org: str,
    target: HistoryTarget,
    version: int,
    *,
    memory_id: str,
    identity: Identity,
    heads: KeyHeads,
    profiles: list[_ProfileScrub],
    through: int,
    reason: str,
    redacted_by: str,
    announce: bool,
    restored: bool,
    shared_carried: Sequence[tuple[str, int, int]],
    shared_bounds: Sequence[tuple[str, int, int]],
    kept_records: Collection[str],
    shared_used: set[tuple[str, int]] | None,
    requests_through: datetime | None,
    requests_kept: KeptAsks | None,
    shared_promoted_by: int | None,
    shared_kept: Collection[tuple[str, int]] | None,
    reason_mark: str,
    stated_only: bool,
    keep_requests: bool,
) -> tuple[MemoryRedactOutput, tuple[int, ...]]:
    """`redact_version_with_copies`'s writes, once nothing refuses it; `heads` are the
    key's live heads it read (`live_heads`)."""
    import server.memory.store as memory_repo

    head = heads.stored
    now = naive_utc_now()
    # A carried redaction writes the store's mark as it is, whatever its separators.
    mark = reason_mark or f"{reason[:REASON_MAX]}|{redacted_by[:REDACTED_BY_MAX]}"
    at_key = (
        org,
        target.namespace,
        target.agent,
        target.user_id,
        target.session_id,
        target.memory_key,
    )
    # The operands stated beside the redacted text go first, unless the head read with
    # the refusals still serves that text, whose operands they then are: a failure here
    # stamps nothing, and no answer cached after the deletes below reads one of them. A
    # head scrubbed in place (`scrub_head`) serves it no more.
    serving = None if refuses_head(head, version) else heads.by_name().get(target.namespace)
    if not _head_holds_text(target, serving):
        await purge_operands(at_key, target.content_sha256, memory_id, version)
    from server.memory.app import graph_write_marks

    # The named version, its copies on the key and every profile version built from it go
    # in one call: two mutations. A failure after them is reported, and a retry reaches
    # the same rows, since the lookups count redacted versions too.
    try:
        copies = await memory_repo.redact_versions(
            at_key,
            memory_id,
            version,
            when=now,
            reason_blob=mark,
            head=(str(head.memory_id), head.version) if head is not None else None,
            profiles=[(p.session_id, p.memory_key) for p in profiles],
        )
    finally:
        # A graph read with `as_of` counts no link of a redacted version, and the rewrite
        # is no insert: the graph write is noted here, whatever fails below, so the walks
        # remembered before it are read again. A call that raised is noted too: a mutation
        # ClickHouse registered still runs on the replicas after the wait for it ended in
        # an error.
        graph_write_marks.note_write(org, target.namespace)
    # The key's embedding and chunk rows are per key, not per version: scrub every one
    # whose text is not the live head's, the head read again now (every older one once
    # the key is deleted or its head was scrubbed).
    head_now = await memory_repo.get_by_key_for_write(
        identity, target.memory_key, fresh=True, strong=True
    )
    if head_now is not None and head_now.redacted_at is not None:
        head_now = None
    # The scrub writes no row under the other name, so its head is the one read before.
    live = heads._replace(stored=head_now).by_name()
    records = await _purge_kind_records(
        org, target, [version, *copies], live, kept=kept_records, stated_only=stated_only
    )
    scrubs = await memory_repo.key_derivative_scrubs(
        org,
        target.namespace,
        target.agent,
        target.user_id,
        target.session_id,
        target.memory_key,
        head_live=head_now is not None,
        live_link_inputs=await _live_link_inputs(org, head_now),
        through=through,
        redacted_sha=target.content_sha256,
        live_sha=_live_sha(head_now),
        set_chunks_kept=(
            await _copy_set_chunks(at_key, head_now)
            if restored
            else await _kept_set_chunks(
                org, target.namespace, target.agent, target.user_id, target.memory_key
            )
        ),
    )
    await memory_repo.run_scrubs(scrubs, apply=True)
    if restored:  # a later version's search row of the head's text names what it named
        await memory_repo.reemit_head_terms(at_key, head_now, apply=True)
    _, shared_keys = await _scrub_shared_copies(
        at_key,
        target.content_sha256,
        head_now,
        restored=restored,
        carried=shared_carried,
        bounds=shared_bounds,
        used=shared_used,
        promoted_by=shared_promoted_by,
        kept=shared_kept,
    )
    from server.memory.app.definition_review import redact_candidates

    await redact_candidates(org, target, _drafts_head(target, live), copies)
    await _scrub_profile_derivatives(org, target, profiles, through=through)
    # Drop the link and kind suggestions bound to the redacted version, which quote or
    # paraphrase its text, unless the live head still serves that text (a pin, a touch or
    # a kind adoption copied it there).
    if not _head_holds_text(target, head_now):
        from server.memory.app import link_suggestions

        await link_suggestions.scrub_redacted(
            org, target.namespace, target.memory_key, target.memory_id, target.content_sha256
        )
    from server.memory.store import change_requests

    asked_about = [
        (target.agent, target.user_id, target.session_id, target.memory_key),
        *((p.agent, target.user_id, p.session_id, p.memory_key) for p in profiles),
    ]
    # A request is filed under the name of the head it was refused on, or the target a
    # caller names, so the key's requests are purged under both of its names.
    if not keep_requests:
        await change_requests.purge_keys(
            org,
            naming.key_names(target.namespace),
            asked_about,
            through=requests_through,
            kept=requests_kept,
        )
    # A redacted value may already be quoted in a cached answer (7-day TTL), a precedent
    # (30 days) or a cached code.ask answer. Every row of the org that lists the key is
    # deleted here: windows hold bare keys, a scrubbed profile key may be the only row of a
    # window that quoted the text, and so may a shared copy's key, when the copy was
    # promoted under another key. Which keys a row lists:
    # docs/features/memory/history-and-provenance.md, "Scrubbing history". A failure here
    # is reported, not swallowed: an ADMIN scrub that left the quote in place is not a
    # completed redaction.
    cache_rows = precedent_rows = 0
    quoted = {*shared_keys, *(p.memory_key for p in profiles)} - {target.memory_key}
    # The reply counts the rows of the memory's own namespace, which an ask names by its
    # target: a labelled row is stored in the target's derived shadow.
    ns = naming.target_of(target.namespace)
    for key in [target.memory_key, *sorted(quoted)]:
        cache_rows += await memory_repo.delete_llm_response_cache_by_key(org, key, namespace=ns)
        cache_rows += await memory_repo.delete_code_answers_by_key(org, key, namespace=ns)
        precedent_rows += await memory_repo.delete_ask_precedents_by_key(org, key, namespace=ns)
    # Receivers hear of each version scrubbed, the later copies on the key included,
    # and of the newest one of each profile key built from the memory.
    if announce:
        await webhooks.announce(
            [("memory.redacted", memory_change(target, v)) for v in [version, *copies]]
            + [("memory.redacted", memory_change(p.head, p.newest)) for p in profiles if p.head]
        )
    # A `loom authority migrate` pre-copy holds the version too: the namespace leaves it,
    # to be copied again, redacted, by the next pass. The profiles and the shared copies
    # share the namespace. After the announcement, as it alone needs the copy's Postgres:
    # when it fails, the caller's retry removes it, and receivers already heard.
    from server.core import authority_copy

    if (copy := await authority_copy.marker()) is not None:
        await authority_copy.forget(copy, org, [target.namespace])
    out = MemoryRedactOutput(
        redacted=True,
        redacted_at=now,
        cache_rows_deleted=cache_rows,
        precedent_rows_deleted=precedent_rows,
        records_deleted=records,
    )
    return out, tuple(copies)


def record_schemas(target: HistoryTarget) -> tuple[str, ...]:
    """The record schemas a version of `target` may have a copy in (`schemas_of`)."""
    return schemas_of(target.memory_type, target.tags)


def schemas_of(memory_type: str | None, tags: Sequence[str]) -> tuple[str, ...]:
    """The record schemas a version of a memory typed `memory_type` and tagged `tags` may
    have a copy in: its kind's; a decision's for a row tagged one; every kind's for a
    journal revision whose payload was cleared, which names no type (None); none for any
    other memory."""
    if memory_type is None:
        return tuple(sorted(spec.schema for spec in KINDS.values()))
    if (spec := KINDS.get(memory_type)) is not None:
        return (spec.schema,)
    return (SCHEMA_NAME,) if is_decision(memory_type, tags) else ()


async def _purge_kind_records(
    org: str,
    target: HistoryTarget,
    redacted: list[int],
    heads: Mapping[str, MemoryRow],
    *,
    kept: Collection[str] = (),
    stated_only: bool = False,
) -> int:
    """Delete the typed records of the `redacted` versions of a kind's key (a decision,
    requirement, hypothesis or experiment), the named version and its later copies, and
    of the key's versions an earlier redaction scrubbed (`redaction_lineage.
    records_of_versions`, with `stated_only` those stating their text alone), but those
    `kept` names; returns how many of them the caller's label scope admits by the removal
    entries each carries (`label_scope.kept_rows`) and, under ClickHouse, by its writer's
    newest memory row at the key (`record_query.hidden_records`), as a record read judges
    it and as memory.delete counts: every record goes, served or not.
    The records are read and purged under the target of the version's namespace, where
    every record is stored with the row it was written with: a record carries no label
    that names a namespace (`memory.record.write` refuses one), and a write of a kind's
    or a decision's row is refused a label stored apart (`write._set_fetch_existing`).
    So each is paired with the key's versions under the target alone, and the live head
    stored there keeps the records of its run of copies, served or not. A version stored
    in the shadow is paired with no record, so it changes neither the purge nor the
    count; a redaction of one purges the records that state its text and no text of the
    target's versions. A version of any other memory reads no record table, and a key
    with no record of its writer reads nothing more. A failed read or purge raises: the
    redaction is not reported as made with a record left."""
    import server.memory.store as memory_repo

    schemas = record_schemas(target)
    if not schemas:
        return 0
    home = naming.target_of(target.namespace)
    writer = (target.agent, target.user_id, target.session_id, target.memory_key)
    records = await memory_repo.kind_records((org, home, *writer), schemas)
    if not records:
        return 0
    head = heads.get(home)
    # A key written again takes a new id; the shadow's head names none of the target's.
    memory_ids = sorted({target.memory_id, *([str(head.memory_id)] if head is not None else [])})
    history = await memory_repo.key_versions((org, home, *writer), memory_ids)
    # A version stored in the shadow pairs with no record: its text alone is named.
    apart = target.namespace != home
    named = is_content_hash(target.content_sha256)
    tied = records_of_versions(
        history,
        () if apart else redacted,
        records,
        live=None if head is None else head.version,
        apart_texts=[target.content_sha256] if apart and named else (),
        stated_only=stated_only,
    )
    record_ids = [r for r in tied if r not in kept]
    if not record_ids:
        return 0
    # A record read also judges a record by its writer's newest memory row at the key,
    # whose removals the record may lack; read before the purge, which leaves none to
    # judge. Under Postgres the heads read carry that row's removals already.
    hidden = (
        set()
        if pg.enabled()
        else await record_query.hidden_records(
            org,
            home,
            record_ids,
            schema_name=schemas[0] if len(schemas) == 1 else "",
            memory_keys=[target.memory_key],
        )
    )
    await memory_repo.purge_kind_records(org, home, target.memory_key, record_ids, schemas)
    # A delete moves no write mark: a record read answered before the purge is not reused.
    await namespace_write_marks.bump(org, home, "record")
    gone = set(record_ids) - hidden
    purged = [
        {"namespace": home, "reach_removed": r.reach_removed}
        for r in records
        if r.record_id in gone
    ]
    return len(await label_scope.kept_rows(org, home, purged))


async def quotes_a_redacted_key(org: str, namespace: str, keys: list[str]) -> bool:
    """For code.ask: whether any of `keys` of `namespace` has a redacted version. An
    unreadable stamp counts as one."""
    import server.memory.store as memory_repo

    try:
        return await memory_repo.keys_redacted(org, namespace, keys)
    except Exception as e:  # noqa: BLE001 — unknown: the answer is not cached
        log.debug("code.ask redaction read failed: %s", e)
        return True


async def delete_code_answers_quoting(org: str, keys: list[str]) -> None:
    """Every cached code.ask answer whose memory excerpts held any of `keys`."""
    import server.memory.store as memory_repo

    await memory_repo.delete_code_answers_quoting(org, keys)


@dataclass
class _ProfileScrub:
    """One profile key built from a redacted memory: the newest version built from
    it and the key's head."""

    agent: str
    session_id: str
    memory_key: str
    newest: int
    head: MemoryRow | None = None


async def _profiles_built_from(
    org: str, target: HistoryTarget, memory_id: str, *, gated: bool = True
) -> list[_ProfileScrub]:
    """The user's profile keys with a version built from the memory, each with its
    head; with `gated`, raises 423 LOCKED when a key's lock refuses a delete."""
    import server.memory.store as memory_repo
    from server.memory.domain import lock as _lock

    rows = await memory_repo.profile_keys_built_from(
        org, target.namespace, target.user_id, memory_id
    )
    profiles = [
        _ProfileScrub(str(r["agent"]), str(r["session_id"]), str(r["memory_key"]), int(r["newest"]))
        for r in rows
    ]
    for p in profiles:
        p.head = await memory_repo.get_by_key_for_write(
            memory_repo.Identity(
                org=org,
                namespace=target.namespace,
                agent=p.agent,
                user_id=target.user_id,
                session_id=p.session_id,
            ),
            p.memory_key,
            fresh=True,
            strong=True,
        )
        if gated:
            hidden = await label_scope.hides(org, naming.target_of(target.namespace), p.head)
            _lock.assert_unlocked(p.head, "delete", op="memory.redact", hidden=hidden)
    return profiles


async def _scrub_profile_derivatives(
    org: str, target: HistoryTarget, profiles: list[_ProfileScrub], *, through: int
) -> None:
    """Scrub each listed profile key's derived rows: a model wrote them from the
    redacted text. The caller has scrubbed the versions; the worker rebuilds a
    scrubbed head from the user's current facts."""
    import server.memory.store as memory_repo

    for p in profiles:
        # The head read again now: one folded since without the memory keeps its rows. A
        # scrubbed head keeps no text, so none of the key's derived rows is live then.
        head = await memory_repo.get_by_key_for_write(
            memory_repo.Identity(
                org=org,
                namespace=target.namespace,
                agent=p.agent,
                user_id=target.user_id,
                session_id=p.session_id,
            ),
            p.memory_key,
            fresh=True,
            strong=True,
        )
        if head is not None and (head.version <= p.newest or head.redacted_at is not None):
            head = None
        scrubs = await memory_repo.key_derivative_scrubs(
            org,
            target.namespace,
            p.agent,
            target.user_id,
            p.session_id,
            p.memory_key,
            head_live=head is not None,
            live_link_inputs=await _live_link_inputs(org, head),
            # A dropped head bounds nothing: a fold racing the redaction loses its search
            # row too, and the next fold rebuilds it.
            through=through if head is not None else None,
            live_sha=_live_sha(head),
            set_chunks_kept=await _kept_set_chunks(
                org, target.namespace, p.agent, target.user_id, p.memory_key
            ),
        )
        await memory_repo.run_scrubs(scrubs, apply=True)


async def _scrub_shared_copies(
    key: IdentityKey,
    content_sha256: str,
    head_now: MemoryRow | None,
    *,
    apply: bool = True,
    restored: bool = False,
    carried: Sequence[tuple[str, int, int]] = (),
    bounds: Sequence[tuple[str, int, int]] = (),
    used: set[tuple[str, int]] | None = None,
    named_only: bool = False,
    promoted_by: int | None = None,
    kept: Collection[tuple[str, int]] | None = None,
) -> tuple[bool, set[str]]:
    """Scrub the shared copies promoted from `key` that hold the redacted text, hashed
    `content_sha256`, or that an earlier run scrubbed, and their search rows; return
    whether any of those rows held text, and the copies' keys. Without `apply`, counted and
    left. The namespace's write mark moves once copies are matched, or with `restored`
    (`loom restore-carry` in a restored copy, which serves no answer yet) only when a row
    held text: a second apply writes nothing. `carried` names, by key, version and next
    shared version, the copies the store scrubbed, which a backup that copied the shared
    tables before their promotion holds no row of, and their search rows it may hold: each
    the copy holds no row of is taken as one scrubbed. A copy that `carried` or `bounds`
    (every scrubbed copy of the key the record names, those an earlier call took included)
    names is bounded by the earlier of the store's next version, which a later promotion
    the copy lacks moved, and the copy's, a promotion since the record was written. A copy
    of the text they do not name is left when they name a copy of its key and it is above
    every one, or its version stamp is above `promoted_by` (the redaction's time and the
    clocks' bound, as `next_version` stamps it), and whatever its version when `kept`
    names it, a copy the store holds unscrubbed: one promoted since the store's redaction,
    which it did not scrub. A copy on a key they name no copy of is judged by its stamp
    alone. Every copy that holds the scrubbed value is taken, a promotion of that value as
    a key's own text too: it holds nothing to scrub, and `scrub_shared_copies` leaves the
    search row that serves that value alone. A restored copy may serve an earlier version
    of a copy's key (`newest_shared_versions`), whose search rows stay. `used` gets the
    (key, version) of each copy of `carried` it takes either way.
    With `named_only`, or when `head_now` holds the text, only the copies `carried` names:
    the head stays, and the store's redaction scrubbed those copies whatever a restored
    copy's head holds."""
    import server.memory.store as memory_repo
    from server.memory.store.redaction import SharedCopy, earliest_next_shared, next_shared_after

    if head_now is not None and head_now.content_sha256 == content_sha256:
        if not carried:
            return False, set()
        named_only = True
    org, namespace, source = key[0], key[1], promotion_source(*key)
    copies = await memory_repo.shared_copies(org, namespace, source)
    bound = {(k, v): after for k, v, after in (*bounds, *carried)}
    named = {(k, v) for k, v, _ in carried}
    newest_named: dict[str, int] = {}
    for k, v in bound:
        newest_named[k] = max(newest_named.get(k, 0), v)

    def selected(c: SharedCopy) -> bool:
        if c.value == REDACTED_VALUE:
            return True
        if _content_sha256_of_stored(c.value) != content_sha256:
            return False
        if (c.memory_key, c.version) in bound:
            return True
        if kept is not None and (c.memory_key, c.version) in kept:
            return False  # the store holds it unscrubbed
        # Of the text and not named: a promotion since the store's redaction, which left it,
        # when it is above every copy of its key named or promoted past the redaction. A
        # key with no copy named has none for it to be above.
        newest = newest_named.get(c.memory_key)
        later = newest is not None and c.version > newest
        return not later and (promoted_by is None or c.version <= promoted_by)

    shared = [
        c._replace(
            next_shared_version=earliest_next_shared(
                c.next_shared_version, bound.get((c.memory_key, c.version), 0)
            )
        )
        for c in copies
        if selected(c) and (not named_only or (c.memory_key, c.version) in named)
    ]
    in_copy = {(c.memory_key, c.version) for c in copies}
    if absent := [(k, v, after) for k, v, after in carried if (k, v) not in in_copy]:
        known = await memory_repo.shared_key_versions(org, {(namespace, k) for k, _, _ in absent})
        for k, v, after in absent:
            after = earliest_next_shared(after, next_shared_after(known.get((namespace, k), []), v))
            shared.append(SharedCopy(k, v, after, REDACTED_VALUE))
    if restored and shared:
        serves = await memory_repo.newest_shared_versions(
            org, namespace, {c.memory_key for c in shared}
        )
        shared = [c._replace(newest=serves.get(c.memory_key, 0)) for c in shared]
    if used is not None:
        used.update((c.memory_key, c.version) for c in shared if (c.memory_key, c.version) in named)
    if not shared:
        return False, set()
    held = await memory_repo.scrub_shared_copies(org, namespace, source, shared, apply=apply)
    if apply and (any(held.values()) or not restored):
        # A mutation moves no write mark: an answer from before the scrub is not reused.
        await namespace_write_marks.bump(org, namespace, "memory")
    return any(held.values()), {c.memory_key for c in shared}


async def scrub_recorded_shared(
    key: IdentityKey,
    content_sha256: str,
    *,
    apply: bool,
    carried: Sequence[tuple[str, int, int]],
    bounds: Sequence[tuple[str, int, int]] = (),
    used: set[tuple[str, int]] | None = None,
) -> tuple[bool, set[str]]:
    """For `loom restore-carry`, of a redaction whose version the copy keeps as its head
    while the store's head serves the same text: the shared copies of `key` the record
    names as the store's redaction scrubbed (`carried`), scrubbed under the store's bound
    (`bounds`) whatever the head holds; whether any of their rows held text, and the
    copies' keys, whose cached answers the redaction deleted too. A copy of the text the
    record does not name is left: one promoted after the redaction holds it. Without
    `apply`, counted and left (`_scrub_shared_copies`)."""
    return await _scrub_shared_copies(
        key,
        content_sha256,
        None,
        apply=apply,
        restored=True,
        carried=carried,
        bounds=bounds,
        used=used,
        named_only=True,
    )


async def scrub_absent_version(
    key: IdentityKey,
    memory_id: str,
    content_sha256: str,
    *,
    apply: bool,
    derived: bool = True,
    shared: bool = True,
    suggestions: bool = True,
    operands: bool = True,
    shared_carried: Sequence[tuple[str, int, int]] = (),
    shared_bounds: Sequence[tuple[str, int, int]] = (),
    shared_used: set[tuple[str, int]] | None = None,
    shared_promoted_by: int | None = None,
    shared_kept: Collection[tuple[str, int]] | None = None,
) -> tuple[bool, set[str]]:
    """What `memory.redact` scrubs of a version of `key` by the key or by its text, hashed
    `content_sha256`, rather than by its rows: `loom restore-carry apply` runs it for a
    version a restored copy does not hold, whose backup may have copied other tables after
    the memory tables. Against the key's live head, read again as the redaction reads it:
    with `derived`, the key's search, chunk and code-link rows that hold text that head does
    not, or the version's (`key_derivative_scrubs`), a search row of the head's text that
    names an entity or concept the head does not re-emitted with the head's
    (`reemit_head_terms`), a memory.set chunk judged by the copy's heads
    (`_copy_set_chunks`); with `shared`, the shared copies
    promoted from the key that hold the version's text, and their search rows, those the
    store scrubbed (`shared_carried`, those taken put in `shared_used`) included, each
    under the store's bound (`shared_bounds`), and one promoted past `shared_promoted_by`,
    or one the store holds unscrubbed (`shared_kept`), left, as `_scrub_shared_copies`
    scrubs them; with
    `suggestions`, the link and kind suggestions bound to the version's text; with
    `operands`, the facts stated beside it on the key. Of a text the head holds too, the
    suggestions and the facts stay, and the shared copies but those the record names
    (`named_only`). Without `apply`, counted and left. Returns whether any held
    text, and the keys of the shared copies matched, whose cached answers and precedents the caller
    deletes with the key's own."""
    import server.memory.store as memory_repo
    from server.code.domain.index.repos import require_registry_read
    from server.memory.app import link_suggestions

    org, namespace, agent, user_id, session_id, memory_key = key
    require_registry_read()  # the live head's link inputs read it
    head = await memory_repo.get_by_key_for_write(
        Identity(org=org, namespace=namespace, agent=agent, user_id=user_id, session_id=session_id),
        memory_key,
        fresh=True,
        strong=True,
    )
    if head is not None and head.redacted_at is not None:
        head = None
    found = False
    if operands and not same_text(content_sha256, _live_sha(head)):  # first, as a redaction
        found = bool(await memory_repo.purge_derived_facts(key, content_sha256, apply=apply))
    if derived:
        scrubs = await memory_repo.key_derivative_scrubs(
            org,
            namespace,
            agent,
            user_id,
            session_id,
            memory_key,
            head_live=head is not None,
            live_link_inputs=await _live_link_inputs(org, head),
            through=memory_repo.next_version(),
            redacted_sha=content_sha256,
            live_sha=_live_sha(head),
            set_chunks_kept=await _copy_set_chunks(key, head),
        )
        found = any((await memory_repo.run_scrubs(scrubs, apply=apply)).values()) or found
        found = await memory_repo.reemit_head_terms(key, head, apply=apply) or found
    keys: set[str] = set()
    if shared:
        held, keys = await _scrub_shared_copies(
            key,
            content_sha256,
            head,
            apply=apply,
            restored=True,
            carried=shared_carried,
            bounds=shared_bounds,
            used=shared_used,
            promoted_by=shared_promoted_by,
            kept=shared_kept,
        )
        found = found or held
    if suggestions and content_sha256 != _live_sha(head):
        args = (org, namespace, memory_key, memory_id, content_sha256)
        if await link_suggestions.redacted_held(*args):
            found = True
            if apply:
                await link_suggestions.scrub_redacted(*args)
    return found, keys


async def purge_change_requests(
    key: IdentityKey,
    *,
    apply: bool,
    through: datetime,
    kept: KeptAsks | None = None,
    ch: Any = None,
) -> bool:
    """For `loom restore-carry`, of a redaction of a version of `key` it carries in a
    restored copy that holds no such version, or keeps it as its head: what agents asked to
    change on the memory at `key` by `through`, under either of its names, which
    `memory.redact` deleted by the key, as a request may quote the removed text
    (`change_requests.purge_keys`), less the rows the store holds on it (`kept`, by key).
    Returns whether any is held. Without `apply`, counted and left."""
    from server.memory.store import change_requests

    org, namespace, agent, user_id, session_id, memory_key = key
    asked = [(agent, user_id, session_id, memory_key)]
    names = naming.key_names(namespace)
    bound = {"through": through, "kept": kept, "ch": ch}
    held = await change_requests.held_on_keys(org, names, asked, **bound)
    if held and apply:
        await change_requests.purge_keys(org, names, asked, **bound)
    return held


async def carried_shared_taken(
    key: IdentityKey,
    content_sha256: str,
    head: MemoryRow | None,
    carried: Sequence[tuple[str, int, int]],
) -> set[tuple[str, int]]:
    """For `loom restore-carry`'s dry run: the (key, version) of each copy of `carried`
    that a redaction call of a version of `key` under the head it leaves (`head`) would
    take (`_scrub_shared_copies`, counted and left)."""
    used: set[tuple[str, int]] = set()
    await _scrub_shared_copies(
        key, content_sha256, head, apply=False, restored=True, carried=carried, used=used
    )
    return used


async def _copy_set_chunks(key: IdentityKey, head: MemoryRow | None) -> list[str]:
    """The chunk hashes a restored copy's live heads of the memory key write
    (`set_chunks.copy_heads_chunks`): a memory.set chunk is judged by the heads, as
    `_kept_set_chunks` judges one under Postgres."""
    from server.memory.app.set_chunks import copy_heads_chunks

    return sorted({sha for _, sha in await copy_heads_chunks(key, head)})


def _live_sha(head: MemoryRow | None) -> str:
    return head.content_sha256 if head is not None else ""


async def purge_operands(key: IdentityKey, sha: str, memory_id: str, version: int) -> None:
    """Delete the operands stated beside the text of content hash `sha` at `key` and those
    stored there with no content hash (`redaction.derived_fact_scrub`), and log how many:
    the first write of a scrub of `version` of the memory `memory_id`, so a failure of it
    stamps nothing."""
    import server.memory.store as memory_repo

    facts = await memory_repo.purge_derived_facts(key, sha)
    if facts:
        log.info(
            "memory.redact deleted %d derived facts of memory %s version %d in %s/%s",
            facts,
            memory_id,
            version,
            key[0],
            key[1],
        )


def _head_holds_text(target: HistoryTarget, head: MemoryRow | None) -> bool:
    """Whether the key's live `head` holds the text of the redacted `target`, under
    whichever memory id (`redaction_lineage.same_text`)."""
    return same_text(target.content_sha256, _live_sha(head))


def _drafts_head(target: HistoryTarget, heads: Mapping[str, MemoryRow]) -> MemoryRow | None:
    """The live head `redact_candidates` judges the drafts of `target`'s text by: of the
    key's unredacted heads by the name each is stored under (`KeyHeads.by_name`), the one
    stored under the target, whichever name holds the version; None when there is none.
    Drafts and plans are filed under the target, where every reader of the target lists
    them, so a head in the shadow, served only to its label's readers, spares none: kept
    for it, they would stay listed to every reader of the target while the only live
    version of their text is one those readers are not served. They are scrubbed as with
    no such head, for a reader of the label too, who then loses the drafts of a text the
    shadow's head still serves: what the redaction leaves does not depend on who calls. A
    head stored under the target spares them even when a removal the caller lacks hides
    it from the caller, as for a key that has no shadow: the drafts kept then show that a
    version the caller is not served holds the text."""
    return heads.get(naming.target_of(target.namespace))


async def _kept_set_chunks(
    org: str, namespace: str, agent: str, user_id: str, key: str
) -> list[str] | None:
    """Under Postgres, the chunk hashes the key's live heads write, in any session; None
    on the ClickHouse authority, whose live chunks are the heads'."""
    import server.memory.store as memory_repo
    from server.memory.app.set_chunks import set_chunk_identities
    from server.memory.store import pg_memory

    if not pg.enabled():
        return None
    ident = (namespace, agent, user_id, key)
    heads = (await pg_memory.chunk_heads(org, [ident], servable=False))[0].get(ident, [])
    if not heads:
        return []
    reach = await memory_repo.set_chunk_count(org, namespace, agent, user_id, key)
    return sorted(
        {
            sha
            for value, kind in heads
            for _, sha in set_chunk_identities(value, kind, key, at_least=reach)
        }
    )


async def _live_link_inputs(org: str, head: MemoryRow | None) -> str:
    """The inputs hash a code link made from the live head carries ('' with none)."""
    from server.memory.app.code_link_reads import head_of, inputs_now
    from server.memory.store import code_links

    if head is None:
        return ""
    # in the head shape the link worker hashes, so the two can only agree; where it is stored
    at = code_links.stored_at(head_of(head))
    rows = [
        h
        for h in await code_links.memory_heads(org, [head.memory_id])
        if code_links.stored_at(h) == at
    ]
    return inputs_now(org, rows[0]) if rows else ""


async def _guarded_heads(org: str, namespace: str, keys: list[str]) -> dict[str, MemoryRow]:
    """The live rows under `keys` in a curated doc's identity, where the namespace's
    protection judges the call; none is read elsewhere."""
    import server.memory.store as memory_repo

    if not await protection_gate.of(org, namespace):
        return {}
    heads = await memory_repo.memory_rows_by_identity_keys(
        [(org, namespace, "-", "-", "-", key) for key in keys], sequential=True
    )
    return {head.memory_key: head for head in heads.values()}


def _refuse_new_text(head: MemoryRow | None, text: str) -> None:
    """Refuse another text over a guarded head a person stands behind, before the write,
    which answers a pin as `rejected_pinned`."""
    held = protection.held_by(head)
    if held and sha256_value(text) != trust.row_content_sha256(head):
        protection_gate.count_skipped("text")
        raise protection.refusal(head, held, "text")


async def handle_memory_import_curated(
    input: MemoryImportCuratedInput,
) -> MemoryImportCuratedOutput:
    """Split a curated markdown doc into sections, write each via
    handle_memory_set, returning per-section verdicts.

    The caller chose to import this doc, so we don't queue candidates for
    review — but check_on_commit still fires, so a section contradicting a
    pinned memory is rejected per-row.
    """
    from server.memory.app.write import handle_memory_set

    sections = _split_curated_doc(input.content, input.heading_level)
    rows: list[MemoryImportCuratedRow] = []
    protected: list[str] = []
    guarded = await _guarded_heads(
        input.org, input.namespace, [_slugify_for_memory_key(heading) for heading, _ in sections]
    )
    written = merged = rejected = skipped = 0

    source_uri = (input.source_uri or "").strip() or CURATED_DOC_UNNAMED
    base_tags = ["source-kind:curated_doc"] + list(input.extra_tags)

    for heading, body in sections:
        if not body.strip():
            rows.append(
                MemoryImportCuratedRow(
                    memory_key=_slugify_for_memory_key(heading),
                    section_heading=heading,
                    bytes_written=0,
                    verdict="skipped",
                    rejection_reason="empty section body",
                )
            )
            skipped += 1
            continue

        memory_key = _slugify_for_memory_key(heading)
        set_input = MemorySetInput(
            org=input.org,
            namespace=input.namespace,
            agent="-",
            user_id="-",
            session_id="-",
            memory_key=memory_key,
            memory_type="semantic",
            value=body,
            tags=base_tags + [f"section:{heading[:80]}"],
            confidence=1.0,
            source_trace=f"curated_doc://{source_uri}#{heading}",
            wait_for_verdict=True,  # a section is counted by whether it deduped
        )
        set_input._kind_row = is_kind_row(set_input.memory_type, set_input.tags)

        try:
            _refuse_new_text(guarded.get(memory_key), body)
            with protection.unanswered():
                result = await handle_memory_set(set_input)
        except (ChecksRequiredError, protection.MemoryProtectedError) as e:
            # The other sections are still written; this one waits for the suite's results, or
            # for a person.
            unchecked = isinstance(e, ChecksRequiredError)
            if not unchecked:
                protected.append(memory_key)
            rows.append(
                MemoryImportCuratedRow(
                    memory_key=memory_key,
                    section_heading=heading,
                    bytes_written=0,
                    verdict="rejected_checks_required" if unchecked else "rejected_protected",
                    rejection_reason=e.message,
                )
            )
            rejected += 1
            continue
        except QuotaExceededError as e:
            # Each later new key is refused the same way; revisions of live keys go on.
            rows.append(
                MemoryImportCuratedRow(
                    memory_key=memory_key,
                    section_heading=heading,
                    bytes_written=0,
                    verdict="rejected_quota",
                    rejection_reason=caller_text(e),
                )
            )
            rejected += 1
            continue
        except HTTPException as e:
            detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
            code = (detail or {}).get("code") if isinstance(detail, dict) else None
            if code == "PINNED_CONFLICT":
                rows.append(
                    MemoryImportCuratedRow(
                        memory_key=memory_key,
                        section_heading=heading,
                        bytes_written=0,
                        verdict="rejected_pinned",
                        rejection_reason=(
                            (detail or {}).get("message", "") if isinstance(detail, dict) else ""
                        ),
                        pinned_blocker_id=(
                            (detail or {}).get("pinned_blocker_id")
                            if isinstance(detail, dict)
                            else None
                        ),
                    )
                )
                rejected += 1
                continue
            # Any other failure: report skipped rather than abort the import.
            rows.append(
                MemoryImportCuratedRow(
                    memory_key=memory_key,
                    section_heading=heading,
                    bytes_written=0,
                    verdict="skipped",
                    rejection_reason=f"{code or 'ERROR'}: {(detail or {}).get('message', '')[:200] if isinstance(detail, dict) else str(detail)[:200]}",  # noqa: E501
                )
            )
            skipped += 1
            continue

        # duplicate_of set means the write deduped onto an existing memory;
        # there's no separate "merged" signal, so dedup counts as merged.
        if result.duplicate_of:
            verdict = "duplicate"
            merged += 1
        else:
            verdict = "written"
            written += 1
        rows.append(
            MemoryImportCuratedRow(
                memory_key=memory_key,
                section_heading=heading,
                bytes_written=len(body),
                verdict=verdict,
            )
        )

    return MemoryImportCuratedOutput(
        rows=rows,
        written=written,
        merged=merged,
        rejected=rejected,
        skipped=skipped,
        skipped_protected=protected,
    )


def _version_time(version: Any) -> Any:
    """A version's write time: versions are epoch nanoseconds (`time.time_ns()`); anything
    outside a sane range is None."""
    from server.memory.store.rows import version_time

    try:
        ns = int(version)
    except (TypeError, ValueError):
        return None
    if not 10**18 <= ns < 4 * 10**18:  # 2001..2096
        return None
    return version_time(ns)
