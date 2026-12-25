"""The one-statement fill of a namespace's Matryoshka-prefix twin from its
served rows, and the purge of the twin rows FINAL no longer serves (see
`server.code.domain.index.prefix_twin`)."""

from __future__ import annotations

import time
from asyncio import sleep
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from server.code.domain.index.prefix_twin import TWIN_COLUMNS
from server.code.store.index.base import CodeRepoBase, _fenced
from server.core.ch import checked_attempts, class_timeout_s, statement_timeout
from server.core.ch_errors import error_code
from server.core.vectors.code_tables import code_vector_table, mapping
from server.core.vectors.prefix import parse_prefix_label


def fill_sql(table: str, dim: int) -> str:
    """The one-statement fill of a namespace's twin from its served rows:
    live, embedded rows not yet in the twin, projected inside ClickHouse.
    The column list and the select list have the same arity; no select
    expression is aliased to a column name (a `... AS embedding_model` would
    shadow the column in WHERE and select nothing)."""
    cols = ", ".join(TWIN_COLUMNS)
    return f"""INSERT INTO {table} ({cols})
SELECT org, namespace, {{label:String}}, path, chunk_id, scope, kind, start_line, end_line,
       CAST(if(L2Norm(head) = 0, head, arrayMap(x -> x / L2Norm(head), head)) AS Array(BFloat16)),
       toUInt16({{dim:UInt16}}), indexed_commit, tombstoned_at, created_at, version
FROM (
    SELECT org, namespace, path, chunk_id, scope, kind, start_line, end_line,
           indexed_commit, tombstoned_at, created_at, version,
           arraySlice(CAST(embedding AS Array(Float32)), 1, {{dim:UInt16}}) AS head
    FROM loom.code_chunks FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND embedding_model = {{base:String}} AND embedding_dim > 0
      AND tombstoned_at IS NULL
      AND (path, chunk_id) NOT IN (
          SELECT path, chunk_id FROM {table} FINAL
          WHERE org = {{org:String}} AND namespace = {{ns:String}}
            AND embedding_model = {{label:String}} AND tombstoned_at IS NULL
      )
)"""


_TWIN_SCOPE = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {label:String}"


def weight_sql(table: str) -> str:
    """The rows of one namespace's twin and its live keys, which a purge compares: the
    count reads the key columns, the live keys `version` and `tombstoned_at` as well."""
    return f"""SELECT
    (SELECT count() FROM {table} WHERE {_TWIN_SCOPE}) AS rows,
    (SELECT count() FROM {table} FINAL
     WHERE {_TWIN_SCOPE} AND tombstoned_at IS NULL) AS live"""


def purge_sql(table: str, served: str) -> tuple[str, str]:
    """The two statements of a purge of one namespace's twin, in the order they run: a copy,
    at version `cutoff + 1`, of each key whose newest row is live, at or below the version
    `cutoff`, and served on `served`, the base label's table, then the delete of every row
    at or below `cutoff`. What is left is one row per key both tables serve and the rows
    written since `cutoff`.

    The delete's predicate is constant, so replicated engines accept it: they refuse a
    mutation whose predicate reads a table. The copy lands before the delete, so no served
    key loses its row. The delete returns once it is queued (`lightweight_deletes_sync = 0`)
    and reaches the parts one at a time, so until it has reached them all, a dropped key
    whose tombstone is already masked shows its older live row. The rerank drops such a key,
    since it re-reads each key on `served`, and a copy made meanwhile, by a later or a
    concurrent purge, skips it for the same reason, so no purge writes a dropped key back. A
    row at or below `cutoff` that lands between the copy's read and the delete goes with the
    delete: the twin fill (`fill_sql`) keeps the served row's version, so a fill run then
    leaves those keys for the next fill. Deleted rows keep their disk until a merge rewrites
    their part."""
    cols = ", ".join(TWIN_COLUMNS)
    select = ", ".join("{cutoff:UInt64} + 1" if c == "version" else c for c in TWIN_COLUMNS)
    copy = f"""INSERT INTO {table} ({cols})
SELECT {select}
FROM {table} FINAL
WHERE {_TWIN_SCOPE} AND version <= {{cutoff:UInt64}} AND tombstoned_at IS NULL
  AND (path, chunk_id) IN (
      SELECT path, chunk_id FROM {served} FINAL
      WHERE org = {{org:String}} AND namespace = {{ns:String}}
        AND embedding_model = {{base:String}} AND tombstoned_at IS NULL
  )"""
    delete = f"""DELETE FROM {table}
WHERE {_TWIN_SCOPE} AND version <= {{cutoff:UInt64}}
SETTINGS lightweight_deletes_sync = 0"""
    return copy, delete


# Past a write's bound: ClickHouse counts it from when the write reaches the server and
# stops it at the next block it checks, so it can run on for its trip and one block's write.
_SERVER_TAIL_S = 5.0  # not a setting: a margin past ClickHouse's own bound
# Server errors that do not prove a write ended, as `CHClient.insert` reads a carried
# send's: the same query id still running (216) and the connection's own failures (209
# SOCKET_TIMEOUT, 210 NETWORK_ERROR). An error with no server code is the client's, which
# gave up on the write.
_NOT_ENDED_CODES = frozenset({209, 210, 216})


class _NotRetried(TimeoutError):
    """The client's retry of a write the purge sends once. It is raised while the client
    handles the error of the attempt it follows, which is its `__context__`."""


def _may_run_on(e: BaseException) -> bool:
    """Whether the write that raised `e` may still run on the server: no server error code,
    on the attempt's error or the error it wraps, says it ended."""
    if isinstance(e, _NotRetried) and e.__context__ is not None:
        e = e.__context__
    codes = {error_code(x) for x in (e, e.__cause__) if x is not None} - {None}
    return not codes or bool(codes & _NOT_ENDED_CODES)


@dataclass
class _Sent:
    """When a block's write was sent, and the bound it runs under."""

    bound: float
    at: float | None = None

    async def outlast(self, e: BaseException) -> None:
        """Return once the write that raised `e`, when the server may still run it, has
        reached its bound and the server's tail past it. ClickHouse runs a write on after
        its client gives up on it, until its `max_execution_time`, the bound."""
        if self.at is not None and _may_run_on(e):
            await sleep(self.at + self.bound + _SERVER_TAIL_S - time.monotonic())


@contextmanager
def _until(stop_at: float, cls: str) -> Iterator[_Sent]:
    """The block's statements are sent with a bound of the time left to `stop_at`
    (`time.monotonic()`), within the deadline of class `cls` (`ch.class_timeout_s`). Past
    `stop_at` the block raises TimeoutError before it sends a statement. A write is sent
    once: the client's retry of it raises `_NotRetried`; a read's retry is not checked. A
    statement waits for its pool slot and its trip to the server before its bound starts, so
    it can end that long past `stop_at`. Yields when the write was sent."""
    left = stop_at - time.monotonic()
    if left <= 0:
        raise TimeoutError("the purge's time ran out")
    usual = class_timeout_s(cls)
    sent = _Sent(min(left, usual) if usual > 0 else left)

    def once() -> None:
        if sent.at is not None:
            raise _NotRetried("the purge sends each write once")
        sent.at = time.monotonic()

    with statement_timeout(sent.bound), checked_attempts(once):
        yield sent


class PrefixTwinMixin(CodeRepoBase):
    async def purge_twin(
        self, org: str, ns: str, label: str, cutoff: int, min_ratio: float, *, stop_at: float
    ) -> tuple[int, int] | None:
        """Purge `label`'s twin rows of one namespace up to the version `cutoff`
        (`purge_sql`) when its rows reach `min_ratio` times its live keys, each statement
        ending by `stop_at` (`time.monotonic()`). Returns the rows and live keys it counted,
        or None below the ratio. Raises when the label is not a configured prefix twin, and
        TimeoutError when `stop_at` passes before a statement; a copy that failed and that
        the server may still run returns only once it has reached its bound
        (`_Sent.outlast`)."""
        if not is_prefix_twin(label):
            raise ValueError(f"{label!r} is not a configured prefix twin (LOOM_CODE_VECTOR_TABLES)")
        parsed = parse_prefix_label(label)
        assert parsed is not None  # a configured twin's label parses
        table, base = code_vector_table(label), parsed[1]
        params = {"org": org, "ns": ns, "label": label, "base": base, "cutoff": cutoff}
        with _until(stop_at, "read"):
            weight = await self._ch.query_one(weight_sql(table), params)
        assert weight is not None  # two scalar subqueries answer one row
        rows, live = int(weight["rows"]), int(weight["live"])
        if rows < min_ratio * max(live, 1):
            return None
        copy, delete = purge_sql(table, code_vector_table(base))
        # Each takes the namespace's twin rows whole: the DDL class's deadline, as erasure's
        # bulk statements take, where the write deadline would cut a large namespace's copy
        # on every purge.
        with _fenced(), _until(stop_at, "ddl") as sent:
            try:
                # No token: a resend selects again, and a token would drop its first blocks
                # as the first send's, whatever rows they hold, and the delete would take
                # theirs.
                await self._ch.execute(copy, params, dedup=False)
            except Exception as e:
                # A copy the client gave up on still writes until its bound: the step
                # returns after it, so the pass, which erasure waits for, outlasts it.
                await sent.outlast(e)
                raise
        with _fenced(), _until(stop_at, "ddl"):
            await self._ch.execute(delete, params)
        return rows, live


def is_prefix_twin(label: str) -> bool:
    """Whether `label` names a configured prefix twin (LOOM_CODE_VECTOR_TABLES)."""
    return parse_prefix_label(label) is not None and label in mapping()


async def fill_twin(ch: Any, org: str, ns: str, label: str) -> int:
    """Fill `label`'s twin for one namespace; returns the twin's live row
    count afterwards. Raises when the label is not a configured prefix twin."""
    parsed = parse_prefix_label(label)
    if parsed is None or label not in mapping():
        raise ValueError(f"{label!r} is not a configured prefix twin (LOOM_CODE_VECTOR_TABLES)")
    dim, base = parsed
    table = code_vector_table(label)
    params = {"org": org, "ns": ns, "label": label, "base": base, "dim": dim}
    await ch.execute(fill_sql(table, dim), params)
    row = await ch.query_one(
        f"""
        SELECT count() AS n FROM {table} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND embedding_model = {{label:String}} AND embedding_dim > 0
          AND tombstoned_at IS NULL
        """,
        params,
    )
    return int(row["n"]) if row else 0
