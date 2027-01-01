"""`loom.document_drafts`: agents' proposed edits held for a person under Agent drafts.

One row per draft version, keyed by (org, namespace, source_uri, draft_id); `content` is
the proposed text, which no read leg serves. Listers read sizes from `content.size`, the
size subcolumn: under FINAL, `length(content)` is not rewritten to it and would read every
draft's text. A draft is deleted whole, every version in one statement: deleting one
version would let FINAL serve an older `open` one.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import label_scope, request_work
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.drafts import CODE_DRAFT_AGENT, DraftRow, OpenCounts, OpenRow
from server.knowledge.store.documents import excluded_sql

TABLE = "loom.document_drafts"
COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "source_uri",
    "draft_id",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "token_creator",
    "title",
    "description",
    "content",
    "tags",
    "metadata",
    "source_class",
    "author_kind",
    "evidence_class",
    "content_sha256",
    "change_note",
    "base_revision",
    "replaces",
    "derived_from",
    "state",
    "state_note",
    "decided_by",
    "decided_channel",
    "decided_at",
    "published_revision",
    "clears",
    "keeps_open",
    "anchor_commits",
    "created_at",
    "updated_at",
    "version",
    "unserved_version",
    "beside_version",
    # the label its author's write computed (`label_scope.HEAD_COLUMNS`) and what it holds
    "input_namespaces",
    "label_set_id",
    "reach_removed",
    "derived_from_run",
    "label_recorded",
)
# Every column but the text; `bytes` is its size.
_LIGHT = ", ".join(c for c in COLUMNS if c != "content") + ", content.size AS bytes"
_WHOLE = ", ".join(COLUMNS) + ", content.size AS bytes"
_DOC = "org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
# a draft still open, or changed since `since` (the keep window)
_KEPT = "(state = 'open' OR updated_at >= {since:DateTime64(3)})"
_ROWS_MAX = 1000  # not a setting: the drafts of one document a read returns
_IDS_MAX = 1000  # not a setting: the ids one expiry statement deletes
_WRITE = {"async_insert": 0, "wait_for_async_insert": 1}
_DELETE = {"lightweight_deletes_sync": 2}

# Formatted into `_HOLDS`: a code constant, never input, which no edit may give a quote.
assert re.fullmatch(r"[a-z-]+", CODE_DRAFT_AGENT)
# Whether an open draft `o` still holds over the head `h` of its document, the SQL twin of
# `drafts.effective_state`: the base revision is live; a draft at a new address
# (`drafts.creates`: it replaces others, or the code drafter wrote it) has nothing live
# there; any other base-0 draft, of a document no write numbered, has it live at
# revision 0.
_HOLDS = f"""((o.base_revision > 0 AND h.live = 1 AND h.revision = o.base_revision)
   OR (o.base_revision = 0 AND (notEmpty(o.replaces) OR o.agent = '{CODE_DRAFT_AGENT}')
       AND h.live = 0)
   OR (o.base_revision = 0 AND empty(o.replaces) AND o.agent != '{CODE_DRAFT_AGENT}'
       AND h.live = 1 AND h.revision = 0))"""

# The effective-open drafts of the namespaces `{dns}`: stored `open` and still on their
# base (`_HOLDS`), judged against every head, so a head hidden from the reader is never
# taken for no head. With `judged`, the reader's label conditions, a draft at an address
# whose newest row, a deleted one included, the condition leaves out is not served either,
# as `documents.label_hidden` answers that document as missing, nor one whose recorded
# label it leaves out (`_RECORDED`, `drafts.label_served`); a draft that records none of
# its own is judged by the address's row alone, which, while it is open, is the row it
# was written over.
# `org` names the org's parameter, so a list statement can bind its own;
# `detail` adds what a lister serves (the author's agent, the stored dry run and both
# sizes); `docs` keeps the drafts of `{docs}` only; `excluded`
# (`documents.excluded_sql`) leaves out the drafts at the addresses its term leaves out.
# The head is ClickHouse's: under the Postgres memory authority it trails the committed
# head by the revision's publication, and for that long a count or a list reads a draft
# the new head overtook as open and one written on that head as overtaken. Only the limits
# and the lists read this join; a decision on a draft reads the head itself.
_DETAIL_INNER = ", draft_id, session_id, change_note, content.size AS bytes, clears, keeps_open"
_DETAIL_OUTER = (
    ", o.draft_id AS draft_id, o.agent AS agent, o.session_id AS session_id,"
    " o.base_revision AS base_revision, o.change_note AS change_note, o.bytes AS bytes,"
    " o.clears AS clears, o.keeps_open AS keeps_open, h.live_bytes AS live_bytes"
)
_LIVE_BYTES = ", content.size AS live_bytes"


def _effective_open(
    org: str,
    judged: _Judged | None,
    *,
    detail: bool = False,
    docs: bool = False,
    excluded: str = "",
) -> str:
    # What every read of the drafts table keeps, and the addresses of those drafts.
    kept = " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}" if docs else ""
    kept += excluded
    in_namespaces = f"org = {{{org}:String}} AND namespace IN {{dns:Array(String)}}"
    addresses = (
        "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.document_drafts"
        f" WHERE {in_namespaces} AND state = 'open'{kept})"
    )
    recorded = not_hidden = ""
    if judged is not None:
        recorded = f" AND {judged.recorded}"
        if judged.documents is not None:
            not_hidden = f"""
  AND (o.namespace, o.source_uri) NOT IN (
      SELECT namespace, source_uri FROM loom.documents FINAL
      WHERE {in_namespaces} AND {addresses} AND NOT {judged.documents})"""
    return f"""
SELECT o.namespace AS namespace, o.source_uri AS source_uri, o.actor AS actor,
       o.created_at AS created_at{_DETAIL_OUTER if detail else ""}
FROM (
    SELECT namespace, source_uri, agent, actor, base_revision, replaces,
           created_at{_DETAIL_INNER if detail else ""}
    FROM loom.document_drafts FINAL
    WHERE {in_namespaces} AND state = 'open'{kept}{recorded}
) AS o
LEFT JOIN (
    SELECT namespace, source_uri, revision, 1 AS live{_LIVE_BYTES if detail else ""}
    FROM loom.documents FINAL
    WHERE {in_namespaces} AND {addresses} AND superseded_at IS NULL
) AS h ON o.namespace = h.namespace AND o.source_uri = h.source_uri
WHERE {_HOLDS}{not_hidden}
"""


@dataclass(frozen=True, slots=True)
class _Judged:
    """A reader's label conditions over the drafts of some namespaces, rendered: over the
    address's newest row (`documents`; None for a statement whose caller applies it, a
    list of documents), and over the label a draft records (`recorded`, `_RECORDED`)."""

    documents: str | None
    recorded: str


# A draft whose recorded label (`computed`) the reader's condition `{condition}`, rendered
# over the draft's own label columns, leaves out is not served; a draft that records none
# of its own is judged by its address's row (`drafts.label_served`).
_RECORDED = "(label_recorded != 'computed' OR {condition})"


def _recorded(params: dict[str, Any], scope: label_scope.LabelScope, prefix: str) -> str:
    """`_RECORDED` under `scope`, its values set in `params` under `prefix`."""
    return _RECORDED.format(condition=label_scope.namespaces_sql(scope, params, prefix=prefix))


async def _judged(params: dict[str, Any], org: str, namespaces: Sequence[str]) -> _Judged | None:
    """The reader's label conditions over `namespaces` for `_effective_open`, their values
    set in `params`; None while they leave no row of them out, so no draft is held back.
    The request's store figures are held back by the scope first
    (`request_work.withhold_store_parts_under`): the statement reads every draft and head
    at the addresses and judges them after the merge."""
    scope = await request_work.scope_and_withhold(org, namespaces)
    if not scope.narrows:
        return None
    return _Judged(label_scope.namespaces_sql(scope, params), _recorded(params, scope, "dl"))


def _serving(
    params: dict[str, Any],
    scope: label_scope.LabelScope,
    namespaces: Sequence[str],
    prefix: str,
    *,
    addresses_judged: bool = True,
) -> _Judged | None:
    """The conditions `_served` keeps the drafts of `namespaces` a reader under `scope` is
    served by, their values set in `params` under `prefix`: the namespaces the scope
    leaves a row out of (`{prefix}_lo`), the condition over a draft's recorded label
    (`_RECORDED`) and, with `addresses_judged`, the condition over the address's newest
    row; a list of documents, which takes that condition itself, passes False. None while
    the scope leaves no row of `namespaces` out: every draft is served."""
    left_out = sorted({ns for ns in namespaces if scope.leaves_out(ns)})
    if not left_out:
        return None
    params[f"{prefix}_lo"] = left_out
    documents = (
        label_scope.namespaces_sql(scope, params, prefix=f"{prefix}_d")
        if addresses_judged
        else None
    )
    return _Judged(documents, _recorded(params, scope, f"{prefix}_r"))


# What `_served` reads of each head at a draft's address, as codes beside its address: a
# live head its revision and `_LIVE`, a deleted one nothing; with the condition, a head it
# leaves out `_HIDDEN` alone. One read, one set, which each of the statement's tests asks.
_HIDDEN, _LIVE = "toInt64(-1)", "toInt64(-2)"
_LIVE_CODES = f"if(superseded_at IS NULL, [{_LIVE}, toInt64(revision)], [])"


def _served(judged: _Judged | None, *, org: str, kept: str, prefix: str) -> str:
    """' AND …' keeping, of a FINAL read of the drafts that `kept` keeps (the read's own
    terms, each with its leading ` AND`), the drafts a reader is served under `judged`
    (`_serving`, under the same `prefix`), as `drafts.label_served` judges each with its
    head: a draft that records its label (`computed`) by that label (`_RECORDED`); one
    that records none of its own while its address still holds what it was written over
    (`drafts.holds_base`, by the live heads ClickHouse holds), and otherwise only in a
    namespace the scope leaves no row out of. With `judged.documents`, a draft at an
    address whose newest row, a deleted one included, the condition leaves out is not
    served either, as `documents.label_hidden` answers it. The heads at the addresses of
    the namespaces the scope leaves a row out of are read once (`_LIVE_CODES`); without
    the condition only those of the drafts that record no label, which alone need them.
    '' for no `judged`."""
    if judged is None:
        return ""
    # Only a namespace the scope leaves a row out of asks the heads: one it leaves none
    # out of serves each draft whatever its head, and the condition keeps each head there.
    left_out = f"org = {{{org}:String}} AND namespace IN {{{prefix}_lo:Array(String)}}"
    drafted = f"SELECT namespace, source_uri FROM loom.document_drafts WHERE {left_out}{kept}"
    codes = _LIVE_CODES
    if judged.documents is None:
        drafted += " AND label_recorded != 'computed'"
    else:
        codes = f"if(NOT {judged.documents}, [{_HIDDEN}], {_LIVE_CODES})"
    heads = (
        f"(SELECT namespace, source_uri, arrayJoin({codes}) FROM loom.documents FINAL"
        f" WHERE {left_out} AND (namespace, source_uri) IN ({drafted}))"
    )
    holds = (
        f"if(base_revision = 0 AND (notEmpty(replaces) OR agent = '{CODE_DRAFT_AGENT}'),"
        f" (namespace, source_uri, {_LIVE}) NOT IN {heads},"
        f" (namespace, source_uri, toInt64(base_revision)) IN {heads})"
    )
    term = (
        f" AND {judged.recorded} AND (label_recorded = 'computed'"
        f" OR NOT has({{{prefix}_lo:Array(String)}}, namespace) OR {holds})"
    )
    if judged.documents is not None:
        term += f" AND (namespace, source_uri, {_HIDDEN}) NOT IN {heads}"
    return term


def _pairs(value: Any, a: str, b: str) -> tuple[tuple[str, str], ...]:
    """A named-tuple array as pairs; ClickHouse reads its elements as dicts or tuples."""
    out = []
    for v in value or ():
        out.append((str(v[a]), str(v[b])) if isinstance(v, Mapping) else (str(v[0]), str(v[1])))
    return tuple(out)


def decoded(r: Mapping[str, Any]) -> DraftRow:
    """A read row as a DraftRow; `content` '' when it was not read."""
    return DraftRow(
        org=str(r["org"]),
        namespace=str(r["namespace"]),
        source_uri=str(r["source_uri"]),
        draft_id=str(r["draft_id"]),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        actor=str(r["actor"]),
        token_creator=str(r["token_creator"]),
        title=str(r["title"]),
        description=str(r["description"]),
        content=str(r.get("content") or ""),
        tags=tuple(str(t) for t in r["tags"] or ()),
        metadata=str(r["metadata"]),
        source_class=str(r["source_class"]),
        author_kind=str(r["author_kind"]),
        evidence_class=str(r["evidence_class"]),
        content_sha256=str(r["content_sha256"]),
        change_note=str(r["change_note"]),
        base_revision=int(r["base_revision"]),
        replaces=tuple(str(u) for u in r["replaces"] or ()),
        derived_from=str(r["derived_from"]),
        state=r["state"],
        state_note=str(r["state_note"]),
        decided_by=str(r["decided_by"]),
        decided_channel=str(r["decided_channel"]),
        decided_at=r["decided_at"],
        published_revision=int(r["published_revision"]),
        clears=_pairs(r["clears"], "mark_id", "part_key"),
        keeps_open=tuple(str(m) for m in r["keeps_open"] or ()),
        anchor_commits=_pairs(r["anchor_commits"], "code_namespace", "commit"),
        created_at=r["created_at"],
        updated_at=r["updated_at"],
        version=int(r["version"]),
        bytes=int(r.get("bytes") or 0),
        unserved_version=int(r["unserved_version"]),
        beside_version=int(r["beside_version"]),
        input_namespaces=tuple(str(e) for e in r["input_namespaces"] or ()),
        label_set_id=int(r["label_set_id"]),
        reach_removed=tuple(str(e) for e in r["reach_removed"] or ()),
        derived_from_run=str(r["derived_from_run"]),
        label_recorded=r["label_recorded"],
    )


def encoded(row: DraftRow) -> dict[str, Any]:
    """The insert row of a DraftRow."""
    out: dict[str, Any] = {c: getattr(row, c) for c in COLUMNS}
    out["draft_id"] = uuid.UUID(row.draft_id)
    out["tags"] = list(row.tags)
    out["replaces"] = list(row.replaces)
    out["clears"] = [tuple(p) for p in row.clears]
    out["keeps_open"] = list(row.keeps_open)
    out["anchor_commits"] = [tuple(p) for p in row.anchor_commits]
    out["input_namespaces"] = list(row.input_namespaces)
    out["reach_removed"] = list(row.reach_removed)
    return out


async def get(
    org: str, namespace: str, source_uri: str, draft_id: str, *, ch: _CHClient | None = None
) -> DraftRow | None:
    """The draft, with its text; None when the document holds no such draft."""
    try:
        wanted = uuid.UUID(draft_id)
    except ValueError:
        return None
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_WHOLE} FROM {TABLE} FINAL WHERE {_DOC} AND draft_id = {{id:UUID}} LIMIT 1",
        {"org": org, "ns": namespace, "uri": source_uri, "id": wanted},
    )
    return decoded(rows[0]) if rows else None


async def of_document(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    since: datetime,
    scope: label_scope.LabelScope | None = None,
    ch: _CHClient | None = None,
) -> list[DraftRow]:
    """The document's drafts stored open or changed since `since`, newest first, without
    their text. Under `scope`, when it leaves a row of the namespace out, a draft it does
    not serve is left out by the statement (`_served`, as `drafts.label_served` judges
    it, by the live heads ClickHouse holds), so it takes no place under the limit: one
    whose recorded label the scope leaves out, and one that records none of its own and
    no longer holds its base. The caller judges what it reads against the head it read
    (`drafts.label_served`)."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "uri": source_uri,
        "since": since,
        "n": _ROWS_MAX,
    }
    served = ""
    if scope is not None:
        # The caller judges the address's newest row, which it reads, so this judges drafts.
        judged = _serving(params, scope, [namespace], "dg", addresses_judged=False)
        served = _served(judged, org="org", kept=" AND source_uri = {uri:String}", prefix="dg")
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_LIGHT} FROM {TABLE} FINAL WHERE {_DOC} AND {_KEPT}{served}"
        " ORDER BY updated_at DESC LIMIT {n:UInt32}",
        params,
    )
    return [decoded(r) for r in rows]


async def of_documents(
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    *,
    since: datetime,
    ch: _CHClient | None = None,
) -> list[DraftRow]:
    """`of_document` for each of `source_uris` in one statement: their drafts stored open or
    changed since `since`, newest first, at most _ROWS_MAX a document, without their
    text."""
    if not source_uris:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_LIGHT} FROM {TABLE} FINAL WHERE org = {{org:String}}"
        " AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}"
        f" AND {_KEPT} ORDER BY updated_at DESC"
        " LIMIT {n:UInt32} BY source_uri LIMIT {total:UInt32}",
        {
            "org": org,
            "ns": namespace,
            "uris": list(source_uris),
            "since": since,
            "n": _ROWS_MAX,
            "total": _ROWS_MAX * len(source_uris),
        },
    )
    return [decoded(r) for r in rows]


async def full_rows(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> list[DraftRow]:
    """The drafts named by (namespace, source_uri, draft_id), with their text, to write a
    new version of or to read what the text declares."""
    if not keys:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_WHOLE} FROM {TABLE} FINAL WHERE org = {{org:String}}"
        " AND (namespace, source_uri, draft_id) IN {keys:Array(Tuple(String, String, UUID))}"
        " LIMIT {n:UInt32}",
        {"org": org, "keys": [(ns, uri, uuid.UUID(i)) for ns, uri, i in keys], "n": len(keys)},
    )
    return [decoded(r) for r in rows]


async def open_of_documents(
    org: str, docs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[DraftRow]:
    """The drafts stored open of the (namespace, source_uri) documents, without their text,
    read without sequential consistency: what a write's outdating step checks."""
    if not docs:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_LIGHT} FROM {TABLE} FINAL WHERE org = {{org:String}}"
        " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
        " AND state = 'open' LIMIT {n:UInt32}",
        {"org": org, "docs": [tuple(d) for d in docs], "n": _ROWS_MAX},
        settings={"select_sequential_consistency": 0},
    )
    return [decoded(r) for r in rows]


async def open_counts(
    org: str,
    namespaces: Sequence[str],
    *,
    actor: str = "",
    exclude: Callable[[dict[str, Any]], str] | None = None,
    scoped: bool = True,
    ch: _CHClient | None = None,
) -> dict[str, OpenCounts]:
    """namespace -> its effective-open drafts, those `actor` wrote and the oldest one's
    `created_at`, for those of `namespaces` that hold one (S-D3), but those at the
    addresses `exclude` leaves out (`documents.excluded_sql`), and those the label
    conditions hide from the reader, by their address or the label they record
    (`_effective_open`); `scoped=False` counts these too, as a write's draft limits do, so
    a writer is charged for every open draft whatever it may read."""
    if not namespaces:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "dns": sorted(set(namespaces)),
        "actor": actor,
        "n": len(namespaces),
    }
    judged = await _judged(params, org, namespaces) if scoped else None
    effective = _effective_open("org", judged, excluded=excluded_sql(params, exclude))
    rows = await (ch or _default_client()).query_all(
        "SELECT namespace, count() AS total, countIf(actor = {actor:String}) AS mine,"
        f" min(created_at) AS oldest FROM ({effective}) GROUP BY namespace"
        " LIMIT {n:UInt32} SETTINGS join_use_nulls = 0",
        params,
    )
    return {
        str(r["namespace"]): OpenCounts(int(r["total"]), int(r["mine"]), r["oldest"]) for r in rows
    }


async def open_rows(
    org: str,
    namespaces: Sequence[str],
    *,
    docs: Sequence[tuple[str, str]] | None = None,
    limit: int,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[OpenRow]:
    """The effective-open drafts of `namespaces` (of the `docs` documents only, when
    given), oldest first, without their text, but those at the addresses `exclude` leaves
    out (`documents.excluded_sql`) and those the label conditions hide from the reader
    (`_effective_open`): what the listers serve."""
    if not namespaces or (docs is not None and not docs):
        return []
    params: dict[str, Any] = {"org": org, "dns": sorted(set(namespaces)), "n": limit}
    if docs is not None:
        params["docs"] = [tuple(d) for d in docs]
    effective = _effective_open(
        "org",
        await _judged(params, org, namespaces),
        detail=True,
        docs=docs is not None,
        excluded=excluded_sql(params, exclude),
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT * FROM ({effective}) ORDER BY created_at, namespace, source_uri, draft_id"
        " LIMIT {n:UInt32} SETTINGS join_use_nulls = 0",
        params,
    )
    return [
        OpenRow(
            namespace=str(r["namespace"]),
            source_uri=str(r["source_uri"]),
            draft_id=str(r["draft_id"]),
            agent=str(r["agent"]),
            actor=str(r["actor"]),
            session_id=str(r["session_id"]),
            base_revision=int(r["base_revision"]),
            change_note=str(r["change_note"]),
            created_at=r["created_at"],
            bytes=int(r["bytes"] or 0),
            live_bytes=int(r["live_bytes"] or 0),
            clears=_pairs(r["clears"], "mark_id", "part_key"),
            keeps_open=tuple(str(m) for m in r["keeps_open"] or ()),
        )
        for r in rows
    ]


async def published_notes(
    org: str, namespace: str, source_uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, int], tuple[str, str]]:
    """(source_uri, revision) -> the change note of the draft published as that revision
    and the person who published it, for the published drafts of `source_uris` still
    kept: the newest _ROWS_MAX revisions of each document. A publish that applied a draft's
    links alone wrote no revision (`drafts.wrote_revision`)."""
    if not source_uris:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, published_revision, change_note, decided_by FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)} AND state = 'published'"
        " AND published_revision > base_revision"
        " ORDER BY published_revision DESC LIMIT {n:UInt32} BY source_uri",
        {"org": org, "ns": namespace, "uris": list(source_uris), "n": _ROWS_MAX},
    )
    return {
        (str(r["source_uri"]), int(r["published_revision"])): (
            str(r["change_note"]),
            str(r["decided_by"]),
        )
        for r in rows
    }


def open_keys_term(
    params: dict[str, Any], org: str, namespaces: Sequence[str], scope: label_scope.LabelScope
) -> str:
    """A `loom.documents` list term keeping the documents of `namespaces` that hold an
    effective-open draft a reader under `scope`, the list's, is served (none for no
    namespace); sets its parameters in `params`. The list it narrows takes the label
    condition, so its own read of the documents names the namespaces alone, and a draft is
    judged by the label it records (`_RECORDED`)."""
    if not namespaces:
        return "0"
    params["dorg"] = org
    params["dns"] = sorted(set(namespaces))
    judged = _Judged(None, _recorded(params, scope, "dk")) if scope.narrows else None
    effective = _effective_open("dorg", judged)
    return f"(namespace, source_uri) IN (SELECT namespace, source_uri FROM ({effective}))"


def actor_keys_term(
    params: dict[str, Any],
    org: str,
    namespaces: Sequence[str],
    *,
    actor: str,
    since: datetime,
    scope: label_scope.LabelScope,
) -> str:
    """A `loom.documents` list term keeping the documents of `namespaces` that `actor`
    holds a draft of changed since `since` that a reader under `scope`, the list's, is
    served (`_served`); sets its parameters. While the scope leaves no row of them out,
    the drafts are read without FINAL: versions only grow `updated_at`, so any version that
    late is one of a draft still that late. Otherwise each draft is judged by its newest
    version, read under FINAL, the actor bloom index narrowing the keys first."""
    params |= {"dorg": org, "mns": sorted(set(namespaces)), "dactor": actor, "dsince": since}
    mine = "org = {dorg:String} AND namespace IN {mns:Array(String)} AND actor = {dactor:String}"
    late = " AND updated_at >= {dsince:DateTime64(3)}"
    served = _served(
        _serving(params, scope, namespaces, "dm", addresses_judged=False),
        org="dorg",
        kept=f" AND actor = {{dactor:String}}{late}",
        prefix="dm",
    )
    if not served:
        return (
            "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.document_drafts"
            f" WHERE {mine}{late})"
        )
    return (
        "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.document_drafts"
        f" FINAL WHERE {mine} AND (namespace, source_uri, draft_id) IN (SELECT namespace,"
        f" source_uri, draft_id FROM loom.document_drafts WHERE {mine}){late}{served})"
    )


def _prefix_term(params: dict[str, Any], prefixes: Sequence[str]) -> str:
    if not prefixes:
        return ""
    terms = []
    for i, p in enumerate(prefixes):
        params[f"p{i}"] = p
        terms.append(f"startsWith(source_uri, {{p{i}:String}})")
    return f" AND ({' OR '.join(terms)})"


async def of_actor(
    org: str,
    namespaces: Sequence[str],
    *,
    actor: str,
    since: datetime,
    uri_prefixes: Sequence[str] = (),
    limit: int,
    scope: label_scope.LabelScope,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[DraftRow]:
    """`actor`'s drafts in `namespaces` changed since `since`, newest first, without their
    text, but those at the addresses `exclude` leaves out (`documents.excluded_sql`) and
    those a reader under `scope` is not served (`_served`), so a hidden draft takes no
    place under the limit; the actor bloom index narrows the keys before FINAL merges
    them."""
    if not namespaces:
        return []
    params: dict[str, Any] = {
        "org": org,
        "nss": sorted(set(namespaces)),
        "actor": actor,
        "since": since,
        "n": limit,
    }
    prefixes = _prefix_term(params, uri_prefixes) + excluded_sql(params, exclude)
    late = f" AND updated_at >= {{since:DateTime64(3)}}{prefixes}"
    served = _served(
        _serving(params, scope, namespaces, "da"),
        org="org",
        kept=f" AND actor = {{actor:String}}{late}",
        prefix="da",
    )
    mine = "org = {org:String} AND namespace IN {nss:Array(String)} AND actor = {actor:String}"
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_LIGHT} FROM {TABLE} FINAL WHERE {mine}"
        f" AND (namespace, source_uri, draft_id) IN"
        f" (SELECT namespace, source_uri, draft_id FROM {TABLE} WHERE {mine})"
        f"{late}{served} ORDER BY updated_at DESC LIMIT {{n:UInt32}}",
        params,
    )
    return [decoded(r) for r in rows]


async def of_namespaces(
    org: str,
    namespaces: Sequence[str],
    *,
    since: datetime,
    uri_prefixes: Sequence[str] = (),
    limit: int,
    scope: label_scope.LabelScope,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[DraftRow]:
    """Every author's drafts in `namespaces` stored open or changed since `since`, stored
    open first, then newest first, without their text, but those at the addresses
    `exclude` leaves out (`documents.excluded_sql`) and those a reader under `scope` is not
    served (`_served`), so a hidden draft takes no place under the limit."""
    if not namespaces:
        return []
    params: dict[str, Any] = {"org": org, "nss": sorted(set(namespaces)), "since": since}
    params["n"] = limit
    prefixes = _prefix_term(params, uri_prefixes) + excluded_sql(params, exclude)
    kept = f" AND (state = 'open' OR updated_at >= {{since:DateTime64(3)}}){prefixes}"
    judged = _serving(params, scope, namespaces, "dn")
    served = _served(judged, org="org", kept=kept, prefix="dn")
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_LIGHT} FROM {TABLE} FINAL"
        f" WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}{kept}{served}"
        " ORDER BY (state = 'open') DESC, updated_at DESC LIMIT {n:UInt32}",
        params,
    )
    return [decoded(r) for r in rows]


async def orgs(*, ch: _CHClient | None = None) -> list[str]:
    """Every org with a draft row: the LowCardinality org column only, no FINAL."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT org FROM {TABLE} ORDER BY org LIMIT 100000", {}
    )
    return [str(r["org"]) for r in rows]


async def expired(org: str, cutoff: datetime, *, ch: _CHClient | None = None) -> list[str]:
    """The ids of `org`'s drafts decided or outdated before `cutoff`, and of its drafts
    stored open, last changed before it, that a newer revision or a delete overtook
    before it too: the document's newest row, stored or deleted before `cutoff`, is no
    longer the draft's base. At most a thousand of each.

    A live row's time is when it was stored (its version stamp), never before the time of
    its text: a revision that keeps the document's text keeps that text's `ingested_at`
    and still counts from its own write. A row stored after the overtaking revision
    without a new revision (an edit of details, a protection, a retag, a source worker's
    put of the same text) is the document's newest row, so the draft counts from it.

    The overtaking is read from ClickHouse's head, which under the Postgres memory
    authority trails the committed one by the revision's publication: a draft overtaken
    in that window waits for a later pass, and none written on a head ClickHouse has not
    yet received is old enough to be taken."""
    client = ch or _default_client()
    params = {"org": org, "cutoff": cutoff, "n": _IDS_MAX}
    decided = await client.query_all(
        f"SELECT draft_id FROM {TABLE} FINAL WHERE org = {{org:String}}"
        " AND state != 'open' AND coalesce(decided_at, updated_at) < {cutoff:DateTime64(3)}"
        " LIMIT {n:UInt32}",
        params,
    )
    stale = await client.query_all(
        "SELECT o.draft_id AS draft_id FROM ("
        " SELECT namespace, source_uri, draft_id, agent, base_revision, replaces"
        f" FROM {TABLE} FINAL WHERE org = {{org:String}}"
        " AND state = 'open' AND updated_at < {cutoff:DateTime64(3)}) AS o"
        " LEFT JOIN ("
        " SELECT namespace, source_uri, revision, superseded_at IS NULL AS live,"
        " coalesce(superseded_at, greatest(ingested_at,"
        " toDateTime(fromUnixTimestamp64Nano(toInt64(version))))) AS changed_at"
        " FROM loom.documents FINAL"
        " WHERE org = {org:String} AND (namespace, source_uri) IN (SELECT namespace, source_uri"
        f" FROM {TABLE} WHERE org = {{org:String}} AND state = 'open'"
        " AND updated_at < {cutoff:DateTime64(3)})"
        ") AS h ON o.namespace = h.namespace AND o.source_uri = h.source_uri"
        f" WHERE h.changed_at < {{cutoff:DateTime64(3)}} AND NOT {_HOLDS}"
        " LIMIT {n:UInt32} SETTINGS join_use_nulls = 0",
        params,
    )
    return [str(r["draft_id"]) for r in [*decided, *stale]]


async def delete(org: str, draft_ids: Sequence[str], *, ch: _CHClient | None = None) -> None:
    """Delete every version of the named drafts of `org`."""
    if not draft_ids:
        return
    await (ch or _default_client()).execute(
        f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND draft_id IN {{ids:Array(UUID)}}",
        {"org": org, "ids": [uuid.UUID(i) for i in draft_ids]},
        settings=_DELETE,
    )


async def insert(rows: Sequence[DraftRow], *, ch: _CHClient | None = None) -> None:
    """Insert draft versions, visible to the next FINAL read."""
    if rows:
        await (ch or _default_client()).insert(
            TABLE, [encoded(r) for r in rows], settings=dict(_WRITE)
        )
