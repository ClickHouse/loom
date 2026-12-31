"""Held credential-shaped values of documents (`loom.knowledge_held_items`): one row per
(document, detected value), keyed by the value's HMAC under the deployment's hold key.
The stored text holds a placeholder where the value was, and the row keeps the value
sealed (`knowledge.held_span`), a short preview with every value masked, and where its
placeholders stand in the revision it describes. A person's decision (`released`,
`purged`) stays on the row, and the next write of the same value follows it when its
writer reads the document version the row describes, whose label the row carries
(`label_of`, `decisions_for`; docs/features/knowledge.md#held-values)."""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from itertools import accumulate
from typing import Any, Final

from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import ch_params, label_scope, naming
from server.core.ch import decision_settings, query_tag, sequential_reads
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.ch_writes import encodable_row
from server.core.invisible_chars import escape_invisible
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.knowledge.domain import screen
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.screen import Decision, SecretSpan
from server.knowledge.store.documents import DocumentRow
from server.memory.domain.sensitivity import mask_high
from server.settings import settings

TABLE: Final = "loom.knowledge_held_items"
PREVIEW_CHARS: Final = 300  # not a setting: the characters a preview keeps around a placeholder
# not a setting: the rows one statement of a read takes; a read pages past it (`_paged`)
_PAGE = 1_000
STATES: Final = ("held", "released", "purged")
# What a write that keeps an earlier placeholder carries of its row to the new revision.
_CARRIED_COLUMNS = (
    "match_hmac, placeholder_ref, kind, source_name, sealed_span, held_at, agent, user_id, "
    "session_id, actor, source_class"
)
# Each address's floor (`carry_decisions`); an address outside the bound array has none.
_FLOOR = "transform(source_uri, {uris:Array(String)}, {revs:Array(UInt64)}, toUInt64(0))"
# The rows at an address that describe a version of the document of label set `{set}` and
# removals `{removed}` (`_of_document`): those that carry its set and no removal it lacks,
# so every reader of the document reads each. A row of another set, or one that carries a
# removal the document lacks, describes another document there (another label's, in a
# shared derived shadow, or one under a removal); a row an older build wrote carries no
# label to tell, and stays with none of them.
_OF_DOCUMENT = (
    "(label_carried = 1 AND label_set_id = {set:UInt64} "
    "AND hasAll({removed:Array(String)}, reach_removed))"
)
# A held row an older build wrote that the write of a namespace document's live revision
# `{rev}` placed: held at that revision, under a placeholder `{refs}` its text holds. A
# write over another document at the address numbers its revision past that document's,
# and a purge's carry moves decided rows alone, so no other document's held row stands at
# that revision under that reference (`rows_of`). A released or purged row an older build
# wrote, whichever build decided on it, is not taken: the carry stores each decided row at
# the address at its floor, the live revision, with its reference kept, whatever document
# it was decided on, so its state alone tells it from a held value that revision placed.
# It stays, and the copy screens the value by its policy. The cost: a release of the
# document's own value interrupted between its decision and its rewrite, which leaves the
# placeholder in the text, then moved, loses the released value to the source's purge.
_PLACED_UNTIED = (
    "(label_carried = 0 AND state = 'held' AND revision = {rev:UInt64} "
    "AND placeholder_ref IN {refs:Array(String)})"
)
# A version past the row it stores again, on ClickHouse's clock as `next_version` reads it.
_NEWER = "greatest(version + 1, toUInt64(toUnixTimestamp64Nano(now64(9))))"
# The label of the document version a row describes (`label_of`), which a write that
# places the row again takes from its own version instead.
_LABEL_COLUMNS = "label_set_id, reach_removed, label_carried"
# Every column but `version`: what a write that did not land puts back (`restore`).
_ROW_COLUMNS = (
    "org, namespace, source_uri, item_id, revision, chunk_idx, char_starts, preview, state, "
    f"decided_by, decided_at, removed, {_CARRIED_COLUMNS}, {_LABEL_COLUMNS}"
)


def item_id(source_uri: str, match_hmac: str) -> str:
    """A held value's id: hex sha256 of its address and key, 24 characters. The key is an
    HMAC under the hold key, so the id names no value either."""
    return hashlib.sha256(f"{source_uri}\0{match_hmac}".encode()).hexdigest()[:24]


def label_of(row: object) -> dict[str, Any]:
    """The label columns of the held rows that describe the document version `row` (its
    row, as stored): its label set and removals, and `label_carried` 1. A row an older
    build wrote carries none (`label_carried` 0)."""
    return {**label_scope.carried(row, label_scope.DEPENDENT_COLUMNS), "label_carried": 1}


def preview(text: str, place: tuple[int, int]) -> str:
    """Up to PREVIEW_CHARS characters of stored `text` centred on the placeholder at
    `place`: placeholders stay as they are, anything else that reads as a credential is
    masked, and invisible characters are written as escapes."""
    start, end = place
    room = max(0, PREVIEW_CHARS - (end - start)) // 2
    lo, hi = max(0, start - room), min(len(text), end + room)
    return escape_invisible(mask_high(text[lo:hi]))


def held_rows(
    held: Sequence[SecretSpan],
    places: Sequence[tuple[int, int]],
    sealed: Sequence[str],
    *,
    text: str,
    org: str,
    namespace: str,
    source_uri: str,
    revision: int,
    chunk_of: Callable[[tuple[int, int]], int],
    author: Mapping[str, str],
    actor: str,
    source_name: str,
    at: datetime,
    label: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """One row per distinct value among `held` (aligned with its placeholders `places` in
    the stored `text` and its `sealed` copies): every placeholder of the value in
    `char_starts`, the chunk that holds the first (`chunk_of` its place), a preview
    around it. The identity tuple is the document's author's, and `label` the label of
    the version the rows describe (`label_of`)."""
    starts: dict[str, list[int]] = {}
    first: dict[str, tuple[SecretSpan, tuple[int, int], str]] = {}
    for span, place, seal in zip(held, places, sealed, strict=True):
        starts.setdefault(span.match_hmac, []).append(place[0])
        first.setdefault(span.match_hmac, (span, place, seal))
    rows: list[dict[str, Any]] = []
    for key, (span, place, seal) in first.items():
        rows.append(
            encodable_row(
                {
                    "org": org,
                    "namespace": namespace,
                    "source_uri": source_uri,
                    "match_hmac": key,
                    "item_id": item_id(source_uri, key),
                    "placeholder_ref": span.ref,
                    "kind": span.kind,
                    "source_name": source_name,
                    "revision": revision,
                    "chunk_idx": chunk_of(place),
                    "char_starts": sorted(starts[key]),
                    "preview": preview(text, place),
                    "sealed_span": seal,
                    "state": "held",
                    "held_at": at,
                    "decided_by": "",
                    "decided_at": None,
                    "removed": 0,
                    "agent": author["agent"],
                    "user_id": author["user_id"],
                    "session_id": author["session_id"],
                    "actor": actor,
                    "source_class": author["source_class"],
                    **label,
                }
            )
        )
    return rows


def placed_again(
    rows: Sequence[Mapping[str, Any]],
    places: Mapping[str, Sequence[tuple[int, int]]],
    *,
    text: str,
    revision: int,
    chunk_of: Callable[[tuple[int, int]], int],
    label: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Held rows an earlier write stored (`held_by_ref`), each at `revision` of stored
    `text`, where its placeholders stand at `places` (by reference): its chunk, its
    placeholders and a preview cut from this text, so no preview keeps words the text
    lost, and `label`, that of the version they now describe (`label_of`). The value and
    who held it stay."""
    out: list[dict[str, Any]] = []
    for row in rows:
        at = sorted(places[str(row["placeholder_ref"])])
        out.append(
            encodable_row(
                {
                    **row,
                    "revision": revision,
                    "chunk_idx": chunk_of(at[0]),
                    "char_starts": [start for start, _ in at],
                    "preview": preview(text, at[0]),
                    "state": "held",
                    "decided_by": "",
                    "decided_at": None,
                    "removed": 0,
                    **label,
                }
            )
        )
    return out


def chunk_in(chunks: Sequence[Chunk]) -> Callable[[tuple[int, int]], int]:
    """`chunk_of` for a text's windows: the index of the first, by where it starts, whose
    text overlaps the place; 0 when none does (a draft has none). Built once per text, so
    a place costs a bisect: the first window whose end, or that of one before it, passes
    the place's start is the first that ends past it, and it overlaps the place unless it
    starts at or past the place's end, as every window after it then does."""
    ordered = sorted(chunks, key=lambda c: c.char_start)
    reach = list(accumulate((c.char_start + len(c.text) for c in ordered), max))

    def of(place: tuple[int, int]) -> int:
        start, end = place
        i = bisect_right(reach, start)
        return ordered[i].idx if i < len(ordered) and ordered[i].char_start < end else 0

    return of


def decided(
    row: Mapping[str, Any], state: Decision, *, at: datetime, **changed: Any
) -> dict[str, Any]:
    """`row` (every column but `version`) as a person's decision leaves it: `state`, when,
    and `changed` columns (a purge empties the sealed value and the preview). Who decided
    is not stored (`decided_by` ''): the op's audit row names them, so no row here holds a
    person for a user erasure to find."""
    return encodable_row(
        {**row, **changed, "state": state, "decided_by": "", "decided_at": at, "removed": 0}
    )


async def insert_held(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> int:
    """The held rows of one write (one namespace's documents), each a new version of its
    key past every row of the namespace, in one insert; the version they took, 0 for
    none. One past `next_version`: a relabel stores a row at its version + 1
    (`relabel`), which `next_version` can equal when that row is the namespace's newest
    and the clock reads behind it, so a decision that read the row stays above it."""
    if not rows:
        return 0
    client = ch or _default_client()
    key = {c: rows[0][c] for c in ("org", "namespace")}
    version = await next_version(client, TABLE, key) + 1
    await client.insert(
        TABLE, [{**r, "version": version} for r in rows], settings={"async_insert": 0}
    )
    return version


async def stored_rows(
    org: str,
    namespace: str,
    keys: Collection[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The stored rows of `keys` ((source_uri, match_hmac) pairs), every column but
    `version`: the rows a write's held rows replace, which `restore` puts back when its
    document row does not land; one statement for each list of keys a parameter carries.
    A decision statement: a row it misses is lost to a write that fails."""
    client = ch or _default_client()
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(keys))):
        with query_tag("knowledge.screen.replaced"):
            rows = await client.query_all(
                f"SELECT {_ROW_COLUMNS} FROM {TABLE} FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND (source_uri, match_hmac) IN {keys:Array(Tuple(String, String))} "
                "AND removed = 0 LIMIT {limit:UInt32}",
                params={"org": org, "ns": namespace, "keys": part, "limit": len(part)},
                settings=decision_settings(),
            )
        out += [dict(r) for r in rows]
    return out


async def _paged(
    client: _CHClient, columns: str, where: str, params: Mapping[str, Any], tag: str
) -> list[dict[str, Any]]:
    """Every row of the namespace `params` names that `where` matches, `columns` (with
    `source_uri` and `match_hmac`) of each, read `_PAGE` rows a statement in key order,
    each page after the last row of the one before: no read stops at a bound, however
    many values a document holds. A decision statement each."""
    out: list[dict[str, Any]] = []
    after = ("", "")
    while True:
        with query_tag(tag):
            rows = await client.query_all(
                f"SELECT {columns} FROM {TABLE} FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                f"AND {where} AND removed = 0 "
                "AND (source_uri, match_hmac) > ({after_uri:String}, {after_key:String}) "
                "ORDER BY source_uri, match_hmac LIMIT {limit:UInt32}",
                params={**params, "after_uri": after[0], "after_key": after[1], "limit": _PAGE},
                settings=decision_settings(),
            )
        out += [dict(r) for r in rows]
        if len(rows) < _PAGE:
            return out
        after = (str(rows[-1]["source_uri"]), str(rows[-1]["match_hmac"]))


def _of_document(document: object) -> dict[str, Any]:
    """The parameters of `_OF_DOCUMENT` for the document version `document` (its row, as
    stored)."""
    label = label_scope.carried(document, label_scope.DEPENDENT_COLUMNS)
    return {"set": label["label_set_id"], "removed": label["reach_removed"]}


async def rows_of(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    document: DocumentRow,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every row at the address of the document whose live version `document` is (its
    row, as stored), every column but `version`: what a move copies to where the document
    goes. The rows that carry its label (`_OF_DOCUMENT`), and in a namespace a held row an
    older build wrote that the write of that version placed (`_PLACED_UNTIED`, by the
    references of the placeholders its text holds), so a move keeps the document's own
    held values. Any other row an older build wrote stays, and goes with the source's
    purge: a released or purged one, whichever build decided on it, which a purge's carry
    can place at the live revision under its reference whatever document it was decided
    on, so the copy's next write screens its value by the policy (fail closed), and in a
    derived shadow every one, which may be another label's document's and is no decision
    for a writer with a scope there. One read per list of references a parameter carries.
    A decision statement: a row it misses leaves a placeholder with no value, or drops a
    person's decision."""
    client = ch or _default_client()
    params = {"org": org, "ns": namespace, "uri": source_uri, **_of_document(document)}
    placed = {} if naming.is_shadow(namespace) else screen.placeholders(document.content)
    out: dict[str, dict[str, Any]] = {}
    for part in list(ch_params.chunks(sorted(placed))) or [[]]:
        where, more = _OF_DOCUMENT, {}
        if part:
            where = f"({_OF_DOCUMENT} OR {_PLACED_UNTIED})"
            more = {"rev": document.revision, "refs": part}
        rows = await _paged(
            client,
            _ROW_COLUMNS,
            f"source_uri = {{uri:String}} AND {where}",
            {**params, **more},
            "knowledge.screen.moved",
        )
        out.update((str(r["match_hmac"]), r) for r in rows)
    return list(out.values())


async def restore(
    inserted: Sequence[Mapping[str, Any]],
    replaced: Sequence[Mapping[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Take back `inserted`, the held rows of one namespace's writes whose document rows
    did not land: `replaced`, the stored rows they replaced (`stored_rows`), inserted
    again past them, and the rows of values none replaced deleted at the revision they
    were inserted at."""
    if not inserted:
        return
    client = ch or _default_client()
    org, namespace = inserted[0]["org"], inserted[0]["namespace"]
    await insert_held([encodable_row(dict(r)) for r in replaced], ch=client)
    back = {(r["source_uri"], r["match_hmac"]) for r in replaced}
    gone = sorted(
        {
            (str(r["source_uri"]), str(r["match_hmac"]), int(r["revision"]))
            for r in inserted
            if (r["source_uri"], r["match_hmac"]) not in back
        }
    )
    for part in ch_params.chunks(gone):
        with query_tag("knowledge.screen.restore"):
            await client.execute(
                f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
                "AND (source_uri, match_hmac, revision) IN "
                "{gone:Array(Tuple(String, String, UInt64))}",
                params={"org": org, "ns": namespace, "gone": part},
            )


async def decisions_for(
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    *,
    scope: LabelScope | None,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Decision]]:
    """{source_uri: {match_hmac: state}} of the documents' values whose rows `scope`, the
    label scope the write decides over the document at the address with, admits
    (`_readable_term`); every row with no scope, as such a write decides over the document
    as read. One statement for each list of addresses a parameter carries. A row the scope
    leaves out answers as none, and the statements are those of an address that holds no
    such row. A decision statement: what it answers lets a value back into the text."""
    client = ch or _default_client()
    out: dict[str, dict[str, Decision]] = {}
    for part in ch_params.chunks(sorted(set(source_uris))):
        params: dict[str, Any] = {"org": org, "ns": namespace, "uris": part}
        readable = _readable_term(namespace, scope, params)
        rows = await _paged(
            client,
            "source_uri, match_hmac, state",
            f"source_uri IN {{uris:Array(String)}} AND {readable}",
            params,
            "knowledge.screen.decisions",
        )
        for r in rows:
            if r["state"] in STATES:
                out.setdefault(str(r["source_uri"]), {})[str(r["match_hmac"])] = r["state"]
    return out


def _readable_term(namespace: str, scope: LabelScope | None, params: dict[str, Any]) -> str:
    """The rows of `namespace` a writer under `scope` reads, as one term, its values bound
    in `params`: with no scope, every row. Else, in a shadow, a row that carries its
    version's label and that `namespaces_sql` keeps of the shadows alone: a label set the
    scope reads (bound by id; where the sets are stored in ClickHouse, `admit`, past
    `SHADOW_IDS_BOUND_MAX` ids and in a capped shadow judged by its entries in SQL, while
    under the Postgres authority every readable id is bound, as every labelled read binds
    them there), no removal the scope leaves out, and no version a publication request
    lets in. In a target, every row when `scope` keeps all of them whatever removals they
    carry (`LabelScope.leaves_out`), else a row that carries its label and no removal the
    scope leaves out. So a decision on another label's document at the address, on one
    whose removal the writer lacks, or on one whose row carries no label to judge, is
    none."""
    if scope is None:
        return "1"
    if naming.is_shadow(namespace):
        shadows = label_scope.without_requested(label_scope.shadows_alone(scope))
        return f"(label_carried = 1 AND {label_scope.namespaces_sql(shadows, params, prefix='hr')})"
    target = naming.target_of(namespace)
    if scope.leaves_out(target):
        return f"(label_carried = 1{label_scope.removals_and(scope, target, params, prefix='hr')})"
    return "1"


async def held_by_ref(
    org: str,
    namespace: str,
    source_uri: str,
    refs: Collection[str],
    *,
    scope: LabelScope | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The document's held rows whose placeholder reference (`screen.ref`) is among
    `refs` and that `scope`, the label scope the write decides over the document at the
    address with, reads (`_readable_term`; every row with none): the values an earlier
    write held that a later text of the document keeps; one read for each list of
    references a parameter carries. A placeholder of a row the scope leaves out is text,
    as one no row holds. A decision statement: a row it misses keeps a preview of words
    the text lost, and its value goes with the revision that last placed it."""
    client = ch or _default_client()
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(refs)):
        params: dict[str, Any] = {"org": org, "ns": namespace, "uri": source_uri, "refs": part}
        readable = _readable_term(namespace, scope, params)
        out += await _paged(
            client,
            f"org, namespace, source_uri, item_id, {_CARRIED_COLUMNS}",
            "source_uri = {uri:String} AND state = 'held' "
            f"AND placeholder_ref IN {{refs:Array(String)}} AND {readable}",
            params,
            "knowledge.screen.carried",
        )
    return out


async def retire_absent(
    org: str,
    namespace: str,
    kept: Mapping[str, Collection[str]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the documents' held rows whose value their new text no longer holds a
    placeholder of (`kept`: by source_uri, the placeholder references the text holds),
    so the sealed copy and the preview of a value a document dropped go with it; one
    statement for each list of pairs a parameter carries. A released or purged row stays:
    its decision applies to the next copy of the value."""
    client = ch or _default_client()
    pairs = {uri: [(uri, ref) for ref in sorted(refs)] for uri, refs in kept.items()}

    def widths(uri: str) -> tuple[int, int]:  # the bytes a document adds to each parameter
        return ch_params.rendered_width(uri), sum(map(ch_params.rendered_width, pairs[uri]))

    for part in ch_params.chunks_multi(sorted(kept), widths=widths):
        with query_tag("knowledge.screen.retire"):
            await client.execute(
                f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
                "AND source_uri IN {uris:Array(String)} AND state = 'held' "
                "AND (source_uri, placeholder_ref) NOT IN {kept:Array(Tuple(String, String))}",
                params={
                    "org": org,
                    "ns": namespace,
                    "uris": part,
                    "kept": [p for uri in part for p in pairs[uri]],
                },
            )


class HeldScanTooLarge(Exception):
    """A read of held rows that judges their documents' labels passed
    `knowledge_source_held_max_rows_to_read`."""


async def _read(
    client: _CHClient, sql: str, params: dict[str, Any], *, budgeted: bool
) -> list[dict[str, Any]]:
    """The rows of `sql`. A `budgeted` statement, one that carries a label term, reads at
    most `knowledge_source_held_max_rows_to_read` rows and raises `HeldScanTooLarge`
    past them, so it never answers from part of its rows. The term reads a granule of
    `loom.documents` for each held address in every month partition, up to the
    namespace's documents, and the count runs on every source list."""
    if not budgeted:
        return await client.query_all(sql, params=params)
    try:
        return await client.query_all(
            sql,
            params=params,
            settings={
                "max_rows_to_read": settings.knowledge_source_held_max_rows_to_read,
                "read_overflow_mode": "throw",
            },
        )
    except DatabaseError as e:
        if error_code(e) == TOO_MANY_ROWS_CODE:
            raise HeldScanTooLarge from e
        raise


async def listed(
    org: str,
    namespace: str,
    source_name: str,
    after: tuple[str, str],
    *,
    limit: int,
    scope: LabelScope,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` held rows of the source's documents in key order after `after`, a
    (source_uri, match_hmac) position, less the rows of a document the request's `scope`
    of the namespace hides (`_label_admitted_term`): what the held list shows of each,
    never the sealed value. Raises `HeldScanTooLarge` where that term's statement would
    read more than `knowledge_source_held_max_rows_to_read` rows."""
    client = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "name": source_name,
        "after_uri": after[0],
        "after_key": after[1],
        "limit": limit,
    }
    admitted = _label_admitted_term(
        scope,
        namespace,
        params,
        "source_name = {name:String} AND source_uri >= {after_uri:String}",
    )
    with query_tag("knowledge.held.list"):
        rows = await _read(
            client,
            "SELECT item_id, source_uri, match_hmac, kind, revision, chunk_idx, preview, held_at "
            f"FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {name:String} "
            "AND state = 'held' AND removed = 0 "
            "AND (source_uri, match_hmac) > ({after_uri:String}, {after_key:String})"
            f"{admitted} ORDER BY source_uri, match_hmac LIMIT {{limit:UInt32}}",
            params,
            budgeted=bool(admitted),
        )
    return [dict(r) for r in rows]


def _label_admitted_term(
    scope: LabelScope, namespace: str, params: dict[str, Any], candidates: str
) -> str:
    """A term that keeps a held row of `namespace` only where `scope` admits the newest
    `loom.documents` row of its document there, a deleted one included, as
    `documents.label_hidden` judges a document; '' while the condition leaves no row of
    `namespace` out, as it then admits every one. Its values are bound in `params`, beside
    `org` and `ns`. The held rows are read as unlabelled (`label_scope.UNLABELLED_TABLES`),
    and a row an older build wrote carries no label (`label_carried` 0): the document's
    newest row carries the label, which any write of the document may change, so the
    statement that reads the held rows judges that row.

    The term adds two reads to the statement. A pass over the namespace's held rows that
    match `candidates`, unmerged, collects their addresses: the key holds no source, so it
    reads every source's rows in the key range `candidates` bounds and keeps the source's.
    The documents at those addresses are then read by key and merged, their key, version
    and label columns alone. `loom.documents` is partitioned by month, so each address
    costs a granule in every partition, and once the held documents outnumber a
    partition's granules the read covers the namespace's documents. It reads past a hidden
    document's held rows and its row, and neither reaches the statement's answer or how
    many rows it answers. An address with no row in `loom.documents` keeps none of its
    held rows: under the Postgres authority a document whose head is committed and not
    yet published there is left out until it is."""
    if not scope.leaves_out(namespace):
        return ""
    names = label_scope.namespaces_sql(label_scope.without_shadows(scope), params, prefix="lh")
    # Unmerged, the held rows' addresses are a superset of those of the merged rows the
    # statement keeps: the version FINAL keeps is one of them.
    return (
        " AND source_uri IN (SELECT source_uri FROM loom.documents FINAL"
        f" WHERE org = {{org:String}} AND {names} AND source_uri IN"
        " (SELECT source_uri FROM loom.knowledge_held_items"
        " WHERE org = {org:String} AND namespace = {ns:String} AND state = 'held'"
        f" AND removed = 0 AND {candidates}))"
    )


async def item(
    org: str, namespace: str, source_name: str, item_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The source's held row `item_id` names, in any state, every column; None when there
    is none. It reads the namespace's rows by their key prefix: rows exist
    only for held values, and a document that drops one deletes its row. A decision
    statement: what it answers is released or purged."""
    client = ch or _default_client()
    with query_tag("knowledge.held.item"):
        rows = await client.query_all(
            f"SELECT {_ROW_COLUMNS}, version FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND item_id = {id:String} "
            "AND source_name = {name:String} AND removed = 0 LIMIT 1",
            params={"org": org, "ns": namespace, "id": item_id, "name": source_name},
            settings=decision_settings(),
        )
    return dict(rows[0]) if rows else None


async def carry_decisions(
    org: str, namespace: str, floors: Mapping[str, int], *, ch: _CHClient | None = None
) -> None:
    """Each released or purged row of the documents at a revision below its address's
    floor (`floors`: source_uri -> revision), stored again at the floor with no
    placeholders, sealed value or preview: a purge of the versions below keeps every
    person's decision, and none of the purged revisions' text. One statement, run in
    ClickHouse; the addresses and floors fit one parameter each (`document_purge`'s
    slices). A decision statement: a row it misses loses a person's decision."""
    uris = sorted(floors)
    client = ch or _default_client()
    # Sequential: a decision inserted just before, on another replica, is read too.
    with query_tag("knowledge.held.carry"), sequential_reads():
        await client.execute(
            f"INSERT INTO {TABLE} SELECT * REPLACE ({_FLOOR} AS revision, "
            "CAST([], 'Array(UInt32)') AS char_starts, '' AS preview, '' AS sealed_span, "
            f"{_NEWER} AS version) FROM (SELECT * FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_uri IN {uris:Array(String)} AND state != 'held' AND removed = 0 "
            f"AND revision < {_FLOOR})",
            params={"org": org, "ns": namespace, "uris": uris, "revs": [floors[u] for u in uris]},
            settings=decision_settings(),
        )


async def relabel(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    was: object,
    label: Mapping[str, Any],
    ch: _CHClient | None = None,
) -> None:
    """The rows at the address of the document whose version `was` is (its row before a
    relabel in place, as stored), by its label (`_OF_DOCUMENT`), each stored again past
    itself with `label`, that of the version the relabel stored (`label_of` its row):
    their decisions follow the document to its new readers, and leave those it no longer
    has. One statement, run in ClickHouse. A row an older build wrote keeps no label.
    Each row is stored one version past itself, below the version a decision on a row
    the namespace held takes (`insert_held`, past every row of the namespace and one
    more). So a release or a purge that this relabel lands between the op's read of the
    row and its decision stores its decision over the moved row: the decision puts the
    row back on the old label, the new readers read no decision on its value, and the
    screen applies the policy to it. A decision statement: a row it misses keeps its
    decision from the document's readers."""
    client = ch or _default_client()
    columns = label_of(label)
    # Sequential: a decision inserted just before, on another replica, is read too.
    with query_tag("knowledge.held.relabel"), sequential_reads():
        await client.execute(
            f"INSERT INTO {TABLE} SELECT * REPLACE ({{to_set:UInt64}} AS label_set_id, "
            "{to_removed:Array(String)} AS reach_removed, toUInt8(1) AS label_carried, "
            f"version + 1 AS version) FROM (SELECT * FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            f"AND source_uri = {{uri:String}} AND removed = 0 AND {_OF_DOCUMENT})",
            params={
                "org": org,
                "ns": namespace,
                "uri": source_uri,
                **_of_document(was),
                "to_set": columns["label_set_id"],
                "to_removed": columns["reach_removed"],
            },
            settings=decision_settings(),
        )


async def drop_superseded(
    org: str,
    namespace: str,
    source_uri: str,
    match_hmac: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the versions of one value's row older than `version`, its purge's decision:
    they still hold the sealed value until a merge would drop them."""
    client = ch or _default_client()
    with query_tag("knowledge.held.purge"):
        await client.execute(
            f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
            "AND source_uri = {uri:String} AND match_hmac = {key:String} "
            "AND version < {v:UInt64}",
            params={
                "org": org,
                "ns": namespace,
                "uri": source_uri,
                "key": match_hmac,
                "v": version,
            },
        )


async def held_counts(
    org: str,
    namespace: str,
    source_names: Collection[str],
    *,
    cap: int,
    scope: LabelScope,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """{source_name: held rows, at most `cap`} of the sources whose documents hold a held
    value, less the rows of a document the request's `scope` of the namespace hides
    (`_label_admitted_term`); one grouped statement for each list of names a parameter
    carries. Raises `HeldScanTooLarge` where that term's statement would read more than
    `knowledge_source_held_max_rows_to_read` rows."""
    client = ch or _default_client()
    out: dict[str, int] = {}
    for part in ch_params.chunks(sorted(set(source_names))):
        params: dict[str, Any] = {
            "org": org,
            "ns": namespace,
            "names": part,
            "cap": cap,
            "limit": len(part),
        }
        admitted = _label_admitted_term(
            scope, namespace, params, "source_name IN {names:Array(String)}"
        )
        with query_tag("knowledge.held.count"):
            rows = await _read(
                client,
                f"SELECT source_name, least(count(), {{cap:UInt32}}) AS n FROM {TABLE} FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND source_name IN {names:Array(String)} AND state = 'held' AND removed = 0"
                f"{admitted} GROUP BY source_name LIMIT {{limit:UInt32}}",
                params,
                budgeted=bool(admitted),
            )
        out |= {str(r["source_name"]): int(r["n"]) for r in rows}
    return out
