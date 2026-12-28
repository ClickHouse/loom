"""The statements on `loom.chunk_ivf`, the narrow coded copy of each document chunk's
vector (`server/knowledge/domain/vector_copy.py`), that write it: a batch's rows, and the
rows of the chunks a move, a re-flag or a tag rewrite copies; and those of the copy
count, the `ivf` build's samples, rewrites and recall check, the upkeep of a clustered
copy (an erasure's re-centre and a split), and the reads of a search: the `ivf` read, the
read of a whole copy, the scan ranked from the copy (`ranked`, over a bounded set of
chunk keys `ranked_within`, over more `ranked_in_runs`) and the exact distances of a
page's keys (`distances`); and a derived shadow's fill and re-stamp (`fill_shadow`,
`restamp_shadow`). Also a write's lookup of the stored vector of each of its embedding
inputs (`vectors_by_input`), which reads `loom.chunks` for a readable shadow, whose copy
may lack a row (`vector_copy.complete`). Each path that removes chunk rows deletes their
copy rows beside its own deletes: a delete of versions (`chunks.delete_versions`), the
retired-version purge (`retired_purge.delete_copies`) and the erasure's steps
(`server/erasure/store/steps_memory.py`). A shadow's fill and re-stamp, which none of them
waits for, delete the copy rows they wrote of a chunk deleted while they ran.

A copy of chunk rows writes their copy rows inside ClickHouse, under the key the chunk
copy gives them: no vector passes through the process. The pick, the hidden flag and the
label columns are the chunk rows' own, and the vector is their copy rows' (a chunk may
store none of its own: `drops_vector` in `server/knowledge/domain/vector_copy.py`), but
out of a derived shadow, whose copy may lack a chunk and whose chunks keep their vectors
(`vector_copy.complete`): there it is the chunk rows' own.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

import numpy as np
from clickhouse_connect.driver.exceptions import DatabaseError
from clickhouse_connect.driver.external import ExternalData

from server.core import ch_params, ch_stream, label_scope
from server.core.background import bounded_gather
from server.core.ch import (
    CHClient,
    decision_reads,
    get_client,
    own_write_reads,
    statement_timeout,
)
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.ch_names import split_table
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client, _Reads
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.schema.vector_codec_ddl import codec_width
from server.core.vectors.index import copy_fill
from server.core.vectors.index.domain import COPY_NAMESPACES, copy_set_id_sql

# A copy statement stops at the index fill's limit, short of the build's fill limit by
# the same commit margin, which an erasure's wait for the fills relies on.
from server.core.vectors.index.domain import FILL_SECONDS as FILL_SECONDS
from server.core.vectors.search_settings import vector_search_settings
from server.knowledge.domain.live_chunks import live_chunk_sql, live_copy_sql
from server.knowledge.domain.shadow_clusters import rows_by_set
from server.knowledge.domain.vector_copy import (
    COPY_COLUMNS,
    complete,
    keyed_copy_sql,
    own_vectors_sql,
)
from server.knowledge.store.chunks import (
    FLAGGED_HIDDEN,
    LISTED,
    MOVED_SQL,
    REVISION_PICK,
    ChunkFlags,
    RevisionMove,
    column_file,
    moves_parts,
    moves_revision_params,
    revision_params,
)
from server.knowledge.store.lexical import KEY, Reader, ranked_sql, text_index_settings
from server.knowledge.store.source_candidates import (
    KEYED_BATCH,
    VersionKey,
    unranked,
    version_key,
)

# `vector_copy.TABLE`, spelled out: the statement census of the coded reads and the label
# scope check read a statement's table from a string of its own module.
COPY_TABLE: Final = "loom.chunk_ivf"


# Every row it writes carries the time and the stamps of its target's chunk copies, which
# the caller gives, so the copy row expires with its chunk. The table is spelled out:
# tests/unit/test_retention_stamp_census.py reads an INSERT's target from its text, and a
# computed one escapes its check of the stamps.
_INSERT = f"INSERT INTO loom.chunk_ivf ({', '.join((*COPY_COLUMNS, *STAMP_COLUMNS))}) "
_STAMPS = "{created_at:DateTime}, {rd:UInt16}, {ord:UInt16}, {wd:UInt16}"
# The chunk columns the pick of a revision copy reads; `flag` is the copied row's hidden
# flag, named apart from the stored one its condition may read.
_PICKED = (
    "org, embedding_model, embedding_dim, source_uri, chunk_idx, doc_version, agent, "
    "user_id, session_id, label_set_id, reach_removed"
)


def _copy_columns(namespace: str, version: str, set_id: str, labels: str, row: str) -> str:
    """The columns of a revision's copy row: those of the chunk row `k`, but its
    namespace, version, set and label columns (`namespace`, `version`, `set_id` and
    `labels`, SQL expressions), its hidden flag `k.flag`, and its digest and vector, those
    of `row`; `cid` and `band` are 0."""
    return (
        f"k.org, {namespace}, k.embedding_model, {set_id}, 0, 0, k.source_uri, k.chunk_idx, "
        f"{version}, k.flag, k.agent, k.user_id, k.session_id, {labels}, "
        f"{row}.embed_input_sha256, {row}.embedding, {_STAMPS}"
    )


def _revision_pick(hidden: str, pick: str, vector: str = "") -> str:
    """The chunk rows of `{ns:String}` that `pick` selects and that carry a width, each
    with `_PICKED`, the columns `vector` names and its hidden flag `hidden` as `flag`. A
    stub (`embedding_dim` 0) holds no vector and gets no copy row."""
    return (
        f"SELECT {_PICKED}{vector}, {hidden} AS flag FROM loom.chunks "
        f"WHERE org = {{org:String}} AND {pick} AND embedding_dim > 0"
    )


_LABEL = "k.label_set_id"
_LABELS = "k.label_set_id, k.reach_removed"


def _revision_copy(
    *,
    namespace: str,
    version: str,
    hidden: str,
    pick: str,
    addresses: str,
    kept: str,
    label: str = _LABEL,
    labels: str = _LABELS,
) -> str:
    """The copy rows of the chunk rows of `{ns:String}` that `pick` selects, their vectors
    read from their own copy rows at `addresses` (`vector_copy.keyed_copy_sql`).
    `namespace`, `version`, `hidden` and `labels` are the SQL expressions of the copied
    row's own. Its set is `label` in a derived shadow (`copy_set_id_sql`), else `kept`, an
    expression over the copy row `c` it reads."""
    set_id = copy_set_id_sql(namespace, label=label, other=kept)
    return _INSERT + keyed_copy_sql(
        _copy_columns(namespace, version, set_id, labels, "c"),
        _revision_pick(hidden, pick),
        namespace="{ns:String}",
        addresses=addresses,
    )


def _shadow_revision_copy(
    *,
    namespace: str,
    version: str,
    hidden: str,
    pick: str,
    label: str = _LABEL,
    labels: str = _LABELS,
) -> str:
    """`_revision_copy` out of a derived shadow, whose copy may lack a chunk
    (`vector_copy.complete`): each vector is its chunk row's own, which a shadow keeps
    (`vector_copy.own_vectors_sql`). Its set is `label` in a shadow, else 0: the copy is
    into another namespace."""
    set_id = copy_set_id_sql(namespace, label=label, other="0")
    return _INSERT + own_vectors_sql(
        _copy_columns(namespace, version, set_id, labels, "k"),
        _revision_pick(hidden, pick, ", embed_input_sha256, embedding"),
    )


# The copy rows of the chunks `chunks.copy_revision` copies into `{to_ns:String}` at
# `{to_v:UInt64}`, of a re-flag's, whose hidden flag is its flags' (`FLAGGED_HIDDEN`),
# and of a relabel's, whose label columns are the bound label's. A copy into a derived
# shadow takes the label set it writes (`copy_set_id_sql`); any other copy within its
# namespace keeps its access set, and one into another namespace takes set 0, which a
# mirror's audit stamps. Each comes twice: out of a namespace whose copy holds every
# chunk, and out of a derived shadow (`_FROM_SHADOW`).
_TO = {
    "namespace": "{to_ns:String}",
    "version": "{to_v:UInt64}",
    "pick": f"source_uri = {{uri:String}} AND {REVISION_PICK}",
}
_KEYED = {
    "addresses": "c.source_uri = {uri:String}",
    "kept": "if({to_ns:String} = {ns:String}, c.set_id, 0)",
}
_RELABEL = {"label": "{l_set:UInt64}", "labels": "{l_set:UInt64}, {l_removed:Array(String)}"}
COPY_REVISION: Final = _revision_copy(**_TO, **_KEYED, hidden="hidden")
COPY_REVISION_FLAGGED: Final = _revision_copy(**_TO, **_KEYED, hidden=FLAGGED_HIDDEN)
COPY_REVISION_RELABELLED: Final = _revision_copy(**_TO, **_KEYED, **_RELABEL, hidden="hidden")
COPY_REVISION_FROM_SHADOW: Final = _shadow_revision_copy(**_TO, hidden="hidden")
COPY_REVISION_FLAGGED_FROM_SHADOW: Final = _shadow_revision_copy(**_TO, hidden=FLAGGED_HIDDEN)
COPY_REVISION_RELABELLED_FROM_SHADOW: Final = _shadow_revision_copy(
    **_TO, **_RELABEL, hidden="hidden"
)

# The copy rows of the chunks `chunks.copy_revisions` copies, in place, each at its
# document's new version and in its access set, or in a derived shadow its label set,
# and their vectors, out of a shadow, from its chunks.
_IN_PLACE = {
    "namespace": "{ns:String}",
    "version": "{to_vs:Array(UInt64)}[indexOf({uris:Array(String)}, k.source_uri)]",
    "hidden": "hidden",
    "pick": f"namespace = {{ns:String}} AND {MOVED_SQL}",
}
COPY_REVISIONS: Final = _revision_copy(
    **_IN_PLACE, addresses="c.source_uri IN {uris:Array(String)}", kept="c.set_id"
)
COPY_REVISIONS_FROM_SHADOW: Final = _shadow_revision_copy(**_IN_PLACE)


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
    created_at: datetime,
    flags: ChunkFlags | None = None,
    labels: tuple[int, Sequence[str]] | None = None,
    ch: _CHClient | None = None,
) -> None:
    """The copy rows of the chunks `chunks.copy_revision` copies into `to_namespace` at
    `to_version`, with the target's retention `stamp` and the copies' `created_at`:
    re-flagged with `flags`, or relabelled with `labels` (a label set id and removal
    entries), as the chunks are. Out of a derived shadow, each vector is its chunk's."""
    if flags is not None and labels is not None:
        raise ValueError("a revision copy re-flags or relabels, not both")
    params = revision_params(
        org,
        namespace,
        source_uri,
        revision=revision,
        upto_version=upto_version,
        to_namespace=to_namespace,
        to_version=to_version,
        stamp=stamp,
        created_at=created_at,
        flags=flags,
    )
    keyed = complete(namespace)
    if labels is not None:
        statement = COPY_REVISION_RELABELLED if keyed else COPY_REVISION_RELABELLED_FROM_SHADOW
        params |= {"l_set": labels[0], "l_removed": list(labels[1])}
    elif flags is not None:
        statement = COPY_REVISION_FLAGGED if keyed else COPY_REVISION_FLAGGED_FROM_SHADOW
    else:
        statement = COPY_REVISION if keyed else COPY_REVISION_FROM_SHADOW
    await (ch or _default_client()).execute(
        statement, params=params, settings=committed_insert_settings()
    )


async def copy_revisions_rows(
    org: str,
    namespace: str,
    moves: Sequence[RevisionMove],
    *,
    stamp: tuple[int, int, int],
    created_at: datetime,
    ch: _CHClient | None = None,
) -> None:
    """The copy rows of the chunks `chunks.copy_revisions` copies, with its `stamp` and
    `created_at`: one statement for every list of moves one set of parameters carries.
    In a derived shadow, each vector is its chunk's."""
    client = ch or _default_client()
    statement = COPY_REVISIONS if complete(namespace) else COPY_REVISIONS_FROM_SHADOW
    for part in moves_parts(moves):
        await client.execute(
            statement,
            params=moves_revision_params(org, namespace, part, stamp, created_at),
            settings=committed_insert_settings(),
        )


# --- The reads that take a chunk's vector from the copy ---

# Each read takes the vectors of the namespaces it reads from their copies, which are
# complete (`server/knowledge/domain/vector_copy.py` says when a copy is), and a derived
# shadow's, whose copy may lack one (`vector_copy.complete`), from `loom.chunks`.

# `vectors_by_input`'s statements. By address: the write's own addresses, sent as the
# external table `listed`, with the digests as `wanted`. The probe: the digests bound as a
# parameter, over the namespace's range for the model, and the retired ingestions of the
# addresses whose rows hold one of them. Either way the liveness subquery reads the
# retired ingestions of the addresses the statement reads, not the namespace's. `LIMIT 1
# BY` keeps one row of a digest several chunks hold and streams the rows; grouping with
# `any(embedding)` copies each vector into the aggregation state, ten times the memory.
_INPUTS = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {em:String}"
_WANTED = f"{LISTED} AND embed_input_sha256 IN (SELECT sha FROM wanted)"
_PROBE = "embed_input_sha256 IN {shas:Array(String)}"


def _probed(table: str) -> str:
    """The addresses of `table`'s rows that hold one of the probed digests."""
    return f"source_uri IN (SELECT source_uri FROM {table} WHERE {_INPUTS} AND {_PROBE})"


def _copy_vectors_sql(at: str, addresses: str) -> str:
    """The copy's vectors of the digests `at` names: of the width asked for, and not the
    zeros of a placeholder."""
    return (
        f"SELECT embed_input_sha256 AS sha, embedding AS vector FROM {COPY_TABLE} WHERE {_INPUTS}"
        f" AND {at} AND length(embedding) = {{dim:UInt16}} AND L2Norm(embedding) > 0"
        f" AND {live_copy_sql(namespace='ns', model='em', addresses=addresses)}"
        " LIMIT 1 BY embed_input_sha256"
    )


def _chunk_vectors_sql(at: str, addresses: str) -> str:
    """The chunks' vectors of the digests `at` names, of the width asked for."""
    return (
        f"SELECT embed_input_sha256 AS sha, embedding AS vector FROM loom.chunks WHERE {_INPUTS}"
        f" AND {at} AND embedding_dim = {{dim:UInt16}} AND length(embedding) = {{dim:UInt16}}"
        f" AND {live_chunk_sql(namespace='ns', model='em', addresses=addresses)}"
        " LIMIT 1 BY embed_input_sha256"
    )


# The statement by address and the probe, by whether they read the copy.
_VECTORS_SQL: Final = {
    True: (_copy_vectors_sql(_WANTED, LISTED), _copy_vectors_sql(_PROBE, _probed(COPY_TABLE))),
    False: (
        _chunk_vectors_sql(_WANTED, LISTED),
        _chunk_vectors_sql(_PROBE, _probed("loom.chunks")),
    ),
}
# Past this many rows read the probe throws and finds nothing. ClickHouse adds up the rows
# of the granules its index analysis keeps as it goes, so in a namespace too large for the
# probe it stops before reading a granule, having read part of the bloom filter. Measured
# on `loom.chunks`, whose granules hold 8,192 rows (about a byte of bloom filter a row):
# both reads of the statement together take about 7% to 9% of the namespace's range for
# the model for one or two digests, and two thirds for 16, so the bound passes a probe of
# two digests up to about 1,100,000 chunk rows and one of 16 up to about 150,000. On the
# copy the digests' and the addresses' bloom filters decide alone which granules are read.
PROBE_ROWS_READ = 100_000  # not a setting: what a small write may spend

# `distances`' statement: the vectors of the keys `{keys}` binds. The addresses `{uris}`
# binds again alone let the copy's `source_bloom` index skip granules. It sends no codes
# setting, so every distance is the exact one of the stored values.
_DISTANCES = (
    f"SELECT {KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance "
    f"FROM {COPY_TABLE} WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}} "
    "AND embedding_model = {model:String} AND source_uri IN {uris:Array(String)} "
    f"AND ({KEY}) IN {{keys:Array(Tuple(String, String, UInt32, UInt64))}}"
)


async def vectors_by_input(
    org: str,
    namespace: str,
    embedding_model: str,
    embedding_dim: int,
    input_shas: list[str],
    *,
    from_copy: bool,
    source_uris: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, list[float]]:
    """The stored vector of each embedding input (by its sha256) this namespace's live
    chunks hold under `embedding_model`, at `source_uris` when given: the same text under
    the same model is the same vector, and no namespace reuses another's. Read from the
    namespace's copy with `from_copy`, else from its chunks.

    With `source_uris` the statement reads those addresses alone, and the addresses and
    digests travel as external tables, so no list bounds the call and none is written
    into the query log. Without them it probes the namespace's whole range for the model,
    where the digests' bloom filter skips a granule holding none of k digests with
    probability 0.975^k: a caller sends only a few that way, and a probe that would read
    more than `PROBE_ROWS_READ` rows finds nothing."""
    if not input_shas or (source_uris is not None and not source_uris):
        return {}
    ch = ch or _default_client()
    listed_sql, probed_sql = _VECTORS_SQL[from_copy]
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "em": embedding_model,
        "dim": embedding_dim,
    }
    if source_uris is None:
        try:
            rows = await ch.query_all(
                probed_sql,
                params={**params, "shas": input_shas},
                settings={"max_rows_to_read": PROBE_ROWS_READ, "read_overflow_mode": "throw"},
            )
        except DatabaseError as e:
            if error_code(e) != TOO_MANY_ROWS_CODE:
                raise
            return {}  # the namespace is too large for a probe: its inputs are embedded
    else:
        tables = ExternalData(**column_file("listed", "source_uri", source_uris))
        tables.add_file(**column_file("wanted", "sha", input_shas))
        rows = await ch.query_all(listed_sql, params=params, external_data=tables)
    return {str(r["sha"]): [float(x) for x in r["vector"]] for r in rows}


async def distances(
    org: str,
    embedding_model: str,
    query: Sequence[float],
    keys: Sequence[VersionKey],
    *,
    ch: _Reads | None = None,
    at_once: int,
) -> dict[VersionKey, float]:
    """The exact cosine distance from `query` of each of `keys` the copy holds, read from
    its copy row: `KEYED_BATCH` keys a statement, as a keyed read of the chunks binds, the
    statements `at_once` at a time, as the caller's own row read sends its. A key with no
    copy row has no entry. The caller reads the keys under its own scope: this reads only
    their vectors."""
    client = ch or _default_client()
    wanted = sorted(set(keys))
    batches = [wanted[at : at + KEYED_BATCH] for at in range(0, len(wanted), KEYED_BATCH)]
    reads = [
        client.query_all(
            _DISTANCES,
            params={
                "org": org,
                "nss": sorted({key[0] for key in batch}),
                "model": embedding_model,
                "q": list(query),
                "uris": sorted({key[1] for key in batch}),
                "keys": batch,
            },
        )
        for batch in batches
    ]
    found: dict[VersionKey, float] = {}
    for rows in await bounded_gather(at_once, reads):
        found.update((version_key(r), float(r["distance"])) for r in rows)
    return found


# The chunk keys a keyed ranking holds at most (`ranked_within`, a run of
# `ranked_in_runs`). Measured over one namespace with 64-value vectors, the keyed ranking
# of 1,000,000 keys used 145 MiB in 0.71 s and of 10,000,000 663 MiB in 16.6 s, and the
# ranking of the copy rows under their own scope 4.6 MiB in 0.13 s and 8.5 MiB in 1.1 s.
KEYED_ROWS: Final = 1_000_000  # not a setting: what one ranking may hold in memory


async def ranked(
    where: list[str],
    params: dict[str, Any],
    *,
    keyed: bool,
    limit: int,
    exact: bool = False,
    columns: str = "",
    ch: Reader,
) -> list[dict[str, Any]]:
    """The copy rows a search's scope `where` holds, nearest the query first, `limit` at
    most, each with its key, its distance and `columns`: at full precision when `exact`,
    else codes first where the copy's column carries the codec. `where` reads the copy
    rows, or with `keyed` the chunks whose keys the copy rows are ranked among
    (`lexical.ranked_sql`). `params` binds the scope's terms, and `org`, `nss`, `model`
    and `q` as a search's scope does."""
    sql = ranked_sql(
        " AND ".join(where),
        keyed=keyed,
        limit="{n:UInt32}",
        settings=vector_search_settings(
            limit=limit, quantized=False if exact else None, table=COPY_TABLE
        ),
        columns=columns,
    )
    return await ch.query_all(sql, params={**params, "n": limit}, **text_index_settings(where))


async def ranked_within(
    where: list[str],
    params: dict[str, Any],
    *,
    limit: int,
    exact: bool = False,
    columns: str = "",
    ch: Reader,
) -> list[dict[str, Any]] | None:
    """`ranked` with `keyed`, or None when `where` selects more than `KEYED_ROWS` chunk
    rows, which a count sent first tells: it reads them no further than one row past the
    bound, where ClickHouse stops, and no ranking is sent. The count bounds the keys
    alone, not the sets the scope's own terms build (the retired ingestions, the
    withheld sources), whatever their size."""
    counted = await ch.query_all(
        f"SELECT count() AS n FROM (SELECT 1 FROM loom.chunks WHERE {' AND '.join(where)}"
        " LIMIT {past:UInt32})",
        params={**unranked(params), "past": KEYED_ROWS + 1},
        **text_index_settings(where),
    )
    if int(counted[0]["n"]) > KEYED_ROWS:
        return None
    return await ranked(where, params, keyed=True, limit=limit, exact=exact, columns=columns, ch=ch)


async def ranked_in_runs(
    where: list[str],
    params: dict[str, Any],
    *,
    limit: int,
    exact: bool = False,
    columns: str = "",
    ch: Reader,
) -> list[dict[str, Any]]:
    """`ranked` with `keyed` over more chunk keys than one ranking may hold: the keys
    `where` selects, cut in the order of the chunks' sort key (by namespace, then by
    address) into runs of `KEYED_ROWS` keys, one run at a time. Each run's last key is
    read first (`_run_end_sql`), then the run's copy rows are ranked in a statement of
    its own, and the `limit` nearest of all the runs are kept. An address's keys stay in
    one run, so a run holds the keys of one address more at most, and the last run is
    the rest. A run is a range of the sort key, which prunes the chunks both statements
    read: the runs read the scope's chunks once to cut them, in order and a few blocks
    at a time, and once to rank them."""
    unbound = unranked(params)
    sent = text_index_settings(where)
    nearest: list[dict[str, Any]] = []
    past: list[str] = []
    after: dict[str, str] = {}
    while True:
        run = [*where, *past]
        ends = await ch.query_all(
            _run_end_sql(" AND ".join(run)),
            params={**unbound, **after, "past": KEYED_ROWS - 1},
            **sent,
        )
        bound = dict(after)
        if ends:
            (end,) = ends
            bound |= {"run_ns_last": str(end["namespace"]), "run_last": str(end["source_uri"])}
            run.append(_RUN_UPTO)
        part = await ranked(
            run, params | bound, keyed=True, limit=limit, exact=exact, columns=columns, ch=ch
        )
        nearest = sorted([*nearest, *part], key=lambda r: float(r["distance"]))[:limit]
        if not ends:
            return nearest
        past = [_RUN_PAST]
        after = {"run_ns_after": bound["run_ns_last"], "run_after": bound["run_last"]}


# The ends of a run of `ranked_in_runs`, ranges of the chunks' sort key: past the last
# key of the run before it, and up to its own last key. Each is a comparison of the
# namespace, then of the address, which ClickHouse prunes granules by.
_RUN_PAST = (
    "(namespace > {run_ns_after:String} "
    "OR (namespace = {run_ns_after:String} AND source_uri > {run_after:String}))"
)
_RUN_UPTO = (
    "(namespace < {run_ns_last:String} "
    "OR (namespace = {run_ns_last:String} AND source_uri <= {run_last:String}))"
)


def _run_end_sql(where: str) -> str:
    """The namespace and address of the chunk row `{past}` rows past the first that
    `where` selects, in the order of the chunks' sort key; no row past the last.
    ClickHouse reads the rows in that order and stops there, so the statement holds a
    few blocks of them, not the run's keys. Over 10,000,000 one-chunk documents of one
    namespace, each run's end took at most 35 MiB (89 MiB before the table's parts
    merged), where one statement that counted every address's rows to cut every run
    took 361 MiB."""
    return (
        f"SELECT namespace, source_uri FROM loom.chunks WHERE {where} "
        "ORDER BY namespace, source_uri LIMIT 1 OFFSET {past:UInt32}"
    )


# --- The copy fill, the `ivf` build and the `ivf` read ---

# A namespace's copy rows of one model, of every set: what the rewrite and the sizes
# read. A plain namespace's reads take set 0 alone (`_SCOPE`), which all its rows carry.
_NS = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
_SCOPE = f"{_NS} AND set_id = 0"
_LIVE_COPY = live_copy_sql(namespace="ns", model="model")
# The copy rows of no cluster of a generation, whose ids run from `lo` to `hi`: the
# fresh tier, and the ids of a generation trained before. Every set, in the table's key
# order after a cursor (set, cluster, address, chunk, version). The terms on the set,
# the cluster and the address bound the read to the key range from the cursor on, which
# the tuple comparison alone does not. Each is inserted again with only its cluster and
# band replaced.
_REWRITE_SELECT = (
    "SELECT org, namespace, embedding_model, set_id, cid, source_uri, chunk_idx, doc_version, "
    "hidden, agent, user_id, session_id, label_set_id, reach_removed, embed_input_sha256, "
    "CAST(embedding AS Array(Float32)) AS embedding, created_at "
    f"FROM {COPY_TABLE} WHERE {_NS} AND NOT (cid BETWEEN {{lo:UInt32}} AND {{hi:UInt32}}) "
)
_REWRITE_ORDER = "ORDER BY set_id, cid, source_uri, chunk_idx, doc_version LIMIT {n:UInt32}"
REWRITE_ROWS: Final = (
    f"{_REWRITE_SELECT}"
    "AND (set_id > {s:UInt64} OR (set_id = {s:UInt64} AND (cid > {c:UInt32} "
    "OR (cid = {c:UInt32} AND source_uri >= {u:String})))) "
    "AND (set_id, cid, source_uri, chunk_idx, doc_version) > "
    "({s:UInt64}, {c:UInt32}, {u:String}, {i:UInt32}, {v:UInt64}) "
    f"{_REWRITE_ORDER}"
)
# The same rows of the cursor's set alone: a derived shadow's rewrite reads each label
# set it clusters as a key range of its own, and no row of a set it reads whole.
SET_REWRITE_ROWS: Final = (
    f"{_REWRITE_SELECT}"
    "AND set_id = {s:UInt64} AND (cid > {c:UInt32} OR (cid = {c:UInt32} "
    "AND source_uri >= {u:String})) AND (cid, source_uri, chunk_idx, doc_version) > "
    "({c:UInt32}, {u:String}, {i:UInt32}, {v:UInt64}) "
    f"{_REWRITE_ORDER}"
)
# A rewrite batch's read reads its key range in order and stops at its limit, so a
# batch reads about its own rows from each part. Lazy materialization would sort the
# key columns of every row from the cursor to the namespace's end instead, which makes
# the whole rewrite read the namespace's keys once a batch.
REWRITE_SETTINGS: Final = {
    "max_execution_time": FILL_SECONDS,
    "query_plan_optimize_lazy_materialization": 0,
}
# The rows a rewrite inserted again, by their literal key and former cluster: a range
# would also delete a row a writer added after the rewrite read its batch. `<keys>` is
# the keys' term over as many parameters as they need (`ch_params.one_of`). The
# namespace's tag (`rewrite_tag`) is a term that holds for every row and that
# system.mutations keeps in the delete's command, where `REWRITES_UNAPPLIED` finds it.
DELETE_REWRITTEN: Final = (
    f"DELETE FROM {COPY_TABLE} WHERE {_NS} AND ({{tag:String}} = {{tag:String}}) AND <keys>"
)
# Of the keys (set, cluster, address, chunk, version) a rewrite read, those still stored
# after it inserted them again: a delete outside the clusters lease took the others
# while the batch was in flight.
HELD_KEYS: Final = (
    f"SELECT set_id, cid, source_uri, chunk_idx, doc_version FROM {COPY_TABLE} WHERE {_NS} "
    "AND (set_id, cid, source_uri, chunk_idx, doc_version) IN "
    "{keys:Array(Tuple(UInt64, UInt32, String, UInt32, UInt64))}"
)
# The deletes of a namespace's rewritten rows ClickHouse may hold unapplied before a
# rewrite (the build's, or the upkeep's assignment) begins no batch: a table past
# `number_of_mutations_to_delay` unapplied mutations delays every insert into it.
# not a setting: it bounds the mutations one rewrite queues.
REWRITE_DELETES_AHEAD: Final = 8
# The deletes of a namespace's rewritten rows ClickHouse has not applied yet: until it
# has, a moved row is read under its former cluster too.
REWRITES_UNAPPLIED: Final = (
    "SELECT count() AS n FROM system.mutations WHERE database = {db:String} "
    "AND table = {t:String} AND is_done = 0 AND position(command, {tag:String}) > 0"
)
_REWRITTEN_KEY = "(set_id, cid, source_uri, chunk_idx, doc_version)"
_REWRITTEN_TYPE = "Tuple(UInt64, UInt32, String, UInt32, UInt64)"
# The keys of a rewrite batch that already hold a row in a generation's clusters: rows a
# stopped turn inserted there before the delete of their former rows was sent, or
# applied, so the cursor it saved is behind them. `<uris>` and `<keys>` are the batch's
# addresses and keys over as many parameters as they need (`ch_params.one_of`).
REWRITTEN_KEYS: Final = (
    f"SELECT set_id, source_uri, chunk_idx, doc_version FROM {COPY_TABLE} WHERE {_NS} "
    "AND cid BETWEEN {lo:UInt32} AND {hi:UInt32} AND <uris> AND <keys>"
)
# The keys one delete of rewritten rows names, in bytes as they are bound: the moved
# rows of as many rewrite batches as fit, since each delete is a mutation every part of
# the table takes, and a statement within what a replicated table's mutation entry
# holds. not a setting: it bounds a statement
REWRITE_DELETE_BYTES: Final = 8 * ch_params.FIELD_BYTES
CLUSTER_SIZES: Final = f"SELECT cid, count() AS n FROM {COPY_TABLE} WHERE {_NS} GROUP BY cid"
# A deterministic sample of a namespace's vectors: `take` rows in `of` by their key's
# hash, so the sample is spread over the whole namespace and its limit cuts few rows.
_SAMPLED = (
    "cityHash64(source_uri, chunk_idx, doc_version, {seed:UInt64}) % {of:UInt64} < {take:UInt64}"
)
# The stored chunk rows of a namespace that hold a vector and carry no erasure stamp,
# the rows of retired ingestions among them, as the copy holds them: what decides
# whether it is clustered.
CHUNK_ROWS: Final = (
    f"SELECT count() AS n FROM loom.chunks WHERE {_NS} AND embedding_dim > 0 "
    "AND doc_superseded_at IS NULL"
)
# Up to `per` live copy rows of each cluster of a generation's id range: a retrain that
# keeps the ids takes each one's mean, so every cluster that holds a row is sampled. A
# cluster's rows are picked by their key's hash, about `take` of the rows it holds
# (`held`, counted on the narrow `cid` first), so only the picked rows' vectors are cast,
# and a granule with no picked row is not read for its vectors: the larger the clusters,
# the smaller the share of the copy a retrain reads.
SAMPLE_CLUSTERS: Final = (
    f"WITH (SELECT (groupArray(cid), groupArray(n)) FROM ({CLUSTER_SIZES})) AS held "
    f"SELECT cid, CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
    f"WHERE {_NS} AND cid BETWEEN {{lo:UInt32}} AND {{hi:UInt32}} "
    "AND cityHash64(source_uri, chunk_idx, doc_version, {seed:UInt64}) "
    "% greatest(transform(cid, held.1, held.2, toUInt64(0)), {take:UInt64}) < {take:UInt64} "
    f"AND length(embedding) = {{dim:UInt32}} AND {_LIVE_COPY} LIMIT {{per:UInt32}} BY cid"
)
# The training sample, read as RowBinary rows of a cluster id and a vector of `dim`
# values (`_SAMPLE_ROW`), so a row of another width is left out.
SAMPLE_COPY: Final = (
    f"SELECT cid, CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
    f"WHERE {_NS} AND length(embedding) = {{dim:UInt32}} AND {_LIVE_COPY} AND {_SAMPLED} "
    "LIMIT {n:UInt32}"
)
_SAMPLE_ROW: Final = (("cid", "<u4"), ("v", ch_stream.VECTOR))
# The stored vectors a recall check searches for, by the same hash, and the same rows
# again by key for a check a pass's budget cut. The sample keeps the picked rows of the
# smallest hashes, so its limit leaves out rows anywhere in the namespace, not the rows
# read last.
_RECALLED = (
    "SELECT source_uri, chunk_idx, doc_version, CAST(embedding AS Array(Float32)) AS v "
    f"FROM {COPY_TABLE} WHERE {_SCOPE} AND hidden = 0 AND {_LIVE_COPY} "
)
RECALL_SAMPLE: Final = (
    f"{_RECALLED}AND {_SAMPLED} "
    "ORDER BY cityHash64(source_uri, chunk_idx, doc_version, {seed:UInt64}) LIMIT {n:UInt32}"
)
RECALL_VECTORS: Final = (
    f"{_RECALLED}AND source_uri IN {{uris:Array(String)}} "
    "AND (source_uri, chunk_idx, doc_version) IN {keys:Array(Tuple(String, UInt32, UInt64))} "
    "LIMIT 1 BY source_uri, chunk_idx, doc_version"
)
# A recall check's reference: the exact neighbours of a stored vector at full
# precision, the vector's own row left out.
EXACT_COPY_NEIGHBOURS: Final = (
    "SELECT source_uri, chunk_idx, doc_version, "
    f"cosineDistance(embedding, {{q:Array(Float32)}}) AS distance FROM {COPY_TABLE} "
    f"WHERE {_SCOPE} AND hidden = 0 AND {_LIVE_COPY} "
    "AND (source_uri, chunk_idx, doc_version) != ({of_uri:String}, {of_idx:UInt32}, {of_v:UInt64}) "
    "ORDER BY distance ASC LIMIT {k:UInt32}"
)

Key = tuple[str, int, int]


def _ns(org: str, namespace: str, model: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "model": model}


def copy_key(row: Mapping[str, Any]) -> tuple[int, int, str, int, int]:
    """A copy row's key under its cluster: (set, cluster, address, chunk, version)."""
    return (
        int(row["set_id"]),
        int(row["cid"]),
        str(row["source_uri"]),
        int(row["chunk_idx"]),
        int(row["doc_version"]),
    )


def moved_key(row: Mapping[str, Any]) -> tuple[int, str, int, int]:
    """A copy row's key in either cluster of a split: (set, address, chunk, version)."""
    return (
        int(row["set_id"]),
        str(row["source_uri"]),
        int(row["chunk_idx"]),
        int(row["doc_version"]),
    )


async def rewrite_rows(
    org: str,
    namespace: str,
    *,
    model: str,
    ids: tuple[int, int],
    after: tuple[int, int, str, int, int],
    rows: int,
    within_set: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The next `rows` copy rows after the key `after` (set, cluster, address, chunk,
    version) whose cluster is outside the id range `ids` (first, last); with
    `within_set`, of the cursor's set alone."""
    s, c, u, i, v = after
    with statement_timeout(FILL_SECONDS):
        return await (ch or _default_client()).query_all(
            SET_REWRITE_ROWS if within_set else REWRITE_ROWS,
            params={
                **_ns(org, namespace, model),
                "lo": ids[0],
                "hi": ids[1],
                "s": s,
                "c": c,
                "u": u,
                "i": i,
                "v": v,
                "n": rows,
            },
            settings=REWRITE_SETTINGS,
        )


RewriteKey = tuple[int, int, str, int, int]


def rewrite_groups(keys: Sequence[RewriteKey]) -> list[list[RewriteKey]]:
    """`keys` in order, cut into the groups one delete of rewritten rows names each
    (REWRITE_DELETE_BYTES of them as bound): every group but the last is full."""
    return list(ch_params.chunks(keys, limit=REWRITE_DELETE_BYTES))


def rewrite_tag(org: str, namespace: str) -> str:
    """The tag the deletes of the namespace's rewritten rows carry."""
    key = json.dumps([org, namespace])
    return "ivf_rewrite:" + hashlib.sha256(key.encode()).hexdigest()[:32]


async def delete_rewritten(
    org: str,
    namespace: str,
    *,
    model: str,
    keys: Sequence[RewriteKey],
    wait: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """Delete the copy rows at these keys (set, cluster, address, chunk, version): those
    a rewrite inserted again, by their former cluster, or the copies of rows a delete
    outside the clusters lease took. One statement for each group of `rewrite_groups`,
    its parameters sent as form fields; with `wait`, each returns once every replica
    applied it, else ClickHouse applies it after it answers."""
    client = ch or _default_client()
    tag = rewrite_tag(org, namespace)
    applied = {"lightweight_deletes_sync": 2 if wait else 0}
    for some in rewrite_groups(keys):
        term, params = ch_params.one_of(_REWRITTEN_KEY, some, "keys", of=_REWRITTEN_TYPE)
        await client.execute(
            DELETE_REWRITTEN.replace("<keys>", term),
            params={**_ns(org, namespace, model), "tag": tag, **params},
            settings=applied,
            form_params=True,
        )


async def rewritten_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    ids: tuple[int, int],
    keys: Sequence[RewriteKey],
    ch: _CHClient | None = None,
) -> set[RewriteKey]:
    """Those of a rewrite batch's `keys` (set, former cluster, address, chunk, version)
    whose row the id range `ids` (first, last) already holds (`REWRITTEN_KEYS`). Read
    with sequential consistency: the turn that inserted them may have written to
    another replica."""
    if not keys:
        return set()
    lookup = list(dict.fromkeys((s, u, i, v) for s, _c, u, i, v in keys))
    uri_term, uri_params = ch_params.one_of(
        "source_uri", list(dict.fromkeys(k[1] for k in lookup)), "uris"
    )
    key_term, key_params = ch_params.one_of(
        "(set_id, source_uri, chunk_idx, doc_version)",
        lookup,
        "keys",
        of="Tuple(UInt64, String, UInt32, UInt64)",
    )
    with own_write_reads(), statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            REWRITTEN_KEYS.replace("<uris>", uri_term).replace("<keys>", key_term),
            params={**_ns(org, namespace, model), "lo": ids[0], "hi": ids[1]}
            | uri_params
            | key_params,
            settings={"max_execution_time": FILL_SECONDS},
        )
    found = {
        (int(r["set_id"]), str(r["source_uri"]), int(r["chunk_idx"]), int(r["doc_version"]))
        for r in rows
    }
    return {k for k in keys if (k[0], k[2], k[3], k[4]) in found}


async def rewrites_unapplied(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """The deletes of the namespace's rewritten rows (`delete_rewritten`) ClickHouse
    has not applied yet."""
    db, table = split_table(COPY_TABLE)
    row = await (ch or _default_client()).query_one(
        REWRITES_UNAPPLIED, {"db": db, "t": table, "tag": rewrite_tag(org, namespace)}
    )
    return int((row or {}).get("n") or 0)


async def held_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    keys: Sequence[RewriteKey],
    ch: _CHClient | None = None,
) -> set[RewriteKey]:
    """Which of these keys (set, cluster, address, chunk, version) the copy holds now: a
    decision read, since the copies of those it misses are deleted."""
    client = ch or _default_client()
    held: set[RewriteKey] = set()
    with own_write_reads(), decision_reads():
        for some in ch_params.chunks(keys):
            found = await client.query_all(
                HELD_KEYS, params={**_ns(org, namespace, model), "keys": some}
            )
            held |= {copy_key(r) for r in found}
    return held


async def chunk_rows(org: str, namespace: str, *, model: str, ch: _CHClient | None = None) -> int:
    """The namespace's stored chunk rows of `model` that hold a vector (`CHUNK_ROWS`)."""
    with statement_timeout(FILL_SECONDS):
        row = await (ch or _default_client()).query_one(CHUNK_ROWS, _ns(org, namespace, model))
    return int((row or {}).get("n") or 0)


async def copy_namespaces(*, model: str, ch: _CHClient | None = None) -> dict[tuple[str, str], int]:
    """The chunk rows of `model` whose write carried a vector and that no erasure
    stamped, a retired version's too, of every (org, namespace) that holds one, a derived
    shadow's too (`vi.COPY_NAMESPACES`). A read of the whole deployment, given as long as a
    fill statement."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            COPY_NAMESPACES,
            params={"model": model},
            settings={"max_execution_time": FILL_SECONDS},
        )
    return {(str(r["org"]), str(r["namespace"])): int(r["n"]) for r in rows}


async def sample_clusters(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    ids: tuple[int, int],
    per: int,
    seed: int,
    ch: CHClient | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Up to `per` live copy vectors of `dim` values of each cluster id from `ids[0]`
    to `ids[1]`, as float16 rows, and each one's cluster id: about twice `per` of each
    cluster's rows picked by their key's hash under `seed`, so `per` are left after the
    stale versions among them."""
    return await _sampled(
        SAMPLE_CLUSTERS,
        {
            **_ns(org, namespace, model),
            "lo": ids[0],
            "hi": ids[1],
            "per": per,
            "take": 2 * per,
            "seed": seed,
        },
        rows=per * (ids[1] - ids[0] + 1),
        dim=dim,
        ch=ch,
    )


async def cluster_sizes(
    org: str, namespace: str, *, model: str, ch: _CHClient | None = None
) -> dict[int, int]:
    """The copy rows of each cluster id, the fresh tier (0) among them."""
    rows = await (ch or _default_client()).query_all(
        CLUSTER_SIZES, params=_ns(org, namespace, model)
    )
    return {int(r["cid"]): int(r["n"]) for r in rows}


async def sample_vectors(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    rows: int,
    of: int,
    seed: int,
    ch: CHClient | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Up to `rows` of the namespace's `of` copy vectors of `dim` values, picked by their
    key's hash under `seed`, as float16 rows, and each one's stored cluster id."""
    params = {"seed": seed, "of": max(of, rows, 1), "take": rows, "n": rows}
    return await _sampled(
        SAMPLE_COPY,
        {**_ns(org, namespace, model), **params},
        rows=rows,
        dim=dim,
        ch=ch,
    )


async def _sampled(
    sql: str, params: dict[str, Any], *, rows: int, dim: int, ch: CHClient | None
) -> tuple[np.ndarray, np.ndarray]:
    """At most `rows` rows of `sql` (`cid`, `v`), read off its RowBinary response
    straight into float16 rows and their cluster ids: the process holds the sample and
    one chunk of the response, never a vector as Python floats."""
    vectors = np.empty((rows, dim), dtype=np.float16)
    cids = np.empty(rows, dtype=np.uint32)
    n = 0
    layout = ch_stream.vector_layout(_SAMPLE_ROW, dim)
    with statement_timeout(FILL_SECONDS):
        async for got in ch_stream.fixed_rows(
            ch or get_client(),
            sql,
            {**params, "dim": dim},
            layout,
            settings={"max_execution_time": FILL_SECONDS},
        ):
            take = min(len(got), rows - n)
            vectors[n : n + take] = got["v"][:take]
            cids[n : n + take] = got["cid"][:take]
            n += take
    return vectors[:n], cids[:n]


def _key(row: dict[str, Any]) -> Key:
    return str(row["source_uri"]), int(row["chunk_idx"]), int(row["doc_version"])


async def recall_sample(
    org: str,
    namespace: str,
    *,
    model: str,
    vectors: int,
    of: int,
    seed: int,
    ch: _CHClient | None = None,
) -> list[tuple[Key, list[float]]]:
    """Up to `vectors` stored vectors of the namespace's `of` rows a recall check
    searches for, picked by their key's hash under `seed`, each with its key. Twice as
    many are picked as kept, so the hidden rows and stale versions among them leave
    enough, and those of the smallest hashes are kept."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            RECALL_SAMPLE,
            params={
                **_ns(org, namespace, model),
                "seed": seed,
                "of": max(of, 1),
                "take": 2 * vectors,
                "n": vectors,
            },
            settings={"max_execution_time": FILL_SECONDS},
        )
    return [(_key(r), r["v"]) for r in rows]


async def recall_vectors(
    org: str, namespace: str, *, model: str, keys: Sequence[Key], ch: _CHClient | None = None
) -> dict[Key, list[float]]:
    """The stored vectors of `keys` a recall check sampled, those still live and shown."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            RECALL_VECTORS,
            params={
                **_ns(org, namespace, model),
                "uris": sorted({k[0] for k in keys}),
                "keys": [tuple(k) for k in keys],
            },
            settings={"max_execution_time": FILL_SECONDS},
        )
    return {_key(r): r["v"] for r in rows}


async def exact_copy_neighbours(
    org: str,
    namespace: str,
    *,
    model: str,
    of: Key,
    vector: Sequence[float],
    count: int,
    ch: _CHClient | None = None,
) -> dict[Key, float]:
    """The `count` exact neighbours of the stored vector `of`, at full precision, its
    own row left out, by key with their distance."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            EXACT_COPY_NEIGHBOURS,
            params={
                **_ns(org, namespace, model),
                "q": list(vector),
                "of_uri": of[0],
                "of_idx": of[1],
                "of_v": of[2],
                "k": count,
            },
            settings={"max_execution_time": FILL_SECONDS},
        )
    return {_key(r): float(r["distance"]) for r in rows}


async def candidates(
    org: str,
    namespaces: Sequence[str],
    *,
    model: str,
    vector: Sequence[float],
    count: int,
    seconds: int,
    cids: Sequence[int] | None = None,
    multiplier: float | None = None,
    shared_only: bool = False,
    exact: bool = False,
    ch: _Reads | None = None,
) -> list[dict[str, Any]]:
    """The `count` live, shown copy rows of `namespaces` nearest `vector` that the
    request may read: of the clusters `cids`, or of the whole copy for None; for
    `shared_only` those written for no one user. Codes first, with a shortlist of
    `count` x `multiplier` (the deployment's for None), or at full precision for
    `exact`. The label condition of the current request over the namespaces keeps a row
    the reader may not see out of the shortlist; the keyed read of the hits is the
    authority. It names no shadow: the search reads a shadow's rows by its own method,
    beside (`search._shadow_scan`). Each row holds the namespace, key and distance.
    The read has `seconds`, in ClickHouse and in this process."""
    params: dict[str, Any] = {
        "org": org,
        "model": model,
        "nss": list(namespaces),
        "q": list(vector),
        "c": count,
    }
    scope = label_scope.without_shadows(await label_scope.scope(org, namespaces))
    if cids is not None:
        params["cids"] = [int(c) for c in cids]
    settings = vector_search_settings(
        limit=count,
        fetch_multiplier=multiplier,
        quantized=False if exact else None,
        table=COPY_TABLE,
    )
    sql = candidates_sql(
        label_scope.namespaces_sql(scope, params),
        settings,
        clustered=cids is not None,
        shared_only=shared_only,
    )
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(sql, params=params)


def candidates_sql(
    namespaces: str, settings: str, *, clustered: bool = False, shared_only: bool = False
) -> str:
    """The statement `candidates` sends to the copy: the `{c}` live, shown rows nearest
    `{q}` of the namespaces the condition `namespaces` keeps (`{nss}` names them for the
    liveness read) and of `{model}`, of the clusters `{cids}` where `clustered`, written
    for no one user where `shared_only`, under the `SETTINGS` clause `settings`
    (`vector_search_settings`). Pure."""
    where = [
        "org = {org:String}",
        namespaces,
        "embedding_model = {model:String}",
        "set_id = 0",
        "hidden = 0",
        live_copy_sql(namespaces="nss", model="model"),
    ]
    if clustered:
        where.append("cid IN {cids:Array(UInt32)}")
    if shared_only:
        where.append("user_id = '-'")
    return (
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        f"cosineDistance(embedding, {{q:Array(Float32)}}) AS distance FROM {COPY_TABLE} "
        f"WHERE {' AND '.join(where)} ORDER BY distance ASC LIMIT {{c:UInt32}} {settings}"
    )


def _key_ranges(pairs: Sequence[tuple[str, int]], param: str) -> tuple[str, dict[str, Any]]:
    """The term that keeps a read of the copy to the (namespace, set id) key ranges
    `pairs`, typed tuple parameters, which ClickHouse keeps a key condition, and its
    parameters: one named `param` while the pairs fit a form field, else one a field's
    worth each (`ch_params.one_of`), so many readable namespaces near `MAX_SET_RANGES`
    sets each never pass ClickHouse's field limit."""
    return ch_params.one_of(
        "(namespace, set_id)",
        [(ns, int(s)) for ns, s in pairs],
        param,
        of="Tuple(String, UInt64)",
    )


# A mirror search's read of the copies of the sources it reads, by the source id each
# mirrored address ends with (`sources.mirror_uri`), beside the reader's access sets as
# key ranges (`access_sets.reader_sets`).
_OF_SOURCES = "splitByChar('#', source_uri)[-1] IN {source_ids:Array(String)}"


async def set_candidates(
    where: list[str],
    params: dict[str, Any],
    *,
    ranges: Sequence[tuple[str, int]],
    source_ids: Sequence[str],
    count: int,
    ch: _Reads | None = None,
) -> list[dict[str, Any]]:
    """The `count` copy rows of a mirror search's scope `where` nearest the query, of the
    access set key `ranges` and of the sources `source_ids`, codes first, each with its
    key and distance. `where` is the search's scope over the copy rows
    (`search._common_where`), the label condition among its terms, and `params` binds it
    and the query's vector `q`. The ranges only prune: the per-row check decides."""
    in_ranges, ranges_params = _key_ranges(ranges, "set_ranges")
    terms = [*where, in_ranges, _OF_SOURCES]
    sql = (
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        f"cosineDistance(embedding, {{q:Array(Float32)}}) AS distance FROM {COPY_TABLE} "
        f"WHERE {' AND '.join(terms)} ORDER BY distance ASC LIMIT {{n:UInt32}} "
        f"{vector_search_settings(limit=count, table=COPY_TABLE)}"
    )
    bound = {**params, **ranges_params, "source_ids": sorted(set(source_ids)), "n": count}
    return await (ch or _default_client()).query_all(sql, params=bound)


# --- A shadow search's key ranges, and a derived shadow's fill and re-stamp ---

# The shadows a shadow search reads whole, beside the (shadow, set id) key ranges of the
# others (`access_sets.shadow_ranges`).
_WHOLE_SHADOWS = "namespace IN {whole_shadows:Array(String)}"


def shadow_ranges_sql(
    pairs: Sequence[tuple[str, int]],
    whole: Sequence[str],
    params: dict[str, Any],
    *,
    clusters: Sequence[tuple[str, int, int]] = (),
) -> str:
    """The term of a read of the copy's shadow rows that keeps it to the key ranges
    `pairs`, the (shadow, set id, cluster) ranges `clusters` of the clustered label sets
    a query routes to (`shadow_clusters.ranges`) and the shadows `whole` read whole,
    bound in `params`; '' for none. The read's label condition is a term of its own: the
    ranges only prune."""
    terms = []
    if pairs:
        in_ranges, bound = _key_ranges(pairs, "shadow_ranges")
        params.update(bound)
        terms.append(in_ranges)
    if clusters:
        in_clusters, bound = ch_params.one_of(
            "(namespace, set_id, cid)",
            [(ns, int(s), int(c)) for ns, s, c in clusters],
            "shadow_clusters",
            of="Tuple(String, UInt64, UInt32)",
        )
        params.update(bound)
        terms.append(in_clusters)
    if whole:
        params["whole_shadows"] = list(whole)
        terms.append(_WHOLE_SHADOWS)
    return f"({' OR '.join(terms)})" if terms else ""


# --- A derived shadow's clusters, trained within its label sets ---

# The copy rows of each label set and cluster of a shadow: what plans its clusters, and
# the fresh tier and the clusters' rows a read clamps its probes by.
SET_SIZES: Final = (
    f"SELECT set_id, cid, count() AS n FROM {COPY_TABLE} WHERE {_NS} GROUP BY set_id, cid"
)
# A training sample of one label set's vectors, as `SAMPLE_COPY` picks a namespace's.
SAMPLE_SET: Final = (
    f"SELECT cid, CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
    f"WHERE {_NS} AND set_id = {{set:UInt64}} AND length(embedding) = {{dim:UInt32}} "
    f"AND {_LIVE_COPY} AND {_SAMPLED} LIMIT {{n:UInt32}}"
)
# The stored vectors of one label set a recall check searches for, the picked rows of
# the smallest hashes, as `RECALL_SAMPLE` picks a namespace's.
SET_RECALL_SAMPLE: Final = (
    "SELECT source_uri, chunk_idx, doc_version, CAST(embedding AS Array(Float32)) AS v "
    f"FROM {COPY_TABLE} WHERE {_NS} AND set_id = {{set:UInt64}} AND hidden = 0 "
    f"AND {_LIVE_COPY} AND {_SAMPLED} "
    "ORDER BY cityHash64(source_uri, chunk_idx, doc_version, {seed:UInt64}) LIMIT {n:UInt32}"
)
# A shadow's sampled vectors again by key (set, address, chunk, version), for a recall
# check a pass's budget cut, as `RECALL_VECTORS` reads a namespace's.
SET_RECALL_VECTORS: Final = (
    "SELECT set_id, source_uri, chunk_idx, doc_version, CAST(embedding AS Array(Float32)) AS v "
    f"FROM {COPY_TABLE} WHERE {_NS} AND hidden = 0 AND {_LIVE_COPY} "
    "AND source_uri IN {uris:Array(String)} AND (set_id, source_uri, chunk_idx, doc_version) "
    "IN {keys:Array(Tuple(UInt64, String, UInt32, UInt64))} "
    "LIMIT 1 BY set_id, source_uri, chunk_idx, doc_version"
)
# The models of a shadow's copy rows that a cluster id holds: those whose rows the retire
# of its clusters moves back into the fresh tier, of every model, as a delete outside
# the clusters lease looks for a clustered row of any (`vector_recentre.CLUSTERS_HELD`).
CLUSTERED_MODELS: Final = (
    f"SELECT DISTINCT embedding_model FROM {COPY_TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String} AND cid != 0"
)
_SHADOW_NEAREST = (
    "SELECT source_uri, chunk_idx, doc_version, "
    f"cosineDistance(embedding, {{q:Array(Float32)}}) AS distance FROM {COPY_TABLE} "
    f"WHERE {_NS} AND hidden = 0 AND {_LIVE_COPY} AND <ranges> "
    "ORDER BY distance ASC LIMIT {k:UInt32}"
)


async def set_sizes(
    org: str, shadow: str, *, model: str, ch: _CHClient | None = None
) -> dict[int, dict[int, int]]:
    """The shadow's copy rows of `model` by label set, then by cluster, the fresh tier
    (0) among them."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            SET_SIZES,
            params=_ns(org, shadow, model),
            settings={"max_execution_time": FILL_SECONDS},
        )
    out: dict[int, dict[int, int]] = {}
    for r in rows:
        out.setdefault(int(r["set_id"]), {})[int(r["cid"])] = int(r["n"])
    return out


async def set_rows(
    org: str, shadow: str, *, model: str, ch: _CHClient | None = None
) -> dict[int, int]:
    """The shadow's copy rows of `model` by label set, set 0 among them, of every cluster
    (`set_sizes`)."""
    return rows_by_set(await set_sizes(org, shadow, model=model, ch=ch))


async def clustered_models(org: str, shadow: str, *, ch: _CHClient | None = None) -> list[str]:
    """The models of the shadow's copy rows a cluster id holds (`CLUSTERED_MODELS`), read
    with sequential consistency: a rewrite may have inserted them on another replica."""
    with own_write_reads(), statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            CLUSTERED_MODELS,
            params={"org": org, "ns": shadow},
            settings={"max_execution_time": FILL_SECONDS},
        )
    return sorted(str(r["embedding_model"]) for r in rows)


async def sample_set(
    org: str,
    shadow: str,
    *,
    model: str,
    dim: int,
    set_id: int,
    rows: int,
    of: int,
    seed: int,
    ch: CHClient | None = None,
) -> np.ndarray:
    """Up to `rows` of the `of` copy vectors of `dim` values of one label set of the
    shadow, picked by their key's hash under `seed`, as float16 rows."""
    params = {"set": set_id, "seed": seed, "of": max(of, rows, 1), "take": rows, "n": rows}
    vectors, _cids = await _sampled(
        SAMPLE_SET, {**_ns(org, shadow, model), **params}, rows=rows, dim=dim, ch=ch
    )
    return vectors


async def set_recall_sample(
    org: str,
    shadow: str,
    *,
    model: str,
    set_id: int,
    vectors: int,
    of: int,
    seed: int,
    ch: _CHClient | None = None,
) -> list[tuple[Key, list[float]]]:
    """Up to `vectors` stored vectors of the `of` rows of one label set of the shadow a
    recall check searches for, each with its key: twice as many picked as kept, as
    `recall_sample` picks."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            SET_RECALL_SAMPLE,
            params={
                **_ns(org, shadow, model),
                "set": set_id,
                "seed": seed,
                "of": max(of, 1),
                "take": 2 * vectors,
                "n": vectors,
            },
            settings={"max_execution_time": FILL_SECONDS},
        )
    return [(_key(r), r["v"]) for r in rows]


# A shadow's sampled row: its label set and its key.
SetKey = tuple[int, str, int, int]


async def set_recall_vectors(
    org: str, shadow: str, *, model: str, keys: Sequence[SetKey], ch: _CHClient | None = None
) -> dict[SetKey, list[float]]:
    """The stored vectors of the shadow's `keys` a recall check sampled, those still live
    and shown in their set."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            SET_RECALL_VECTORS,
            params={
                **_ns(org, shadow, model),
                "uris": sorted({k[1] for k in keys}),
                "keys": [tuple(k) for k in keys],
            },
            settings={"max_execution_time": FILL_SECONDS},
        )
    return {(int(r["set_id"]), *_key(r)): r["v"] for r in rows}


async def shadow_nearest(
    org: str,
    shadow: str,
    *,
    model: str,
    vector: Sequence[float],
    count: int,
    pairs: Sequence[tuple[str, int]],
    clusters: Sequence[tuple[str, int, int]] = (),
    exact: bool = False,
    ch: _CHClient | None = None,
) -> dict[Key, float]:
    """The `count` live, shown copy rows of the shadow nearest `vector` within the key
    ranges `pairs` and `clusters` (`shadow_ranges_sql`), by key with their distance: at
    full precision for `exact`, the exact scan a recall check measures against, else
    codes first as a search ranks the copy."""
    params: dict[str, Any] = {**_ns(org, shadow, model), "q": list(vector), "k": count}
    term = shadow_ranges_sql(pairs, (), params, clusters=clusters)
    settings = vector_search_settings(
        limit=count, quantized=False if exact else None, table=COPY_TABLE
    )
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            f"{_SHADOW_NEAREST.replace('<ranges>', term)} {settings}", params=params
        )
    return {_key(r): float(r["distance"]) for r in rows}


# The copy rows one range of a shadow's walk lacks (`copy_fill`), copied as a chunk write
# takes them (`vector_copy.copy_rows`): stamped with the chunk's label set, in the fresh
# tier, with the chunk's retention stamps.
_FILLED = {"set_id": copy_fill.FILL_SET_ID, "cid": "0", "band": "0"}
FILL_SHADOW: Final = (
    f"{_INSERT}SELECT {', '.join(_FILLED.get(c, c) for c in (*COPY_COLUMNS, *STAMP_COLUMNS))} "
    f"{copy_fill.FILL_FROM}"
)
# The keys of the fillable chunk rows of one range of the walk, read before its fill
# statement and again once it committed. A delete of chunk rows (`chunks.delete_versions`,
# `retired_purge.delete_copies`) masks them on every replica before it deletes their copy
# rows, so a key gone between the two reads is one whose copy row the statement may have
# written after that delete. A chunk written after the first read is not one the statement
# copies: its writer committed its copy row before it (`chunk_writes`).
RANGE_KEYS: Final = (
    f"SELECT source_uri, chunk_idx, doc_version FROM loom.chunks WHERE {copy_fill.FILL_NS} "
    f"AND {copy_fill.FILL_RANGE} AND {copy_fill.FILLABLE}"
)
# The chunk rows still stored at the keys of a re-stamp batch, read once its insert
# committed, for the same reason, but those an erasure stamped (`doc_superseded_at`),
# which the fill's `copy_fill.FILLABLE` leaves out too. The insert reads copy rows, not
# chunks: one sent after an erasure's wait for the fill can commit a stamped chunk's copy
# row after the erasure deleted that chunk's copy rows.
CHUNKS_AT: Final = (
    f"SELECT source_uri, chunk_idx, doc_version FROM loom.chunks WHERE {copy_fill.FILL_NS} "
    "AND (source_uri, chunk_idx, doc_version) IN {at:Array(Tuple(String, UInt32, UInt64))} "
    "AND doc_superseded_at IS NULL"
)
# The copy rows of every set at the keys of chunks gone while a fill or re-stamp statement
# ran, by literal key: no chunk row is left that they copy.
DELETE_GONE: Final = (
    f"DELETE FROM {COPY_TABLE} WHERE {_NS} AND (source_uri, chunk_idx, doc_version) IN "
    "{gone:Array(Tuple(String, UInt32, UInt64))}"
)
# The keys of a shadow's copy rows that no writer stamped (set 0) and that carry a label
# set, each with that set, a batch at a time in key order: what the re-stamp copies into
# it.
UNSTAMPED_KEYS: Final = (
    f"SELECT label_set_id, cid, source_uri, chunk_idx, doc_version FROM {COPY_TABLE} "
    f"WHERE {_NS} AND set_id = 0 AND label_set_id != 0 "
    "ORDER BY cid, source_uri, chunk_idx, doc_version LIMIT {n:UInt32}"
)
_UNSTAMPED_AT = (
    f"{_NS} AND set_id = 0 AND (cid, source_uri, chunk_idx, doc_version) IN "
    "{keys:Array(Tuple(UInt32, String, UInt32, UInt64))}"
)
# The rows at those keys inserted again in their label set, every other column as stored,
# but those a turn that stopped before its delete already inserted: read at the same keys
# in that set (`{stamped}`, each key after its set), key ranges of the copy.
RESTAMP_ROWS: Final = (
    f"{_INSERT}SELECT "
    f"{', '.join('label_set_id' if c == 'set_id' else c for c in (*COPY_COLUMNS, *STAMP_COLUMNS))} "
    f"FROM {COPY_TABLE} WHERE {_UNSTAMPED_AT} "
    "AND (label_set_id, cid, source_uri, chunk_idx, doc_version) NOT IN (SELECT set_id, cid, "
    f"source_uri, chunk_idx, doc_version FROM {COPY_TABLE} WHERE {_NS} "
    "AND (set_id, cid, source_uri, chunk_idx, doc_version) IN "
    "{stamped:Array(Tuple(UInt64, UInt32, String, UInt32, UInt64))})"
)
# The set-0 rows the re-stamp inserted again, by literal key: a set-0 row a writer adds
# after the batch's read stays, and every read takes set 0 in its ranges.
DELETE_RESTAMPED: Final = f"DELETE FROM {COPY_TABLE} WHERE {_UNSTAMPED_AT}"
# The keys one re-stamp batch reads, and so inserts again and deletes.
# not a setting: it bounds a statement's parameter and the rows it copies
RESTAMP_BATCH: Final = 10_000
# A delete applied on every replica before the next read.
_SYNC_DELETE: Final = {"lightweight_deletes_sync": 2}

Walk = tuple[str, int]


def _keys(rows: Iterable[dict[str, Any]]) -> set[Key]:
    return {_key(r) for r in rows}


async def copy_width(*, ch: _CHClient | None = None) -> int:
    """The width the copy's vector column is coded at; 0 for a plain one."""
    db, _ = split_table(COPY_TABLE)
    row = await (ch or _default_client()).query_one(copy_fill.COPY_CODEC, {"db": db})
    return codec_width(str((row or {}).get("compression_codec") or "")) or 0


async def shadow_fill_upto(
    org: str, shadow: str, *, model: str, width: int, after: Walk, ch: _CHClient | None = None
) -> tuple[int, Walk] | None:
    """The fillable chunk rows of the derived shadow's next fill statement past the walk's
    `after` (`copy_fill.FILL_UPTO`), at most `FILL_ROWS`, and the address and chunk of
    the last; None past the walk's end."""
    params = {**_ns(org, shadow, model), "width": width, "after": after[0], "after_idx": after[1]}
    with own_write_reads(), decision_reads(), statement_timeout(FILL_SECONDS):
        row = await (ch or _default_client()).query_one(
            copy_fill.FILL_UPTO, {**params, "n": copy_fill.FILL_ROWS}
        )
    if row is None or not int(row["n"]):
        return None
    return int(row["n"]), (str(row["upto"]), int(row["upto_idx"]))


async def fill_shadow(
    org: str,
    shadow: str,
    *,
    model: str,
    width: int,
    after: Walk,
    upto: Walk,
    started: Callable[[], Awaitable[None]],
    ch: _CHClient | None = None,
) -> int:
    """Copy the copy rows the derived shadow's chunks of `model` in the walk's range
    (`after`, `upto`] lack (`FILL_SHADOW`), each read with the decision settings and every
    replica's parts: a chunk a read missed would stay out of every search of the shadow's
    copy. `started` records the statement's start first, which an erasure waits out, and
    the statement stops inside the fill limit. The copy rows of a chunk deleted while it
    ran are deleted after it (`RANGE_KEYS`). The rows copied."""
    client = ch or _default_client()
    params = {
        **_ns(org, shadow, model),
        "width": width,
        "after": after[0],
        "after_idx": after[1],
        "upto": upto[0],
        "upto_idx": upto[1],
    }
    with own_write_reads(), decision_reads(), statement_timeout(FILL_SECONDS):
        before = _keys(await client.query_all(RANGE_KEYS, params))
        await started()
        copied = await client.execute(
            FILL_SHADOW, params=params, settings=committed_insert_settings(), dedup=False
        )
        gone = before - _keys(await client.query_all(RANGE_KEYS, params))
        await _delete_gone(client, org, shadow, model, gone)
    return copied


async def restamp_shadow(
    org: str,
    shadow: str,
    *,
    model: str,
    started: Callable[[], Awaitable[None]],
    ch: _CHClient | None = None,
) -> int:
    """Move one batch of the derived shadow's copy rows of `model` that no writer stamped,
    `RESTAMP_BATCH` keys, into their label set: inserted again in it (`RESTAMP_ROWS`,
    whose start `started` records first, as `fill_shadow`'s), the copy rows of a chunk
    deleted or erased meanwhile deleted (`CHUNKS_AT`), then the set-0 rows at those keys
    deleted, each delete applied on every replica before the next read. The keys the batch
    read: fewer than `RESTAMP_BATCH` once none is left."""
    client = ch or _default_client()
    scope = _ns(org, shadow, model)
    with own_write_reads(), decision_reads(), statement_timeout(FILL_SECONDS):
        found = await client.query_all(UNSTAMPED_KEYS, {**scope, "n": RESTAMP_BATCH})
        stamped = [
            (
                int(r["label_set_id"]),
                int(r["cid"]),
                str(r["source_uri"]),
                int(r["chunk_idx"]),
                int(r["doc_version"]),
            )
            for r in found
        ]
        for some in ch_params.chunks_multi(
            stamped,
            widths=lambda k: (ch_params.rendered_width(k[1:]), ch_params.rendered_width(k)),
        ):
            bound = {**scope, "keys": [k[1:] for k in some], "stamped": some}
            await started()
            await client.execute(
                RESTAMP_ROWS, params=bound, settings=committed_insert_settings(), dedup=False
            )
            at = [k[2:] for k in some]
            gone = set(at) - _keys(await client.query_all(CHUNKS_AT, {**scope, "at": at}))
            await _delete_gone(client, org, shadow, model, gone)
            await client.execute(
                DELETE_RESTAMPED, params={**scope, "keys": bound["keys"]}, settings=_SYNC_DELETE
            )
    return len(stamped)


async def _delete_gone(
    client: _CHClient, org: str, shadow: str, model: str, gone: Collection[Key]
) -> None:
    """Delete the copy rows of the shadow's chunks at `gone`, chunks a delete took while a
    fill or re-stamp statement ran; no statement for none."""
    for some in ch_params.chunks(sorted(gone)):
        await client.execute(
            DELETE_GONE, params={**_ns(org, shadow, model), "gone": some}, settings=_SYNC_DELETE
        )


# --- The upkeep of a clustered copy: an erasure's re-centre and a split ---

# Every statement here runs under the namespace's clusters lease, whose claim bounds
# each one (`leases.statement_bound`).

# The rows an erasure deletes, a condition its caller passes with its parameters: a
# user's rows, or a namespace's, under the legal-hold filter of the step.
_ERASED = "<erased>"
# The (namespace, model) pairs of the org whose copy holds an erased row.
ERASED_NAMESPACES: Final = (
    f"SELECT DISTINCT namespace, embedding_model FROM {COPY_TABLE} "
    f"WHERE org = {{org:String}} AND ({_ERASED}) ORDER BY namespace, embedding_model"
)
# The clusters of a namespace that hold an erased row; the fresh tier has no centroid.
TOUCHED: Final = (
    f"SELECT groupUniqArray(cid) AS cids FROM {COPY_TABLE} WHERE {_NS} AND cid != 0 AND ({_ERASED})"
)
# Each cluster's mean of the unit vectors of its live rows that `<kept>` keeps, as
# training takes a centroid's mean (`ivf.train`), with the rows it counted.
_KEPT = "<kept>"
CLUSTER_MEANS: Final = (
    "SELECT cid, count() AS n, avgForEach(arrayMap(x -> x / if(norm > 0, norm, 1), v)) AS mean "
    "FROM (SELECT cid, CAST(embedding AS Array(Float32)) AS v, L2Norm(v) AS norm "
    f"FROM {COPY_TABLE} WHERE {_NS} AND cid IN {{cids:Array(UInt32)}} AND {_LIVE_COPY} "
    f"AND {_KEPT}) GROUP BY cid"
)
# The rows one mean statement reads at most, by each cluster's count (a cluster past it
# is read alone).
# not a setting: the sort key holds `cid` after the set, so a statement reads the
# granules of its clusters alone, seconds of reading even on one thread and well inside
# the clusters lease's statement bound, and enough rows that ClickHouse reads them on
# many threads, where a batch of a few small clusters reads on one
MEAN_ROWS: Final = 1_000_000
# Of a cluster split in two: the rows nearer its second centre than its first.
_NEARER_B = (
    "cosineDistance(embedding, {b:Array(Float32)}) < cosineDistance(embedding, {a:Array(Float32)})"
)
# A cluster's rows a split keeps: those nearer its first centre, and every row of the
# new cluster.
_SPLIT_SIDES = f"(cid = {{to:UInt32}} OR NOT ({_NEARER_B}))"
# Up to `n` vectors of one cluster, a split's 2-means sample.
SPLIT_SAMPLE: Final = (
    f"SELECT CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
    f"WHERE {_NS} AND cid = {{cid:UInt32}} AND {_LIVE_COPY} "
    "ORDER BY sipHash64(source_uri, chunk_idx, doc_version) LIMIT {n:UInt32}"
)
# The rows of cluster `from` nearer the new centre, copied under the new cluster `to`
# inside ClickHouse with every other column as stored (set, label columns, band and
# stamps among them); `part_key` takes its default, so the rows stay in their band.
COPY_SIDE_B: Final = (
    f"{_INSERT}SELECT org, namespace, embedding_model, set_id, {{to:UInt32}}, band, source_uri, "
    "chunk_idx, doc_version, hidden, agent, user_id, session_id, label_set_id, reach_removed, "
    "embed_input_sha256, embedding, created_at, retention_days, org_retention_days, warm_days "
    f"FROM {COPY_TABLE} WHERE {_NS} AND cid = {{from:UInt32}} AND {_NEARER_B}"
)
# The keys a split copied under its new cluster, a page after a cursor in key order.
MOVED_KEYS: Final = (
    f"SELECT set_id, source_uri, chunk_idx, doc_version FROM {COPY_TABLE} "
    f"WHERE {_NS} AND cid = {{to:UInt32}} "
    "AND (set_id, source_uri, chunk_idx, doc_version) > "
    "({s:UInt64}, {u:String}, {i:UInt32}, {v:UInt64}) "
    "ORDER BY set_id, source_uri, chunk_idx, doc_version LIMIT {n:UInt32}"
)
# The keys a split copied under its new cluster `to` that its former cluster no longer
# holds: a delete outside the clusters lease took them while the copy ran. No writer
# assigns a row to `to` before reads switch to it, so every row under it is a copy.
UNHELD_COPIES: Final = (
    f"SELECT set_id, source_uri, chunk_idx, doc_version FROM {COPY_TABLE} "
    f"WHERE {_NS} AND cid = {{to:UInt32}} AND (set_id, source_uri, chunk_idx, doc_version) "
    f"NOT IN (SELECT set_id, source_uri, chunk_idx, doc_version FROM {COPY_TABLE} "
    f"WHERE {_NS} AND cid = {{from:UInt32}})"
)
# The rows of the former cluster at the keys a split copied, by literal key: never by
# the distance, which would also take a row a writer put there after the copy.
DELETE_MOVED: Final = (
    f"DELETE FROM {COPY_TABLE} WHERE {_NS} AND cid = {{from:UInt32}} "
    "AND (set_id, source_uri, chunk_idx, doc_version) IN "
    "{keys:Array(Tuple(UInt64, String, UInt32, UInt64))}"
)
# The rows of a split's new cluster when the split stopped before reads switched to it:
# copies, whose rows are still under the cluster they were copied from.
DELETE_COPIES: Final = (
    f"DELETE FROM {COPY_TABLE} WHERE {_NS} AND cid = {{cid:UInt32}} "
    "SETTINGS lightweight_deletes_sync = 0"
)
Mean = tuple[int, np.ndarray]


async def erased_namespaces(
    org: str, *, where: str, params: dict[str, Any], ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """The (namespace, model) pairs of the org whose copy holds a row of `where`."""
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(
            ERASED_NAMESPACES.replace(_ERASED, where), params={**params, "org": org}
        )
    return [(str(r["namespace"]), str(r["embedding_model"])) for r in rows]


async def touched_clusters(
    org: str,
    namespace: str,
    *,
    model: str,
    where: str,
    params: dict[str, Any],
    ch: _CHClient | None = None,
) -> list[int]:
    """The clusters of the namespace that hold a row of `where`, ascending."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            TOUCHED.replace(_ERASED, where), {**params, **_ns(org, namespace, model)}
        )
    return sorted(int(c) for c in (row or {}).get("cids") or ())


def mean_batches(cids: Sequence[int], rows: Mapping[int, int]) -> list[list[int]]:
    """`cids` in order, cut so the clusters of each batch hold at most `MEAN_ROWS` rows
    by `rows`; a cluster past it is a batch alone."""
    batches: list[list[int]] = []
    held = 0
    for cid in cids:
        n = int(rows.get(cid, 0))
        if not batches or held + n > MEAN_ROWS:
            batches.append([])
            held = 0
        batches[-1].append(int(cid))
        held += n
    return batches


async def _means(
    org: str,
    namespace: str,
    *,
    model: str,
    batches: Iterable[Sequence[int]],
    kept: str,
    params: dict[str, Any],
    ch: _CHClient | None,
) -> dict[int, Mean]:
    """Each cluster's rows `kept` keeps and their mean, a statement a batch of
    clusters; a cluster with no such row is absent."""
    client, sql = ch or _default_client(), CLUSTER_MEANS.replace(_KEPT, kept)
    out: dict[int, Mean] = {}
    with own_write_reads():
        for batch in batches:
            found = await client.query_all(
                sql, params={**params, **_ns(org, namespace, model), "cids": list(batch)}
            )
            out |= {
                int(r["cid"]): (int(r["n"]), np.asarray(r["mean"], dtype=np.float32)) for r in found
            }
    return out


async def survivor_means(
    org: str,
    namespace: str,
    *,
    model: str,
    cids: Sequence[int],
    where: str,
    params: dict[str, Any],
    rows: Mapping[int, int],
    ch: _CHClient | None = None,
) -> dict[int, Mean]:
    """Each of `cids`' rows left once the rows of `where` are gone, and their mean, read
    in `mean_batches` of the clusters' `rows`; a cluster with no row left is absent."""
    return await _means(
        org,
        namespace,
        model=model,
        batches=mean_batches(cids, rows),
        kept=f"NOT ({where})",
        params=params,
        ch=ch,
    )


async def split_means(
    org: str,
    namespace: str,
    *,
    model: str,
    cid: int,
    to: int,
    centres: tuple[np.ndarray, np.ndarray],
    ch: _CHClient | None = None,
) -> dict[int, Mean]:
    """The rows and mean of each side of a split of `cid`: the rows it keeps (nearer its
    first centre) and those of the new cluster `to`."""
    a, b = centres
    params = {"to": to, "a": [float(x) for x in a], "b": [float(x) for x in b]}
    return await _means(
        org, namespace, model=model, batches=[(cid, to)], kept=_SPLIT_SIDES, params=params, ch=ch
    )


async def split_sample(
    org: str, namespace: str, *, model: str, cid: int, rows: int, ch: _CHClient | None = None
) -> np.ndarray:
    """Up to `rows` live vectors of the cluster `cid`, as float16 rows."""
    found = await (ch or _default_client()).query_all(
        SPLIT_SAMPLE,
        params={**_ns(org, namespace, model), "cid": cid, "n": rows},
    )
    return np.asarray([r["v"] for r in found], dtype=np.float16)


async def copy_side_b(
    org: str,
    namespace: str,
    *,
    model: str,
    cid: int,
    to: int,
    centres: tuple[np.ndarray, np.ndarray],
    ch: _CHClient | None = None,
) -> None:
    """Copy the rows of `cid` nearer its second centre under the new cluster `to`,
    committed before it returns."""
    a, b = centres
    await (ch or _default_client()).execute(
        COPY_SIDE_B,
        params={
            **_ns(org, namespace, model),
            "from": cid,
            "to": to,
            "a": [float(x) for x in a],
            "b": [float(x) for x in b],
        },
        settings=committed_insert_settings(),
    )


async def unheld_copies(
    org: str, namespace: str, *, model: str, cid: int, to: int, ch: _CHClient | None = None
) -> list[tuple[int, str, int, int]]:
    """The keys (set, address, chunk, version) a split of `cid` copied under `to` that
    `cid` no longer holds: a decision read, since their copies are deleted."""
    with own_write_reads(), decision_reads():
        found = await (ch or _default_client()).query_all(
            UNHELD_COPIES, params={**_ns(org, namespace, model), "from": cid, "to": to}
        )
    return [moved_key(r) for r in found]


async def moved_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    to: int,
    after: tuple[int, str, int, int],
    rows: int,
    ch: _CHClient | None = None,
) -> list[tuple[int, str, int, int]]:
    """The next `rows` keys (set, address, chunk, version) of cluster `to` after `after`."""
    s, u, i, v = after
    with own_write_reads():
        found = await (ch or _default_client()).query_all(
            MOVED_KEYS,
            params={
                **_ns(org, namespace, model),
                "to": to,
                "s": s,
                "u": u,
                "i": i,
                "v": v,
                "n": rows,
            },
        )
    return [moved_key(r) for r in found]


async def delete_moved(
    org: str,
    namespace: str,
    *,
    model: str,
    cid: int,
    keys: Sequence[tuple[int, str, int, int]],
    wait: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """Delete the rows of cluster `cid` at `keys`, as many keys a statement as one
    parameter carries; with `wait`, each statement returns once every replica applied
    it, else at once."""
    client = ch or _default_client()
    applied = {"lightweight_deletes_sync": 2 if wait else 0}
    for some in ch_params.chunks(keys):
        await client.execute(
            DELETE_MOVED,
            params={**_ns(org, namespace, model), "from": cid, "keys": some},
            settings=applied,
        )


async def delete_copies(
    org: str, namespace: str, *, model: str, cid: int, ch: _CHClient | None = None
) -> None:
    """Delete every row of the cluster `cid`: a stopped split's copies."""
    await (ch or _default_client()).execute(
        DELETE_COPIES, params={**_ns(org, namespace, model), "cid": cid}
    )
