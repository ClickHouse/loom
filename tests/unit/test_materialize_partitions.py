"""scripts/ops/materialize_partitions.py over a fake ClickHouse: one mutation
per partition, in partition order, checked, retried once, and nothing issued
without --yes. A replica that lists the mutation or its parts late gets no
second mutation."""

from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.ops import materialize_partitions as mp
from server.core.schema import build_check as bc
from tests.unit.clock_fake import ManualClock


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock()
    monkeypatch.setattr(mp.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(mp.time, "sleep", clock.sleep)
    return clock


def _plan(index: str, kept: int) -> str:
    skip = {"Type": "Skip", "Name": index, "Selected Parts": kept}
    read = {"Node Type": "ReadFromMergeTree", "Indexes": [{"Type": "PrimaryKey"}, skip]}
    return json.dumps([{"Plan": {"Node Type": "Expression", "Plans": [read]}}])


class FakeCH:
    """A table whose partitions each hold one part; `built` maps a partition to
    the names its part stores. A mutation builds what it names, unless the
    partition is in `deaf` (Cloud's build-nothing case), and is done once it
    is listed; in a partition of `failing` it reports a failure instead.
    Two lags of a replicated table: the first `unlisted` reads of
    system.mutations after an ALTER neither list nor run its mutation, and the
    first `stale` checks of the parts after it runs see the parts before it."""

    def __init__(
        self,
        built: dict[str, set[str]],
        deaf: set[str] | None = None,
        failing: set[str] | None = None,
        unlisted: int = 0,
        stale: int = 0,
    ) -> None:
        self.built, self.deaf, self.failing = built, deaf or set(), failing or set()
        self.unlisted, self.stale = unlisted, stale
        self.alters: list[str] = []
        self.mutations: list[str] = []
        self.failed: set[str] = set()
        self.probes: list[str] = []
        self.queued = ""  # the ALTER whose mutation is not listed yet
        self.hidden = 0
        self.old_parts: dict[str, set[str]] = {}
        self.old_checks = 0
        self.view = built

    class _Result:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self.result_rows = rows

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        if "version(), hostName()" in sql:
            return self._Result([("26.11", "h")])
        if "system.replicas" in sql:
            return self._Result([])
        if "default_kind = 'MATERIALIZED'" in sql:
            return self._Result([("content_excerpt_cased",)])
        if "system.data_skipping_indices" in sql:
            return self._Result([("content_excerpt_cased_text", "content_excerpt_cased")])
        if "FROM system.parts\n" in sql:
            # Every check of the parts starts with this read.
            self.view = self.old_parts if self.old_checks else self.built
            self.old_checks = max(0, self.old_checks - 1)
            return self._Result([(p, 1) for p in self.view])
        if "system.parts_columns" in sql:
            return self._Result(
                [
                    (p, c, 1)
                    for p, names in self.view.items()
                    for c in parameters["columns"]
                    if c in names
                ]
            )
        if sql.startswith("EXPLAIN"):
            p = parameters["partition"]
            self.probes.append(p)
            kept = 0 if "content_excerpt_cased_text" in self.view[p] else 1
            return self._Result([(_plan("content_excerpt_cased_text", kept),)])
        if "system.mutations" in sql:
            if self.hidden:
                self.hidden -= 1
            elif self.queued:
                self._run(self.queued)
                self.queued = ""
            listed = self.mutations[:-1] if self.queued else self.mutations
            if "mutation_id IN" in sql:
                return self._Result(
                    [
                        (m, 0, "Code: 241. MEMORY_LIMIT_EXCEEDED")
                        if m in self.failed
                        else (m, 1, "")
                        for m in listed
                        if m in parameters["ids"]
                    ]
                )
            return self._Result([(m,) for m in listed])
        raise AssertionError(sql)

    def command(self, sql: str) -> None:
        self.alters.append(sql)
        self.mutations.append(f"m{len(self.mutations)}")
        self.queued, self.hidden = sql, self.unlisted

    def _run(self, sql: str) -> None:
        self.old_parts = {p: set(names) for p, names in self.built.items()}
        self.old_checks = self.stale
        partition = sql.split("IN PARTITION ID '")[1].split("'")[0]
        if partition in self.failing:
            self.failed.add(self.mutations[-1])
        elif partition not in self.deaf:
            for name in ("content_excerpt_cased_text", "content_excerpt_cased"):
                if f" {name} IN PARTITION" in sql:
                    self.built[partition].add(name)


ARGS = [
    "--table",
    "memory_embeddings",
    "--column",
    "content_excerpt_cased",
    "--index",
    "content_excerpt_cased_text",
]
BOTH = {"content_excerpt_cased", "content_excerpt_cased_text"}


def test_without_yes_nothing_is_issued():
    ch = FakeCH({"202401": set()})
    assert mp.main(ARGS, ch=ch) == 4
    assert ch.alters == []


def test_partitions_are_built_oldest_first_one_mutation_each():
    ch = FakeCH({"202403": set(), "202401": set(), "202402": {"content_excerpt_cased"}})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert [a.split("IN PARTITION ID '")[1][:6] for a in ch.alters] == [
        "202401",
        "202402",
        "202403",
    ]
    assert ch.alters[0] == (
        "ALTER TABLE loom.memory_embeddings "
        "MATERIALIZE COLUMN content_excerpt_cased IN PARTITION ID '202401', "
        "MATERIALIZE INDEX content_excerpt_cased_text IN PARTITION ID '202401'"
    )
    # A partition that stores the column gets only the index.
    assert "COLUMN" not in ch.alters[1]
    assert all(names == BOTH for names in ch.built.values())
    # The plan probes every partition; each build re-probes only its own.
    assert ch.probes == ["202403", "202401", "202402", "202401", "202402", "202403"]


def test_a_finished_partition_is_skipped_on_a_rerun():
    ch = FakeCH({"202401": set(BOTH), "202402": set()})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == 1 and "202402" in ch.alters[0]
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == 1


def test_a_build_that_writes_nothing_is_issued_once_more_then_fails():
    ch = FakeCH({"202401": set()}, deaf={"202401"})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 7
    assert len(ch.alters) == 2


def test_a_mutation_that_reports_a_failure_stops_the_run():
    ch = FakeCH({"202401": set(), "202402": set()}, failing={"202401"})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 8
    assert len(ch.alters) == 1


def test_a_mutation_listed_late_is_waited_for_not_issued_again():
    # The replica that answers the reads after the ALTER lists the mutation on
    # the third read; until then nothing is built.
    ch = FakeCH({"202401": set(), "202402": set()}, unlisted=2)
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == 2  # one per partition
    assert all(names == BOTH for names in ch.built.values())


def test_rewritten_parts_served_late_get_no_second_mutation():
    # The mutation is done, and the next check still sees the old parts.
    ch = FakeCH({"202401": set(), "202402": set()}, stale=1)
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == 2  # one per partition
    assert all(names == BOTH for names in ch.built.values())


def test_a_mutation_never_listed_stops_the_run(clock):
    ch = FakeCH({"202401": set(), "202402": set()}, unlisted=1000)
    assert mp.main([*ARGS, "--yes", "--settle-s", "60"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert clock.t == 60


def test_an_unknown_column_is_refused():
    ch = FakeCH({"202401": set()})
    assert mp.main(["--table", "memory_embeddings", "--column", "no_such_column"], ch=ch) == 3
    assert ch.alters == []


def test_the_probe_counts_the_parts_an_index_kept():
    assert bc.parts_lacking_index(_plan("i", 3), "i") == 3
    assert bc.parts_lacking_index(_plan("i", 0), "i") == 0
    # A plan that never consulted the index counts what it reads.
    unconsulted = json.dumps([{"Plan": {"Indexes": [{"Type": "Partition", "Selected Parts": 2}]}}])
    assert bc.parts_lacking_index(unconsulted, "i") == 2
    assert bc.parts_lacking_index(json.dumps([{"Plan": {"Node Type": "ReadNothing"}}]), "i") == 0
