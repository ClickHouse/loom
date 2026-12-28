"""memory.keys' statement. On clickhouse-local against the real loom.memory table: the
identity and key of every row memory.list serves `loom export`, superseded and duplicate
rows included, deleted, rejected and proposed rows left out, each key once per identity.
And as text: the terms of its WHERE beside those of the listing the export checks
against it, under the plain namespace filter and under a scope that reads a set on the
reader's own rows alone."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope, per_item_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

local = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return run(self.setup, sql, params)


def _row(
    key: str,
    version: int,
    *,
    status: str = "active",
    deleted: bool = False,
    namespace: str = "n",
    label_set: int = 0,
) -> str:
    tombstoned = "now()" if deleted else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, memory_key, version, status,"
        f" tombstoned_at, label_set_id) VALUES ('o', '{namespace}', 'a', 'x', '{key}',"
        f" {version}, '{status}', {tombstoned}, {label_set})"
    )


@local
@pytest.mark.asyncio
async def test_live_keys_reads_what_the_export_lists() -> None:
    ch = _LocalCH(
        ddl("memory"),
        _row("live", 1),
        _row("old", 1, status="superseded"),
        _row("copy", 1, status="duplicate"),
        _row("trial", 1, status="proposed"),
        _row("refused", 1, status="rejected"),
        _row("turned-down", 1),
        _row("turned-down", 2, status="rejected"),
        _row("gone", 1),
        _row("gone", 2, deleted=True),
    )
    rows = await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=10, ch=ch)  # type: ignore[arg-type]
    assert sorted(r["memory_key"] for r in rows) == ["copy", "live", "old"]


@local
@pytest.mark.asyncio
async def test_live_keys_reads_one_more_than_the_limit() -> None:
    ch = _LocalCH(ddl("memory"), *(_row(f"k{i}", 1) for i in range(3)))
    rows = await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=2, ch=ch)  # type: ignore[arg-type]
    assert len(rows) == 3


@local
@pytest.mark.asyncio
async def test_live_keys_names_a_key_once_beside_its_kept_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's kept version of a key under the shadow and the shared one under the
    target are two live rows of one identity and key, both read by the person: the key is
    named once, and the limit counts it once."""
    kept, shadow = 22, shadow_of("n")
    scope = LabelScope(targets=("n",), shadows={shadow: (kept,)}, kept={shadow: frozenset({kept})})

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = _LocalCH(
        ddl("memory"),
        _row("close", 1),
        _row("close", 2, namespace=shadow, label_set=kept),
        _row("open", 1),
    )
    rows = await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=2, ch=ch)  # type: ignore[arg-type]
    assert [(r["user_id"], r["memory_key"]) for r in rows] == [("x", "close"), ("x", "open")]


def _where_terms(sql: str) -> set[str]:
    """The terms of a statement's WHERE."""
    where = " ".join(sql.split()).split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
    return set(where.split(" AND "))


# A scope whose shadow set 7 a collection limit refuses: read on the rows `sa:x` wrote.
CLAMPED = LabelScope(
    targets=("n",), own_only={"n~derived": frozenset({7})}, own_actor="sa:x", org="o"
)


@pytest.mark.parametrize("label", [None, CLAMPED], ids=["plain", "own-rows-alone"])
@pytest.mark.asyncio
async def test_live_keys_filters_as_the_exports_listing_does(
    label: LabelScope | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.keys and the listing `loom export` checks against it filter
    differently. A row only memory.keys reads, such as a rejected row, is taken for one the
    pages skipped on every attempt, so no bundle is marked complete. A row only the
    listing serves, such as the caller's own row of a set a limit refuses, can be skipped
    by a shifted page in a bundle marked complete."""
    if label is not None:

        async def load(_org: str, _targets: tuple[str, ...] | None) -> LabelScope:
            return label

        monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordingCH(strict=False)
    everyone = memory_repo.Identity(org="o", namespace="n", agent="*", user_id="*", session_id="*")
    # As the export's memory.list reaches the store: superseded and duplicate rows asked
    # for, proposed and deleted rows not.
    await memory_repo.list_by_namespace(
        everyone, scope=WHOLE_NAMESPACE, include_proposed=False, ch=ch
    )
    await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=10, ch=ch)
    listed, keys = (_where_terms(statement.sql) for statement in ch.calls)
    assert "status != 'rejected'" in keys
    assert keys == listed
    if label is not None:
        assert any("actor = {ls_o:String}" in term for term in keys)


# A scope whose shadow set 9 carries items the caller's per-item check admits.
PER_ITEM = LabelScope(
    targets=("n",),
    shadows={"n~derived": (7, 9)},
    per_item={"n~derived": frozenset({9})},
    own_actor="sa:x",
    org="o",
)


def _label_params(params: dict[str, Any]) -> dict[str, Any]:
    """The values a statement binds for its label condition."""
    return {k: v for k, v in params.items() if k.startswith(("ls_", "lk_"))}


@pytest.mark.parametrize("rows", list(Rows), ids=[r.value for r in Rows])
@pytest.mark.asyncio
async def test_live_keys_leaves_out_the_per_item_rows_the_listing_leaves_out(
    rows: Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.keys leaves out other rows that carry per-item entries than the
    memory.list pages under the same scope do: under `own` both keep the caller's own rows
    alone, by their writer, under `none` neither keeps one, under `admitted` both keep
    every one the caller's check admits. An exporter would take a row only one of them
    reads for one its pages skipped, or mark complete a bundle short of one."""

    async def load(_org: str, _targets: tuple[str, ...] | None) -> LabelScope:
        return PER_ITEM

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordingCH(strict=False)
    everyone = memory_repo.Identity(org="o", namespace="n", agent="*", user_id="*", session_id="*")
    items = Items.ADMITTED if rows is Rows.ADMITTED else Items.NONE
    with per_item_scope.bound(PerItemScope(items, rows, own_actor="sa:x", counts=True)):
        await memory_repo.list_by_namespace(
            everyone, scope=WHOLE_NAMESPACE, include_proposed=False, ch=ch
        )
        await memory_repo.live_keys("o", "n", scope=WHOLE_NAMESPACE, limit=10, ch=ch)
    listed, keys = ch.calls
    assert _where_terms(keys.sql) == _where_terms(listed.sql)
    assert _label_params(keys.params) == _label_params(listed.params)
    bound = [v for v in _label_params(keys.params).values() if isinstance(v, list)]
    assert any(9 in v for v in bound) is (rows is not Rows.NONE)
    assert ("actor = {ls_o:String}" in keys.sql) is (rows is Rows.OWN)
