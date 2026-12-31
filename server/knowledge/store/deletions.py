"""The audit rows that say how a document left a namespace: the move or, without one, the
newest delete or bulk delete of each deleted row, and a source's retirement rows, which
name no address. Read by the decision cascade's cause inference and by `knowledge.list
deleted_only` (docs/architecture/decision-lineage.md); `knowledge.restore` reads only the
move's own row of one address (`moved_to`).

Each read is on `loom.audit_log`'s `(org, namespace, event_type, ts)` prefix from a
lower time bound; a move's own row, written where the documents went, is found by the
namespace it names in `from_namespace`. A move's own row counts from `MOVE_ROW_SLACK`
before a row's tombstone until `MOVE_ROW_MAX` after it, a delete row from
`RETIREMENT_MATCH` before it on: an earlier row is of an earlier deletion a restore undid.
A move's own row names only the documents that moved and is written right after each
one's tombstone, so within its window it outranks any delete row, which a later call that
found the document already gone also writes.

An address can hold a row under each name, each with its own tombstone. The names are the
namespace and its derived shadow. A delete's row is written under the namespace and
counts for the address under either name, since one delete removes both; the caller
bounds it by the other row's later tombstone, so the other row's own delete does not
count for it. A move's own row counts only for the name it names in `from_namespace`, so
the move of one row never reads as the other's. Each candidate is answered with the
labels its audit row carries (`audit_label.LABELS_SQL`), for the caller to keep only
those it is served."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from server.core import audit_label, ch_params
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.deleted_reasons import RETIREMENT_MATCH

# not a setting: a page spanning more retirement rows of its sources loses the rest
RETIREMENTS_MAX: Final = 10_000
# not a setting: how far before its tombstone a move's own row may read, written by the
# same process right after it: the two clocks' rounding
MOVE_ROW_SLACK: Final = timedelta(seconds=1)
# not a setting: how long after its tombstone a move's own row still counts, written
# under the same claims right after it: a later row may follow a move back and a delete
MOVE_ROW_MAX: Final = timedelta(seconds=60)
# not a setting: bounds the rows one key adds to a read of the audit log, and the docs
# state it. A deleted row's candidate events, those inside its bound (`until`), are
# answered one row per distinct label list they carry, the unlabelled list '' included;
# a row whose candidates carry more lists than this reads as one with none. The count
# takes every list, served or not; the bound follows the rows the caller is served.
LABEL_SETS_MAX: Final = 8

_REMOVAL_EVENTS: Final = (
    """SELECT doc_namespace, src AS source_uri, labels,
       argMax(kind, rank) AS event_type, argMax(actor, rank) AS actor, argMax(at, rank) AS ts,
       argMax(dest, rank) AS moved_to
FROM (
    SELECT ts AS at, actor, event_type AS kind, if(kind = 'knowledge.move', namespace, '') AS dest,
           """
    + audit_label.LABELS_SQL
    + """ AS labels,
           arrayJoin(if(JSONHas(subject, 'source_uris'),
                        JSONExtract(subject, 'source_uris', 'Array(String)'),
                        [JSONExtractString(subject, 'source_uri')])) AS src,
           -- the row it tells of: a move's own row, the address under the name it left; a
           -- delete's row, under either name, as a delete removes both
           arrayJoin(if(kind = 'knowledge.move',
                        [JSONExtractString(subject, 'from_namespace')],
                        {names:Array(String)})) AS doc_namespace,
           -- the key's place by its id (`_key_id`), looked up only for a row at one of the
           -- keys' addresses: the address test is hashed, the lookup a scan
           if(src IN {uris:Array(String)},
              indexOf({ids:Array(String)},
                      concat(toString(length(doc_namespace)), ':', doc_namespace, src)),
              0) AS pos,
           -- ms from the row's tombstone to the audit row
           toUnixTimestamp64Milli(ts) - {deleted_ms:Array(Int64)}[pos] AS lag,
           -- the other row's later tombstone, in ms; 0 for none
           {until_ms:Array(Int64)}[pos] AS cut,
           -- a move first, then the newest
           (kind = 'knowledge.move', at) AS rank
    FROM loom.audit_log
    WHERE org = {org:String} AND ts >= {since:DateTime64(3)}
      -- a delete's row is written in the namespace; a move's own row where the documents
      -- went, naming where they came from and only the documents that moved (the row the
      -- transport writes in the namespace names every document the call asked for)
      AND ((namespace = {ns:String}
            AND event_type IN ('knowledge.delete', 'knowledge.bulk_delete'))
           OR (event_type = 'knowledge.move'
               AND JSONExtractString(subject, 'from_namespace') IN {names:Array(String)}))
)
WHERE pos > 0
  -- a move's own row from MOVE_ROW_SLACK before its tombstone, which the same process
  -- wrote just before it, until MOVE_ROW_MAX after; a delete's from RETIREMENT_MATCH before
  -- it until the other row's later tombstone, whose own delete row the same process wrote
  -- after it
  AND if(kind = 'knowledge.move',
         lag BETWEEN -{move_slack_ms:Int64} AND {move_max_ms:Int64},
         lag >= -{match_ms:Int64} AND (cut = 0 OR toUnixTimestamp64Milli(at) < cut))
GROUP BY doc_namespace, src, labels
-- one set past LABEL_SETS_MAX tells the bound was passed
LIMIT {sets:UInt32} BY doc_namespace, src
LIMIT {lim:UInt32}"""
)


async def removal_events(
    org: str,
    namespace: str,
    deleted_at: Mapping[tuple[str, str], datetime],
    *,
    until: Mapping[tuple[str, str], datetime] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `knowledge.move` row, else the newest `knowledge.delete` or
    `knowledge.bulk_delete` row, that counts for each deleted row's tombstone at
    `deleted_at[(name, address)]`, the address's row under `name`: `namespace` or its
    derived shadow, for each label set such rows carry (`labels`, as
    `audit_label.LABELS_SQL` reads it), at most one set past `LABEL_SETS_MAX` of a key,
    which tells the bound was passed. Each with its key (`doc_namespace`, `source_uri`),
    its actor and time, and for a move the namespace it went to (`moved_to`, '' for a
    delete). A delete's row of `namespace` counts for the address under both names, and
    for a key of `until` only before that time; a move's own row only for the name it came
    from."""
    if not deleted_at:
        return []
    at = {k: as_aware_utc(t) for k, t in deleted_at.items()}
    ms = {k: int(t.timestamp() * 1000) for k, t in at.items()}
    cut = {k: int(as_aware_utc(t).timestamp() * 1000) for k, t in (until or {}).items()}
    match_ms = int(RETIREMENT_MATCH.total_seconds() * 1000)
    move_slack_ms = int(MOVE_ROW_SLACK.total_seconds() * 1000)
    move_max_ms = int(MOVE_ROW_MAX.total_seconds() * 1000)
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks_multi(
        sorted(ms),
        widths=lambda k: (
            ch_params.rendered_width(_key_id(k)),
            ch_params.rendered_width(k[1]),
            ch_params.rendered_width(ms[k]),
            ch_params.rendered_width(cut.get(k, 0)),
        ),
    ):
        out += await (ch or _default_client()).query_all(
            _REMOVAL_EVENTS,
            {
                "org": org,
                "ns": namespace,
                "names": sorted({name for name, _ in part}),
                "since": min(at[k] for k in part) - RETIREMENT_MATCH,
                "ids": [_key_id(k) for k in part],
                "uris": sorted({uri for _, uri in part}),
                "deleted_ms": [ms[k] for k in part],
                "until_ms": [cut.get(k, 0) for k in part],
                "match_ms": match_ms,
                "move_slack_ms": move_slack_ms,
                "move_max_ms": move_max_ms,
                "sets": LABEL_SETS_MAX + 1,
                "lim": len(part) * (LABEL_SETS_MAX + 1),
            },
        )
    return out


def _key_id(key: tuple[str, str]) -> str:
    """A key as one string, as the statement builds it from a row: its name's length in
    bytes (ClickHouse's `length`), ':', its name, then its address. The length keeps two
    keys apart whatever their names hold; a lookup over strings is several times cheaper
    than one over tuples."""
    name, uri = key
    return f"{len(name.encode())}:{name}{uri}"


_MOVED_TO: Final = """SELECT namespace
FROM loom.audit_log
WHERE org = {org:String} AND event_type = 'knowledge.move'
  AND ts BETWEEN {since:DateTime64(3)} AND {until:DateTime64(3)}
  AND JSONExtractString(subject, 'from_namespace') = {ns:String}
  AND has(JSONExtract(subject, 'source_uris', 'Array(String)'), {uri:String})
ORDER BY ts DESC
LIMIT 1"""


async def moved_to(
    org: str,
    namespace: str,
    source_uri: str,
    deleted_at: datetime,
    *,
    ch: _CHClient | None = None,
) -> str | None:
    """Where a move took the address whose tombstone is at `deleted_at`: the namespace its
    own row was written in, None when no move row counts for that tombstone. The answer
    `removal_events` gives, since a move row that counts outranks every delete row, read
    from only the minute such a row counts in, so the org's other months are not read."""
    at = as_aware_utc(deleted_at)
    rows = await (ch or _default_client()).query_all(
        _MOVED_TO,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": at - MOVE_ROW_SLACK,
            "until": at + MOVE_ROW_MAX,
        },
    )
    return str(rows[0]["namespace"]) if rows else None


async def retirements(
    org: str,
    namespace: str,
    names: Sequence[str],
    *,
    since: datetime,
    until: datetime,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `knowledge.delete` rows a retirement of the named sources wrote between `since`
    and `until`, oldest first: each names the source, the reason and the actor, never an
    address."""
    if not names:
        return []
    return await (ch or _default_client()).query_all(
        """SELECT JSONExtractString(subject, 'source_name') AS source_name,
               JSONExtractString(subject, 'reason') AS reason, actor, ts
        FROM loom.audit_log
        WHERE org = {org:String} AND namespace = {ns:String} AND event_type = 'knowledge.delete'
          AND ts >= {since:DateTime64(3)} AND ts <= {until:DateTime64(3)}
          AND JSONExtractString(subject, 'reason') != ''
          AND JSONExtractString(subject, 'source_name') IN {names:Array(String)}
        ORDER BY ts
        LIMIT {lim:UInt32}""",
        {
            "org": org,
            "ns": namespace,
            "since": since,
            "until": until,
            "names": sorted(set(names)),
            "lim": RETIREMENTS_MAX,
        },
    )


__all__ = ["LABEL_SETS_MAX", "RETIREMENTS_MAX", "moved_to", "removal_events", "retirements"]
