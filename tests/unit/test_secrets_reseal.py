"""`loom secrets reseal` and the sealing root: the reseal moves every value the previous
sealing root opens to the sealing root, refuses (exit 2) with no sealing root or one the key
manager has not unwrapped, refuses (exit 3) while a model change is pending, and
`--check-open` tells whether every stored value opens under a sealing root, which a value
under the signing root does not. Run over a fake ClickHouse that keeps the rows each
statement writes."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import sealing
from server.cli import secrets as cli
from server.cli._ch import ClickHouseUnreachable
from server.core import audit_keys, secrets_at_rest
from server.core.sealed_columns import FEED_NOT_CHECKED, STORED, SealedColumn
from server.core.secrets_at_rest import _fernet, seal, sealed_at, sealed_root, unseal
from server.settings import settings

SIGNING = "j" * 40
SEALING = "s" * 40
SEALING_NEXT = "t" * 40
# The registries resealed by their own paths; their own tests cover them.
_OWN_PATHS = {
    "loom.knowledge_sources",
    "loom.knowledge_source_push",
    "loom.query_history_sources",
    "loom.live_sources",
    "loom.connected_accounts",
}
SCANNED = [e for e in STORED if e.table not in _OWN_PATHS and e.table != audit_keys.TABLE]
SOURCE_CREDENTIAL = ("loom.knowledge_sources", "credential_enc")
_FROM = re.compile(r"FROM (loom\.\w+)")
# The registry reseal the `world` fixture stubs, for the test of its own scan.
_RESEAL_CLICKHOUSE = cli._reseal_clickhouse


def _plain(entry: SealedColumn) -> str:
    return f"plain {entry.table}.{entry.column}"


def _value(entry: SealedColumn, root: str = "") -> str:
    """The column value holding `entry`'s sealed value, sealed under the sealing root, or
    under `root` when one is given."""
    plain = _plain(entry)
    sealed = (
        _fernet(entry.purpose, root).encrypt(plain.encode()).decode()
        if root
        else seal(entry.purpose, plain)
    )
    if not entry.path:
        return sealed
    node: dict[str, Any] = {entry.path[-1]: sealed}
    for key in reversed(entry.path[:-1]):
        node = {key: node}
    return json.dumps(node, sort_keys=True)


def _sealed(entry: SealedColumn, value: str) -> str:
    *_, found = cli._sealed_in(value, entry.path)
    return found


class Store:
    """ClickHouse as the reseal reads and writes it: the newest row of each key, the
    statements sent, and a model change that may be pending."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.executed: list[str] = []
        self.read: list[str] = []
        self.streamed: list[str] = []
        self.pending: list[dict[str, Any]] = []
        self.missing: set[str] = set()

    @staticmethod
    def _key(table: str) -> tuple[str, ...]:
        if table == audit_keys.TABLE:
            return ("kid",)
        return next(e.key for e in STORED if e.table == table)

    def put(self, table: str, row: dict[str, Any]) -> None:
        key = tuple(str(row[k]) for k in self._key(table))
        self.rows.setdefault(table, {})[key] = dict(row)

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserted.append((table, rows))
        for row in rows:
            self.put(table, row)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        self.executed.append(sql)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    @contextlib.asynccontextmanager
    async def raw_stream(self, sql: str, params: Any = None, **_: Any) -> AsyncIterator[Any]:
        """A streamed read: the rows `query_all` answers, one JSON line each."""
        self.streamed.append(sql := sql.removesuffix("\nFORMAT JSONEachRow"))
        rows = await self.query_all(sql, params)

        async def body() -> AsyncIterator[bytes]:
            for row in rows:
                yield (json.dumps(row) + "\n").encode()

        yield body()

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.read.append(sql)
        if "ORDER BY version DESC" in sql:
            return list(self.pending)
        if "system.columns" in sql:
            return [
                {"table": e.table.removeprefix("loom."), "name": e.column}
                for e in STORED
                if e.table not in self.missing
            ]
        match = _FROM.search(sql)
        if not match:
            return []
        table = match[1]
        rows = list(self.rows.get(table, {}).values())
        if "kid = 'default'" in sql:  # the recorded signing root: none here
            return [r for r in rows if r.get("kid") == "default"]
        if table == audit_keys.TABLE and "server_now" in sql:
            return [r | {"server_now": datetime.now(UTC).replace(tzinfo=None)} for r in rows]
        if "WHERE org = {org:String} AND namespace = {ns:String}" in sql:  # a re-read by key
            return rows
        entry = next((e for e in STORED if e.table == table and f"{e.column} " in sql), None)
        if entry is None:
            return []
        rows = [r for r in rows if r.get(entry.column)]
        if " AND active" in sql:
            rows = [r for r in rows if r.get("active")]
        if " AS sealed FROM " in sql:  # `_stored_values`
            limit = re.search(r" LIMIT (\d+)$", sql)
            return [
                {**{f"k{i}": str(r[k]) for i, k in enumerate(entry.key)}, "sealed": r[entry.column]}
                for r in rows
            ][: int(limit[1]) if limit else None]
        return rows


def _seeded() -> Store:
    """One value per scanned entry and the audit key, sealed under the sealing root."""
    store = Store()
    for entry in SCANNED:
        row: dict[str, Any] = {k: f"{k}-1" for k in entry.key}
        row |= {"version": 1, "active": True}
        for other in SCANNED:
            if other.table == entry.table and other.column not in row:
                row[other.column] = ""
        existing = store.rows.get(entry.table, {}).get(tuple(str(row[k]) for k in entry.key))
        row = (existing or row) | {entry.column: _value(entry)}
        store.put(entry.table, row)
    now = datetime.now(UTC).replace(tzinfo=None)
    store.put(audit_keys.TABLE, audit_keys._new_row(now, now) | {"version": 1})
    return store


def _values(store: Store) -> dict[str, str]:
    """Each stored sealed value, by `table.column`, the audit key's included."""
    out = {}
    for entry in [*SCANNED, *(e for e in STORED if e.table == audit_keys.TABLE)]:
        for row in store.rows.get(entry.table, {}).values():
            if row.get(entry.column):
                out[f"{entry.table}.{entry.column}"] = _sealed(entry, str(row[entry.column]))
    return out


def _purpose(where: str) -> str:
    return next(e.purpose for e in STORED if f"{e.table}.{e.column}" == where)


def _args(**flags: bool) -> argparse.Namespace:
    base = {"dry_run": False, "check": False, "check_open": False, "to_sealing_root": False}
    return argparse.Namespace(**(base | flags))


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The roots as a deployment rotating its sealing root starts, no lease store, and the
    registries with their own reseal paths stubbed."""
    from server.insights.app import analysis
    from server.knowledge.app import (
        connected_accounts,
        crawl_reseal,
        query_history_sources,
        source_push,
    )
    from server.live.app import sources as live_sources

    secrets_at_rest._reset_for_tests()
    sealing._reset_for_tests()
    audit_keys._reset_for_tests()
    for name in ("sealing_secret_previous", "sealing_kms_key", "sealing_kms_command"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    monkeypatch.setattr(settings, "jwt_secret", SIGNING)
    monkeypatch.setattr(analysis, "lease", lambda ch=None: contextlib.nullcontext())
    for table in ("loom.assistant_service", "loom.knowledge_hold_key", "loom.entity_hash_key"):
        monkeypatch.setitem(cli._LEASED, table, lambda ch=None: contextlib.nullcontext())

    @contextlib.asynccontextmanager
    async def no_lease(ch: Any, wait_s: float) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(audit_keys, "_held", no_lease)
    own: list[str] = []

    async def own_path(*_: Any, **__: Any) -> tuple[int, list[str]]:
        own.append("registry")
        return 0, []

    monkeypatch.setattr(crawl_reseal, "approvals", own_path)
    monkeypatch.setattr(connected_accounts, "reseal_registry", own_path)
    monkeypatch.setattr(query_history_sources, "reseal_registry", own_path)
    monkeypatch.setattr(source_push, "reseal_registry", own_path)
    monkeypatch.setattr(live_sources, "reseal_registry", own_path)
    monkeypatch.setattr(cli, "_reseal_clickhouse", own_path)
    yield {"own": own}
    secrets_at_rest._reset_for_tests()
    sealing._reset_for_tests()
    audit_keys._reset_for_tests()


def _run(store: Store, monkeypatch: pytest.MonkeyPatch, **flags: bool) -> int:
    async def connected(go: Any) -> int:
        await sealing.refresh()  # as `model_command` does before the command
        return int(await go(store))

    monkeypatch.setattr(cli, "run_connected", lambda go, **_: asyncio.run(connected(go)))
    # `--check-open` connects with no refresh of its own and no model admission.
    monkeypatch.setattr(cli, "run_control_connected", lambda go, **_: asyncio.run(go(store)))
    return cli._cmd_reseal(_args(**flags))


def _rotate(monkeypatch: pytest.MonkeyPatch) -> None:
    """The swap of a root replacement: the next root current, the one it replaces previous."""
    monkeypatch.setattr(settings, "sealing_secret", SEALING_NEXT)
    monkeypatch.setattr(settings, "sealing_secret_previous", SEALING)


def test_a_plain_reseal_moves_every_value_to_the_sealing_root_keeping_its_time(
    monkeypatch: pytest.MonkeyPatch,
    world: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when an entry stays under the previous root, when a value's creation time
    restarts, when the audit key keeps an earlier version, or when a resealed value needs
    the previous or the signing root to open."""
    store = _seeded()
    before = _values(store)
    _rotate(monkeypatch)
    assert all(sealed_root(_purpose(w), v) == "sealing_previous" for w, v in before.items())
    assert _run(store, monkeypatch) == 0
    assert "✓ resealed under LOOM_SEALING_SECRET" in capsys.readouterr().out
    after = _values(store)
    assert set(after) == set(before)
    assert {w for w, v in after.items() if sealed_root(_purpose(w), v) != "sealing"} == set()
    assert all(sealed_at(after[w]) == sealed_at(before[w]) for w in before)
    assert world["own"], "the registries' own reseal paths were not reached"
    kid = next(iter(store.rows[audit_keys.TABLE]))[0]
    drops = [q for q in store.executed if q.startswith(f"DELETE FROM {audit_keys.TABLE}")]
    assert drops == [
        "DELETE FROM loom.audit_keys WHERE kid = {kid:String} AND version < {version:UInt64}"
    ], (kid, store.executed)
    # The previous root removed and the signing root replaced: every value still opens.
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    monkeypatch.setattr(settings, "jwt_secret", "k" * 40)
    for where, value in after.items():
        if where != "loom.audit_keys.sealed_private":
            entry = next(e for e in STORED if f"{e.table}.{e.column}" == where)
            assert unseal(entry.purpose, value) == _plain(entry), where
    assert unseal("audit_key", after["loom.audit_keys.sealed_private"]).startswith("-----BEGIN")


def test_a_second_reseal_writes_nothing_and_check_passes_until_a_value_is_left_behind(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _seeded()
    _rotate(monkeypatch)
    assert _run(store, monkeypatch) == 0
    store.inserted.clear()
    assert _run(store, monkeypatch) == 0
    assert store.inserted == []
    capsys.readouterr()
    assert _run(store, monkeypatch, check=True) == 0
    out = capsys.readouterr().out
    assert FEED_NOT_CHECKED in out
    # One value written under the previous root, as a replica not yet swapped seals.
    entry = SCANNED[0]
    row = next(iter(store.rows[entry.table].values()))
    store.put(entry.table, row | {entry.column: _value(entry, SEALING), "version": 9})
    assert _run(store, monkeypatch, check=True) == 1
    err = capsys.readouterr().err
    assert "✗ values still open only with LOOM_SEALING_SECRET_PREVIOUS" in err


def test_the_dry_run_counts_and_says_the_feed_is_not_checked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _seeded()
    _rotate(monkeypatch)
    assert _run(store, monkeypatch, dry_run=True) == 0
    out = capsys.readouterr().out
    assert FEED_NOT_CHECKED in out and "to reseal" in out and "✓ dry run" in out
    assert store.inserted == [] and store.executed == []


@pytest.mark.parametrize(
    ("roots", "refusal"),
    [
        (
            {"sealing_secret": SIGNING},
            "LOOM_SEALING_SECRET equals LOOM_JWT_SECRET: the sealing root must differ from "
            "the signing root",
        ),
        ({"sealing_secret": "s" * 31}, "LOOM_SEALING_SECRET is shorter than 32 bytes"),
        (
            {"sealing_secret": SEALING, "sealing_kms_key": "wrapped-root"},
            "set LOOM_SEALING_SECRET or LOOM_SEALING_KMS_KEY, not both",
        ),
    ],
)
@pytest.mark.parametrize("mode", [{}, {"check": True}, {"check_open": True}])
def test_a_sealing_configuration_readiness_refuses_refuses_the_reseal_and_its_checks(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    roots: dict[str, str],
    refusal: str,
    mode: dict[str, bool],
) -> None:
    """Fails when a reseal or `--check-open` runs under a sealing configuration readiness
    refuses as a startup gate."""
    store = _seeded()
    monkeypatch.setattr(settings, "auth_required", True)
    for name, value in roots.items():
        monkeypatch.setattr(settings, name, value)
    assert _run(store, monkeypatch, **mode) == 2
    assert f"✗ {refusal}\n" in capsys.readouterr().err
    assert store.inserted == [] and store.executed == []


@pytest.mark.parametrize("to_sealing_root", [False, True])
def test_no_sealing_root_or_one_the_key_manager_holds_back_refuses_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    to_sealing_root: bool,
) -> None:
    """Fails when a reseal with no sealing root seals under the signing root, or under the
    previous root alone."""
    store = _seeded()
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_secret_previous", SEALING)
    assert _run(store, monkeypatch, to_sealing_root=to_sealing_root) == 2
    assert cli.SET_ROOT_FIRST in capsys.readouterr().err
    assert store.read == []
    monkeypatch.setattr(settings, "sealing_kms_key", "wrapped")
    monkeypatch.setattr(settings, "sealing_kms_command", '["false"]')
    assert _run(store, monkeypatch, to_sealing_root=to_sealing_root) == 2
    assert cli.NOT_UNWRAPPED in capsys.readouterr().err
    assert store.inserted == [] and store.executed == []


@pytest.mark.parametrize(
    ("root", "refusal"),
    [
        (SIGNING, "LOOM_SEALING_SECRET equals LOOM_JWT_SECRET"),
        ("s" * 31, "LOOM_SEALING_SECRET is shorter than 32 bytes"),
    ],
)
@pytest.mark.parametrize("mode", [{}, {"to_sealing_root": True}, {"check_open": True}])
def test_a_root_readiness_refuses_refuses_the_reseal_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    root: str,
    refusal: str,
    mode: dict[str, bool],
) -> None:
    """Fails when a reseal moves every value under a root the server then refuses to start
    with, or when the upgrade check passes on one."""
    store = _seeded()
    _rotate(monkeypatch)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "sealing_secret", root)
    assert _run(store, monkeypatch, **mode) == 2
    assert refusal in capsys.readouterr().err
    assert store.read == [] and store.inserted == [] and store.executed == []


def test_a_value_under_the_signing_root_is_not_resealed_and_is_named_to_enter_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the reseal opens a value with the signing root, which would carry it to
    the sealing root."""
    store = _seeded()
    entry = next(e for e in SCANNED if not e.path)
    row = next(iter(store.rows[entry.table].values()))
    store.put(entry.table, row | {entry.column: _value(entry, SIGNING), "version": 9})
    store.inserted.clear()
    assert _run(store, monkeypatch) == 0
    out = capsys.readouterr().out
    key = "/".join(f"{k}-1" for k in entry.key)
    named = f"! {entry.table}.{entry.column}: opens under no root"
    assert named in out and key in out
    assert not [t for t, _ in store.inserted if t == entry.table]
    # Whether the previous root may be removed: not while a value opens under no root.
    assert _run(store, monkeypatch, check=True) == 1
    captured = capsys.readouterr()
    assert named in captured.out and key in captured.out
    assert f"✗ values open under no root: {cli.LOST_FIX}" in captured.err


def test_check_fails_while_a_mistyped_previous_root_leaves_values_unopened(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--check` passes with the previous root mistyped: every value under the
    real one reads as lost, and removing the previous root would drop the only root that
    opens them."""
    store = _seeded()
    monkeypatch.setattr(settings, "sealing_secret", SEALING_NEXT)
    monkeypatch.setattr(settings, "sealing_secret_previous", "m" * 40)
    assert _run(store, monkeypatch) == 0
    assert store.inserted == []
    capsys.readouterr()
    assert _run(store, monkeypatch, check=True) == 1
    assert cli.LOST_FIX in capsys.readouterr().err
    _rotate(monkeypatch)  # the previous root set right: the reseal moves them, and it passes
    assert _run(store, monkeypatch) == 0
    assert _run(store, monkeypatch, check=True) == 0


def test_to_sealing_root_sends_exactly_what_the_plain_reseal_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = []
    for flag in (False, True):
        monkeypatch.setattr(settings, "sealing_secret", SEALING)
        monkeypatch.setattr(settings, "sealing_secret_previous", "")
        store = _seeded()
        _rotate(monkeypatch)
        assert _run(store, monkeypatch, to_sealing_root=flag) == 0
        sent.append(
            (
                [(t, len(r)) for t, r in store.inserted],
                store.executed,
                [q for q in store.read if "server_now" not in q],
            )
        )
    assert sent[0] == sent[1]


def test_a_value_no_root_opens_is_named_with_the_sealing_roots(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cryptography.fernet import Fernet

    store = _seeded()
    entry = next(e for e in SCANNED if not e.path)
    row = next(iter(store.rows[entry.table].values()))
    store.put(
        entry.table, row | {entry.column: Fernet(Fernet.generate_key()).encrypt(b"x").decode()}
    )
    assert _run(store, monkeypatch) == 0
    out = capsys.readouterr().out
    assert (
        f"! {entry.table}.{entry.column}: opens under no root "
        "(LOOM_SEALING_SECRET or LOOM_SEALING_SECRET_PREVIOUS), enter it again"
    ) in out


def test_a_removed_rows_leftover_is_cleared_whichever_root_opens_it_and_never_named(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No build reads a removed repository's token or tracker source's password. One that no
    root opens is not named by `--check-open`, and the reseal writes it empty instead of
    leaving a value no remedy clears. `--check` fails only on one the previous root opens:
    one under the sealing root (an N-1 removal's copy after the last reseal) or under none
    is counted apart, as a removed row to clear."""
    from cryptography.fernet import Fernet

    store = _seeded()
    entry = next(e for e in SCANNED if e.clear_retired)
    where = f"{entry.table}.{entry.column}"
    under_previous = seal(entry.purpose, "x")
    _rotate(monkeypatch)
    assert _run(store, monkeypatch) == 0
    row = next(iter(store.rows[entry.table].values()))
    leftovers = {
        "none": Fernet(Fernet.generate_key()).encrypt(b"x").decode(),
        "sealing": seal(entry.purpose, "x"),
        "sealing_previous": under_previous,
    }
    for root, leftover in leftovers.items():
        assert sealed_root(entry.purpose, leftover) == root
        store.put(entry.table, row | {"active": False, entry.column: leftover})
        capsys.readouterr()
        assert _run(store, monkeypatch, check_open=True) == 0
        moves = root == "sealing_previous"
        assert _run(store, monkeypatch, check=True) == int(moves)
        out, err = capsys.readouterr()
        assert (f"  {where}: 1 to reseal\n" in out) == moves
        assert (f"  {where}: 1 removed row to clear\n" in out) != moves
        assert ("✗ values still open only with LOOM_SEALING_SECRET_PREVIOUS\n" in err) == moves
        assert _run(store, monkeypatch) == 0
        assert "enter it again" not in capsys.readouterr().out
        assert next(iter(store.rows[entry.table].values()))[entry.column] == ""


@pytest.mark.parametrize("state", ["queued", "failed"])
@pytest.mark.parametrize("mode", [{}, {"check": True}, {"dry_run": True}])
def test_a_pending_model_change_exits_3_in_every_mode_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
    mode: dict[str, bool],
) -> None:
    store = _seeded()
    store.pending = [{"config_id": "c", "state": state, "progress": "{}"}]
    _rotate(monkeypatch)
    assert _run(store, monkeypatch, **mode) == 3
    err = capsys.readouterr().err
    assert "not resealed: a" in err
    assert ("retry or discard it in Admin > Models" in err) == (state == "failed")
    assert store.inserted == [] and store.executed == []


def test_a_registry_row_already_under_the_sealing_root_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chart's hook reseals on every upgrade once a sealing root is set: a source row the
    scan read under the sealing root is neither leased nor read again, so a reseal with
    nothing to move costs one read, and a row under the previous root is resealed under its
    lease."""
    from server.knowledge.app import sources

    entry = next(e for e in STORED if (e.table, e.column) == SOURCE_CREDENTIAL)
    store = Store()
    row = {"org": "acme", "namespace": "team", "name": "docs", "version": 1}
    store.put(entry.table, row | {entry.column: seal(entry.purpose, "token")})
    leased: list[tuple[str, str]] = []

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, *, ch: Any = None) -> AsyncIterator[None]:
        leased.append((org, namespace))
        yield

    def reseal() -> tuple[int, list[str]]:
        return asyncio.run(
            _RESEAL_CLICKHOUSE(entry.table, entry.column, entry.purpose, dry_run=False, ch=store)
        )

    monkeypatch.setattr(sources, "sources_lease", lease)
    _rotate(monkeypatch)
    assert reseal() == (1, []) and leased == [("acme", "team")]
    leased.clear()
    store.inserted.clear()
    store.read.clear()
    assert reseal() == (0, [])
    assert leased == [] and store.inserted == [] and len(store.read) == 1


# -- `--check-open` ---------------------------------------------------------------------


def test_check_open_passes_under_either_sealing_root_where_check_does_not(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The swap of a root replacement: every value under the old root, now the previous
    one. Nothing is written, and a pending model change does not refuse it."""
    store = _seeded()
    _rotate(monkeypatch)
    store.inserted.clear()
    store.executed.clear()
    store.pending = [{"config_id": "c", "state": "queued", "progress": "{}"}]
    capsys.readouterr()
    assert _run(store, monkeypatch, check_open=True) == 0
    out = capsys.readouterr().out
    assert "✓ every stored value opens under the sealing root" in out
    assert FEED_NOT_CHECKED in out
    assert store.inserted == [] and store.executed == []
    store.pending = []
    assert _run(store, monkeypatch, check=True) == 1


def test_check_open_names_a_value_under_the_signing_root_or_under_none(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a value the previous release sealed under the signing root passes the
    check an upgrade runs before it changes anything."""
    from cryptography.fernet import Fernet

    store = _seeded()
    assert _run(store, monkeypatch, check_open=True) == 0
    entry = next(e for e in SCANNED if not e.path)
    key = "/".join(f"{k}-1" for k in entry.key)
    row = next(iter(store.rows[entry.table].values()))
    for foreign in (_value(entry, SIGNING), Fernet(Fernet.generate_key()).encrypt(b"x").decode()):
        store.put(entry.table, row | {entry.column: foreign, "version": 9})
        capsys.readouterr()
        assert _run(store, monkeypatch, check_open=True) == 1
        captured = capsys.readouterr()
        named = f"! {entry.table}.{entry.column}: does not open under the sealing root: {key}"
        assert named in captured.out
        assert captured.out.count("does not open under the sealing root:") == 1
        assert cli.HELD_REFUSED not in captured.out
        assert "✗ stored values remain that do not open under the sealing root" in captured.err
        assert FEED_NOT_CHECKED in captured.out
    assert store.inserted == [] and store.executed == []


def test_check_open_reads_no_entry_the_live_schema_lacks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A later release's build reads the previous release's schema: an entry whose table is
    not there holds no value, and is not read."""
    store = _seeded()
    store.missing = {e.table for e in STORED}
    assert _run(store, monkeypatch, check_open=True) == 0
    assert store.read and "system.columns" in store.read[0]
    assert not [q for q in store.read[1:] if _FROM.search(q)]


def test_check_open_fails_while_a_copy_into_postgres_has_not_passed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under the Postgres authority a copied table is read in Postgres alone. Until its
    one-time copy passed, its values sit in ClickHouse, unread, so the check could not run:
    exit 2, which the upgrade's hook reports apart from a value that does not open."""
    from server.auth import keyring
    from server.core import mode_steps, pg, pg_code_repos

    async def copied() -> None:
        return None

    async def require_passed(step: str) -> None:
        if step == pg_code_repos.STEP:
            raise mode_steps.StepOpen(step)

    store = _seeded()
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(keyring, "require_copied", copied)
    monkeypatch.setattr(mode_steps, "require_passed", require_passed)
    assert _run(store, monkeypatch, check_open=True) == 2
    captured = capsys.readouterr()
    assert f"✗ {cli._not_checked('the repository fetch tokens')}\n" == captured.err
    assert FEED_NOT_CHECKED in captured.out and "every stored value opens" not in captured.out
    assert store.read == [] and store.inserted == [] and store.executed == []


def test_check_open_without_a_sealing_root_refuses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _seeded()
    monkeypatch.setattr(settings, "sealing_secret", "")
    assert _run(store, monkeypatch, check_open=True) == 2
    captured = capsys.readouterr()
    assert cli.SET_ROOT_FIRST in captured.err and FEED_NOT_CHECKED in captured.out
    assert store.read == []


@pytest.mark.parametrize("mode", [{"check": True}, {"dry_run": True}])
def test_a_check_or_dry_run_refused_before_it_connects_still_says_the_feed_is_not_checked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: dict[str, bool]
) -> None:
    store = _seeded()
    monkeypatch.setattr(settings, "sealing_secret", "")
    for to_sealing_root in (False, True):
        assert _run(store, monkeypatch, to_sealing_root=to_sealing_root, **mode) == 2
        captured = capsys.readouterr()
        assert cli.SET_ROOT_FIRST in captured.err and FEED_NOT_CHECKED in captured.out
    assert store.read == []


def test_a_failing_key_manager_runs_once_per_reseal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reseal and `--check-open` read the state their refresh left, and run the key
    manager no second time."""
    stores = [_seeded(), _seeded()]
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "wrapped")
    monkeypatch.setattr(settings, "sealing_kms_command", '["false"]')
    runs: list[int] = []

    async def unwrapped() -> str:
        runs.append(1)
        return ""

    monkeypatch.setattr(sealing, "_unwrapped", unwrapped)
    for store, mode in zip(stores, ({}, {"check_open": True}), strict=True):
        sealing._reset_for_tests()
        runs.clear()
        assert _run(store, monkeypatch, **mode) == 2
        assert runs == [1], mode
    assert cli.NOT_UNWRAPPED in capsys.readouterr().err


@pytest.mark.parametrize("mode", [{}, {"check": True}, {"dry_run": True}])
def test_a_model_configuration_the_key_manager_has_not_unwrapped_refuses_with_2(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: dict[str, bool],
) -> None:
    """The connected command opens the saved model configuration before the reseal runs. One
    sealed under the sealing root while the key manager has not unwrapped it refuses there
    with the key manager's text and exit 2, which the chart's hook retries, never a
    traceback, and a checking mode still prints the feed line."""
    from server.insights.app import provider_credentials, provider_runtime

    envelope = seal(provider_credentials._PURPOSE, "{}")
    store = _seeded()
    config = {"config_id": "sealed", "state": "active", "version": 3, "envelope": envelope}
    monkeypatch.setattr(provider_runtime, "configurations", AsyncMock(return_value=[config]))
    monkeypatch.setattr(provider_runtime, "_applied_version", "")
    monkeypatch.setattr(provider_runtime, "_maintenance_config_id", None)
    monkeypatch.setattr(provider_runtime, "_sealed_held", False)
    monkeypatch.setattr(provider_runtime, "_environment_settings", None)
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "wrapped")
    monkeypatch.setattr(settings, "sealing_kms_command", '["false"]')
    secrets_at_rest._reset_for_tests()

    async def connected(go: Any) -> int:
        await sealing.refresh()  # then, as `model_command` does, the configuration
        await provider_runtime.load_active_configuration()
        return int(await go(store))

    monkeypatch.setattr(cli, "run_connected", lambda go, **_: asyncio.run(connected(go)))
    assert cli._cmd_reseal(_args(**mode)) == 2
    captured = capsys.readouterr()
    assert cli.NOT_UNWRAPPED in captured.err
    assert (FEED_NOT_CHECKED in captured.out) is bool(mode)
    assert store.inserted == [] and store.executed == []


# -- the sessions' refresh grants under the Postgres authority ---------------------------


def _grants(monkeypatch: pytest.MonkeyPatch, grants: list[dict[str, Any]]) -> None:
    """The Postgres authority, every upgrade copy into it passed, holding `grants` and, of
    every column Postgres holds, only the grants' identity provider token, so no other
    Postgres table is read."""
    from server.auth import keyring, pg_oauth_store
    from server.core import mode_steps, pg

    async def passed(*_: Any) -> None:
        return None

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "information_schema.columns" in sql, sql
        return [{"table_name": "oauth_state", "column_name": "upstream_refresh"}]

    async def sealed_grants(after: tuple[int, str], limit: int) -> list[dict[str, Any]]:
        rows = sorted(grants, key=lambda g: (g["expires_at"], g["id"]))
        return [g for g in rows if (g["expires_at"], g["id"]) > after][:limit]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(keyring, "require_copied", passed)
    monkeypatch.setattr(mode_steps, "require_passed", passed)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_oauth_store, "sealed_grants", sealed_grants)
    monkeypatch.setattr(cli, "_PG_BATCH", 2)  # three grants are two pages


def _grant(gid: str, expires_at: int, root: str = "") -> dict[str, Any]:
    """A session's refresh grant, its provider token sealed under the sealing root, or
    under `root` when one is given."""
    purpose = cli._GRANTS.purpose
    sealed = _fernet(purpose, root).encrypt(b"t").decode() if root else seal(purpose, "t")
    return {"id": gid, "expires_at": expires_at, "upstream_refresh": sealed}


def test_check_open_names_the_sessions_not_under_a_sealing_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a session's refresh grant is not resealed: one an
    earlier release sealed under the signing root does not open here, and is named, page
    after page."""
    old = _grant("a", 1_900_000_000, root=SIGNING)
    current = [_grant("b", 1_900_000_100), _grant("c", 1_900_000_200)]
    _grants(monkeypatch, [old, *current])
    counts, named = asyncio.run(cli.check_open(Store()))
    assert named == {"loom.oauth_state.upstream_refresh": ["session_refresh/a"]}
    assert counts == Counter({"loom.oauth_state.upstream_refresh": 1})


def test_check_open_and_the_count_read_the_held_writes_under_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held write's signing key identity is no registry entry but a stored value: under
    the Postgres authority one an earlier release sealed under the signing root is named
    and counted; under ClickHouse-only no held write is read."""
    from server.core import pg
    from server.memory.store import pg_held

    purpose = pg_held.SIGNING_PURPOSE
    old = _fernet(purpose, SIGNING).encrypt(b'{"kid": "k1"}').decode()
    rows = [
        {"org": "o", "held_id": "a", "sealed": old},
        {"org": "o", "held_id": "b", "sealed": seal(purpose, '{"kid": "k2"}')},
    ]
    asked: list[int | None] = []

    async def held(page: int, limit: int | None = None) -> AsyncIterator[dict[str, Any]]:
        asked.append(limit)
        for row in rows[:limit]:
            yield row

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "information_schema.columns" in sql, sql
        return [{"table_name": "memory_held_writes", "column_name": "principal"}]

    monkeypatch.setattr(pg_held, "sealed_signings", held)
    assert asyncio.run(cli.check_open(Store())) == (Counter(), {}) and asked == []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    counts, named = asyncio.run(cli.check_open(Store()))
    assert named == {cli.HELD_WRITES: ["o/a"]} and counts == Counter({cli.HELD_WRITES: 1})
    assert asyncio.run(cli.stored_roots(Store())) == (Counter({"none": 1, "sealing": 1}), False)
    assert asked == [None, cli._SCAN_MAX + 1]


def test_check_open_says_a_held_write_it_names_is_not_entered_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the check an upgrade runs names a held write and leaves the operator to
    enter it again, which no one can: its admission refuses it and its writer sends it
    again."""
    from server.auth import keyring
    from server.core import mode_steps, pg
    from server.memory.store import pg_held

    old = _fernet(pg_held.SIGNING_PURPOSE, SIGNING).encrypt(b'{"kid": "k1"}').decode()

    async def held(page: int, limit: int | None = None) -> AsyncIterator[dict[str, Any]]:
        yield {"org": "o", "held_id": "a", "sealed": old}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "information_schema.columns" in sql, sql
        return [{"table_name": "memory_held_writes", "column_name": "principal"}]

    async def passed(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(keyring, "require_copied", passed)
    monkeypatch.setattr(mode_steps, "require_passed", passed)
    monkeypatch.setattr(pg_held, "sealed_signings", held)
    store = Store()
    monkeypatch.setattr(cli, "run_control_connected", lambda go, **_: asyncio.run(go(store)))
    assert cli._cmd_reseal(_args(check_open=True)) == 1
    out = capsys.readouterr().out
    named = f"! {cli.HELD_WRITES}: does not open under the sealing root: o/a\n"
    assert named + cli.HELD_REFUSED in out


def test_the_held_writes_read_takes_only_what_is_left_of_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bounded read counts the ClickHouse values before the held writes against its bound,
    and the held writes against what the sessions' refresh grants after them may take."""
    from server.core import pg
    from server.memory.store import pg_held

    entry = next(e for e in SCANNED if e.table not in cli._IN_POSTGRES and not e.pg_head)
    store = Store()
    row = {k: f"{k}-1" for k in entry.key} | {"active": True, entry.column: _value(entry)}
    store.put(entry.table, row)
    sealed = seal(pg_held.SIGNING_PURPOSE, '{"kid": "k1"}')
    asked: dict[str, list[int | None]] = {"held": [], "grants": []}

    async def held(page: int, limit: int | None = None) -> AsyncIterator[dict[str, Any]]:
        asked["held"].append(limit)
        for held_id in ["a", "b"][:limit]:
            yield {"org": "o", "held_id": held_id, "sealed": sealed}

    async def grants(limit: int | None = None) -> AsyncIterator[dict[str, Any]]:
        asked["grants"].append(limit)
        for grant in [_grant("g", 1_900_000_000)][:limit]:
            yield grant

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "information_schema.columns" in sql, sql
        return [
            {"table_name": "memory_held_writes", "column_name": "principal"},
            {"table_name": "oauth_state", "column_name": "upstream_refresh"},
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_held, "sealed_signings", held)
    monkeypatch.setattr(cli, "_pg_grants", grants)
    read = asyncio.run(_collect(cli._stored_values(store, 2)))
    assert [e for e, *_ in read] == [entry, pg_held.SIGNING_COLUMN]
    assert asked == {"held": [1], "grants": []}
    read = asyncio.run(_collect(cli._stored_values(store, 4)))
    assert [e for e, *_ in read] == [
        entry,
        pg_held.SIGNING_COLUMN,
        pg_held.SIGNING_COLUMN,
        cli._GRANTS,
    ]
    assert asked == {"held": [1, 3], "grants": [1]}


def test_check_open_counts_past_the_keys_it_names_and_says_the_sessions_lapse(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the check an upgrade runs prints every key of a column that holds many,
    or sends the sessions' grants, which no reseal rewrites, to a remedy that cannot clear
    them."""
    monkeypatch.setattr(cli, "_NAMED_MAX", 2)
    _grants(monkeypatch, [_grant(g, 1_900_000_000, root=SIGNING) for g in "abc"])
    store = Store()
    monkeypatch.setattr(cli, "run_control_connected", lambda go, **_: asyncio.run(go(store)))
    assert cli._cmd_reseal(_args(check_open=True)) == 1
    out = capsys.readouterr().out
    assert (
        "! loom.oauth_state.upstream_refresh: does not open under the sealing root: "
        "session_refresh/a, session_refresh/b, and 1 more\n" + cli.GRANTS_LAPSE
    ) in out
    assert cli.HELD_REFUSED not in out


def test_check_open_says_the_sessions_lapse_only_under_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the check says no reseal rewrites the sessions' refresh grants on a
    ClickHouse-only deployment, whose reseal rewrites them as any other value."""
    store = _seeded()
    entry = cli._GRANTS
    row = next(iter(store.rows[entry.table].values()))
    store.put(entry.table, row | {entry.column: _value(entry, SIGNING), "version": 9})
    assert _run(store, monkeypatch, check_open=True) == 1
    out = capsys.readouterr().out
    assert f"! {entry.table}.{entry.column}: does not open under the sealing root" in out
    assert cli.GRANTS_LAPSE not in out


def test_check_counts_the_sessions_under_the_previous_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each grant's own root decides: one under the root a replacement retired is counted;
    one under the signing root opens under no root, which `--check-open` names."""
    under_signing = _grant("a", 1_900_000_000, root=SIGNING)
    under_previous = _grant("b", 1_900_000_300)
    _rotate(monkeypatch)
    current = _grant("c", 1_900_000_600)
    _grants(monkeypatch, [under_signing, under_previous, current])
    assert asyncio.run(cli._previous_grants()) == (1, 1_900_000_300)
    _grants(monkeypatch, [current])
    assert asyncio.run(cli._previous_grants()) == (0, 0)


def test_check_open_is_a_read_for_the_cell() -> None:
    org_free = cli._reseal_org_free(_args(check_open=True))
    assert org_free.kind == "read"


def test_check_open_connects_without_the_model_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the check an upgrade runs on the previous release's stores registers a
    participant, adopts overrides or opens the saved model configuration first: this build's
    reads of those can need a column the previous schema lacks. A saved configuration that
    does not open is named with the other values instead."""
    store = _seeded()
    entry = next(e for e in SCANNED if e.table == "loom.provider_configuration" and not e.path)
    row = next(iter(store.rows[entry.table].values()))
    store.put(entry.table, row | {entry.column: _value(entry, SIGNING), "version": 9})

    def model_command(go: Any, **_: Any) -> int:
        raise AssertionError("--check-open entered the connected command")

    monkeypatch.setattr(cli, "run_connected", model_command)
    monkeypatch.setattr(cli, "run_control_connected", lambda go, **_: asyncio.run(go(store)))
    assert cli._cmd_reseal(_args(check_open=True)) == 1
    assert f"! {entry.table}.{entry.column}: does not open" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("failure", "line"),
    [
        # `connect_verified`'s refusal, a SystemExit whose code alone would be exit 1.
        (
            ClickHouseUnreachable("  ✗ could not connect to ClickHouse at ch:8123 (refused)"),
            "  ✗ could not connect to ClickHouse at ch:8123 (refused)",
        ),
        (RuntimeError("Postgres did not answer"), "✗ the check could not run: Postgres did not"),
    ],
)
def test_check_open_that_could_not_run_exits_2_never_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: BaseException,
    line: str,
) -> None:
    """Fails when a check that never read a value exits 1, which the chart's hook reports
    as values that do not open."""

    def unreachable(go: Any, **_: Any) -> int:
        raise failure

    monkeypatch.setattr(cli, "run_control_connected", unreachable)
    assert cli._cmd_reseal(_args(check_open=True)) == 2
    captured = capsys.readouterr()
    assert line in captured.err and "stored values remain" not in captured.err
    assert FEED_NOT_CHECKED in captured.out


# -- the doctor's count ------------------------------------------------------------------


async def _collect(values: AsyncIterator[Any]) -> list[Any]:
    return [value async for value in values]


def test_a_bounded_read_limits_each_statement_and_stops_at_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _seeded()
    seen = asyncio.run(_collect(cli._stored_values(store, 3)))
    reads = [q for q in store.read if " AS sealed FROM " in q]
    assert reads == store.streamed  # each table off one streamed response, never held whole
    assert 0 < len(seen) <= 3
    assert reads[0].endswith(" LIMIT 3") and reads[-1].endswith(" LIMIT 1")
    assert all(re.search(r" LIMIT [1-3]$", q) for q in reads)


def test_the_count_skips_a_frozen_copy_no_root_opens_and_stops_at_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cryptography.fernet import Fernet

    entry = SCANNED[0]
    lost = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
    asked: list[int | None] = []

    async def values(ch: Any, limit: int | None = None) -> AsyncIterator[Any]:
        asked.append(limit)
        yield entry, True, "k1", lost  # a frozen copy no build reads: not counted
        yield entry, False, "k2", lost
        yield entry, True, "k3", seal(entry.purpose, "v")

    monkeypatch.setattr(cli, "_stored_values", values)
    assert asyncio.run(cli.stored_roots(object())) == (Counter({"none": 1, "sealing": 1}), False)
    assert asked == [cli._SCAN_MAX + 1]
    monkeypatch.setattr(cli, "_SCAN_MAX", 2)
    assert asyncio.run(cli.stored_roots(object())) == (Counter({"none": 1}), True)


def test_the_doctor_tells_values_to_reseal_from_values_to_enter_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import doctor

    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    monkeypatch.setattr(doctor, "connect_declared", AsyncMock())
    monkeypatch.setattr(doctor, "disconnect", AsyncMock())
    counts = Counter({"sealing": 5, "sealing_previous": 2, "none": 1})
    monkeypatch.setattr(cli, "stored_roots", AsyncMock(return_value=(counts, False)))
    name, grade, detail = doctor._doctor_sealing_check()
    assert (name, grade) == ("sealing_root", doctor.WARN)
    assert "2 under LOOM_SEALING_SECRET_PREVIOUS of 8 value(s): run `loom secrets reseal`" in detail
    assert "1 of 8 value(s) open under no root: enter them again" in detail
    assert detail.endswith(FEED_NOT_CHECKED)
    monkeypatch.setattr(cli, "stored_roots", AsyncMock(return_value=(Counter(sealing=5), True)))
    assert doctor._doctor_sealing_check()[1:] == (
        doctor.PASS,
        f"sealed under the sealing root; 5 value(s) (the first 5 read). {FEED_NOT_CHECKED}",
    )


def test_the_doctor_fails_a_refused_sealing_configuration_without_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import doctor

    def line() -> tuple[str, str, str]:
        return next(c for c in doctor._doctor_ch_read_checks(None) if c[0] == "sealing_root")

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "sealing_secret", SIGNING)
    assert line()[1:] == (
        doctor.FAIL,
        "LOOM_SEALING_SECRET equals LOOM_JWT_SECRET: the sealing root must differ from the "
        f"signing root. {FEED_NOT_CHECKED}",
    )
    monkeypatch.setattr(settings, "sealing_secret", "")
    assert line()[1:] == (doctor.FAIL, f"{sealing.NO_ROOT}. {FEED_NOT_CHECKED}")
    # With auth off nothing is refused, and nothing can be stored either.
    monkeypatch.setattr(settings, "auth_required", False)
    assert line()[1:] == (
        doctor.WARN,
        f"{secrets_at_rest.NO_ROOT_TEXT}. {FEED_NOT_CHECKED}",
    )
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    assert line()[1:] == (doctor.PASS, f"skipped (ClickHouse not reachable). {FEED_NOT_CHECKED}")


def test_a_bucket_journals_month_keys_are_resealed_and_checked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when `--check-open` passes over a month key of a governance journal on the
    document bucket, when the reseal leaves one under the previous sealing root or changes
    the key it seals, or when it writes over a key rewritten since it was read."""
    from server.core import governance_journal_store as journal_store
    from tests.fixtures.governance import MemoryJournalStore

    bucket = MemoryJournalStore()
    months = ("2026-03", "2026-04")
    for month in months:
        bucket.objects[journal_store.DATA_KEYS + month] = journal_store.new_data_key().encode()
    # A month key under the signing root, which no sealing root opens.
    lost = journal_store.DATA_KEYS + "2026-05"
    bucket.objects[lost] = _fernet(journal_store.DATA_KEY_PURPOSE, SIGNING).encrypt(b"k")

    def key_of(month: str) -> bytes:
        return journal_store.opened_data_key(
            bucket.objects[journal_store.DATA_KEYS + month].decode()
        )

    def root_of(month: str) -> str:
        sealed = bucket.objects[journal_store.DATA_KEYS + month].decode()
        return sealed_root(journal_store.DATA_KEY_PURPOSE, sealed)

    opened = {m: key_of(m) for m in months}
    monkeypatch.setattr(journal_store, "configured", lambda: "bucket")
    monkeypatch.setattr(journal_store, "open_store", lambda *_, **__: bucket)
    store = _seeded()
    assert _run(store, monkeypatch, check_open=True) == 1
    assert (
        "! governance-journal.keys/data: does not open under the sealing root: 2026-05"
        in capsys.readouterr().out
    )
    del bucket.objects[lost]

    _rotate(monkeypatch)
    read = bucket.sealed_data_keys
    later = journal_store.DATA_KEYS + months[1]
    rewritten: list[bytes] = []

    async def rewritten_after_the_read() -> list[tuple[str, str, str]]:
        found = await read()
        value = secrets_at_rest.resealed(journal_store.DATA_KEY_PURPOSE, found[1][1])
        assert value is not None
        bucket.objects[later] = value.encode()
        rewritten.append(bucket.objects[later])
        return found

    monkeypatch.setattr(bucket, "sealed_data_keys", rewritten_after_the_read)
    assert _run(store, monkeypatch) == 0
    assert root_of(months[0]) == "sealing"
    # Rewritten meanwhile: the reseal left that version as it was.
    assert bucket.objects[later] == rewritten[0]
    monkeypatch.setattr(bucket, "sealed_data_keys", read)
    assert {m: key_of(m) for m in months} == opened
    capsys.readouterr()
    assert _run(store, monkeypatch, check_open=True) == 0
