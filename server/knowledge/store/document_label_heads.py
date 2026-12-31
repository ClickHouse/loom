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
  `loom.documents` still holds there. A label reach's erasure deletes only versions older
  than one that stays, and refreshes nothing.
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
  `loom.documents` rows to one of these.
An address with no row here keeps none of its held rows, which fails closed
(docs/architecture/labels.md, "Reading labelled rows")."""

from __future__ import annotations

from collections.abc import Collection
from typing import Final

from server.core import ch_params, governance_journal
from server.core.ch import decision_reads, query_tag, sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.label_heads import COLUMNS, TABLE

_AT = "org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}"
_SYNC: Final = " SETTINGS lightweight_deletes_sync = 2"


async def refresh(
    org: str, namespace: str, source_uris: Collection[str], *, ch: _CHClient | None = None
) -> int:
    """The rows of the namespace's documents at `source_uris` deleted and written again
    from the newest row `loom.documents` holds at each, deleted ones included; none for an
    address it holds no row of. For a statement that deleted rows of `loom.documents`
    there, which no view sees. Two statements for each list of addresses a parameter
    carries, both as decisions (the condition cache off: the rows decide what the label
    term shows), the read sequentially consistent: a replica behind a newer row would
    write an older one in its place. A write between the two lands its row here through
    the view, and the read finds it too. The copy carries no deduplication token: a retry
    selects again, and `FINAL` merges a row written twice. The statements sent."""
    client = ch or _default_client()
    sent = 0
    for part in ch_params.chunks(sorted(set(source_uris))):
        params = {"org": org, "ns": namespace, "uris": part}
        with (
            query_tag("knowledge.label_heads.refresh"),
            governance_journal.not_journalled("knowledge.label_heads"),
            decision_reads(),
        ):
            await client.execute(f"DELETE FROM {TABLE} WHERE {_AT}{_SYNC}", params)
            with sequential_reads():
                await client.execute(
                    f"INSERT INTO {TABLE} ({COLUMNS}) SELECT {COLUMNS} "
                    f"FROM loom.documents FINAL WHERE {_AT}",
                    params,
                    dedup=False,
                )
        sent += 2
    return sent
