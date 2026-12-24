"""The documents scale ladder: one namespace a point, loaded straight into the stores at a
growing size, each leg measured through a running server, and every figure fit as a power
law of the axis that drives it (`bench/documents_scale_fit.py`).

A point holds `docs` documents, of which the first carry `chunks` chunk rows. A document's
chunk count is drawn from a log-normal with median 4 and mean 8 (p99 61), capped at
`knowledge_ingest_max_chunks`; a chunk is about 1.6 KB of Zipf text, as in
`documents_scale`. A chunk's vector is a seeded mixture of 4,096 clusters on the unit sphere
at 3,072 dimensions, generated inside ClickHouse from the chunk's address: each cluster's
centre is the fake embedder's vector of the cluster's text, and a member is its centre plus
noise, about 0.78 cosine away. A query is a cluster's text, which the server embeds to the
centre, so recall@10 of an approximate method is read against the exact method's answers to
the same queries. No provider is called: the server runs `fake-ngram-3072`.

Under the Postgres authority each document's head is generated in Postgres by the same
row-number functions (`INSERT … SELECT FROM generate_series`), in the slim shape a head
keeps (`server/knowledge/domain/document_heads.py`) and with no chunks recorded, as the
authority copy writes one (`server/cli/authority_mover.py`): a load makes no round trip a
row.

The rungs:

- `smoke`: 10^3 and 3×10^3 documents, both authorities, every leg, minutes.
- `L`: 10^5, 3×10^5 and 10^6 documents carrying 10^5, 3×10^5 and 10^6 chunk rows, both
  authorities, on a stack of its own (`--local`). `--chunks` lowers the chunk rows of a host
  whose free disk does not hold them: the disk guard says what it needs.
- `H1`: 10^5 and 10^6 documents with 8×10^5 and 8×10^6 chunk rows, both authorities.
- `H2`: 10^7 and 10^8 documents with as many chunk rows, the Postgres authority.
- `H3`: 10^9 documents with as many chunk rows, the Postgres authority, tested against H2's
  fits (`--predictions`).

The hosted rungs spend money: they run only with `--spend-approved`, against a server and
stores the operator started (`--env`), and the harness touches nothing but its own org and
its own scratch database.

The legs, in order, at each point: `postgres-bytes` at rest, `method-ivf` (whose build
completes the namespace's coded copy, which the other methods then read), `method-exact`,
`method-codes-first` and `method-hnsw` (each method set by `knowledge.vector_search_set`, an
index built and serving first, then one search a second and ten a second for `--seconds`
each), `ingest` (`knowledge.bulk_add` of `--ingest-docs` new documents), `postgres-bytes`
again, then `namespace-erasure`. Once every point ran, the largest is loaded again and
`org-deletion` deletes the org. The permission-filtered leg over a mirror is
`documents_scale --leg permissioned`, which measures the ClickHouse authority: it loads the
mirror's documents into ClickHouse alone, and the Postgres authority serves a document from
its head.

    PYTHONPATH=$PWD .venv/bin/python -m bench.documents_scale_ladder --rung smoke --local

Each row is written to `--out` as it is measured, with the rung, the point, the authority,
the settings it ran with, the ClickHouse version and the host's load. The fits and the
verdicts follow the last row. A failed verdict exits 1.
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
from bench.documents_scale import _WORD_SQL, VOCABULARY, WORDS_PER_CHUNK, query_text
from bench.scale_load import (
    BASE_TS,
    EMBED_DIM,
    EMBED_MODEL,
    MONTH_S,
    _detail,
    _error_code,
    _pct,
    _save,
    flush_logs,
    harness_env,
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
LEGS = (
    "postgres-bytes",
    "method-exact",
    "method-codes-first",
    "method-hnsw",
    "method-ivf",
    "ingest",
    "namespace-erasure",
    "org-deletion",
)
METHOD_OF = {fits.leg_of(m): m for m in fits.METHODS}
IVF = fits.leg_of("ivf")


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
    "H2": Rung("H2", (Point(10**7, 10**7), Point(10**8, 10**8)), ("postgres",), 10**5, True),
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
# Each loom.chunks column the load writes, from chunk `c` of document `d`, its `text` and
# its vector `vec`.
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
}


def chunk_rows_sql(first: int, count: int, db: str = SCRATCH_DB) -> str:
    """Every chunk of documents `first` to `first + count - 1`: `d`, `c`, its `text` and its
    vector `vec`, its cluster's centre plus noise, normalised."""
    return f"""
        SELECT d, c, text, arrayMap(x -> toBFloat16(x / nrm), raw) AS vec FROM (
            SELECT d, c, text, raw, sqrt(arraySum(arrayMap(y -> y * y, raw))) AS nrm FROM (
                SELECT g.d AS d, g.c AS c, g.text AS text,
                    arrayMap((v, j) -> v + {NOISE} *
                        (cityHash64('{SEED}', g.d, g.c, j) % 65536 / 65536 - 0.5),
                        z.v, range({EMBED_DIM})) AS raw
                FROM (
                    SELECT d, c, cityHash64('{SEED}', d, c) % {CLUSTERS} AS cluster,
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
    for col in ("format", "artifact_sha256", "parser", "coverage", "ingestion_id", "access_json"):
        fields[col] = "''"
    for col in ("hidden_visible_by", "protected_by", "protected_channel", "published_by"):
        fields[col] = "''"
    for col in ("author_kind", "evidence_class"):
        fields[col] = "''"
    for col in ("auto_anchors_off", "hidden_checked", "check_off"):
        fields[col] = "0"
    for col, default in label_scope.HEAD_COLUMNS.items():
        fields[col] = (
            "'[]'::jsonb" if isinstance(default, tuple) else repr(default).replace('"', "'")
        )
    # jsonb_build_object takes at most 100 arguments: two objects, joined.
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
# A chunk row's bytes, as the smoke rung measured them: 8.5 KB in loom.chunks (a
# 3,072-dimension BFloat16 vector and 1.6 KB of text), 6.6 KB in loom.chunk_ivf and 6.7 KB
# in loom.chunk_vectors once an hnsw graph is built, and loom.chunks again while its final
# merge rewrites it; and a document's, in both stores, also while they are rewritten.
CHUNK_PEAK_BYTES = 30_000
DOC_PEAK_BYTES = 3_000
DISK_STOP_GB = 35.0
MEMORY_STOP_GB = 8.0


def peak_bytes(point: Point) -> float:
    return point.chunks * CHUNK_PEAK_BYTES + point.docs * DOC_PEAK_BYTES


@dataclass
class Guard:
    """Refuses a run whose largest point does not fit the host's free disk with
    `DISK_STOP_GB` to spare, and stops a load once free disk or available memory falls below
    its floor. `statvfs` and `meminfo` are the host's, replaceable in a test."""

    path: str
    statvfs: Callable[[str], Any] = os.statvfs
    meminfo: Callable[[], float] = lambda: _available_memory_gb()

    def free_gb(self) -> float:
        st = self.statvfs(self.path)
        return st.f_bavail * st.f_frsize / GB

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
    """The run's clients: ClickHouse, the Postgres DSN under the Postgres authority, and the
    server under test."""

    ch: Any
    pg_dsn: str
    base_url: str
    authority: str
    loom_db: str = "loom"
    headers: dict[str, str] = field(default_factory=dict)

    def pg(self, fn: Callable[[Any], Any]) -> Any:
        import asyncpg

        async def go() -> Any:
            conn = await asyncpg.connect(self.pg_dsn)
            try:
                return await fn(conn)
            finally:
                await conn.close()

        return asyncio.run(go())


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
    ch: Any, table: str, columns: dict[str, str], rows: str, namespace: str, db: str
) -> None:
    ch.command(
        f"INSERT INTO {db}.{table} ({', '.join(columns)}) "
        f"SELECT {', '.join(columns.values())} FROM ({rows})",
        parameters={"org": ORG, "ns": namespace},
        settings={"max_block_size": 2048, "max_insert_threads": 2, "max_threads": 4},
    )


def load(stores: Stores, point: Point, guard: Guard, batch: int = 50_000) -> dict[str, Any]:
    """`point`'s documents (and heads under the Postgres authority) and chunk rows, then a
    merge: the seconds of each and the rows written."""
    ch, db, ns = stores.ch, stores.loom_db, point.namespace
    stage_centres(ch)
    out: dict[str, Any] = {}
    if stores.authority == "postgres":
        # An earlier point's erased heads leave dead tuples a measure of this point's bytes
        # would count: the tables start compact.
        for table in ("knowledge_heads", "knowledge_deliveries", "knowledge_published"):
            stores.pg(lambda c, t=table: c.execute(f"VACUUM FULL loom.{t}"))
    t0 = time.monotonic()
    for first in range(0, point.docs, batch):
        guard.check()
        rows = f"SELECT number AS d FROM numbers({first}, {min(batch, point.docs - first)})"
        _insert(ch, "documents", DOCUMENT_COLUMNS, rows, ns, db)
        if stores.authority == "postgres":
            last = min(point.docs, first + batch) - 1
            stores.pg(lambda c, a=first, b=last: c.execute(pg_heads_sql(), ORG, ns, a, b))
    out["documents_s"] = round(time.monotonic() - t0, 1)
    if stores.authority == "postgres":
        check_heads(stores, ns)
    t0 = time.monotonic()
    carriers = chunked_documents(ch, point.chunks)
    step = max(1, batch // 10)  # about 40,000 chunk rows an insert
    for first in range(0, carriers, step):
        guard.check()
        _insert(
            ch, "chunks", CHUNK_COLUMNS, chunk_rows_sql(first, min(step, carriers - first)), ns, db
        )
        print(
            f"  {ns}: chunks of {min(carriers, first + step):,}/{carriers:,} documents", flush=True
        )
    out["chunks_s"] = round(time.monotonic() - t0, 1)
    t0 = time.monotonic()
    for table in ("documents", "chunks"):
        guard.check()
        ch.command(f"OPTIMIZE TABLE {db}.{table} FINAL", settings={"alter_sync": 2})
    out["merge_s"] = round(time.monotonic() - t0, 1)
    out["chunk_rows"] = int(
        ch.query(
            f"SELECT count() FROM {db}.chunks WHERE org = {{org:String}} "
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


# --- requests -----------------------------------------------------------------------------


def post(stores: Stores, op: str, body: dict[str, Any], timeout: float = 300) -> httpx.Response:
    return httpx.post(
        f"{stores.base_url}/v1/{op}", json=body, headers=stores.headers, timeout=timeout
    )


def admin(stores: Stores, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{stores.base_url}/v1/admin/{op}", json=body, headers=stores.headers, timeout=60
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
            base_url=stores.base_url, timeout=120, headers=stores.headers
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
                    out.failed[refusal(r)] += 1
                    return
                out.lat.append((time.perf_counter() - t) * 1000)
                _note(out, i, r.json())

            skipped, _took = await open_loop(total, rate, MAX_IN_FLIGHT, one)
            if skipped:
                out.failed["not sent at the in-flight cap"] += skipped

    asyncio.run(drive())
    return out


def refusal(r: httpx.Response) -> str:
    """A refused call's status and code, and the bucket or reason that refused it."""
    detail = _detail(r)
    why = detail.get("tier") or detail.get("reason") or ""
    return f"{r.status_code}:{_error_code(r)}" + (f":{why}" if why else "")


def statement_costs(ch: Any, prefix: str) -> dict[str, Any]:
    """What each search's ClickHouse statements cost, from system.query_log by the request
    ids `<prefix>-<i>`: CPU, rows, bytes and the most threads one statement ran, a search's
    statements summed."""
    flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT splitByChar(' ', log_comment)[2] AS rid, "
        "sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']), "
        "sum(read_rows), sum(read_bytes), max(peak_threads_usage), count() "
        "FROM system.query_log WHERE type = 'QueryFinish' AND event_date >= yesterday() "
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
    }


# --- the legs -----------------------------------------------------------------------------


@dataclass
class Ladder:
    rung: Rung
    stores: Stores
    seconds: float
    out: str
    result: dict[str, Any]
    guard: Guard
    settings: dict[str, Any] = field(default_factory=dict)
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
            "clickhouse_version": ch.query("SELECT version()").result_rows[0][0],
            "host_load_1m": round(os.getloadavg()[0], 1),
            **figures,
        }

    def keep(self, row: dict[str, Any]) -> dict[str, Any]:
        self.result["rows"].append(row)
        _save(self.out, self.result)
        summary = {
            k: v for k, v in row.items() if k not in ("settings", "point", "rates", "status_after")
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
    block = next(iter(r.json().get("classes") or []), {})
    scope = next((s for s in block.get("scopes") or [] if s.get("scope") == ""), {})
    return {**scope, "vector_copy": block.get("vector_copy")}


def method_leg(lad: Ladder, point: Point, method: str) -> dict[str, Any]:
    """Set `method`, wait for its index to serve, then the searches at each rate: client p50
    and p99, failures by code, the methods and tiers the answers name, ClickHouse CPU, rows,
    bytes and threads a search, and the state of the namespace's coded copy they read.
    `run_point` adds recall@10 against the exact method's answers."""
    stores, ns = lad.stores, point.namespace
    leg = fits.leg_of(method)
    r = post(stores, "knowledge.vector_search_set", {"org": ORG, "namespace": ns, "method": method})
    if r.status_code != 200:
        return lad.row(
            leg, point, refused=f"{r.status_code}: {r.text[:300]}", refusal_recorded=True
        )
    figures: dict[str, Any] = {}
    if method in fits.INDEXED:
        t0 = time.monotonic()
        while True:
            status = scope_status(stores, ns)
            if status.get("serving") == method and status.get("phase") == "ready":
                break
            if status.get("phase") in ("failed", "held") or time.monotonic() - t0 > INDEX_WAIT_S:
                why = f"{status.get('phase')} {status.get('reason')} {status.get('detail')}"
                return lad.row(
                    leg,
                    point,
                    refused=f"the index did not serve: {why}",
                    refusal_recorded=True,
                    status_after=status,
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
    if method == "codes_first":
        # Hosted cells keep codes-first reads off (deploy/helm/loom/values-cell.yaml).
        figures["quantized_codes"] = lad.settings.get("vector_search_quantized_codes", True)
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
            base_url=stores.base_url, timeout=600, headers=stores.headers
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
                        failed[refusal(r)] += 1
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
    return lad.row(
        "ingest",
        point,
        documents=docs,
        failed=dict(failed),
        docs_per_s=round(docs / acked_s, 1) if not failed else None,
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


def store_bytes(stores: Stores, point: Point) -> dict[str, Any]:
    """The stores' bytes: Postgres's document heads (heap, TOAST and indexes) a head with
    the percentiles of one head's size, its deliveries and published copies; ClickHouse's
    documents a document and chunk tables a chunk row."""
    db = stores.loom_db
    out: dict[str, Any] = {}
    tables = ("documents", "chunks", "chunk_ivf", "chunk_vectors")
    # Merged, so the rows an earlier point's erasure masked are gone from the parts.
    for table in tables:
        stores.ch.command(f"OPTIMIZE TABLE {db}.{table} FINAL", settings={"alter_sync": 2})
    parts = dict(
        stores.ch.query(
            f"SELECT table, sum(bytes_on_disk) FROM system.parts WHERE database = '{db}' "
            f"AND active AND table IN {tables} GROUP BY table"
        ).result_rows
    )
    counts = dict(
        stores.ch.query(
            f"SELECT 'documents', count() FROM {db}.documents "
            f"UNION ALL SELECT 'chunks', count() FROM {db}.chunks"
        ).result_rows
    )
    chunk_bytes = sum(int(parts.get(t, 0)) for t in ("chunks", "chunk_ivf", "chunk_vectors"))
    out["clickhouse_bytes"] = {t: int(v) for t, v in parts.items()}
    out["clickhouse_bytes_per_doc"] = round(
        int(parts.get("documents", 0)) / max(1, counts.get("documents", 0))
    )
    out["clickhouse_bytes_per_chunk"] = round(chunk_bytes / max(1, counts.get("chunks", 0)))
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
                "rows": await c.fetchval(f"SELECT count(*) FROM loom.{table}"),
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
            f"FROM loom.knowledge_heads h TABLESAMPLE SYSTEM ({pct})"
        )
        got["head_size_percentiles"] = dict(
            zip(("p50", "p90", "p99", "max"), [round(x) for x in p[0] or []], strict=False)
        )
        return got

    out.update(stores.pg(sizes))
    return out


def bytes_leg(lad: Ladder, point: Point, at_rest: dict[str, Any]) -> dict[str, Any]:
    return lad.row(
        "postgres-bytes", point, at_rest=at_rest, after_ingest=store_bytes(lad.stores, point)
    )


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
        return lad.row("namespace-erasure", point, error=f"{r.status_code}: {r.text[:300]}")
    answer = r.json()
    status: dict[str, Any] = {}
    while time.monotonic() - t0 < 4 * 3600:
        status = post(stores, "erasure.status", {"erasure_id": answer.get("erasure_id")}).json()
        if status.get("status") in ("completed", "failed"):
            break
        time.sleep(POLL_S)
    seconds = round(time.monotonic() - t0, 1)
    return lad.row(
        "namespace-erasure",
        point,
        seconds=seconds,
        status=status.get("status"),
        failure_reason=status.get("failure_reason"),
        residue={**(status.get("residue") or {}), **own_residue(stores, ns)},
        census_tables=len(status.get("census") or {}),
        verified=status.get("verified_at") is not None,
        steps={x["step"]: x["rows_affected"] for x in answer.get("steps") or []},
    )


def own_residue(stores: Stores, namespace: str | None) -> dict[str, int]:
    """The rows of the org (or its namespace) the harness still finds in the knowledge
    tables of both stores."""
    db = stores.loom_db
    scope = "org = {org:String}" + (" AND namespace = {ns:String}" if namespace else "")
    out: dict[str, int] = {}
    for table in ("documents", "chunks", "chunk_ivf", "chunk_vectors"):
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


def deletion_leg(lad: Ladder, point: Point) -> dict[str, Any]:
    """The deletion of the org, which holds the point's namespace loaded again: suspended,
    deleted at once, and read until the org_delete job has deleted it; seconds from the
    delete, and the org's rows left in both stores."""
    stores = lad.stores
    got = post(stores, "org.get", {"name": ORG})
    if got.status_code == 404:
        got = post(stores, "org.create", {"name": ORG})
    if got.status_code != 200:
        return lad.row(
            "org-deletion", point, not_run=f"org.get answered {got.status_code}: {got.text[:300]}"
        )
    row = got.json()
    if row.get("state") == "active":
        upd = post(
            stores, "org.update", {"name": ORG, "version": row["version"], "state": "suspended"}
        )
        if upd.status_code != 200:
            return lad.row(
                "org-deletion",
                point,
                not_run=f"org.update answered {upd.status_code}: {upd.text[:300]}",
            )
    t0 = time.monotonic()
    r = post(
        stores,
        "org.delete",
        {"name": ORG, "immediate": True, "reason": "the documents scale ladder"},
    )
    if r.status_code != 200:
        return lad.row(
            "org-deletion", point, not_run=f"org.delete answered {r.status_code}: {r.text[:300]}"
        )
    state = r.json().get("state")
    while state != "deleted" and time.monotonic() - t0 < 6 * 3600:
        time.sleep(POLL_S * 6)
        state = post(stores, "org.get", {"name": ORG}).json().get("state")
    seconds = round(time.monotonic() - t0, 1)
    record = stores.ch.query(
        f"SELECT final_sums, completed_at FROM {stores.loom_db}.org_deletions FINAL "
        "WHERE org = {org:String}",
        parameters={"org": ORG},
    ).result_rows
    return lad.row(
        "org-deletion",
        point,
        seconds=seconds,
        status="completed" if state == "deleted" else state,
        residue=org_residue(stores),
        final_sums=json.loads(record[0][0]) if record and record[0][0] else None,
    )


# --- the rung -----------------------------------------------------------------------------


def run_point(lad: Ladder, point: Point, legs: Sequence[str]) -> None:
    lad.keep(lad.row("load", point, **load(lad.stores, point, lad.guard)))
    at_rest = store_bytes(lad.stores, point)
    # The `ivf` build completes the namespace's coded copy, which the server's back-fill
    # reaches only once it reads its order of namespaces again, daily: its leg runs first,
    # so the other methods read the copy a namespace has in steady state.
    measured = [
        lad.keep(method_leg(lad, point, METHOD_OF[leg]))
        for leg in sorted((leg for leg in legs if leg in METHOD_OF), key=lambda leg: leg != IVF)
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
    allow_rates(lad.stores, [p.namespace for p in lad.rung.points])
    for point in lad.rung.points:
        run_point(lad, point, legs)
    if "org-deletion" in legs:
        largest = lad.rung.points[-1]
        lad.keep(lad.row("load", largest, reload=True, **load(lad.stores, largest, lad.guard)))
        lad.keep(deletion_leg(lad, largest))


def describe(f: fits.Fit) -> str:
    """One line of a fit: its exponent, interval, residual, target value, bar and flag."""
    ci = f.ci95 or (math.nan, math.nan)
    line = (
        f"{f.figure}: b {f.b} [{ci[0]}, {ci[1]}] (largest residual {f.max_residual}), "
        f"{f.at_target:,.4g} at the target"
    )
    if f.crosses_bar_at:
        line += f", crosses its bar at {f.crosses_bar_at:,.3g}"
    return line + (f"; FLAG {f.flag}" if f.flag else "")


def conclude(
    result: dict[str, Any], rung: Rung, legs: Sequence[str], predictions: Path | None
) -> int:
    """Fit every figure of each authority, judge the rung, and print both: the failed
    verdicts."""
    rows = [r for r in result["rows"] if r["leg"] != "load"]
    by_authority = {a: fits.figures(rows, a) for a in sorted({r["authority"] for r in rows})}
    checks = fits.verdicts(rung.name, rows, by_authority, legs=legs)
    if predictions is not None:
        earlier = json.loads(predictions.read_text())["fits"]
        for a, later in by_authority.items():
            checks += fits.predictions(fits.from_json(earlier.get(a, [])), later)
    result["fits"] = {a: fits.as_json(f) for a, f in by_authority.items()}
    result["verdicts"] = [vars(c) for c in checks]
    for a, fs in by_authority.items():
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


def server_settings(base_url: str) -> dict[str, Any]:
    health = httpx.get(f"{base_url}/v1/health", timeout=30).json()
    return {
        "build": health.get("build_commit"),
        "storage_authority": health.get("storage_authority"),
        "embedding_model": health.get("embedding_model"),
        "embedding_dim": health.get("embedding_dim_configured"),
    }


def run_on(
    stores: Stores,
    rung: Rung,
    args: argparse.Namespace,
    result: dict[str, Any],
    extra: dict[str, Any],
) -> None:
    settings = {**server_settings(stores.base_url), **extra}
    if (settings["embedding_model"], settings["embedding_dim"]) != (EMBED_MODEL, EMBED_DIM):
        raise SystemExit(
            f"the server embeds with {settings['embedding_model']} at "
            f"{settings['embedding_dim']}: start it with {EMBED_MODEL}"
        )
    if settings["storage_authority"] != stores.authority:
        raise SystemExit(
            f"the server runs the {settings['storage_authority']} authority, not {stores.authority}"
        )
    lad = Ladder(rung, stores, args.seconds, args.out, result, Guard(args.disk_path), settings)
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
        "--env", default=".env", help="without --local: the stores and server's settings"
    )
    p.add_argument("--disk-path", default="/var/lib/docker", help="the disk the stores write to")
    p.add_argument("--out", help="default: bench/out/documents_ladder/<rung>.json")
    p.add_argument(
        "--predictions", type=Path, help="an earlier rung's output whose fits this one tests"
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
    authorities = tuple(args.authority or rung.authorities)
    args.out = args.out or f"bench/out/documents_ladder/{rung.name}.json"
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
    legs = args.leg or list(LEGS)
    for authority in authorities:
        if args.local:
            from bench.documents_scale_ladder_local import LocalStack

            with LocalStack(authority, args) as stack:
                run_on(stack.stores(), rung, args, result, stack.settings)
        else:
            run_on(remote_stores(args.env, authority), rung, args, result, {})
    failed = conclude(result, rung, legs, args.predictions)
    _save(args.out, result)
    print(f"--rung {rung.name}: {failed} verdicts failed; wrote {args.out}")
    return 1 if failed else 0


def remote_stores(env_path: str, authority: str) -> Stores:
    """The stores and server `--env` names, refused unless they hold no other org's
    documents."""
    from bench.scale_load import ch_client

    env = harness_env(env_path)
    base_url = env.get("LOOM_BASE_URL", "")
    if not base_url:
        raise SystemExit("no server: set LOOM_BASE_URL in --env")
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
        ch, env.get("LOOM_PG_DSN", "") if authority == "postgres" else "", base_url, authority, db
    )


if __name__ == "__main__":
    sys.exit(main())
