"""scripts/ops/materialize_partitions.py over a fake ClickHouse: one mutation
per partition, in partition order, checked, retried once, and nothing issued
without --yes. A replica that lists the mutation or its parts late gets no
second mutation, and neither does a partition whose mutation still runs. A
bloom filter index is probed a part at a time, a part whose filter holds the
probe's value by chance is probed again, and a part a probe does not find sends
the plan and the check back to the partition's parts. The run on clickhouse-local:
tests/unit/test_memory_key_reads_cost.py."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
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


def _granules(index: str, initial: int, kept: int) -> str:
    """The plan of a bloom filter probe of one part of `initial` granules."""
    skip = {"Type": "Skip", "Name": index, "Initial Granules": initial, "Selected Granules": kept}
    key = {"Type": "PrimaryKey", "Initial Granules": initial, "Selected Granules": initial}
    read = {"Node Type": "ReadFromMergeTree", "Indexes": [key, skip]}
    return json.dumps([{"Plan": {"Node Type": "Expression", "Plans": [read]}}])


BLOOM = "memory_key_bloom"


@dataclass
class Mutation:
    id: str
    command: str
    reads: str  # see FakeCH
    times_read: int = 0
    ran: bool = False


class FakeCH:
    """A table whose partitions each hold one part, or two with `older`; `built`
    maps a partition to the names its part stores, and `older` a partition that
    also holds an older part, `<partition>_0_0_0`, to the names that one stores.
    A mutation of a partition renames each of its parts, as ClickHouse does, the
    name ending in the mutation's number. `lucky` counts the
    probes of a part with the bloom filter index that keep it whole by chance,
    and `unseen` the probes after each mutation that find no part, as on a
    replica that has not loaded the mutated part yet, once `unseen_from` probes
    after it have found theirs; `unseen_first` counts such probes from the start.
    `replaced` maps a partition whose part a merge or another mutation replaces
    right after the first listing of the parts to the names the replacement
    stores; a probe of the replaced part's name finds no part. `reads` spells what
    successive reads of system.mutations show of each mutation the script
    issues, its last letter repeating: '-' not listed (a replica that has not
    fetched it, or a killed one), 'r' running, 'd' done, 'f' failing. A
    mutation builds what it names when a read first lists it as done, unless
    the partition is in `deaf` (Cloud's build-nothing case); the first `stale`
    checks of the parts after that see the part from before it, under its old
    name (an older part's copy is fetched already)."""

    def __init__(
        self,
        built: dict[str, set[str]],
        deaf: set[str] | None = None,
        reads: str = "d",
        stale: int = 0,
        lucky: int = 0,
        unseen: int = 0,
        unseen_first: int = 0,
        unseen_from: int = 0,
        replaced: dict[str, set[str]] | None = None,
        older: dict[str, set[str]] | None = None,
    ) -> None:
        self.built, self.deaf, self.reads, self.stale = built, deaf or set(), reads, stale
        self.lucky, self.unseen, self.unseen_left = lucky, unseen, unseen_first
        self.unseen_from, self.answered_left = unseen_from, 0
        self.replaced, self.older = replaced or {}, older or {}
        # The current name of each partition's part, and of its older part.
        self.names = {p: f"{p}_1_1_0" for p in built}
        self.older_names = {p: f"{p}_0_0_0" for p in self.older}
        self.version = 1  # the last block number given out; a mutation takes the next
        self.old_names: dict[str, str] = {}
        self.index_names = ["content_excerpt_cased_text", BLOOM, "memory_key_ngram"]
        self.bloom_probes: list[tuple[str, str]] = []
        self.alters: list[str] = []
        self.mutations: list[Mutation] = []
        self.probes: list[str] = []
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
        if "type = 'text'" in sql:
            return self._Result([("content_excerpt_cased_text", "content_excerpt_cased")])
        if "type = 'bloom_filter'" in sql:
            return self._Result([(BLOOM, "memory_key")])
        if "system.data_skipping_indices" in sql:
            return self._Result([(n,) for n in self.index_names])
        if "SELECT partition_id, name\n" in sql:
            listed = [(p, n) for p in sorted(self.view) for n in self._parts(p)]
            if self.replaced:
                self.version += 1
            for p, names in self.replaced.items():
                self.names[p], self.built[p] = self._renamed(self.names[p]), set(names)
            self.replaced = {}
            return self._Result(listed)
        if "SELECT name\n    FROM system.parts\n" in sql:
            return self._Result([(n,) for n in self._parts(parameters["partition"])])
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
        if sql.startswith("EXPLAIN") and "part" in parameters:
            part = parameters["part"]
            p = part.split("_")[0]
            self.bloom_probes.append((part, sql))
            nothing = self._Result([(json.dumps([{"Plan": {"Node Type": "ReadNothing"}}]),)])
            if part not in self._parts(p):
                return nothing
            if self.answered_left:
                self.answered_left -= 1
            elif self.unseen_left:
                self.unseen_left -= 1
                return nothing
            if BLOOM not in (self.older[p] if part == self.older_names.get(p) else self.view[p]):
                return self._Result([(_granules(BLOOM, 8, 8),)])
            whole = self.lucky > 0
            self.lucky -= whole
            return self._Result([(_granules(BLOOM, 8, 8 if whole else 0),)])
        if sql.startswith("EXPLAIN"):
            p = parameters["partition"]
            self.probes.append(p)
            kept = 0 if "content_excerpt_cased_text" in self.view[p] else 1
            return self._Result([(_plan("content_excerpt_cased_text", kept),)])
        if "system.mutations" in sql:
            kind = re.search(r"match\(command, '([^']+)'\)", sql)
            rows = []
            for m in self.mutations:
                if "position(command" in sql and parameters["tag"] not in m.command:
                    continue
                if kind and not re.search(kind[1], m.command):
                    continue
                shown = m.reads[min(m.times_read, len(m.reads) - 1)]
                m.times_read += 1
                if shown == "d" and not m.ran:
                    m.ran = True
                    self._run(m.command)
                if shown != "-":
                    fail = "Code: 241. MEMORY_LIMIT_EXCEEDED" if shown == "f" else ""
                    rows.append((m.id, int(shown == "d"), fail))
            return self._Result(rows)
        raise AssertionError(sql)

    def command(self, sql: str) -> None:
        self.alters.append(sql)
        self.add(sql, self.reads)

    def add(self, command: str, reads: str) -> None:
        self.mutations.append(Mutation(f"m{len(self.mutations)}", command, reads))

    def _run(self, command: str) -> None:
        if "IN PARTITION ID '" not in command:
            return
        self.old_parts = {p: set(names) for p, names in self.built.items()}
        self.old_names = dict(self.names)
        self.old_checks = self.stale
        self.unseen_left, self.answered_left = self.unseen, self.unseen_from
        partition = command.split("IN PARTITION ID '")[1].split("'")[0]
        if partition in self.built:
            self.version += 1
            self.names[partition] = self._renamed(self.names[partition])
            if partition in self.older:
                self.older_names[partition] = self._renamed(self.older_names[partition])
        if partition in self.built and partition not in self.deaf:
            for name in ("content_excerpt_cased_text", "content_excerpt_cased", BLOOM):
                if f" {name} IN PARTITION" in command:
                    self.built[partition].add(name)
                    self.older.get(partition, set()).add(name)

    def _parts(self, partition: str) -> list[str]:
        older = [self.older_names[partition]] if partition in self.older else []
        stale = self.view is self.old_parts
        return [*older, (self.old_names if stale else self.names)[partition]]

    def _renamed(self, part: str) -> str:
        """`part` as the latest mutation writes it."""
        return f"{'_'.join(part.split('_')[:4])}_{self.version}"


def _partitions(alters: list[str]) -> list[str]:
    return [a.split("IN PARTITION ID '")[1][:6] for a in alters]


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
    assert _partitions(ch.alters) == ["202401", "202402", "202403"]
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


def test_a_mutation_that_reports_a_failure_stops_the_run(capsys):
    ch = FakeCH({"202401": set(), "202402": set()}, reads="rf")
    assert mp.main([*ARGS, "--yes"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert "mutation m0 reports: Code: 241" in capsys.readouterr().out
    # A rerun stops on it as well, issuing nothing.
    assert mp.main([*ARGS, "--yes"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert "find the table's unfinished mutations with a fail reason" in capsys.readouterr().out


# A replica of a replicated table can list a mutation late, drop it from a
# later read, or serve the parts from before it; none of that is a reason for
# a second mutation.
@pytest.mark.parametrize(
    ("reads", "stale"),
    [
        ("--d", 0),  # listed on the third read after the ALTER
        ("r-d", 0),  # listed running, missing from the next read, then done
        ("d", 1),  # done, and the next check of the parts sees the old ones
    ],
)
def test_a_replica_that_lags_gets_one_mutation_per_partition(reads, stale):
    ch = FakeCH({"202401": set(), "202402": set()}, reads=reads, stale=stale)
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert _partitions(ch.alters) == ["202401", "202402"]
    assert all(names == BOTH for names in ch.built.values())


def test_a_mutation_the_run_did_not_issue_is_not_taken_for_its_own(capsys):
    # The run's own mutation is listed from the third read after its ALTER. An
    # erasure's DELETE and another partition's build are listed from the read
    # after the ALTER on, an earlier build of the partition all along, and a
    # retention recalculation of the partition runs when the run reaches it.
    ch = FakeCH({"202401": set(), "202402": set()}, reads="--d")
    ch.add("DELETE WHERE org = 'o'", reads="-d")
    ch.add("MATERIALIZE INDEX content_excerpt_cased_text IN PARTITION ID '202312'", reads="-d")
    ch.add("MATERIALIZE INDEX other_text IN PARTITION ID '202401'", reads="d")
    ch.add("MATERIALIZE TTL IN PARTITION ID '202401'", reads="rd")
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert _partitions(ch.alters) == ["202401", "202402"]
    assert all(names == BOTH for names in ch.built.values())
    # Waiting for the recalculation as if it were a build would put the
    # partition's own build on a second attempt.
    assert "(attempt 2)" not in capsys.readouterr().out


def test_a_rerun_waits_for_the_mutation_a_stopped_run_left_running():
    ch = FakeCH({"202401": set(), "202402": set()})
    ch.add(
        "ALTER TABLE loom.memory_embeddings "
        "MATERIALIZE COLUMN content_excerpt_cased IN PARTITION ID '202401', "
        "MATERIALIZE INDEX content_excerpt_cased_text IN PARTITION ID '202401'",
        reads="rrd",
    )
    assert mp.main([*ARGS, "--yes"], ch=ch) == 0
    assert _partitions(ch.alters) == ["202402"]
    assert all(names == BOTH for names in ch.built.values())


def test_a_mutation_never_listed_stops_the_run(clock):
    ch = FakeCH({"202401": set(), "202402": set()}, reads="-")
    assert mp.main([*ARGS, "--yes", "--settle-s", "30"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert clock.t == 30


def test_a_mutation_no_longer_listed_stops_the_run(clock):
    # Listed running until the read at 5 s, then gone, as after a KILL MUTATION.
    ch = FakeCH({"202401": set(), "202402": set()}, reads="rrr-")
    assert mp.main([*ARGS, "--yes", "--settle-s", "30"], ch=ch) == 8
    assert len(ch.alters) == 1
    assert clock.t == 35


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


def test_each_probe_looks_up_a_token_of_its_own() -> None:
    # A fixed token ends up in stored text and keeps the part holding it.
    probes = [bc.index_probe_sql("loom.t", "lowerUTF8(c)", in_partition=False) for _ in range(2)]
    tokens = [re.search(r"\['([a-z]+)'\]", sql).group(1) for sql in probes]  # type: ignore[union-attr]
    assert tokens[0] != tokens[1]
    assert all(len(token) == 24 for token in tokens)


BLOOM_ARGS = ["--table", "memory", "--index", BLOOM]


def test_a_bloom_filter_index_is_built_a_partition_at_a_time() -> None:
    ch = FakeCH({"202402": set(), "202401": set(), "202403": {BLOOM}})
    assert mp.main([*BLOOM_ARGS, "--yes"], ch=ch) == 0
    assert ch.alters == [
        f"ALTER TABLE loom.memory MATERIALIZE INDEX {BLOOM} IN PARTITION ID '202401'",
        f"ALTER TABLE loom.memory MATERIALIZE INDEX {BLOOM} IN PARTITION ID '202402'",
    ]
    assert all(BLOOM in names for names in ch.built.values())
    # A part that lacks the index keeps every granule on each of the probes, one that has
    # it drops them on the first, and each probe reads through the bloom filter alone.
    probed = [part for part, _ in ch.bloom_probes]
    assert probed[:7] == ["202401_1_1_0"] * 3 + ["202402_1_1_0"] * 3 + ["202403_1_1_0"]
    sql = ch.bloom_probes[0][1]
    assert "use_primary_key = 0" in sql
    assert "ignore_data_skipping_indices = 'content_excerpt_cased_text,memory_key_ngram'" in sql


@pytest.mark.parametrize(("lucky", "alters"), [(bc.BLOOM_PROBES - 1, 0), (bc.BLOOM_PROBES, 1)])
def test_a_part_whose_filter_holds_the_probe_by_chance_is_probed_again(
    lucky: int, alters: int
) -> None:
    # Each probe of a part that has the index keeps it whole by chance up to `lucky`
    # times: one fewer than every probe of it leaves the part unbuilt.
    ch = FakeCH({"202401": {BLOOM}}, lucky=lucky)
    assert mp.main([*BLOOM_ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == alters


def test_an_index_that_is_neither_text_nor_a_bloom_filter_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ch = FakeCH({"202401": set()})
    assert mp.main(["--table", "memory", "--index", "memory_key_ngram"], ch=ch) == 3
    assert ch.alters == []
    assert "no text index or bloom filter index on a String column" in capsys.readouterr().out


def test_the_bloom_probe_judges_a_part_by_its_granules() -> None:
    assert bc.part_kept_whole(_granules(BLOOM, 63, 63), BLOOM) is True
    assert bc.part_kept_whole(_granules(BLOOM, 63, 4), BLOOM) is False
    # No granule reached the index, and a plan that reads no part: the part is not found.
    assert bc.part_kept_whole(_granules(BLOOM, 0, 0), BLOOM) is None
    assert bc.part_kept_whole(json.dumps([{"Plan": {"Node Type": "ReadNothing"}}]), BLOOM) is None
    # A plan that never consulted the index keeps what it reads.
    unconsulted = [{"Type": "PrimaryKey", "Initial Granules": 8, "Selected Granules": 5}]
    assert bc.part_kept_whole(json.dumps([{"Plan": {"Indexes": unconsulted}}]), BLOOM) is True


@pytest.mark.parametrize(
    ("unseen", "code", "alters", "waited"),
    [
        (1, 0, 1, 5.0),  # found on the next poll, which lists the parts again
        (99, 7, 2, 120.0),  # never found: built once more, then the run fails
    ],
)
def test_a_part_the_check_does_not_find_is_not_taken_for_built(
    clock: ManualClock, unseen: int, code: int, alters: int, waited: float
) -> None:
    # After each build the first `unseen` probes find no part, as a replica that has not
    # loaded the mutated part answers; such a part is unconfirmed, not built.
    ch = FakeCH({"202401": set()}, unseen=unseen)
    assert mp.main([*BLOOM_ARGS, "--yes"], ch=ch) == code
    assert len(ch.alters) == alters
    assert clock.t == waited


@pytest.mark.parametrize(("replacement", "code", "probes"), [(set(), 4, 3), ({BLOOM}, 0, 1)])
def test_a_part_replaced_while_the_plan_probes_is_judged_by_its_replacement(
    replacement: set[str], code: int, probes: int
) -> None:
    # A mutation (an erasure step) or a merge replaces the listed part before its probe,
    # which finds no part. The plan lists the partition's parts again and probes the
    # replacement: one a mutation wrote lacks the index as its source did, one a merge
    # wrote has it.
    ch = FakeCH({"202401": set()}, replaced={"202401": replacement})
    assert mp.main(BLOOM_ARGS, ch=ch) == code
    assert [part for part, _ in ch.bloom_probes] == ["202401_1_1_0"] + ["202401_1_1_0_2"] * probes


def test_a_part_the_plan_never_finds_counts_as_unbuilt(clock: ManualClock) -> None:
    # Every probe finds no part, as on a replica that lists parts it has not loaded: the
    # plan lists the partition's parts again for --settle-s, then lists the partition.
    ch = FakeCH({"202401": {BLOOM}}, unseen_first=99)
    assert mp.main(BLOOM_ARGS, ch=ch) == 4
    assert clock.t == 60.0


def test_a_part_found_with_the_index_is_probed_once_in_a_check() -> None:
    # The partition holds an older part with the index and a part without it, and the
    # build renames both. The check's first poll finds the renamed older part with the
    # index, then the newer part under its old name, as a replica that has not fetched the
    # build's copy of it yet answers, and polls again: the older part is not probed on
    # that poll.
    ch = FakeCH({"202401": set()}, older={"202401": {BLOOM}}, stale=1)
    assert mp.main([*BLOOM_ARGS, "--yes"], ch=ch) == 0
    assert len(ch.alters) == 1
    probed = [part for part, _ in ch.bloom_probes]
    assert probed.count("202401_0_0_0") == 1  # the plan's probe
    assert probed.count("202401_0_0_0_2") == 1


def test_the_check_after_a_build_waits_out_one_window(clock: ManualClock) -> None:
    # After each build, the check's first poll finds the part without the index (the build
    # wrote nothing) and every later probe finds no part. Looking again for that part
    # stays inside the check's --settle-s: the partition is built once more and the run
    # fails after two windows.
    ch = FakeCH({"202401": set()}, deaf={"202401"}, unseen=99, unseen_from=bc.BLOOM_PROBES)
    assert mp.main([*BLOOM_ARGS, "--yes"], ch=ch) == 7
    assert len(ch.alters) == 2
    assert clock.t == 120.0


def test_a_name_the_probe_cannot_carry_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    ch = FakeCH({"202401": set()})
    ch.index_names.append("memory_key_tokens\n")
    assert mp.main([*BLOOM_ARGS, "--yes"], ch=ch) == 3
    assert ch.alters == []
    assert "cannot go into the probe of memory_key_bloom" in capsys.readouterr().out


def test_a_partition_id_with_a_trailing_newline_is_refused() -> None:
    # `$` matches before a final newline, which would end up inside the ALTER.
    ch = FakeCH({"202401\n": set()})
    assert mp.main([*ARGS, "--yes"], ch=ch) == 3
    assert ch.alters == []


def test_each_bloom_probe_looks_up_a_value_of_its_own() -> None:
    probes = [bc.bloom_probe_sql("loom.t", "k", ["other"]) for _ in range(2)]
    values = [re.search(r"k = '([a-z]+)'", sql).group(1) for sql in probes]  # type: ignore[union-attr]
    assert values[0] != values[1]
    assert all(len(value) == 24 for value in values)
    # A table with no other index sends no list, which ClickHouse would refuse empty.
    assert "ignore_data_skipping_indices" not in bc.bloom_probe_sql("loom.t", "k", [])
    for column, ignored in [
        ("k", ["other', use_skip_indexes = '0"]),
        ("k", ["other\n"]),
        ("k\n", []),
    ]:
        with pytest.raises(ValueError, match="unexpected name"):
            bc.bloom_probe_sql("loom.t", column, ignored)
