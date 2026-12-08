"""An unfinished erasure holds back only the intake it may reach.

A namespace erasure waits out writes to its own namespaces: its policy read, its Postgres
locks and its ClickHouse stripes name that scope. A user erasure also binds writers its
capture finds only as it runs (`erased_identity`), so it holds the whole organization.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ValidationError
from server.memory.store import refusals
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_ROW = refusals.content_policy_row(
    {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"},
    "User drinks green tea.",
)


class _Ledger:
    """A Postgres connection whose policy read lists the given unfinished erasures and
    whose refusal table matches nothing."""

    def __init__(self, *erasures: tuple[str, str]) -> None:
        self.erasures = erasures

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.erasure_ledger" in sql and "LIMIT $6" in sql
        assert "(scope_type <> 'namespace' OR scope_value = $2)" in sql
        assert args[:3] == ("o", "n", "u") and args[5] == refusals._ERASURE_ROWS
        return [{"units": -1, "erasure_type": t, "erasure_value": v} for t, v in self.erasures]

    async def fetchval(self, sql: str, *args: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("erasures", "waits"),
    [
        ([], False),
        ([("namespace", "other")], False),
        ([("namespace_list", '["other"]')], False),
        ([("namespace", "n")], True),
        ([("namespace_list", '{"namespaces": ["other", "n"]}')], True),
        ([("user_id", "someone-else")], True),
        ([("namespace_list", "[")], True),
        ([("namespace_list", f'["other-{i}"]') for i in range(refusals._ERASURE_ROWS)], True),
    ],
)
async def test_the_postgres_policy_read_waits_only_for_an_erasure_that_may_reach_the_write(
    erasures: list[tuple[str, str]], waits: bool
) -> None:
    conn = _Ledger(*erasures)
    if waits:
        with pytest.raises(
            BackendUnavailableError, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_postgres(conn, [_ROW])
    else:
        await refusals.check_postgres(conn, [_ROW])


class _Locks:
    def __init__(self) -> None:
        self.taken: list[tuple[str, str]] = []

    async def execute(self, sql: str, name: str) -> None:
        fn = sql.removeprefix("SELECT ").split("(", 1)[0]
        self.taken.append((fn, name))


_SHARED, _EXCLUSIVE = "pg_advisory_xact_lock_shared", "pg_advisory_xact_lock"


@pytest.mark.parametrize(
    ("kind", "value", "org_lock"),
    [("namespace", "n", _SHARED), ("user_id", "u", _EXCLUSIVE)],
)
async def test_an_erasure_locks_its_scope_and_only_a_user_erasure_locks_the_organization_exclusively(
    kind: str, value: str, org_lock: str
) -> None:
    conn = _Locks()
    await refusals.lock_postgres(conn, [], erasure=(kind, "o", value))
    assert conn.taken == [
        (org_lock, refusals._scope("org", "o", "")),
        (_EXCLUSIVE, refusals._scope(kind, "o", value)),
    ]


async def test_a_writer_shares_the_organization_namespace_and_user_locks() -> None:
    conn = _Locks()
    await refusals.lock_postgres(conn, [_ROW])
    assert conn.taken == [
        (_SHARED, refusals._scope("org", "o", "")),
        (_SHARED, refusals._scope("namespace", "o", "n")),
        (_SHARED, refusals._scope("user_id", "o", "u")),
    ]


def test_an_erasure_takes_every_stripe_of_its_scope_and_a_user_erasure_the_organizations() -> None:
    def stripes(kind: str, value: str) -> set[str]:
        return {
            refusals._name(refusals._scope(kind, "o", value), n) for n in range(refusals._STRIPES)
        }

    assert set(refusals.erasure_fence_names("o", "namespace", "n")) == stripes("namespace", "n")
    assert set(refusals.erasure_fence_names("o", "user_id", "u")) == stripes(
        "user_id", "u"
    ) | stripes("org", "")
    # A writer takes one stripe of its namespace, its user and the organization: each
    # erasure that may reach it holds that stripe.
    writer = set(refusals.fence_names([_ROW]))
    assert writer & stripes("namespace", "n") and writer & stripes("org", "")
    assert not writer & set(refusals.erasure_fence_names("o", "namespace", "other"))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "scope_value", "status", "waits"),
    [
        ("namespace", "other", "in_progress", False),
        ("namespace_list", '["other"]', "queued", False),
        ("namespace", "n", "in_progress", True),
        ("namespace_list", '["other", "n"]', "failed", True),
        ("user_id", "someone-else", "queued", True),
        ("namespace", "n", "completed", False),
    ],
)
async def test_the_clickhouse_policy_read_waits_only_for_an_erasure_that_may_reach_the_write(
    tmp_path: Path, scope_type: str, scope_value: str, status: str, waits: bool
) -> None:
    """The statement the server issues, on the production table definitions."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', {t:String}, {v:String}, 'r', {s:String})",
        {"t": scope_type, "v": scope_value, "s": status},
    )
    if waits:
        with pytest.raises(
            BackendUnavailableError, match="waits for an unfinished erasure that may reach it"
        ):
            await refusals.check_clickhouse(ch, [_ROW])
    else:
        await refusals.check_clickhouse(ch, [_ROW])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope_type", "prefix", "suffix", "waits"),
    [("namespace", "other-", "", False), ("namespace_list", '["other-', '"]', True)],
)
async def test_a_full_page_of_erasures_waits_unless_each_erases_another_single_namespace(
    tmp_path: Path, scope_type: str, prefix: str, suffix: str, waits: bool
) -> None:
    """The read leaves out erasures of other single namespaces, so any number of them lets
    the write through; a full page of the rest still holds it back."""
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "SELECT generateUUIDv4(number), 'o', {t:String}, "
        "concat({p:String}, toString(number), {s:String}), 'r', 'queued' FROM numbers({n:UInt32})",
        {"t": scope_type, "p": prefix, "s": suffix, "n": refusals._ERASURE_ROWS + 1},
    )
    if waits:
        with pytest.raises(BackendUnavailableError, match="waits for an unfinished erasure"):
            await refusals.check_clickhouse(ch, [_ROW])
    else:
        await refusals.check_clickhouse(ch, [_ROW])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_deleted_passage_is_refused_while_another_namespace_is_erased(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The literal arm of the policy read filters on the table's own scope columns, on the
    production table definitions, while it also lists an erasure it does not wait for."""
    monkeypatch.setattr(refusals, "_writer", lambda: "process:test")
    ch = KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))
    deleted = refusals.content_policy_row(
        {"org": "o", "namespace": "n", "user_id": "u"}, "User drinks green tea."
    )
    await refusals.record_clickhouse(ch, [deleted])
    await ch.execute(
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, requester, status) "
        "VALUES (generateUUIDv4(), 'o', 'namespace', 'other', 'r', 'in_progress')"
    )
    later = refusals.content_policy_row(
        {"org": "o", "namespace": "n", "user_id": "u"}, "Note: USER drinks green  tea. Again"
    )
    with pytest.raises(ValidationError, match="refused"):
        await refusals.check_clickhouse(ch, [later])
