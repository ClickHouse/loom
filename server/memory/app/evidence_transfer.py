"""Handlers for memory.export_evidence / memory.import_evidence.

Export pages `loom.memory_chunks` (with the chunk provenance links per chunk, in either
link layout: per chunk, or compact per session), `loom.session_summaries` or
`loom.operator_edges` for one whole namespace without embeddings: a request bound below
the namespace is refused. A chunk, a digest or a typed link follows the rows it names: one
of a row the caller does not read is left out, and so is a chunk's link to such a row
(`hidden_keys`, `withheld_writer_keys`) and a typed link to a session digest the export
leaves out (`link_ends.judged_ends`). A page reads on past the items it leaves out until
it holds `limit` items or the listing ends, and its cursor names the last item it serves
(`filled_pages.filled`), so nothing in a page tells of an item left out. The run's record
takes what a page serves: each chunk with its row's label columns, a digest as a row of
the namespace, and a typed link as a row of the namespace beside the rows read at its
ends (`judged_ends`), whose writer may have drawn its explanation from them.
Import re-embeds with the server's embedder and inserts the rows under the
importing identity, so the chunk leg — which filters on `embedding_model` —
sees them on the next search. Same row shapes as the extraction pipeline's
own writers (`write_memory_chunks`, `_insert_session_summary`).
Each exported item names the class of its text (`okf_evidence.evidence_class`), and the
bundle carries no fence marker. An import ignores the class an item names: it stores every
chunk as `imported`, under a source that reads as imported (`okf_evidence.imported_trace`),
and writes a digest only where it repeats its source rows exactly (`summary_sources`).
The chunks of a call take the label of what its runs read (`_chunk_label`), so chunks a run
exported from a restricted namespace come back stored for that namespace's readers alone;
a digest is served only to a reader of every row it repeats, and takes none."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime
from typing import Any, Final, Literal

import server.memory.store as memory_repo
from server.auth import machines
from server.core import audit_label, instances, label_scope, per_item_scope, request_work
from server.core.background import gather_or_cancel
from server.core.ch import get_client
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.errors import AuthInsufficientError, CursorInvalidError
from server.core.naming import is_shadow, named
from server.embedding.documents import document_vectors
from server.identity.app.request_scope import request_narrowed
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_evidence_transfer import (
    EvidenceChunk,
    EvidenceDigest,
    EvidenceEdge,
    MemoryExportEvidenceInput,
    MemoryExportEvidenceOutput,
    MemoryImportEvidenceInput,
    MemoryImportEvidenceOutput,
)
from server.memory.app import labels
from server.memory.app.chunk_links import ChunkAddress, LinkAddress
from server.memory.app.filled_pages import filled
from server.memory.app.link_ends import judged_ends
from server.memory.app.provenance import writer_actor
from server.memory.app.read_receipts import note_served_rows
from server.memory.app.sensitive_passages import embed_plain
from server.memory.domain.labels import LabelSet
from server.memory.domain.okf_evidence import (
    COPIED_EVIDENCE,
    evidence_class,
    evidence_is_high,
    evidence_keys,
    imported_trace,
)
from server.memory.domain.sensitivity import joined_overlaps_high
from server.memory.store.reads import HiddenKeys, WriterKey
from server.observability import audit as _audit
from server.observability import degradations

log = logging.getLogger(__name__)

IMPORT_EVIDENCE: Final = "memory.import_evidence"
# Chunk text drawn from per-item reads (`labels.refuse_drawn_from_items`): an imported chunk
# is served to every reader its label admits, never through an item's access list.
IMPORT_FROM_ITEMS_TEXT: Final = (
    "These chunks draw on restricted documents this writer read, each served through its "
    "own access list, and an imported chunk is served to every reader its label admits; "
    "nothing was written. Save the text with memory.set, which serves it only to readers "
    "those documents admit, or import from a run that read none once this writer's reads "
    "of them have left labels_token_run_window_s."
)


def _encode_cursor(*parts: str | int) -> str:
    """A page's cursor: a chunk's address, or a link's `(from_key,
    to_key, relation)`."""
    raw = json.dumps(list(parts)).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> ChunkAddress | None:
    if not cursor:
        return None
    try:
        pad = "=" * (-len(cursor) % 4)
        parts = json.loads(base64.urlsafe_b64decode(cursor + pad).decode())
        if not isinstance(parts, list):
            raise ValueError
        sid, idx, owner, sha = parts
        return str(sid), int(idx), str(owner), str(sha)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        # Returning page one can keep a client paging forever across different builds.
        raise CursorInvalidError(
            "The chunk cursor is invalid on this server. Please restart the export.",
            field="cursor",
        ) from exc


def _text(v: Any) -> str:
    """FixedString columns (content_sha256) arrive as bytes from the driver."""
    if v is None:
        return ""
    if isinstance(v, bytes | bytearray):
        return bytes(v).decode("utf-8", "replace").rstrip("\x00")
    return str(v)


async def _embed_all(embedder: Any, texts: list[str]) -> list[list[float]]:
    """One validated document vector for each imported text."""
    return await document_vectors(embedder, texts, path="memory")


def _iso(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.replace(microsecond=0).isoformat()
    return str(v)


def _decode_edge_cursor(cursor: str) -> tuple[str, str, str] | None:
    if not cursor:
        return None
    try:
        pad = "=" * (-len(cursor) % 4)
        a, b, c = json.loads(base64.urlsafe_b64decode(cursor + pad).decode())
        return str(a), str(b), str(c)
    except Exception as exc:  # noqa: BLE001 — a bad cursor restarts the page, not the request
        degradations.partial("memory.export_evidence", "cursor_reset", exc)
        return None


# The columns of a link that name the keys at its ends.
_ENDS: Final = ("from_key", "to_key")


def _edge_at(row: dict[str, Any]) -> tuple[str, str, str]:
    return str(row["from_key"]), str(row["to_key"]), str(row["relation"])


async def _export_edges(input: MemoryExportEvidenceInput) -> MemoryExportEvidenceOutput:
    """`kind: edges`: the namespace's live typed links, one per edge whatever its authors,
    paged by edge `(from_key, to_key, relation)`. With `own`, the links the caller's own
    author row holds live, which the answer says it lists."""
    from server.auth.context import caller_in
    from server.memory.store import operator_edges as operator_edges_repo

    author = caller_in(input.org) if input.own else None
    # The label scope the ends are judged under (`judged_ends`), taken before any link is
    # read: what it counts as left out is then the same whether or not a page holds a link.
    await label_scope.scope(input.org, [input.namespace])
    ends_read: dict[str, list[dict[str, Any]]] = {}

    async def read(after: tuple[str, str, str] | None, size: int) -> list[dict[str, Any]]:
        return await operator_edges_repo.list_live(
            input.org, input.namespace, limit=size, after=after, author=author
        )

    async def serve(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # A link follows the items at its ends: one that names a row the caller does not
        # read, or a session digest the export leaves out, is left out.
        ends = await judged_ends(
            input.org,
            input.namespace,
            {str(r[end]) for r in rows for end in _ENDS},
            scope=WHOLE_NAMESPACE,
        )
        ends_read.update(ends.read)
        return [r for r in rows if not any(str(r[end]) in ends.unserved for end in _ENDS)]

    rows, last = await filled(
        read,
        serve,
        _edge_at,
        _decode_edge_cursor(input.cursor),
        input.limit,
        op="memory.export_evidence",
    )
    # The run's record takes a served link as a row of the namespace, beside the rows read
    # at its ends, from which its writer may have drawn its explanation.
    if rows:
        request_work.note_served(input.namespace)
    served_ends = {str(r[end]) for r in rows for end in _ENDS}
    note_served_rows(row for end in served_ends for row in ends_read.get(end, ()))
    edges = [
        EvidenceEdge(
            from_key=str(r["from_key"]),
            to_key=str(r["to_key"]),
            relation=str(r["relation"]),
            confidence=float(r.get("confidence") or 1.0),
            explanation=str(r.get("explanation") or ""),
            created_at=_iso(r.get("created_at")),
            # The table keeps no class of the text a link's writer gave it.
            source_class=COPIED_EVIDENCE,
        )
        for r in rows
    ]
    return MemoryExportEvidenceOutput(
        edges=edges,
        has_more=last is not None,
        next_cursor=_encode_cursor(*last) if last else "",
        own=input.own,
    )


async def handle_memory_export_evidence(
    input: MemoryExportEvidenceInput,
) -> MemoryExportEvidenceOutput:
    """The memory.export_evidence op: `_export_evidence`, whose answer counts the per-item
    rows its label scopes leave out (`per_item_scope.counting_rows`)."""
    with per_item_scope.counting_rows():
        return await _export_evidence(input)


async def _export_evidence(input: MemoryExportEvidenceInput) -> MemoryExportEvidenceOutput:
    if request_narrowed():
        # The transports refuse it first (`read_scope.honours_read_scope`): none of its reads
        # keeps its answer inside a scope bound below the namespace.
        raise AuthInsufficientError(
            "memory.export_evidence reads the whole namespace; call it with a "
            "namespace-scoped token"
        )
    if input.kind == "edges":
        return await _export_edges(input)
    params: dict[str, Any] = {"org": input.org}
    where = ["org = {org:String}", "tombstoned_at IS NULL"]
    if named(input.session_id):
        where.append("session_id = {sid:String}")
        params["sid"] = input.session_id
    if input.kind == "chunks":
        return await _export_chunks(input, [await _chunk_names(input, params), *where], params)

    from server.memory.store.summary_pages import verified_summary_page

    # The digests hold no label column: they take the namespace's names alone, and follow
    # the rows they repeat (`verified_summary_page`).
    key = label_scope.key_sql(await label_scope.scope(input.org, [input.namespace]), params)
    rows = await verified_summary_page(
        get_client(),
        org=input.org,
        namespace=input.namespace,
        where=" AND ".join([key, *where]),
        params=params,
        limit=input.limit,
        order="session",
    )
    digests = [
        EvidenceDigest(
            session_id=str(r["session_id"]),
            summary_text=str(r.get("summary_text") or ""),
            agent=str(r.get("agent") or "-"),
            user_id=str(r.get("user_id") or "-"),
            key_facts=[str(k) for k in (r.get("key_facts") or [])],
            derived_from=[str(k) for k in (r.get("derived_from") or [])],
            valid_at=_iso(r.get("valid_at")),
            created_at=_iso(r.get("created_at")),
        )
        for r in rows[: input.limit]
    ]
    kept = await _exported(input, digests)
    if kept:
        # A digest stands on rows of the namespace alone and holds no label column.
        request_work.note_served(input.namespace)
    return MemoryExportEvidenceOutput(
        digests=kept, has_more=len(rows) > input.limit, held_high=len(digests) - len(kept)
    )


def _chunk_at(row: dict[str, Any]) -> ChunkAddress:
    return (
        str(row["session_id"]),
        int(row["chunk_index"]),
        str(row["import_user_id"]),
        _text(row.get("content_sha256")),
    )


# A chunk's position under the name it is stored in: its namespace, session and index.
type Position = tuple[str, str, int]


def _position(row: dict[str, Any]) -> Position:
    return str(row["namespace"]), str(row["session_id"]), int(row["chunk_index"])


def _link_at(row: dict[str, Any]) -> LinkAddress:
    """The links a chunk is exported with, read under the name it is stored in: a labelled
    chunk's in the derived shadow. Which links name it depends on that name and its bound
    importer alone. A chunk bound to an importer is named by its hash. A chunk with no user
    in the target is named with every link at its position, even across edits: each is
    one of the namespace's own rows. One in the shadow is named by its hash, since a
    position there holds the links of chunks under label sets the caller's read may not
    admit. The link table keeps one row per position and key for a chunk with no user,
    carrying the hash of its last writer (`loom.memory_chunk_sources`' sort key), so a
    chunk in the shadow is exported without the keys a newer chunk at its position shares:
    an edited re-import's older copy loses the keys its newer copy shares."""
    session, index, owner, sha = _chunk_at(row)
    ns = str(row["namespace"])
    return ns, session, index, owner, sha if owner or is_shadow(ns) else ""


def _held_at(row: dict[str, Any], admitted: dict[Position, set[str]]) -> list[LinkAddress]:
    """The links that hold a chunk back: those it is named with (`_link_at`), and for a
    chunk with no user in the shadow, those of each chunk with no user the caller admits at
    its position (`admitted`, by hash). A key a newer chunk shares with it is stored with
    the newer chunk's hash alone, and still holds it; a link of a chunk the caller does not
    admit holds nothing."""
    at = _link_at(row)
    ns, session, index, owner, sha = at
    if owner or not is_shadow(ns):
        return [at]
    return [
        (ns, session, index, "", h) for h in sorted(admitted.get(_position(row), set()) | {sha})
    ]


async def _chunk_names(input: MemoryExportEvidenceInput, params: dict[str, Any]) -> str:
    """The label condition of an export's chunk page under the rows the request serves,
    taken before any page is read, so the count of what they leave out does not depend on
    whether a page holds a chunk. It is rendered for the chunk table, whose own-row term
    finds a chunk's writer on the memory row it is cut from (`label_scope.OWN_ACTOR_KEYS`):
    under `own`, of a set that carries items, it reads only the chunks of the caller's own
    live rows, so no other writer's chunk of one is read to be left out."""
    label = await label_scope.scope(input.org, [input.namespace])
    return label_scope.namespaces_sql(label, params, table="loom.memory_chunks")


async def _export_chunks(
    input: MemoryExportEvidenceInput, where: list[str], params: dict[str, Any]
) -> MemoryExportEvidenceOutput:
    """`kind: chunks`: the live chunks `where` admits, paged by session, index, importer and hash,
    each with its links to the keys the caller reads a row of, read under the name the chunk
    is stored in (a labelled chunk's in the derived shadow)."""
    from server.memory.app.chunk_links import chunk_memory_keys

    ch = get_client()
    links: dict[LinkAddress, list[str]] = {}
    admitted: dict[Position, set[str]] = {}
    hidden: set[str] = set()

    async def read_chunks(after: ChunkAddress | None, size: int) -> list[dict[str, Any]]:
        clauses, bound = list(where), {**params, "lim": size}
        if after is not None:
            clauses.append(
                "(session_id, chunk_index, import_user_id, toString(content_sha256)) > "
                "({c_sid:String}, {c_idx:UInt32}, {c_owner:String}, {c_sha:String})"
            )
            bound.update(c_sid=after[0], c_idx=after[1], c_owner=after[2], c_sha=after[3])
        return await ch.query_all(
            f"""
            SELECT session_id, chunk_index, import_user_id, content_sha256, content, agent, user_id,
                   parent_memory_key, line_start, line_end, created_at, source_url, embedding_dim,
                   namespace, label_set_id, reach_removed
            FROM loom.memory_chunks FINAL
            WHERE {" AND ".join(clauses)}
            ORDER BY session_id ASC, chunk_index ASC, import_user_id ASC,
                     toString(content_sha256) ASC
            LIMIT {{lim:UInt32}}
            """,
            params=bound,
        )

    async def read_admitted(rows: list[dict[str, Any]]) -> None:
        # The hashes of the chunks with no user the caller admits at the shadow positions of
        # `rows`, under the page's own condition (`_held_at`).
        apart = [r for r in rows if not r["import_user_id"] and is_shadow(str(r["namespace"]))]
        if not apart:
            return
        found = await ch.query_all(
            f"""
            SELECT namespace, session_id, chunk_index, toString(content_sha256) AS sha
            FROM loom.memory_chunks FINAL
            WHERE {" AND ".join(where)} AND import_user_id = ''
              AND namespace IN {{apart_names:Array(String)}}
              AND session_id IN {{apart_sessions:Array(String)}}
            """,
            params={
                **params,
                "apart_names": sorted({str(r["namespace"]) for r in apart}),
                "apart_sessions": sorted({str(r["session_id"]) for r in apart}),
            },
        )
        for r in found:
            admitted.setdefault(_position(r), set()).add(str(r["sha"]))

    async def serve(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # A chunk follows the row it was cut from, its parent key at its writer: it is left
        # out when the caller reads no row of that key or does not read one of its writer's
        # rows of it, and its link to a key the caller reads no row of is dropped.
        await read_admitted(rows)
        at = [a for r in rows for a in (_link_at(r), *_held_at(r, admitted))]
        found = await chunk_memory_keys(ch, org=input.org, chunks=at)
        links.update(found)
        parents = [_parent(r) for r in rows]
        named_keys = {p.memory_key for p in parents} | {k for v in found.values() for k in v}
        # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
        reads: tuple[Awaitable[Any], ...] = (
            memory_repo.hidden_keys(input.org, input.namespace, named_keys - {""}),
            memory_repo.withheld_writer_keys(
                input.org, input.namespace, {p for p in parents if p.memory_key}
            ),
        )
        keys: HiddenKeys
        withheld: set[WriterKey]
        keys, withheld = await gather_or_cancel(*reads)
        hidden.update(keys.hidden)
        return [
            r
            for r, parent in zip(rows, parents, strict=True)
            if parent.memory_key not in keys.hidden and parent not in withheld
        ]

    shown, last = await filled(
        read_chunks,
        serve,
        _chunk_at,
        _decode_cursor(input.cursor),
        input.limit,
        op="memory.export_evidence",
    )
    chunks = [
        EvidenceChunk(
            session_id=str(r["session_id"]),
            chunk_index=int(r["chunk_index"]),
            content=_text(r.get("content")),
            content_sha256=_text(r.get("content_sha256")),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or "-"),
            parent_memory_key=str(r.get("parent_memory_key") or ""),
            memory_keys=links.get(_link_at(r), []),
            line_start=int(r.get("line_start") or 0),
            line_end=int(r.get("line_end") or 0),
            created_at=_iso(r.get("created_at")),
            source_url=str(r.get("source_url") or ""),
        )
        for r in shown
    ]
    # A chunk stored without a vector holds a high shape, or the head or tail of one cut at
    # a chunk boundary, which its own text does not show.
    kept = await _exported(
        input,
        chunks,
        [int(r.get("embedding_dim") or 0) == 0 for r in shown],
        hidden,
        [[k for a in _held_at(r, admitted) for k in links.get(a, [])] for r in shown],
    )
    # The run's record takes each chunk served with the label columns of its own row.
    served = {id(c) for c in kept}
    note_served_rows(r for r, c in zip(shown, chunks, strict=True) if id(c) in served)
    return MemoryExportEvidenceOutput(
        chunks=kept,
        has_more=last is not None,
        next_cursor=_encode_cursor(*last) if last else "",
        held_high=len(chunks) - len(kept),
    )


def _parent(row: dict[str, Any]) -> WriterKey:
    """The row a chunk was cut from: its parent key at its writer, '' when it names none."""
    return WriterKey(
        str(row.get("agent") or ""),
        str(row.get("user_id") or "-"),
        str(row.get("parent_memory_key") or ""),
    )


def _trace(item: Any) -> str:
    """The source trace an item's class reads: a chunk's `source_url`; a digest has none."""
    return item.source_url if isinstance(item, EvidenceChunk) else ""


async def _exported(
    input: MemoryExportEvidenceInput,
    items: list[Any],
    stored_held: list[bool] | None = None,
    hidden: Collection[str] = frozenset(),
    held_by: list[list[str]] | None = None,
) -> list[Any]:
    """The `items` that are exported, each naming its class (`okf_evidence.evidence_class`):
    all but those `okf_evidence.evidence_is_high` keeps back, given which of their linked
    keys were ever 'high', and those `stored_held` marks (a chunk stored without a vector),
    from one read of their linked keys (`evidence_marks`). With `include_high` every item is
    exported, and each one that would have been kept back is audited as a key read of a
    'high' row is. A chunk is held back by every key it is linked to, `hidden` (keys the
    caller reads no row of) included, and by each key `held_by` names for it (`_held_at`),
    and then names, in the answer and its audit row, only the others."""
    if not items:
        return items
    more = held_by or [[] for _ in items]
    linked = [
        k for item, own in zip(items, more, strict=True) for k in (*evidence_keys(item), *own)
    ]
    marks = await memory_repo.evidence_marks(input.org, input.namespace, [k for k in linked if k])
    for item in items:
        item.source_class = evidence_class(item, marks.own, _trace(item))
    marked = stored_held or [False] * len(items)
    held = [
        h or evidence_is_high(item, marks.high) or not marks.high.isdisjoint(own)
        for item, h, own in zip(items, marked, more, strict=True)
    ]
    if hidden:
        # Named with the keys the caller reads, once every key has judged it: a chunk whose
        # parent key is hidden is already left out.
        for item in items:
            item.memory_keys = [k for k in item.memory_keys if k not in hidden]
    if not input.include_high:
        return [item for item, h in zip(items, held, strict=True) if not h]
    await _audit.emit_many(
        "memory.sensitive_read",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor("-"),
        subjects=[
            {
                "kind": input.kind,
                "session_id": item.session_id,
                **({"chunk_index": item.chunk_index} if input.kind == "chunks" else {}),
                "memory_keys": _audited_keys(item, own, hidden, marks.high),
            }
            for item, h, own in zip(items, held, more, strict=True)
            if h
        ],
    )
    return items


def _audited_keys(
    item: Any, held_by: list[str], hidden: Collection[str], high: Collection[str]
) -> list[str]:
    """The keys an audit row of a held item names: those it is exported with, then those
    of `held_by` that hold it back (`high`) and that the caller reads a row of."""
    named = [k for k in evidence_keys(item) if k]
    extra = [k for k in dict.fromkeys(held_by) if k in high and k not in hidden]
    return named + [k for k in extra if k not in named]


def _importer_user(input: MemoryImportEvidenceInput) -> str | None:
    """The user an import stamps on every chunk, or None to keep each exported
    chunk's own: the request's user when it names one, else the user its token
    is pinned to (read_user_id) — a pinned token never writes another user's
    rows. A request naming a user other than its token's pin is refused, as a
    read under that token is."""
    from server.auth.context import current_auth
    from server.identity.domain.read_scope import resolve_read_filters

    return resolve_read_filters(
        requested="namespace", user_id=input.user_id, session_id=None, auth=current_auth()
    ).user_id


async def _refused(
    input: MemoryImportEvidenceInput,
    kind: str,
    session_id: str,
    texts: list[str],
    out: MemoryImportEvidenceOutput,
) -> bool:
    """Refuse (blacklist), as memory.bulk_set: a matching item is dropped, its pattern's hit
    counted and logged, and the rest of the batch is written. Every text the row stores is
    checked, so a pattern cannot ride in through an imported chunk or digest."""
    from server.memory.app.blacklist_guard import find_match, note_hit

    for text in texts:
        hit = await find_match(org=input.org, namespace=input.namespace, value=text)
        if hit is not None:
            if not hit.pattern_id:  # too long for this request's regexes, not a match
                out.unchecked += 1
            await note_hit(hit.pattern_id)
            log.warning(
                "import_evidence dropped %s %s session=%r pattern=%s scope=%s",
                "blacklisted" if hit.pattern_id else "unchecked",
                kind,
                session_id,
                hit.pattern_id,
                hit.scope,
            )
            return True
    return False


async def _without_forgotten[T](
    input: MemoryImportEvidenceInput,
    kind: Literal["chunks", "digests"],
    items: list[T],
    policy: list[list[dict[str, Any]]],
    name: Callable[[T], str],
    out: MemoryImportEvidenceOutput,
) -> list[T]:
    """The `items` none of whose rows in `policy` holds a text a previous deletion refuses
    (`refusals.refused_rows`): an item's row, and for a chunk stored in the derived shadow
    the same row under the target (`refusals.raw_content_policy_rows`). A deletion
    is a decision, as a blacklist pattern is: an item that holds one is dropped, counted in
    `skipped` and named by `name` in `forgotten_chunks` or `forgotten_digests`, as `kind`
    says, and the rest of the call is written. The insert's fence still checks what is
    written. An unfinished erasure that may reach the call fails it here, whatever the
    items: the insert reads the policy only for a chunk and for a digest with complete
    source proof."""
    from server.memory.store import refusals

    # Each policy row with the position of the item it checks.
    owners = [at for at, own in enumerate(policy) for _ in own]
    flat = [row for own in policy for row in own]
    found = await refusals.refused_rows(get_client(), flat) if flat else []
    refused = {owners[n] for n in found}
    kept = [item for at, item in enumerate(items) if at not in refused]
    gone = [item for at, item in enumerate(items) if at in refused]
    if gone:
        names = [name(item) for item in gone]
        out.skipped += len(gone)
        (out.forgotten_chunks if kind == "chunks" else out.forgotten_digests).extend(names)
        # The ids of the items, never their text.
        log.info(
            "memory.import_evidence: %d %s refused by a previous deletion left out for %s/%s: %s",
            len(gone),
            kind,
            input.org,
            input.namespace,
            names,
        )
    return kept


def _sendable(input: MemoryImportEvidenceInput) -> list[EvidenceChunk]:
    """The chunks of the call that may be written: those with content and a session."""
    return [c for c in input.chunks if c.content.strip() and c.session_id]


async def _chunk_label(
    input: MemoryImportEvidenceInput, chunks: list[EvidenceChunk], user: str | None
) -> tuple[LabelSet, str | None]:
    """The label every chunk of the call is stored with, and the user each is stored under
    (None: each chunk's own), computed before any chunk is checked or written, as an ingest
    write's label is (`labels.Declared.implicit_empty`). The bundle names no label and the
    request declares none, so what the request's run, the runs it continues and a bot's
    token run read label it: a chunk a run read from a restricted namespace, as
    memory.export_evidence serves it, is stored under that namespace's label, and a call
    whose runs read nothing stores content from outside Loom, never refused
    `derivation_required`. Text per-item reads attribute is refused 422
    `derived_from_mirror` (`labels.refuse_drawn_from_items`). A label with a person entry
    stores `chunks` as that person's (`labels.person_user`), refused 422
    `person_entry_user` when the import, or a chunk of an import that names no user, names
    another. 503 `derivation_pending` when a record or the label state cannot be read, and
    the other refusals of `labels.label_for_write`."""
    ctx = labels.WriteContext.current(
        input.org, input.namespace, IMPORT_EVIDENCE, user_id=user or "-"
    )
    with labels.one_call():
        await labels.refuse_drawn_from_items(ctx, IMPORT_FROM_ITEMS_TEXT)
        label = await labels.label_for_write(ctx, labels.Declared.implicit_empty())
        if not label.person:
            return label, user
        asked = sorted({user} if user is not None else {c.user_id or "-" for c in chunks})
        handles = {await labels.person_user(ctx, label, a) for a in asked}
    # One person per label: each name it admits is that person's one handle.
    return label, handles.pop()


async def _refuse_unbound_apart(
    label: LabelSet, chunks: list[EvidenceChunk], user: str | None
) -> None:
    """503 `rollout_incomplete`, before anything is stored, for a call that would store a
    chunk with no user in the target's derived shadow (`label.stored_apart`) while a live
    replica is older than `label_scope.IMPORT_CHUNKS_MIGRATION`: that replica's user erasure
    matches such a chunk, and its links, under the shadow's name alone, so it would leave
    one whose parent row lies in the target and pass its census. A user-bound chunk is
    erased by its user on every build, and a chunk stored in the target is matched there."""
    if not label.stored_apart or all(named(user or c.user_id or "-") for c in chunks):
        return
    if not await instances.fleet_at_cached(label_scope.IMPORT_CHUNKS_MIGRATION):
        raise machines.rollout_refusal(stored_nothing=True)


def _chunk_row(
    input: MemoryImportEvidenceInput,
    c: EvidenceChunk,
    user: str | None,
    label: LabelSet,
    model: str,
    now: datetime,
) -> dict[str, Any]:
    """The `loom.memory_chunks` row of an imported chunk, before its vector: in the target,
    or its derived shadow for a `label` that names a namespace or a person, with the
    label's set id and removals (`labels.store_namespace`, `label_columns`). It stores the
    class of copied evidence, so memory.ask judges it by its parent's read alone
    (`probation.chunk_held_by_row`)."""
    owner = user or c.user_id or "-"
    return {
        "org": input.org,
        "namespace": labels.store_namespace(input.namespace, label),
        "agent": input.agent,
        "user_id": owner,
        "import_user_id": named(owner) or "",
        "session_id": c.session_id,
        "chunk_index": int(c.chunk_index),
        "content_sha256": hashlib.sha256(c.content.encode("utf-8")).hexdigest(),
        "content": c.content,
        "embedding": [],
        "embedding_model": model,
        "embedding_dim": 0,
        "parent_memory_key": c.parent_memory_key or (c.memory_keys[0] if c.memory_keys else ""),
        "line_start": int(c.line_start or 0),
        "line_end": int(c.line_end or 0),
        "source_url": imported_trace(c.source_url or input.source_trace),
        "source_class": COPIED_EVIDENCE,
        "created_at": now,
        "tombstoned_at": None,
        **label_scope.carried(labels.label_columns(label), label_scope.DEPENDENT_COLUMNS),
    }


async def _read_hold(chunks: list[EvidenceChunk]) -> list[bool]:
    """For each chunk, whether it is written without a vector: it reads as high, or holds
    part of a key cut at its boundary with the next chunk of its session
    (`joined_overlaps_high`)."""
    if not chunks:
        return []

    def scan() -> list[bool]:
        # Keep the session check when a pin joins several file users. Also check
        # each user's stream, where a different user's edit cannot break a join.
        held = joined_overlaps_high([(c.session_id, c.chunk_index, c.content) for c in chunks])
        if len({c.user_id for c in chunks}) < 2:
            return held
        separate = joined_overlaps_high(
            [((c.user_id, c.session_id), c.chunk_index, c.content) for c in chunks]
        )
        return [a or b for a, b in zip(held, separate, strict=True)]

    return await asyncio.to_thread(scan)


async def _held_by_either(
    chunks: list[tuple[EvidenceChunk, bool]],
) -> list[tuple[EvidenceChunk, bool]]:
    """`chunks`, what is left of the call after a drop, each with its hold from before the
    drop or its hold in the text the chunks that are left make, whichever holds it. The
    read before the drop alone misses a key when the dropped chunk shared its index with
    another text: a session with two texts at one index is read in pairs, and a pair with
    no overlap is not joined. The read after the drop alone misses a key the dropped
    chunk shared with its neighbour: the gap it leaves ends the rebuilt text."""
    again = await _read_hold([c for c, _ in chunks])
    return [(c, held or held_after) for (c, held), held_after in zip(chunks, again, strict=True)]


async def _chunks_with_hold(
    input: MemoryImportEvidenceInput, sent: list[EvidenceChunk], out: MemoryImportEvidenceOutput
) -> list[tuple[EvidenceChunk, bool]]:
    """The chunks of `sent` (`_sendable`) that may be written, each with whether it is
    written without a vector (`_read_hold`). Each session's text is rebuilt from every
    chunk of `sent`, before a chunk is dropped for a blacklist pattern, so the chunk beside
    a dropped one keeps the hold for the key they share; after a drop the hold is read
    again over the chunks that are left (`_held_by_either`)."""
    held = await _read_hold(sent)
    kept = [
        (c, h)
        for c, h in zip(sent, held, strict=True)
        if not await _refused(input, "chunk", c.session_id, [c.content], out)
    ]
    out.skipped += len(sent) - len(kept)
    return await _held_by_either(kept) if len(kept) < len(sent) else kept


async def _write_chunks(
    input: MemoryImportEvidenceInput,
    chunks: list[tuple[EvidenceChunk, bool]],
    user: str | None,
    label: LabelSet,
    embedder: Any,
    now: datetime,
    out: MemoryImportEvidenceOutput,
) -> None:
    """Embed and insert `chunks`, each with its hold (`_chunks_with_hold`), under `label`
    (`_chunk_label`), and their links beside them, less the chunks that hold a text a
    previous deletion refuses, in the namespace or, for a chunk stored in the derived
    shadow, in the shadow or the target: those get no vector, no row and no link, and the
    hold of the others is read again without them (`_held_by_either`). A label set and
    removal entries the chunks carry are stored before them (`labels.record_write`), so no
    chunk names a set or removal that is not stored, each labelled chunk is noted for the
    request's audit and ledger rows before it is sent (`audit_label.note`), and a stored
    write is counted by what its label rests on (`labels.count_stored`)."""
    from server.memory.app.chunk_links import SOURCES_TABLE, import_link_rows
    from server.memory.store import refusals

    ch = get_client()
    rows = [_chunk_row(input, c, user, label, embedder.model_name, now) for c, _ in chunks]
    # Before the embedding: an import sends the same chunks on every run.
    kept = await _without_forgotten(
        input,
        "chunks",
        [(c, row, held) for (c, held), row in zip(chunks, rows, strict=True)],
        [refusals.raw_content_policy_rows(row, under_target=True) for row in rows],
        lambda item: f"{item[0].session_id}:{item[0].chunk_index}",
        out,
    )
    holds = [(c, held) for c, _, held in kept]
    if len(kept) < len(chunks):
        holds = await _held_by_either(holds)
    embedded = await embed_plain(
        [c.content for c, _ in holds],
        lambda texts: _embed_all(embedder, texts),
        held=[held for _, held in holds],
    )
    without_vector = sum(1 for e in embedded if e.held)
    if without_vector:
        log.info(
            "memory.import_evidence: %d chunks written without a vector for %s/%s",
            without_vector,
            input.org,
            input.namespace,
        )
    written: list[dict[str, Any]] = []
    link_specs: list[tuple[dict[str, Any], list[str]]] = []
    for (c, row, _), e in zip(kept, embedded, strict=True):
        if not e.written:
            out.skipped += 1
            continue
        if c.content_sha256 and c.content_sha256 != row["content_sha256"]:
            out.edited.append(f"{c.session_id}:{c.chunk_index}")
        if e.vector:
            out.embedding_dim = len(e.vector)
        row.update(embedding=e.vector, embedding_dim=len(e.vector))
        written.append(row)
        link_specs.append((row, c.memory_keys))
    if written:
        await labels.record_write(input.org, input.namespace, label, actor=writer_actor())
        for row in written:
            audit_label.note(row)
        await refusals.insert_content_rows(ch, "loom.memory_chunks", written, under_target=True)
        labels.count_stored(IMPORT_EVIDENCE, label)
        out.chunks_written = len(written)
    link_rows = import_link_rows(link_specs)
    if link_rows:
        await ch.insert(
            SOURCES_TABLE,
            link_rows,
            settings=committed_insert_settings(),
        )
        out.links_written = len(link_rows)


def import_audit_subject(input: MemoryImportEvidenceInput, response: Any) -> dict[str, Any]:
    """The subject of memory.import_evidence's audit row: its input as
    `audit.input_subject` shapes it, and the label fields of the chunks' label when the call
    computed one (`labels.audit_fields`), among them the namespaces only a bot's token run
    read (`token_run_excluded`)."""
    return {**_audit.input_subject(input), **labels.audit_fields(input._label)}


async def handle_memory_import_evidence(
    input: MemoryImportEvidenceInput,
) -> MemoryImportEvidenceOutput:
    """memory.import_evidence: the call's chunks under the label of what its runs read
    (`_chunk_label`), computed first, so a refusal stores nothing (`_refuse_unbound_apart`
    too), and kept on the input for the audit row (`import_audit_subject`); then its
    digests, which take none."""
    from server.embedding import get_embedder
    from server.memory.store import build_session_summary_row, summary_sources

    embedder = get_embedder()
    ch = get_client()
    now = naive_utc_now()
    out = MemoryImportEvidenceOutput(embedding_model=embedder.model_name)

    importer_user = _importer_user(input)
    sendable = _sendable(input)
    out.skipped += len(input.chunks) - len(sendable)
    if sendable:
        input._label, chunk_user = await _chunk_label(input, sendable, importer_user)
        await _refuse_unbound_apart(input._label, sendable, chunk_user)
        if chunks := await _chunks_with_hold(input, sendable, out):
            await _write_chunks(input, chunks, chunk_user, input._label, embedder, now, out)

    digests = [
        d
        for d in input.digests
        if d.summary_text.strip()
        and d.session_id
        and not await _refused(input, "digest", d.session_id, [d.summary_text, *d.key_facts], out)
    ]
    out.skipped += len(input.digests) - len(digests)
    if digests:
        drows = [
            build_session_summary_row(
                org=input.org,
                namespace=input.namespace,
                agent=input.agent,
                user_id=importer_user or d.user_id or "-",
                session_id=d.session_id,
                run_id=str(getattr(input, "run_id", "") or "-"),
                summary_text=d.summary_text,
                embedding_model=embedder.model_name,
                key_facts=list(d.key_facts or []),
                derived_from=list(d.derived_from or []),
                valid_at=parse_iso_dt(d.valid_at) if d.valid_at else None,
                created_at=now,
            )
            for d in digests
        ]
        # Left out here: the insert's check refuses the whole call for a proven digest.
        drows = await _without_forgotten(
            input,
            "digests",
            drows,
            [[summary_sources.policy_row(row)] for row in drows],
            lambda row: str(row["session_id"]),
            out,
        )
        embedded = await embed_plain(
            [row["summary_text"] for row in drows], lambda texts: _embed_all(embedder, texts)
        )
        embedded_rows: list[dict[str, Any]] = []
        for row, e in zip(drows, embedded, strict=True):
            if not e.written:
                out.skipped += 1
                continue
            if e.vector:
                out.embedding_dim = len(e.vector)
            row.update(summary_embedding=e.vector, embedding_dim=len(e.vector))
            embedded_rows.append(row)
        if embedded_rows:
            # The insert writes the digests whose source proof is complete.
            out.digests_written = await summary_sources.insert_verified_summaries(ch, embedded_rows)
            out.skipped += len(embedded_rows) - out.digests_written
    return out
