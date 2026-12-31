"""Build MATERIALIZED columns, text indexes and bloom filter indexes into a
table's existing parts, one partition at a time.

A migration that adds a MATERIALIZED column or a skip index changes only the
metadata: inserts and merges write it into every new part, and the parts
already there go without it until something rewrites them. An old month's
parts rarely merge again, so this tool rewrites them, out of band, never at
boot:

    python -P -m scripts.ops.materialize_partitions --table conversations --index content_text

It reads `LOOM_CH_*` like `loom migrate` and prints the ClickHouse it talks
to before anything else. Without `--yes` it prints, per partition, what is
missing and stops. With `--yes`, for each partition that misses something,
in partition order (the oldest month first for a monthly key):

1. One mutation, `MATERIALIZE COLUMN ... IN PARTITION ID` and `MATERIALIZE
   INDEX ... IN PARTITION ID` for what that partition misses, so a mutation
   issued meanwhile (an erasure purge) waits on one partition's build at most.
2. Wait for it in system.mutations, which lists it as a MATERIALIZE COLUMN or
   INDEX that names the partition. A mutation that reports a failure stops the
   run, and every rerun while it fails. The reason it reports can come from
   another mutation of the same parts that ClickHouse applies with it, queued
   before or after it (a retention MATERIALIZE TTL, an erasure DELETE): find
   the table's unfinished mutations with a fail reason and fix the cause, or
   KILL MUTATION the one it comes from. A killed erasure mutation needs its
   saga resumed (docs/features/memory/retention-and-erasure.md).
   On a replicated table the replica that answers a read may not list the
   mutation yet: the run waits up to `--settle-s` for it to be listed, then
   stops, and also stops when it goes unlisted that long (a KILL MUTATION).
3. Check every active part of the partition now stores each column
   (system.parts_columns) and each index (a lookup of a value no row holds
   keeps no granule of a part that has the index, bar a bloom filter's false
   positives, `server.core.schema.build_check`), checking again for up to
   `--settle-s`, since a replica can serve the old parts for a few seconds
   after the mutation is done. A build issued right after its `ADD INDEX` can
   write nothing on ClickHouse Cloud, so a partition still missing something
   gets the mutation once more, then fails the run.

A rerun skips the finished partitions and waits for a partition's mutation
that a stopped run left running instead of issuing another, so the run can
be stopped (Ctrl-C) and started again. An index is a text index or a bloom
filter on a String column; the run refuses any other. A bloom filter is probed
a part at a time, and a mutation (an erasure step) renames every part it
applies to, so a probe can find no part: the plan and the check then list the
partition's parts again every `--poll-s` for up to `--settle-s`, and count a
part still not found as lacking the index.

Exit codes: 0 done or nothing to do, 3 refused, 4 needs `--yes`,
7 a partition still misses something, 8 a mutation failed or was not listed.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path
from typing import Any

if (_ROOT := str(Path(__file__).resolve().parents[2])) not in sys.path:  # run as a file
    sys.path.insert(0, _ROOT)

from server.core.schema import build_check as bc
from server.core.schema.table_rebuild import (
    CONSISTENT,
    OK,
    POSTCONDITION,
    REFUSED,
    UNCONFIRMED,
    log,
    print_target,
)

MUTATION_FAILED = 8
# Matched whole (`fullmatch`): `$` also matches before a final newline.
_PARTITION_ID = re.compile(r"[A-Za-z0-9_-]+")


class Refused(Exception):
    """The table, a column or an index is not what the run needs."""


class Build:
    def __init__(self, ch: Any, args: argparse.Namespace) -> None:
        self.ch, self.args = ch, args
        self.table = args.table
        self.columns: list[str] = args.column or []
        self.indexes: dict[str, str] = {}
        self.blooms: dict[str, str] = {}
        materialized = {
            name
            for (name,) in self.q(
                "SELECT name FROM system.columns WHERE database = currentDatabase() "
                "AND table = {table:String} AND default_kind = 'MATERIALIZED'",
                table=self.table,
            )
        }
        for c in self.columns:
            if c not in materialized:
                raise Refused(f"loom.{self.table} has no MATERIALIZED column {c}")
        text = dict(self.q(bc.TEXT_INDEXES_SQL, table=self.table))
        bloom = dict(self.q(bc.BLOOM_INDEXES_SQL, table=self.table))
        for i in args.index or []:
            if i in text:
                self.indexes[i] = str(text[i])
            elif i in bloom:
                self.blooms[i] = str(bloom[i])
            else:
                raise Refused(
                    f"loom.{self.table} has no text index or bloom filter index "
                    f"on a String column named {i}"
                )
        if not self.columns and not self.indexes and not self.blooms:
            raise Refused("name at least one --column or --index")
        # A bloom filter's probe names its column and leaves the table's other indexes out.
        names = [str(n) for (n,) in self.q(bc.INDEX_NAMES_SQL, table=self.table)]
        self.others = {i: [n for n in names if n != i] for i in self.blooms}
        for i, column in self.blooms.items():
            for name in (column, *self.others[i]):
                if not bc.NAME.fullmatch(name):
                    raise Refused(f"loom.{self.table}: {name!r} cannot go into the probe of {i}")
        # (part, index) pairs whose part a probe found with the index. A part's name is
        # never reused for other contents, so a later poll or pass skips them.
        self.has_index: set[tuple[str, str]] = set()

    def q(self, sql: str, **params: Any) -> list[Any]:
        return list(self.ch.query(sql, parameters=params, settings=CONSISTENT).result_rows)

    def missing(
        self, only: str | None = None, *, until: float | None = None
    ) -> dict[str, list[str]]:
        """partition -> the columns and indexes some of its active parts lack,
        in every partition, or in `only` when it is given. A part a bloom
        filter's probe does not find is looked for again until `until`, or for
        --settle-s (`lacks`)."""
        parts = {str(p): int(n) for p, n in self.q(bc.PARTS_SQL, table=self.table)}
        if only is not None:
            parts = {p: n for p, n in parts.items() if p == only}
        rows = self.q(bc.COLUMN_PARTS_SQL, table=self.table, columns=self.columns)
        out = bc.columns_missing(
            parts, [(str(p), str(c), int(n)) for p, c, n in rows], self.columns
        )
        for partition in parts:
            for name, expr in self.indexes.items():
                sql = bc.index_probe_sql(f"loom.{self.table}", expr, in_partition=True)
                plan = "\n".join(str(r[0]) for r in self.q(sql, partition=partition))
                if bc.parts_lacking_index(plan, name):
                    out.setdefault(partition, []).append(name)
        if self.blooms:
            listed: dict[str, list[str]] = {}
            for partition, part in self.q(bc.PART_NAMES_SQL, table=self.table):
                listed.setdefault(str(partition), []).append(str(part))
            for partition, part_names in listed.items():
                if partition not in parts:
                    continue
                for name in self.blooms:
                    if name not in out.get(partition, []) and self.lacks(
                        partition, part_names, name, until
                    ):
                        out.setdefault(partition, []).append(name)
        return out

    def lacks(self, partition: str, parts: list[str], name: str, until: float | None) -> bool:
        """Whether a part of `partition`, listed as `parts`, lacks the bloom
        filter index `name`. A part the probe does not find, which a merge or a
        mutation (an erasure step's) replaced or the answering replica has not
        loaded, sends the check back to the partition's parts, listed again every
        --poll-s until `until`, or for --settle-s from the first such part; a
        part still not found then counts as lacking the index. A part found to
        have it is not probed again (`has_index`)."""
        deadline = until
        while True:
            unseen = False
            for part in parts:
                if (part, name) in self.has_index:
                    continue
                whole = self.kept_whole(part, name)
                if whole:
                    return True
                if whole is None:
                    unseen = True
                else:
                    self.has_index.add((part, name))
            if not unseen:
                return False
            if deadline is None:
                deadline = time.monotonic() + self.args.settle_s
            if time.monotonic() >= deadline:
                return True
            time.sleep(self.args.poll_s)
            rows = self.q(bc.PARTITION_PART_NAMES_SQL, table=self.table, partition=partition)
            parts = [str(p) for (p,) in rows]

    def kept_whole(self, part: str, name: str) -> bool | None:
        """Whether each of `bc.BLOOM_PROBES` lookups of a fresh value kept every
        granule of `part`, so it lacks the index `name`; None when the probe does
        not find the part."""
        for _ in range(bc.BLOOM_PROBES):
            sql = bc.bloom_probe_sql(f"loom.{self.table}", self.blooms[name], self.others[name])
            plan = "\n".join(str(r[0]) for r in self.q(sql, part=part))
            whole = bc.part_kept_whole(plan, name)
            if not whole:
                return whole
        return True

    def materialize(self, partition: str, names: list[str]) -> str:
        """Issue one mutation building `names` in `partition` and wait for it,
        or wait for the partition's mutation a stopped run left running; the
        failure reason, or ''."""
        if not _PARTITION_ID.fullmatch(partition):
            raise Refused(f"unexpected partition id {partition!r}")
        listed = self.mutations(partition)
        running = sorted(m for m, (done, _) in listed.items() if not done)
        if running:
            log(f"partition {partition}: waiting for its running mutation {', '.join(running)}")
            return self.wait(partition, set(running))
        clauses = [
            f"MATERIALIZE {'COLUMN' if n in self.columns else 'INDEX'} {n} "
            f"IN PARTITION ID '{partition}'"
            for n in names
        ]
        self.ch.command(f"ALTER TABLE loom.{self.table} {', '.join(clauses)}")
        # A replica of a replicated table lists a new mutation when it has
        # fetched it, so the first reads may not show it yet.
        deadline = time.monotonic() + self.args.settle_s
        while not (ours := self.mutations(partition).keys() - listed.keys()):
            if time.monotonic() >= deadline:
                return (
                    f"no new mutation is listed after {self.args.settle_s:g} s; "
                    "a rerun waits for it once system.mutations lists it"
                )
            time.sleep(self.args.poll_s)
        return self.wait(partition, ours)

    def wait(self, partition: str, ours: set[str]) -> str:
        """Wait until every mutation in `ours` is listed as done; the failure
        reason, or ''. The replica that answers may not list one yet, which
        counts as not done for up to --settle-s since all were last listed."""
        listed_at = time.monotonic()
        while True:
            listed = self.mutations(partition)
            for m in sorted(ours & listed.keys()):
                done, why = listed[m]
                if why and not done:
                    return (
                        f"mutation {m} reports: {why}; a rerun stops on it while it fails. "
                        "The reason can come from another mutation of the same parts that "
                        "ClickHouse applies with it: find the table's unfinished mutations "
                        "with a fail reason in system.mutations and fix the cause, or KILL "
                        "MUTATION the one it comes from. A killed erasure mutation needs its "
                        "saga resumed (docs/features/memory/retention-and-erasure.md)"
                    )
            if ours <= listed.keys():
                if all(listed[m][0] for m in ours):
                    return ""
                listed_at = time.monotonic()
            elif time.monotonic() - listed_at >= self.args.settle_s:
                return f"mutation {', '.join(sorted(ours))} is no longer listed (killed?)"
            time.sleep(self.args.poll_s)

    def still_missing(self, partition: str) -> list[str]:
        """What `partition` still misses, checked again every --poll-s for up
        to --settle-s while it misses something: a replica can serve the old
        parts for a few seconds after the mutation is done."""
        deadline = time.monotonic() + self.args.settle_s
        while True:
            names = self.missing(partition, until=deadline).get(partition, [])
            if not names or time.monotonic() >= deadline:
                return names
            time.sleep(self.args.poll_s)

    def mutations(self, partition: str) -> dict[str, tuple[bool, str]]:
        """id -> (done, latest failure) of the builds of the partition, as the
        replica that answers lists them: a MATERIALIZE COLUMN or INDEX whose
        command names the partition. That leaves out other partitions' builds,
        an erasure's DELETE and a retention recalculation's MATERIALIZE TTL."""
        rows = self.q(
            "SELECT mutation_id, is_done, latest_fail_reason FROM system.mutations "
            "WHERE database = currentDatabase() AND table = {table:String} "
            "AND position(command, {tag:String}) > 0 "
            "AND match(command, 'MATERIALIZE (COLUMN|INDEX) ')",
            table=self.table,
            tag=f"IN PARTITION ID '{partition}'",
        )
        return {str(m): (bool(done), str(why)) for m, done, why in rows}

    def run(self) -> int:
        todo = self.missing()
        if not todo:
            log(f"every active part of loom.{self.table} has what was named: nothing to do")
            return OK
        for partition in sorted(todo):
            log(f"  partition {partition}: missing {', '.join(todo[partition])}")
        if not self.args.yes:
            log(f"{len(todo)} partitions to build; rerun with --yes to build them")
            return UNCONFIRMED
        for partition in sorted(todo):
            names = todo[partition]
            for attempt in (1, 2):
                log(f"partition {partition}: building {', '.join(names)} (attempt {attempt})")
                started = time.monotonic()
                why = self.materialize(partition, names)
                if why:
                    log(f"FAILED: partition {partition}: {why}")
                    return MUTATION_FAILED
                names = self.still_missing(partition)
                if not names:
                    log(f"partition {partition}: done in {time.monotonic() - started:.0f} s")
                    break
            if names:
                log(f"FAILED: partition {partition} still misses {', '.join(names)}")
                return POSTCONDITION
        log(f"loom.{self.table}: {len(todo)} partitions built")
        return OK


def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--table", required=True, help="table name without the database")
    ap.add_argument("--column", action="append", help="a MATERIALIZED column to build")
    ap.add_argument(
        "--index",
        action="append",
        help="a text index, or a bloom filter index on a String column, to build",
    )
    ap.add_argument("--yes", action="store_true", help="build what the plan prints")
    ap.add_argument(
        "--poll-s",
        type=float,
        default=5.0,
        help="how often to check a mutation and the partition's parts",
    )
    ap.add_argument(
        "--settle-s",
        type=float,
        default=60.0,
        help="how long to wait for a replica to list the mutation and serve its parts",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None, ch: Any = None) -> int:
    args = parse(argv)
    if ch is None:
        from server.core.schema.migrate import client

        ch = client()
    print_target(ch, args.table)
    try:
        return Build(ch, args).run()
    except Refused as e:
        log("REFUSED:", e)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
