"""The one-statement fill of a namespace's Matryoshka-prefix twin from its
served rows, and the purge of the twin rows FINAL no longer serves (see
`server.code.domain.index.prefix_twin`)."""

from __future__ import annotations

import logging
import time
from asyncio import sleep
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from server.code.domain.index.prefix_twin import TWIN_COLUMNS
from server.code.store.index.base import CodeRepoBase, _fenced
from server.core import governance_journal
from server.core.ch import checked_attempts, class_timeout_s, statement_timeout
from server.core.ch_names import split_table
from server.core.vectors.code_tables import code_vector_table, mapping
from server.core.vectors.prefix import parse_prefix_label

logger = logging.getLogger(__name__)


def fill_sql(table: str, dim: int, source: str = "loom.code_chunks") -> str:
    """The one-statement fill of a namespace's twin from its served rows in `source`, the
    table the base model's rows are in:
    live, embedded rows whose twin is not yet there at their version (the placeholder a stub
    left is an older version of the row, which the row with its vector replaces), projected
    inside ClickHouse.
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
    FROM {source} FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND embedding_model = {{base:String}} AND embedding_dim > 0
      AND tombstoned_at IS NULL
      AND (path, chunk_id, version) NOT IN (
          SELECT path, chunk_id, version FROM {table} FINAL
          WHERE org = {{org:String}} AND namespace = {{ns:String}}
            AND embedding_model = {{label:String}} AND tombstoned_at IS NULL
      )
)"""


_TWIN_SCOPE = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {label:String}"


def weight_sql(table: str) -> str:
    """The rows of one namespace's twin and its live keys, which a purge compares, the
    twin's engine, and its mutations queued before the cutoff and not done. The row count
    reads the three scope columns; the live-key count reads the whole sort key, `version`
    and `tombstoned_at`."""
    return f"""SELECT
    (SELECT count() FROM {table} WHERE {_TWIN_SCOPE}) AS rows,
    (SELECT count() FROM {table} FINAL
     WHERE {_TWIN_SCOPE} AND tombstoned_at IS NULL) AS live,
    (SELECT any(engine) FROM system.tables
     WHERE database = {{twin_db:String}} AND name = {{twin_name:String}}) AS engine,
    (SELECT count() FROM system.mutations
     WHERE database = {{twin_db:String}} AND table = {{twin_name:String}} AND NOT is_done
       AND create_time < toDateTime(intDiv({{cutoff:UInt64}}, 1000000000))) AS stalled"""


def purge_sql(table: str, served: str) -> tuple[str, str]:
    """The two statements of a purge of one namespace's twin, in the order they run: a copy,
    at version `cutoff + 1`, of each key whose newest row is live, at or below the version
    `cutoff`, and served on `served`, the base label's table, then the delete of every row
    at or below `cutoff`. What is left is one row per key both tables serve and the rows
    written since `cutoff`.

    The delete's predicate is constant, so no engine refuses it as a mutation that reads a
    table. The copy lands before the delete, so no served key loses its row. The delete
    returns once it is queued (`lightweight_deletes_sync = 0`) and reaches the parts one at
    a time, so until it has reached them all, a dropped key whose tombstone is already
    masked shows its older live row. The rerank drops such a key, since it re-reads each key
    on `loom.code_chunks`, and a copy made meanwhile, by a later or a concurrent purge,
    skips it, since it copies only keys `served` serves, so no purge writes a dropped key
    back. A row at or below `cutoff` that lands after the copy's read, or on another replica
    of a shared twin moments before it, goes with the delete: the twin fill (`fill_sql`)
    keeps the served row's version, so a fill run then leaves those keys out until it runs
    again. Deleted rows keep their disk until a merge rewrites their part."""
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


class _NotRetried(Exception):
    """The client's retry of a write the purge sends once. The client raises it while it
    handles the error of the one send, its `__context__`, which the block raises instead
    (`_until`)."""


@dataclass
class _Sent:
    """When a block's write was sent, and the bound it runs under."""

    bound: float
    at: float | None = None

    async def outlast(self) -> None:
        """Return, once the write was sent, when it has reached its bound and the server's
        tail past it. ClickHouse runs a write on after its client gives up on it, until its
        `max_execution_time`, the bound, and the error the client raises does not always say
        which: its reconnect after a dropped connection raises its own."""
        if self.at is not None:
            await sleep(self.at + self.bound + _SERVER_TAIL_S - time.monotonic())


@contextmanager
def _until(stop_at: float, cls: str) -> Iterator[_Sent]:
    """The block's statements are sent with a bound of the time left to `stop_at`
    (`time.monotonic()`), within the deadline of class `cls` (`ch.class_timeout_s`). Past
    `stop_at` the block raises TimeoutError before it sends a statement. A write is sent
    once: the client's retry of it is refused, and the block raises the one send's error. A
    statement waits for its pool slot and its trip to the server before its bound starts, so
    it can end that long past `stop_at`, and a read's retries are not checked: a read the
    client retries on a replica-bound error (`ch_replica_bound_retries`) runs a bound per
    attempt. Yields the record whose time `once` fills in when the write is sent."""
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
        try:
            yield sent
        except _NotRetried as e:
            failed = e.__context__
            if failed is None:
                raise
            raise failed from failed.__cause__


class PrefixTwinMixin(CodeRepoBase):
    async def purge_twin(
        self, org: str, ns: str, label: str, cutoff: int, min_ratio: float, *, stop_at: float
    ) -> tuple[int, int] | None:
        """Purge `label`'s twin rows of one namespace up to the version `cutoff`
        (`purge_sql`) when its rows reach `min_ratio` times its live keys, each statement
        ending by `stop_at` (`time.monotonic()`). Returns the rows and live keys it counted,
        or None: below the ratio; on a self-hosted replicated twin or one whose engine
        `system.tables` does not name, which it never purges; or while a mutation on the
        twin queued before the cutoff is not done. It logs the last two as `not purged`.
        Raises when the label is not a configured prefix twin, and TimeoutError when
        `stop_at` passes before a statement; a copy that failed once sent returns only once
        it has reached its bound (`_Sent.outlast`)."""
        parsed = parse_prefix_label(label)
        if parsed is None or label not in mapping():
            raise ValueError(f"{label!r} is not a configured prefix twin (LOOM_CODE_VECTOR_TABLES)")
        table, base = code_vector_table(label), parsed[1]
        twin_db, twin_name = split_table(table)
        params = {"org": org, "ns": ns, "label": label, "base": base, "cutoff": cutoff}
        with _until(stop_at, "read"):
            weight = await self._ch.query_one(
                weight_sql(table), {**params, "twin_db": twin_db, "twin_name": twin_name}
            )
        assert weight is not None  # four scalar subqueries answer one row
        engine, stalled = str(weight["engine"]), int(weight["stalled"])
        # A copy read on a replica that has not fetched every part misses their keys, and
        # the delete, which every replica applies, then removes their rows everywhere. On
        # shared storage a replica's part list trails the shared one by moments, and the
        # rows the copy reads are older than the interval less a writer's hold on a row.
        if engine.startswith("Replicated"):
            logger.info("code twin %s of %s/%s not purged: engine %s", label, org, ns, engine)
            return None
        # A twin the lookup did not find is one the purge cannot vouch for.
        if not engine:
            logger.warning(
                "code twin %s of %s/%s not purged: no engine for %s in system.tables",
                label,
                org,
                ns,
                table,
            )
            return None
        # The last purge's delete may be among them: another copy would add the live rows
        # once more, which only its own delete takes away.
        if stalled:
            logger.warning(
                "code twin %s of %s/%s not purged: mutations on %s queued before the cutoff"
                " and not done: %d",
                label,
                org,
                ns,
                table,
                stalled,
            )
            return None
        rows, live = int(weight["rows"]), int(weight["live"])
        if rows < min_ratio * max(live, 1):
            return None
        copy, delete = purge_sql(table, code_vector_table(base))
        # Each takes the namespace's twin rows whole: the DDL class's deadline, as erasure's
        # bulk statements take, where the write deadline would cut a large namespace's copy
        # on every purge.
        with _fenced(), _until(stop_at, "ddl") as sent:
            try:
                await self._ch.execute(copy, params)
            except Exception:
                # A copy the client gave up on still writes until its bound, whatever error
                # reached the purge: the step returns after it, so the pass, which erasure
                # waits for, outlasts it.
                await sent.outlast()
                raise
        with (
            _fenced(),
            _until(stop_at, "ddl"),
            governance_journal.not_journalled("code.twin_purge"),
        ):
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
    with _fenced():  # no attempt once a claim the caller holds is lost
        await ch.execute(fill_sql(table, dim, code_vector_table(base)), params)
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
