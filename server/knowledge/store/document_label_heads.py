"""Each document's newest row of `loom.documents`, its key, version, revision, deletion,
ingestion time, label columns and writer alone, one row a document
(`loom.document_label_heads`): what the held rows' label term judges a held row by
(`held_items._label_admitted_term`). The table holds no partition key, so a read of it at
a set of addresses reads the granules of those addresses alone, where `loom.documents`,
partitioned by month, costs a granule of every partition for each one.

Its view writes a row inside every insert into `loom.documents`, and `FINAL` keeps the
newest version. No view sees a delete or an update in place:
- A delete of a document's newest rows at known addresses (a restore that takes itself
  back, a document purge, a purge of named revisions) is followed by `refresh` of those
  addresses: it deletes their rows here and writes each again from the newest row
  `loom.documents` still holds there. A restore's undo deletes the rows here first
  (`clear`) and writes them again after its delete (`rewrite`), so a run cut off between
  its statements leaves the address with no row. A label reach's erasure deletes only
  versions older than one that stays, and refreshes nothing.
- An erasure deletes the head rows of its scope in a step of its own after the documents
  step (`document_label_heads.delete`); `loom erasure-re-verify --completed-since` finds
  a saga that completed without it, and a release of held documents a build without it
  ran by its hold waits, and `--purge` deletes the head rows an older build's erasure
  stamped with the documents' (`stamped.STAMPED`). A document whose
  newest row a user's erasure took is judged by another writer's older head row while
  this table holds it unmerged, and has no head once a merge dropped that row, until its
  next write.
- An update in place (a people scrub, the stamp of an erased original, a user erasure's
  supersede of the versions the user's replaced) rewrites columns no head copies, or
  `superseded_at`, which the label term does not read.
- The retention window that expires the documents' rows expires each head by the
  `ingested_at` of the newest row it copies (`server/storage/retention_overrides.py`).
- The tests in `tests/unit/test_document_label_heads.py` hold every delete of
  `loom.documents` rows, and every update in place the statement corpus holds, to one of
  these.
An address with no row here keeps none of its held rows, which fails closed
(docs/architecture/labels.md, "Reading labelled rows").

The rows `loom.documents` held before the view are copied by the
document_label_heads_copy migration, or, where the deployment is too large for it, by
`fill` (`loom document-label-heads-fill`), which ends with the marker row the migration
reads (`prechecks.LABEL_HEADS_COPIED`)."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import ch_params, governance_journal
from server.core.ch import (
    decision_reads,
    mutate_org,
    query_tag,
    sequential_reads,
    statement_timeout,
)
from server.core.repo_base import _CHClient, _default_client
from server.core.schema.prechecks import LABEL_HEADS_COPIED, LABEL_HEADS_COPY_MAX_ROWS
from server.knowledge.domain.label_heads import COLUMNS, TABLE

_AT = "org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}"
_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"


async def clear(
    org: str, namespace: str, source_uris: Collection[str], *, ch: _CHClient | None = None
) -> int:
    """Delete the rows of the namespace's documents at `source_uris`: before a statement
    that deletes their newest rows of `loom.documents`, which `rewrite` follows, so a run
    cut off between the three leaves those addresses with no row, whose held values stay
    out, which fails closed. As a decision (the condition cache off). The statements
    sent."""
    client = ch or _default_client()
    sent = 0
    for part in ch_params.chunks(sorted(set(source_uris))):
        with (
            query_tag("knowledge.label_heads.refresh"),
            governance_journal.not_journalled("knowledge.label_heads"),
            decision_reads(),
        ):
            await mutate_org(
                [org],
                f"DELETE FROM {TABLE} WHERE {_AT}{_SYNC}",
                {"org": org, "ns": namespace, "uris": part},
                client=client,
            )
        sent += 1
    return sent


async def rewrite(
    org: str, namespace: str, source_uris: Collection[str], *, ch: _CHClient | None = None
) -> int:
    """Write the rows of the namespace's documents at `source_uris` again from the newest
    row `loom.documents` holds at each, deleted ones included; none for an address it
    holds no row of. After `clear` and the statement that deleted rows of
    `loom.documents` there, which no view sees: a row of a higher version left here would
    stand over the one written. As a decision, the read sequentially consistent: a replica
    behind a newer row would write an older one in its place. A write since `clear` lands
    its row here through the view, and the read finds it too. The copy carries no
    deduplication token: a retry selects again, and `FINAL` merges a row written twice.
    The statements sent."""
    client = ch or _default_client()
    sent = 0
    for part in ch_params.chunks(sorted(set(source_uris))):
        with (
            query_tag("knowledge.label_heads.refresh"),
            decision_reads(),
            sequential_reads(),
        ):
            await client.execute(
                f"INSERT INTO {TABLE} ({COLUMNS}) SELECT {COLUMNS} "
                f"FROM loom.documents FINAL WHERE {_AT}",
                {"org": org, "ns": namespace, "uris": part},
                dedup=False,
            )
        sent += 1
    return sent


async def refresh(
    org: str, namespace: str, source_uris: Collection[str], *, ch: _CHClient | None = None
) -> int:
    """The rows of the namespace's documents at `source_uris` deleted (`clear`) and written
    again from the newest row `loom.documents` holds at each (`rewrite`): after a
    statement that deleted rows of `loom.documents` there. The statements sent."""
    return await clear(org, namespace, source_uris, ch=ch) + await rewrite(
        org, namespace, source_uris, ch=ch
    )


# The rows `loom.documents` holds in each (org, namespace, month), the month its
# partition's, in that order.
_PLACES = (
    "SELECT org, namespace, toYYYYMM(ingested_at) AS month, count() AS n "
    "FROM loom.documents GROUP BY org, namespace, month ORDER BY org, namespace, month"
)
_D_COLUMNS: Final = ", ".join(f"d.{c}" for c in COLUMNS.split(", "))
_SPACES = "(d.org, d.namespace) IN {spaces:Array(Tuple(String, String))}"
_MONTH = (
    "d.org = {org:String} AND d.namespace = {ns:String} "
    "AND toYYYYMM(d.ingested_at) = {month:UInt32}"
)


def _fill_copy(place: str, held: str) -> str:
    """The rows of `loom.documents` at `place` (a condition on `d`) whose address this
    table does not hold at their version or a later one, copied as the copy migration
    copies them: without FINAL, one insert thread, 64 MiB blocks and two read threads.
    The newest version held is read from this table's rows at `held`."""
    return (
        f"INSERT INTO {TABLE} ({COLUMNS}) SELECT {_D_COLUMNS} FROM loom.documents AS d "
        "LEFT ANY JOIN (SELECT cityHash64(org, namespace, source_uri) AS address, "
        f"max(version) AS newest FROM {TABLE} WHERE {held} GROUP BY address) AS h "
        "ON cityHash64(d.org, d.namespace, d.source_uri) = h.address "
        f"WHERE {place} AND (h.newest IS NULL OR d.version > h.newest) "
        "SETTINGS max_threads = 2, max_insert_threads = 1, "
        "min_insert_block_size_bytes = 67108864, join_use_nulls = 1"
    )


# Whole namespaces, of any orgs: every row of theirs here.
FILL_SPACES: Final = _fill_copy(
    _SPACES, "(org, namespace) IN {spaces:Array(Tuple(String, String))}"
)
# One month of one namespace: its rows here at the month's addresses alone, from every
# month, since a later version of an older month's document lives in a later month of
# `loom.documents`.
FILL_MONTH: Final = _fill_copy(
    _MONTH,
    "org = {org:String} AND namespace = {ns:String} AND cityHash64(org, namespace, "
    "source_uri) IN (SELECT cityHash64(d.org, d.namespace, d.source_uri) "
    f"FROM loom.documents AS d WHERE {_MONTH})",
)
# The most rows of `loom.documents` one statement of `fill` copies, where a namespace
# holds no more: the copy migration's bound, which it copies in one statement too.
FILL_BATCH_ROWS: Final = LABEL_HEADS_COPY_MAX_ROWS


@dataclass
class FillBatch:
    """One statement of `fill`: whole namespaces (`month` None), or one month of one
    namespace, as (org, namespace) pairs, and the rows `loom.documents` holds there."""

    spaces: list[tuple[str, str]]
    month: int | None
    rows: int


def fill_batches(places: Sequence[Mapping[str, Any]], *, limit: int) -> list[FillBatch]:
    """The statements of `fill` for `places` (`_PLACES`, in key order): whole namespaces,
    of any orgs, whose rows together are at most `limit` and whose pairs one parameter
    carries, and each month apart of a namespace of more rows than `limit`. A statement
    costs tens of milliseconds whatever it copies, so a deployment of many small
    namespaces takes a few statements, not one a namespace and month."""
    spaces: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for p in places:
        key = (str(p["org"]), str(p["namespace"]))
        spaces.setdefault(key, []).append((int(p["month"]), int(p["n"])))
    out: list[FillBatch] = []
    open_: FillBatch | None = None
    width = 0  # the bytes of `open_`'s pairs as one parameter renders them
    for space, months in spaces.items():
        rows = sum(n for _, n in months)
        if rows > limit:
            out += [FillBatch([space], month, n) for month, n in months]
            continue
        wide = ch_params.rendered_width(space)
        if (
            open_ is not None
            and open_.rows + rows <= limit
            and width + wide <= ch_params.FIELD_BYTES
        ):
            open_.spaces.append(space)
            open_.rows += rows
            width += wide
            continue
        open_, width = FillBatch([space], None, rows), wide
        out.append(open_)
    return out


_MARK: Final = (
    f"INSERT INTO {TABLE} (org, namespace, source_uri, version) "
    "VALUES ('', '', {copied:String}, 0)"
)
# Each batch's copy runs under this deadline, which ClickHouse enforces: clickhouse-local,
# held to two CPUs, copied about 500,000 rows a second, so a batch of `FILL_BATCH_ROWS`
# in about 20 s.
FILL_TIMEOUT_S: Final = 3600  # not a setting: a bound on one CLI statement, not on serving


async def fill(ch: _CHClient | None = None, *, progress: Callable[[str], None] = print) -> int:
    """Copy every row of `loom.documents` this table does not hold, a batch at a time
    (`fill_batches`: small namespaces together, a large one a month at a time), then
    write the marker row the copy migration reads (`LABEL_HEADS_COPIED`), with which it
    copies nothing and is recorded. A killed run resumes: a row whose address this table
    holds at its version or a later one, copied or written since through the view, is
    left out, by the address's hash, which a collision would leave uncopied, its
    document's held values left out, which fails closed. The rows written."""
    client = ch or _default_client()
    with query_tag("knowledge.label_heads.fill"), decision_reads(), sequential_reads():
        batches = fill_batches(await client.query_all(_PLACES), limit=FILL_BATCH_ROWS)
        written = 0
        for k, b in enumerate(batches, 1):
            params: dict[str, Any]
            if b.month is None:
                sql, params = FILL_SPACES, {"spaces": b.spaces}
            else:
                ((org, ns),) = b.spaces
                sql, params = FILL_MONTH, {"org": org, "ns": ns, "month": b.month}
            with statement_timeout(FILL_TIMEOUT_S):
                written += int(await client.execute(sql, params, dedup=False) or 0)
            progress(f"{k}/{len(batches)} batches")
        await client.execute(_MARK, {"copied": LABEL_HEADS_COPIED})
    return written
