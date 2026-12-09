"""The mutations a migration statement started, journaled so a rerun waits on them.

A statement that starts a mutation on a loom table goes out without waiting for it
(`mutations_sync = 0`, `lightweight_deletes_sync = 0`). The runner finds the
statement's mutation in system.mutations, writes its id to `loom._migration_mutations`
under (file, statement index), and polls until it is done before the next statement.
A rerun reads the journal first: a running mutation is waited on, a done one skips
the statement, a failed one stops the file, and a statement whose mutations no
replica lists any more is issued again. Every system.mutations read goes to every
replica of `LOOM_CH_CLUSTER` where it is set; at level 3 a replica that does not
answer is left out, at level 2 it fails the read, which is retried until the
deadline. docs/development/migrations.md has the operator's side.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.core.ch_errors import error_code
from server.core.ch_names import database
from server.core.schema.migrate_lease import JOURNAL_TABLE

# When the runner looks for a statement's mutation, in seconds after the statement
# returned. The mutation is registered before the ALTER returns, so this covers only
# a replica's list catching up; the read before the file is recorded catches a
# slower one.
# not a setting: visibility lag, not a wait an operator tunes
_LOOKS = (0.0, 0.25, 0.75, 1.75)
_GRACE = 2.0  # not a setting: as above
_CLUSTER_DOESNT_EXIST = 701

_COMMANDS_SQL = (
    "SELECT DISTINCT mutation_id, command FROM {source} "
    "WHERE database = {{db:String}} AND table = {{table:String}}"
)
_STATUS_SQL = (
    "SELECT mutation_id, is_done, latest_fail_reason, parts_to_do FROM {source} "
    "WHERE database = {{db:String}} AND table = {{table:String}} "
    "AND mutation_id IN {{ids:Array(String)}}"
)
_JOURNAL_SQL = (
    f"SELECT table, mutation_id, issued_at FROM {JOURNAL_TABLE} FINAL "
    "WHERE filename = {f:String} AND statement_index = {i:UInt32}"
)


class MutationError(RuntimeError):
    """A mutation a migration started failed, vanished or outlived the wait."""


def _squeezed(text: str) -> str:
    """`text` with every whitespace character removed: the formatter and
    system.mutations.command space one statement differently."""
    return "".join(text.split())


def matches(command: str, formatted: str) -> bool:
    """Whether a system.mutations command is the formatted statement's. A
    `DELETE FROM` runs as `UPDATE _row_exists = 0 WHERE <predicate>`, so its
    predicate is looked for in the command; any other statement holds its command."""
    if formatted.upper().startswith("DELETE FROM "):
        _, sep, predicate = formatted.partition(" WHERE ")
        return bool(sep) and _squeezed(predicate) in _squeezed(command)
    return _squeezed(command) in _squeezed(formatted)


@dataclass
class _Unmatched:
    """A statement that showed no mutation within the looks, checked once more
    before the file is recorded."""

    index: int
    table: str
    formatted: str
    before: set[str]


class FileMutations:
    """The journaled statements of one file run, under one deadline of `wait_s`.
    `level` is the run's wait level: 3 judges an id on the replicas that answer,
    2 on every replica."""

    def __init__(
        self, ch: Any, filename: str, *, level: int, wait_s: float, cluster: str = ""
    ) -> None:
        self.ch, self.filename, self.level, self.wait_s = ch, filename, level, wait_s
        self.cluster = cluster
        self.deadline = time.monotonic() + wait_s
        self.seen: set[str] = set()
        self.unmatched: list[_Unmatched] = []

    # -- system.mutations, on every replica ---------------------------------------

    def _read(self, sql: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
        """Rows of `sql` over every replica's system.mutations, the local one
        where the cluster is unknown. A failed read is retried until the deadline."""
        params = {"db": database(), **params}
        settings = {"skip_unavailable_shards": 1 if self.level == 3 else 0}
        while True:
            try:
                return self._read_once(sql, params, settings)
            except Exception as e:  # a replica that does not answer: retried to the deadline
                if time.monotonic() >= self.deadline:
                    raise MutationError(
                        f"system.mutations unreadable until the deadline: {type(e).__name__}"
                    ) from e
                print(f"    … system.mutations read failed ({type(e).__name__}); retrying")
                time.sleep(1.0)

    def _read_once(
        self, sql: str, params: dict[str, Any], settings: dict[str, int]
    ) -> list[tuple[Any, ...]]:
        if self.cluster:
            source = f"clusterAllReplicas('{self.cluster}', system.mutations)"
            try:
                q = sql.format(source=source)
                return list(self.ch.query(q, parameters=params, settings=settings).result_rows)
            except Exception as e:
                if error_code(e) != _CLUSTER_DOESNT_EXIST:
                    raise
        q = sql.format(source="system.mutations")
        return list(self.ch.query(q, parameters=params).result_rows)

    def _commands(self, table: str) -> dict[str, str]:
        """{mutation_id: command} of every mutation the table lists, in any state."""
        rows = self._read(_COMMANDS_SQL, {"table": table})
        return {str(r[0]): str(r[1]) for r in rows}

    def _status(self, table: str, ids: list[str]) -> dict[str, tuple[str, str]]:
        """{id: (state, detail)}: `failed` with the reason where an answering replica
        lists it not done with a fail reason, `running` where one lists it not done
        (detail: parts to do), `done` where it is listed and none does; an id no
        answering replica lists is left out."""
        out: dict[str, tuple[str, str]] = {}
        for mid, is_done, reason, parts in self._read(_STATUS_SQL, {"table": table, "ids": ids}):
            mid, state = str(mid), out.get(str(mid), ("done", ""))
            if not is_done and reason:
                state = ("failed", str(reason))
            elif not is_done and state[0] != "failed":
                state = ("running", f"{parts} part(s) to do")
            out[mid] = state
        return out

    # -- the journal ---------------------------------------------------------------

    def _journaled(self, index: int) -> tuple[str, list[str]]:
        """The table and the ids the latest run of statement `index` journaled."""
        rows = self.ch.query(
            _JOURNAL_SQL,
            parameters={"f": self.filename, "i": index},
            settings={"select_sequential_consistency": 1},
        ).result_rows
        if not rows:
            return "", []
        latest = max(r[2] for r in rows)
        return str(rows[0][0]), sorted(str(r[1]) for r in rows if r[2] == latest)

    def _journal(self, index: int, table: str, ids: list[str]) -> None:
        issued_at = datetime.now(UTC)
        self.ch.insert(
            JOURNAL_TABLE,
            [[self.filename, index, table, mid, issued_at] for mid in ids],
            column_names=["filename", "statement_index", "table", "mutation_id", "issued_at"],
        )
        self.seen.update(ids)

    # -- one statement -------------------------------------------------------------

    def run(self, index: int, stmt: str, table: str, issue: Callable[[], None]) -> None:
        """Run statement `index` of the file, which mutates loom.`table`: wait on the
        mutation an earlier run journaled for it, or issue it with `issue()` and
        journal and wait on the mutation it started."""
        old_table, ids = self._journaled(index)
        if ids:
            status = self._status(old_table, ids)
            failed = {i: s[1] for i, s in status.items() if s[0] == "failed"}
            if failed:
                mid, reason = next(iter(failed.items()))
                raise MutationError(
                    f"mutation {mid} on loom.{old_table}, journaled by an earlier run, "
                    f"failed: {reason[:400]}"
                )
            running = sorted(i for i, s in status.items() if s[0] == "running")
            if running:
                print(f"    ~ an earlier run started {', '.join(running)}: waiting on it")
                self._wait(old_table, running)
                return
            if status:
                print(f"    ~ skipped: its mutation {', '.join(sorted(status))} is done")
                return
        formatted = self._formatted(stmt)
        before = set(self._commands(table))
        issue()
        started = time.monotonic()
        for at in _LOOKS:
            time.sleep(max(0.0, started + at - time.monotonic()))
            new = self._new_matching(table, formatted, before)
            if new:
                self._journal(index, table, new)
                self._wait(table, new)
                return
        time.sleep(max(0.0, started + _GRACE - time.monotonic()))
        self.unmatched.append(_Unmatched(index, table, formatted, before))

    def finish(self) -> None:
        """The read before the file is recorded: a statement's mutation that a
        replica showed only after the looks is journaled and waited on."""
        for u in self.unmatched:
            new = [
                i for i in self._new_matching(u.table, u.formatted, u.before) if i not in self.seen
            ]
            if new:
                print(f"    ~ statement {u.index} started {', '.join(new)} after all: waiting")
                self._journal(u.index, u.table, new)
                self._wait(u.table, new)

    def _formatted(self, stmt: str) -> str:
        rows = self.ch.query(
            "SELECT formatQuerySingleLine({q:String})", parameters={"q": stmt}
        ).result_rows
        return str(rows[0][0])

    def _new_matching(self, table: str, formatted: str, before: set[str]) -> list[str]:
        commands = self._commands(table)
        return sorted(
            mid
            for mid, command in commands.items()
            if mid not in before and matches(command, formatted)
        )

    def _wait(self, table: str, ids: list[str]) -> None:
        """Block until every id is done. A failed id, one that stops being listed,
        or the deadline raises, and the file stays unrecorded."""
        poll, announced = 0.5, False
        while True:
            status = self._status(table, ids)
            for mid in ids:
                state, detail = status.get(mid, ("absent", ""))
                if state == "failed":
                    raise MutationError(f"mutation {mid} on loom.{table} failed: {detail[:400]}")
                if state == "absent":
                    raise MutationError(
                        f"mutation {mid} on loom.{table} is no longer listed (killed?); "
                        "the next run issues its statement again"
                    )
            running = [(mid, status[mid][1]) for mid in ids if status[mid][0] == "running"]
            if not running:
                return
            if time.monotonic() >= self.deadline:
                listed = ", ".join(f"{mid} ({detail})" for mid, detail in running[:5])
                raise MutationError(
                    f"mutation(s) on loom.{table} still running after {self.wait_s:.0f} s: "
                    f"{listed}; not recorded, and the next run waits on them"
                )
            if not announced:
                announced = True
                print(f"    … waiting for {len(running)} mutation(s) on loom.{table}")
            time.sleep(min(poll, max(0.0, self.deadline - time.monotonic())))
            poll = min(poll * 2, 5.0)
