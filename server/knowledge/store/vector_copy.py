"""The statements on `loom.chunk_ivf`, the narrow coded copy of each document chunk's
vector (`server/knowledge/domain/vector_copy.py`), that write it: a batch's rows, and the
rows of the chunks a move, a re-flag or a tag rewrite copies. Each path that removes chunk
rows deletes their copy rows beside its own deletes: a delete of versions
(`chunks.delete_versions`), the retired-version purge (`retired_purge.delete_copies`) and
the erasure's steps (`server/erasure/store/steps_memory.py`).

A copy of chunk rows writes their copy rows inside ClickHouse, under the key the chunk
copy gives them, from the same chunk rows: no vector passes through the process, and the
pick, the hidden flag, the label columns and the vector are the chunk rows' own.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import STAMP_COLUMNS
from server.knowledge.domain.vector_copy import COPY_COLUMNS
from server.knowledge.store.chunks import (
    FLAGGED_HIDDEN,
    MOVED_SQL,
    REVISION_PICK,
    ChunkFlags,
    RevisionMove,
    moves_parts,
    moves_revision_params,
    revision_params,
)

COPY_TABLE: Final = "loom.chunk_ivf"

# Every row it writes carries the stamps of its target, which the caller reads. The table
# is spelled out: tests/unit/test_retention_stamp_census.py reads an INSERT's target from
# its text, and a computed one escapes its check of the stamps.
_INSERT = f"INSERT INTO loom.chunk_ivf ({', '.join((*COPY_COLUMNS, *STAMP_COLUMNS))}) "
_STAMPS = "now(), {rd:UInt16}, {ord:UInt16}, {wd:UInt16}"
# A chunk row that holds a vector: a stub holds none, and gets no copy row.
_CARRIES_VECTOR = "embedding_dim > 0 AND length(embedding) = embedding_dim"


def _from_chunks(*, namespace: str, version: str, hidden: str, pick: str) -> str:
    """The copy rows of the chunk rows `pick` selects, their vectors read from
    `loom.chunks`. `namespace`, `version` and `hidden` are the SQL expressions of the
    copied row's own; `set_id`, `cid` and `band` are 0."""
    return (
        f"{_INSERT}SELECT org, {namespace}, embedding_model, 0, 0, 0, source_uri, chunk_idx, "
        f"{version}, {hidden}, agent, user_id, session_id, label_set_id, reach_removed, "
        f"embed_input_sha256, embedding, {_STAMPS} "
        f"FROM loom.chunks WHERE org = {{org:String}} AND {pick} AND {_CARRIES_VECTOR}"
    )


# The copy rows of the chunks `chunks.copy_revision` copies into `{to_ns:String}` at
# `{to_v:UInt64}`, and of a re-flag's, whose hidden flag is its flags' (`FLAGGED_HIDDEN`).
_REVISION = {
    "namespace": "{to_ns:String}",
    "version": "{to_v:UInt64}",
    "pick": f"source_uri = {{uri:String}} AND {REVISION_PICK}",
}
COPY_REVISION: Final = _from_chunks(**_REVISION, hidden="hidden")
COPY_REVISION_FLAGGED: Final = _from_chunks(**_REVISION, hidden=FLAGGED_HIDDEN)

# The copy rows of the chunks `chunks.copy_revisions` copies, in place, each at its
# document's new version.
COPY_REVISIONS: Final = _from_chunks(
    namespace="{ns:String}",
    version="{to_vs:Array(UInt64)}[indexOf({uris:Array(String)}, source_uri)]",
    hidden="hidden",
    pick=f"namespace = {{ns:String}} AND {MOVED_SQL}",
)


async def insert_copy_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """A chunk batch's copy rows (`vector_copy.copy_rows`), committed before it returns."""
    await (ch or _default_client()).insert(COPY_TABLE, rows, settings=committed_insert_settings())


async def copy_revision_rows(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    stamp: tuple[int, int, int],
    flags: ChunkFlags | None = None,
    ch: _CHClient | None = None,
) -> None:
    """The copy rows of the chunks `chunks.copy_revision` copies into `to_namespace` at
    `to_version`, with the target's retention `stamp`."""
    await (ch or _default_client()).execute(
        COPY_REVISION if flags is None else COPY_REVISION_FLAGGED,
        params=revision_params(
            org,
            namespace,
            source_uri,
            revision=revision,
            upto_version=upto_version,
            to_namespace=to_namespace,
            to_version=to_version,
            stamp=stamp,
            flags=flags,
        ),
        settings=committed_insert_settings(),
    )


async def copy_revisions_rows(
    org: str,
    namespace: str,
    moves: Sequence[RevisionMove],
    *,
    stamp: tuple[int, int, int],
    ch: _CHClient | None = None,
) -> None:
    """The copy rows of the chunks `chunks.copy_revisions` copies: one statement for
    every list of moves one set of parameters carries."""
    client = ch or _default_client()
    for part in moves_parts(moves):
        await client.execute(
            COPY_REVISIONS,
            params=moves_revision_params(org, namespace, part, stamp),
            settings=committed_insert_settings(),
        )
