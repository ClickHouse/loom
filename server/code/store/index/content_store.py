"""Where a branch's chunk rows are read from and written to.

A branch with rows of its own (`loom.code_repos.content_store` empty: every branch added
before, a pinned one, a restricted one) reads and writes `loom.code_chunks` as always:
`ChunkSource.bind` returns the statement it was given. Its repository holds it in the store
too once it has a shared branch (`store_fill`), under member rows no read of it uses.

A shared branch holds no chunk rows. Its chunk content lives once in its repository's store,
a namespace of `loom.code_chunks` (`crs-<24 hex>`), and `loom.code_chunk_members` names the
store chunks it holds with its own lines, kind, doc rows and indexed commit. A read of its
chunks (`bind`) is a read of the store limited to its member rows, and answers in the
branch's namespace; a write (`write_chunk_rows`) puts the content in the store and the
branch's lines in its member rows.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from server.code.domain.index import repos
from server.code.store.index.rows import build_row

# Statement parameters this module adds; no caller's statement uses these names.
STORE_PARAM = "content_store"
MEMBER_PARAM = "content_member"

# The columns of a chunk row that belong to the branch and not to the content.
MEMBER_COLUMNS: tuple[str, ...] = (
    "start_line",
    "end_line",
    "kind",
    "doc_lines",
    "symbol_ids",
    "indexed_commit",
)


@functools.lru_cache(maxsize=8)
def _chunk_table(tables: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(r"\b(" + "|".join(re.escape(t) for t in tables) + r")\b( FINAL\b)?")


def _chunk_tables() -> tuple[str, ...]:
    """The tables a statement reads chunk rows from: `loom.code_chunks` and the table each
    configured model label maps to (`LOOM_CODE_VECTOR_TABLES`), longest name first."""
    from server.core.vectors.code_tables import DEFAULT_TABLE, mapping

    names = {DEFAULT_TABLE, *(t for t, _ in mapping().values())}
    return tuple(sorted(names, key=lambda t: (-len(t), t)))


# What a branch's own row of a chunk says besides the content: its lines, and whether it
# still holds the chunk, since when, as of which write.
_ROW_COLUMNS = (*MEMBER_COLUMNS, "tombstoned_at", "created_at", "version")

# The model a row of a chunk table stands for: a prefix twin's rows carry the twin's label
# (`prefix:<dim>:<model>`), its member rows those of the model.
MODEL_OF = "replaceRegexpOne(embedding_model, '^prefix:[0-9]+:', '')"
MODEL_PARAM = "content_model"


def member_model(label: str) -> str:
    """The model whose member rows a read of `label` takes: a prefix twin's label stands for
    its served model."""
    from server.core.vectors.prefix import parse_prefix_label

    parsed = parse_prefix_label(label)
    return parsed[1] if parsed else label


_MEMBERS = (
    "FROM loom.code_chunk_members FINAL WHERE org = {org:String} "
    f"AND namespace = {{{MEMBER_PARAM}:String}}"
)
_LIVE_MEMBERS = f"{_MEMBERS} AND tombstoned_at IS NULL"


@dataclass(frozen=True)
class ChunkSource:
    """How one namespace's chunk statements read. `store` is '' for a namespace with
    rows of its own."""

    org: str
    namespace: str
    store: str = ""

    @property
    def shared(self) -> bool:
        return bool(self.store)

    def params(self, model: str = "") -> dict[str, Any]:
        """The parameters `namespace_sql` and `table_sql` reference ({} when not shared);
        with `model`, the one `namespace_sql(model=...)` names."""
        if not self.store:
            return {}
        out = {"org": self.org, STORE_PARAM: self.store, MEMBER_PARAM: self.namespace}
        return {**out, MODEL_PARAM: member_model(model)} if model else out

    def namespace_sql(self, ns_param: str = "ns", model: str = "") -> str:
        """The namespace predicate of a scan of the chunk table itself, for the statements
        whose shape must stay a bare scan (the vector legs, whose codes-first rewrite needs
        one table): `namespace = {ns}` when not shared; the store's partition limited to the
        member's chunks when shared. The rows it returns carry the store's lines
        (`with_member_lines`). The scan is of one model's rows (`model`, a label or a prefix
        twin's): it takes the chunks the branch holds for that model."""
        if not self.store:
            return f"namespace = {{{ns_param}:String}}"
        of_model = f" AND embedding_model = {{{MODEL_PARAM}:String}}" if model else ""
        return (
            f"namespace = {{{STORE_PARAM}:String}} AND chunk_id IN ("
            f"SELECT chunk_id {_LIVE_MEMBERS}{of_model})"
        )

    def table_sql(self, table: str = "loom.code_chunks", *, final: bool = True) -> str:
        """The FROM source of a statement that reads chunk rows by the member's namespace:
        `<table> FINAL` when not shared; when shared, the store's rows the member names,
        answering in the member's namespace with the member's own row of each chunk (its
        lines, kind, doc rows, commit, tombstone and version), so the statement's
        `namespace = {ns:String}` and every column it reads keep their meaning."""
        if not self.store:
            return f"{table} FINAL" if final else table
        replaced = ", ".join(f"m.{c} AS {c}" for c in _ROW_COLUMNS)
        model_of_c = MODEL_OF.replace("embedding_model", "c.embedding_model")
        return (
            f"(SELECT c.* REPLACE ({{{MEMBER_PARAM}:String}} AS namespace, {replaced}) "
            f"FROM {table} AS c{' FINAL' if final else ''} "
            f"INNER JOIN (SELECT embedding_model, chunk_id, {', '.join(_ROW_COLUMNS)} "
            f"{_MEMBERS} ORDER BY version DESC LIMIT 1 BY embedding_model, chunk_id) AS m "
            f"ON c.chunk_id = m.chunk_id AND {model_of_c} = m.embedding_model "
            f"WHERE c.org = {{org:String}} AND c.namespace = {{{STORE_PARAM}:String}})"
        )

    def bind(self, sql: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """`sql` and `params` as this namespace reads them: unchanged when not shared; when
        shared, each chunk table the statement reads becomes the member's view of the
        store (`table_sql`) and the view's parameters are added."""
        if not self.store:
            return sql, params
        bound = _chunk_table(_chunk_tables()).sub(
            lambda m: self.table_sql(m.group(1), final=bool(m.group(2))), sql
        )
        return bound, {**params, **self.params()}


def chunk_seed(org: str, namespace: str) -> str:
    """What a chunk's id is made from in place of its namespace: the store's name for a shared
    branch, so that two branches of a repository give one chunk one id, and the branch's own
    name otherwise (the registry snapshot; no I/O)."""
    return repos.content_store_of(org, namespace) or namespace


def chunk_tables() -> list[str]:
    """The chunk table of every vector table: the served one and each configured
    second-model or prefix twin table."""
    from server.core.vectors.code_tables import DEFAULT_TABLE, mapping

    tables = [DEFAULT_TABLE]
    for table, _dim in mapping().values():
        if table not in tables:
            tables.append(table)
    return tables


async def own_chunk_rows(repo: Any, org: str, ns: str, table: str, store: str) -> int:
    """Write the rows of `ns`'s view of `store` in `table` as rows of its own, versions
    included (the member's, so that a head the branch finished stays finished); the rows
    copied."""
    sql, params = ChunkSource(org, ns, store).bind(
        f"SELECT * FROM {table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND tombstoned_at IS NULL",
        {"org": org, "ns": ns},
    )
    from server.code.store.index.base import _fenced

    row = await repo._ch.query_one(f"SELECT count() AS n FROM ({sql})", params)
    if not (n := int(row["n"]) if row else 0):
        return 0
    with _fenced():
        await repo._ch.execute(f"INSERT INTO {table} SELECT * FROM ({sql})", params)
    return n


async def drop_chunk_rows(repo: Any, org: str, ns: str, table: str) -> None:
    """Delete the rows of `ns` in `table`."""
    await repo._ch.execute(
        f"DELETE FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
        {"org": org, "ns": ns},
    )


def chunk_source(org: str, namespace: str) -> ChunkSource:
    """The source of `namespace`'s chunk reads, by the registry snapshot (no I/O)."""
    return ChunkSource(org, namespace, repos.content_store_of(org, namespace))


async def with_member_lines(
    ch: Any, src: ChunkSource, rows: list[dict[str, Any]], model: str = ""
) -> list[dict[str, Any]]:
    """`rows`, read by `namespace_sql` or from the store (its rows' own lines),
    with the member's lines, kind, doc rows and commit, by one read of its member rows for
    the chunks the rows name, of `model`, the model the rows were scanned for. A row the
    member no longer names is dropped. Unchanged when not shared."""
    if not src.store or not rows:
        return rows
    own = await ch.query_all(
        f"SELECT chunk_id, {', '.join(MEMBER_COLUMNS)} {_LIVE_MEMBERS} "
        f"AND embedding_model = {{{MODEL_PARAM}:String}} AND chunk_id IN {{ids:Array(UUID)}} "
        "ORDER BY version DESC LIMIT 1 BY chunk_id",
        {
            "org": src.org,
            MEMBER_PARAM: src.namespace,
            MODEL_PARAM: member_model(model),
            "ids": sorted({str(r["chunk_id"]) for r in rows}),
        },
    )
    lines = {str(m["chunk_id"]): m for m in own}
    return [
        {**r, **{c: lines[str(r["chunk_id"])][c] for c in MEMBER_COLUMNS if c in r}}
        for r in rows
        if str(r["chunk_id"]) in lines
    ]


def _member_row(row: dict[str, Any]) -> dict[str, Any]:
    return build_row(
        "code_chunk_members",
        org=row["org"],
        namespace=row["namespace"],
        embedding_model=row["embedding_model"],
        path=row["path"],
        chunk_id=row["chunk_id"],
        kind=row["kind"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        doc_lines=list(row["doc_lines"]),
        symbol_ids=list(row["symbol_ids"]),
        indexed_commit=row["indexed_commit"],
        tombstoned_at=row["tombstoned_at"],
        created_at=row["created_at"],
        version=row["version"],
    )


async def write_chunk_rows(
    repo: Any,
    org: str,
    ns: str,
    *,
    new: Sequence[dict[str, Any]] = (),
    moved: Sequence[dict[str, Any]] = (),
    gone: Sequence[dict[str, Any]] = (),
) -> None:
    """Write the chunk rows of one file's reconcile for `ns`: the chunks it gains (`new`), the
    chunks whose lines moved (`moved`) and the chunks it no longer holds (`gone`, tombstones).

    A branch with rows of its own writes them all as `insert_rows("code_chunks", ...)` always
    has. A shared branch writes its member rows for all three, and the store rows of `new`
    alone: the content of a moved chunk is the store's already, and a gone chunk's is left
    for the freeing (`store_sweep`), since another branch may name it.

    The member rows go in before the store rows, and the store row of a new chunk is always
    written, also when the store has it. The freeing (`store_sweep`) deletes the store rows no
    member row names; it reads no clock of a writer. A DELETE changes only the parts that
    exist when it is submitted and reads the members as it runs: a store row it can take was
    inserted before it, so its member row was too; a row a writer inserts after it is not its
    to take."""
    src = chunk_source(org, ns)
    if not src.shared:
        await repo.insert_rows("code_chunks", [*new, *moved, *gone])
        return
    members = [_member_row(r) for r in (*new, *moved, *gone)]
    if members:
        await repo.insert_rows("code_chunk_members", members)
    kept = await _with_the_stores_vectors(repo, org, src.store, new)
    await repo.insert_rows("code_chunks", [{**r, "namespace": src.store} for r in kept])


async def _with_the_stores_vectors(
    repo: Any, org: str, store: str, new: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`new`, where a chunk that came out without a vector (no embedder, a failed call) is the
    store's own row of the chunk again, under the new version, when the store holds it embedded:
    the row is written, as the freeing needs, and no branch loses the vector it names. A chunk
    left unembedded on purpose is written as it is: the branch's rules decide, and where two
    branches differ the last writer does. One read a file, and only when there is a stub."""
    from server.code.domain.extract.lang_reference import UNEMBEDDED_BY_DESIGN
    from server.core.vectors.code_tables import code_vector_table

    stubs: dict[str, list[dict[str, Any]]] = {}
    for r in new:
        if not r["embedding_dim"] and not str(r["embed_last_error"]).startswith(
            UNEMBEDDED_BY_DESIGN
        ):
            stubs.setdefault(str(r["embedding_model"]), []).append(r)
    held: dict[tuple[str, str], dict[str, Any]] = {}
    for model, rows in stubs.items():
        found = await repo._ch.query_all(
            f"SELECT * FROM {code_vector_table(model)} FINAL WHERE org = {{org:String}}"
            " AND namespace = {store:String} AND embedding_model = {model:String}"
            " AND chunk_id IN {ids:Array(UUID)} AND embedding_dim > 0 AND tombstoned_at IS NULL",
            {
                "org": org,
                "store": store,
                "model": model,
                "ids": sorted({str(r["chunk_id"]) for r in rows}),
            },
        )
        held |= {(model, str(f["chunk_id"])): f for f in found}
    return [
        {**held[key], "version": r["version"]}
        if (key := (str(r["embedding_model"]), str(r["chunk_id"]))) in held
        and not r["embedding_dim"]
        and not str(r["embed_last_error"]).startswith(UNEMBEDDED_BY_DESIGN)
        else r
        for r in new
    ]


async def named_rows(repo: Any, org: str, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The `rows` of a store whose chunk a live member row of the org still names."""
    from server.core.repo_base import query_all_sliced

    pairs = sorted({(member_model(str(r["embedding_model"])), str(r["chunk_id"])) for r in rows})
    if not pairs:
        return []
    found = await query_all_sliced(
        repo._ch,
        "SELECT embedding_model, chunk_id FROM loom.code_chunk_members FINAL "
        "WHERE org = {org:String} AND tombstoned_at IS NULL "
        "AND (embedding_model, chunk_id) IN {pairs:Array(Tuple(String, UUID))}",
        {"org": org, "pairs": pairs},
        "pairs",
    )
    named = {(str(f["embedding_model"]), str(f["chunk_id"])) for f in found}
    return [
        r for r in rows if (member_model(str(r["embedding_model"])), str(r["chunk_id"])) in named
    ]


async def retired_member_rows(
    repo: Any, org: str, ns: str, path: str, model: str, wanted: Collection[str] = ()
) -> list[dict[str, Any]]:
    """The tombstones of the live member rows of `path` that the file no longer wants
    (`wanted`: chunk ids, which include the ones a reconcile retires already), whether or not
    the store holds their chunk: a write may have put the member row in and not the store
    row, and another branch may have written the store row since. One the file still wants is
    written again as a new chunk, the store row with it. A deleted file's retired chunk
    therefore cannot come back when another branch writes the same content."""
    if not chunk_source(org, ns).shared:
        return []
    rows = await repo.live_member_rows_for_path(org, ns, path, model)
    return [
        repo.tombstone_of("code_chunk_members", r) for r in rows if str(r["chunk_id"]) not in wanted
    ]
