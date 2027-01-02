"""memory.owner_report's `reads` on clickhouse-local against the production tables: an
exposure row records the keys a read returned, not the rows, so a key counts as a read of
the owner's memory only where every row stored under it is one of the owner's rows the
caller's label scope reads."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.auth import context as auth_context
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import owner_report
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

OWNER = "u1"
SHADOW = shadow_of("n")
# A removal entry the owner does not hold, and the shadow's label sets the owner reads and
# does not read.
REMOVED = "n#0:hr"
READ_SET, HIDDEN_SET = 7, 8


def _memory(
    key: str,
    user: str,
    *,
    namespace: str = "n",
    agent: str = "a",
    label_set_id: int = 0,
    removed: tuple[str, ...] = (),
) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, value, version, label_set_id, reach_removed) VALUES"
        f" ('o', '{namespace}', '{agent}', '{user}', '-', '{key}', generateUUIDv4(), 'v', 1,"
        f" {label_set_id}, {list(removed)})"
    )


def _read(actor: str, *keys: str) -> str:
    return (
        "INSERT INTO loom.memory_exposures (org, namespace, actor, agent, operation,"
        f" returned_keys) VALUES ('o', 'n', '{actor}', 'a', 'memory.search', {list(keys)})"
    )


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """Namespace `n`, where each actor read one key:

    - `mine`: the owner's row alone (read by `x`);
    - `shared`: the owner's row and another user's (read by `y`);
    - `hidden`: two rows of the owner's, one under a removal the owner does not hold
      (read by `z`);
    - `kept`: the owner's row, and in the shadow a kept version under a set the owner does
      not read (read by `w`);
    - `labelled`: the owner's row in the shadow under a set the owner reads, filed under
      the target's name as a search files it (read by `v`).

    The owner's scope holds neither the removal nor the hidden set."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_exposures"), ddl("memory_usage_totals"))
    ch.create(
        _memory("mine", OWNER),
        _memory("shared", OWNER),
        _memory("shared", "u2"),
        _memory("hidden", OWNER),
        _memory("hidden", OWNER, agent="b", removed=(REMOVED,)),
        _memory("kept", OWNER),
        _memory("kept", OWNER, namespace=SHADOW, label_set_id=HIDDEN_SET),
        _memory("labelled", OWNER, namespace=SHADOW, label_set_id=READ_SET),
        _read("x", "mine"),
        _read("y", "shared"),
        _read("z", "hidden"),
        _read("w", "kept"),
        _read("v", "labelled"),
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets is None:
            return LabelScope(targets=None)
        return LabelScope(targets=targets, unheld={"n": (REMOVED,)}, shadows={SHADOW: (READ_SET,)})

    async def nothing(org: str) -> list[str]:
        return []

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(auth_context, "current_auth", lambda: None)
    monkeypatch.setattr(auth_context, "org_wide_read_hidden", nothing)
    return ch


def _readers(ch: KeptCH, scope: auth_context.OrgScopeFilter) -> dict[str, tuple[int, int]]:
    rep = asyncio.run(owner_report.owner_report(org="o", user_id=OWNER, scope=scope, ch=ch))
    reads: list[dict[str, Any]] = rep["reads"]
    assert {r["namespace"] for r in reads} <= {"n"}
    return {r["actor"]: (int(r["calls"]), int(r["distinct_keys"])) for r in reads}


def test_a_key_counts_only_where_every_row_under_it_is_the_owners_and_read(db: KeptCH) -> None:
    """Fails when the report counts a read of a key another user's row holds too, a key of
    the owner's whose other row carries a removal the owner does not hold, or a key whose
    kept version in the shadow sits under a set the owner does not read: the ledger names
    the key alone, so the read may have returned the row the owner cannot read. Fails too
    when a read of the owner's readable row in the shadow, filed under the target's name,
    is not counted."""
    scope = asyncio.run(auth_context.labelled_scope("o", ["n"]))
    assert _readers(db, scope) == {"x": (1, 1), "v": (1, 1)}


def test_an_org_wide_scope_counts_no_key_a_shadow_or_another_user_shares(db: KeptCH) -> None:
    """Fails when the report over every namespace counts a key another user's row holds,
    or a key with a row in the shadow, which an org-wide scope reads none of. The org-wide
    condition reads no removal, so both of the owner's rows of `hidden` count."""
    scope = asyncio.run(auth_context.every_namespace_scope("o", labelled=True))
    assert _readers(db, scope) == {"x": (1, 1), "z": (1, 1)}
