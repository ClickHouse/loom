"""The parts of a fill of the documents' coded copy (`loom.chunk_ivf`) from `loom.chunks`,
copied inside ClickHouse along the chunks' key: the walk, the chunk rows the copy can
hold, the set id a filled row takes, and the read of the width the copy's vector column
is coded at. The upgrade's back-fill (`prechecks.FILL_COPY`) and a derived shadow's fill
(`vector_copy.FILL_SHADOW`) share them; each spells out its own insert's columns. The
memory fact copy's fill (`server.memory.store.vector_copy.FACTS`) takes the set id too.

Pure: no I/O.
"""

from __future__ import annotations

from typing import Final

from server.core.vectors.index.domain import copy_set_id_sql

# The rows of one namespace and model.
FILL_NS: Final = (
    "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
)
# The chunks past the walk's last one, `({after:String}, {after_idx:Int64})`, and through
# the statement's last, `({upto:String}, {upto_idx:Int64})`, along the key's
# `(source_uri, chunk_idx)`: a statement takes every version of each chunk it reaches, so
# no copy key spans two statements. The walk starts after `('', -1)`.
FILL_AFTER: Final = (
    "(source_uri > {after:String} "
    "OR (source_uri = {after:String} AND chunk_idx > {after_idx:Int64}))"
)
FILL_RANGE: Final = (
    f"{FILL_AFTER} AND (source_uri < {{upto:String}} "
    "OR (source_uri = {upto:String} AND chunk_idx <= {upto_idx:Int64}))"
)
# The chunk rows whose vector the copy can hold: no erasure stamped them
# (`doc_superseded_at`), and they carry a vector of the width the copy's codec declares,
# or of any with `{width:UInt16}` 0, for a plain copy.
FILLABLE: Final = (
    "doc_superseded_at IS NULL AND embedding_dim > 0 "
    "AND ({width:UInt16} = 0 OR embedding_dim = {width:UInt16})"
)
# The chunk rows one statement of a fill takes, and the other versions of its last chunk:
# few enough that a statement ends well inside a read timeout and holds a few hundred MiB,
# since the insert buffers its rows' vectors, however long or often revised the
# documents, and enough that the walk sends few statements.
# not a setting: a bound on one statement's time and memory, not on the copy
FILL_ROWS: Final = 20_000
# The address and chunk of the last of the next `{n:UInt32}` fillable chunk rows of the
# walk, and how many there are: none past the last one. It reads along the chunks' key.
FILL_UPTO: Final = (
    "SELECT max(source_uri) AS upto, argMax(chunk_idx, (source_uri, chunk_idx)) AS upto_idx, "
    "count() AS n FROM (SELECT source_uri, chunk_idx FROM loom.chunks "
    f"WHERE {FILL_NS} AND {FILL_AFTER} AND {FILLABLE} "
    "ORDER BY source_uri, chunk_idx LIMIT {n:UInt32})"
)
# The set id a filled copy row takes (`copy_set_id`): its source row's label set in a
# derived shadow, else 0, which an access mirror's audit stamps.
FILL_SET_ID: Final = copy_set_id_sql("namespace", label="label_set_id", other="0")
# What a fill statement selects its columns from: one row a key of each fillable chunk
# row of the range whose vector is whole and that has no copy row at its key, a retired
# version's too, which a restore serves again with no copy row of its own. Run twice, a
# statement copies nothing more.
FILL_FROM: Final = (
    f"FROM loom.chunks WHERE {FILL_NS} AND {FILL_RANGE} AND {FILLABLE} "
    "AND length(embedding) = embedding_dim "
    "AND (source_uri, chunk_idx, doc_version) NOT IN (SELECT source_uri, chunk_idx, "
    f"doc_version FROM loom.chunk_ivf WHERE {FILL_NS} AND {FILL_RANGE}) "
    "LIMIT 1 BY source_uri, chunk_idx, doc_version"
)
# The codec of the copy's vector column, which a coded install declares with its width,
# in the database `{db:String}`.
COPY_CODEC: Final = (
    "SELECT compression_codec FROM system.columns WHERE database = {db:String} "
    "AND table = 'chunk_ivf' AND name = 'embedding'"
)
