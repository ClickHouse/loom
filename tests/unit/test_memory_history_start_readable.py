"""Where a read of memory at a past time says the namespace's history starts, beside an
older version the reader's label scope leaves out.

A read of memory at a past time reports `before_retained_history` for a time before the
history, and with `past_time_retained_from` (and always on `namespace.history_coverage`)
the time it starts at as `retained_from`. Both report on the history the reader reads: a
version kept for another person in the derived shadow, or a row of the namespace under a
removal the reader does not hold, answers as one never written. So the coverage, the
statements the read sends and their answers are those of a namespace without it. The
statements that read where the history starts pass over the hidden version, so inside a
request they run uncounted in it, under the op's name, and count in no `Server-Timing`. A
read by key widens past the caller's identity when its newest version under each of the
namespace's names is hidden, as a read with no time field does. The oldest version under
one name, which a rollback reads for the namespace and for its derived shadow each by its
own name, reads that name alone."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg, request_work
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
# A time after both, whose record has settled.
_SETTLED = datetime(2026, 1, 10, tzinfo=UTC)
_KEY = ("a", "-", "-", "k")

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " label_set_id, input_namespaces, reach_removed, created_at"
)


def _values(
    namespace: str,
    at: datetime,
    label: tuple[int, tuple[str, ...]],
    removed: tuple[str, ...] = (),
    *,
    agent: str = "a",
) -> str:
    """A version of the key `k` in `namespace` under `agent`, recorded at `at`."""
    set_id, entries = label
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', 'k', 'semantic', 'v',"
        f" {record_bound_ns(at)}, {set_id}, {list(entries)}, {list(removed)},"
        f" '{at:%Y-%m-%d %H:%M:%S}')"
    )


# The readable version, in the shadow under the reader's own label set.
_READABLE = _values(SHADOW, _READ, _MINE)
# An older version of the key the reader may not read: kept for another person in the
# shadow, or written to the namespace itself under the removal.
_HIDDEN = {
    "kept-for-another": _values(SHADOW, _OLDER, _THEIRS),
    "under-a-removal": _values(NS, _OLDER, (0, ()), (REMOVAL,)),
}


def _setup(*versions: str, heads: tuple[str, ...] = (_READABLE,)) -> list[str]:
    """The history holding `versions`, and the heads `heads`, by default the key's
    readable version."""
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(versions)}",
        f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(heads)}",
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
        with request_work.http_owner({}):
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
        with request_work.http_owner({}):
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


@pytest.mark.parametrize("hidden", sorted(_HIDDEN))
async def test_a_list_beside_a_hidden_older_version_answers_as_without_it(
    world: Any, hidden: str
) -> None:
    """`memory.list` at a time between the key's hidden version and its readable one
    lists nothing and says the time is before the retained history, and the statements
    that read where the history starts, and their answers, are those of a namespace
    without the hidden version. The page names its keys by the namespace's names alone
    (`store.scope_reduction`) and walks the key the hidden version names, which those
    statements do not depend on. Fails when the hidden version, walked at the bound,
    counts as a version found: the page skips asking where the history starts and its
    history start is empty."""
    rule = past_time.ReadRule(("active",), ("active",), expiry_applies=False)
    answers = []
    for setup in (_setup(_HIDDEN[hidden], _READABLE), _setup(_READABLE)):
        ch = world(setup)
        with request_work.http_owner({}):
            page = await past_time.read_scope(
                past_time.store.ScopeQuery(ORG, NS, *_KEY[:3]),
                _instants(),
                after=None,
                limit=10,
                stated_dates_only=False,
                rule=rule,
                lists=lambda answer: answer.found,
            )
        answers.append(
            (
                (page.listed, page.history, page.position),
                [a for a in ch.answers if "min(version)" in a[0] or "AS held" in a[0]],
                ch.starts(),
            )
        )
    (listed, sent, starts), without = answers
    assert listed == ((), past_time.HistoryStart(after_asked=True), None)
    assert starts == [(False, True)] * 2
    assert (listed, sent, starts) == without


@pytest.mark.parametrize("hidden", sorted(_HIDDEN))
async def test_a_search_beside_a_hidden_older_version_answers_as_without_it(
    world: Any, hidden: str
) -> None:
    """`memory.search` at a time between the key's hidden version and its readable one,
    over the key as a candidate: no candidate is served, the time is before the retained
    history, and the statements are those of a namespace without the hidden version.
    Fails when the hidden version, walked at the bound, counts as a version found: the
    search skips asking where the history starts."""
    served = ("active", "conflicted")
    rule = past_time.ReadRule(served, served, expiry_applies=True, ends_apply=True)
    answers = []
    for setup in (_setup(_HIDDEN[hidden], _READABLE), _setup(_READABLE)):
        ch = world(setup)
        with request_work.http_owner({}):
            read = await past_time.read_ranked(
                ORG,
                NS,
                _instants(),
                [(_KEY, "matched")],
                limit=5,
                stated_dates_only=False,
                rule=rule,
                matches=lambda _row: True,
                horizon_s=None,
            )
        answers.append(
            (
                (read.served, read.left_out, read.history, read.pool),
                [(sql, params) for sql, params, _ in ch.answers],
                ch.starts(),
            )
        )
    (found, sent, starts), without = answers
    assert found == ({}, (), past_time.HistoryStart(after_asked=True), 0)
    assert starts == [(False, True)] * 2
    assert (found, sent, starts) == without


@pytest.mark.parametrize("hidden", sorted(_HIDDEN))
async def test_a_read_by_key_widens_past_an_identity_that_holds_only_a_version_it_hides(
    world: Any, hidden: str
) -> None:
    """`memory.get` at a past time of a key whose one version under the caller's agent the
    reader may not read, and which another agent of the same user wrote in a version the
    reader reads: the read serves the other agent's version, with the statements and
    answers of a namespace without the hidden one, as a read with no time field, whose
    own head the label scope leaves out, falls back to the any-agent row. Fails when the
    hidden version counts as one the caller's identity holds: the read stays on it,
    serves nothing and sends no lookup of another identity."""
    other = _values(NS, _READ, (0, ()), agent="b")
    instants = resolve_instants(known_as_of=_SETTLED, now=_NOW)
    assert instants is not None
    answers = []
    for setup in (
        _setup(_HIDDEN[hidden], other, heads=(_HIDDEN[hidden], other)),
        _setup(other, heads=(other,)),
    ):
        ch = world(setup)
        with request_work.http_owner({}):
            read = await past_time.read_keys(ORG, NS, _KEY[:3], ["k"], instants)
        answer = read.answers["k"]
        row = answer.row
        answers.append(
            (
                (answer.verdict, answer.serves_value, row and (row.agent, row.version)),
                read.coverage.model_dump(),
                [(sql, params) for sql, params, _ in ch.answers],
            )
        )
    (served, coverage, sent), without = answers
    assert served == ("value", True, ("b", record_bound_ns(_READ)))
    assert (served, coverage, sent) == without


# Under each name, a version the reader reads and one it may not read.
_UNDER = {
    NS: ((0, ()), {"label": (0, ()), "removed": (REMOVAL,)}),
    SHADOW: (_MINE, {"label": _THEIRS}),
}


def _widened(ch: _Recorded) -> bool:
    """Whether the read looked up another identity to widen to (`store.holders_at`)."""
    return any("argMax(identity" in sql for sql, _, _ in ch.answers)


@pytest.mark.parametrize("name", sorted(_UNDER))
async def test_a_read_by_key_widens_past_an_identity_whose_newest_version_it_hides(
    world: Any, name: str
) -> None:
    """`memory.get` at a past time of a key the caller's agent wrote under one name in a
    version the reader reads and then in a newer one it may not read, and which another
    agent of the same user wrote in a version the reader reads: the read looks up another
    identity and serves the other agent's version, as a read with no time field, whose
    own head is the hidden version, falls back to the any-agent row. Fails when the
    caller's identity holds the key by any version the reader reads: the read stays on
    it, where the hidden version decides and nothing is served."""
    readable, hidden = _UNDER[name]
    newer = _values(name, _ASKED, hidden["label"], hidden.get("removed", ()))
    other = _values(NS, _READ, (0, ()), agent="b")
    setup = _setup(_values(name, _OLDER, readable), newer, other, heads=(newer, other))
    ch = world(setup)
    instants = resolve_instants(known_as_of=_SETTLED, now=_NOW)
    assert instants is not None
    with request_work.http_owner({}):
        read = await past_time.read_keys(ORG, NS, _KEY[:3], ["k"], instants)
    answer = read.answers["k"]
    assert answer.row is not None and answer.serves_value
    assert (answer.row.agent, answer.row.version) == ("b", record_bound_ns(_READ))
    assert _widened(ch)


async def test_a_read_by_key_stays_on_an_identity_whose_newest_version_under_a_name_it_reads(
    world: Any,
) -> None:
    """`memory.get` at a past time of a key the caller's agent holds under the namespace's
    own name in a version the reader may not read, and under its derived shadow in an
    older one it reads, beside another agent's readable version written after the
    shadow's, which a lookup of another identity would choose: the caller's identity
    holds the key, so the read looks up no other identity and serves nothing of the
    other agent, as `holders_at` counts an identity by each name's newest version. Each
    name is judged apart, as the live read resolves a head under each name: the hidden
    version hides the key under the namespace's name alone, and the shadow's version is
    served. Fails when the identity is judged by its newest version across the names: the
    read widens and serves the other agent's version."""
    hidden = _values(NS, _READ, (0, ()), (REMOVAL,))
    shadow = _values(SHADOW, _ASKED, _MINE)
    other = _values(NS, _READ, (0, ()), agent="b")
    ch = world(_setup(hidden, shadow, other, heads=(hidden, shadow, other)))
    instants = resolve_instants(known_as_of=_SETTLED, now=_NOW)
    assert instants is not None
    with request_work.http_owner({}):
        read = await past_time.read_keys(ORG, NS, _KEY[:3], ["k"], instants)
    answer = read.answers["k"]
    row = answer.row
    assert row is not None and answer.serves_value
    assert (row.namespace, row.agent, row.version) == (SHADOW, "a", record_bound_ns(_ASKED))
    assert not _widened(ch)


async def test_the_oldest_version_under_a_name_reads_that_name_alone(world: Any) -> None:
    """The oldest version stored under the namespace's name, which a rollback reads beside
    the oldest of its derived shadow, the readable shadow holding an older version the
    reader may not read and one it reads: the namespace's own version, whatever the
    shadow holds. Fails when it is read by the names of the reader's label condition: the
    shadow's hidden version is the oldest."""
    own = _values(NS, _READ, (0, ()))
    for setup in (_setup(_HIDDEN["kept-for-another"], _READABLE, own), _setup(own)):
        ch = world(setup)
        assert await history.earliest_version_in_namespace(ORG, NS, ch=ch) == record_bound_ns(_READ)
        (sql, params, _), *_rest = ch.answers
        assert SHADOW not in str(params) and "label_set_id" not in sql
