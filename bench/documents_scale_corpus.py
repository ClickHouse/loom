"""The corpus and the access models of the documents-at-scale `permissioned` leg.

A corpus is a set of Parquet files of embedded texts, listed in
`bench/corpora/documents_scale.json` by its content alone: a name, the label of the
embedding model the vectors were made with, their dimensions, the rows the files hold,
the file column of each field the harness reads (`id`, `text`, `embedding`) and the
SHA-256 of each file. The operator fetches the files into one directory and passes it as
`--corpus-dir`; a corpus that is not listed, or a file that is missing or whose digest is
not the listed one, refuses the run. A new corpus is a change that adds an entry.

The files are staged into `bench_corpus.<name>` on the run's ClickHouse, which decodes
the Parquet itself, then numbered into `bench_corpus.<name>_rows` in `cityHash64(id)`
order. One row in every `QUERY_EVERY` (`cityHash64(id) % 1000 = 0`) is held out as a
query and gets no number, so no query is in the corpus it searches. A run without a
corpus generates random vectors of the fake embedder's width the same way.

An access model gives mirror row `r` an access list, generated inside ClickHouse from the
row number alone, so a load is deterministic and a reader's share is exact to one row
per group it is in:

- `grouped`: every row lists the group `all@bench.invalid`; rows `r % 10 = 0`, `r % 100 =
  1` and `r % 1000 = 2` (10%, 1% and 0.1% of the rows, disjoint) list one large group each,
  and the other rows one of `teams` small groups of equal size, dealt in turn;
- `random`: every row lists its owner and up to three other people of `people`, drawn by
  hash, so most rows' lists are their own; rows `r % 10 = 3`, `r % 101 = 5` and `r %
  997 = 7` also list `g10`, `g1` and `g01` (residues of coprime moduli, so the three are
  independent).

A row's access set is its sorted, distinct list, and its `set_id` is `cityHash64` of it.

The class run writes scopes of every vector class from a staged corpus (`load_scope`):
documents as documents of five chunks, the other classes straight into their base
tables, one namespace a scope (`SCOPE_LOADERS`).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Final, Literal

CORPORA_FILE: Final = Path(__file__).parent / "corpora" / "documents_scale.json"
DATABASE: Final = "bench_corpus"
QUERY_EVERY: Final = 1000  # cityHash64(id) % 1000 = 0 is held out as a query
FIELDS: Final = ("id", "text", "embedding")
DOMAIN: Final = "bench.invalid"  # a reserved name: no address of the load reaches anyone
_SETTINGS = "non_replicated_deduplication_window = 1000"
# The share of a documents scope's documents under each of its leading sources, `src00/`,
# `src01/` and `src02/`.
SOURCE_SHARES: Final = (0.1, 0.01, 0.001)


@dataclass(frozen=True)
class CorpusSpec:
    """One corpus. `rows` counts the rows of its files, before the hold-out; `columns`
    maps each field the harness reads to the file column that holds it. A corpus with no
    `files` is generated: random vectors, which no run takes as evidence."""

    name: str
    model: str
    dims: int
    rows: int
    files: dict[str, str] = field(default_factory=dict)
    columns: dict[str, str] = field(default_factory=lambda: {f: f for f in FIELDS})

    @property
    def table(self) -> str:
        """The staged rows, ordered by `n = cityHash64(id)`."""
        return f"{DATABASE}.{re.sub(r'[^0-9a-z]', '_', self.name)}"

    @property
    def numbered(self) -> str:
        """The rows outside the hold-out, numbered from 0 in `n` order (`r`)."""
        return f"{self.table}_rows"

    @property
    def random(self) -> bool:
        return not self.files


@dataclass(frozen=True)
class Query:
    id: str
    text: str
    vector: list[float]


@cache
def corpora() -> dict[str, CorpusSpec]:
    """The listed corpora by name; a malformed list stops the run."""
    try:
        specs = [CorpusSpec(**entry) for entry in json.loads(CORPORA_FILE.read_text())["corpora"]]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"{CORPORA_FILE} is not a corpus list: {e}") from e
    for spec in specs:
        if set(spec.columns) != set(FIELDS) or not spec.files:
            raise SystemExit(f"{CORPORA_FILE}: corpus {spec.name} lists no files, or not {FIELDS}")
    return {spec.name: spec for spec in specs}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 24):
            digest.update(block)
    return digest.hexdigest()


def check(name: str, directory: Path) -> CorpusSpec:
    """The listed corpus `name`, once every file it lists is in `directory` with its
    listed digest; any other answer stops the run."""
    spec = corpora().get(name)
    if spec is None:
        raise SystemExit(f"corpus {name} is not listed in {CORPORA_FILE}: {sorted(corpora())}")
    for file, listed in sorted(spec.files.items()):
        path = directory / file
        if not path.is_file():
            raise SystemExit(f"corpus {name}: {file} is not in {directory}")
        held = _sha256(path)
        if held != listed:
            raise SystemExit(f"corpus {name}: {file} has digest {held}, the list says {listed}")
    return spec


def random_corpus(model: str, dims: int, rows: int, queries: int) -> CorpusSpec:
    """A generated corpus of `dims`-wide random vectors with at least `rows` rows outside
    the hold-out and `queries` held out."""
    total = max(math.ceil(rows * 1.002) + 2000, queries * QUERY_EVERY * 6 // 5)
    return CorpusSpec(f"random-{dims}-{total}", model, dims, total)


def _create(ch: Any, spec: CorpusSpec) -> None:
    ch.command(f"CREATE DATABASE IF NOT EXISTS {DATABASE}")
    ch.command(
        f"CREATE TABLE IF NOT EXISTS {spec.table} (id String, text String, "
        "embedding Array(Float32), n UInt64 MATERIALIZED cityHash64(id)) "
        f"ENGINE = MergeTree ORDER BY n SETTINGS {_SETTINGS}"
    )
    ch.command(
        f"CREATE TABLE IF NOT EXISTS {spec.numbered} (r UInt64, id String, text String, "
        f"embedding Array(Float32)) ENGINE = MergeTree ORDER BY r SETTINGS {_SETTINGS}"
    )


def stage(ch: Any, spec: CorpusSpec, directory: Path | None = None) -> int:
    """Stage `spec` into `spec.table` and number its rows outside the hold-out into
    `spec.numbered`, unless they hold it already; the rows staged. A listed file goes to
    ClickHouse as it is, in one `INSERT … SELECT FROM input()`, so ClickHouse decodes the
    Parquet and the harness needs no Parquet library; a generated corpus is drawn by
    `cityHash64`, so it is the same at every run."""
    _create(ch, spec)
    if _count(ch, spec.table) != spec.rows:
        ch.command(f"TRUNCATE TABLE {spec.table}")
        ch.command(f"TRUNCATE TABLE {spec.numbered}")
        fill = {"max_insert_threads": 1}
        if spec.random:
            ch.command(
                f"INSERT INTO {spec.table} (id, text, embedding) SELECT "
                "concat('random-', toString(number)), concat('row ', toString(number)), "
                f"arrayMap(j -> (cityHash64(number, j) % 2000001) / 1e6 - 1, range({spec.dims})) "
                f"FROM numbers({spec.rows})",
                settings=fill,
            )
        for file in sorted(spec.files):
            cols = {f: f"`{spec.columns[f]}`" for f in FIELDS}
            structure = (
                f"{cols['id']} String, {cols['text']} String, {cols['embedding']} Array(Float32)"
            )
            ch.command(
                f"INSERT INTO {spec.table} (id, text, embedding) "
                f"SELECT {cols['id']}, {cols['text']}, {cols['embedding']} "
                f"FROM input('{structure}') FORMAT Parquet",
                data=((directory or Path()) / file).read_bytes(),
                settings=fill,
            )
            print(f"  corpus {spec.name}: staged {file}", flush=True)
        staged = _count(ch, spec.table)
        if staged != spec.rows:
            raise SystemExit(
                f"corpus {spec.name}: its files hold {staged:,} rows, the list says {spec.rows:,}"
            )
    wrong = _count(ch, spec.table, f"length(embedding) != {spec.dims}")
    if wrong:
        raise SystemExit(f"corpus {spec.name}: {wrong:,} vectors are not {spec.dims} wide")
    outside = _count(ch, spec.table, f"n % {QUERY_EVERY} != 0")
    if _count(ch, spec.numbered) != outside:
        ch.command(f"TRUNCATE TABLE {spec.numbered}")
        # The window numbers the keys alone; the join then streams the wide rows once.
        ch.command(
            f"INSERT INTO {spec.numbered} SELECT k.r, s.id, s.text, s.embedding "
            f"FROM {spec.table} AS s INNER JOIN (SELECT n, row_number() OVER (ORDER BY n) - 1 "
            f"AS r FROM {spec.table} WHERE n % {QUERY_EVERY} != 0) AS k ON s.n = k.n",
            settings={"max_insert_threads": 1},
        )
    return spec.rows


def _count(ch: Any, table: str, where: str = "1") -> int:
    return int(ch.query(f"SELECT count() FROM {table} WHERE {where}").result_rows[0][0])


def require_rows(ch: Any, spec: CorpusSpec, needed: int, what: str) -> None:
    """Refuse a corpus with fewer rows outside the hold-out than `needed`."""
    held = _count(ch, spec.numbered)
    if held < needed:
        raise SystemExit(
            f"corpus {spec.name} holds {held:,} rows outside the hold-out; {what} needs {needed:,}"
        )


def queries(ch: Any, spec: CorpusSpec, n: int) -> list[Query]:
    """The first `n` held-out rows by `cityHash64(id)`."""
    rows = ch.query(
        f"SELECT id, text, embedding FROM {spec.table} WHERE n % {QUERY_EVERY} = 0 "
        "ORDER BY n LIMIT {n:UInt32}",
        parameters={"n": n},
    ).result_rows
    if len(rows) < n:
        raise SystemExit(f"corpus {spec.name} holds out {len(rows)} queries; the run asks for {n}")
    return [Query(str(i), str(t), [float(x) for x in v]) for i, t, v in rows]


# --- scopes of every vector class -----------------------------------------------------------


class ScopeRefused(Exception):
    """A scope the store or the corpus cannot hold as asked: a namespace holding another
    count of the loader's rows, or a corpus with too few rows."""


@dataclass(frozen=True)
class ScopeLoader:
    """How a scope of one vector class is written from a staged corpus: the table and
    vector column a scan of the class reads, the SQL of each column the load sets beside
    `org`, `namespace`, `embedding_model` and `embedding_dim` (over the corpus row's number
    `r` and `text`, and the scope's `{agent:String}`), and the SQL of a row's key as text,
    which a read returns to compare its hits by. `own`, where set, is the condition that
    keeps the loader's rows apart from rows the server writes into the scope."""

    table: str
    column: str
    columns: dict[str, str]
    key: str
    own: str = ""


# Each class's table as a scan of it reads it (`classes.scanned_columns`): the documents'
# coded copy, which their loader writes before each chunk, and every other class's base
# table. A scope is one namespace of the bench org; a row whose class keys by agent takes
# the scope's agent, and its user and session are '-'.
SCOPE_LOADERS: Final[dict[str, ScopeLoader]] = {
    "documents": ScopeLoader(
        "chunk_ivf",
        "embedding",
        {},
        "concat(source_uri, '#', toString(chunk_idx))",
    ),
    "memory": ScopeLoader(
        "memory_embeddings",
        "embedding",
        {
            "agent": "{agent:String}",
            "user_id": "'-'",
            "session_id": "'-'",
            "memory_key": "concat('scope-', toString(r))",
            "memory_type": "'fact'",
            "scope": "'shared'",
            "content_excerpt": "substring(text, 1, 200)",
        },
        "memory_key",
        # The class run's scoped leg writes memories into the scope through memory.set.
        "startsWith(memory_key, 'scope-')",
    ),
    "code": ScopeLoader(
        "code_chunks",
        "embedding",
        {
            "path": "concat('src/f', toString(intDiv(r, 8)), '.py')",
            "chunk_id": "reinterpretAsUUID(MD5(toString(r)))",
            "content": "text",
        },
        "concat(path, '#', toString(chunk_id))",
    ),
    "conversations": ScopeLoader(
        "conversation_embeddings",
        "embedding",
        {
            "agent": "{agent:String}",
            "user_id": "'-'",
            "thread_id": "concat('t', toString(intDiv(r, 20)))",
            "msg_id": "toString(r)",
            "role": "'user'",
            "content_excerpt": "substring(text, 1, 200)",
        },
        "concat(thread_id, '#', msg_id)",
    ),
    "entities": ScopeLoader(
        "entity_vectors",
        "entity_embedding",
        {
            "agent": "{agent:String}",
            "user_id": "'-'",
            "entity_text": "concat('entity ', toString(r))",
            "memory_key": "concat('scope-', toString(r))",
        },
        "concat(entity_text, '#', memory_key)",
    ),
    "tracker": ScopeLoader(
        "qa_item_embeddings",
        "embedding",
        {"kind": "'issue'", "number": "r + 1"},
        "toString(number)",
    ),
    "other": ScopeLoader(
        "categories",
        "embedding",
        {
            "category_id": "toString(r)",
            "name": "concat('category ', toString(r))",
            "description": "''",
            "summary": "substring(text, 1, 200)",
        },
        "name",
    ),
}


def scope_rows(ch: Any, cls: str, org: str, namespace: str, model: str) -> int:
    """The loader's rows of class `cls` that the scope `namespace` of `org` holds for
    `model`."""
    loader = SCOPE_LOADERS[cls]
    own = f" AND {loader.own}" if loader.own else ""
    return int(
        ch.query(
            f"SELECT count() FROM loom.{loader.table} WHERE org = {{org:String}} "
            f"AND namespace = {{ns:String}} AND embedding_model = {{em:String}}{own}",
            parameters={"org": org, "ns": namespace, "em": model},
        ).result_rows[0][0]
    )


def load_scope(
    ch: Any, spec: CorpusSpec, cls: str, org: str, namespace: str, rows: int, *, agent: str
) -> int:
    """Write corpus rows 0 to `rows - 1` (outside the hold-out) into the scope
    `namespace` of `org` as rows of class `cls`, unless it holds them already; the rows
    it holds. Documents go in as documents of five chunks, through the documents
    harness's loader; every other class straight into its base table in one
    `INSERT … SELECT` from `spec.numbered`. A scope holding another count of the
    loader's rows, or a corpus too small for it, is refused (`ScopeRefused`): the bench
    never deletes rows to make room."""
    held = scope_rows(ch, cls, org, namespace, spec.model)
    if held == rows:
        return held
    if held:
        raise ScopeRefused(
            f"the {cls} scope {org}/{namespace} holds {held:,} rows, the run asks for "
            f"{rows:,}: load another namespace"
        )
    corpus_rows = _count(ch, spec.numbered)
    if corpus_rows < rows:
        raise ScopeRefused(
            f"corpus {spec.name} holds {corpus_rows:,} rows outside the hold-out; a "
            f"{rows:,}-row {cls} scope needs {rows:,}"
        )
    if cls == "documents":
        # Imported here: the documents harness imports this module.
        from bench import documents_scale as ds

        if org != ds.ORG:
            raise ScopeRefused(f"documents scopes load into {ds.ORG} alone, not {org}")
        docs, rest = divmod(rows, ds.CHUNKS_PER_DOC)
        if rest:
            raise ScopeRefused(
                f"a documents scope holds whole documents of {ds.CHUNKS_PER_DOC} chunks"
            )
        # The leading sources hold `SOURCE_SHARES` of the documents: a source filter keeps each.
        heads = [round(docs * share) for share in SOURCE_SHARES]
        ds.load_documents(ch, namespace, docs, largest=heads[0], narrow=heads[1:], corpus=spec)
        return scope_rows(ch, cls, org, namespace, spec.model)
    loader = SCOPE_LOADERS[cls]
    columns = {
        "org": "{org:String}",
        "namespace": "{ns:String}",
        "embedding_model": "{em:String}",
        "embedding_dim": str(spec.dims),
        **loader.columns,
        loader.column: "CAST(embedding AS Array(BFloat16))",
    }
    ch.command(
        f"INSERT INTO loom.{loader.table} ({', '.join(columns)}) "
        f"SELECT {', '.join(columns.values())} FROM {spec.numbered} WHERE r < {{rows:UInt64}}",
        parameters={"org": org, "ns": namespace, "em": spec.model, "agent": agent, "rows": rows},
        settings={"max_insert_threads": 2},
    )
    return scope_rows(ch, cls, org, namespace, spec.model)


def load_rows(
    ch: Any,
    spec: CorpusSpec | None,
    namespace: str,
    docs: int,
    *,
    first: int = 0,
    uri_prefix: str = "",
    extra: Mapping[str, Mapping[str, str]] | None = None,
    batch: int = 5_000,
) -> None:
    """Documents `first` to `first + docs - 1` into `namespace`, each of the documents
    harness's chunks per document, through its loader (`documents_scale.insert_rows`):
    their copy rows, chunks and document rows. Chunk `n` takes corpus row `n`'s text and
    vector, or drawn words and a random vector of the harness's model without `spec`.
    Document `d` is at `<uri_prefix>doc<d>`. `extra` sets or replaces columns of the
    `chunks`, which their copy rows take too, and of the `documents`, as SQL over the
    loader's row: its document `d`, chunk `c`, chunk number `n` and `text`."""
    # Imported here: the documents harness imports this module.
    from bench import documents_scale as ds

    if spec is not None:
        require_rows(ch, spec, (first + docs) * ds.CHUNKS_PER_DOC, f"{namespace}'s documents")
    extra = extra or {}
    chunks = {**(ds.corpus_chunk_columns(spec) if spec else {}), **extra.get("chunks", {})}
    prefix = uri_prefix.replace("\\", "\\\\").replace("'", "\\'")
    for start in range(first, first + docs, batch):
        count = min(batch, first + docs - start)
        rows = ds._rows_sql(start, count, start + count, 1, spec.numbered if spec else "")
        ds.insert_rows(
            ch,
            namespace,
            f"SELECT * REPLACE (concat('{prefix}doc', toString(d)) AS uri) FROM ({rows})",
            chunk_columns=chunks,
            document_columns=dict(extra.get("documents", {})),
        )


# --- access models ------------------------------------------------------------------------

AccessKind = Literal["grouped", "random"]
ACCESS_KINDS: Final[tuple[AccessKind, ...]] = ("grouped", "random")
EVERYONE: Final = f"all@{DOMAIN}"
# The grouped model's large sets: (modulus, residue) -> its group.
LARGE: Final = {
    (10, 0): f"share-10@{DOMAIN}",
    (100, 1): f"share-1@{DOMAIN}",
    (1000, 2): f"share-01@{DOMAIN}",
}
# The random model's groups: (modulus, residue) -> its group.
RANDOM_GROUPS: Final = {
    (10, 3): f"g10@{DOMAIN}",
    (101, 5): f"g1@{DOMAIN}",
    (997, 7): f"g01@{DOMAIN}",
}
SWEEP: Final = (1, 4, 16, 64, 256, 1000)  # small sets a granule-cut reader is in
_SMALL = 1 - 0.1 - 0.01 - 0.001  # the grouped rows outside the three large sets


@dataclass(frozen=True)
class SetLayout:
    """A model's access list of mirror row `r`, as SQL over `r`."""

    kind: AccessKind
    groups: str
    emails: str

    @property
    def keys(self) -> str:
        """The row's access set: its addresses, sorted and distinct."""
        return f"arraySort(arrayDistinct(arrayConcat({self.groups}, {self.emails})))"

    @property
    def set_id(self) -> str:
        return f"cityHash64({self.keys})"


@dataclass(frozen=True)
class Reader:
    """A probe principal: the addresses that admit it (its groups, then its own address,
    which admits nothing the load writes but what is planted for it) and the share of
    rows the model gives it. A `sweep` reader measures the granule cut and is held to no
    bar."""

    name: str
    keys: tuple[str, ...]
    share: float
    sweep: bool = False

    @property
    def email(self) -> str:
        return self.keys[-1]

    @property
    def groups(self) -> tuple[str, ...]:
        return self.keys[:-1]


def own_address(kind: str, name: str) -> str:
    return f"{name.lower().replace('.', '')}-{kind}@{DOMAIN}"


def mirror_namespace(kind: AccessKind) -> str:
    """The namespace the served mirror of `kind` is read in."""
    return f"m-{kind}"


def _team(t: int) -> str:
    return f"team-{t}@{DOMAIN}"


def grouped(teams: int = 1000) -> tuple[SetLayout, list[Reader]]:
    """The grouped model and its readers: R100 reads every row, R10, R1 and R0.1 one
    large set each, R10m 112 small sets and R1m 11; sweep readers S1 to S1000 read 1 to
    1,000 small sets."""
    # A small row's team is its rank among the small rows, dealt in turn: every team
    # holds as many rows as any other, to one.
    rank = "(r - intDiv(r + 9, 10) - intDiv(r + 98, 100) - intDiv(r + 997, 1000))"
    team = f"concat('team-', toString({rank} % {teams}), '@{DOMAIN}')"
    large = ", ".join(f"r % {m} = {k}, '{g}'" for (m, k), g in LARGE.items())
    lay = SetLayout("grouped", f"['{EVERYONE}', multiIf({large}, {team})]", "[]")

    def reader(name: str, groups: Sequence[str], share: float, sweep: bool = False) -> Reader:
        return Reader(name, (*groups, own_address("grouped", name)), share, sweep)

    readers = [
        reader("R100", [EVERYONE], 1.0),
        *(reader(f"R{100 / m:g}", [g], 1 / m) for (m, _k), g in LARGE.items()),
        reader("R10m", [_team(t) for t in range(112)], 112 * _SMALL / teams),
        reader("R1m", [_team(t) for t in range(11)], 11 * _SMALL / teams),
        *(
            reader(f"S{k}", [_team(t) for t in range(k)], k * _SMALL / teams, sweep=True)
            for k in SWEEP
        ),
    ]
    return lay, readers


def random_lists(people: int = 50_000) -> tuple[SetLayout, list[Reader]]:
    """The random model and its readers R10, R1 and R0.1, members of `g10`, `g1` and
    `g01`. A reader of every row is not run here: it reads what the grouped model's R100
    reads."""
    person = f"concat('p', toString(cityHash64(r, {{salt}}) % {people}), '@{DOMAIN}')"
    owner = person.format(salt="'owner'")
    shared = person.format(salt="'shared', j")
    emails = f"arrayConcat([{owner}], arrayMap(j -> {shared}, range(cityHash64(r, 'n') % 4)))"
    groups = ", ".join(f"if(r % {m} = {k}, ['{g}'], [])" for (m, k), g in RANDOM_GROUPS.items())
    lay = SetLayout("random", f"arrayConcat({groups})", emails)
    readers = [
        Reader(name, (g, own_address("random", name)), 1 / m)
        for name, ((m, _k), g) in zip(("R10", "R1", "R0.1"), RANDOM_GROUPS.items(), strict=True)
    ]
    return lay, readers


def layout(kind: AccessKind) -> tuple[SetLayout, list[Reader]]:
    return grouped() if kind == "grouped" else random_lists()


def assert_shares(
    ch: Any, table: str, readers: Sequence[Reader], where: str = "1"
) -> dict[str, float]:
    """Each reader's share of `table`'s rows that `where` keeps, counted by the rows its
    addresses admit. A count more than 2% off the model's stops the run, or more than
    one row per group the reader is in where that is more: a residue or a team holds
    its share to one row."""
    admitted = ", ".join(
        f"countIf(hasAny(acl_keys, {{k{i}:Array(String)}}))" for i in range(len(readers))
    )
    params = {f"k{i}": list(r.keys) for i, r in enumerate(readers)}
    total, *counts = ch.query(
        f"SELECT count(), {admitted} FROM {table} WHERE {where}", parameters=params
    ).result_rows[0]
    measured = {r.name: n / max(1, total) for r, n in zip(readers, counts, strict=True)}
    for r, n in zip(readers, counts, strict=True):
        if abs(n - r.share * total) > max(0.02 * r.share * total, len(r.groups)):
            raise SystemExit(
                f"{r.name} reads {measured[r.name]:.2%} of rows; the model asks for {r.share:.2%}"
            )
    return measured


def _access_json_parts() -> tuple[str, str, str]:
    """`access_list.to_json` of a list naming emails and groups, split around them: it
    is built from `to_json` itself, so the SQL below cannot drift from it."""
    from server.knowledge.domain.access_list import AccessList, to_json

    text = to_json(AccessList(emails=("@emails@",), groups=("@groups@",)))
    head, rest = text.split('["@emails@"]')
    middle, tail = rest.split('["@groups@"]')
    return head, middle, tail


def access_json_sql(emails: str, groups: str) -> str:
    """SQL for the stored access list of a document whose list names the addresses of
    the arrays `emails` and `groups`, as `to_json` writes it: each array sorted and
    distinct, rendered compact."""
    head, middle, tail = (p.replace("\\", "\\\\").replace("'", "\\'") for p in _access_json_parts())
    return (
        f"concat('{head}', toJSONString(arraySort(arrayDistinct({emails}))), '{middle}', "
        f"toJSONString(arraySort(arrayDistinct({groups}))), '{tail}')"
    )
