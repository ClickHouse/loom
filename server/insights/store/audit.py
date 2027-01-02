"""Typed reads over the loom.audit_log table.

The row_hash is per-row (SHA-256 of the canonical row), not a chain. This repo
does not compute it — that lives in `server.observability.audit`; appends go
through the audit writer. Reads here: one request's events in a namespace, recent
events by (org, namespace), and the span pages the audit verifier and `loom
compliance verify-chain` walk (`verify_pages`).

Checkpoints (loom.audit_checkpoints) are the one thing this repo writes: the
verifier seals closed windows through `insert_checkpoint` and `window_stats`, and
recounts them through `window_stats_many`; its progress and requeue rows are audit rows
(`audit.emit_strict`). The receipt stream a checkpoint also seals is read in
`audit_markers`.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, NamedTuple

from pydantic import BaseModel, ConfigDict

from server.core import ch_params
from server.core.audit_label import PER_DOCUMENT_EVENTS
from server.core.datetimes import as_aware_utc
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client
from server.insights.domain import audit_chain
from server.insights.domain.audit_checkpoints import EMPTY_DIGEST, Checkpoint, rows_digest_sql


class AuditRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    ts: datetime
    event_type: str
    org: str
    namespace: str
    actor: str
    subject: str
    request_id: str
    row_hash: str = ""


def _hydrate(row: dict[str, Any]) -> AuditRow:
    return AuditRow(
        ts=row["ts"],
        event_type=row["event_type"],
        org=row["org"],
        namespace=row["namespace"],
        actor=row["actor"],
        subject=row["subject"],
        request_id=row["request_id"],
        # FixedString(64): bytes from the native client, NULs when never set
        row_hash=hash_text(row.get("row_hash")),
    )


async def list_by_request_id(
    org: str,
    namespace: str,
    request_id: str,
    *,
    ch: _CHClient | None = None,
    limit: int = 100,
) -> list[AuditRow]:
    """The events of request `request_id` in `namespace` of `org`, oldest first, `limit`
    at most, whatever their type. A request id is its caller's to choose, so it selects
    rows inside the namespace and none outside it. The read takes the namespace's range
    of the sort key `(org, namespace, event_type, ts)`, and the bloom filter on
    `request_id` skips the granules there that do not hold the id."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT ts, event_type, org, namespace, actor,
               subject, request_id, row_hash
        FROM loom.audit_log
        WHERE org = {org:String} AND namespace = {ns:String}
          AND request_id = {rid:String}
        ORDER BY ts ASC
        LIMIT {limit:UInt32}
        """,
        params={"org": org, "ns": namespace, "rid": request_id, "limit": int(limit)},
    )
    return [_hydrate(r) for r in rows]


def _ts_sql(ts: datetime) -> str:
    """`ts` as an explicit UTC literal rather than a bound param, to dodge
    clickhouse-connect's naive-datetime TZ binding."""
    if ts.tzinfo is not None:
        ts = ts.astimezone(UTC).replace(tzinfo=None)
    literal = ts.strftime("%Y-%m-%d %H:%M:%S.") + f"{ts.microsecond // 1000:03d}"
    return f"toDateTime64('{literal}', 3, 'UTC')"


# The rows about one document: removed, deferred, purged or rewritten by Loom, a legal
# hold's wait for it ended, and deleted, moved, restored or excluded by a person or a
# sync. A row names it by the keyed hash of its address (`removal_audit.address_hmac`):
# the per-document rows in `address_hmac`, an exclusion in `address_hmacs` or
# `released_hmacs`, a sync's listed retirement and the delete a released hold lets run in
# `address_hmacs`. The same rows an earlier build wrote name it by the sha256 of the
# address in `address_sha256`, `address_sha256s` or `released_sha256s`. A person's
# deletes, moves and restores, and a sync's retirement of one document
# (`source_sync.retire`), name the address itself in `source_uri` or `source_uris`.
DOCUMENT_EVENTS = (
    "knowledge.delete",
    "knowledge.bulk_delete",
    "knowledge.move",
    "knowledge.restore",
    "knowledge.source.exclude",
    *PER_DOCUMENT_EVENTS,
)
# The DOCUMENT_EVENTS rows that can name a document by a hash of its address, the only
# ones a check by day matches: it matches on the day's hashes and on no `source_uri`.
HASH_NAMED_EVENTS = ("knowledge.delete", "knowledge.source.exclude", *PER_DOCUMENT_EVENTS)

# An earlier build's exclusion row of a mirrored source (`served_counts.mirrored_exclusion`,
# the same shape): its hashes name copies only the readers each copy's access admits may
# know of, so a document check matches none of them, as it matches no hash on the row this
# build writes for such a source, which holds none.
MIRRORED_EXCLUSION = (
    "(event_type = 'knowledge.source.exclude' AND NOT JSONHas(subject, 'label_hmacs')"
    " AND JSONExtractInt(subject, 'add') >= 1 AND JSONHas(subject, 'excluded')"
    " AND JSONExtractInt(subject, 'excluded') = 0)"
)
_DOCUMENT_MATCH = (
    f" AND NOT {MIRRORED_EXCLUSION}"
    " AND event_type IN {doc_events:Array(String)}"
    " AND (JSONExtractString(subject, 'address_hmac') IN {doc_k:Array(String)}"
    " OR hasAny(JSONExtract(subject, 'address_hmacs', 'Array(String)'), {doc_k:Array(String)})"
    " OR hasAny(JSONExtract(subject, 'released_hmacs', 'Array(String)'), {doc_k:Array(String)})"
    " OR JSONExtractString(subject, 'address_sha256') IN {doc_h:Array(String)}"
    " OR hasAny(JSONExtract(subject, 'address_sha256s', 'Array(String)'), {doc_h:Array(String)})"
    " OR hasAny(JSONExtract(subject, 'released_sha256s', 'Array(String)'), {doc_h:Array(String)})"
    " OR JSONExtractString(subject, 'source_uri') IN {doc_u:Array(String)}"
    " OR hasAny(JSONExtract(subject, 'source_uris', 'Array(String)'), {doc_u:Array(String)}))"
)


# The DOCUMENT_EVENTS rows a document check leaves out for a reader whose label scope may
# hide a row of the namespace: the `knowledge.delete` row of a retirement page and of the
# delete a released hold lets run, which name their addresses in a list (`address_hmacs`,
# an earlier build's `address_sha256s`) where a person's delete and a sync's retirement of
# one document name one `source_uri`. Such a row may name a copy the reader is not
# served.
_LISTED_DELETES_CUT = (
    " AND NOT (event_type = 'knowledge.delete'"
    " AND (JSONHas(subject, 'address_hmacs') OR JSONHas(subject, 'address_sha256s')))"
)
# Those of them a document check leaves out for a reader with a caller served the counts
# over the namespace's documents, as `served_counts.listed_served` judges them: a row that
# names the lapsed removal entries of its namespace when it was written (`label_hmacs`)
# where the reader does not hold every one (`listed_held`), and a null list or one not of
# strings, which names no entry to hold. An earlier build's row, which holds no such key,
# is matched. `JSONExtract` reads a number as its digits, so each raw element must be a
# JSON string.
_UNHELD_DELETES_CUT = (
    " AND NOT (event_type = 'knowledge.delete'"
    " AND (JSONHas(subject, 'address_hmacs') OR JSONHas(subject, 'address_sha256s'))"
    " AND JSONHas(subject, 'label_hmacs')"
    " AND NOT (JSONType(subject, 'label_hmacs') = 'Array'"
    " AND arrayAll(h -> startsWith(h, '\"'), JSONExtractArrayRaw(subject, 'label_hmacs'))"
    " AND hasAll({listed_held:Array(String)},"
    " JSONExtract(subject, 'label_hmacs', 'Array(String)'))))"
)


class DocumentMatch(NamedTuple):
    """What a document check matches the DOCUMENT_EVENTS rows on: the keyed hashes rows of
    this build name the document by (`removal_audit.address_hmac`), the sha256s rows of
    an earlier build name it by, and the addresses a person's deletes, moves and restores
    name. `sha256_of` pairs each keyed hash with the sha256 of the same address, as
    `audit.list` answers it in `document_sha256_of`."""

    hmacs: list[str]
    sha256s: list[str]
    addresses: list[str]
    sha256_of: dict[str, str]

    def empty(self) -> bool:
        return not (self.hmacs or self.sha256s or self.addresses)


def _purge_match(document: DocumentMatch) -> tuple[str, dict[str, Any]]:
    """The term that keeps the purge rows naming one of `document`'s hashes, and its
    parameters. A mirror's check takes each form of an address with the id of every source
    of its kind, in every mirror (`audit._mirror_match`), so each list is bound in as many
    parameters as it needs (`ch_params.one_of`)."""
    keyed, by_key = ch_params.one_of(
        "JSONExtractString(subject, 'address_hmac')", document.hmacs, "doc_k"
    )
    earlier, by_sha256 = ch_params.one_of(
        "JSONExtractString(subject, 'address_sha256')", document.sha256s, "doc_h"
    )
    return f" AND ({keyed} OR {earlier})", {**by_key, **by_sha256}


# The rows of an ontology term's history: every audited op that changes one term writes
# its `kind` and `name` in the subject (tests/unit/test_audit_term_filter.py holds this
# list to the registry). In one namespace its rows lie in one range of the sort key
# `(org, namespace, event_type, ts)` per event type, the JSON match applied inside them,
# so a term's whole history is read with no time bound; an org-wide read has no namespace
# prefix and reads every granule of the org. Every successful call of an audited op writes
# its row, a dry run too; a preview is no part of the history.
# The org layer's rows (every namespace of the org inherits it) are filed under namespace
# `-`; a read of one namespace's audit merges them (`ORG_ONTOLOGY_MATCH`).
ORG_ONTOLOGY_EVENTS = (
    "org.register_ontology",
    "org.set_inherited_ontology",
    "org.apply_ontology",
)
ONTOLOGY_EVENTS = (
    "namespace.register_ontology",
    "namespace.confirm_ontology",
    "namespace.set_inherited_ontology",
    # one row per term an apply wrote; its summary row names no term (kind "-")
    "namespace.apply_ontology",
    *ORG_ONTOLOGY_EVENTS,
)
# A namespace's rows and its org layer's vocabulary rows, each a range of the sort key.
ORG_ONTOLOGY_MATCH = " OR (namespace = '-' AND event_type IN {org_ontology_events:Array(String)})"
_TERM_MATCH = (
    " AND event_type IN {term_events:Array(String)}"
    " AND JSONExtractString(subject, 'kind') = {term_kind:String}"
    " AND NOT JSONExtractBool(subject, 'dry_run')"
)
# The rows that name a source's documents with their item time.
_DAY_EVENTS = ("knowledge.document.removed", "knowledge.document.deferred")
_ITEM_TIME = "parseDateTime64BestEffortOrNull(JSONExtractString(subject, 'item_time'), 3, 'UTC')"


async def removed_on_day(
    org: str, namespace: str, source: str, day: date, *, limit: int, ch: _CHClient | None = None
) -> tuple[list[str], list[str]]:
    """(keyed hashes, sha256s), each sorted, of the `source` documents whose item time (a
    meeting's start) falls on the UTC `day` and that a `.removed` or `.deferred` row
    names: the keyed hash a row of this build holds, the sha256 a row of an earlier build
    holds. `limit` hashes at most in all, every sha256 before any keyed hash, so a keyed
    hash read is never one whose sha256 was cut. Such a row is written after the
    document, so after its item time: the `ts` bound an hour before the day (a store's
    clock ahead of the server's) drops none of them and lets the primary key skip every
    older granule."""
    start = datetime.combine(day, time(), UTC)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT DISTINCT JSONExtractString(subject, 'address_hmac') AS k,
               JSONExtractString(subject, 'address_sha256') AS h
        FROM loom.audit_log
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND event_type IN {{types:Array(String)}}
          AND ts >= {_ts_sql(start - timedelta(hours=1))}
          AND JSONExtractString(subject, 'source') = {{source:String}}
          AND {_ITEM_TIME} >= {_ts_sql(start)}
          AND {_ITEM_TIME} < {_ts_sql(start + timedelta(days=1))}
          AND (JSONExtractString(subject, 'address_hmac') != ''
               OR JSONExtractString(subject, 'address_sha256') != '')
        ORDER BY k, h
        LIMIT {{lim:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "types": list(_DAY_EVENTS),
            "source": source,
            "lim": int(limit),
        },
    )
    keyed = sorted(str(r["k"]) for r in rows if r["k"])
    return keyed, sorted(str(r["h"]) for r in rows if not r["k"])


def _subject_filters(
    *,
    document: DocumentMatch | None,
    listed_deletes: bool,
    listed_held: Collection[str] | None,
    purged: DocumentMatch | None,
    term: tuple[str, str | None] | None,
    reasons: Sequence[str],
    per_document: bool,
) -> tuple[str, dict[str, Any]]:
    """The terms and parameters of `list_page`'s filters on an event's kind and subject."""
    where = ""
    params: dict[str, Any] = {}
    if document is not None:
        where += _DOCUMENT_MATCH
        params.update(
            doc_events=list(DOCUMENT_EVENTS),
            doc_k=list(document.hmacs),
            doc_h=list(document.sha256s),
            doc_u=list(document.addresses),
        )
        if not listed_deletes:
            where += _LISTED_DELETES_CUT
        elif listed_held is not None:
            where += _UNHELD_DELETES_CUT
            params["listed_held"] = sorted(listed_held)
    if purged is not None:
        match, bound = _purge_match(purged)
        where += match
        params.update(bound)
    if term is not None:
        kind, name = term
        where += _TERM_MATCH
        params.update(term_events=list(ONTOLOGY_EVENTS), term_kind=kind)
        if name is not None:
            where += " AND JSONExtractString(subject, 'name') = {term_name:String}"
            params["term_name"] = name
    if reasons:
        where += " AND JSONExtractString(subject, 'reason') IN {reasons:Array(String)}"
        params["reasons"] = list(reasons)
    if not per_document:
        where += " AND event_type NOT IN {per_document_events:Array(String)}"
        params["per_document_events"] = list(PER_DOCUMENT_EVENTS)
    return where, params


async def list_page(
    org: str,
    *,
    scope_where: str,
    scope_params: dict[str, Any],
    event_type: str | None = None,
    actors: list[str] | None = None,
    resolver_memory_ids: list[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    before: tuple[datetime, str] | None = None,
    write: tuple[datetime, str] | None = None,
    document: DocumentMatch | None = None,
    listed_deletes: bool = True,
    listed_held: Collection[str] | None = None,
    purged: DocumentMatch | None = None,
    term: tuple[str, str | None] | None = None,
    reasons: Sequence[str] = (),
    per_document: bool = True,
    limit: int,
    ch: _CHClient | None = None,
) -> list[AuditRow]:
    """One page of an org's events, newest first: at most `limit` rows
    inside the caller-visible `scope_where` (built by the handler's
    visibility decision), whose actor is exactly one of `actors` when
    given, strictly older than the keyset `before` = (ts, request_id) of the
    previous page's last write. One write's several audit rows share a millisecond
    and a request id, and their hashes need not differ (a legacy row has none), so the
    reader never ends a page inside one write (`audit_pages.whole_writes`).
    `write` = (ts, request_id) keeps only that one write's rows. `document` keeps only
    the DOCUMENT_EVENTS rows that name one of its values: a keyed hash in `address_hmac`,
    `address_hmacs` or `released_hmacs`, a sha256 in `address_sha256`, `address_sha256s`
    or `released_sha256s`, an address in `source_uri` or `source_uris`; without
    `listed_deletes`, none of the `knowledge.delete` rows that name their addresses in a
    list (`_LISTED_DELETES_CUT`), and with it and `listed_held`, the keyed hashes of the
    lapsed removal entries the reader holds, none of those whose `label_hmacs` names an
    entry it does not hold or is null (`_UNHELD_DELETES_CUT`), in the same statement.
    `purged` keeps only the rows whose `address_hmac` or `address_sha256` is one of its
    hashes, a `knowledge.document.purged` row's two fields (`_purge_match`). `term` =
    (kind, name or None) keeps only the ONTOLOGY_EVENTS rows of terms of that kind, of
    that exact name when given, that are no dry run. `reasons` keeps only the rows whose
    subject's `reason` is one of them. `per_document` false leaves out the
    PER_DOCUMENT_EVENTS rows."""
    ch = ch or _default_client()
    where = scope_where
    params: dict[str, Any] = {**scope_params, "org": org, "lim": int(limit)}
    if event_type is not None:
        where += " AND event_type = {et:String}"
        params["et"] = event_type
    if resolver_memory_ids is not None:
        where += (
            " AND event_type = 'memory.conflict_resolver'"
            " AND JSONExtractString(subject, 'memory_id') IN {resolver_ids:Array(String)}"
        )
        params["resolver_ids"] = resolver_memory_ids
    if actors is not None:
        # ANDed with the scope: it narrows what the caller reads and widens nothing.
        where += " AND actor IN {actors:Array(String)}"
        params["actors"] = list(actors)
    if since is not None:
        # clickhouse-connect binds naive datetimes as client-local; pin UTC.
        where += " AND ts >= {since:DateTime64(3)}"
        params["since"] = since if since.tzinfo is not None else since.replace(tzinfo=UTC)
    if until is not None:
        where += " AND ts < {until:DateTime64(3)}"
        params["until"] = until if until.tzinfo is not None else until.replace(tzinfo=UTC)
    if before is not None:
        cur_ts, cur_rid = before
        # Keyset via tuple comparison.
        where += f" AND (ts, request_id) < ({_ts_sql(cur_ts)}, {{c_rid:String}})"
        params["c_rid"] = cur_rid
    if write is not None:
        where += f" AND ts = {_ts_sql(write[0])} AND request_id = {{w_rid:String}}"
        params["w_rid"] = write[1]
    subject_where, subject_params = _subject_filters(
        document=document,
        listed_deletes=listed_deletes,
        listed_held=listed_held,
        purged=purged,
        term=term,
        reasons=reasons,
        per_document=per_document,
    )
    where += subject_where
    params.update(subject_params)
    rows = await ch.query_all(
        f"""
        SELECT ts, event_type, org, namespace, actor, subject,
               request_id, row_hash
        FROM loom.audit_log
        WHERE org = {{org:String}}
              {where}
        ORDER BY ts DESC, request_id DESC, row_hash DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [_hydrate(r) for r in rows]


# The columns of a verified row: the hashed ones, and the partition a break names.
_VERIFY_COLUMNS = (
    "toYYYYMM(ts) AS partition, ts, event_type, org, namespace, actor, subject, request_id, "
    "row_hash"
)


_K_TS = "fromUnixTimestamp64Milli({k_ts:Int64}, 'UTC')"
# (org, namespace, event_type, ts) >= the keyset's, as the primary key can read it.
_KEY_BOUND = (
    "org > {k_org:String} OR (org = {k_org:String} AND (namespace > {k_ns:String} "
    "OR (namespace = {k_ns:String} AND (event_type > {k_et:String} "
    f"OR (event_type = {{k_et:String}} AND ts >= {_K_TS})))))"
)
_KEYSET = (
    "(org, namespace, event_type, ts, request_id, row_hash) > ({k_org:String}, "
    f"{{k_ns:String}}, {{k_et:String}}, {_K_TS}, {{k_rid:String}}, {{k_hash:FixedString(64)}})"
)


async def verify_page(
    span: tuple[int, int],
    *,
    after: list[Any] | None = None,
    limit: int = 10_000,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """One page of raw rows for the audit_verifier's per-row hash check: the rows of
    the span [a, b) (epoch seconds) in sort-key order, after the keyset `after` =
    [org, namespace, event_type, ts_ms, request_id, row_hash] of the previous page's
    last row. The bound on the sort key is spelled as an OR chain, which the primary key
    prunes with (a tuple comparison it does not); request_id and row_hash are not in
    the key and break ties in the six-column keyset. Two identical rows
    have the same key, so `WITH TIES` ends a page only after every row equal to its
    last, and the next page's strict bound skips none of them."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"a": span[0] * 1000, "b": span[1] * 1000, "lim": int(limit)}
    keyset = ""
    if after is not None:
        org, ns, et, ts_ms, rid, row_hash = after
        keyset = f"AND ({_KEY_BOUND}) AND {_KEYSET}"
        params.update(
            {
                "k_org": org,
                "k_ns": ns,
                "k_et": et,
                "k_ts": int(ts_ms),
                "k_rid": rid,
                "k_hash": row_hash,
            }
        )
    return await ch.query_all(
        f"""
        SELECT {_VERIFY_COLUMNS}
        FROM loom.audit_log
        WHERE ts >= fromUnixTimestamp64Milli({{a:Int64}}, 'UTC')
          AND ts < fromUnixTimestamp64Milli({{b:Int64}}, 'UTC')
          {keyset}
        ORDER BY org, namespace, event_type, ts, request_id, row_hash
        LIMIT {{lim:UInt32}} WITH TIES
        """,
        params=params,
    )


def row_key(r: Mapping[str, Any]) -> list[Any]:
    """A row's place in a span walk, the keyset `verify_page` reads after: the sort key
    (`ts` in epoch milliseconds, a naive one read as UTC), then request_id and row_hash."""
    ts: datetime = r["ts"]
    return [
        str(r["org"]),
        str(r["namespace"]),
        str(r["event_type"]),
        round(as_aware_utc(ts).timestamp() * 1000),
        str(r["request_id"]),
        hash_text(r["row_hash"]),
    ]


async def verify_pages(
    span: tuple[int, int],
    *,
    rows: Callable[[], int],
    after: list[Any] | None = None,
    ch: _CHClient | None = None,
) -> AsyncGenerator[tuple[list[dict[str, Any]], bool]]:
    """The rows of the span [a, b) (epoch seconds) in sort-key order after the keyset
    `after`, one `verify_page` at a time, each page with whether it ends the span: a page
    is at most `rows()` rows, asked before each read, and one shorter than asked is the
    span's last. A `rows()` of 0 stops the walk before the span ends."""
    while (limit := rows()) > 0:
        page = await verify_page(span, after=after, limit=limit, ch=ch)
        last = len(page) < limit
        yield page, last
        if last:
            return
        after = row_key(page[-1])


async def latest_progress(event_type: str, *, ch: _CHClient | None = None) -> str | None:
    """The subject of the newest `event_type` row under org '-', namespace '-' (the
    verifier's progress); None when there is none."""
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT subject FROM loom.audit_log
        WHERE org = '-' AND namespace = '-' AND event_type = {et:String}
        ORDER BY ts DESC
        LIMIT 1
        """,
        params={"et": event_type},
    )
    return None if row is None else str(row["subject"])


async def system_rows_since(
    event_type: str, since: float | None, *, ch: _CHClient | None = None
) -> list[tuple[float, str, str]]:
    """(ts as epoch seconds, row_hash, subject) of the `event_type` rows under org '-',
    namespace '-' newer than `since` (epoch seconds; None: every one)."""
    ch = ch or _default_client()
    where = ""
    params: dict[str, Any] = {"et": event_type}
    if since is not None:
        where = "AND ts > fromUnixTimestamp64Milli({since:Int64}, 'UTC')"
        params["since"] = int(since * 1000)
    rows = await ch.query_all(
        f"""
        SELECT toUnixTimestamp64Milli(ts) AS ts_ms, row_hash, subject FROM loom.audit_log
        WHERE org = '-' AND namespace = '-' AND event_type = {{et:String}} {where}
        """,
        params=params,
    )
    return [(int(r["ts_ms"]) / 1000, hash_text(r.get("row_hash")), str(r["subject"])) for r in rows]


TAMPER_EVENT = "audit.tamper_detected"


async def reported_tamper_keys(since_seconds: int, *, ch: _CHClient | None = None) -> set[str]:
    """The break keys the verifier's own `audit.tamper_detected` rows of the
    last `since_seconds` already reported (their subject's `break_keys`), so
    a break is reported once, across passes and restarts. The rows sit on
    the ('-', '-', event_type) prefix of the sort key."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT subject FROM loom.audit_log
        WHERE org = '-' AND namespace = '-' AND event_type = {et:String}
          AND ts >= toDateTime64(now() - INTERVAL {s:UInt32} SECOND, 3, 'UTC')
        """,
        params={"et": TAMPER_EVENT, "s": int(since_seconds)},
    )
    keys: set[str] = set()
    for r in rows:
        try:
            subject = json.loads(str(r.get("subject") or "{}"))
        except ValueError:
            continue
        if isinstance(subject, dict):
            keys.update(str(k) for k in subject.get("break_keys") or [])
    return keys


# ----------------------------------------------------------------------
# Checkpoints over closed windows
# ----------------------------------------------------------------------


async def earliest_audit_ts(*, ch: _CHClient | None = None) -> datetime | None:
    """When the log begins; None for an empty log."""
    ch = ch or _default_client()
    row = await ch.query_one("SELECT min(ts) AS first_ts, count() AS n FROM loom.audit_log")
    if not row or not int(row.get("n") or 0):
        return None
    first = row.get("first_ts")
    return first if isinstance(first, datetime) else None


async def window_stats(
    window_start: datetime, window_end: datetime, *, ch: _CHClient | None = None
) -> tuple[int, str]:
    """(row_count, rows_digest) of the log rows in [window_start, window_end).
    The digest is the ClickHouse mirror of insights.domain.audit_checkpoints.rows_digest."""
    ch = ch or _default_client()
    row = await ch.query_one(
        f"""
        SELECT count() AS n, {rows_digest_sql("row_hash")} AS digest
        FROM loom.audit_log
        WHERE ts >= toDateTime64({{ws:DateTime}}, 3, 'UTC')
          AND ts <  toDateTime64({{we:DateTime}}, 3, 'UTC')
        """,
        params={"ws": window_start, "we": window_end},
    )
    n = int((row or {}).get("n") or 0)
    digest = str((row or {}).get("digest") or "") if n else EMPTY_DIGEST
    return n, digest or EMPTY_DIGEST


# Each window's (row_count, rows_digest) over [ws, we): a row's window is the 1-based index
# of the first of `ends` after it.
_WINDOWS_STATS = f"""
    SELECT arrayFirstIndex(e -> ts < e, {{ends:Array(DateTime)}}) AS w, count() AS n,
           {rows_digest_sql("row_hash")} AS digest
    FROM loom.audit_log
    WHERE ts >= toDateTime64({{ws:DateTime}}, 3, 'UTC')
      AND ts <  toDateTime64({{we:DateTime}}, 3, 'UTC')
    GROUP BY w
"""


async def window_stats_many(
    windows: Sequence[Checkpoint], *, ch: _CHClient | None = None
) -> dict[datetime, tuple[int, str]]:
    """`window_stats` of each of `windows` (sorted), by window start: one statement per run
    of contiguous windows whose sealed row counts fit `ONE_PASS_MAX` (`audit_chain.runs`),
    so a recount reads the log once rather than once a window; a window sealed past it
    alone."""
    ch = ch or _default_client()
    out: dict[datetime, tuple[int, str]] = {}
    for run in audit_chain.runs(windows, audit_chain.ONE_PASS_MAX, lambda cp: cp.row_count):
        params = {
            "ws": run[0].window_start,
            "we": run[-1].window_end,
            "ends": [cp.window_end for cp in run],
        }
        found = {int(r["w"]): r for r in await ch.query_all(_WINDOWS_STATS, params=params)}
        for i, cp in enumerate(run, 1):
            r = found.get(i)
            out[cp.window_start] = (
                (int(r["n"]), str(r["digest"]) or EMPTY_DIGEST) if r else (0, EMPTY_DIGEST)
            )
    return out


_CHECKPOINT_COLUMNS = (
    "window_start, window_end, row_count, toString(rows_digest) AS rows_digest, "
    "toString(prev_checkpoint_hash) AS prev_checkpoint_hash, "
    "toString(checkpoint_hash) AS checkpoint_hash, receipt_count, receipts_digest, note, key_id, "
    "receipts_chain"
)


def _checkpoint(r: dict[str, Any]) -> Checkpoint:
    return Checkpoint(
        window_start=r["window_start"],
        window_end=r["window_end"],
        row_count=int(r["row_count"]),
        rows_digest=str(r["rows_digest"]).rstrip("\x00"),
        prev_checkpoint_hash=str(r["prev_checkpoint_hash"]).rstrip("\x00"),
        checkpoint_hash=str(r["checkpoint_hash"]).rstrip("\x00"),
        receipt_count=int(r["receipt_count"]),
        receipts_digest=str(r["receipts_digest"]),
        note=str(r["note"]),
        key_id=str(r["key_id"]),
        receipts_chain=str(r["receipts_chain"]),
    )


async def latest_checkpoints(
    limit: int, *, before: datetime | None = None, ch: _CHClient | None = None
) -> list[Checkpoint]:
    """The most recent `limit` checkpoints, of the windows starting before `before` when
    given, oldest first."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"lim": int(limit)}
    where = ""
    if before is not None:
        where, params["before"] = "WHERE window_start < {before:DateTime}", before
    rows = await ch.query_all(
        f"""
        SELECT {_CHECKPOINT_COLUMNS}
        FROM loom.audit_checkpoints
        {where}
        ORDER BY window_start DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [_checkpoint(r) for r in reversed(rows)]


async def checkpoints_between(
    start: datetime,
    end: datetime | None,
    *,
    limit: int | None = None,
    ch: _CHClient | None = None,
) -> list[Checkpoint]:
    """The checkpoints of the windows starting in [start, end) (no end: every later one),
    oldest first, at most `limit`."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"start": start}
    bound = cap = ""
    if end is not None:
        bound, params["end"] = "AND window_start < {end:DateTime}", end
    if limit is not None:
        cap, params["lim"] = "LIMIT {lim:UInt32}", int(limit)
    rows = await ch.query_all(
        f"""
        SELECT {_CHECKPOINT_COLUMNS}
        FROM loom.audit_checkpoints
        WHERE window_start >= {{start:DateTime}} {bound}
        ORDER BY window_start
        {cap}
        """,
        params=params,
    )
    return [_checkpoint(r) for r in rows]


async def chain_position(window_start: datetime, *, ch: _CHClient | None = None) -> int:
    """The 1-based position in the chain of the window starting at `window_start`: one
    past the windows sealed before it, a window sealed twice counted once."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT uniqExact(window_start) AS n FROM loom.audit_checkpoints "
        "WHERE window_start < {ws:DateTime}",
        params={"ws": window_start},
    )
    return int((row or {}).get("n") or 0) + 1


async def receipts_chain_before(window_start: datetime, *, ch: _CHClient | None = None) -> str:
    """The newest receipt chain of a window starting before `window_start` ('' for none):
    the one the receipt chain at that window links to (`audit_chain.receipt_links`)."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT receipts_chain FROM loom.audit_checkpoints "
        "WHERE window_start < {ws:DateTime} AND receipts_chain != '' "
        "ORDER BY window_start DESC LIMIT 1",
        params={"ws": window_start},
    )
    return str((row or {}).get("receipts_chain") or "")


async def insert_checkpoint(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert("loom.audit_checkpoints", [row])
