"""Every statement on `loom.decision_sources`, the lineage edges of the extractor's
decisions (docs/architecture/decision-lineage.md), but one: the semi-join a decision
filter adds to a memory read's statement (`server/memory/domain/decision_filters.py`,
`origin_sql`), whose condition on the edges `keys_of_origin` here shares.

No writer rewrites a stored edge from its own copy: `set_edge_state` and `rewrite_edges`
land only while the edge's head is still at the version its caller read, at that version
+ 1, and `drop_edges` deletes only up to it. The erasure scrubs stamp above every version
they read (`server/erasure/store/steps_lineage.py`), so a stale act can neither bring an
erased quote back nor replace the `erasure` cause, and `drop_edges` deletes a stamped edge
only for the cascade applying a removal's plan, which names each edge to go
(`any_state`). The one write of an own copy is the extractor's put-back of an edge its
retire dropped (`decision_extract._put_back`): at the version read, so a stamp written
since outranks it, and only while the key's newest version is a principal's delete of
the row, which a namespace erasure or a purge does not leave. Every list a caller sizes
is bound a slice at a time, each within one form field (`ch_params`)."""

from __future__ import annotations

import contextlib
import functools
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final, Literal, NamedTuple

from server.core import ch_params, governance_journal, label_scope, request_work
from server.core.ch import decision_reads, own_write_reads, sequential_reads
from server.core.ch_writes import committed_insert_settings
from server.core.datetimes import to_naive_utc
from server.core.errors import PreconditionFailedError
from server.core.naming import key_names, shadow_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.domain.decision_filters import edge_rows_sql
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import (
    DECIDABLE_STATUSES,
    ERASURE_CAUSE,
    EXTRACTOR_ACTORS,
    EXTRACTOR_AGENT,
    EXTRACTOR_ROWS_SQL,
    MOVED_CAUSE,
    ORPHANED_CAUSE,
    PR_ADDRESS_PATTERN,
    UNKNOWN_LABEL,
    LineageEdge,
    MemoryKey,
    PurgedLabel,
    citation_prefix,
    flags_from_json,
    flags_to_json,
    joined_label,
    quote_sha256,
    quotes_from_json,
    quotes_to_json,
)
from server.memory.store.sql import attested_sql

TABLE: Final = "loom.decision_sources"
# The columns a read decodes into a LineageEdge (org is the caller's).
_COLUMNS: Final = (
    "namespace, agent, user_id, session_id, memory_key, doc_namespace, source_uri, memory_id,"
    " source_name, section, doc_revision, origin, item_type, item_time, quotes,"
    " outcome_quote_sha256, check_flags, state, cause, kept_by, pass_id, judged_version,"
    " doc_user_id, changed_at, version, said_at, speaker, speaker_keys, record_ids, scope, stance"
)
# Every column of the table in DDL order: the column list of each INSERT ... SELECT here
# (tests/unit/test_decision_sources_store.py pins it to the dumped schema).
_TABLE_COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "doc_namespace",
    "source_uri",
    "memory_id",
    "source_name",
    "doc_user_id",
    "section",
    "doc_revision",
    "origin",
    "item_type",
    "item_time",
    "quotes",
    "outcome_quote_sha256",
    "check_flags",
    "state",
    "cause",
    "kept_by",
    "pass_id",
    "judged_version",
    "changed_at",
    "version",
    "said_at",
    "speaker",
    "speaker_keys",
    "record_ids",
    "scope",
    "stance",
    "purged_label",
)
# The sort key after its org, and a list of such keys.
_KEY: Final = "(namespace, agent, user_id, session_id, memory_key, doc_namespace, source_uri)"
_KEY_COLUMNS: Final = _KEY[1:-1]
_KEY_TYPE: Final = "Tuple(String, String, String, String, String, String, String)"
_KEYS: Final = f"{{keys:Array({_KEY_TYPE})}}"
# The extractor's team rows; `_PREFIX` of one namespace, and `_SERVED_PREFIX` with the
# request's label condition in a read that serves rows (`label_scope.fill`): the whole
# condition on `loom.memory` after FINAL, the names alone on the edges, which hold no
# label column.
_PREFIX: Final = f"org = {{org:String}} AND namespace = {{ns:String}} AND {EXTRACTOR_ROWS_SQL}"
_SERVED_PREFIX: Final = f"org = {{org:String}} AND /*label*/ AND {EXTRACTOR_ROWS_SQL}"
_EDGE_PREFIX: Final = f"org = {{org:String}} AND /*key*/ AND {EXTRACTOR_ROWS_SQL}"
NIL_UUID: Final = "00000000-0000-0000-0000-000000000000"
# not a setting: a read of a document's edges that answers more is a defect, not a page.
_DOCUMENT_EDGES_MAX: Final = 100_000

EdgeKey = tuple[str, str, str, str, str, str, str]


def edge_key(edge: LineageEdge) -> EdgeKey:
    """The edge's sort key after its org."""
    return (*edge.key, edge.doc_namespace, edge.source_uri)


def _blank_key(edge: LineageEdge) -> EdgeKey:
    """Where a deleted edge of `edge`'s key and document namespace is written: no address."""
    return (*edge.key, edge.doc_namespace, "")


def _decode(org: str, r: Mapping[str, Any]) -> LineageEdge:
    return LineageEdge(
        org=org,
        key=(
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        ),
        doc_namespace=str(r["doc_namespace"]),
        source_uri=str(r["source_uri"]),
        memory_id=str(r["memory_id"]),
        section=str(r["section"]),
        doc_revision=int(r["doc_revision"]),
        origin=str(r["origin"]),
        item_type=str(r["item_type"]),
        item_time=r["item_time"],
        quotes=quotes_from_json(str(r["quotes"])),
        outcome_quote_sha256=str(r["outcome_quote_sha256"]),
        check_flags=flags_from_json(str(r["check_flags"])),
        state=str(r["state"]),
        cause=str(r["cause"]),
        kept_by=str(r["kept_by"]),
        pass_id=str(r["pass_id"]),
        changed_at=r["changed_at"],
        source_name=str(r["source_name"]),
        judged_version=int(r["judged_version"]),
        doc_user_id=str(r["doc_user_id"]),
        version=int(r["version"]),
        said_at=r["said_at"],
        speaker=str(r["speaker"]),
        speaker_keys=tuple(str(k) for k in r["speaker_keys"]),
        record_ids=tuple(str(i) for i in r["record_ids"]),
        scope=str(r["scope"]),
        stance=str(r["stance"]),
    )


def _outcome_sha256(edge: LineageEdge) -> str:
    """The edge's outcome quote hash, else that of its first quote; '' with no quote."""
    if edge.outcome_quote_sha256 or not edge.quotes:
        return edge.outcome_quote_sha256
    return quote_sha256(edge.quotes[0].text)


def _row(edge: LineageEdge, version: int) -> dict[str, Any]:
    """An edge as one full row; `changed_at` is the table's default."""
    return {
        "org": edge.org,
        "namespace": edge.key[0],
        "agent": edge.key[1],
        "user_id": edge.key[2],
        "session_id": edge.key[3],
        "memory_key": edge.key[4],
        "doc_namespace": edge.doc_namespace,
        "source_uri": edge.source_uri,
        "memory_id": edge.memory_id,
        "source_name": edge.source_name,
        "doc_user_id": edge.doc_user_id,
        "section": edge.section,
        "doc_revision": edge.doc_revision,
        "origin": edge.origin,
        "item_type": edge.item_type,
        "item_time": edge.item_time,
        "quotes": quotes_to_json(edge.quotes),
        "outcome_quote_sha256": _outcome_sha256(edge),
        "check_flags": flags_to_json(edge.check_flags),
        "state": edge.state,
        "cause": edge.cause,
        "kept_by": edge.kept_by,
        "pass_id": edge.pass_id,
        "judged_version": edge.judged_version,
        "version": version,
        "said_at": edge.said_at,
        "speaker": edge.speaker,
        "speaker_keys": list(edge.speaker_keys),
        "record_ids": list(edge.record_ids),
        "scope": edge.scope,
        "stance": edge.stance,
    }


def _one_org(edges: Sequence[LineageEdge]) -> str:
    orgs = {e.org for e in edges}
    if len(orgs) != 1:
        raise ValueError(f"edges of one org expected, got {sorted(orgs)}")
    return orgs.pop()


def _read_copies(edges: Sequence[LineageEdge]) -> None:
    """Refuse a rewrite of an edge not read from the store: it names no version to land
    over."""
    if any(e.version <= 0 for e in edges):
        raise ValueError("an edge rewrite needs the version its copy was read at")


async def write_edges(
    edges: Sequence[LineageEdge],
    *,
    version: int | None = None,
    at_read: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """New edges, one insert of full rows at `version` (`time_ns()` when None), or with
    `at_read` each at the version it was read at; quotes cut and capped. Only for a key
    with no stored head at the edge's address (none, or only an address-less `deleted`
    row): a stored edge is rewritten by `set_edge_state` or `rewrite_edges`. A writer that
    read the absence a while before passes the time of that read, and one that writes back
    edges it dropped passes `at_read`, so an edge another writer added since outranks its
    own under FINAL."""
    if not edges:
        return
    at = time.time_ns() if version is None else version
    rows = [_row(e, e.version if at_read else at) for e in edges]
    await (ch or _default_client()).insert(TABLE, rows, settings=committed_insert_settings())


async def edges_of_decisions(
    org: str, keys: Sequence[MemoryKey], *, ch: _CHClient | None = None
) -> dict[MemoryKey, list[LineageEdge]]:
    """Every edge of each decision key, any state, each at its stored head."""
    if not keys:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT {_COLUMNS} FROM loom.decision_sources FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:Array(Tuple(String, String, String, String, String, String))}}""",
        {"keys": sorted({(org, *k) for k in keys})},
        "keys",
    )
    out: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for r in rows:
        edge = _decode(org, r)
        out[edge.key].append(edge)
    return dict(out)


async def clock(*, ch: _CHClient | None = None) -> datetime:
    """The store's clock, which stamps an edge's `changed_at`, as naive UTC to the
    millisecond."""
    row = await (ch or _default_client()).query_one("SELECT now64(3, 'UTC') AS now")
    now = row["now"] if row else None
    if not isinstance(now, datetime):
        raise RuntimeError("ClickHouse answered no clock")
    return to_naive_utc(now)


async def edges_of_documents(
    org: str,
    doc_namespace: str,
    uris: Sequence[str],
    *,
    namespace: str | None = None,
    ch: _CHClient | None = None,
) -> list[LineageEdge]:
    """The edges citing `uris` of `doc_namespace`, any state: of the extractor's decisions
    in `namespace`, or in every namespace of the org with None. The edges are read
    whatever their decisions' rows the caller is served, and what a caller reads next is
    keyed by them, so in an org that may hold a labelled row the request holds its store
    figures back before the read, whatever it finds (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    scope = (
        f"{_PREFIX} AND doc_namespace = {{dns:String}}"
        if namespace is not None
        else "org = {org:String} AND doc_namespace = {dns:String}"
    )
    out: list[LineageEdge] = []
    for part in ch_params.chunks(sorted(set(uris))):
        rows = await (ch or _default_client()).query_all(
            f"""SELECT {_COLUMNS} FROM loom.decision_sources FINAL
            WHERE {scope} AND source_uri IN {{uris:Array(String)}}
            LIMIT {{lim:UInt32}}""",
            {"org": org, "ns": namespace, "dns": doc_namespace, "uris": part}
            | {"lim": _DOCUMENT_EDGES_MAX + 1},
        )
        if len(rows) > _DOCUMENT_EDGES_MAX:
            raise RuntimeError(f"more than {_DOCUMENT_EDGES_MAX} edges cite one slice of documents")
        out += [_decode(org, r) for r in rows]
    return out


async def edges_of_source(
    org: str,
    namespace: str,
    source_name: str,
    *,
    after: tuple[str, str] = ("", ""),
    limit: int,
    uri_suffix: str = "",
    ch: _CHClient | None = None,
) -> list[LineageEdge]:
    """The extractor's edges in `namespace` citing `source_name`'s documents of the same
    namespace whose address ends in `uri_suffix` (a mirrored source's `#<id>`, by which a
    mirror's documents are its own), any state but `deleted`, in (memory_key, source_uri)
    order past `after`, at most `limit`: one keyset page over the table's sort-key
    prefix."""
    rows = await (ch or _default_client()).query_all(
        f"""SELECT {_COLUMNS} FROM loom.decision_sources FINAL
        WHERE {_PREFIX} AND doc_namespace = {{ns:String}} AND source_name = {{name:String}}
          AND endsWith(source_uri, {{suffix:String}})
          AND state != 'deleted' AND (memory_key, source_uri) > ({{key:String}}, {{uri:String}})
        ORDER BY memory_key, source_uri
        LIMIT {{lim:UInt32}}""",
        {
            "org": org,
            "ns": namespace,
            "name": source_name,
            "suffix": uri_suffix,
            "key": after[0],
            "uri": after[1],
            "lim": limit,
        },
    )
    return [_decode(org, r) for r in rows]


def _state_widths(item: tuple[LineageEdge, int, PurgedLabel], *, labelled: bool) -> tuple[int, ...]:
    """What one edge adds to {keys}, {vers} and {jvs}, and when `labelled` (the deleted
    form) to {labels}."""
    edge, jv, label = item
    widths = (
        ch_params.rendered_width(edge_key(edge)),
        ch_params.rendered_width(edge.version),
        ch_params.rendered_width(jv),
    )
    return (*widths, ch_params.rendered_width(_bound(label))) if labelled else widths


def _outer_columns(replaced: Mapping[str, str]) -> str:
    """The INSERT ... SELECT list: each table column as stored, unless `replaced` gives
    its expression. No alias, so no expression or check reads a shadowed column."""
    return ", ".join(replaced.get(c, c) for c in _TABLE_COLUMNS)


def _rewrite_sql(replaced: Mapping[str, str], *, row: str = "", unless: str = "") -> str:
    """The rewrite of each head in {keys} still at its version in {vers}; `row` adds
    columns to the inner read, which `replaced` may name, and `unless` a condition on the
    stored head under which it is not rewritten."""
    held = f" AND NOT ({unless})" if unless else ""
    return f"""INSERT INTO loom.decision_sources ({", ".join(_TABLE_COLUMNS)})
    SELECT {_outer_columns(replaced)}
    FROM (SELECT *, indexOf({_KEYS}, {_KEY}) AS i{row}
          FROM loom.decision_sources FINAL
          WHERE org = {{org:String}} AND {_KEY} IN {_KEYS})
    WHERE version = arrayElement({{vers:Array(UInt64)}}, i){held}"""


_STATE_COLUMNS: Final = {
    "state": "{state:String}",
    "cause": "{cause:String}",
    "kept_by": "{kept_by:String}",
    "pass_id": "{pass_id:String}",
    "judged_version": "if({jv_set:UInt8}, arrayElement({jvs:Array(UInt64)}, i), judged_version)",
    # A retired edge's restore window runs from its state change only.
    "changed_at": "if(state != {state:String}, now64(3), changed_at)",
    "version": "version + 1",
}
# A speaker and its person keys go with the quotes they label.
_NO_TEXT: Final = {
    "quotes": "'[]'",
    "check_flags": "'[]'",
    "speaker": "''",
    "speaker_keys": "[]",
}
_NO_ADDRESS: Final = {**_NO_TEXT, "section": "''", "source_uri": "''", "doc_user_id": "''"}
# The label each edge in {keys} writes to `purged_label`, bound beside it in {labels}. The
# column's default is `lineage.UNKNOWN_LABEL`, which names no namespace.
_LABEL: Final = "arrayElement({labels:Array(Tuple(String, Array(String)))}, i)"
# The heads in {keys} whose key and document namespace hold, in their address-less row
# ({blank}), a deletion the cascade's counts take (`_COUNTED`: any cause but a move's): a
# decision purged for good here, which a move's clean-up (cause `moved`) does not write
# over, as that decision's deletion counts only by its row.
_COUNTED_DELETION_HELD: Final = f"""(namespace, agent, user_id, session_id, memory_key,
        doc_namespace)
      IN (SELECT namespace, agent, user_id, session_id, memory_key, doc_namespace
          FROM loom.decision_sources FINAL
          WHERE org = {{org:String}} AND {_KEY} IN {{blank:Array({_KEY_TYPE})}}
            AND state = 'deleted' AND cause != {{moved:String}})"""
# The label each edge of the decisions in {keys} records but a deleted one, with its id and
# version.
_DECISION_LABELS: Final = f"""SELECT {_KEY_COLUMNS}, toString(memory_id) AS memory_id, version,
    purged_label.namespace AS label_namespace, purged_label.reach_removed AS label_removed
    FROM loom.decision_sources FINAL
    PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
             IN {{keys:Array(Tuple(String, String, String, String, String, String))}}
    WHERE state != 'deleted'"""


def _bound(label: PurgedLabel) -> tuple[str, list[str]]:
    """A label as {labels} binds it."""
    namespace, removed = label
    return (namespace, list(removed))


_READ_BACK: Final = f"""SELECT {_KEY_COLUMNS}, version, state, cause, kept_by, pass_id,
    judged_version, quotes
    FROM loom.decision_sources FINAL
    WHERE org = {{org:String}} AND {_KEY} IN {_KEYS}"""
_DELETED_READ_BACK: Final = f"""SELECT {_KEY_COLUMNS}, state, cause, pass_id
    FROM loom.decision_sources FINAL
    WHERE org = {{org:String}} AND ({_KEY} IN {_KEYS}
       OR {_KEY} IN {{blank:Array({_KEY_TYPE})}})"""
_DELETE_READ: Final = f"""DELETE FROM loom.decision_sources
    WHERE org = {{org:String}} AND {_KEY} IN {_KEYS}
      AND version <= arrayElement({{vers:Array(UInt64)}}, indexOf({_KEYS}, {_KEY}))"""


def _key_of(r: Mapping[str, Any]) -> EdgeKey:
    return (
        str(r["namespace"]),
        str(r["agent"]),
        str(r["user_id"]),
        str(r["session_id"]),
        str(r["memory_key"]),
        str(r["doc_namespace"]),
        str(r["source_uri"]),
    )


def _judged(
    edges: Sequence[LineageEdge], judged_version: int | Mapping[MemoryKey, int] | None
) -> list[int]:
    """The judged version each edge is written with; its stored one for None."""
    if judged_version is None:
        return [e.judged_version for e in edges]
    if isinstance(judged_version, int):
        return [judged_version] * len(edges)
    return [int(judged_version[e.key]) for e in edges]


async def set_edge_state(
    edges: Sequence[LineageEdge],
    *,
    state: str,
    cause: str = "",
    kept_by: str = "",
    pass_id: str = "",
    judged_version: int | Mapping[MemoryKey, int] | None = None,
    scrub_text: bool = False,
    recorded_label: bool = False,
    left_there: bool = False,
    ch: _CHClient | None = None,
) -> int:
    """Rewrite each edge's state from its STORED head, never from the caller's copy, while
    that head is still at `edge.version`, at `edge.version + 1`: only state, cause,
    kept_by, pass_id, judged_version (per key from a mapping, for all from an int, as
    stored for None) and changed_at (on a state change) are replaced. `scrub_text` (a keep
    under a privacy cause) also empties quotes and check flags. State `deleted` writes the
    key's address-less row and deletes each edge's read version and older; with cause
    `erasure` (a purge the residue check confirmed) every edge of the keys goes, unless
    `left_there`: the purge left each key's rows under its other name, which the lineage
    worker's residue pass finds by these `deleted` edges (`decision_residue`). The
    address-less row records no label, or with `recorded_label`, a purge's, the one its
    key's edges record (`_kept_labels`). A move's clean-up (cause `moved`) writes no
    address-less row where that row holds a deletion the counts take, an earlier
    decision's purge for good, which stays (`_COUNTED_DELETION_HELD`). Answers the edges
    written, read back: an edge rewritten since its read is not, and the caller leaves it
    to its next read."""
    if not edges:
        return 0
    _read_copies(edges)
    org = _one_org(edges)
    client = ch or _default_client()
    if state == "deleted" and cause == ERASURE_CAUSE and not left_there:
        with governance_journal.not_journalled("store.derived"):
            return await _delete_keys(org, edges, client)
    if state == "deleted" and any(e.state == "deleted" for e in edges):
        raise ValueError("a deleted edge is already address-less")
    jvs = _judged(edges, judged_version)
    params: dict[str, Any] = {
        "org": org,
        "state": state,
        "cause": cause,
        "kept_by": kept_by,
        "pass_id": pass_id,
        "jv_set": int(judged_version is not None),
    }
    replaced = {**_STATE_COLUMNS}
    labels = [UNKNOWN_LABEL] * len(edges)
    if state == "deleted":
        replaced |= _NO_ADDRESS | {"purged_label": _LABEL}
        if recorded_label:
            labels = await _kept_labels(client, org, edges)
    if scrub_text:
        replaced |= _NO_TEXT
    # A move's clean-up leaves a deletion the counts take in the row it would write.
    moved = state == "deleted" and cause == MOVED_CAUSE
    rewrite = _rewrite_sql(replaced, unless=_COUNTED_DELETION_HELD if moved else "")
    written = 0
    items = list(zip(edges, jvs, labels, strict=True))
    widths = functools.partial(_state_widths, labelled=state == "deleted")
    for part in ch_params.chunks_multi(items, widths=widths):
        bound = params | {
            "keys": [edge_key(e) for e, _, _ in part],
            "vers": [e.version for e, _, _ in part],
            "jvs": [jv for _, jv, _ in part],
        }
        with own_write_reads():
            if state == "deleted":
                bound["labels"] = [_bound(label) for _, _, label in part]
                if moved:
                    bound |= {
                        "blank": sorted({_blank_key(e) for e, _, _ in part}),
                        "moved": MOVED_CAUSE,
                    }
                await client.execute(rewrite, bound)
                # a purge's own path (`decision.purge`) does not hold the lineage
                with governance_journal.not_journalled("store.derived"):
                    await client.execute(
                        f"{_DELETE_READ} SETTINGS lightweight_deletes_sync = 2", bound
                    )
                written += await _deleted_back(client, bound, [e for e, _, _ in part])
            else:
                await client.execute(rewrite, bound)
                pairs = [(e, jv) for e, jv, _ in part]
                written += await _plain_back(client, bound, pairs, scrub_text)
    return written


async def _decision_labels(
    ch: _CHClient, org: str, keys: Sequence[MemoryKey]
) -> dict[EdgeKey, tuple[str, int, PurgedLabel]]:
    """Each edge of the decisions `keys` but a deleted one: its memory id, its version and
    the label it records."""
    with own_write_reads():
        rows = await query_all_sliced(
            ch, _DECISION_LABELS, {"keys": sorted({(org, *k) for k in keys})}, "keys"
        )
    return {
        _key_of(r): (
            str(r["memory_id"]),
            int(r["version"]),
            (str(r["label_namespace"]), tuple(str(e) for e in r["label_removed"])),
        )
        for r in rows
    }


async def _kept_labels(ch: _CHClient, org: str, edges: Sequence[LineageEdge]) -> list[PurgedLabel]:
    """The label each edge's address-less row keeps on a purge's `deleted` write, one for
    every edge of a key and document namespace whatever their versions or order: the
    labels the key's edges record (`record_purged_labels`) joined into the one that admits
    a reader only where each of them does (`lineage.joined_label`), so an edge a rewrite
    left with an earlier label of the decision, or with none, admits no reader the
    decision's last label does not. Not known where no edge of the key at that document
    namespace has an id whose edges record a known label (an earlier incarnation's alone
    there)."""
    stored = await _decision_labels(ch, org, sorted({e.key for e in edges}))
    known: dict[MemoryKey, set[PurgedLabel]] = defaultdict(set)
    labelled: dict[MemoryKey, set[str]] = defaultdict(set)
    for key, (memory_id, _, label) in stored.items():
        if label != UNKNOWN_LABEL:
            known[key[:5]].add(label)
            labelled[key[:5]].add(memory_id)
    ids: dict[tuple[MemoryKey, str], set[str]] = defaultdict(set)
    for e in edges:
        ids[(e.key, e.doc_namespace)].add(e.memory_id)
    return [
        joined_label(known[e.key], e.key[0])
        if ids[(e.key, e.doc_namespace)] & labelled[e.key]
        else UNKNOWN_LABEL
        for e in edges
    ]


async def _plain_back(
    ch: _CHClient,
    bound: Mapping[str, Any],
    part: Sequence[tuple[LineageEdge, int]],
    scrub_text: bool,
) -> int:
    """The edges of a slice whose head reads version + 1 with every value this call wrote:
    two writers that read one version both pass the check, and only the row that
    survived counts."""
    heads = {_key_of(r): r for r in await ch.query_all(_READ_BACK, dict(bound))}
    wanted = (bound["state"], bound["cause"], bound["kept_by"], bound["pass_id"])
    n = 0
    for edge, jv in part:
        r = heads.get(edge_key(edge))
        if (
            r is not None
            and int(r["version"]) == edge.version + 1
            and (str(r["state"]), str(r["cause"]), str(r["kept_by"]), str(r["pass_id"])) == wanted
            and int(r["judged_version"]) == jv
            and (not scrub_text or str(r["quotes"]) == "[]")
        ):
            n += 1
    return n


async def _deleted_back(
    ch: _CHClient, bound: Mapping[str, Any], part: Sequence[LineageEdge]
) -> int:
    """The edges of a slice whose own key holds no row since the delete (nothing written
    there since the read) while their address-less row carries this call's write, or for
    a move's clean-up the deletion the counts take that it leaves there."""
    blank = sorted({_blank_key(e) for e in part})
    read = await ch.query_all(_DELETED_READ_BACK, {**bound, "blank": blank})
    rows = {_key_of(r): r for r in read}
    wanted = ("deleted", bound["cause"], bound["pass_id"])
    moved = bound["cause"] == MOVED_CAUSE
    n = 0
    for edge in part:
        r = rows.get(_blank_key(edge))
        if edge_key(edge) not in rows and r is not None:
            got = (str(r["state"]), str(r["cause"]), str(r["pass_id"]))
            n += got == wanted or (moved and got[0] == "deleted" and got[1] != MOVED_CAUSE)
    return n


async def _delete_keys(org: str, edges: Sequence[LineageEdge], ch: _CHClient) -> int:
    """Every edge of the edges' keys, any address and version up to now: the given edges
    whose key then holds none count, so an edge written since keeps its key out."""
    now = time.time_ns()
    by_ns: dict[str, list[LineageEdge]] = defaultdict(list)
    for e in edges:
        by_ns[e.key[0]].append(e)
    written = 0
    for ns, group in sorted(by_ns.items()):
        for keys in ch_params.chunks(sorted({e.key[4] for e in group})):
            params = {"org": org, "ns": ns, "keys": keys, "now": now}
            with own_write_reads():
                await ch.execute(
                    f"""DELETE FROM loom.decision_sources
                    WHERE {_PREFIX} AND memory_key IN {{keys:Array(String)}}
                      AND version <= {{now:UInt64}}
                    SETTINGS lightweight_deletes_sync = 2""",
                    params,
                )
                left = {
                    str(r["memory_key"])
                    for r in await ch.query_all(
                        f"""SELECT DISTINCT memory_key FROM loom.decision_sources
                        WHERE {_PREFIX} AND memory_key IN {{keys:Array(String)}}""",
                        params,
                    )
                }
            sliced = set(keys)
            written += sum(1 for e in group if e.key[4] in sliced and e.key[4] not in left)
    return written


# The label each edge in {keys} records, from its stored head while that head is at its
# version in {vers}.
_RECORD_LABELS: Final = _rewrite_sql({"purged_label": _LABEL, "version": "version + 1"})
# not a setting: the writes a purge's label record makes in all, its first included, while
# rewrites take edges from it between its read and its write; past them the purge stops
# before its deletes, and its caller's next call records again
_RECORD_ROUNDS: Final = 3


def _label_widths(item: tuple[EdgeKey, int, PurgedLabel]) -> tuple[int, int, int]:
    """What one (edge key, version, label) item adds to {keys}, {vers} and {labels}."""
    key, version, label = item
    return (
        ch_params.rendered_width(key),
        ch_params.rendered_width(version),
        ch_params.rendered_width(_bound(label)),
    )


async def record_purged_labels(
    org: str,
    heads: Mapping[MemoryKey, tuple[str, PurgedLabel]],
    *,
    uncertain: Callable[[bool], None],
    ch: _CHClient | None = None,
) -> None:
    """Record on each edge of these decisions but a deleted one the label its purge's
    deleted edge keeps (`set_edge_state`'s `recorded_label`): `heads` maps a key to its
    head's memory id and label, which an edge of that id takes; an edge of another id, an
    earlier incarnation's, takes none. An edge records the label it held joined with the one
    it takes (`lineage.joined_label`), so no record loosens a known label: an earlier purge
    call of the key may have recorded what this call's head no longer shows (the tombstone
    of a move into the shadow, which that call's deletes took). A label that names neither
    of the key's two names, which a decision move's copy carried from the namespace it left,
    is replaced, not joined. Each edge whose label that changes is written from its stored
    head at the version read + 1, so a later call over the same heads writes nothing. The
    edges are read back: a rewrite between the read and the write keeps the label the edge
    recorded, so such an edge is written again from its new head. After `_RECORD_ROUNDS`
    writes in all, the first included, an edge still to write raises
    PreconditionFailedError, which stops the purge before its deletes.

    `uncertain` is the caller's fence mark, set while each write runs and cleared once it
    returns: an `INSERT ... SELECT` cut on the client may still commit, so a write that
    raises leaves the fence held to its TTL, while a read that raises, or the
    PreconditionFailedError after the last read, leaves nothing in flight."""
    if not heads:
        return
    client = ch or _default_client()
    for round_ in range(_RECORD_ROUNDS + 1):
        left = []
        for key, (memory_id, version, label) in sorted(
            (await _decision_labels(client, org, sorted(heads))).items()
        ):
            head_id, head_label = heads[key[:5]]
            taken = head_label if memory_id == head_id else UNKNOWN_LABEL
            held = label if label[0] in key_names(key[0]) else UNKNOWN_LABEL
            wanted = joined_label((held, taken), key[0])
            if wanted != label:
                left.append((key, version, wanted))
        if not left:
            return
        if round_ == _RECORD_ROUNDS:
            break
        # the write's own read of the heads sees the version the read above answered
        with own_write_reads():
            for part in ch_params.chunks_multi(left, widths=_label_widths):
                bound = {
                    "org": org,
                    "keys": [key for key, _, _ in part],
                    "vers": [version for _, version, _ in part],
                    "labels": [_bound(label) for _, _, label in part],
                }
                uncertain(True)
                await client.execute(_RECORD_LABELS, bound)
                uncertain(False)
    raise PreconditionFailedError("a purged decision's edges kept changing while recorded")


# The columns a rewrite takes from the caller's edge, with their types: one tuple per
# edge in {vals}, in this order. The rest are the stored head's.
_REWRITTEN: Final = (
    ("memory_id", "UUID"),
    ("source_name", "String"),
    ("doc_user_id", "String"),
    ("section", "String"),
    ("doc_revision", "UInt64"),
    ("origin", "String"),
    ("item_type", "String"),
    ("item_time", "Nullable(DateTime64(3, 'UTC'))"),
    ("quotes", "String"),
    ("outcome_quote_sha256", "String"),
    ("check_flags", "String"),
    ("state", "String"),
    ("cause", "String"),
    ("kept_by", "String"),
    ("pass_id", "String"),
    ("judged_version", "UInt64"),
)
# The lineage columns, which a rewrite takes from the caller's edge only once every live
# server keeps one record per mined decision: before then the stored head keeps them, as
# an older build's rewrite does, so a placed edge's said time and speaker survive a
# re-mine made while the gate is closed.
_LINEAGE: Final = (
    ("said_at", "Nullable(DateTime64(3, 'UTC'))"),
    ("speaker", "String"),
    ("speaker_keys", "Array(String)"),
    ("scope", "String"),
)
# What an edge supports: the versions and its stance. A placement's rewrite writes the
# caller's. Any other keeps the stored head's when the head names the caller's row, since
# a re-mine keeps what its edge supports, which only a placement sets: on its own edge,
# and on each edge of its target that names no version, pinned first (`pin_edges`); over
# an earlier incarnation's edge it writes the caller's, as that edge's versions and stance
# are of a row that is gone.
_SUPPORT: Final = (("record_ids", "Array(String)"), ("stance", "String"))


def _values_rewrite(columns: Sequence[tuple[str, str]], *, placed: bool) -> str:
    """The rewrite of each head from its edge's tuple of `columns` in {vals}; without
    `placed`, a head naming the edge's row keeps what it supports (`_SUPPORT`). `v` is the
    edge's tuple, picked in the inner read beside `i`, so {vals} is bound once."""
    at = {column: n for n, (column, _type) in enumerate(columns, 1)}
    row = f", arrayElement({{vals:Array(Tuple({', '.join(t for _, t in columns)}))}}, i) AS v"
    values = {column: f"tupleElement(v, {n})" for column, n in at.items()}
    if not placed:
        own = f"memory_id = {values['memory_id']}"
        values |= {column: f"if({own}, {column}, {values[column]})" for column, _ in _SUPPORT}
    values |= {
        "changed_at": f"if(state != {values['state']}, now64(3), changed_at)",
        "version": "version + 1",
    }
    return _rewrite_sql(values, row=row)


# What a rewrite takes from the caller's edge: `plain`, the columns every build writes;
# `lineage`, those and the lineage columns; `placed`, those and what the edge supports,
# which every form binds (`_SUPPORT`).
RewriteForm = Literal["plain", "lineage", "placed"]
_REWRITE_COLUMNS: Final[Mapping[RewriteForm, tuple[tuple[str, str], ...]]] = {
    "plain": _REWRITTEN + _SUPPORT,
    "lineage": _REWRITTEN + _LINEAGE + _SUPPORT,
    "placed": _REWRITTEN + _LINEAGE + _SUPPORT,
}
_REWRITES: Final = {
    form: _values_rewrite(columns, placed=form == "placed")
    for form, columns in _REWRITE_COLUMNS.items()
}
_REWRITE_BACK: Final = f"""SELECT {_KEY_COLUMNS}, version, memory_id, state, cause, doc_revision,
    pass_id
    FROM loom.decision_sources FINAL
    WHERE org = {{org:String}} AND {_KEY} IN {_KEYS}"""


def _rewritten(edge: LineageEdge, columns: Sequence[tuple[str, str]]) -> tuple[Any, ...]:
    """The edge's values of `columns`, in their order, as stored."""
    row = _row(edge, 0)
    return tuple(row[column] for column, _type in columns)


def _rewrite_widths(item: tuple[LineageEdge, int, tuple[Any, ...]]) -> tuple[int, int, int]:
    """What one (edge, over, values) item adds to {keys}, {vers} and {vals}."""
    edge, over, values = item
    return (
        ch_params.rendered_width(edge_key(edge)),
        ch_params.rendered_width(over),
        ch_params.rendered_width(values),
    )


async def rewrite_edges(
    pairs: Sequence[tuple[LineageEdge, int]],
    *,
    form: RewriteForm = "plain",
    ch: _CHClient | None = None,
) -> list[LineageEdge]:
    """Rewrite the stored edge at each edge's own address with the edge's values (a fresh
    memory id, quotes, revision, section, state), at `over` + 1, only while its head is
    still at `over`: one INSERT ... SELECT and one read-back per slice. The `lineage` form
    (every live server keeps one record per mined decision) also writes the edge's said
    time, speaker, person keys and scope, which the stored head keeps otherwise; the
    `placed` form (a placement's edge, made only then) writes those and the versions the
    edge supports and its stance, which another form writes only over an earlier
    incarnation's edge (a head naming another row). Answers the edges whose rewrite did
    not land: the head moved since its read (an erasure stamp, or another writer's
    rewrite). The address is the sort key and is never rewritten: an edge at another
    address is another row."""
    if not pairs:
        return []
    if any(over <= 0 for _edge, over in pairs):
        raise ValueError("a rewrite names the version it lands over")
    org = _one_org([e for e, _over in pairs])
    client = ch or _default_client()
    columns, sql = _REWRITE_COLUMNS[form], _REWRITES[form]
    items = [(e, over, _rewritten(e, columns)) for e, over in pairs]
    missed: list[LineageEdge] = []
    for part in ch_params.chunks_multi(items, widths=_rewrite_widths):
        keys = [edge_key(e) for e, _over, _values in part]
        bound = {
            "org": org,
            "keys": keys,
            "vers": [over for _edge, over, _values in part],
            "vals": [values for _edge, _over, values in part],
        }
        with own_write_reads():
            await client.execute(sql, bound)
            back = await client.query_all(_REWRITE_BACK, {"org": org, "keys": keys})
        heads = {_key_of(r): r for r in back}
        missed += [e for e, over, _values in part if not _landed(heads.get(edge_key(e)), e, over)]
    return missed


def _landed(head: Mapping[str, Any] | None, edge: LineageEdge, over: int) -> bool:
    """The head read back is this call's row: two writers that read `over` both pass the
    insert's check, and only the row that survived counts."""
    return head is not None and (
        int(head["version"]),
        str(head["memory_id"]),
        str(head["state"]),
        str(head["cause"]),
        int(head["doc_revision"]),
        str(head["pass_id"]),
    ) == (over + 1, edge.memory_id, edge.state, edge.cause, edge.doc_revision, edge.pass_id)


# The columns `stamp_versions` writes, one tuple per edge in {vals}.
_STAMPED: Final = (
    ("quotes", "String"),
    ("check_flags", "String"),
    ("speaker", "String"),
    ("speaker_keys", "Array(String)"),
    ("cause", "String"),
)
_STAMP_VALUES: Final = {
    **{column: f"tupleElement(v, {n})" for n, (column, _type) in enumerate(_STAMPED, 1)},
    "version": "version + 1",
}
_STAMP_ROW: Final = (
    f", arrayElement({{vals:Array(Tuple({', '.join(t for _, t in _STAMPED)}))}}, i) AS v"
)
_STAMP_BACK: Final = f"""SELECT {_KEY_COLUMNS}, version, quotes
    FROM loom.decision_sources FINAL
    WHERE org = {{org:String}} AND {_KEY} IN {_KEYS}"""


def _unstamped(
    edge: LineageEdge, record_ids: Collection[str], active_id: str | None, cause: str
) -> tuple[Any, ...] | None:
    """`edge`'s `_STAMPED` values with every quote whose versions are all of `record_ids`
    gone, with the check flags on them, and with no speaker once no quote remains or the
    edge supports no other version; None when the edge supports none of `record_ids` or
    the stamp would change none of its quotes, flags, speaker and person keys. A quote
    naming no version supports the edge's versions: its `record_ids`, or the key's active
    one (`active_id`) on an edge that names none."""
    gone = set(record_ids)
    versions = set(edge.record_ids) or ({active_id} if active_id else set())
    held = [{q.record_id} if q.record_id else versions for q in edge.quotes]
    supported = versions.union(*held)
    if supported.isdisjoint(gone):
        return None
    dropped = {n for n, of in enumerate(held) if of and of <= gone}
    labelled = len(dropped) < len(edge.quotes) and bool(supported - gone)
    return _stamped(edge, dropped, labelled=labelled, cause=cause)


def _unquoted(
    edge: LineageEdge, quoted: Callable[[str], bool], person_keys: Collection[str], cause: str
) -> tuple[Any, ...] | None:
    """`edge`'s `_STAMPED` values with every quote whose text is `quoted` gone, with the
    check flags on them, and with no speaker once the stamp leaves no quote or while its
    person keys hold one of `person_keys`; None when the stamp would change none of them."""
    dropped = {n for n, q in enumerate(edge.quotes) if quoted(q.text)}
    emptied = bool(dropped) and len(dropped) == len(edge.quotes)
    labelled = not emptied and set(edge.speaker_keys).isdisjoint(person_keys)
    return _stamped(edge, dropped, labelled=labelled, cause=cause)


def _stamped(
    edge: LineageEdge, dropped: Collection[int], *, labelled: bool, cause: str
) -> tuple[Any, ...] | None:
    """`edge`'s `_STAMPED` values without the quotes at `dropped` and the check flags on
    them, keeping its speaker and person keys only while `labelled`; None when that
    changes nothing."""
    kept = [q for n, q in enumerate(edge.quotes) if n not in dropped]
    moved = {
        old: new for new, old in enumerate(n for n in range(len(edge.quotes)) if n not in dropped)
    }
    flags = [
        f if f.quote_index is None else replace(f, quote_index=moved[f.quote_index])
        for f in edge.check_flags
        if f.quote_index is None or f.quote_index in moved
    ]
    if not dropped and (labelled or not (edge.speaker or edge.speaker_keys)):
        return None  # nothing to empty
    speaker, keys = (edge.speaker, list(edge.speaker_keys)) if labelled else ("", [])
    return (quotes_to_json(kept), flags_to_json(flags), speaker, keys, cause)


def _stamp_widths(item: tuple[LineageEdge, tuple[Any, ...]]) -> tuple[int, int, int]:
    edge, values = item
    return (
        ch_params.rendered_width(edge_key(edge)),
        ch_params.rendered_width(edge.version),
        ch_params.rendered_width(values),
    )


async def stamp_versions(
    org: str,
    key: MemoryKey,
    record_ids: Collection[str],
    *,
    active_id: str | None,
    cause: str,
    ch: _CHClient | None = None,
) -> int:
    """Empty, over the version each edge of `key` was read at, the quotes that support only
    versions of `record_ids` (and the check flags on them), and the speaker and its person
    keys of an edge left with no quote or supporting no other version; each edge keeps its
    address, state and `record_ids` and takes `cause`. A quote naming no version supports
    its edge's versions, the key's active record (`active_id`) on an edge that names none.
    An edge the stamp would not change is not rewritten. Answers the edges whose stamp
    landed: an edge rewritten since its read is left for the caller's next read."""
    if not record_ids:
        return 0
    _items, written = await _stamp(
        org, key, lambda e: _unstamped(e, record_ids, active_id, cause), ch
    )
    return written


async def stamp_quotes(
    org: str,
    key: MemoryKey,
    quoted: Callable[[str], bool],
    *,
    person_keys: Collection[str],
    cause: str,
    ch: _CHClient | None = None,
) -> int:
    """Empty, over the version each edge of `key` was read at, the quotes whose text is
    `quoted` (and the check flags on them), and the speaker and its person keys of an edge
    left with no quote or whose person keys hold one of `person_keys`, as
    `stamp_versions` does for a decision with no record version, whose quotes support none.
    Answers the edges the stamp left: one rewritten since its read, for the caller's next
    call."""
    items, written = await _stamp(org, key, lambda e: _unquoted(e, quoted, person_keys, cause), ch)
    return items - written


async def _stamp(
    org: str,
    key: MemoryKey,
    values_of: Callable[[LineageEdge], tuple[Any, ...] | None],
    ch: _CHClient | None,
) -> tuple[int, int]:
    """Each edge of `key` rewritten with its `_STAMPED` values (`values_of`, None to leave
    it), over the version it was read at. Answers the edges it meant to rewrite and those
    whose rewrite landed."""
    client = ch or _default_client()
    with own_write_reads():
        edges = (await edges_of_decisions(org, [key], ch=client)).get(key, [])
    items = [(e, v) for e in edges if (v := values_of(e))]
    sql = _rewrite_sql(_STAMP_VALUES, row=_STAMP_ROW)
    written = 0
    for part in ch_params.chunks_multi(items, widths=_stamp_widths):
        keys = [edge_key(e) for e, _values in part]
        bound = {
            "org": org,
            "keys": keys,
            "vers": [e.version for e, _values in part],
            "vals": [values for _e, values in part],
        }
        with own_write_reads():
            await client.execute(sql, bound)
            back = await client.query_all(_STAMP_BACK, {"org": org, "keys": keys})
        heads = {_key_of(r): r for r in back}
        for edge, values in part:
            head = heads.get(edge_key(edge))
            written += head is not None and (int(head["version"]), str(head["quotes"])) == (
                edge.version + 1,
                values[0],
            )
    return len(items), written


async def unstamped(
    org: str,
    key: MemoryKey,
    record_ids: Collection[str],
    *,
    active_id: str | None,
    ch: _CHClient | None = None,
) -> int:
    """The edges of `key` that a `stamp_versions` of `record_ids` would still change: those
    a stamp left because they were rewritten since its read."""
    if not record_ids:
        return 0
    with own_write_reads():
        edges = (await edges_of_decisions(org, [key], ch=ch)).get(key, [])
    return sum(1 for e in edges if _unstamped(e, record_ids, active_id, "") is not None)


_FOLDED: Final = {**_NO_TEXT, "stance": "'folded'", "version": "version + 1"}
_PINNED: Final = {"record_ids": "{rids:Array(String)}", "version": "version + 1"}
_HEAD_BACK: Final = f"""SELECT {_KEY_COLUMNS}, version, stance, record_ids
    FROM loom.decision_sources FINAL
    WHERE org = {{org:String}} AND {_KEY} IN {_KEYS}"""


async def _rewrite_heads(
    org: str,
    edges: Sequence[LineageEdge],
    replaced: Mapping[str, str],
    landed: Callable[[Mapping[str, Any]], bool],
    ch: _CHClient | None,
    **params: Any,
) -> list[LineageEdge]:
    """Rewrite each edge's stored head with `replaced` at its read version + 1, its state
    and address kept, only while that head is still at the version read. Answers the
    edges whose head reads back at that version and `landed`: one rewritten since its
    read is left for the next call."""
    if not edges:
        return []
    _read_copies(edges)
    client = ch or _default_client()
    sql = _rewrite_sql(replaced)
    out: list[LineageEdge] = []
    for part in ch_params.chunks_multi(list(edges), widths=_drop_widths):
        keys = [edge_key(e) for e in part]
        bound = {"org": org, "keys": keys, "vers": [e.version for e in part], **params}
        with own_write_reads():
            await client.execute(sql, bound)
            back = await client.query_all(_HEAD_BACK, {"org": org, "keys": keys})
        heads = {_key_of(r): r for r in back}
        for e in part:
            head = heads.get(edge_key(e))
            if head is not None and int(head["version"]) == e.version + 1 and landed(head):
                out.append(e)
    return out


async def fold_edges(
    org: str, edges: Sequence[LineageEdge], *, ch: _CHClient | None = None
) -> list[LineageEdge]:
    """Fold each edge in place: no quotes, check flags, speaker or person keys and stance
    `folded`, over its read version. Answers the edges folded, read back."""
    return await _rewrite_heads(org, edges, _FOLDED, lambda h: str(h["stance"]) == "folded", ch)


async def pin_edges(
    org: str, edges: Sequence[LineageEdge], record_id: str, *, ch: _CHClient | None = None
) -> int:
    """Name `record_id` as the one version each edge supports, on those of `edges` that
    name none (they support the key's active version, which a new version is about to
    replace), each over its read version. Answers how many were pinned, read back."""
    pinned = await _rewrite_heads(
        org,
        [e for e in edges if not e.record_ids],
        _PINNED,
        lambda h: [str(i) for i in h["record_ids"]] == [record_id],
        ch,
        rids=[record_id],
    )
    return len(pinned)


def _drop_widths(edge: LineageEdge) -> tuple[int, int]:
    return ch_params.rendered_width(edge_key(edge)), ch_params.rendered_width(edge.version)


async def drop_edges(
    org: str,
    edges: Sequence[LineageEdge],
    *,
    wait: bool = False,
    any_state: bool = False,
    ch: _CHClient | None = None,
) -> list[LineageEdge]:
    """Delete edges of `edges`, each at the version read and every older one, by its full
    sort key and no state: an older `kept` version cannot surface under FINAL, and a
    version written since the read (an erasure stamp) stays. Only the `live` edges go,
    and not one read with its erasure stamp: the stamp is the mark the cascade purges the
    key's versions by. With `any_state` every edge given that is not `deleted` goes, in
    any state and stamped or not: the cascade applying a removal's plan, which names each
    edge to go. Callers pass own edges: an earlier edge is the record of its
    incarnation. Without `wait` the delete applies after the call returns, and a read
    until then still finds the edges; with it the call returns once it applied, for a
    caller whose next reader decides on the edges that remain. Answers the edges it asked
    to delete, whether or not a row was still there."""
    _read_copies(edges)
    if any_state:
        dropped = [e for e in edges if e.state != "deleted"]
    else:
        dropped = [e for e in edges if e.state == "live" and e.cause != ERASURE_CAUSE]
    with governance_journal.not_journalled("store.derived"):
        for part in ch_params.chunks_multi(dropped, widths=_drop_widths):
            await (ch or _default_client()).execute(
                f"{_DELETE_READ} SETTINGS lightweight_deletes_sync = {2 if wait else 0}",
                {
                    "org": org,
                    "keys": [edge_key(e) for e in part],
                    "vers": [e.version for e in part],
                },
            )
    return dropped


_LEFT_AT_READ: Final = f"""SELECT DISTINCT {_KEY_COLUMNS} FROM loom.decision_sources
    WHERE org = {{org:String}} AND {_KEY} IN {_KEYS}
      AND version <= arrayElement({{vers:Array(UInt64)}}, indexOf({_KEYS}, {_KEY}))"""


async def delete_at_read(
    org: str, edges: Sequence[LineageEdge], *, ch: _CHClient | None = None
) -> set[EdgeKey]:
    """Delete each edge of `edges`, whatever its state, at the version read and every
    older one, by its full sort key, and return once the delete applied: an edge another
    writer wrote at another address, or at the same one since the read, stays. Answers
    the sort keys of the edges still holding a row at or below their read version."""
    _read_copies(edges)
    client = ch or _default_client()
    left: set[EdgeKey] = set()
    for part in ch_params.chunks_multi(list(edges), widths=_drop_widths):
        bound = {"org": org, "keys": [edge_key(e) for e in part], "vers": [e.version for e in part]}
        with own_write_reads():
            # the residue pass's delete of the `deleted` edges an erasure's keep left:
            # housekeeping, with no record of its own
            with governance_journal.not_journalled("store.derived"):
                await client.execute(f"{_DELETE_READ} SETTINGS lightweight_deletes_sync = 2", bound)
            left |= {_key_of(r) for r in await client.query_all(_LEFT_AT_READ, bound)}
    return left


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


async def kept_ids(org: str, memory_ids: Sequence[str], *, ch: _CHClient | None = None) -> set[str]:
    """The rows among `memory_ids` whose lineage edge is kept: their document is gone. An
    id that is no UUID names no edge."""
    ids = sorted({i for i in memory_ids if _is_uuid(i)})
    if not ids:
        return set()
    rows = await query_all_sliced(
        ch or _default_client(),
        """SELECT DISTINCT toString(memory_id) AS id FROM loom.decision_sources FINAL
        WHERE org = {org:String} AND memory_id IN {ids:Array(UUID)} AND state = 'kept'
        LIMIT {n:UInt32}""",
        {"org": org, "ids": ids, "n": len(ids)},
        "ids",
    )
    return {str(r["id"]) for r in rows}


async def kept_edges(
    org: str,
    namespace: str,
    limit: int,
    *,
    scope: label_scope.LabelScope,
    ch: _CHClient | None = None,
) -> list[LineageEdge]:
    """The namespace's kept edges of the served decisions whose row `scope` admits, newest
    first: own edges only, since a kept edge whose row a person deleted is no finding and
    an earlier edge names a row no read serves."""
    params: dict[str, Any] = {"org": org, "decidable": list(DECIDABLE_STATUSES), "limit": limit}
    sql = f"""SELECT {_COLUMNS} FROM loom.decision_sources FINAL
        WHERE {_EDGE_PREFIX} AND state = 'kept'
          AND (memory_key, memory_id) IN (
              SELECT memory_key, memory_id FROM loom.memory FINAL
              WHERE {_SERVED_PREFIX} AND memory_type = 'decision' AND tombstoned_at IS NULL
                AND status IN {{decidable:Array(String)}})
        ORDER BY changed_at DESC
        LIMIT {{limit:UInt32}}"""
    sql = label_scope.fill(sql, scope, params, table="loom.memory")
    rows = await (ch or _default_client()).query_all(sql, params)
    return [_decode(org, r) for r in rows]


async def keys_of_origin(
    org: str, namespace: str, keys: Collection[str], origin: str, *, ch: _CHClient | None = None
) -> set[str]:
    """The keys among `keys`, the extractor's decisions in `namespace`, with a source of
    `origin` (any origin for '' or `recorded`), a live or kept edge that names no proposal:
    those a decision filter by that origin keeps, and by `recorded` leaves out
    (`decision_filters.edge_rows_sql`)."""
    if not keys:
        return set()
    params: dict[str, Any] = {"org": org, "ns": namespace, "keys": sorted(set(keys))}
    edges = edge_rows_sql(origin, params, where="namespace = {ns:String}")
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT DISTINCT memory_key FROM loom.decision_sources FINAL
        WHERE {edges} AND memory_key IN {{keys:Array(String)}}""",
        params,
        "keys",
    )
    return {str(r["memory_key"]) for r in rows}


async def edge_namespaces(
    *, refused: Collection[str], ch: _CHClient | None = None
) -> list[tuple[str, str, tuple[str, ...]]]:
    """Each (org, namespace) holding edges, with the namespaces of the documents they
    cite, sorted; read without FINAL, since a superset only costs a sweep."""
    rows = await (ch or _default_client()).query_all(
        """SELECT org, namespace, arraySort(groupUniqArray(doc_namespace)) AS doc_namespaces
        FROM loom.decision_sources
        WHERE org NOT IN {refused:Array(String)}
        GROUP BY org, namespace ORDER BY org, namespace""",
        {"refused": sorted(refused)},
    )
    return [
        (str(r["org"]), str(r["namespace"]), tuple(str(d) for d in r["doc_namespaces"]))
        for r in rows
    ]


async def document_fingerprints(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, tuple[int, int]]:
    """namespace → (newest document version, document rows): what moves when a document of
    it is deleted, moved, restored or purged. A namespace with no document is absent."""
    if not namespaces:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        """SELECT namespace, max(version) AS max_version, count() AS row_count
        FROM loom.documents
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
        GROUP BY namespace""",
        {"org": org, "nss": sorted(set(namespaces))},
        "nss",
    )
    return {str(r["namespace"]): (int(r["max_version"]), int(r["row_count"])) for r in rows}


@dataclass(frozen=True, slots=True)
class CandidateEdge:
    """One edge of a candidate key that is not deleted, with its document as ClickHouse
    holds it (`present` 0 with no row; a PR's address reads live) and whether it is an
    earlier incarnation's."""

    doc_namespace: str
    source_uri: str
    state: str
    cause: str
    kept_by: str
    changed_at: datetime | None
    judged_version: int
    present: bool
    live: bool
    superseded_at: datetime | None
    doc_id: str
    earlier: bool

    @property
    def address(self) -> tuple[str, str]:
        return (self.doc_namespace, self.source_uri)


@dataclass(frozen=True, slots=True)
class Candidate:
    """A decision key with work for the cascade; `fresh`: an own live edge whose document
    reads gone."""

    memory_key: str
    memory_id: str
    edges: tuple[CandidateEdge, ...]
    fresh: bool


# The version a move left under the other name of its key (`labels.SUPERSEDED_TRACE`): plain
# whatever label the moved row carries, since the key lives on, with its id, under the name
# the move stored, where that row is judged.
_MOVE_TOMBSTONE: Final = "tombstoned_at IS NOT NULL AND source_trace = {superseded:String}"
# The addresses of a namespace's edges.
_EDGE_URIS: Final = f"""SELECT source_uri FROM loom.decision_sources WHERE {_PREFIX}"""
_EDGE_HASHES: Final = f"""SELECT lower(hex(SHA256(source_uri))) FROM loom.decision_sources
    WHERE {_PREFIX} AND state != 'deleted'"""
# Every arm selects only keys with work, and a key leaves once its act completes, a kept
# decision stored apart once its versions settled too, while one its act left for a later
# pass stays, so the selected set does not grow with steady state
# (docs/architecture/decision-lineage.md).
_CANDIDATES: Final = f"""SELECT memory_key,
       anyIf(memory_id, NOT earlier) AS memory_id,
       groupArray(tuple(doc_namespace, source_uri, state, cause, kept_by, changed_at,
                        judged_version, present, live, superseded_at, doc_id, earlier)) AS edges,
       countIf(state = 'live' AND live = 0 AND NOT settled AND NOT earlier) > 0 AS fresh
FROM
(
    SELECT e.memory_key AS memory_key, e.memory_id AS memory_id,
           e.doc_namespace AS doc_namespace, e.source_uri AS source_uri, e.state AS state,
           e.cause AS cause, e.kept_by AS kept_by, e.changed_at AS changed_at,
           e.judged_version AS judged_version, d.present AS present,
           -- a PR's description never reads gone: its address with no document row and no
           -- privacy removal recorded there (decision_causes.is_pr_description)
           (e.pr AND d.present = 0 AND empty(r.removed_ids)) AS pr_description,
           toUInt8(d.live = 1 OR pr_description) AS live,
           d.superseded_at AS superseded_at, d.doc_id AS doc_id,
           m.row_live AS row_live, m.row_decidable AS row_decidable,
           m.row_version AS row_version,
           -- an earlier incarnation's edge: the head stands or is tombstoned under another
           -- memory_id; with no head every edge is own (row_memory_id '')
           (m.row_memory_id != '' AND e.memory_id != m.row_memory_id) AS earlier,
           -- a standing row that is not served, judged at its current version (R0, R6)
           (m.row_live = 1 AND m.row_decidable = 0 AND m.row_version <= e.judged_version)
               AS settled,
           -- a privacy removal of this very document; never a deferred record
           (d.live = 0 AND NOT pr_description
                AND (has({{privacy:Array(String)}}, e.cause)
                     OR (notEmpty(r.removed_ids)
                         AND (d.present = 0 OR has(r.removed_ids, d.doc_id)))))
               AS privacy
    FROM
    (
        SELECT memory_key, toString(memory_id) AS memory_id, doc_namespace, source_uri, state,
               cause, kept_by, changed_at, judged_version,
               match(source_uri, {{pr:String}}) AS pr
        FROM loom.decision_sources FINAL
        WHERE {_PREFIX} AND state IN ('live', 'refused', 'kept', 'retired')
    ) AS e
    LEFT JOIN
    (
        SELECT namespace AS doc_namespace, source_uri, toUInt8(1) AS present,
               toUInt8(superseded_at IS NULL) AS live, superseded_at,
               if(doc_id = toUUID('{NIL_UUID}'), '', toString(doc_id)) AS doc_id
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND namespace IN {{doc_nss:Array(String)}}
          AND source_uri IN ({_EDGE_URIS})
    ) AS d ON d.doc_namespace = e.doc_namespace AND d.source_uri = e.source_uri
    LEFT JOIN
    (
        -- the head of every extractor key under either name of the namespace, whatever
        -- its status: the sort key's prefix reads them, where a key set would be checked
        -- against the memory_key bloom filter granule by granule. The row_ columns are
        -- the head a verdict judges (`decision_cascade._where_stored`): the namespace's
        -- row, or where that is missing or a move's tombstone, the row under the key's
        -- other name unless that is a move's tombstone too (`there`)
        SELECT memory_key,
               (countIf(own AND NOT moved) = 0 AND countIf(NOT own AND NOT moved) > 0)
                   AS there,
               if(there, maxIf(is_live, NOT own), maxIf(is_live, own)) AS row_live,
               if(there, maxIf(is_decidable, NOT own), maxIf(is_decidable, own))
                   AS row_decidable,
               if(there, maxIf(version, NOT own), maxIf(version, own)) AS row_version,
               if(there, anyIf(id, NOT own), anyIf(id, own)) AS row_memory_id
        FROM
        (
            SELECT memory_key, version, toString(memory_id) AS id,
                   namespace = {{ns:String}} AS own,
                   toUInt8(tombstoned_at IS NULL) AS is_live,
                   toUInt8(status IN {{decidable:Array(String)}}) AS is_decidable,
                   ({_MOVE_TOMBSTONE}) AS moved
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace IN {{key_names:Array(String)}}
              AND {EXTRACTOR_ROWS_SQL}
        )
        GROUP BY memory_key
    ) AS m ON m.memory_key = e.memory_key
    LEFT JOIN
    (
        -- removed or purged privacy records of the edges' addresses, with their doc_ids
        SELECT namespace AS doc_namespace, source_uri,
               groupUniqArray(if(doc_id = toUUID('{NIL_UUID}'), '', toString(doc_id)))
                   AS removed_ids
        FROM loom.document_removals FINAL
        WHERE org = {{org:String}} AND namespace IN {{doc_nss:Array(String)}}
          AND address_sha256 IN ({_EDGE_HASHES})
          AND kind = 'privacy' AND state IN ('removed', 'purged')
        GROUP BY namespace, source_uri
    ) AS r ON r.doc_namespace = e.doc_namespace AND r.source_uri = e.source_uri
)
GROUP BY memory_key
HAVING
       -- fresh (own edges)
       countIf(state = 'live' AND live = 0 AND NOT settled AND NOT earlier) > 0
       -- privacy: own refused, retired, kept edges and live edges of a standing unserved
       -- row, and an earlier edge in any state (M); a kept edge of a served row already
       -- carrying a privacy cause is left out (R8 wrote it, for a decision stored apart
       -- once its versions settled)
    OR countIf(privacy
               AND (earlier OR state IN ('refused', 'retired', 'kept')
                    OR (state = 'live' AND row_live = 1 AND row_decidable = 0))
               AND NOT (state = 'kept' AND row_live = 1 AND row_decidable = 1
                        AND has({{privacy:Array(String)}}, cause))) > 0
       -- marked (M), own or earlier
    OR countIf(state IN ('live', 'retired', 'refused')
               AND has({{privacy:Array(String)}}, cause)) > 0
       -- kept: own; an earlier one only with a privacy cause, once per row version
    OR countIf(state = 'kept' AND row_live = 1
               AND ((NOT earlier AND live = 1 AND NOT settled)
                    OR (row_version > judged_version
                        AND (NOT earlier OR has({{privacy:Array(String)}}, cause))))) > 0
       -- retired (own edges)
    OR countIf(state = 'retired' AND NOT earlier
               AND ((row_live = 1 AND NOT settled)
                    OR (row_live = 0 AND live = 1
                        AND changed_at > now64(3) - INTERVAL 14 DAY))) > 0
       -- the orphaned purge's mark, own or earlier, whatever the head
    OR countIf(state = 'retired' AND cause = {{orphaned:String}}) > 0
ORDER BY fresh DESC, sipHash64(memory_key, {{rotation:UInt64}})
LIMIT {{limit:UInt32}}
SETTINGS join_use_nulls = 0"""


def _candidate_edge(raw: Sequence[Any]) -> CandidateEdge:
    (dns, uri, state, cause, kept_by, changed_at, jv, present, live, gone_at, doc_id, earlier) = raw
    return CandidateEdge(
        doc_namespace=str(dns),
        source_uri=str(uri),
        state=str(state),
        cause=str(cause),
        kept_by=str(kept_by),
        changed_at=changed_at,
        judged_version=int(jv),
        present=bool(present),
        live=bool(live),
        superseded_at=gone_at,
        doc_id=str(doc_id),
        earlier=bool(earlier),
    )


async def candidates(
    org: str,
    namespace: str,
    doc_namespaces: Sequence[str],
    limit: int,
    *,
    rotation: int,
    ch: _CHClient | None = None,
) -> list[Candidate]:
    """The namespace's decision keys the cascade has work for, keys with a fresh gone
    document first, the rest in an order `rotation` re-seeds, at most `limit`: a key the
    orphaned purge marked is selected on every pass until its edges read `deleted`. A
    missing document reads gone, except a PR's description
    (`decision_causes.is_pr_description`), and a missing head reads as none."""
    rows = await (ch or _default_client()).query_all(
        _CANDIDATES,
        {
            "org": org,
            "ns": namespace,
            "key_names": key_names(namespace),
            "superseded": SUPERSEDED_TRACE,
            "doc_nss": sorted(set(doc_namespaces)),
            "privacy": list(PRIVACY_CAUSES),
            "decidable": list(DECIDABLE_STATUSES),
            "orphaned": ORPHANED_CAUSE,
            "pr": PR_ADDRESS_PATTERN,
            "rotation": rotation,
            "limit": limit,
        },
    )
    return [
        Candidate(
            memory_key=str(r["memory_key"]),
            memory_id=str(r["memory_id"]),
            edges=tuple(_candidate_edge(e) for e in r["edges"]),
            fresh=bool(r["fresh"]),
        )
        for r in rows
    ]


_COUNTED_STATES: Final = ("retired", "deleted", "kept")
# The edges the counts take: those of their states but the `deleted` edges a decision
# move's own clean-up writes (`lineage.MOVED_CAUSE`): the decision lives on in another
# namespace, or held no row here already.
_COUNTED: Final = (
    "state IN {states:Array(String)} AND NOT (state = 'deleted' AND cause = {moved:String})"
)
# The decisions the caller is served a row of at its key and id, a move's tombstone aside.
_SERVED_ROWS: Final = f"""SELECT memory_key, memory_id FROM loom.memory FINAL
                  WHERE {_SERVED_PREFIX} AND NOT ({_MOVE_TOMBSTONE})"""


def _stored_rows(namespace: str, params: dict[str, Any]) -> str:
    """The decisions with a row at their key and id under either name of `namespace`, read
    without the label condition, as `labels.key_pair` reads a key's two names: the cascade
    counts tell a decision whose rows the caller is not served from one with no row left.
    It serves no row: a key and id it finds only leaves edges out of a count."""
    params["key_names"] = key_names(namespace)
    return f"""SELECT memory_key, memory_id FROM loom.memory FINAL
                  WHERE org = {{org:String}} AND namespace IN {{key_names:Array(String)}}
                    AND {EXTRACTOR_ROWS_SQL}"""


def _admitted_purges(scope: label_scope.LabelScope, params: dict[str, Any]) -> str:
    """The request's condition over the label a purged decision's edge records
    (`purged_label`, a tuple of a name and removal entries, read as a row's columns under
    that name): the condition on the namespace's own rows, since a purge records the name
    of the head it reads and that name's removal entries. A label not known names no
    namespace, and one that names another (the key's other name, a move's into the shadow,
    one a move of decisions copied from another namespace, whose removals are that
    namespace's) is admitted by none. The label is a `loom.memory` head's, so the condition
    is rendered for that table; with no shadow read it reads no requested version and no
    own-row term."""
    own = label_scope.without_shadows(scope)
    return label_scope.namespaces_sql(
        own, params, alias="purged_label", prefix="lp", table="loom.memory"
    )


async def _served_edges(
    sql: str, scope: label_scope.LabelScope, org: str, namespace: str, params: dict[str, Any]
) -> str:
    """`sql`, a read of the namespace's edges with `/*served*/` after its `WHERE`, keeping
    an edge only while its caller is served its decision: an edge is served only with its
    decision's row (`label_scope.DERIVED_TABLES`), and a purged decision's `deleted` edge,
    whose decision has no row, by the label its purge recorded (`purged_label`).

    - Under a scope that leaves rows of the namespace out, an edge counts only while
      `scope` admits a row of its decision at its key and id other than a move's tombstone
      (`_SERVED_ROWS`), and a `deleted` edge only while it admits the recorded label
      (`_admitted_purges`). An edge whose decision has no row (an earlier incarnation's,
      one whose row the retention window removed) and a label not known count for no such
      caller.
    - Under one that leaves no row of the namespace out, in an org that may hold a
      labelled row, an edge counts while `scope` admits such a row of its decision, or
      while the decision has no row at its key and id under either name (`_stored_rows`),
      so an edge with no row counts. One the caller is served no such row of is left out:
      a move stored the row in a set of the shadow the caller does not read, whether the
      tombstone it left here stays or the retention window removed it. A `deleted` edge
      counts unless its label names another namespace than its own; a label not known
      counts. An edge with no row left is judged by its recorded label the same way: a
      purge records it on the key's edges before any delete, so a decision whose rows a
      purge took from the shadow counts neither while its edges wait for the confirm nor
      after it.
    - Elsewhere no row is in a shadow and no label names one, so the read is left as it is.

    Each version of the rows read carries its label, so the condition is applied after the
    merge."""
    if scope.leaves_out(namespace):
        purges = _admitted_purges(scope, params)
        served = f"(memory_key, memory_id) IN ({_SERVED_ROWS})"
    elif scope.reads_labels or await label_scope.may_hold_labelled_rows(org):
        purges = f"(empty(purged_label.namespace) OR {_admitted_purges(scope, params)})"
        served = (
            f"((memory_key, memory_id) IN ({_SERVED_ROWS})"
            f" OR ((memory_key, memory_id) NOT IN ({_stored_rows(namespace, params)})"
            f" AND {purges}))"
        )
    else:
        return sql.replace("/*served*/", "")
    params["superseded"] = SUPERSEDED_TRACE
    term = f"\n          AND if(state = 'deleted', {purges}, {served})"
    return label_scope.fill(sql.replace("/*served*/", term), scope, params, table="loom.memory")


async def cascade_counts(
    org: str,
    namespace: str,
    *,
    scope: label_scope.LabelScope,
    source_name: str | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """state → edges of the namespace's decisions the cascade retired, deleted or kept
    (`_COUNTED`), of those served under `scope` (`_served_edges`); with `source_name`, only
    those citing that source's documents of the namespace."""
    by_source = (
        " AND doc_namespace = {ns:String} AND source_name = {name:String}"
        if source_name is not None
        else ""
    )
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "name": source_name,
        "states": list(_COUNTED_STATES),
        "moved": MOVED_CAUSE,
    }
    sql = f"""SELECT state, count() AS n FROM loom.decision_sources FINAL
        WHERE {_PREFIX}{by_source} AND {_COUNTED}/*served*/
        GROUP BY state
        LIMIT 3"""
    rows = await (ch or _default_client()).query_all(
        await _served_edges(sql, scope, org, namespace, params), params
    )
    return {str(r["state"]): int(r["n"]) for r in rows}


async def cascade_by_sources(
    org: str,
    namespace: str,
    names: Sequence[str],
    *,
    scope: label_scope.LabelScope,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, int]]:
    """name → state → edges of the decisions the cascade retired, deleted or kept
    (`_COUNTED`), of those served under `scope` (`_served_edges`), citing each named
    source's documents of the namespace: one statement for each list of names one
    parameter carries."""
    client = ch or _default_client()
    out: dict[str, dict[str, int]] = {}
    for part in ch_params.chunks(sorted(set(names))):
        params: dict[str, Any] = {
            "org": org,
            "ns": namespace,
            "names": part,
            "states": list(_COUNTED_STATES),
            "moved": MOVED_CAUSE,
            "limit": len(part) * len(_COUNTED_STATES),
        }
        sql = f"""SELECT source_name, state, count() AS n FROM loom.decision_sources FINAL
            WHERE {_PREFIX} AND doc_namespace = {{ns:String}}
              AND source_name IN {{names:Array(String)}} AND {_COUNTED}/*served*/
            GROUP BY source_name, state
            LIMIT {{limit:UInt32}}"""
        sql = await _served_edges(sql, scope, org, namespace, params)
        for r in await client.query_all(sql, params):
            out.setdefault(str(r["source_name"]), {})[str(r["state"])] = int(r["n"])
    return out


async def source_decisions(
    org: str,
    namespace: str,
    source_name: str,
    *,
    scope: label_scope.LabelScope,
    ch: _CHClient | None = None,
) -> tuple[int, int]:
    """(unfrozen, frozen) of the decisions whose row `scope` admits with a live own edge
    to the source's documents of the namespace: frozen when pinned, attested or with a
    recorded outcome (an edit by a person is not read here)."""
    # `ns` names the source's namespace as the edges' document namespace.
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "name": source_name,
        "outcome": OUTCOME_KNOWN_TAG,
        "decidable": list(DECIDABLE_STATUSES),
    }
    sql = f"""SELECT countIf(m.frozen = 0) AS unfrozen, countIf(m.frozen = 1) AS frozen
        FROM (SELECT DISTINCT memory_key, toString(memory_id) AS memory_id
              FROM loom.decision_sources FINAL
              WHERE {_EDGE_PREFIX} AND doc_namespace = {{ns:String}}
                AND source_name = {{name:String}} AND state = 'live') AS e
        INNER JOIN (SELECT memory_key, toString(memory_id) AS memory_id,
                           toUInt8(pinned = 1 OR {attested_sql()}
                                   OR has(tags, {{outcome:String}})) AS frozen
                    FROM loom.memory FINAL
                    WHERE {_SERVED_PREFIX} AND tombstoned_at IS NULL
                      AND status IN {{decidable:Array(String)}}) AS m
        USING (memory_key, memory_id)"""
    sql = label_scope.fill(sql, scope, params, table="loom.memory")
    rows = await (ch or _default_client()).query_all(sql, params)
    r = rows[0] if rows else {"unfrozen": 0, "frozen": 0}
    return int(r["unfrozen"]), int(r["frozen"])


async def orphans(org: str, *, ch: _CHClient | None = None) -> dict[str, int]:
    """namespace → served extractor decisions with a live own edge whose every own
    document is gone: neither retired, deleted nor kept (the cascade's M1 check; a missing
    document reads gone, except a PR's description, as in `candidates`). Under Postgres
    `loom.documents` trails the authority by its delivery: read twice a pass interval apart
    before trusting a count."""
    rows = await (ch or _default_client()).query_all(
        f"""SELECT k.namespace AS namespace, count() AS orphans
        FROM (
            SELECT e.namespace AS namespace, e.memory_key AS memory_key,
                   e.memory_id AS memory_id
            FROM (
                SELECT namespace, memory_key, toString(memory_id) AS memory_id,
                       doc_namespace, source_uri, state,
                       match(source_uri, {{pr:String}}) AS pr
                FROM loom.decision_sources FINAL
                WHERE org = {{org:String}} AND agent = '{EXTRACTOR_AGENT}'
                  AND user_id = '-' AND session_id = '-' AND state != 'deleted'
            ) AS e
            LEFT JOIN (
                SELECT namespace, source_uri, toUInt8(1) AS present,
                       toUInt8(superseded_at IS NULL) AS live
                FROM loom.documents FINAL
                WHERE org = {{org:String}}
            ) AS d ON d.namespace = e.doc_namespace AND d.source_uri = e.source_uri
            LEFT JOIN (
                SELECT namespace, source_uri, toUInt8(1) AS removed
                FROM loom.document_removals FINAL
                WHERE org = {{org:String}} AND kind = 'privacy'
                  AND state IN ('removed', 'purged') AND match(source_uri, {{pr:String}})
                GROUP BY namespace, source_uri
            ) AS r ON r.namespace = e.doc_namespace AND r.source_uri = e.source_uri
            GROUP BY e.namespace, e.memory_key, e.memory_id
            -- a PR's description: no document row and no privacy removal at its address
            HAVING countIf(e.state = 'live') > 0
               AND max(toUInt8(d.live = 1 OR (e.pr AND d.present = 0 AND r.removed = 0))) = 0
        ) AS k
        INNER JOIN (
            SELECT namespace, memory_key, toString(memory_id) AS memory_id
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND agent = '{EXTRACTOR_AGENT}'
              AND user_id = '-' AND session_id = '-' AND memory_type = 'decision'
              AND tombstoned_at IS NULL AND status IN {{decidable:Array(String)}}
        ) AS m ON m.namespace = k.namespace AND m.memory_key = k.memory_key
              AND m.memory_id = k.memory_id
        GROUP BY k.namespace
        SETTINGS join_use_nulls = 0""",
        {"org": org, "decidable": list(DECIDABLE_STATUSES), "pr": PR_ADDRESS_PATTERN},
    )
    return {str(r["namespace"]): int(r["orphans"]) for r in rows}


async def extractor_namespaces(
    *, refused: Collection[str], ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """Each (org, namespace) holding a live extractor decision, edge or not: where the
    backfill looks for rows an older build wrote."""
    rows = await (ch or _default_client()).query_all(
        f"""SELECT org, namespace FROM loom.memory
        WHERE memory_type = 'decision' AND agent = '{EXTRACTOR_AGENT}'
          AND user_id = '-' AND session_id = '-' AND tombstoned_at IS NULL
          AND org NOT IN {{refused:Array(String)}}
        GROUP BY org, namespace
        SETTINGS max_execution_time = 120""",
        {"refused": sorted(refused)},
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def unbacked_keys(
    org: str,
    namespace: str,
    limit: int,
    *,
    after: str = "",
    doc: tuple[str, str] | None = None,
    exact: bool = False,
    ch: _CHClient | None = None,
) -> list[str]:
    """The keys after `after` of the namespace's standing extractor rows that cite a
    document and have no edge of their own: the anti-join names (memory_key, memory_id),
    so a key re-mined by an older build is answered beside its earlier incarnation's
    edges, and a key whose only edges are deleted beside them. With `doc`
    (doc_namespace, source_uri), the rows citing that document with no own edge at it:
    the anti-join reads that address alone, which the source_uri bloom filter serves,
    and a row whose own edge is at another document is answered, since a run on `doc`
    writes it one there. With `exact`, a row cites `doc` when its citation is the
    `source_uri` itself, as a PR description's `pr:` citation is."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "after": after, "limit": limit}
    at_doc = ""
    cites = "startsWith(source_resource_id, {cited:String})"
    if doc is None:
        params["cited"] = "knowledge:"
    else:
        params |= {
            "cited": doc[1] if exact else citation_prefix(*doc),
            "dns": doc[0],
            "uri": doc[1],
        }
        at_doc = " AND doc_namespace = {dns:String} AND source_uri = {uri:String}"
        if exact:
            cites = "source_resource_id = {cited:String}"
    rows = await (ch or _default_client()).query_all(
        f"""SELECT memory_key FROM loom.memory FINAL
        WHERE {_PREFIX} AND memory_key > {{after:String}} AND tombstoned_at IS NULL
          AND memory_type = 'decision' AND {cites}
          AND (memory_key, memory_id) NOT IN (
              SELECT memory_key, memory_id FROM loom.decision_sources
              WHERE {_PREFIX} AND state != 'deleted'{at_doc})
        ORDER BY memory_key
        LIMIT {{limit:UInt32}}""",
        params,
    )
    return [str(r["memory_key"]) for r in rows]


@dataclass(frozen=True, slots=True)
class ShadowKey:
    """An extractor key's history under a namespace's derived shadow, as `shadow_keys`
    reads it beside the key's edges under the namespace: its newest version's memory id
    and version, how many of the edges are not `deleted`, and the memory id, cause and
    `kept_by` of each `deleted` one, the address-less row a purge's confirm writes, whose
    `kept_by` names a restore that kept the row the purge left under the key's other name
    ('' for none)."""

    memory_key: str
    memory_id: str
    version: int
    standing_edges: int
    purges: tuple[tuple[str, str, str], ...]


class KeyEdges(NamedTuple):
    """A key's edges under a namespace, as `shadow_edges` reads them: how many are not
    `deleted`, and the memory id, cause and `kept_by` of each `deleted` one."""

    standing: int
    purges: tuple[tuple[str, str, str], ...]


async def shadow_keys(
    org: str, namespace: str, limit: int, *, after: str = "", ch: _CHClient | None = None
) -> list[ShadowKey]:
    """The extractor's keys after `after` that hold a version under `namespace`'s derived
    shadow, at most `limit` in key order, each with its edges under `namespace`
    (`shadow_edges`): where a purge that took the namespace's name alone left the rows a
    labelled write stored there. The history names a key until the purge's history
    mutation ends, so a key whose head went and whose versions wait is read again. The
    history's read binds the sort key's prefix and aggregates in key order in blocks of
    1024 rows, so the `LIMIT` stops it a few blocks into each part, wherever the cursor
    stands and however large the shadow is. What it answers decides what the lineage
    worker purges, so it is a decision read."""
    client = ch or _default_client()
    with decision_reads():
        rows = await client.query_all(
            f"""SELECT memory_key, toString(argMax(memory_id, version)) AS memory_id,
                max(version) AS newest
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND namespace = {{shadow:String}} AND {EXTRACTOR_ROWS_SQL}
              AND memory_key > {{after:String}}
            GROUP BY memory_key
            ORDER BY memory_key
            LIMIT {{limit:UInt32}}
            SETTINGS optimize_aggregation_in_order = 1, max_block_size = 1024""",
            {"org": org, "shadow": shadow_of(namespace), "after": after, "limit": limit},
        )
    keys = [str(r["memory_key"]) for r in rows]
    edges = await shadow_edges(org, namespace, keys, ch=client)
    none = KeyEdges(0, ())
    return [
        ShadowKey(
            memory_key=key,
            memory_id=str(r["memory_id"]),
            version=int(r["newest"]),
            standing_edges=edges.get(key, none).standing,
            purges=edges.get(key, none).purges,
        )
        for key, r in zip(keys, rows, strict=True)
    ]


async def shadow_edges(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, KeyEdges]:
    """key → the extractor's edges of `keys` under `namespace`, a key with none absent:
    a page of `shadow_keys`, read by the sort key's prefix and the page's keys alone. What
    it answers decides what the lineage worker purges, so it is a decision read."""
    with decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"""SELECT memory_key, countIf(state != 'deleted') AS standing,
                groupArrayIf((toString(memory_id), toString(cause), toString(kept_by)),
                    state = 'deleted') AS purges
            FROM loom.decision_sources FINAL
            WHERE {_PREFIX} AND memory_key IN {{keys:Array(String)}}
            GROUP BY memory_key""",
            {"org": org, "ns": namespace, "keys": list(keys)},
            "keys",
        )
    return {
        str(r["memory_key"]): KeyEdges(
            int(r["standing"]), tuple((str(i), str(c), str(k)) for i, c, k in r["purges"])
        )
        for r in rows
    }


# The cascade's audit of its confirmed purge of a decision under the erasure cause
# (`decision_cascade_acts.Batch.audit`): action `deleted`, the decision's memory id. The
# audit's sort key binds (org, namespace, event_type, ts).
_ERASURE_PURGES_AUDITED: Final = """SELECT JSONExtractString(subject, 'memory_id') AS mid,
        toUnixTimestamp64Milli(max(ts)) AS at_ms
    FROM loom.audit_log
    WHERE org = {org:String} AND namespace = {ns:String} AND event_type = 'decision.cascade'
      AND ts >= fromUnixTimestamp64Milli({since_ms:Int64})
      AND JSONExtractString(subject, 'action') = 'deleted'
      AND JSONExtractString(subject, 'cause') = {cause:String}
      AND JSONExtractString(subject, 'memory_id') IN {ids:Array(String)}
    GROUP BY mid"""


async def erasure_purges_audited(
    org: str,
    namespace: str,
    memory_ids: Collection[str],
    since_ns: int,
    *,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """memory id → when the cascade last audited its purge of the decision under
    `namespace` for an erasure (nanoseconds), for each of `memory_ids` it audited so at or
    after `since_ns`: the record of a purge an earlier build ran under the namespace's
    name alone, which deleted every edge of the key. An audit write fails open, and the
    audit's retention drops its rows, so a purge can have none. What it answers decides
    what the lineage worker purges, so it is a decision read."""
    if not memory_ids:
        return {}
    with decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            _ERASURE_PURGES_AUDITED,
            {
                "org": org,
                "ns": namespace,
                "since_ms": since_ns // 10**6,
                "cause": ERASURE_CAUSE,
                "ids": sorted(set(memory_ids)),
            },
            "ids",
        )
    return {str(r["mid"]): int(r["at_ms"]) * 10**6 for r in rows}


# A version a person wrote, or a program on a person's token: neither the extractor's nor
# a worker's (`by_a_person`).
_BY_PEOPLE: Final = "actor NOT IN {extractor:Array(String)} AND NOT startsWith(actor, 'worker:')"


def by_a_person(actor: str) -> bool:
    """Whether a version written by `actor` is a person's, or a program's on a person's
    token, such as a restore: neither the extractor's (`EXTRACTOR_ACTORS`) nor a worker's,
    as `written_by_people` and `histories_here` count it."""
    return actor not in EXTRACTOR_ACTORS and not actor.startswith("worker:")


async def written_by_people(
    org: str,
    namespace: str,
    keys: Collection[str],
    *,
    since: int = 0,
    own_name: bool = False,
    content: bool = False,
    ch: _CHClient | None = None,
) -> set[str]:
    """The keys of `keys` whose history under `namespace`'s derived shadow (with `own_name`,
    under the namespace's name) holds a version of the extractor's row, numbered above
    `since`, a person wrote (`by_a_person`); with `content`, one that is no tombstone, a
    delete's or a move's. What it answers decides what the lineage worker and a person
    erasure's judgement purge, so it is a decision read. With `own_name` or `since` (a
    person erasure's judgement) it reads at sequential consistency, as the row it judges
    is read: a version there can be seconds old, which a replica that trails would leave
    out, and the row would read as no person's. The shadow's versions it reads otherwise
    are of keys whose newest version there is over an hour old."""
    if not keys:
        return set()
    sequential = sequential_reads() if own_name or since else contextlib.nullcontext()
    with decision_reads(), sequential:
        rows = await query_all_sliced(
            ch or _default_client(),
            f"""SELECT DISTINCT memory_key FROM loom.memory_versions
            WHERE org = {{org:String}} AND namespace = {{name:String}} AND {EXTRACTOR_ROWS_SQL}
              AND memory_key IN {{keys:Array(String)}} AND version > {{since:UInt64}}
              AND (tombstoned_at IS NULL OR NOT {{content:Bool}}) AND {_BY_PEOPLE}""",
            {
                "org": org,
                "name": namespace if own_name else shadow_of(namespace),
                "extractor": sorted(EXTRACTOR_ACTORS),
                "keys": sorted(set(keys)),
                "since": since,
                "content": content,
            },
            "keys",
        )
    return {str(r["memory_key"]) for r in rows}


class HereHistory(NamedTuple):
    """What the history of the extractor's key under a namespace's name holds
    (`histories_here`): its newest version, and whether a person wrote a version."""

    newest: int
    people: bool


async def histories_here(
    org: str, namespace: str, keys: Collection[str], *, ch: _CHClient | None = None
) -> dict[str, HereHistory]:
    """Each key of `keys` whose history under the namespace's name holds a version of the
    extractor's row: its newest version there, and whether a person wrote one
    (`by_a_person`). At sequential consistency, as the lineage worker reads the row it
    judges under ClickHouse: a version there can be seconds old, which a replica that trails
    would leave out. Under the Postgres authority the row is read from Postgres, and a
    version reaches this history only once its commit is published, which its caller
    tells by `newest`. What it answers decides what the lineage worker purges, so it is a
    decision read."""
    if not keys:
        return {}
    with decision_reads(), sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            f"""SELECT memory_key, max(version) AS newest, max({_BY_PEOPLE}) AS people
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND namespace = {{name:String}} AND {EXTRACTOR_ROWS_SQL}
              AND memory_key IN {{keys:Array(String)}}
            GROUP BY memory_key""",
            {
                "org": org,
                "name": namespace,
                "extractor": sorted(EXTRACTOR_ACTORS),
                "keys": sorted(set(keys)),
            },
            "keys",
        )
    return {str(r["memory_key"]): HereHistory(int(r["newest"]), bool(r["people"])) for r in rows}


async def erasure_marks(
    org: str,
    namespace: str,
    limit: int,
    *,
    after: str = "",
    upto: str | None = None,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """memory_key → the memory id of its newest marked edge, for the extractor's keys
    under `namespace` after `after` and up to `upto` (None for no bound), at most `limit`
    in key order, every edge of which reads `deleted` and one of which an erasure's purge
    wrote with a mark (`kept_by`): that purge kept the key's row, the one that id names,
    in the namespace's derived shadow, and the lineage worker's residue pass deletes the
    key's lineage links and edges once no row of the key is left under either name
    (`decision_residue`). The inner read takes the marked edges' keys by the sort key's
    prefix from the state, cause and mark columns, with no merge, and the outer one merges
    only those keys' rows. What it answers decides which edges the pass deletes, so it is
    a decision read."""
    bound = " AND memory_key <= {upto:String}" if upto is not None else ""
    marked = "state = 'deleted' AND cause = {erasure:String} AND kept_by != ''"
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            f"""SELECT memory_key, toString(argMaxIf(memory_id, version, {marked})) AS memory_id
            FROM loom.decision_sources FINAL
            WHERE {_PREFIX} AND memory_key IN (
                SELECT memory_key FROM loom.decision_sources
                WHERE {_PREFIX} AND memory_key > {{after:String}}{bound} AND {marked}
            )
            GROUP BY memory_key
            HAVING countIf(state != 'deleted') = 0 AND countIf({marked}) > 0
            ORDER BY memory_key
            LIMIT {{limit:UInt32}}""",
            {
                "org": org,
                "ns": namespace,
                "after": after,
                "upto": upto or "",
                "erasure": ERASURE_CAUSE,
                "limit": limit,
            },
        )
    return {str(r["memory_key"]): str(r["memory_id"]) for r in rows}


async def content_authors(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """key → the actor of the first version holding the head's content (`pairs` gives
    (memory_key, content_sha256), one per key, so a slice never splits a key's group). A
    key missing from the answer has an unknown author."""
    if not pairs:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT memory_key, argMin(actor, version) AS author FROM loom.memory_versions
        WHERE {_PREFIX} AND (memory_key, content_sha256) IN {{pairs:Array(Tuple(String, String))}}
        GROUP BY memory_key""",
        {"org": org, "ns": namespace, "pairs": sorted(set(pairs))},
        "pairs",
    )
    return {str(r["memory_key"]): str(r["author"]) for r in rows}


@dataclass(frozen=True, slots=True)
class LastVersion:
    """A key's newest version: its row, whether it is a tombstone, and its trace."""

    memory_id: str
    tombstoned: bool
    trace: str


async def last_versions(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, LastVersion]:
    """key → the newest version of each extractor key; a key with no version is absent.
    No FINAL: `memory_versions` is the append-only history, and argMax over `version`
    picks the newest."""
    if not keys:
        return {}
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT memory_key, toString(argMax(memory_id, version)) AS memory_id,
            argMax(tombstoned_at IS NOT NULL, version) AS gone,
            argMax(source_trace, version) AS trace
        FROM loom.memory_versions
        WHERE {_PREFIX} AND memory_key IN {{keys:Array(String)}}
        GROUP BY memory_key""",
        {"org": org, "ns": namespace, "keys": sorted(set(keys))},
        "keys",
    )
    return {
        str(r["memory_key"]): LastVersion(str(r["memory_id"]), bool(r["gone"]), str(r["trace"]))
        for r in rows
    }


__all__ = [
    "TABLE",
    "Candidate",
    "CandidateEdge",
    "LastVersion",
    "RewriteForm",
    "candidates",
    "cascade_counts",
    "clock",
    "content_authors",
    "document_fingerprints",
    "drop_edges",
    "edge_key",
    "edge_namespaces",
    "edges_of_decisions",
    "edges_of_documents",
    "edges_of_source",
    "extractor_namespaces",
    "kept_edges",
    "kept_ids",
    "last_versions",
    "orphans",
    "rewrite_edges",
    "set_edge_state",
    "source_decisions",
    "unbacked_keys",
    "write_edges",
]
