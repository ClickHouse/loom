"""Each document's newest row of `loom.documents`, its key, version, revision, deletion,
label columns and writer alone, one row a document (`loom.document_label_heads`): what
the held rows' label term judges a held row by (`held_items._label_admitted_term`). The
table holds no partition key, so a read of it at a set of addresses reads the granules
of those addresses alone, where `loom.documents`, partitioned by month, costs a granule
of every partition for each one.

Its view writes a row inside every insert into `loom.documents`, and `FINAL` keeps the
newest version. No view sees a delete, so a statement that deletes rows of
`loom.documents` at known addresses is followed by `refresh` of those addresses: it
deletes their rows here and writes each again from the newest row `loom.documents` still
holds there. An erasure deletes the rows of its scope as it deletes the documents' (the
`documents.tombstone` step), where a user's row is that of a document whose newest row
the user wrote. An address with no row here keeps none of its held rows: a document
whose newest row such an erasure took, while another writer's older row stays, keeps
its held values out of `held_now` for a reader whose labels hide rows of the namespace
until its next write (docs/architecture/labels.md, "Reading labelled rows")."""

from __future__ import annotations

from collections.abc import Collection
from typing import Final

from server.core import ch_params, governance_journal
from server.core.ch import query_tag, sequential_reads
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
    carries, the read sequentially consistent: a replica behind a newer row would write an
    older one in its place. A write between the two lands its row here through the view,
    and the read finds it too. The copy carries no deduplication token: a retry selects
    again, and `FINAL` merges a row written twice. The statements sent."""
    client = ch or _default_client()
    sent = 0
    for part in ch_params.chunks(sorted(set(source_uris))):
        params = {"org": org, "ns": namespace, "uris": part}
        with (
            query_tag("knowledge.label_heads.refresh"),
            governance_journal.not_journalled("knowledge.label_heads"),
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
