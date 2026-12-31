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
  a saga that completed without it, and `--purge` deletes the head rows an older
  build's erasure stamped with the documents' (`stamped.STAMPED`). A document whose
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

from collections.abc import Callable, Collection
from typing import Final

from server.core import ch_params, governance_journal
from server.core.ch import decision_reads, query_tag, sequential_reads, statement_timeout
from server.core.repo_base import _CHClient, _default_client
from server.core.schema.prechecks import LABEL_HEADS_COPIED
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
            await client.execute(
                f"DELETE FROM {TABLE} WHERE {_AT}{_SYNC}",
                {"org": org, "ns": namespace, "uris": part},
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


# The (org, namespace, month) of every row `loom.documents` holds, the month its partition's.
_PLACES = (
    "SELECT org, namespace, toYYYYMM(ingested_at) AS month FROM loom.documents "
    "GROUP BY org, namespace, month ORDER BY org, namespace, month"
)
_PLACE = (
    "d.org = {org:String} AND d.namespace = {ns:String} "
    "AND toYYYYMM(d.ingested_at) = {month:UInt32}"
)
# One (org, namespace, month)'s rows of `loom.documents` whose address this table does not
# hold at their version or a later one, copied as the copy migration copies them: without
# FINAL, one insert thread, 64 MiB blocks and two read threads. The newest version held is
# read at the month's addresses alone, from every month's rows of the namespace here: a
# later version of an older month's document lives in a later month of
# `loom.documents`.
FILL_COPY: Final = (
    f"INSERT INTO {TABLE} ({COLUMNS}) SELECT "
    + ", ".join(f"d.{c}" for c in COLUMNS.split(", "))
    + " FROM loom.documents AS d LEFT ANY JOIN (SELECT cityHash64(source_uri) AS address, "
    f"max(version) AS newest FROM {TABLE} WHERE org = {{org:String}} "
    "AND namespace = {ns:String} AND cityHash64(source_uri) IN "
    f"(SELECT cityHash64(d.source_uri) FROM loom.documents AS d WHERE {_PLACE}) "
    "GROUP BY address) AS h ON cityHash64(d.source_uri) = h.address "
    f"WHERE {_PLACE} AND (h.newest IS NULL OR d.version > h.newest) "
    "SETTINGS max_threads = 2, max_insert_threads = 1, min_insert_block_size_bytes = 67108864, "
    "join_use_nulls = 1"
)
_MARK: Final = (
    f"INSERT INTO {TABLE} (org, namespace, source_uri, version) "
    "VALUES ('', '', {copied:String}, 0)"
)
# Each (org, namespace, month)'s copy runs under this deadline, which ClickHouse enforces:
# clickhouse-local, held to two CPUs, copied about 380,000 rows a second.
FILL_TIMEOUT_S: Final = 3600  # not a setting: a bound on one CLI statement, not on serving


async def fill(ch: _CHClient | None = None, *, progress: Callable[[str], None] = print) -> int:
    """Copy every row of `loom.documents` this table does not hold, one (org, namespace,
    month) at a time, then write the marker row the copy migration reads
    (`LABEL_HEADS_COPIED`), with which it copies nothing and is recorded. A killed run
    resumes: a row whose address this table holds at its version or a later one,
    copied or written since through the view, is left out, by the address's hash, which a
    collision would leave uncopied, its document's held values left out, which fails
    closed. The rows written."""
    client = ch or _default_client()
    with query_tag("knowledge.label_heads.fill"), decision_reads(), sequential_reads():
        places = await client.query_all(_PLACES)
        written = 0
        for k, place in enumerate(places, 1):
            params = {"org": place["org"], "ns": place["namespace"], "month": place["month"]}
            with statement_timeout(FILL_TIMEOUT_S):
                written += int(await client.execute(FILL_COPY, params, dedup=False) or 0)
            progress(f"{k}/{len(places)} namespace months")
        await client.execute(_MARK, {"copied": LABEL_HEADS_COPIED})
    return written
