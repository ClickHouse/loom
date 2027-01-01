"""The `pin` section of `curator.status` against a world with a row its caller's labels
hide under the same key as a row the caller reads, and the same world without the hidden
row, on clickhouse-local. A read receipt counts for the one row whose version it names,
and only when the caller reads that row, so the section answers the same in both."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.memory.app import curator_status, receipt_reads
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

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value, "
    "status, content_sha256, version, reach_removed, label_set_id"
)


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
) -> str:
    """One version of the key `k` under the identity `agent`, as a VALUES tuple of
    `_COLUMNS`."""
    reach = f"['{ENTRY}']" if removed else "[]"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', 'k', '{memory_id}', 'fact', 'v', "
        f"'active', '{TEXT}', {version}, {reach}, {label_set})"
    )


async def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, kept: bool = False
) -> None:
    """A namespace whose row `SHOWN` (agent `a`, versions 10 and 11) three readers were
    served, beside a row `HIDDEN` of the same key (agent `b`, version 20) that carries a
    removal entry, which two other readers were served and which was served on three
    days; with `hidden` false the namespace never held `HIDDEN`. With `kept` the reader's
    row is a kept version of `SHOWN` in the shadow, under the same identity and memory id,
    and the shared row `SHOWN` carries the removal entry; with `hidden` false the namespace
    never held the shared row."""
    ch = KeptCH(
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


async def _history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipts: list[tuple[str, int]]
) -> None:
    """A namespace whose row `SHOWN` is at version 11, whose version 10 carried the removal
    entry, and the recall reads of `receipts` (reader, version)."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"), ddl("read_receipts"))
    head = _row(SHOWN, agent="a", version=11)
    versions = [_row(SHOWN, agent="a", version=10, removed=True), head]
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {head}")
    await ch.execute(f"INSERT INTO loom.memory_versions ({_COLUMNS}) VALUES {', '.join(versions)}")
    values = ", ".join(
        f"(now(), '{ORG}', '{NS}', 'memory', 'k', {v}, 'memory.search', '{who}', '{who}')"
        for who, v in receipts
    )
    await ch.execute(
        "INSERT INTO loom.read_receipts "
        "(ts, org, namespace, kind, item_key, version, operation, actor, user_id) "
        f"VALUES {values}"
    )
    monkeypatch.setattr(receipt_store, "_default_client", lambda: ch)


def _listed(section: Any) -> list[tuple[str, int, int | None, int | None]]:
    return [(f.memory_id, f.count, f.readers, f.sessions) for f in section.listed]


async def _pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, kept: bool = False
) -> Any:
    await _world(tmp_path / str(hidden), monkeypatch, hidden=hidden, kept=kept)
    return await curator_status._pin(ORG, NS, 20)


async def test_a_hidden_row_of_the_key_adds_none_of_its_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a key's receipts all go to the one row the caller reads under it: the
    readers of the hidden row then count on the caller's row, which reads 5."""
    _reader(monkeypatch, LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}))
    with_hidden = await _pin(tmp_path, monkeypatch, hidden=True)
    without = await _pin(tmp_path, monkeypatch, hidden=False)
    assert _listed(with_hidden) == _listed(without) == [(SHOWN, 0, 3, 0)]
    assert (with_hidden.partial, with_hidden.unavailable) == (without.partial, without.unavailable)


async def test_a_kept_version_takes_none_of_the_shared_rows_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's kept version shares its identity and memory id with the shared row
    its labels hide. Fails when a receipt is credited by key or by id alone: the shared
    row's readers then count on the kept version, which is listed for them."""
    _reader(
        monkeypatch,
        LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, shadows={SHADOW: (LABEL_SET,)}),
    )
    with_hidden = await _pin(tmp_path, monkeypatch, hidden=True, kept=True)
    without = await _pin(tmp_path, monkeypatch, hidden=False, kept=True)
    assert _listed(with_hidden) == _listed(without) == []
    assert (with_hidden.partial, with_hidden.unavailable) == (without.partial, without.unavailable)


async def test_a_reader_of_every_row_counts_each_row_by_its_own_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two rows the caller reads hold one key: each counts the receipts that name one of
    its versions, an older version included, and neither counts the other's. Fails when a
    key two rows hold counts for neither: `SHOWN` is then no candidate."""
    _reader(monkeypatch, LabelScope(targets=(NS,)))
    section = await _pin(tmp_path, monkeypatch, hidden=True)
    # The other row's two readers on one day are under the breadth rule: not counted.
    assert _listed(section) == [(HIDDEN, 3, None, None), (SHOWN, 0, 3, 0)]


async def test_a_version_the_caller_may_not_read_adds_none_of_its_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller reads `SHOWN` at its head, and not its older version, which carried a
    removal entry the caller does not hold. Fails when every version of a row the caller
    reads counts: the older version's reader then joins the row's three."""
    _reader(monkeypatch, LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}))
    await _history(tmp_path, monkeypatch, [("r1", 10), ("r2", 11), ("r3", 11), ("r4", 11)])
    rows = await receipt_reads.row_readers(
        ORG, NS, ["k"], window_days=7, min_readers=3, min_days=3, limit=5, statuses=["active"]
    )
    assert [(r["id"], r["readers"], r["days"]) for r in rows] == [(SHOWN, 3, 1)]
    # A reader of every version counts all four.
    _reader(monkeypatch, LabelScope(targets=(NS,)))
    rows = await receipt_reads.row_readers(
        ORG, NS, ["k"], window_days=7, min_readers=3, min_days=3, limit=5, statuses=["active"]
    )
    assert [(r["id"], r["readers"], r["days"]) for r in rows] == [(SHOWN, 4, 1)]
