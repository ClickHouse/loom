"""The `pin` section of `curator.status` against a world with a row its caller's labels
hide and the same world without that row, on clickhouse-local. The section's answer and
the statements it sends are the same in both: a read receipt and a served day count only
for the row they name, by the name it is stored under and its memory id, and only when the
caller reads that row. So do the served days an instruction plan gives its lines."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params, label_scope, naming
from server.core.label_scope import LabelScope
from server.memory.api.models_instructions import InstructionLine
from server.memory.app import curator_status, instructions_plan, labels
from server.memory.store import curator as curator_store
from server.memory.store import receipt_reads as receipt_store
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "team"
SHADOW = naming.shadow_of(NS)
# A removal entry the reader does not hold, and the shadow's label set it reads.
ENTRY = "elsewhere#1:exclude"
LABEL_SET = 7
SHOWN, HIDDEN = (str(uuid.UUID(int=i)) for i in (1, 2))
TEXT = "c" * 64


class _Sent(KeptCH):
    """A KeptCH that keeps each read it answers, with its parameters."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, str]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, repr(sorted((params or {}).items()))))
        return await super().query_all(sql, params, **kw)


def _reader(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


def _row(
    memory_id: str,
    *,
    agent: str,
    version: int,
    namespace: str = NS,
    removed: bool = False,
    label_set: int = 0,
    status: str = "active",
) -> str:
    """One version of the key `k` under the identity `agent`, as a VALUES tuple of
    `_COLUMNS`."""
    reach = f"['{ENTRY}']" if removed else "[]"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', 'k', '{memory_id}', 'fact', 'v', "
        f"'{status}', '{TEXT}', {version}, {reach}, {label_set})"
    )


_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value, "
    "status, content_sha256, version, reach_removed, label_set_id"
)


async def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, kept: bool = False
) -> _Sent:
    """A namespace whose row `SHOWN` (agent `a`, versions 10 and 11) three readers were
    served, beside a row `HIDDEN` of the same key (agent `b`, version 20) the reader's
    labels leave out, which two other readers were served and which was served on three
    days; with `hidden` false the namespace never held `HIDDEN`. With `kept` the reader
    reads no row of the namespace itself: its row is a kept version of the shared row
    `SHOWN`, stored in the shadow under the same identity and memory id, and the shared
    row carries a removal the reader does not hold; with `hidden` false the namespace never
    held the shared row."""
    ch = _Sent(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("read_receipts"),
        ddl("memory_served_daily"),
    )
    rows, versions, receipts, served = [], [], [], []
    if kept:
        rows.append(_row(SHOWN, agent="a", version=12, namespace=SHADOW, label_set=LABEL_SET))
        versions.append(rows[-1])
        if hidden:
            rows.append(_row(SHOWN, agent="a", version=11, removed=True))
            versions += [_row(SHOWN, agent="a", version=10, removed=True), rows[-1]]
            receipts += [("r1", 10), ("r2", 11), ("r3", 11)]
            served += [(SHOWN, d) for d in range(3)]
    else:
        rows.append(_row(SHOWN, agent="a", version=11))
        versions += [_row(SHOWN, agent="a", version=10), rows[-1]]
        receipts += [("r1", 10), ("r2", 11), ("r3", 11)]
        if hidden:
            rows.append(_row(HIDDEN, agent="b", version=20, removed=True))
            versions.append(rows[-1])
            receipts += [("r4", 20), ("r5", 20)]
            served += [(HIDDEN, d) for d in range(3)]
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(rows)}")
    await ch.execute(f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(versions)}")
    if receipts:
        values = ", ".join(
            f"(now(), '{ORG}', '{NS}', 'memory', 'k', {v}, 'memory.search', '{who}', '{who}')"
            for who, v in receipts
        )
        await ch.execute(
            "INSERT INTO loom.read_receipts "
            "(ts, org, namespace, kind, item_key, version, operation, actor, user_id) "
            f"VALUES {values}"
        )
    if served:
        values = ", ".join(
            f"('{ORG}', '{NS}', '{i}', 'agent', today() - {d}, 1, now())" for i, d in served
        )
        await ch.execute(f"INSERT INTO loom.memory_served_daily VALUES {values}")
    monkeypatch.setattr(curator_store, "_default_client", lambda: ch)
    monkeypatch.setattr(receipt_store, "_default_client", lambda: ch)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    return ch


def _listed(section: Any) -> list[tuple[str, int, int | None, int | None]]:
    return [(f.memory_id, f.count, f.readers, f.sessions) for f in section.listed]


async def _pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, kept: bool = False
) -> tuple[Any, list[tuple[str, str]]]:
    ch = await _world(tmp_path / str(hidden), monkeypatch, hidden=hidden, kept=kept)
    section = await curator_status._pin(ORG, NS, 20)
    return section, sorted(ch.sent)


async def test_a_hidden_row_of_the_key_counts_none_of_its_readers_and_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a key's receipts all go to the one row the caller reads under it, or the
    day rule lists a hidden row's id: the readers of the hidden row then count on the
    caller's row, and the statements the section sends follow the hidden row."""
    _reader(monkeypatch, LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}))
    with_hidden, sent_with = await _pin(tmp_path, monkeypatch, hidden=True)
    without, sent_without = await _pin(tmp_path, monkeypatch, hidden=False)
    assert _listed(with_hidden) == _listed(without) == [(SHOWN, 0, 3, 0)]
    assert (with_hidden.partial, with_hidden.unavailable) == (without.partial, without.unavailable)
    assert sent_with == sent_without


async def test_a_kept_version_counts_none_of_the_shared_rows_readers_and_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's kept version shares its identity and memory id with the shared row
    its labels hide. Fails when a receipt or a served day is credited by key or by id
    alone: the shared row's readers and days then count on the kept version."""
    _reader(
        monkeypatch,
        LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, shadows={SHADOW: (LABEL_SET,)}),
    )
    with_hidden, sent_with = await _pin(tmp_path, monkeypatch, hidden=True, kept=True)
    without, sent_without = await _pin(tmp_path, monkeypatch, hidden=False, kept=True)
    assert _listed(with_hidden) == _listed(without) == []
    assert (with_hidden.partial, with_hidden.unavailable) == (without.partial, without.unavailable)
    assert sent_with == sent_without


async def test_a_reader_of_every_row_counts_each_row_by_its_own_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two rows the caller reads hold one key: each counts the receipts that name one of
    its versions, an older version included, and neither counts the other's. Fails when a
    key two rows hold counts for neither: `SHOWN` is then no candidate."""
    _reader(monkeypatch, LabelScope(targets=(NS,)))
    section, _ = await _pin(tmp_path, monkeypatch, hidden=True)
    # The other row's two readers on one day are under the breadth rule: not counted.
    assert _listed(section) == [(HIDDEN, 3, None, None), (SHOWN, 0, 3, 0)]


@pytest.mark.parametrize("pinned", [False, True], ids=["unpinned", "shared-row-pinned"])
async def test_an_id_the_reader_reads_under_both_names_counts_the_row_its_readers_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: bool
) -> None:
    """The reader reads the shared row `SHOWN` and their own kept version of it in the
    shadow, under one memory id. Three readers read the shared row; it was served on one
    day under the namespace, and the kept version on two others under the shadow. Fails
    when the id's candidate or days are taken by id alone: the listed fact then counts the
    kept version's days, or, with the shared row pinned, the kept version is listed for
    the shared row's readers."""
    _reader(monkeypatch, LabelScope(targets=(NS,), shadows={SHADOW: (LABEL_SET,)}))
    ch = _Sent(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("read_receipts"),
        ddl("memory_served_daily"),
    )
    shared = _row(SHOWN, agent="a", version=11)
    kept = _row(SHOWN, agent="a", version=12, namespace=SHADOW, label_set=LABEL_SET)
    await ch.execute(
        f"INSERT INTO loom.memory ({_COLUMNS}, pinned) "
        f"VALUES {shared[:-1]}, {int(pinned)}), {kept[:-1]}, 0)"
    )
    await ch.execute(f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {shared}, {kept}")
    await ch.execute(
        "INSERT INTO loom.read_receipts "
        "(ts, org, namespace, kind, item_key, version, operation, actor, user_id) VALUES "
        + ", ".join(
            f"(now(), '{ORG}', '{NS}', 'memory', 'k', 11, 'memory.search', '{who}', '{who}')"
            for who in ("r1", "r2", "r3")
        )
    )
    served = [(NS, 0), (SHADOW, 1), (SHADOW, 2)]
    values = ", ".join(
        f"('{ORG}', '{name}', '{SHOWN}', 'agent', today() - {d}, 1, now())" for name, d in served
    )
    await ch.execute(f"INSERT INTO loom.memory_served_daily VALUES {values}")
    monkeypatch.setattr(curator_store, "_default_client", lambda: ch)
    monkeypatch.setattr(receipt_store, "_default_client", lambda: ch)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    section = await curator_status._pin(ORG, NS, 20)
    assert _listed(section) == ([] if pinned else [(SHOWN, 1, 3, 0)])


# The rows whose served days an instruction plan reads: a live row, a row deleted since it
# was served, a row the reader's labels hide, a kept version of a hidden shared row, a
# labelled row of a set the reader reads and one of a set it does not.
GONE, KEPT, LABELLED, SEALED = (str(uuid.UUID(int=i)) for i in (3, 4, 5, 6))
# The label set of `SEALED`, which the narrowed reader does not read.
SEALED_SET = 8


async def _plan_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> _Sent:
    """Each row's days are recorded under the name it is stored in, as a read records
    them. `SHOWN` was served on two days and `GONE`, deleted since, on one; in the shadow,
    `KEPT`, a kept version under the shared row's identity and memory id, on one, and
    `LABELLED` on two. With `hidden` the namespace also holds `HIDDEN`, which carries a
    removal the reader does not hold, the shared row of `KEPT`, which carries it too, and
    in the shadow `SEALED`, of a set the reader does not read: each was served on three
    days."""
    ch = _Sent(tmp_path, ddl("memory"), ddl("memory_served_daily"))
    rows = [
        _row(SHOWN, agent="a", version=11),
        _row(GONE, agent="g", version=1),
        _row(KEPT, agent="k", version=12, namespace=SHADOW, label_set=LABEL_SET),
        _row(LABELLED, agent="l", version=13, namespace=SHADOW, label_set=LABEL_SET),
    ]
    served = [(NS, SHOWN, 0), (NS, SHOWN, 1), (NS, GONE, 2), (SHADOW, KEPT, 4)]
    served += [(SHADOW, LABELLED, 0), (SHADOW, LABELLED, 5)]
    if hidden:
        rows += [
            _row(HIDDEN, agent="b", version=20, removed=True),
            _row(KEPT, agent="k", version=11, removed=True),
            _row(SEALED, agent="s", version=14, namespace=SHADOW, label_set=SEALED_SET),
        ]
        served += [(NS, i, d) for i in (HIDDEN, KEPT) for d in range(3)]
        served += [(SHADOW, SEALED, d) for d in range(3)]
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(rows)}")
    await ch.execute(
        f"INSERT INTO loom.memory ({_COLUMNS}, tombstoned_at) "
        f"VALUES {_row(GONE, agent='g', version=2)[:-1]}, now())"
    )
    values = ", ".join(
        f"('{ORG}', '{name}', '{i}', 'agent', today() - {d}, 1, now())" for name, i, d in served
    )
    await ch.execute(f"INSERT INTO loom.memory_served_daily VALUES {values}")
    monkeypatch.setattr(curator_store, "_default_client", lambda: ch)
    return ch


def _line(memory_id: str, namespace: str) -> InstructionLine:
    return InstructionLine(memory_id=memory_id, marker="m", key="k", namespace=namespace)


async def _plan_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool
) -> tuple[dict[str, int], list[tuple[str, str]]]:
    """The served days the plan's labelling step gives an added, a removed and a stated
    line of each row, as it groups them by the namespace each is stored in."""
    ch = await _plan_world(tmp_path / str(hidden), monkeypatch, hidden=hidden)

    async def own(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(instructions_plan, "namespace_is_own", own)
    out = SimpleNamespace(
        added=[_line(SHOWN, NS), _line(LABELLED, SHADOW)],
        updated=[],
        removed=[_line(GONE, NS), _line(HIDDEN, NS), _line(SEALED, SHADOW)],
        already_stated=[_line(KEPT, SHADOW)],
        close=[],
    )
    planner = SimpleNamespace(org=ORG, out=out, heads={})
    planner._label_in = MethodType(instructions_plan._Planner._label_in, planner)
    await instructions_plan._Planner._label_entries(planner)  # type: ignore[arg-type]
    entries = [*out.added, *out.removed, *out.already_stated]
    return {e.memory_id: e.served_days for e in entries}, sorted(ch.sent)


async def test_the_plans_served_days_count_only_rows_the_caller_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each line reads the days of its own row, under the name the row is stored in. Fails
    when a line's days count a row the caller's labels hide, or the shared row of the
    caller's kept version, or when a labelled row's line loses its own days, or a removed
    line the days its deleted row was served: the plan then differs, and sends other
    statements, by whether the namespace holds a hidden row."""
    _reader(
        monkeypatch,
        LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, shadows={SHADOW: (LABEL_SET,)}),
    )
    with_hidden, sent_with = await _plan_days(tmp_path, monkeypatch, hidden=True)
    without, sent_without = await _plan_days(tmp_path, monkeypatch, hidden=False)
    expected = {SHOWN: 2, GONE: 1, HIDDEN: 0, KEPT: 1, LABELLED: 2, SEALED: 0}
    assert with_hidden == without == expected
    assert sent_with == sent_without
    # A reader of every row reads each row's own days: the kept version's are not the
    # shared row's.
    _reader(monkeypatch, LabelScope(targets=(NS,), shadows={SHADOW: (LABEL_SET, SEALED_SET)}))
    whole, _ = await _plan_days(tmp_path / "whole", monkeypatch, hidden=True)
    assert whole == {SHOWN: 2, GONE: 1, HIDDEN: 3, KEPT: 1, LABELLED: 2, SEALED: 3}


# A memory a labelled revision moved into the shadow, which the reader reads there, and one
# moved into a set of the shadow the reader does not read.
MOVED, MOVED_HIDDEN = (str(uuid.UUID(int=i)) for i in (9, 10))


def _moved_identity(agent: str) -> tuple[str, ...]:
    return (ORG, NS, agent, "-", "-", "k")


async def _moved_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, moved: str = MOVED
) -> _Sent:
    """`moved` was served under the namespace on days 0 and 1, until a labelled revision
    tombstoned it there (`SUPERSEDED_TRACE`) and stored it in the shadow, where it was
    served on days 0 and 2. `MOVED_HIDDEN` was served under the namespace on day 3 before
    its own move; with `hidden` the shadow holds it in a set the reader does not read,
    served on days 0 to 2 there, and without it the namespace never moved it anywhere."""
    ch = _Sent(tmp_path, ddl("memory"), ddl("memory_served_daily"))
    tombstones = [_row(moved, agent="m", version=2), _row(MOVED_HIDDEN, agent="h", version=2)]
    await ch.execute(
        f"INSERT INTO loom.memory ({_COLUMNS}, tombstoned_at, source_trace) VALUES "
        + ", ".join(f"{t[:-1]}, now(), '{labels.SUPERSEDED_TRACE}')" for t in tombstones)
    )
    rows = [_row(moved, agent="m", version=3, namespace=SHADOW, label_set=LABEL_SET)]
    served = [(NS, moved, 0), (NS, moved, 1), (SHADOW, moved, 0), (SHADOW, moved, 2)]
    served.append((NS, MOVED_HIDDEN, 3))
    if hidden:
        rows.append(
            _row(MOVED_HIDDEN, agent="h", version=3, namespace=SHADOW, label_set=SEALED_SET)
        )
        served += [(SHADOW, MOVED_HIDDEN, d) for d in range(3)]
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(rows)}")
    values = ", ".join(
        f"('{ORG}', '{name}', '{i}', 'agent', today() - {d}, 1, now())" for name, i, d in served
    )
    await ch.execute(f"INSERT INTO loom.memory_served_daily VALUES {values}")
    monkeypatch.setattr(curator_store, "_default_client", lambda: ch)
    return ch


async def _moved_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool
) -> tuple[dict[str, int], dict[str, int], list[tuple[str, str]]]:
    """The days the plan's labelling step gives the two lines, which name the namespace,
    with the heads `read_moved` leaves: `MOVED`'s is its shadow row, and `MOVED_HIDDEN`'s
    stays its tombstone, whose shadow row the plan's scope leaves out. Beside them, the
    days `served_days_readable` answers for both of `MOVED_HIDDEN`'s names."""
    ch = await _moved_world(tmp_path / str(hidden), monkeypatch, hidden=hidden)

    async def own(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(instructions_plan, "namespace_is_own", own)
    lines = [_line(MOVED, NS), _line(MOVED_HIDDEN, NS)]
    out = SimpleNamespace(added=[], updated=[], removed=lines, already_stated=[], close=[])
    heads = {
        _moved_identity("m"): SimpleNamespace(namespace=SHADOW, memory_id=MOVED),
        _moved_identity("h"): SimpleNamespace(namespace=NS, memory_id=MOVED_HIDDEN),
    }
    planner = SimpleNamespace(org=ORG, out=out, heads=heads)
    planner._label_in = MethodType(instructions_plan._Planner._label_in, planner)
    await instructions_plan._Planner._label_entries(planner)  # type: ignore[arg-type]
    both = await curator_store.served_days_readable(
        ORG, [(NS, MOVED_HIDDEN), (SHADOW, MOVED_HIDDEN)], window_days=14
    )
    return {e.memory_id: e.served_days for e in lines}, both, sorted(ch.sent)


async def test_a_moved_memorys_days_count_both_names_the_reader_reads_it_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A day served under both names counts once. Fails when a moved line counts its days
    under one name alone, sums a day served under both, or counts the days of a shadow row
    the reader's labels hide: the answer then differs, and so do the statements, by
    whether the shadow holds that row."""
    _reader(monkeypatch, LabelScope(targets=(NS,), shadows={SHADOW: (LABEL_SET,)}))
    days, both, sent = await _moved_days(tmp_path, monkeypatch, hidden=True)
    days_without, both_without, sent_without = await _moved_days(
        tmp_path, monkeypatch, hidden=False
    )
    assert days == days_without == {MOVED: 3, MOVED_HIDDEN: 1}
    assert both == both_without == {MOVED_HIDDEN: 1}
    assert sent == sent_without


async def test_a_moved_memorys_days_are_read_in_one_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As many other lines, of lower ids, as put the moved memory's pair under the
    namespace last in the first slice a cut of the sorted pairs makes, and its pair under
    the shadow first in the next. Fails when the two pairs are bound in different slices:
    each slice then answers its own row of the id, and the line keeps the days of one
    name."""
    _reader(monkeypatch, LabelScope(targets=(NS,), shadows={SHADOW: (LABEL_SET,)}))
    moved = str(uuid.UUID(int=10**6))
    ch = await _moved_world(tmp_path, monkeypatch, hidden=False, moved=moved)
    lower = [(NS, str(uuid.UUID(int=i))) for i in range(100, 10_100)]
    first = len(next(ch_params.chunks(lower)))
    pairs = [*lower[: first - 1], (NS, moved), (SHADOW, moved)]
    assert next(ch_params.chunks(sorted(pairs, key=lambda p: (p[1], p[0]))))[-1] == (NS, moved)
    days = await curator_store.served_days_readable(ORG, pairs, window_days=14)
    assert len(ch.sent) == 2
    assert days == {moved: 3}


async def _proposals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool) -> Any:
    """The pending proposals the weekly reminder counts, as the namespace's reader who
    reads least would. `SHOWN` is a proposal every reader reads; with `hidden` the
    namespace also holds `HIDDEN`, a proposal that carries the lapsed entry `ENTRY`, and
    `SEALED`, one of the derived shadow."""
    ch = _Sent(tmp_path, ddl("memory"))
    rows = [_row(SHOWN, agent="a", version=1, status="proposed")]
    if hidden:
        rows += [
            _row(HIDDEN, agent="b", version=1, removed=True, status="proposed"),
            _row(
                SEALED,
                agent="s",
                version=1,
                namespace=SHADOW,
                label_set=LABEL_SET,
                status="proposed",
            ),
        ]
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(rows)}")
    monkeypatch.setattr(curator_store, "_default_client", lambda: ch)
    return ch


@pytest.mark.parametrize("lapsed", [{NS: (ENTRY,)}, {}], ids=["lapsed", "not-named"])
async def test_the_reminders_proposal_count_holds_no_row_a_reader_may_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lapsed: dict[str, tuple[str, ...]]
) -> None:
    """The reminder posts to readers it cannot name. Fails when its proposal count takes a
    proposal that carries an entry whose removal lapsed, or a removal of a namespace whose
    lapsed entries the block does not name: the count then differs, and sends another
    statement, by whether the namespace holds a proposal some reader does not read."""
    counts = []
    for hidden in (True, False):
        ch = await _proposals(tmp_path / str(hidden), monkeypatch, hidden=hidden)
        with label_scope.every_reader_reads(lapsed):
            counts.append((await curator_store.proposal_queue(ORG, NS))["pending"])
        counts.append(sorted(ch.sent))
    assert counts[0] == counts[2] == 1
    assert counts[1] == counts[3]
    # The worker's own filter takes the proposal some reader does not read.
    await _proposals(tmp_path / "plain", monkeypatch, hidden=True)
    assert (await curator_store.proposal_queue(ORG, NS))["pending"] == 2
