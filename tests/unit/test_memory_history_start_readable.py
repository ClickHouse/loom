"""Where a read of memory at a past time says the namespace's history starts, beside an
older version the reader's label scope leaves out.

A read of memory at a past time reports `before_retained_history` for a time before the
history, and with `past_time_retained_from` (and always on `namespace.history_coverage`)
the time it starts at as `retained_from`. Both report on the history the reader reads: a
version kept for another person in the derived shadow, or a row of the namespace under a
removal the reader does not hold, answers as one never written. So the coverage, the
statements the read sends and their answers are those of a namespace without it. The
statements that read where the history starts pass over the hidden version, so they run
as private work under the op's name and count in no `Server-Timing`. The oldest version a
rollback is bounded by reads the namespace's own versions by its name alone, none of its
derived shadow's."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg
from server.core.diagnostics import codes_only
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns, resolve_instants
from server.memory.app import past_time
from server.memory.store import history
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, rows_read

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS, SHADOW = "o", "n", "n~derived"
# A removal the namespace's rows written under it carry, which the reader does not hold.
REMOVAL = "hr#3:default_label"
# The reader reads the shadow's label set 1, its own kept rows, and lacks the removal.
READER = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (REMOVAL,)})
_MINE = (1, ("user:owner#kept",))
_THEIRS = (2, ("user:someone#kept",))
# The hidden version, the time asked, the readable version, and now.
_OLDER, _ASKED, _READ = (datetime(2026, 1, d, tzinfo=UTC) for d in (1, 2, 3))
_NOW = datetime(2026, 2, 1, tzinfo=UTC)
_KEY = ("a", "-", "-", "k")

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " label_set_id, input_namespaces, reach_removed, created_at"
)


def _values(
    namespace: str, at: datetime, label: tuple[int, tuple[str, ...]], removed: tuple[str, ...] = ()
) -> str:
    """A version of the key `k` in `namespace`, recorded at `at`."""
    set_id, entries = label
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', 'k', 'semantic', 'v', {record_bound_ns(at)},"
        f" {set_id}, {list(entries)}, {list(removed)}, '{at:%Y-%m-%d %H:%M:%S}')"
    )


# The readable version, in the shadow under the reader's own label set.
_READABLE = _values(SHADOW, _READ, _MINE)
# An older version of the key the reader may not read: kept for another person in the
# shadow, or written to the namespace itself under the removal.
_HIDDEN = {
    "kept-for-another": _values(SHADOW, _OLDER, _THEIRS),
    "under-a-removal": _values(NS, _OLDER, (0, ()), (REMOVAL,)),
}


def _setup(*versions: str) -> list[str]:
    """The history holding `versions`, and the key's head: the readable version."""
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(versions)}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {_READABLE}",
    ]


class _Recorded(KeptCH):
    """A `KeptCH` over a database `setup` made, which keeps each statement it is sent,
    its parameters and its answer, and of each whether the request counts it, and
    whether it runs under the op's name where it does not."""

    def __init__(self, path: Path, setup: list[str]) -> None:
        path.mkdir()
        super().__init__(path, *setup)
        self.answers: list[tuple[str, dict[str, Any], list[Any]]] = []
        self.counted: list[bool] = []
        self.named: list[bool] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[Any]:
        rows = await super().query_all(sql, params, **kw)
        self.answers.append((sql, dict(params or {}), rows))
        self.counted.append(not codes_only())
        self.named.append(ch_module._op_named_var.get())
        return rows

    def starts(self) -> list[tuple[bool, bool]]:
        """Of each statement that reads where the history starts, whether the request
        counts it and whether it runs under the op's name."""
        return [
            (counted, named)
            for (sql, _, _), counted, named in zip(
                self.answers, self.counted, self.named, strict=True
            )
            if "min(version)" in sql or "AS held" in sql
        ]

    def counted_work(self) -> list[tuple[str, dict[str, Any], int]]:
        """Each statement the request counts, its parameters and the rows ClickHouse read
        to answer it, which the bytes its `Server-Timing` sums grow with."""
        return [
            (sql, params, rows_read(sql, params, path=self.path)[1])
            for (sql, params, _), counted in zip(self.answers, self.counted, strict=True)
            if counted
        ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Each read runs on clickhouse-local under the ClickHouse authority and the reader's
    label scope, with no erasure unfinished, no deletion to probe and every head held by
    the history: `world(setup)` installs a client over a database `setup` makes and
    returns it."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(READER, targets=targets)

    async def no_erasure(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    async def no_sizes(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [], [[] for _ in probes]

    async def none_behind(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(past_time, "_fence", no_erasure)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", no_sizes)
    monkeypatch.setattr(past_time.store, "heads_behind", none_behind)

    made = iter(range(100))

    def install(setup: list[str]) -> _Recorded:
        ch = _Recorded(tmp_path / f"world-{next(made)}", setup)
        monkeypatch.setattr(past_time, "get_client", lambda: ch)
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        return ch

    return install


def _instants() -> Any:
    instants = resolve_instants(known_as_of=_ASKED, now=_NOW)
    assert instants is not None
    return instants


@pytest.mark.parametrize("hidden", sorted(_HIDDEN))
async def test_namespace_coverage_dates_the_history_from_the_versions_the_reader_reads(
    world: Any, hidden: str
) -> None:
    """`namespace.history_coverage` at a time between the hidden version and the readable
    one: the time is before the retained history, which starts at the readable version,
    and the statements and their answers are those of a namespace that never held the
    hidden one. The statement that dates the history runs as private work under the op's
    name, so the statements the request counts, and the rows they read, are those of
    that namespace too. Fails when the start is read over every version of the
    namespace's names: the hidden version, recorded before the time asked, starts the
    history before it. Fails as well when the request counts that statement: the hidden
    version adds to the rows it reads."""
    answers = []
    for setup in (_setup(_HIDDEN[hidden], _READABLE), _setup(_READABLE)):
        ch = world(setup)
        out = await past_time.scope_coverage(ORG, NS, _instants())
        answers.append((out.at.model_dump(), ch.answers, ch.counted_work(), ch.starts()))
    (coverage, sent, counted, starts), without = answers
    assert [g["reason"] for g in coverage["gaps"]] == ["before_retained_history"]
    assert coverage["kinds"][0]["retained_from"] == _READ
    assert starts == [(False, True)]
    assert (coverage, sent, counted, starts) == without


@pytest.mark.parametrize("dated", [False, True])
@pytest.mark.parametrize("hidden", sorted(_HIDDEN))
async def test_a_read_by_key_beside_a_hidden_older_version_answers_as_without_it(
    world: Any, monkeypatch: pytest.MonkeyPatch, hidden: str, dated: bool
) -> None:
    """`memory.bulk_get` of the key at a time between its hidden version and its readable
    one serves nothing, says the time is before the retained history, with
    `past_time_retained_from` dates it from the readable version, and sends the
    statements a namespace without the hidden version sends. Fails when the hidden
    version, read at the bound by the names alone, counts as a version found: the read
    skips asking where the history starts and lists no gap. With the setting, fails when
    the start is read over every version."""
    monkeypatch.setattr(settings, "past_time_retained_from", dated)
    answers = []
    for setup in (_setup(_HIDDEN[hidden], _READABLE), _setup(_READABLE)):
        ch = world(setup)
        read = await past_time.read_keys(ORG, NS, _KEY[:3], ["k"], _instants(), widen=False)
        answer = read.answers["k"]
        answers.append(
            (
                (answer.verdict, answer.serves_value),
                read.coverage.model_dump(),
                [(sql, params) for sql, params, _ in ch.answers],
                ch.starts(),
            )
        )
    (served, coverage, sent, starts), without = answers
    assert served[1] is False
    assert [g["reason"] for g in coverage["gaps"]] == ["before_retained_history"]
    assert coverage["kinds"][0]["retained_from"] == (_READ if dated else None)
    # The oldest version, or a version by the bound and then any version at all, each
    # uncounted under the op's name.
    assert starts == [(False, True)] * (1 if dated else 2)
    assert (served, coverage, sent, starts) == without


async def test_a_rollback_bound_reads_the_namespaces_own_versions_by_its_name_alone(
    world: Any,
) -> None:
    """The oldest version of the namespace itself that bounds a rollback, the readable
    shadow beside it holding an older version the reader may not read and one it reads:
    the namespace's own version, whatever the shadow holds. Fails when it is read by the
    names of the reader's label condition: the shadow's hidden version is the oldest."""
    own = _values(NS, _READ, (0, ()))
    for setup in (_setup(_HIDDEN["kept-for-another"], _READABLE, own), _setup(own)):
        ch = world(setup)
        assert await history.earliest_version_in_namespace(ORG, NS, ch=ch) == record_bound_ns(_READ)
        (sql, params, _), *_rest = ch.answers
        assert SHADOW not in str(params) and "label_set_id" not in sql
