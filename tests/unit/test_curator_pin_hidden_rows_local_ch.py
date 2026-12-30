"""The `pin` section of `curator.status` against a world with a row its caller's labels
hide and the same world without that row, on clickhouse-local. The section's answer and
the statements it sends are the same in both: a read receipt and a served day count only
for the row they name, by the name it is stored under and its memory id, and only when the
caller reads that row."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.memory.app import curator_status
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
) -> str:
    """One version of the key `k` under the identity `agent`, as a VALUES tuple of
    `_COLUMNS`."""
    reach = f"['{ENTRY}']" if removed else "[]"
    return (
        f"('{ORG}', '{namespace}', '{agent}', '-', '-', 'k', '{memory_id}', 'fact', 'v', "
        f"'active', '{TEXT}', {version}, {reach}, {label_set})"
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
