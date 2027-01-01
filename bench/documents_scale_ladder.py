"""The documents scale ladder: one namespace a point, loaded straight into the stores at a
growing size, each leg measured through a running server, and every figure fit as a power
law of the axis that drives it (`bench/documents_scale_fit.py`).

A point holds `docs` documents, of which the first carry `chunks` chunk rows. A document's
chunk count is drawn from a log-normal with median 4 and mean 8 (p99 61), capped at
`knowledge_ingest_max_chunks`; a chunk is about 1.6 KB of Zipf text, as in
`documents_scale`. A chunk's vector is a seeded mixture of 4,096 clusters on the unit sphere
at 3,072 dimensions, generated inside ClickHouse from the chunk's address: each cluster's
centre is the fake embedder's vector of the cluster's text, and a member is its centre plus
noise, about 0.78 cosine away. A query is the text of one of the first 100 clusters, which
the server embeds to the centre. Each of those clusters also holds ten near members, the
first chunks of documents 0 to 999, at a tenth of the noise (0.997 cosine from the centre):
a query's ten true neighbours, far from any tie with the cluster's other members, so
recall@10 of an approximate method, read against the exact method's answers, measures the
index and not how it breaks near-ties. The load writes each chunk's copy row
(`loom.chunk_ivf`), which holds the vector the method legs search or build their index
from, before the chunk, which stores none of its own, as a write stores them (`load`). No
provider is called: the server runs `fake-ngram-3072`.

Under the Postgres authority each document's head is generated in Postgres by the same
row-number functions (`INSERT … SELECT FROM generate_series`), in the slim shape a head
keeps (`server/knowledge/domain/document_heads.py`) and with no chunks recorded, as the
authority copy writes one (`server/cli/authority_mover.py`): a load makes no round trip a
row.

The rungs:

- `smoke`: 10^3 and 3×10^3 documents, both authorities, every leg, about an hour, most of
  it the org deletion's wait.
- `L`: 10^5, 3×10^5 and 10^6 documents carrying 10^5, 3×10^5 and 10^6 chunk rows, both
  authorities, on a stack of its own (`--local`). `--chunks` lowers the chunk rows of a host
  whose free disk does not hold them: the disk guard says what it needs.
- `H1`: 10^5 and 10^6 documents with 8×10^5 and 8×10^6 chunk rows, both authorities.
- `H2`: 10^6, 10^7 and 10^8 documents with as many chunk rows, the Postgres authority.
- `H3`: 10^9 documents with as many chunk rows, the Postgres authority.

`L` and `H2` have the three points a fit needs. `H2` and `H3` take the earlier rungs'
outputs (`--predictions`, once each): their exponent bars are judged on fits that pool the
earlier rungs' points, and their points are tested against the earlier rungs' fits, each
figure over the rungs its pool admits (`bench/documents_scale_fit.py`): a size over every
rung, and a time over the hosted rungs of one service size alone. So `H2` judges the
erasure's exponent on its own three points, and the org deletion, measured once a rung,
records its exponent.

The local rungs record latencies, since the host is shared; the hosted rungs judge them.
The hosted rungs spend money: they run only with `--spend-approved`, against servers and
stores the operator started, one of each authority (`--env postgres=pg.env`). The harness
touches nothing but its own org, which it creates and deletes, and its own scratch
database. The server runs with auth on, since the `org.*` ops serve a platform admin
alone: the harness signs an org admin's and a platform admin's tokens with the server's
root secret (`LOOM_JWT_SECRET` in its env). Each env file is read alone, with no variable
of the shell over it, and names the server's settings the harness needs where they are
not the defaults: its JWT issuer and audience, its revocation staleness and its org
deletion interval. Start a hosted server's workers as the local stack starts its own
(`documents_scale_ladder_local.server_env`): an org deletion waits out the longest pass
deadline of the workers on, which the code index's workers set at 14 hours. The harness
refuses a server whose deletion would wait more than an hour (`check_stop_wait`), and ends
the deletion leg when the job's record names such a wait. A hosted service runs under a CPU
quota, which ClickHouse publishes (`service_size`).

The legs, in order, at each point: `postgres-bytes` at rest, `method-ivf` (whose build
clusters the copy the load wrote once the namespace is past the scan threshold, and the
legs after it find the copy as it left it), `method-exact`, `method-codes-first` and
`method-hnsw` (each method set by `knowledge.vector_search_set`, an index built and serving
first, then one search a second and ten a second for `--seconds` each), `ingest`
(`knowledge.bulk_add` of `--ingest-docs` new documents), `postgres-bytes` again, then
`namespace-erasure`, which `postgres-bytes` needs: each point is measured alone in the
stores. Once every point ran, the largest is loaded again and `org-deletion` deletes the
org, measured by the time the org_delete job worked on it (`deletion_work`); where the
deployment has no org directory (the Postgres authority with no router), the leg is
recorded as not run and nothing is loaded again. The permission-filtered leg over a mirror
is `documents_scale --leg permissioned`, which measures the ClickHouse authority: it loads
the mirror's documents into ClickHouse alone, and the Postgres authority serves a document
from its head.

    PYTHONPATH=$PWD .venv/bin/python -m bench.documents_scale_ladder --rung smoke --local

Each row is written to `--out` as it is measured, with the rung, the point, the authority,
the settings it ran with, the ClickHouse service's size (`service_size`), its version and
the host's load. The fits and the verdicts follow the last row. A failed verdict exits 1.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import statistics
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from bench import documents_scale_fit as fits
from bench.documents_scale import (
    _WORD_SQL,
    TOKEN_TTL_S,
    VOCABULARY,
    WORDS_PER_CHUNK,
    Tokens,
    auth_on,
    query_text,
)
from bench.scale_load import (
    BASE_TS,
    EMBED_DIM,
    EMBED_MODEL,
    MONTH_S,
    _detail,
    _error_code,
    _pct,
    _save,
    call_outcome,
    flush_logs,
)

ORG = "scale-ladder"
SEED = "ladder"
SCRATCH_DB = "bench_ladder"  # the harness's own database: the cluster centres
CLUSTERS = 4096
# Each element of a member's vector is its centre's plus a uniform draw of this width: the
# noise's norm is 16 times the width, so a member is about 0.78 cosine from its centre.
NOISE = 0.05
QUERIES = 100  # the distinct queries a leg cycles through: clusters 0 to 99
TOP_K = 10
# Chunk 0 of document d < NEAR_DOCS is a near member of cluster d % QUERIES, at 0.997
# cosine from its centre: each query's TOP_K true neighbours.
NEAR_DOCS = QUERIES * TOP_K
NEAR_NOISE = NOISE / 10
RATES = (1.0, 10.0)
MAX_IN_FLIGHT = 64
# The chunk counts: the log-normal of median 4 and mean 8 (sigma sqrt(2 ln 2)), as 1,000
# quantiles a document draws one of.
MEDIAN_CHUNKS = 4
SIGMA = math.sqrt(2 * math.log(2))
MAX_CHUNKS = 20_000  # knowledge_ingest_max_chunks


def _quantile(i: int) -> int:
    z = statistics.NormalDist().inv_cdf((i + 0.5) / 1000)
    return min(MAX_CHUNKS, max(1, round(MEDIAN_CHUNKS * math.exp(SIGMA * z))))


QUANTILES = tuple(_quantile(i) for i in range(1000))
VERSION = BASE_TS * 10**9 + 1
DATED_SPAN_S = 36 * MONTH_S
BLOB_EVERY = 5  # one document in five carries an original's fields
INGEST_BATCH = 20
INGEST_IN_FLIGHT = 4
POLL_S = 5.0
INDEX_WAIT_S = 3 * 3600
SEARCH = "knowledge.search"
# The `ivf` leg runs first: its build clusters the copy rows the load wrote in the fresh
# tier once the namespace is past the scan threshold (`vector_ivf_build`), and the legs
# after it find the copy as it left it.
METHOD_LEGS = tuple(fits.leg_of(m) for m in ("ivf", "exact", "codes_first", "hnsw"))
LEGS = ("postgres-bytes", *METHOD_LEGS, "ingest", "namespace-erasure", "org-deletion")
METHOD_OF = {fits.leg_of(m): m for m in fits.METHODS}
# The refusals of `knowledge.vector_search_set` a method leg records rather than fails, by
# their `reason`: an index past the memory budget or the org's share of it, and for `ivf`
# also a namespace it does not accept (a graph still in place, say).
BUDGET_REASONS = ("budget_exceeded", "org_share_exceeded")
IVF_REASONS = ("not_eligible", "method_unavailable", *BUDGET_REASONS)
# What `org.*` answers under the Postgres authority with no router: no org directory.
NO_DIRECTORY = "ORG_REGISTRY_UNAVAILABLE"


@dataclass(frozen=True)
class Point:
    docs: int
    chunks: int

    @property
    def namespace(self) -> str:
        return f"docs-{self.docs}"

    def as_json(self) -> dict[str, Any]:
        return {"docs": self.docs, "chunks": self.chunks, "namespace": self.namespace}


@dataclass(frozen=True)
class Rung:
    name: str
    points: tuple[Point, ...]
    authorities: tuple[str, ...]
    ingest_docs: int
    hosted: bool


BOTH = ("clickhouse", "postgres")
RUNGS = {
    "smoke": Rung("smoke", (Point(1_000, 1_000), Point(3_000, 3_000)), BOTH, 100, False),
    "L": Rung(
        "L",
        (Point(10**5, 10**5), Point(3 * 10**5, 3 * 10**5), Point(10**6, 10**6)),
        BOTH,
        10**4,
        False,
    ),
    "H1": Rung("H1", (Point(10**5, 8 * 10**5), Point(10**6, 8 * 10**6)), BOTH, 10**5, True),
    "H2": Rung(
        "H2",
        (Point(10**6, 10**6), Point(10**7, 10**7), Point(10**8, 10**8)),
        ("postgres",),
        10**5,
        True,
    ),
    "H3": Rung("H3", (Point(10**9, 10**9),), ("postgres",), 10**5, True),
}


# --- the corpus: one function of the row number per field ---------------------------------


def chunk_count(d: int) -> int:
    """Document `d`'s chunks, as `K_SQL` draws them."""
    h = int.from_bytes(hashlib.md5(f"{SEED}:{d}".encode()).digest()[:8], "big")
    return QUANTILES[h % len(QUANTILES)]


def modified_at(d: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE_TS - (d * 7919) % DATED_SPAN_S))


def doc_id(d: int) -> str:
    h = hashlib.md5(f"{SEED}:doc:{d}".encode()).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def document(d: int, namespace: str) -> dict[str, Any]:
    """Document `d`'s `loom.documents` row as a ClickHouse read returns it (every column
    `knowledge.store.documents.DOCUMENT_COLUMNS` names), the reference both stores'
    generators are held to. Its text is its title: the chunk texts are in `loom.chunks`."""
    from server.core import label_scope

    blob = d % BLOB_EVERY == 0
    title = f"Document {d}"
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": f"ladder/doc{d}",
        "doc_id": doc_id(d),
        "title": title,
        "content": title,
        "tags": ["ladder"],
        "metadata": (
            f'{{"source_link": "https://docs.example/ladder/{d}", '
            f'"source_modified_at": "{modified_at(d)}"}}'
        ),
        "version": VERSION,
        "superseded_at": None,
        "ingested_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(BASE_TS)),
        "content_sha256": hashlib.sha256(title.encode()).hexdigest(),
        "blob_path": f"ladder/{d}.pdf" if blob else "",
        "blob_size": 4096 + (d * 7919) % 1_000_000 if blob else 0,
        "blob_content_type": "application/pdf" if blob else "",
        "original_filename": f"doc{d}.pdf" if blob else "",
        "description": "",
        "blob_erased_at": None,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "scale-load",
        "source_class": "asserted",
        "revision": 1,
        "format": "",
        "artifact_sha256": "",
        "parser": "",
        "coverage": "",
        "ingestion_id": "",
        "access_json": "",
        "auto_anchors_off": 0,
        "hidden_checked": 0,
        "hidden_json": "",
        "hidden_visible": [],
        "hidden_visible_by": "",
        "hidden_visible_at": None,
        "hidden_reviewed": [],
        "check_off": 0,
        "protected_by": "",
        "protected_at": None,
        "protected_channel": "",
        "change_note": "",
        "published_by": "",
        "author_kind": "",
        "evidence_class": "",
        **{k: list(v) if isinstance(v, tuple) else v for k, v in label_scope.HEAD_COLUMNS.items()},
        "unfurl_json": "",
    }


def head(d: int, namespace: str) -> dict[str, Any]:
    """Document `d`'s `loom.knowledge_heads.row`, as the server stores a head of the row a
    ClickHouse read of it returns: `encode_row` of the writer's row, without its text."""
    from datetime import datetime

    from server.cli.authority_mover import document_row
    from server.knowledge.domain.document_heads import slim_head
    from server.knowledge.store.pg_documents import encode_row

    raw = document(d, namespace)
    raw["ingested_at"] = datetime.fromisoformat(raw["ingested_at"])
    return slim_head(encode_row(document_row(raw)))


def _md5_u64(text_sql: str) -> str:
    return f"reinterpretAsUInt64(reverse(substring(MD5({text_sql}), 1, 8)))"


_DRAW = _md5_u64(f"concat('{SEED}:', toString(d))")
K_SQL = f"[{', '.join(map(str, QUANTILES))}][1 + {_DRAW} % {len(QUANTILES)}]"
_TITLE = "concat('Document ', toString(d))"
_BLOB = f"d % {BLOB_EVERY} = 0"
_DOC_ID_HEX = f"lower(hex(MD5(concat('{SEED}:doc:', toString(d)))))"
_MODIFIED = (
    f"formatDateTime(toDateTime({BASE_TS} - (d * 7919) % {DATED_SPAN_S}, 'UTC'), "
    "'%Y-%m-%dT%H:%i:%SZ')"
)
_META = (
    'concat(\'{"source_link": "https://docs.example/ladder/\', toString(d), '
    f'\'", "source_modified_at": "\', {_MODIFIED}, \'"}}\')'
)
_URI = "concat('ladder/doc', toString(d))"
# Each loom.documents column the load writes, from document `d`; the rest take defaults.
DOCUMENT_COLUMNS = {
    "org": "{org:String}",
    "namespace": "{ns:String}",
    "source_uri": _URI,
    "doc_id": (
        f"toUUID(concat(substring({_DOC_ID_HEX}, 1, 8), '-', substring({_DOC_ID_HEX}, 9, 4), "
        f"'-', substring({_DOC_ID_HEX}, 13, 4), '-', substring({_DOC_ID_HEX}, 17, 4), '-', "
        f"substring({_DOC_ID_HEX}, 21)))"
    ),
    "title": _TITLE,
    "content": _TITLE,
    "tags": "['ladder']",
    "metadata": _META,
    "version": str(VERSION),
    "ingested_at": f"toDateTime({BASE_TS})",
    "content_sha256": f"lower(hex(SHA256({_TITLE})))",
    "blob_path": f"if({_BLOB}, concat('ladder/', toString(d), '.pdf'), '')",
    "blob_size": f"if({_BLOB}, 4096 + (d * 7919) % 1000000, 0)",
    "blob_content_type": f"if({_BLOB}, 'application/pdf', '')",
    "original_filename": f"if({_BLOB}, concat('doc', toString(d), '.pdf'), '')",
    "actor": "'scale-load'",
    "source_class": "'asserted'",
    "revision": "1",
}
_RANK = (
    f"toUInt32(floor(pow({VOCABULARY + 1}, (cityHash64('{SEED}', d, c, j) % 1000000) / 1000000)))"
    " - 1"
)
_TEXT = (
    f"arrayStringConcat(arrayMap(i -> {_WORD_SQL}, arrayMap(j -> {_RANK}, "
    f"range({WORDS_PER_CHUNK}))), ' ')"
)
# Each column of a chunk as its write carries it, from chunk `c` of document `d`, its `text`
# and its vector `vec`: `stored_chunk_columns` stores it in loom.chunks without the vector,
# and `copy_columns` takes its copy row from it. Among them are the identity and label
# columns of a document no one user holds and the retention stamps of a namespace and org
# with no retention row (`retention_stamp`).
CHUNK_COLUMNS = {
    "org": "{org:String}",
    "namespace": "{ns:String}",
    "source_uri": _URI,
    "chunk_idx": "c",
    "content": "text",
    "context": _TITLE,
    "tags": "['ladder']",
    "doc_metadata": _META,
    "chunk_metadata": '\'{"format": "", "revision": 1}\'',
    "ingested_at": f"toDateTime({BASE_TS})",
    "doc_version": str(VERSION),
    "embedding_model": f"'{EMBED_MODEL}'",
    "embedding_dim": str(EMBED_DIM),
    "embedding": "vec",
    "created_at": f"toDateTime({BASE_TS})",
    "content_sha256": "lower(hex(SHA256(text)))",
    "source_class": "'asserted'",
    "embed_input_sha256": f"lower(hex(SHA256(concat({_TITLE}, '\\n', text))))",
    "agent": "'-'",
    "user_id": "'-'",
    "session_id": "'-'",
    "hidden": "0",
    "label_set_id": "0",
    "reach_removed": "CAST([] AS Array(String))",
    "retention_days": "0",
    "org_retention_days": "0",
    "warm_days": "0",
}


def copy_columns(chunk: dict[str, str]) -> dict[str, str]:
    """Each loom.chunk_ivf column a write sets (`vector_copy.COPY_COLUMNS`) and the
    retention stamps, as the copy row of the chunk whose columns `chunk` generates
    (`vector_copy.copy_rows`): the chunk's own, in the fresh tier (`set_id`, `cid` and
    `band` 0), since a namespace the load writes serves no centroid generation.
    `part_key` takes its default, which places the row in its namespace's partition."""
    from server.core.retention_stamps import STAMP_COLUMNS
    from server.knowledge.domain.vector_copy import COPY_COLUMNS

    fresh = dict.fromkeys(("set_id", "cid", "band"), "0")
    return {c: fresh[c] if c in fresh else chunk[c] for c in (*COPY_COLUMNS, *STAMP_COLUMNS)}


def carries_sql(chunk: dict[str, str]) -> str:
    """Whether the chunk whose columns `chunk` generates holds a vector, a width and as
    many values (`vector_copy.carries_vector`): the chunks that take a copy row."""
    dim = chunk["embedding_dim"]
    return f"({dim}) > 0 AND length({chunk['embedding']}) = ({dim})"


def stored_chunk_columns(ch: Any, db: str, namespace: str) -> dict[str, str]:
    """`CHUNK_COLUMNS` as a write stores the chunks of `namespace`
    (`chunk_writes.insert_chunks`) once every server of the deployment runs
    `VECTORS_IN_COPY_MIGRATION` (`chunk_writes.vectors_dropped`): a local rung's servers
    are of this build, and a run on `--env` stores refuses a database that has not applied
    it (`check_vectors_in_copy`). The ladder's namespaces are ordinary ones, whose copy
    row holds the vector and whose chunk drops it (`vector_copy.drops_vector`), so the
    chunk stores none of its own: an empty array in a plain column, and in a coded one the
    zeros of the width its codec names, read as the server reads it (`codes_state`), which
    is what an insert pads an empty vector to (`placeholders.no_vector_sql`). A stub,
    which holds no vector, stores that value from its own empty one, and the load writes
    no other chunk without a vector, so every chunk takes it."""
    from server.core.schema.vector_codec_ddl import codec_width
    from server.core.vectors.codes_state import CODED_COLUMNS_SQL
    from server.core.vectors.placeholders import no_vector_sql
    from server.knowledge.domain.vector_copy import drops_vector

    assert drops_vector(namespace), f"{namespace}: the copy row does not hold its vector"
    coded = {
        (table, column): codec
        for table, column, codec, _patches in ch.query(
            CODED_COLUMNS_SQL, parameters={"db": db}
        ).result_rows
    }
    width = codec_width(str(coded.get(("chunks", "embedding")) or ""))
    return {**CHUNK_COLUMNS, "embedding": no_vector_sql(width)}


_NEAR = f"c = 0 AND d < {NEAR_DOCS}"


def chunk_rows_sql(first: int, count: int, db: str = SCRATCH_DB) -> str:
    """Every chunk of documents `first` to `first + count - 1`: `d`, `c`, its `text` and its
    vector `vec`, its cluster's centre plus noise, normalised. A near member (`_NEAR`) takes
    a query's cluster and a tenth of the noise."""
    return f"""
        SELECT d, c, text, arrayMap(x -> toBFloat16(x / nrm), raw) AS vec FROM (
            SELECT d, c, text, raw, sqrt(arraySum(arrayMap(y -> y * y, raw))) AS nrm FROM (
                SELECT g.d AS d, g.c AS c, g.text AS text,
                    arrayMap((v, j) -> v + g.width *
                        (cityHash64('{SEED}', g.d, g.c, j) % 65536 / 65536 - 0.5),
                        z.v, range({EMBED_DIM})) AS raw
                FROM (
                    SELECT d, c,
                        if({_NEAR}, d % {QUERIES}, cityHash64('{SEED}', d, c) % {CLUSTERS})
                            AS cluster,
                        if({_NEAR}, {NEAR_NOISE}, {NOISE}) AS width,
                        {_TEXT} AS text
                    FROM (SELECT number AS d, {K_SQL} AS k FROM numbers({first}, {count}))
                    ARRAY JOIN range(k) AS c
                ) AS g INNER JOIN {db}.centres AS z ON z.k = g.cluster
            )
        )"""


def pg_heads_sql() -> str:
    """The insert of the heads of documents $3 to $4 of org $1 and namespace $2, each the
    row `head` builds, with no chunks recorded."""
    from server.core import label_scope

    blob = f"d % {BLOB_EVERY} = 0"
    title = "'Document ' || d"
    modified = (
        f"to_char(to_timestamp({BASE_TS} - (d * 7919) % {DATED_SPAN_S}) AT TIME ZONE 'UTC', "
        '\'YYYY-MM-DD"T"HH24:MI:SS"Z"\')'
    )
    ingested = f"to_char(to_timestamp({BASE_TS}) AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS')"
    fields: dict[str, str] = {
        "org": "$1::text",
        "namespace": "$2::text",
        "source_uri": "'ladder/doc' || d",
        "doc_id": f"md5('{SEED}:doc:' || d)::uuid::text",
        "title": title,
        "tags": "jsonb_build_array('ladder')",
        "metadata": (
            '\'{"source_link": "https://docs.example/ladder/\' || d || '
            f'\'", "source_modified_at": "\' || {modified} || \'"}}\''
        ),
        "version": str(VERSION),
        "superseded_at": "NULL",
        "ingested_at": ingested,
        "content_sha256": f"encode(sha256(convert_to({title}, 'UTF8')), 'hex')",
        "blob_path": f"CASE WHEN {blob} THEN 'ladder/' || d || '.pdf' ELSE '' END",
        "blob_size": f"CASE WHEN {blob} THEN 4096 + (d * 7919) % 1000000 ELSE 0 END",
        "blob_content_type": f"CASE WHEN {blob} THEN 'application/pdf' ELSE '' END",
        "original_filename": f"CASE WHEN {blob} THEN 'doc' || d || '.pdf' ELSE '' END",
        "blob_erased_at": "NULL",
        "agent": "'-'",
        "user_id": "'-'",
        "session_id": "'-'",
        "actor": "'scale-load'",
        "source_class": "'asserted'",
        "revision": "1",
        "content_bytes": f"octet_length({title})",
        "hidden_visible_at": "NULL",
        "protected_at": "NULL",
    }
    empty_text = (
        "format",
        "artifact_sha256",
        "parser",
        "coverage",
        "ingestion_id",
        "access_json",
        "hidden_visible_by",
        "protected_by",
        "protected_channel",
        "published_by",
        "author_kind",
        "evidence_class",
        "unfurl_json",
    )
    fields.update(dict.fromkeys(empty_text, "''"))
    fields.update(dict.fromkeys(("auto_anchors_off", "hidden_checked", "check_off"), "0"))
    for col, default in label_scope.HEAD_COLUMNS.items():
        fields[col] = (
            "'[]'::jsonb" if isinstance(default, tuple) else repr(default).replace('"', "'")
        )
    # jsonb_build_object takes at most 100 arguments, two a field, and a head has more
    # than 50 fields: two objects of half the fields each, joined.
    pairs = [f"'{k}', {v}" for k, v in fields.items()]
    half = len(pairs) // 2
    row = " || ".join(f"jsonb_build_object({', '.join(p)})" for p in (pairs[:half], pairs[half:]))
    return (
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
        "deleted, user_id, row, committed_at, chunks_revision, chunks_version) "
        f"SELECT $1, $2, 'ladder/doc' || d, {VERSION}, 1, false, '-', {row}, "
        f"to_timestamp({BASE_TS}), NULL, NULL FROM generate_series($3::bigint, $4::bigint) AS d"
    )


def centre_text(k: int) -> str:
    """Cluster `k`'s text and query: six words of the corpus's vocabulary."""
    return query_text(random.Random(f"{SEED}:centre:{k}"))


def centres() -> list[list[float]]:
    """Each cluster's centre: the fake embedder's vector of its text."""
    from server.embedding.fake import FakeNGramEmbedder

    fake = FakeNGramEmbedder(dim=EMBED_DIM)
    return [fake._embed_raw(centre_text(k)) for k in range(CLUSTERS)]


# --- the guards ---------------------------------------------------------------------------

GB = 1e9
# A bound on a chunk row's bytes at their peak: in loom.chunks its 1.6 KB of text and their
# text index, with no vector of its own; in loom.chunk_ivf its copy row, which holds the
# vector, 3,072 BFloat16 values (6.1 KB), and their RaBitQ codes (384 bytes) where the
# column is coded; the vector again in its document graph table once an hnsw graph is
# built; and a table's row again while its final merge rewrites it. And a document's, in
# both stores, also while they are rewritten.
CHUNK_PEAK_BYTES = 30_000
DOC_PEAK_BYTES = 3_000
DISK_STOP_GB = 35.0
MEMORY_STOP_GB = 8.0


def peak_bytes(point: Point) -> float:
    return point.chunks * CHUNK_PEAK_BYTES + point.docs * DOC_PEAK_BYTES


@dataclass
class Guard:
    """Refuses a local run whose largest point does not fit the host's free disk with
    `DISK_STOP_GB` to spare, and stops a load once free disk or available memory falls below
    its floor. `statvfs` and `meminfo` are the host's, replaceable in a test. A hosted
    rung's stores are not on the host: it runs with none."""

    path: str
    statvfs: Callable[[str], Any] = os.statvfs
    meminfo: Callable[[], float] = lambda: _available_memory_gb()

    def free_gb(self) -> float:
        st = self.statvfs(self.path)
        return float(st.f_bavail * st.f_frsize / GB)

    def start(self, points: Sequence[Point]) -> None:
        need = DISK_STOP_GB + max(peak_bytes(p) for p in points) / GB
        free = self.free_gb()
        if free < need:
            raise SystemExit(
                f"{free:.1f} GB free on {self.path}: the largest point needs {need:.1f} GB "
                f"({DISK_STOP_GB:.0f} GB kept free); lower --chunks or free the disk"
            )
        if self.meminfo() < MEMORY_STOP_GB:
            raise SystemExit(f"under {MEMORY_STOP_GB:.0f} GB of memory available: not starting")

    def check(self) -> None:
        free = self.free_gb()
        if free < DISK_STOP_GB:
            raise SystemExit(f"the load stopped: {free:.1f} GB free, under {DISK_STOP_GB:.0f} GB")
        mem = self.meminfo()
        if mem < MEMORY_STOP_GB:
            raise SystemExit(f"the load stopped: {mem:.1f} GB of memory available")


def _available_memory_gb() -> float:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024 / GB
    return math.inf


# --- the load -----------------------------------------------------------------------------


@dataclass
class Stores:
    """The run's clients: ClickHouse, the Postgres DSN under the Postgres authority, the
    server under test and the tokens it takes (none with auth off), and the server's
    settings the harness was given (`env`: the stack's, or the `--env` file's)."""

    ch: Any
    pg_dsn: str
    base_url: str
    authority: str
    loom_db: str = "loom"
    tokens: Tokens = field(default_factory=Tokens)
    env: dict[str, str] = field(default_factory=dict)

    def pg(self, fn: Callable[[Any], Any]) -> Any:
        import asyncpg

        async def go() -> Any:
            conn = await asyncpg.connect(self.pg_dsn)
            try:
                return await fn(conn)
            finally:
                await conn.close()

        return asyncio.run(go())


def server_setting(env: dict[str, str], name: str) -> Any:
    """The server's setting `name` as `env` sets it (`LOOM_<NAME>`), else its default."""
    from server.settings import Settings

    return env.get(f"LOOM_{name.upper()}") or Settings.model_fields[name].default


def stage_centres(ch: Any) -> None:
    ch.command(f"CREATE DATABASE IF NOT EXISTS {SCRATCH_DB}")
    ch.command(
        f"CREATE TABLE IF NOT EXISTS {SCRATCH_DB}.centres (k UInt32, v Array(Float32)) "
        "ENGINE = MergeTree ORDER BY k"
    )
    if ch.query(f"SELECT count() FROM {SCRATCH_DB}.centres").result_rows[0][0] == CLUSTERS:
        return
    ch.command(f"TRUNCATE TABLE {SCRATCH_DB}.centres")
    ch.insert(
        f"{SCRATCH_DB}.centres", [[k, v] for k, v in enumerate(centres())], column_names=["k", "v"]
    )


def chunked_documents(ch: Any, chunks: int) -> int:
    """How many of the first documents carry `chunks` chunk rows: the first `n` whose counts
    reach it."""
    got = ch.query(
        "SELECT min(d) + 1 FROM (SELECT d, sum(k) OVER (ORDER BY d ROWS UNBOUNDED PRECEDING) "
        f"AS s FROM (SELECT number AS d, {K_SQL} AS k FROM numbers({chunks}))) "
        f"WHERE s >= {chunks}"
    ).result_rows[0][0]
    return int(got)


def _insert(
    ch: Any,
    table: str,
    columns: dict[str, str],
    rows: str,
    namespace: str,
    db: str,
    where: str = "",
) -> None:
    ch.command(
        f"INSERT INTO {db}.{table} ({', '.join(columns)}) "
        f"SELECT {', '.join(columns.values())} FROM ({rows})"
        + (f" WHERE {where}" if where else ""),
        parameters={"org": ORG, "ns": namespace},
        settings={"max_block_size": 2048, "max_insert_threads": 2, "max_threads": 4},
    )


def _vacuum(stores: Stores, table: str) -> None:
    stores.pg(lambda c: c.execute(f"VACUUM FULL loom.{table}"))


def _insert_heads(stores: Stores, namespace: str, first: int, last: int) -> None:
    stores.pg(lambda c: c.execute(pg_heads_sql(), ORG, namespace, first, last))


def load(
    stores: Stores, point: Point, guard: Guard | None, *, final: bool, batch: int = 50_000
) -> dict[str, Any]:
    """`point`'s documents (and heads under the Postgres authority) and chunk rows, each
    chunk's copy row first, as a write stores them (`stored_chunk_columns`), then with
    `final` a merge (a local rung's: a hosted rung's stores merge as they do): the seconds
    of each and the rows written."""
    ch, db, ns = stores.ch, stores.loom_db, point.namespace
    stage_centres(ch)
    out: dict[str, Any] = {}
    if stores.authority == "postgres":
        # An earlier point's erased heads leave dead tuples a measure of this point's bytes
        # would count: the tables start compact.
        for table in ("knowledge_heads", "knowledge_deliveries", "knowledge_published"):
            _vacuum(stores, table)
    t0 = time.monotonic()
    for first in range(0, point.docs, batch):
        if guard:
            guard.check()
        rows = f"SELECT number AS d FROM numbers({first}, {min(batch, point.docs - first)})"
        _insert(ch, "documents", DOCUMENT_COLUMNS, rows, ns, db)
        if stores.authority == "postgres":
            _insert_heads(stores, ns, first, min(point.docs, first + batch) - 1)
    out["documents_s"] = round(time.monotonic() - t0, 1)
    if stores.authority == "postgres":
        check_heads(stores, ns)
    t0 = time.monotonic()
    # A point of more chunk rows than its documents draw holds every document's chunks.
    carriers = min(point.docs, chunked_documents(ch, point.chunks))
    copy, carries = copy_columns(CHUNK_COLUMNS), carries_sql(CHUNK_COLUMNS)
    chunk = stored_chunk_columns(ch, db, ns)
    step = max(1, batch // 10)  # about 40,000 chunk rows an insert
    for first in range(0, carriers, step):
        if guard:
            guard.check()
        rows = chunk_rows_sql(first, min(step, carriers - first))
        _insert(ch, "chunk_ivf", copy, rows, ns, db, where=carries)
        _insert(ch, "chunks", chunk, rows, ns, db)
        print(
            f"  {ns}: chunks of {min(carriers, first + step):,}/{carriers:,} documents", flush=True
        )
    out["chunks_s"] = round(time.monotonic() - t0, 1)
    if final:
        t0 = time.monotonic()
        for table in ("documents", "chunks", "chunk_ivf"):
            if guard:
                guard.check()
            ch.command(f"OPTIMIZE TABLE {db}.{table} FINAL", settings={"alter_sync": 2})
        out["merge_s"] = round(time.monotonic() - t0, 1)
    for key, table in (("chunk_rows", "chunks"), ("copy_rows", "chunk_ivf")):
        out[key] = int(
            ch.query(
                f"SELECT count() FROM {db}.{table} WHERE org = {{org:String}} "
                "AND namespace = {ns:String}",
                parameters={"org": ORG, "ns": ns},
            ).result_rows[0][0]
        )
    out["documents_carrying_chunks"] = carriers
    return out


def check_heads(stores: Stores, namespace: str) -> None:
    """Refuse a load whose Postgres heads are not the rows `head` builds: documents 1 and
    `BLOB_EVERY` hold both shapes, without and with an original."""
    want = {f"ladder/doc{d}": json.loads(json.dumps(head(d, namespace))) for d in (1, BLOB_EVERY)}
    rows = stores.pg(
        lambda c: c.fetch(
            "SELECT source_uri, row FROM loom.knowledge_heads WHERE org = $1 "
            "AND namespace = $2 AND source_uri = ANY($3::text[])",
            ORG,
            namespace,
            list(want),
        )
    )
    got = {r["source_uri"]: json.loads(r["row"]) for r in rows}
    for uri, row in want.items():
        have = got.get(uri) or {}
        if have != row:
            keys = sorted(k for k in set(row) | set(have) if have.get(k) != row.get(k))
            raise SystemExit(f"the generated head of {uri} is not the reference row: {keys}")


def check_served(stores: Stores, namespace: str, loaded: int) -> None:
    """Refuse a server that does not read the ClickHouse the harness loaded: the live chunk
    rows it counts in a freshly loaded namespace are the `loaded` rows. A count it does not
    answer (one past its read deadline at a large point, say) is printed and passed."""
    try:
        counted = scope_status(stores, namespace).get("rows")
    except httpx.HTTPError as e:
        print(f"{namespace}: the server's chunk count was not read: {e}", flush=True)
        return
    if counted != loaded:
        raise SystemExit(
            f"{stores.base_url} counts {counted} chunk rows in {ORG}/{namespace}, the load "
            f"wrote {loaded}: the server does not read the ClickHouse this run loaded"
        )


# --- requests -----------------------------------------------------------------------------


def post(stores: Stores, op: str, body: dict[str, Any], timeout: float = 300) -> httpx.Response:
    """`op` with the org admin's token; the `org.*` ops, a platform admin's, with its."""
    headers = stores.tokens.admin if op.startswith("org.") else stores.tokens.ops
    return httpx.post(f"{stores.base_url}/v1/{op}", json=body, headers=headers, timeout=timeout)


def admin(stores: Stores, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{stores.base_url}/v1/admin/{op}", json=body, headers=stores.tokens.admin, timeout=60
    )


def allow_rates(stores: Stores, namespaces: Sequence[str]) -> None:
    """Search and write limits that carry the legs' rates: the defaults sustain a few a
    second in one namespace."""
    from server.core.ratelimit import op_class_for

    for op, rate in ((SEARCH, max(RATES)), ("knowledge.bulk_add", 50.0)):
        limit = {"op_class": op_class_for(op), "capacity": 4 * rate, "rate": 2 * rate}
        for scope in ({"org": ORG}, *({"namespace": ns} for ns in namespaces)):
            admin(stores, "ratelimit.set", {**scope, **limit}).raise_for_status()


def search_body(namespace: str, q: int) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "query": centre_text(q % QUERIES),
        "top_k": TOP_K,
        "search_mode": "semantic",
        "namespace_scope": "this",
        "rerank": "none",
    }


@dataclass
class Answered:
    lat: list[float] = field(default_factory=list)
    failed: Counter[str] = field(default_factory=Counter)
    hits: dict[int, list[tuple[str, int]]] = field(default_factory=dict)  # by query
    methods: Counter[str] = field(default_factory=Counter)
    tiers: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)


def _note(out: Answered, q: int, answer: dict[str, Any]) -> None:
    out.hits.setdefault(
        q % QUERIES, [(h["source_uri"], int(h["chunk_idx"])) for h in answer.get("results") or []]
    )
    out.methods.update(answer.get("vector_methods") or ["none"])
    for leg in (answer.get("coverage") or {}).get("legs") or []:
        if leg.get("leg") == "knowledge":
            out.tiers[str(leg.get("tier") or "-")] += 1
    for s in answer.get("vector_index_skipped") or []:
        out.skipped[str(s.get("reason"))] += 1


def send_searches(
    stores: Stores, namespace: str, rate: float, seconds: float, prefix: str
) -> Answered:
    """Searches of `namespace` at `rate` a second for `seconds`, open loop, each with the
    request id `<prefix>-<i>`, which its statements carry."""
    from bench.scale_load import open_loop

    total = max(1, int(rate * seconds))
    out = Answered()

    async def drive() -> None:
        async with httpx.AsyncClient(
            base_url=stores.base_url, timeout=120, headers=stores.tokens.ops
        ) as http:

            async def one(i: int) -> None:
                t = time.perf_counter()
                try:
                    r = await http.post(
                        f"/v1/{SEARCH}",
                        json=search_body(namespace, i),
                        headers={"X-Request-Id": f"{prefix}-{i}"},
                    )
                except httpx.HTTPError as e:
                    out.failed[type(e).__name__] += 1
                    return
                if r.status_code != 200:
                    out.failed[call_outcome(r)] += 1
                    return
                out.lat.append((time.perf_counter() - t) * 1000)
                _note(out, i, r.json())

            skipped, _took = await open_loop(total, rate, MAX_IN_FLIGHT, one)
            if skipped:
                out.failed["not sent at the in-flight cap"] += skipped

    asyncio.run(drive())
    return out


CLUSTER = "default"  # a hosted service's replicas


def replicas(ch: Any) -> int:
    """The replicas of the cluster `default`: a hosted service's, else 1."""
    n = ch.query(
        "SELECT count() FROM system.clusters WHERE cluster = {c:String}",
        parameters={"c": CLUSTER},
    ).result_rows[0][0]
    return max(1, int(n))


def service_size(ch: Any) -> dict[str, Any]:
    """The ClickHouse service a rung runs on: its replicas, and the CPUs and memory each
    may use, as its cgroup limits them (memory: else the host's). A row records it: a time
    figure is fit over the rows of one service size alone (`documents_scale_fit`)."""
    n = replicas(ch)
    metrics = (
        f"clusterAllReplicas('{CLUSTER}', system.asynchronous_metrics)"
        if n > 1
        else "system.asynchronous_metrics"
    )
    got = dict(
        ch.query(
            f"SELECT metric, max(value) FROM {metrics} WHERE metric IN ('CGroupMaxCPU', "
            "'CGroupMemoryTotal', 'OSMemoryTotal') GROUP BY metric"
        ).result_rows
    )
    cpus = got.get("CGroupMaxCPU") or 0
    memory = got.get("CGroupMemoryTotal") or got.get("OSMemoryTotal") or 0
    return {"replicas": n, "cpus": round(float(cpus), 1), "memory_gb": round(memory / GB, 1)}


def system_log(ch: Any, log: str) -> str:
    """The system log `log` (`query_log`, `part_log`), flushed: every replica's of the
    cluster `default` where it has more than one (a hosted service's statements and merges
    land on any of them), else this server's."""
    if replicas(ch) > 1:
        flush_logs(ch, log=log, cluster=CLUSTER)
        return f"clusterAllReplicas('{CLUSTER}', system.{log})"
    flush_logs(ch, log=log)
    return f"system.{log}"


def statement_costs(ch: Any, prefix: str) -> dict[str, Any]:
    """What each search's ClickHouse statements cost, from the query log by the request
    ids `<prefix>-<i>`: CPU, rows, bytes and the most threads one statement ran, a search's
    statements summed, and how many searches read the quantized codes first (a statement
    that sent `vector_search_use_quantized_codes = 1`)."""
    rows = ch.query(
        "SELECT splitByChar(' ', log_comment)[2] AS rid, "
        "sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']), "
        "sum(read_rows), sum(read_bytes), max(peak_threads_usage), count(), "
        "countIf(position(query, 'vector_search_use_quantized_codes = 1') > 0) "
        f"FROM {system_log(ch, 'query_log')} WHERE type = 'QueryFinish' "
        "AND event_date >= yesterday() "
        "AND startsWith(log_comment, {p:String}) GROUP BY rid",
        parameters={"p": f"{SEARCH} {prefix}-"},
    ).result_rows
    if not rows:
        return {"searches_logged": 0}
    cpu = [r[1] / 1000 for r in rows]
    return {
        "searches_logged": len(rows),
        "cpu_ms": round(statistics.median(cpu), 1),
        "cpu_p99_ms": round(_pct(cpu, 0.99), 1),
        "read_rows": round(statistics.median(r[2] for r in rows)),
        "read_bytes": round(statistics.median(r[3] for r in rows)),
        "peak_threads": int(max(r[4] for r in rows)),
        "statements": round(statistics.median(r[5] for r in rows), 1),
        "searches_reading_codes": sum(1 for r in rows if r[6]),
    }


# --- the legs -----------------------------------------------------------------------------


@dataclass
class Ladder:
    rung: Rung
    stores: Stores
    seconds: float
    out: str
    result: dict[str, Any]
    guard: Guard | None  # None on a hosted rung
    settings: dict[str, Any] = field(default_factory=dict)
    service: dict[str, Any] = field(default_factory=dict)  # `service_size`
    # Each method's hits by query, per namespace: recall is read against the exact one's.
    answers: dict[str, dict[str, dict[int, list[tuple[str, int]]]]] = field(default_factory=dict)
    run_id: str = field(default_factory=lambda: f"{os.getpid()}{int(time.time()) % 100000}")

    def row(self, leg: str, point: Point, **figures: Any) -> dict[str, Any]:
        ch = self.stores.ch
        return {
            "leg": leg,
            "rung": self.rung.name,
            "authority": self.stores.authority,
            "point": point.as_json(),
            "settings": self.settings,
            "service": self.service,
            "clickhouse_version": ch.query("SELECT version()").result_rows[0][0],
            "host_load_1m": round(os.getloadavg()[0], 1),
            **figures,
        }

    def keep(self, row: dict[str, Any]) -> dict[str, Any]:
        self.result["rows"].append(row)
        _save(self.out, self.result)
        summary = {
            k: v
            for k, v in row.items()
            if k not in ("settings", "service", "point", "rates", "status_after")
        }
        said = json.dumps(summary, default=str)[:600]
        print(f"{row['authority']} {row['point']['namespace']} {row['leg']}: {said}", flush=True)
        return row


def scope_status(stores: Stores, namespace: str) -> dict[str, Any]:
    r = post(
        stores,
        "knowledge.vector_search_status",
        {"org": ORG, "namespace": namespace, "vector_class": "documents"},
    )
    r.raise_for_status()
    block: dict[str, Any] = next(iter(r.json().get("classes") or []), {})
    scope: dict[str, Any] = next((s for s in block.get("scopes") or [] if s.get("scope") == ""), {})
    return {**scope, "vector_copy": block.get("vector_copy")}


def recorded_refusal(method: str, r: httpx.Response) -> bool:
    """Whether `knowledge.vector_search_set`'s refusal of `method` is one the leg records:
    an index past the memory budget or the org's share, or a namespace `ivf` is not set on."""
    reasons = IVF_REASONS if method == "ivf" else BUDGET_REASONS if method in fits.INDEXED else ()
    return r.status_code in (409, 422) and _detail(r).get("reason") in reasons


def method_leg(lad: Ladder, point: Point, method: str) -> dict[str, Any]:
    """Set `method`, wait for its index to serve, then the searches at each rate: client p50
    and p99, failures by code, the methods and tiers the answers name, ClickHouse CPU, rows,
    bytes and threads a search, and the state of the namespace's coded copy they read.
    `run_point` adds recall@10 against the exact method's answers. A refusal the design
    names (`recorded_refusal`, a build the budget held) is recorded as `refused`; any other
    refusal, a failed build and a rate no search answered are an `error`."""
    stores, ns = lad.stores, point.namespace
    leg = fits.leg_of(method)
    r = post(stores, "knowledge.vector_search_set", {"org": ORG, "namespace": ns, "method": method})
    if r.status_code != 200:
        why = f"{call_outcome(r)}: {r.text[:300]}"
        return lad.row(leg, point, **{"refused" if recorded_refusal(method, r) else "error": why})
    figures: dict[str, Any] = {}
    if method in fits.INDEXED:
        t0 = time.monotonic()
        while True:
            status = scope_status(stores, ns)
            if status.get("serving") == method and status.get("phase") == "ready":
                break
            phase = status.get("phase")
            waited = time.monotonic() - t0 > INDEX_WAIT_S
            if phase in ("failed", "held") or waited:
                why = f"{phase} {status.get('reason')} {status.get('detail')}"
                outcome = "refused" if phase == "held" else "error"
                return lad.row(
                    leg,
                    point,
                    status_after=status,
                    **{outcome: f"the index did not serve{' in time' if waited else ''}: {why}"},
                )
            time.sleep(POLL_S)
        figures.update(
            build_s=round(time.monotonic() - t0, 1),
            graph_bytes=status.get("memory_bytes"),
            graph_bytes_counted_by=status.get("memory_counted_by"),
            index_storage_bytes=status.get("storage_bytes"),
            budget_limit=status.get("budget_limit") or "",
            status_recall=status.get("recall"),
        )
    figures["copy"] = (scope_status(stores, ns).get("vector_copy") or {}).get("state")
    rates = []
    answers: dict[int, list[tuple[str, int]]] = {}
    for rate in RATES:
        prefix = f"ladder{lad.run_id}-{stores.authority[:2]}-{point.docs}-{method}-{int(rate)}"
        got = send_searches(stores, ns, rate, lad.seconds, prefix)
        for q, hits in got.hits.items():
            answers.setdefault(q, hits)
        rates.append(
            {
                "rate": rate,
                "sent": max(1, int(rate * lad.seconds)),
                "answered": len(got.lat),
                "failed": dict(got.failed),
                "p50_ms": round(_pct(got.lat, 0.50), 1),
                "p99_ms": round(_pct(got.lat, 0.99), 1),
                "vector_methods": dict(got.methods),
                "tiers": dict(got.tiers),
                "index_skipped": dict(got.skipped),
                **statement_costs(stores.ch, prefix),
            }
        )
    lad.answers.setdefault(ns, {})[method] = answers
    silent = [f"{x['rate']:g}/s" for x in rates if not x["answered"]]
    if silent:
        figures["error"] = f"no search answered at {', '.join(silent)}"
    return lad.row(leg, point, rates=rates, **figures)


def recall(
    exact: dict[int, list[tuple[str, int]]], got: dict[int, list[tuple[str, int]]]
) -> float | None:
    """Mean recall@10 of `got` against `exact` over the queries both answered."""
    shares = [
        len(set(got[q]) & set(hits)) / len(hits) for q, hits in exact.items() if hits and q in got
    ]
    return round(sum(shares) / len(shares), 4) if shares else None


def ingest_text(rng: random.Random, chunks: int) -> str:
    return "\n\n".join(query_text(rng, WORDS_PER_CHUNK) for _ in range(chunks))


def wal_bytes(stores: Stores) -> int:
    return int(stores.pg(lambda c: c.fetchval("SELECT wal_bytes FROM pg_stat_wal")))


def ingest_leg(lad: Ladder, point: Point) -> dict[str, Any]:
    """`knowledge.bulk_add` of new documents into the loaded namespace, `INGEST_BATCH` a
    call and `INGEST_IN_FLIGHT` calls at once: documents and chunk rows a second, the commit
    p99, and Postgres WAL bytes a document."""
    stores, ns, docs = lad.stores, point.namespace, lad.rung.ingest_docs

    def body(first: int) -> dict[str, Any]:
        rng = random.Random(f"{SEED}:ingest:{first}")
        entries = [
            {
                "source_uri": f"ladder/new{d}",
                "content": ingest_text(rng, chunk_count(10**12 + d)),
                "title": f"New {d}",
            }
            for d in range(first, min(docs, first + INGEST_BATCH))
        ]
        return {"org": ORG, "namespace": ns, "entries": entries}

    lat: list[float] = []
    failed: Counter[str] = Counter()
    wal0 = wal_bytes(stores) if stores.authority == "postgres" else 0

    async def drive() -> None:
        gate = asyncio.Semaphore(INGEST_IN_FLIGHT)
        async with httpx.AsyncClient(
            base_url=stores.base_url, timeout=600, headers=stores.tokens.ops
        ) as http:

            async def one(first: int) -> None:
                async with gate:
                    sent = await asyncio.to_thread(body, first)
                    t = time.perf_counter()
                    try:
                        r = await http.post("/v1/knowledge.bulk_add", json=sent)
                    except httpx.HTTPError as e:
                        failed[type(e).__name__] += 1
                        return
                    if r.status_code != 200:
                        failed[call_outcome(r)] += 1
                        return
                    lat.append((time.perf_counter() - t) * 1000)

            await asyncio.gather(*(one(first) for first in range(0, docs, INGEST_BATCH)))

    t0 = time.monotonic()
    asyncio.run(drive())
    acked_s = time.monotonic() - t0
    wal = wal_bytes(stores) - wal0 if stores.authority == "postgres" else None
    landed, landed_s = _landed(stores, ns, docs, t0)
    chunk_rows = int(
        stores.ch.query(
            f"SELECT count() FROM {stores.loom_db}.chunks WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND startsWith(source_uri, 'ladder/new')",
            parameters={"org": ORG, "ns": ns},
        ).result_rows[0][0]
    )
    short = landed < docs
    figures = {"error": f"{landed:,} of {docs:,} documents landed"} if short else {}
    return lad.row(
        "ingest",
        point,
        **figures,
        documents=docs,
        failed=dict(failed),
        # An acked call is not a rate until every document lands.
        docs_per_s=round(docs / acked_s, 1) if not short and not failed else None,
        commit_p99_ms=round(_pct(lat, 0.99), 1),
        commit_p50_ms=round(_pct(lat, 0.50), 1),
        documents_landed=landed,
        chunk_rows=chunk_rows,
        chunk_rows_per_s=round(chunk_rows / landed_s, 1) if landed_s else None,
        wal_bytes_per_doc=round(wal / docs) if wal is not None else None,
    )


def _landed(
    stores: Stores, ns: str, docs: int, t0: float, wait_s: float = 1800
) -> tuple[int, float]:
    """The new documents ClickHouse holds once their publication settles, and the seconds
    from the first call until it did."""
    sql = (
        f"SELECT count() FROM {stores.loom_db}.documents FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND startsWith(source_uri, 'ladder/new') "
        "AND superseded_at IS NULL"
    )
    while True:
        n = int(stores.ch.query(sql, parameters={"org": ORG, "ns": ns}).result_rows[0][0])
        if n >= docs or time.monotonic() - t0 > wait_s:
            return n, round(time.monotonic() - t0, 1)
        time.sleep(1)


def knowledge_tables() -> tuple[str, ...]:
    """The ClickHouse tables of the documents and their chunks, without the database: the
    documents, the chunks, the coded copy and every document graph table, any of which
    may hold a namespace's index."""
    from server.core.vectors.index.classes import graph_tables

    graphs = tuple(t.removeprefix("loom.") for t in graph_tables("documents"))
    return ("documents", "chunks", "chunk_ivf", *graphs)


def store_bytes(stores: Stores, namespace: str, *, final: bool) -> dict[str, Any]:
    """The stores' bytes, read while they hold `namespace` alone (`postgres-bytes` runs with
    `namespace-erasure`): Postgres's document heads (heap, TOAST and indexes) a head, with
    the percentiles of one head's size, its deliveries and published copies; ClickHouse's
    documents a document and chunk tables a chunk row. The rows an earlier point's erasure
    masked go first: a local rung merges each table whole (`final`); a hosted rung, whose
    merge of a whole table could outlast the run, applies the masks of the parts that hold
    them, which are the earlier point's."""
    db = stores.loom_db
    out: dict[str, Any] = {}
    tables = knowledge_tables()
    if final:
        for table in tables:
            stores.ch.command(f"OPTIMIZE TABLE {db}.{table} FINAL", settings={"alter_sync": 2})
    else:
        masked = stores.ch.query(
            f"SELECT DISTINCT table FROM system.parts WHERE database = '{db}' AND active "
            f"AND has_lightweight_delete AND table IN {tables}"
        ).result_rows
        for (table,) in masked:
            stores.ch.command(
                f"ALTER TABLE {db}.{table} APPLY DELETED MASK", settings={"mutations_sync": 2}
            )
    parts = dict(
        stores.ch.query(
            f"SELECT table, sum(bytes_on_disk) FROM system.parts WHERE database = '{db}' "
            f"AND active AND table IN {tables} GROUP BY table"
        ).result_rows
    )
    counts = {
        table: int(
            stores.ch.query(
                f"SELECT count() FROM {db}.{table} WHERE org = {{org:String}} "
                "AND namespace = {ns:String}",
                parameters={"org": ORG, "ns": namespace},
            ).result_rows[0][0]
        )
        for table in ("documents", "chunks")
    }
    chunk_bytes = sum(int(parts.get(t, 0)) for t in tables if t != "documents")
    out["clickhouse_bytes"] = {t: int(v) for t, v in parts.items()}
    out["clickhouse_bytes_per_doc"] = round(
        int(parts.get("documents", 0)) / max(1, counts["documents"])
    )
    out["clickhouse_bytes_per_chunk"] = round(chunk_bytes / max(1, counts["chunks"]))
    if stores.authority != "postgres":
        return out

    async def sizes(c: Any) -> dict[str, Any]:
        got: dict[str, Any] = {}
        for table in ("knowledge_heads", "knowledge_deliveries", "knowledge_published"):
            heap, toast, idx = await c.fetchrow(
                "SELECT coalesce(sum(pg_relation_size(x.oid)), 0)::bigint, "
                "coalesce(sum(pg_total_relation_size(x.reltoastrelid)), 0)::bigint, "
                "coalesce(sum(pg_indexes_size(x.oid)), 0)::bigint FROM pg_class x "
                "WHERE x.relkind IN ('r', 'p') AND x.oid IN "
                "(SELECT $1::regclass UNION SELECT relid FROM pg_partition_tree($1::regclass))",
                f"loom.{table}",
            )
            got[table] = {
                "heap": heap,
                "toast": toast,
                "indexes": idx,
                "rows": await c.fetchval(
                    f"SELECT count(*) FROM loom.{table} WHERE org = $1 AND namespace = $2",
                    ORG,
                    namespace,
                ),
            }
        heads = got["knowledge_heads"]
        got["head_bytes"] = round(
            (heads["heap"] + heads["toast"] + heads["indexes"]) / max(1, heads["rows"])
        )
        # A sample of about 100,000 heads: one head's stored size, row and key columns.
        pct = min(100.0, 100.0 * 100_000 / max(1, heads["rows"]))
        p = await c.fetchrow(
            "SELECT percentile_cont(ARRAY[0.5, 0.9, 0.99, 1.0]) "
            "WITHIN GROUP (ORDER BY pg_column_size(h.*)) "
            f"FROM loom.knowledge_heads h TABLESAMPLE SYSTEM ({pct}) "
            "WHERE org = $1 AND namespace = $2",
            ORG,
            namespace,
        )
        got["head_size_percentiles"] = dict(
            zip(("p50", "p90", "p99", "max"), [round(x) for x in p[0] or []], strict=False)
        )
        return got

    out.update(stores.pg(sizes))
    return out


def bytes_leg(lad: Ladder, point: Point, at_rest: dict[str, Any]) -> dict[str, Any]:
    after = store_bytes(lad.stores, point.namespace, final=not lad.rung.hosted)
    return lad.row("postgres-bytes", point, at_rest=at_rest, after_ingest=after)


def erasure_leg(lad: Ladder, point: Point) -> dict[str, Any]:
    """The erasure of the point's namespace: seconds to `completed`, the saga's residue and
    census in both stores, and the rows each store still holds there by the harness's own
    count."""
    stores, ns = lad.stores, point.namespace
    body = {
        "org": ORG,
        "scope_type": "namespace",
        "scope_value": ns,
        "requester": "ladder@bench.example",
    }
    t0 = time.monotonic()
    r = post(stores, "erasure.request", body)
    if r.status_code != 200:
        return lad.row("namespace-erasure", point, error=f"{call_outcome(r)}: {r.text[:300]}")
    answer = r.json()
    status: dict[str, Any] = {}
    while time.monotonic() - t0 < 4 * 3600:
        got = post(stores, "erasure.status", {"erasure_id": answer.get("erasure_id")})
        if got.status_code == 200:
            status = got.json()
            if status.get("status") in ("completed", "failed"):
                break
        elif got.status_code != 503:  # a store that is briefly unavailable is read again
            error = f"erasure.status answered {call_outcome(got)}: {got.text[:300]}"
            return lad.row("namespace-erasure", point, error=error)
        time.sleep(POLL_S)
    seconds = round(time.monotonic() - t0, 1)
    census, residue = status.get("census") or {}, status.get("residue") or {}
    steps = {x["step"]: x["rows_affected"] for x in answer.get("steps") or []}
    if status.get("counts_withheld"):
        census, residue, steps = ledger_figures(stores, str(answer.get("erasure_id")))
    return lad.row(
        "namespace-erasure",
        point,
        seconds=seconds,
        status=status.get("status"),
        failure_reason=status.get("failure_reason"),
        residue={**residue, **own_residue(stores, ns)},
        census_tables=len(census),
        verified=status.get("verified_at") is not None,
        steps=steps,
    )


def ledger_figures(
    stores: Stores, erasure_id: str
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """The census, the residue (each store the last census found rows in, kept also when
    a store went uncounted and the census is not) and each step's rows of an erasure as
    the stored rows keep them, its ledger row and its `erasure.completed` audit row: the
    harness's token is answered a namespace erasure's receipt without its counts
    (`counts_withheld`)."""
    db, ch = stores.loom_db, stores.ch
    [(census, residue)] = ch.query(
        f"SELECT argMax(census, version), argMax(residue, version) FROM {db}.erasure_requests"
        " WHERE id = {id:UUID}",
        parameters={"id": erasure_id},
    ).result_rows
    audited = ch.query(
        f"SELECT JSONExtractRaw(subject, 'steps') FROM {db}.audit_log"
        " WHERE request_id = {id:String} AND event_type = 'erasure.completed'"
        " AND JSONHas(subject, 'steps')",
        parameters={"id": erasure_id},
    ).result_rows
    steps = {s["step"]: s["rows_affected"] for s in json.loads(audited[0][0])} if audited else {}
    left = {str(t): int(n) for t, n in json.loads(residue or "{}").items() if n}
    return dict(json.loads(census or "{}")), left, steps


def own_residue(stores: Stores, namespace: str | None) -> dict[str, int]:
    """The rows of the org (or its namespace) the harness still finds in the knowledge
    tables of both stores."""
    db = stores.loom_db
    scope = "org = {org:String}" + (" AND namespace = {ns:String}" if namespace else "")
    out: dict[str, int] = {}
    for table in knowledge_tables():
        out[table] = int(
            stores.ch.query(
                f"SELECT count() FROM {db}.{table} WHERE {scope}",
                parameters={"org": ORG, "ns": namespace or ""},
            ).result_rows[0][0]
        )
    if stores.authority == "postgres":

        async def heads(c: Any) -> dict[str, int]:
            got = {}
            for table in ("knowledge_heads", "knowledge_deliveries", "knowledge_published"):
                where = "org = $1" + (" AND namespace = $2" if namespace else "")
                args = (ORG, namespace) if namespace else (ORG,)
                got[f"pg:{table}"] = int(
                    await c.fetchval(f"SELECT count(*) FROM loom.{table} WHERE {where}", *args)
                )
            return got

        out.update(stores.pg(heads))
    return out


def org_residue(stores: Stores) -> dict[str, int]:
    """The org's rows in every org-keyed table of both stores but those the deletion keeps
    (`server/erasure/store/org_scope.py`)."""
    from server.erasure.store.org_scope import ORG_KEPT, PG_ORG_KEPT

    db = stores.loom_db
    tables = [
        t
        for (t,) in stores.ch.query(
            f"SELECT c.table FROM system.columns c JOIN system.tables t ON t.database = c.database "
            f"AND t.name = c.table WHERE c.database = '{db}' AND c.name = 'org' "
            "AND t.engine NOT IN ('View', 'MaterializedView', 'Distributed', 'Dictionary')"
        ).result_rows
    ]
    out: dict[str, int] = {}
    for t in tables:
        if f"loom.{t}" in ORG_KEPT:
            continue
        n = int(
            stores.ch.query(
                f"SELECT count() FROM {db}.{t} WHERE org = {{org:String}}", parameters={"org": ORG}
            ).result_rows[0][0]
        )
        if n:
            out[t] = n
    if stores.authority == "postgres":

        async def pg_rows(c: Any) -> dict[str, int]:
            got = {}
            for (t,) in await c.fetch(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'org' "
                "AND NOT a.attisdropped WHERE n.nspname = 'loom' AND c.relkind IN ('r', 'p') "
                "AND NOT c.relispartition"
            ):
                if f"loom.{t}" in PG_ORG_KEPT:
                    continue
                n = int(await c.fetchval(f"SELECT count(*) FROM loom.{t} WHERE org = $1", ORG))
                if n:
                    got[f"pg:{t}"] = n
            return got

        out.update(stores.pg(pg_rows))
    return out


NOT_RUN = (
    "org.delete needs an org directory, which a Postgres deployment has only on the first "
    "cell of a router (LOOM_CELL)"
)


class OrgRefused(RuntimeError):
    """An `org.*` op's refusal, with its status."""

    def __init__(self, op: str, r: httpx.Response) -> None:
        super().__init__(f"{op} of {ORG} answered {call_outcome(r)}: {r.text[:300]}")
        self.status = r.status_code


def org_row(stores: Stores) -> dict[str, Any] | None:
    """The org's directory row, created where it has none; None where the deployment has
    no org directory (the Postgres authority with no router: every `org.*` answers 503).
    Raises OrgRefused on any other refusal."""
    got = post(stores, "org.get", {"name": ORG})
    if got.status_code == 404:
        got = post(stores, "org.create", {"name": ORG})
    no_directory = got.status_code == 503 and _error_code(got) == NO_DIRECTORY
    if stores.authority == "postgres" and no_directory:
        return None
    if got.status_code != 200:
        raise OrgRefused("org.get", got)
    row: dict[str, Any] = got.json()
    return row


def prepare_org(stores: Stores, namespace: str) -> bool:
    """Make the org ready before any of its rows is written: in the deployment's org
    directory where it has one, then named once with its own token, which places it on a
    cell (a cell's Postgres refuses a row of an org the cell does not hold). Whether the
    deployment has the directory, which `org-deletion` needs."""
    try:
        row = org_row(stores)
    except OrgRefused as e:
        if e.status not in (401, 403):
            raise SystemExit(str(e)) from e
        if not stores.tokens.on:
            raise SystemExit(f"{e}: the org ops need a server with auth on") from e
        raise SystemExit(
            f"{e}: the server refused the harness's token; give its LOOM_JWT_SECRET, and "
            "its LOOM_JWT_ISSUER and LOOM_JWT_AUDIENCE where they are not the defaults, in --env"
        ) from e
    if row is not None and row.get("state") != "active":
        raise SystemExit(
            f"the org {ORG} is {row.get('state')}: a rung deletes its org, so run on stores "
            "where it was never deleted"
        )
    scope_status(stores, namespace)
    return row is not None


# The longest wait a rung accepts before its org deletion erases anything: the service is
# paid for all of it.
STOP_WAIT_LIMIT_S = 3600
# How long the leg reads a deletion past the job's own bounds on it.
DELETION_WORK_S = 6 * 3600
# A pass's span is on Loom's clock and the deletion record's on the store's: a second of
# slack between them, far less than the job's interval.
CLOCK_SLACK_MS = 1000
_RECORD = ("step", "d_s", "final_sums", "stop_ms", "done_ms", "age_s")


def deletion_record(stores: Stores) -> dict[str, Any] | None:
    """The org_delete job's record of the org's deletion, Postgres's under the Postgres
    authority (a cell's) and ClickHouse's under the ClickHouse one: its step, its stop
    bound `d_s`, the meter totals it kept, its start and completion in Unix milliseconds,
    and `age_s`, the seconds since its start on the store's clock. None before the job
    reads the org."""
    if stores.authority == "postgres":
        row = stores.pg(
            lambda c: c.fetchrow(
                "SELECT step, d_s, final_sums::text AS final_sums, "
                "(extract(epoch FROM stop_from) * 1000)::bigint AS stop_ms, "
                "(extract(epoch FROM completed_at) * 1000)::bigint AS done_ms, "
                "extract(epoch FROM clock_timestamp() - stop_from)::float8 AS age_s "
                "FROM loom.org_deletions WHERE org = $1",
                ORG,
            )
        )
        got = {k: row[k] for k in _RECORD} if row else None
    else:
        rows = stores.ch.query(
            "SELECT step, d_s, final_sums, toUnixTimestamp64Milli(stop_from), "
            "toUnixTimestamp64Milli(completed_at), "
            "(toUnixTimestamp64Milli(now64(3)) - toUnixTimestamp64Milli(stop_from)) / 1000 "
            f"FROM {stores.loom_db}.org_deletions FINAL WHERE org = {{org:String}}",
            parameters={"org": ORG},
        ).result_rows
        got = dict(zip(_RECORD, rows[0], strict=True)) if rows else None
    if got is not None:
        got["final_sums"] = json.loads(got["final_sums"]) if got["final_sums"] else None
    return got


def covered_s(spans: Sequence[tuple[int, int]]) -> float:
    """The seconds the millisecond spans `(start, end)` cover, each moment once."""
    total, reached = 0, None
    for start, end in sorted(spans):
        if reached is None or start > reached:
            total, reached = total + end - start, end
        elif end > reached:
            total, reached = total + end - reached, end
    return round(total / 1000, 1)


def deletion_work(stores: Stores, record: dict[str, Any]) -> dict[str, Any] | None:
    """The seconds the org_delete job worked on the deletion: the union of the spans of its
    passes from the one that started the record to the one that completed it
    (`worker_status`) and the MutatePart spans of the tables it deleted from (`part_log`),
    each moment once. Returns those seconds, the passes and the seconds outside them; None
    when the completing pass's status row is never written (`status_store.flush` drops a
    row it fails to write)."""
    from server.workers.status_store import FLUSH_INTERVAL_S

    window = {
        "stop": record["stop_ms"] - CLOCK_SLACK_MS,
        "done": record["done_ms"] + CLOCK_SLACK_MS,
        "db": stores.loom_db,
    }
    passes_sql = (
        "SELECT toUnixTimestamp64Milli(pass_started), toUnixTimestamp64Milli(pass_finished) "
        f"FROM {stores.loom_db}.worker_status FINAL WHERE worker = 'org_delete' "
        "AND toUnixTimestamp64Milli(pass_finished) >= {stop:Int64} "
        "AND toUnixTimestamp64Milli(pass_started) <= {done:Int64}"
    )
    # The row is written at the first flush after the pass ends, or never.
    ends = time.monotonic() + 2 * FLUSH_INTERVAL_S
    while True:
        got = stores.ch.query(passes_sql, parameters=window).result_rows
        passes = [(int(a), int(b)) for a, b in got]
        if any(end >= record["done_ms"] - CLOCK_SLACK_MS for _, end in passes):
            break
        if time.monotonic() > ends:
            return None
        time.sleep(POLL_S)
    # The harness's org is the only one in its stores: the parts mutated are its deletion's.
    mutated = stores.ch.query(
        "SELECT toUnixTimestamp64Milli(event_time_microseconds) - duration_ms, "
        "toUnixTimestamp64Milli(event_time_microseconds) "
        f"FROM {system_log(stores.ch, 'part_log')} WHERE event_type = 'MutatePart' "
        "AND database = {db:String} "
        "AND event_date >= toDate(fromUnixTimestamp64Milli({stop:Int64})) "
        "AND toUnixTimestamp64Milli(event_time_microseconds) BETWEEN {stop:Int64} AND {done:Int64} "
        "AND table IN (SELECT table FROM system.mutations WHERE database = {db:String} "
        "AND position(command, 'loom.org_delete') > 0)",
        parameters=window,
    ).result_rows
    seconds = covered_s([*passes, *((int(a), int(b)) for a, b in mutated)])
    return {
        "seconds": seconds,
        "passes": len(passes),
        "outside_passes_s": round(seconds - covered_s(passes), 1),
    }


def deletion_leg(lad: Ladder, point: Point) -> dict[str, Any]:
    """The deletion of the org, which holds the point's namespace loaded again: suspended,
    deleted at once, and read until the org_delete job's record of it completes or the job
    gives up on it, within the job's own bounds (`server/erasure/app/org_delete.py`) and
    `DELETION_WORK_S` more, or an error once the record names a stop wait past
    STOP_WAIT_LIMIT_S. The row holds `seconds`, the time the job worked on it
    (`deletion_work`); `wall_s`, from `org.delete` to the end of the read; `stop_wait_s`,
    the stop wait its record names; and the org's rows left in both stores."""
    from server.erasure.store.org_deletions import DONE, STUCK

    stores = lad.stores
    try:
        row = org_row(stores)
    except OrgRefused as e:
        return lad.row("org-deletion", point, error=str(e))
    if row is None:
        return lad.row("org-deletion", point, error=f"the org directory went away: {NOT_RUN}")
    if row.get("state") == "active":
        upd = post(
            stores, "org.update", {"name": ORG, "version": row["version"], "state": "suspended"}
        )
        if upd.status_code != 200:
            error = f"org.update answered {call_outcome(upd)}: {upd.text[:300]}"
            return lad.row("org-deletion", point, error=error)
    t0 = time.monotonic()
    r = post(
        stores,
        "org.delete",
        {"name": ORG, "immediate": True, "reason": "the documents scale ladder"},
    )
    if r.status_code != 200:
        error = f"org.delete answered {call_outcome(r)}: {r.text[:300]}"
        return lad.row("org-deletion", point, error=error)
    stale_s = float(server_setting(stores.env, "jwt_revocation_max_stale_seconds"))
    every_s = float(server_setting(stores.env, "org_delete_interval_seconds"))
    record = None
    ends = t0 + 2 * every_s
    while time.monotonic() < ends:
        time.sleep(POLL_S * 6)
        record = deletion_record(stores)
        if record is None:
            continue
        if record["done_ms"] is not None or record["step"] == STUCK:
            break  # done, cancelled or given up
        if stale_s + record["d_s"] > STOP_WAIT_LIMIT_S:
            # the job's own D, past what check_stop_wait could see before the loads
            error = (
                f"the org_delete job waits {stale_s + record['d_s']:,.0f} s before it erases "
                f"anything, past {STOP_WAIT_LIMIT_S:,} s: start the workers as "
                "documents_scale_ladder_local.server_env does"
            )
            wall_s = round(time.monotonic() - t0, 1)
            return lad.row("org-deletion", point, error=error, wall_s=wall_s)
        started = time.monotonic() - record["age_s"]
        ends = started + stale_s + record["d_s"] + 2 * every_s + DELETION_WORK_S
    wall_s = round(time.monotonic() - t0, 1)
    if record is None:
        return lad.row("org-deletion", point, status="not recorded", wall_s=wall_s)
    done = record["step"] == DONE
    work: dict[str, Any] = {}
    if done:
        work = deletion_work(stores, record) or {
            "error": "the status row of the org_delete pass that completed it was not written"
        }
    return lad.row(
        "org-deletion",
        point,
        **work,
        status="completed" if done else record["step"],
        wall_s=wall_s,
        stop_wait_s=round(stale_s + record["d_s"], 1),
        residue=org_residue(stores),
        final_sums=record["final_sums"],
    )


# --- the rung -----------------------------------------------------------------------------


def run_point(lad: Ladder, point: Point, legs: Sequence[str]) -> None:
    final = not lad.rung.hosted
    loaded = load(lad.stores, point, lad.guard, final=final)
    lad.keep(lad.row("load", point, **loaded))
    check_served(lad.stores, point.namespace, loaded["chunk_rows"])
    at_rest = store_bytes(lad.stores, point.namespace, final=final)
    measured = [
        lad.keep(method_leg(lad, point, METHOD_OF[leg])) for leg in METHOD_LEGS if leg in legs
    ]
    found = lad.answers.get(point.namespace, {})
    for row in measured:
        method = METHOD_OF[row["leg"]]
        if method != "exact" and "rates" in row:
            row["recall_at_10"] = recall(found.get("exact", {}), found.get(method, {}))
    _save(lad.out, lad.result)
    post(
        lad.stores,
        "knowledge.vector_search_set",
        {"org": ORG, "namespace": point.namespace, "method": "default"},
    )
    if "ingest" in legs:
        lad.keep(ingest_leg(lad, point))
    if "postgres-bytes" in legs:
        lad.keep(bytes_leg(lad, point, at_rest))
    if "namespace-erasure" in legs:
        lad.keep(erasure_leg(lad, point))


def run_rung(lad: Ladder, legs: Sequence[str]) -> None:
    points = lad.rung.points
    directory = prepare_org(lad.stores, points[0].namespace)
    allow_rates(lad.stores, [p.namespace for p in points])
    for point in points:
        run_point(lad, point, legs)
    if "org-deletion" not in legs:
        return
    if not directory:
        # Known before the reload: the largest point is not loaded again for nothing.
        lad.keep(lad.row("org-deletion", points[-1], not_run=NOT_RUN))
        return
    loaded = load(lad.stores, points[-1], lad.guard, final=not lad.rung.hosted)
    lad.keep(lad.row("load", points[-1], reload=True, **loaded))
    lad.keep(deletion_leg(lad, points[-1]))


def describe(f: fits.Fit) -> str:
    """One line of a fit: its exponent, interval, residual, target value, bar and flag."""
    ci = f.ci95 or (math.nan, math.nan)
    target = "past a float" if f.at_target is None else f"{f.at_target:,.4g}"
    line = (
        f"{f.figure}: b {f.b} [{ci[0]}, {ci[1]}] (largest residual {f.max_residual}), "
        f"{target} at the target"
    )
    if f.crosses_bar_at:
        line += f", crosses its bar at {f.crosses_bar_at:,.3g}"
    return line + (f"; FLAG {f.flag}" if f.flag else "")


def measured_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["leg"] != "load"]


def earlier_pools(
    rows: Sequence[dict[str, Any]], before: Sequence[dict[str, Any]]
) -> dict[fits.Pool, list[dict[str, Any]]]:
    """The earlier rungs' rows each pool of figures (`documents_scale_fit.Pool`) takes
    beside `rows`: every rung's for a size, which no hardware moves, and for a time only a
    hosted rung's on the service size of `rows`, since a shared host's times and another
    service's lie on no one line with them."""
    services = [r.get("service") for r in rows]
    return {
        "size": list(before),
        "time": [r for r in before if RUNGS[r["rung"]].hosted and r.get("service") in services],
    }


def conclude(
    result: dict[str, Any], rung: Rung, legs: Sequence[str], earlier: Sequence[dict[str, Any]]
) -> int:
    """Fit every figure of each authority, judge the rung, and print both: the failed
    verdicts. `earlier`: the rows of the earlier rungs' outputs (`--predictions`): the
    judged fits pool the points of the rows each figure's pool takes (`earlier_pools`),
    and the fits of those rows alone predict this rung's points."""
    rows = measured_rows(result["rows"])
    before = measured_rows(earlier)
    authorities = sorted({r["authority"] for r in rows})
    own = {a: fits.figures(dict.fromkeys(fits.POOLS, rows), a) for a in authorities}
    pools = {
        a: earlier_pools([r for r in rows if r["authority"] == a], before) for a in authorities
    }
    judged = own
    if before:
        judged = {
            a: fits.figures({p: [*taken, *rows] for p, taken in pools[a].items()}, a)
            for a in authorities
        }
    checks = fits.verdicts(
        rung.name, rows, judged, legs=legs, hosted=rung.hosted, points=len(rung.points)
    )
    result["fits"] = {a: fits.as_json(f) for a, f in own.items()}
    if before:
        for a in authorities:
            checks += fits.predictions(fits.figures(pools[a], a), own[a])
        result["pooled_fits"] = {a: fits.as_json(f) for a, f in judged.items()}
    result["verdicts"] = [vars(c) for c in checks]
    for a, fs in judged.items():
        for f in fs:
            if f.status == "fit":
                print(f"{a} {describe(f)}", flush=True)
    failed = [c for c in checks if c.verdict == "fail"]
    for c in checks:
        print(f"{c.verdict.upper()} {c.criterion}{f': {c.detail}' if c.detail else ''}", flush=True)
    return len(failed)


# --- the command --------------------------------------------------------------------------


def with_chunks(rung: Rung, chunks: str) -> Rung:
    """`rung` with each point's chunk rows replaced by the comma-separated `chunks`."""
    counts = [int(float(c)) for c in chunks.split(",")]
    if len(counts) != len(rung.points):
        raise SystemExit(
            f"--chunks names {len(counts)} counts for the {len(rung.points)} points of {rung.name}"
        )
    return replace(
        rung, points=tuple(Point(p.docs, c) for p, c in zip(rung.points, counts, strict=True))
    )


def server_settings(stores: Stores, *, require_vectors_in_copy: bool = False) -> dict[str, Any]:
    """The server's build, authority and embedder, refused unless they are the run's."""
    health = httpx.get(f"{stores.base_url}/v1/health", timeout=30).json()
    settings = {
        "build": health.get("build_commit"),
        "storage_authority": health.get("storage_authority"),
        "embedding_model": health.get("embedding_model"),
        "embedding_dim": health.get("embedding_dim_configured"),
    }
    if (settings["embedding_model"], settings["embedding_dim"]) != (EMBED_MODEL, EMBED_DIM):
        raise SystemExit(
            f"{stores.base_url} embeds with {settings['embedding_model']} at "
            f"{settings['embedding_dim']}: start it with {EMBED_MODEL}"
        )
    if settings["storage_authority"] != stores.authority:
        raise SystemExit(
            f"{stores.base_url} runs the {settings['storage_authority']} authority, not "
            f"{stores.authority}: give each authority its own --env"
        )
    if require_vectors_in_copy:
        check_vectors_in_copy(stores, health)
    return settings


def check_vectors_in_copy(stores: Stores, health: dict[str, Any]) -> None:
    """Refuse unless the stores' ledger records `VECTORS_IN_COPY_MIGRATION` and the
    server's build carries it: the load stores each chunk with its vector in its copy
    row alone (`stored_chunk_columns`)."""
    from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION

    ledger = (
        "SELECT countIf(endsWith(filename, '_chunk_vectors_in_copy.sql')), "
        f"uniqExact(filename) FROM {stores.loom_db}._migrations FINAL"
    )
    recorded, total = stores.ch.query(ledger).result_rows[0]
    if not int(recorded):
        raise SystemExit(
            f"the database of {stores.base_url} has not applied migration "
            f"{VECTORS_IN_COPY_MIGRATION} (chunk_vectors_in_copy.sql), and the load stores "
            "each chunk as a server that applied it does, its vector in its copy row alone: "
            "run the rung against a server whose build applied it"
        )

    schema = health.get("schema")
    # Health caches the schema. Its three disjoint counts must account for the
    # entire append-only ledger, including the migration just observed.
    if not isinstance(schema, dict):
        schema = {}
    ledger_only = schema.get("ledger_only")
    applied = schema.get("applied")
    superseded = schema.get("superseded")
    if (
        "error" in schema
        or type(applied) is not int
        or applied < 1
        or type(superseded) is not int
        or superseded < 0
        or not isinstance(ledger_only, list)
        or applied + superseded + len(ledger_only) != int(total)
        or any(
            not isinstance(filename, str) or filename.endswith("_chunk_vectors_in_copy.sql")
            for filename in ledger_only
        )
    ):
        raise SystemExit(
            f"the server of {stores.base_url} (build_commit {health.get('build_commit')}) "
            f"does not report carrying migration {VECTORS_IN_COPY_MIGRATION} "
            "(chunk_vectors_in_copy.sql): run the rung against a compatible server"
        )


def check_stop_wait(stores: Stores) -> None:
    """Refuse a server whose org deletion would wait more than STOP_WAIT_LIMIT_S before it
    erases anything: its revocation staleness and D, which the org_delete job reads as the
    longest pass deadline of the enabled workers (`stop_bound_s`). The deadlines are those
    the last passes of each worker on every instance recorded within 7 days, as the job
    reads them: a worker yet to finish a pass is not seen, and the deletion leg ends when
    the job's record names a longer wait."""
    r = httpx.get(
        f"{stores.base_url}/v1/admin/workers.status", headers=stores.tokens.admin, timeout=60
    )
    r.raise_for_status()
    enabled = {name for name, w in r.json()["workers"].items() if w.get("enabled")}
    rows = stores.ch.query(
        "SELECT worker, max(d) FROM (SELECT worker, instance_label, "
        f"argMax(deadline_s, version) AS d FROM {stores.loom_db}.worker_status "
        "WHERE pass_started > now() - toIntervalDay(7) GROUP BY worker, instance_label) "
        "GROUP BY worker"
    ).result_rows
    deadlines = {name: float(d) for name, d in rows if name in enabled}
    stale_s = float(server_setting(stores.env, "jwt_revocation_max_stale_seconds"))
    d_s = max(deadlines.values(), default=0.0)
    if stale_s + d_s > STOP_WAIT_LIMIT_S:
        longest = ", ".join(sorted(n for n, d in deadlines.items() if d == d_s))
        raise SystemExit(
            f"{stores.base_url}: an org deletion would wait {stale_s + d_s:,.0f} s before it "
            f"erases anything, past {STOP_WAIT_LIMIT_S:,} s: the revocation staleness "
            f"({stale_s:,.0f} s) and the longest pass deadline of the workers on "
            f"({d_s:,.0f} s, {longest}); start the workers as "
            "documents_scale_ladder_local.server_env does"
        )


def run_on(
    stores: Stores,
    rung: Rung,
    args: argparse.Namespace,
    result: dict[str, Any],
    extra: dict[str, Any],
) -> None:
    # A rolling upgrade can route this health read to a different build than preflight.
    settings = {**server_settings(stores, require_vectors_in_copy=not args.local), **extra}
    guard = None if rung.hosted else Guard(args.disk_path)
    lad = Ladder(
        rung, stores, args.seconds, args.out, result, guard, settings, service_size(stores.ch)
    )
    try:
        run_rung(lad, args.leg or list(LEGS))
    finally:
        stores.ch.command(f"DROP DATABASE IF EXISTS {SCRATCH_DB} SYNC")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--rung", choices=tuple(RUNGS), required=True)
    p.add_argument("--leg", action="append", choices=LEGS, help="a leg to run; default: all")
    p.add_argument(
        "--chunks", help="the chunk rows of each point, comma-separated (a host short of disk)"
    )
    p.add_argument("--seconds", type=float, default=300, help="seconds at each search rate")
    p.add_argument(
        "--ingest-docs", type=int, help="documents the ingest leg writes; default: the rung's"
    )
    p.add_argument("--authority", action="append", choices=BOTH, help="default: the rung's")
    p.add_argument(
        "--local", action="store_true", help="start a stack of its own for each authority"
    )
    p.add_argument(
        "--env",
        action="append",
        metavar="[AUTHORITY=]PATH",
        help="without --local: the dotenv of an authority's stores and server "
        "(postgres=pg.env); a bare path serves every authority; default: .env",
    )
    p.add_argument(
        "--disk-path", default="/var/lib/docker", help="a local rung's disk the stores write to"
    )
    p.add_argument("--out", help="default: bench/out/documents_ladder/<rung>.json")
    p.add_argument(
        "--predictions",
        type=Path,
        action="append",
        help="an earlier rung's output, once each: its points pool with this rung's in the "
        "judged fits, and its fits predict this rung's points (H2 and H3 need them)",
    )
    p.add_argument(
        "--spend-approved", action="store_true", help="a hosted rung's spend is approved"
    )
    from bench.documents_scale_ladder_local import add_local_args

    add_local_args(p)
    args = p.parse_args(argv)
    rung = RUNGS[args.rung]
    if args.chunks:
        rung = with_chunks(rung, args.chunks)
    if args.ingest_docs:
        rung = replace(rung, ingest_docs=args.ingest_docs)
    if rung.hosted and (args.local or not args.spend_approved):
        raise SystemExit(
            f"{rung.name} runs on a hosted service and spends money: pass --spend-approved, "
            "without --local"
        )
    legs = args.leg or list(LEGS)
    if "postgres-bytes" in legs and "namespace-erasure" not in legs:
        raise SystemExit("postgres-bytes reads a point alone in the stores: add namespace-erasure")
    if rung.name in ("H2", "H3") and not args.predictions:
        raise SystemExit(
            f"{rung.name} tests the earlier rungs' fits and pools their points: pass their "
            "outputs with --predictions"
        )
    earlier = [r for path in args.predictions or [] for r in json.loads(path.read_text())["rows"]]
    authorities = tuple(args.authority or rung.authorities)
    args.out = args.out or f"bench/out/documents_ladder/{rung.name}.json"
    remote: dict[str, Stores] = {}
    if not args.local:
        envs = env_paths(args.env)
        remote = {a: remote_stores(env_for(envs, a), a) for a in authorities}
        for stores in remote.values():
            # every server is the run's before any spend
            server_settings(stores, require_vectors_in_copy=True)
            if rung.hosted and not service_size(stores.ch)["cpus"]:
                raise SystemExit(
                    f"the ClickHouse of {stores.base_url} publishes no CGroupMaxCPU, so its "
                    "rows could not tell its size from another service's: run it under a CPU "
                    "quota"
                )
            if "org-deletion" in legs:
                check_stop_wait(stores)
    if not rung.hosted:
        if not Path(args.disk_path).exists():
            args.disk_path = "/"
        Guard(args.disk_path).start(rung.points)
    result: dict[str, Any] = {
        "rung": rung.name,
        "points": [p.as_json() for p in rung.points],
        "host": {
            "cores": os.cpu_count(),
            "memory_gb": round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / GB),
        },
        "rows": [],
    }
    for authority in authorities:
        if args.local:
            from bench.documents_scale_ladder_local import LocalStack

            with LocalStack(authority, args) as stack:
                run_on(stack.stores(), rung, args, result, stack.settings)
        else:
            run_on(remote[authority], rung, args, result, {})
    failed = conclude(result, rung, legs, earlier)
    _save(args.out, result)
    print(f"--rung {rung.name}: {failed} verdicts failed; wrote {args.out}")
    return 1 if failed else 0


def env_paths(values: Sequence[str] | None) -> dict[str, str]:
    """`--env` by authority: `postgres=pg.env` for one, a bare path ('') for every other."""
    out = {}
    for value in values or [".env"]:
        name, sep, path = value.partition("=")
        if sep and name in BOTH:
            out[name] = path
        else:
            out[""] = value
    return out


def env_for(envs: dict[str, str], authority: str) -> str:
    path = envs.get(authority) or envs.get("")
    if path is None:
        raise SystemExit(f"no --env for the {authority} authority: pass {authority}=<path>")
    return path


def signed_bearer(env: dict[str, str], org: str, role: str) -> dict[str, str]:
    """The header of a `role` of `org` over every namespace, signed with the server's root
    secret (`env`'s LOOM_JWT_SECRET) as the kid `default`, which a server verifies unless
    its operator retired it, and naming the server's issuer and audience."""
    import jwt

    from server.auth.jwt import mint_token

    secret = env["LOOM_JWT_SECRET"]
    raw = mint_token(f"ladder-{role}", org, ["*"], [role], ttl_seconds=TOKEN_TTL_S, secret=secret)
    claims = jwt.decode(raw, secret, algorithms=["HS256"], options={"verify_aud": False})
    claims["iss"] = server_setting(env, "jwt_issuer")
    claims["aud"] = server_setting(env, "jwt_audience")
    token = jwt.encode(claims, secret, algorithm="HS256", headers={"kid": "default"})
    return {"Authorization": f"Bearer {token}"}


def server_tokens(base_url: str, env: dict[str, str]) -> Tokens:
    """None with auth off; else an admin of the org, for its ops, and a platform admin, for
    `org.*` and the admin routes, signed as the server's env says (`signed_bearer`)."""
    if not auth_on(base_url):
        return Tokens()
    if not env.get("LOOM_JWT_SECRET"):
        raise SystemExit(f"{base_url} has auth on: give its LOOM_JWT_SECRET in --env")
    return Tokens(
        ops=signed_bearer(env, ORG, "admin"), admin=signed_bearer(env, "*", "platform_admin")
    )


def env_file(path: str) -> dict[str, str]:
    """The settings of the dotenv at `path` alone. The server reads its own: a `LOOM_`
    variable of this shell laid over the file would point the harness at other stores
    than the server's."""
    from dotenv import dotenv_values

    if not Path(path).is_file():
        raise SystemExit(f"--env {path}: no such file")
    return {k: v for k, v in dotenv_values(path).items() if v is not None}


def remote_stores(env_path: str, authority: str) -> Stores:
    """The stores and server `env_path` names, refused unless they hold no other org's
    documents."""
    from bench.scale_load import ch_client

    env = env_file(env_path)
    base_url = env.get("LOOM_BASE_URL", "")
    if not base_url:
        raise SystemExit(f"no server: set LOOM_BASE_URL in {env_path}")
    ch = ch_client(env)
    db = env.get("LOOM_CH_DATABASE", "loom")
    other = ch.query(
        f"SELECT count() FROM {db}.documents WHERE org != {{org:String}}", parameters={"org": ORG}
    ).result_rows[0][0]
    if other:
        raise SystemExit(
            f"this ClickHouse holds {other} documents of other orgs: point the harness at "
            "stores of its own"
        )
    return Stores(
        ch,
        env.get("LOOM_PG_DSN", "") if authority == "postgres" else "",
        base_url,
        authority,
        db,
        server_tokens(base_url, env),
        env,
    )


if __name__ == "__main__":
    sys.exit(main())
