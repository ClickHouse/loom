"""memory.delete_version's check over a key stored in a derived shadow, in a request whose
label scope reads one of the shadow's label sets and not another. The check reads the
key's newest version, and its recovery of a missing tombstone the key's head, under the
shadow's name whatever its caller reads, so a write it did not see stays above its
tombstone, and judges them by the request's label scope of the shadow's target, which
also leaves out a version of the namespace itself that carries a removal entry the caller
does not hold. A head that scope leaves out answers as no head, with the same statements;
a newest version it leaves out answers `found=false`, as another remover's tombstone
does. Such an answer, hidden row or not, leaves its statement counts and bytes read out
of `Server-Timing` and its ledger row, and no audit row of the call takes a hidden label
or removal entry. A scope that cannot be loaded leaves the check owed. The worker that
finishes an owed check has no caller and judges every row. The recovery of a version of
the namespace itself reads the namespace's own head, not a served shadow row at the same
identity. A retry finds the check a deferred delete owes under the name its version is
stored in, and runs it only for a caller served that version; until that is known, a
failure answers as for no check. The restore of the chunks a standing delete shares with
a newer value holds its store figures back. The rows live in loom.memory on
clickhouse-local; the Postgres authority's reads are answered by fakes."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import server.memory.app.handlers as hm
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, naming, pg, request_work
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope, RequestedRow
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryDeleteVersionInput, MemoryDeleteVersionOutput
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.store import key_write_lock, pg_delete_checks, pg_memory
from server.memory.store.delete_checks import checked_state_sha256
from server.memory.store.refusals import check_clickhouse as check_consent
from server.memory.store.rows import build_first_version_row
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view
from tests.unit.memory_rows import CONTENT_KEY, sealed

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.usefixtures("no_blacklisted_values"),
]

ORG, NS, KEY = "o", "n", "plan"
MEMORY_ID = "00000000-0000-0000-0000-00000000000a"
SHADOW = naming.shadow_of(NS)
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
# The label sets of the shadow: the caller reads SEEN and not UNSEEN.
SEEN, UNSEEN = 11, 22
_ENTRIES = {SEEN: ["r1#0"], UNSEEN: ["r2#0"]}
# A removal entry the caller does not hold: a version that carries it is hidden from it.
_LAPSED = "r9#0"
CALLER = AuthInfo(subject="user:u1", org=ORG, namespaces=("*",), roles=(), is_service_account=False)
# The version the caller read and deletes, the newer one another writer stores, the
# delete's tombstone, and a write that lands after the check read the key's history.
_READ = 1_900_000_000_000_000_000
_NEWER = _READ + 5_000_000_000
_TOMBSTONE = _READ + 10_000_000_000
_LATER = _TOMBSTONE + 5_000_000_000
# When each version was written: one instant, so two runs store the same rows.
_WRITTEN = datetime(2026, 1, 1)


class _LoggedCH(KeptCH):
    """A KeptCH that logs each statement and insert sent while `logging` is set."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.logging = False
        self.log: list[tuple[Any, ...]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if self.logging:
            self.log.append(("query", sql, json.dumps(params, sort_keys=True, default=str)))
        return await super().query_all(sql, params, **kw)

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        if self.logging:
            self.log.append(("insert", table, json.dumps(rows, sort_keys=True, default=str)))
        await super().insert(table, rows, *a, **kw)


def _world(monkeypatch: pytest.MonkeyPatch, path: Path) -> _LoggedCH:
    """loom.memory and its history on clickhouse-local, behind every client the delete
    reads and writes through."""
    from server.core import ch as ch_mod

    path.mkdir()
    ch = _LoggedCH(
        path,
        ddl("memory"),
        ddl("memory_versions"),
        view("memory_versions_mv"),
        ddl("delete_version_checks"),
        ddl("namespaces"),
    )
    monkeypatch.setattr(hm, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    for name in ("query_all", "query_one", "insert"):
        monkeypatch.setattr(ch_mod.get_client(), name, getattr(ch, name))
    return ch


@pytest.fixture(autouse=True)
def _wired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.memory.store.refusals.check_clickhouse", check_consent)

    @asynccontextmanager
    async def no_lease(*_key: str) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        # The caller's scope of a target reads the SEEN set of its shadow; a shadow named
        # as a target is one with no shadow of its own, as the server's loader builds it.
        shadows = {naming.shadow_of(t): (SEEN,) for t in targets or () if not naming.is_shadow(t)}
        return LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", load)


def _row(
    version: int,
    label: int,
    value: str,
    *,
    removed: tuple[str, ...] = (),
    tombstoned: bool = False,
) -> dict[str, Any]:
    """A version of the key: under the shadow, stored with label set `label`, or under the
    namespace itself with none (`label` 0); it carries the removal entries `removed`, and
    is a tombstone with `tombstoned`."""
    return build_first_version_row(
        {
            "org": ORG,
            "namespace": SHADOW if label else NS,
            **WHO,
            "memory_id": MEMORY_ID,
            "memory_key": KEY,
            "memory_type": "procedural",  # not embedded: no vector to retire
            "value": json.dumps(value),
            "value_json": "{}",
            "content_sha256": sha256_value(value),
            "actor": "process:writer",
            "source_class": "imported",
            "confidence": 1.0,
            "version": version,
            "label_set_id": label,
            "input_namespaces": _ENTRIES.get(label, []),
            "reach_removed": list(removed),
            "tombstoned_at": _WRITTEN if tombstoned else None,
        },
        now=_WRITTEN,
    )


async def _as(caller: AuthInfo | None, call: Callable[[], Awaitable[Any]]) -> Any:
    """`call` in a request made with `caller` (None: a worker pass), in a task of its own so
    the request's auth stays out of the test's context."""

    async def bound() -> Any:
        set_current_auth(caller)
        return await call()

    return await asyncio.create_task(bound())


def _labels_of(work: request_work.RequestWork) -> set[int]:
    """The label sets noted for the request's audit rows."""
    return {int(label["label_set_id"]) for labels in work.row_labels.values() for label in labels}


def _removals_of(work: request_work.RequestWork) -> set[str]:
    """The removal entries noted for the request's audit rows."""
    noted = work.row_labels.values()
    return {str(e) for labels in noted for label in labels for e in label.get("reach_removed", ())}


async def _head(ch: KeptCH, namespace: str = SHADOW) -> Any:
    """The key's head under `namespace`, whatever its label."""
    return await memory_repo.get_by_key_for_write(
        memory_repo.Identity(org=ORG, namespace=namespace, **WHO),
        KEY,
        strong=True,
        include_tombstoned=True,
        ch=ch,
    )


# ---- the recovery's recheck of the head -------------------------------------------------


async def _recovered(
    monkeypatch: pytest.MonkeyPatch, path: Path, *, head: str, caller: AuthInfo | None
) -> tuple[Any, _LoggedCH, request_work.RequestWork]:
    """A check whose tombstone is missing, run again: the history above the version it
    checked is read empty, and then the key's head becomes `head` before the recheck
    reads it (`hidden`: a version of UNSEEN; `served`: a version of SEEN; `missing`: no
    row at all). The answer, the client with every statement from the run's start, and
    the request's work bag."""
    ch = _world(monkeypatch, path)
    await ch.insert("loom.memory", [_row(_READ, SEEN, "Tuesdays")])
    check = {
        "org": ORG,
        "namespace": SHADOW,
        **WHO,
        "memory_key": KEY,
        "checked": _READ,
        "tombstone": _TOMBSTONE,
        "checked_state_sha256": "",
        "refuse_value": True,
    }
    (read,) = await memory_repo.fetch_version_rows(ORG, SHADOW, [(KEY, _READ)])
    check["checked_state_sha256"] = checked_state_sha256(read)
    after_checked = hm._after_checked

    async def then_the_head_moves(existing: Any, **kw: Any) -> tuple[list[int], list[int]]:
        found = await after_checked(existing, **kw)
        # Sent past the log: the move is another writer's, not the recheck's.
        if head == "missing":
            await KeptCH.execute(ch, "TRUNCATE TABLE loom.memory")
        else:
            row = _row(_NEWER, UNSEEN if head == "hidden" else SEEN, "Thursdays")
            await KeptCH.insert(ch, "loom.memory", [row])
        return found

    monkeypatch.setattr(hm, "_after_checked", then_the_head_moves)
    work = request_work.RequestWork()
    with request_work.bind(work):
        ch.logging = True
        out = await _as(caller, lambda: hm.rerun_delete_check(dict(check)))
        ch.logging = False
    return out, ch, work


@pytest.mark.parametrize(
    ("head", "answer"),
    [
        ("hidden", {"found": False, "reason": ""}),
        ("missing", {"found": False, "reason": ""}),
        ("served", {"found": True, "reason": "version_changed"}),
    ],
    ids=["hidden", "missing", "served"],
)
async def test_a_recheck_answers_a_head_its_caller_is_not_served_as_no_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, head: str, answer: dict[str, Any]
) -> None:
    """Fails when the recheck before a missing tombstone is written again reads the head
    under the bare shadow and decides on a head of a label set its caller does not read:
    the answer would say `version_changed`, telling the caller a newer version is
    stored, and the call's audit rows would take that version's label."""
    out, _ch, work = await _recovered(monkeypatch, tmp_path / "run", head=head, caller=CALLER)
    assert out is not None and out.tombstoned is False
    assert {"found": out.found, "reason": out.reason} == answer
    assert UNSEEN not in _labels_of(work)


async def test_a_hidden_head_runs_the_statements_of_no_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when what the recheck sends depends on a head its caller is not served: the
    statements, their parameters and the check's done row are those of a key with no
    head, and neither answer names what its statements read in `Server-Timing`, whose
    bytes read would count the hidden head's row."""
    runs = {}
    for head in ("hidden", "missing"):
        with monkeypatch.context() as m:
            runs[head] = await _recovered(m, tmp_path / head, head=head, caller=CALLER)
    (hidden, hidden_ch, hidden_work) = runs["hidden"]
    (missing, missing_ch, missing_work) = runs["missing"]
    assert hidden == missing
    assert hidden_ch.log == missing_ch.log
    assert any(entry[:2] == ("insert", "loom.delete_version_checks") for entry in hidden_ch.log)
    assert hidden_work.store_parts_withheld and missing_work.store_parts_withheld


async def test_the_worker_rechecks_every_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the worker, which finishes a check for the system and has no caller, has
    a head of any label set read as missing: it would close the check over a write it
    then misreports."""
    out, ch, _ = await _recovered(monkeypatch, tmp_path / "run", head="hidden", caller=None)
    assert out is not None and (out.found, out.reason) == (True, "version_changed")
    got = await _head(ch)
    assert got is not None and got.version == _NEWER and got.label_set_id == UNSEEN


# ---- the check after the tombstone ------------------------------------------------------


def _delete(read: int) -> Callable[[], Awaitable[Any]]:
    """memory.delete_version of version `read` of the key, under the namespace itself."""
    delete = MemoryDeleteVersionInput(
        org=ORG,
        namespace=NS,
        agent=WHO["agent"],
        user_id=WHO["user_id"],
        session_id=WHO["session_id"],
        memory_key=KEY,
        version=read,
    )
    return lambda: hm.handle_memory_delete_version(delete)


async def _deleted_while_written(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    *,
    label: int,
    caller: AuthInfo | None,
    removed: tuple[str, ...] = (),
    tombstoned: bool = False,
    late: bool = False,
) -> tuple[Any, _LoggedCH, request_work.RequestWork]:
    """memory.delete_version of the version the caller read, while another writer's plain
    write of a newer version of label set `label` (0: a version under the namespace
    itself, where the version read then is too), carrying the removal entries `removed`,
    commits after the delete's read, below the tombstone the delete draws; with
    `tombstoned`, another remover's tombstone of that version. It commits before the
    delete's tombstone is sent, which refuses it, or with `late` right after the
    tombstone is written. The answer, the client, and the request's work bag."""
    ch = _world(monkeypatch, path)
    # Read on the clock's past, so the tombstone the delete draws now is above the write.
    read = time.time_ns() - 10_000_000_000
    await ch.insert("loom.memory", [_row(read, SEEN if label else 0, "Tuesdays")])
    write_row = hm._write_tombstone_row
    landed: list[int] = []

    async def written_around(existing: Any, **kw: Any) -> None:
        if landed:
            return await write_row(existing, **kw)
        landed.append(int(kw["version"]) - 1_000)
        newer = [_row(landed[0], label, "Thursdays", removed=removed, tombstoned=tombstoned)]
        if not late:
            await KeptCH.insert(ch, "loom.memory", newer)
        await write_row(existing, **kw)
        if late:
            await KeptCH.insert(ch, "loom.memory", newer)

    monkeypatch.setattr(hm, "_write_tombstone_row", written_around)
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await _as(caller, _delete(read))
    got = await _head(ch, SHADOW if label else NS)
    # The other writer's version stays the head, written back above the tombstone.
    assert got is not None and got.value == "Thursdays"
    assert (got.tombstoned_at is not None) is tombstoned
    assert got.label_set_id == label and got.version > landed[0]
    assert tuple(got.reach_removed) == removed
    return out, ch, work


@pytest.mark.parametrize(
    ("label", "answer"),
    [
        (UNSEEN, {"found": False, "reason": ""}),
        (SEEN, {"found": True, "reason": "version_changed"}),
    ],
    ids=["hidden", "served"],
)
async def test_a_key_moved_on_to_a_version_its_caller_is_not_served_answers_as_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, label: int, answer: dict[str, Any]
) -> None:
    """Fails when the check answers `version_changed` over a newer version of a label set
    its caller does not read, or the copy that keeps that version above the tombstone
    notes its label for the call's audit rows: either would tell the caller the version
    exists. The copy itself is written either way."""
    out, _ch, work = await _deleted_while_written(
        monkeypatch, tmp_path / "run", label=label, caller=CALLER
    )
    assert out.tombstoned is False
    assert {"found": out.found, "reason": out.reason} == answer
    assert UNSEEN not in _labels_of(work)


@pytest.mark.parametrize(
    ("removed", "answer"),
    [
        ((_LAPSED,), {"found": False, "reason": ""}),
        ((), {"found": True, "reason": "version_changed"}),
    ],
    ids=["removed", "kept"],
)
async def test_a_key_moved_on_to_a_version_a_removal_hides_answers_as_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    removed: tuple[str, ...],
    answer: dict[str, Any],
) -> None:
    """Fails when the check over a key of the namespace itself answers `version_changed`
    over a newer version that carries a removal entry its caller does not hold, which the
    caller's read of the key leaves out (`label_scope.removals_admit`), or the copy that
    keeps that version above the tombstone notes the entry for the call's audit rows."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={NS: (_LAPSED,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    out, _ch, work = await _deleted_while_written(
        monkeypatch, tmp_path / "run", label=0, removed=removed, caller=CALLER
    )
    assert out.tombstoned is False
    assert {"found": out.found, "reason": out.reason} == answer
    assert _removals_of(work) == set()


@pytest.mark.parametrize("late", [True, False], ids=["after-the-tombstone", "before-it"])
@pytest.mark.parametrize(
    ("label", "removed"),
    [(UNSEEN, ()), (0, (_LAPSED,))],
    ids=["label-set", "removal"],
)
async def test_a_key_another_remover_took_in_a_version_its_caller_is_not_served_notes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    label: int,
    removed: tuple[str, ...],
    late: bool,
) -> None:
    """Fails when the check, finding the newer version another remover's tombstone of a
    version its caller is not served (of a label set it does not read, or carrying a
    removal entry it does not hold), notes that version's label or entry for the call's
    audit rows: the caller's own audit row of the call would leave its audit list. With
    this delete's tombstone written first (`late`), the check compares the other
    tombstone with it before copying it, which builds both rows."""
    if removed:

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return LabelScope(targets=targets, unheld={NS: (_LAPSED,)})

        monkeypatch.setattr(label_scope, "_loader", load)
    out, _ch, work = await _deleted_while_written(
        monkeypatch,
        tmp_path / "run",
        label=label,
        removed=removed,
        caller=CALLER,
        tombstoned=True,
        late=late,
    )
    assert out.tombstoned is False
    assert {"found": out.found, "reason": out.reason} == {"found": False, "reason": ""}
    assert UNSEEN not in _labels_of(work)
    assert _removals_of(work) == set()


class _Unloadable(Exception):
    """The label scope's load failed."""


async def test_a_scope_that_cannot_be_loaded_leaves_the_check_owed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the check after a written tombstone, unable to load the label scope it
    judges a newer version by, answers anything but the deferred 503 or marks the check
    done: it would answer on a version it cannot tell its caller is served, and no retry
    or worker would run it. The tombstone writes the check's row with it."""
    ch = _world(monkeypatch, tmp_path / "run")
    read = time.time_ns() - 10_000_000_000
    await ch.insert("loom.memory", [_row(read, SEEN, "Tuesdays")])
    write_row = hm._write_tombstone_row

    async def unloadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise _Unloadable

    async def then_written(existing: Any, **kw: Any) -> None:
        await write_row(existing, **kw)
        # Another writer's version commits below the tombstone just written, and from the
        # check on, the scope cannot be loaded.
        newer = _row(int(kw["version"]) - 1_000, UNSEEN, "Thursdays")
        await KeptCH.insert(ch, "loom.memory", [newer])
        monkeypatch.setattr(label_scope, "_loader", unloadable)

    monkeypatch.setattr(hm, "_write_tombstone_row", then_written)
    with pytest.raises(hm._DeleteDeferred) as raised:
        await _as(CALLER, _delete(read))
    cause = raised.value.__cause__
    assert isinstance(cause, _Unloadable)
    assert "_caller_served" in {frame.name for frame in traceback.extract_tb(cause.__traceback__)}
    checks = await ch.query_all("SELECT done FROM loom.delete_version_checks")
    assert checks and all(int(check["done"]) == 0 for check in checks)


# ---- under the Postgres authority -------------------------------------------------------


def _record(row: dict[str, Any]) -> dict[str, Any]:
    """The authority's head read record of `row` (`pg_memory._COUNTED_ROW`)."""
    return {
        **{col: row.get(col, "") for col in TYPED_HEAD_FIELDS},
        "row": sealed(pg_memory.encode_row(row)),
        "content_key": CONTENT_KEY,
        "folded_evidence": None,
        "folded_recall": None,
        "folded_recalled_at": None,
    }


def _pg_head(
    version: int, label: int, value: str = "Thursdays", *, tombstoned: bool = False
) -> dict[str, Any]:
    """A version of the key as the authority stores it: under the shadow, of label set
    `label`, or under the namespace itself with none (`label` 0); a tombstone with
    `tombstoned`."""
    return {
        "org": ORG,
        "namespace": SHADOW if label else NS,
        **WHO,
        "memory_key": KEY,
        "memory_id": MEMORY_ID,
        "memory_type": "procedural",
        "value": value,
        "content_sha256": sha256_value(value),
        "confidence": 1.0,
        "created_at": datetime(2030, 1, 1),
        "pinned": False,
        "expires_at": None,
        "tombstoned_at": datetime(2030, 1, 2) if tombstoned else None,
        "version": version,
        "label_set_id": label,
        "input_namespaces": _ENTRIES.get(label, []),
        "actor": "process:writer",
    }


def _pg_row(version: int, label: int, value: str, *, tombstoned: bool = False) -> Any:
    return memory_repo.MemoryRow(**_pg_head(version, label, value, tombstoned=tombstoned))


class _Authority:
    """The Postgres authority, whose head read of the key answers `head` (None: no head)
    whatever the statement binds. Each statement is listed, so a case checks that the read
    binds the shadow's name and no label term, which is what makes that answer the
    authority's."""

    def __init__(self) -> None:
        self.head: dict[str, Any] | None = None
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.statements.append((sql, args))
        return None if self.head is None else _record(self.head)


@pytest.fixture
def authority(monkeypatch: pytest.MonkeyPatch) -> _Authority:
    held = _Authority()

    async def closed(_check: Any) -> int:
        return 1

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchrow", held.fetchrow)
    monkeypatch.setattr(pg_delete_checks, "close", closed)
    return held


def _read_whole_name(statements: list[tuple[str, tuple[Any, ...]]], name: str = SHADOW) -> None:
    """The one head read binds the name `name` alone, and no label set or removal term."""
    ((sql, args),) = statements
    other = NS if name == SHADOW else SHADOW
    assert "loom.memory_current" in sql and [name] in args
    assert all(other not in (arg if isinstance(arg, list) else [arg]) for arg in args)
    assert "->>'label_set_id')::numeric" not in sql and "?|" not in sql


def _missing_tombstone_check(monkeypatch: pytest.MonkeyPatch, removed: Any) -> dict[str, Any]:
    """The check of a delete of `removed` whose tombstone is missing, with no version of
    the key above the one it checked."""

    async def nothing_above(*_a: Any, **_kw: Any) -> tuple[list[int], list[int]]:
        return [], []

    monkeypatch.setattr(hm, "_after_checked", nothing_above)
    return {
        "org": ORG,
        "namespace": SHADOW,
        **WHO,
        "memory_key": KEY,
        "checked": _READ,
        "tombstone": _TOMBSTONE,
        "checked_state_sha256": checked_state_sha256(removed),
    }


@pytest.mark.parametrize(
    ("caller", "answer"),
    [(CALLER, (False, "")), (None, (True, "version_changed"))],
    ids=["request", "worker"],
)
async def test_under_postgres_a_recheck_answers_a_hidden_head_as_no_head(
    authority: _Authority,
    monkeypatch: pytest.MonkeyPatch,
    caller: AuthInfo | None,
    answer: tuple[bool, str],
) -> None:
    """Fails when the recheck under the Postgres authority decides on a head of a label set
    its caller does not read, or notes it for the call's audit rows; the worker still
    judges it."""
    removed = _pg_row(_READ, SEEN, "Tuesdays")
    # Another writer's version, landed after the history read found nothing above.
    authority.head = _pg_head(_NEWER, UNSEEN)
    check = _missing_tombstone_check(monkeypatch, removed)
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await _as(caller, lambda: hm._recover_missing_tombstone(removed, check, _TOMBSTONE))
    assert (out.found, out.reason) == answer
    _read_whole_name(authority.statements)
    if caller is not None:
        assert UNSEEN not in _labels_of(work)


async def test_under_postgres_a_recheck_over_a_served_head_writes_the_tombstone(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the recheck under the Postgres authority, finding the head its caller is
    served still the version the delete read, does not write the missing tombstone again,
    or leaves that head's label off the call's audit rows."""
    removed = _pg_row(_READ, SEEN, "Tuesdays")
    authority.head = _pg_head(_READ, SEEN, "Tuesdays")
    check = _missing_tombstone_check(monkeypatch, removed)
    written: list[tuple[int, dict[str, Any]]] = []

    async def tombstone_row(existing: Any, **kw: Any) -> None:
        written.append((existing.version, kw))

    monkeypatch.setattr(hm, "_write_tombstone_row", tombstone_row)
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await _as(CALLER, lambda: hm._recover_missing_tombstone(removed, check, _TOMBSTONE))
    assert isinstance(out, int) and out > _TOMBSTONE
    ((version, kw),) = written
    assert version == _READ and kw["version"] == out and kw["exact"] is True
    _read_whole_name(authority.statements)
    assert _labels_of(work) == {SEEN}


@pytest.mark.parametrize(
    ("newest", "head", "answer"),
    [
        (UNSEEN, "later", (False, "")),
        (SEEN, "later", (True, "version_changed")),
        (UNSEEN, "tombstone", (False, "")),
    ],
    ids=["hidden-under-a-later-write", "served-under-a-hidden-write", "hidden-over-the-tombstone"],
)
async def test_under_postgres_a_key_moved_on_notes_no_hidden_label(
    authority: _Authority,
    monkeypatch: pytest.MonkeyPatch,
    newest: int,
    head: str,
    answer: tuple[bool, str],
) -> None:
    """Fails when the check under the Postgres authority answers `version_changed` over a
    newer version its caller does not read, or the read of the head the copy of that
    version would go over notes a hidden head's label for the call's audit rows. The
    newer version committed below the delete's tombstone, so the head is that tombstone
    (`tombstone`) or a write that landed after the check read the key's history (`later`,
    of a label set the caller does not read), and the copy goes over the tombstone
    alone."""
    removed = _pg_row(_READ, SEEN, "Tuesdays")
    newer = _pg_row(_TOMBSTONE - 1_000, newest, "Thursdays")
    if head == "later":
        authority.head = _pg_head(_LATER, UNSEEN, "Fridays")
    else:
        authority.head = _pg_head(_TOMBSTONE, SEEN, "Tuesdays", tombstoned=True)

    async def above(*_a: Any, **_kw: Any) -> tuple[list[int], list[int]]:
        return [], [newer.version]

    async def version_row(_existing: Any, version: int) -> Any:
        assert version == newer.version
        return newer

    copies: list[tuple[list[dict[str, Any]], list[Any]]] = []

    async def over_heads(rows: list[dict[str, Any]], heads: list[Any], **_kw: Any) -> None:
        copies.append((rows, heads))

    monkeypatch.setattr(hm, "_after_checked", above)
    monkeypatch.setattr(hm, "_version_row", version_row)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", over_heads)
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await _as(
            CALLER,
            lambda: hm._key_moved_on(removed, checked=_READ, tombstone=_TOMBSTONE, withdrawn=False),
        )
    assert out is not None and (out.found, out.reason) == answer
    _read_whole_name(authority.statements)
    assert UNSEEN not in _labels_of(work)
    if head == "later":
        assert copies == []  # the head is not this delete's tombstone
        return
    (([copy], [over]),) = copies
    assert over.version == _TOMBSTONE and over.tombstoned_at is not None
    assert copy["version"] > _TOMBSTONE and json.loads(copy["value"]) == newer.value
    assert copy["label_set_id"] == UNSEEN and copy["tombstoned_at"] is None


# ---- a head read through a publication request ----------------------------------------


@pytest.mark.parametrize("store", ["clickhouse", "postgres"])
async def test_a_recheck_over_a_head_read_through_a_publication_request_writes_the_tombstone(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, store: str
) -> None:
    """Fails when the recheck judges the head by a condition other than the live heads'
    (`label_scope.REQUESTED_TABLES`), which lets in the version an open publication
    request names: a caller that reads the version it deletes only through such a request
    would have the unchanged head read as no head, the check closed with `found=false`,
    and the tombstone never written."""
    asked = RequestedRow(MEMORY_ID, UNSEEN, sha256_value("Tuesdays"), NS)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        # The caller reads no label set of the shadow, only the version the request names.
        requested = {naming.shadow_of(t): (asked,) for t in targets or () if t == NS}
        return LabelScope(targets=targets, requested=requested)

    monkeypatch.setattr(label_scope, "_loader", load)
    if store == "postgres":
        held: _Authority = request.getfixturevalue("authority")
        held.head = _pg_head(_READ, UNSEEN, "Tuesdays")
        removed = _pg_row(_READ, UNSEEN, "Tuesdays")
    else:
        ch = _world(monkeypatch, tmp_path / "run")
        await ch.insert("loom.memory", [_row(_READ, UNSEEN, "Tuesdays")])
        (removed,) = await memory_repo.fetch_version_rows(ORG, SHADOW, [(KEY, _READ)])
    check = _missing_tombstone_check(monkeypatch, removed)
    written: list[int] = []

    async def tombstone_row(existing: Any, **kw: Any) -> None:
        written.append(existing.version)

    monkeypatch.setattr(hm, "_write_tombstone_row", tombstone_row)
    work = request_work.RequestWork()
    with request_work.bind(work):
        out = await _as(CALLER, lambda: hm._recover_missing_tombstone(removed, check, _TOMBSTONE))
    assert isinstance(out, int) and out > _TOMBSTONE
    assert written == [_READ]
    assert _labels_of(work) == {UNSEEN}


# ---- Server-Timing ----------------------------------------------------------------------


_SUMMARY = {"read_rows": "1000", "read_bytes": "48200", "elapsed_ns": "3750000"}


@pytest.mark.parametrize(
    ("newest", "answer"),
    [
        ("hidden", (False, "")),
        ("tombstone", (False, "")),
        ("served", (True, "version_changed")),
        (None, None),
    ],
    ids=["hidden", "tombstone", "served", "stands"],
)
async def test_every_answer_of_a_key_moved_on_withholds_its_store_parts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    newest: str | None,
    answer: tuple[bool, str] | None,
) -> None:
    """Fails when the answer of a key that moved on names what its statements counted and
    read in `Server-Timing` or its ledger row: a newest version its caller is not served
    and another remover's tombstone both answer `found=false` after different statements,
    so their counts would tell the two apart. A delete that stands keeps them. The newest
    version (`newest`) is stored below the delete's tombstone, which is not in the key's
    history."""
    ch = _world(monkeypatch, tmp_path / "run")
    rows = [_row(_READ, SEEN, "Tuesdays")]
    if newest is not None:
        label = UNSEEN if newest == "hidden" else SEEN
        gone = newest == "tombstone"
        rows.append(_row(_TOMBSTONE - 1_000, label, "Thursdays", tombstoned=gone))
    await ch.insert("loom.memory", rows)
    (removed,) = await memory_repo.fetch_version_rows(ORG, SHADOW, [(KEY, _READ)])
    with request_work.http_owner({}):
        bag = request_work.begin()
        request_work.note_ch_summary(dict(_SUMMARY))
        out = await _as(
            CALLER,
            lambda: hm._key_moved_on(removed, checked=_READ, tombstone=_TOMBSTONE, withdrawn=False),
        )
        header = server_timing_header(5, narrowed=False)
    assert (None if out is None else (out.found, out.reason)) == answer
    assert ("ch;dur" in header) is (newest is None)
    assert ("out_ch_statements" in request_work_columns(bag)) is (newest is None)


# ---- a key held under the namespace and under its derived shadow ------------------------


async def test_a_recheck_of_a_version_of_the_namespace_reads_the_namespace_s_own_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the recheck before a missing tombstone of a version of the namespace
    itself is written again reads the key's head under the request's label scope of the
    namespace, which reads the shadow rows the caller reads too and picks a newer one of
    those at the same identity over the namespace's own head: the recheck would answer
    `version_changed` and close the check, and the version the caller deleted would stay
    live."""
    ch = _world(monkeypatch, tmp_path / "run")
    await ch.insert("loom.memory", [_row(_READ, 0, "Tuesdays"), _row(_NEWER, SEEN, "Thursdays")])
    (removed,) = await memory_repo.fetch_version_rows(ORG, NS, [(KEY, _READ)])
    check = {
        "org": ORG,
        "namespace": NS,
        **WHO,
        "memory_key": KEY,
        "checked": _READ,
        "tombstone": _TOMBSTONE,
        "checked_state_sha256": checked_state_sha256(removed),
        "refuse_value": True,
    }
    out = await _as(CALLER, lambda: hm._recover_missing_tombstone(removed, check, _TOMBSTONE))
    assert isinstance(out, int) and out > _TOMBSTONE
    own = await _head(ch, NS)
    assert own is not None and own.version == out and own.tombstoned_at is not None
    other = await _head(ch, SHADOW)
    assert other is not None and other.version == _NEWER and other.tombstoned_at is None


async def test_under_postgres_a_copy_over_a_tombstone_of_the_namespace_reads_its_own_head(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of the head a copy goes over, for a version of the namespace
    itself, takes the request's label scope of the namespace, which reads the shadow rows
    the caller reads too and serves a live one of those before the namespace's own
    tombstone: the copy that keeps another writer's version above this delete's tombstone
    would be left unwritten. The authority answers that served shadow row to a head read
    that binds the shadow's name, and this delete's tombstone to one that binds the
    namespace's own name alone."""
    tombstone = _pg_head(_TOMBSTONE, 0, "Tuesdays", tombstoned=True)
    served = _pg_head(_LATER, SEEN, "Fridays")

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any]:
        authority.statements.append((sql, args))
        bound = [v for arg in args for v in (arg if isinstance(arg, list) else [arg])]
        return _record(served if SHADOW in bound else tombstone)

    newer = _pg_row(_TOMBSTONE - 1_000, 0, "Thursdays")
    copies: list[tuple[list[dict[str, Any]], list[Any]]] = []

    async def over_heads(rows: list[dict[str, Any]], heads: list[Any], **_kw: Any) -> None:
        copies.append((rows, heads))

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", over_heads)
    await _as(CALLER, lambda: hm._write_above(newer, tombstone=_TOMBSTONE))
    assert len(copies) == 1, "no copy over this delete's tombstone"
    (([copy], [over]),) = copies
    assert over.namespace == NS and over.version == _TOMBSTONE and over.tombstoned_at is not None
    assert copy["version"] > _TOMBSTONE and json.loads(copy["value"]) == newer.value
    _read_whole_name(authority.statements, NS)


# ---- a retry of a deferred delete -------------------------------------------------------


class _CheckFailed(Exception):
    """The check after the delete's tombstone failed."""


async def _deferred_delete(
    monkeypatch: pytest.MonkeyPatch, path: Path, *, label: int, removed: tuple[str, ...] = ()
) -> tuple[_LoggedCH, int]:
    """memory.delete_version, under the namespace's name, of a version stored in its shadow
    with label set `label` (0: under the namespace itself) and carrying the removal entries
    `removed`, by a caller whose scope reads both of the shadow's sets and holds every
    entry: the tombstone is written and the check after it fails, so the call answers the
    deferred 503 and the check stays owed. The client and the version deleted."""
    ch = _world(monkeypatch, path)
    read = time.time_ns() - 10_000_000_000
    await ch.insert("loom.memory", [_row(read, label, "Tuesdays", removed=removed)])
    finish = hm.finish_delete_check
    failed: list[bool] = []

    async def fails_once(*a: Any, **kw: Any) -> Any:
        if not failed:
            failed.append(True)
            raise _CheckFailed
        return await finish(*a, **kw)

    async def reads_both(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        both = (SEEN, UNSEEN)
        shadows = {naming.shadow_of(t): both for t in targets or () if not naming.is_shadow(t)}
        return LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(hm, "finish_delete_check", fails_once)
    with monkeypatch.context() as m:
        m.setattr(label_scope, "_loader", reads_both)
        with pytest.raises(hm._DeleteDeferred):
            await _as(CALLER, _delete(read))
    return ch, read


async def _checks(ch: KeptCH) -> list[tuple[str, int]]:
    """Each check of the key's deletes: the name it is filed under and whether it ran."""
    rows = await ch.query_all("SELECT namespace, done FROM loom.delete_version_checks FINAL")
    return [(str(r["namespace"]), int(r["done"])) for r in rows]


@pytest.mark.parametrize(
    ("label", "served"), [(SEEN, True), (UNSEEN, False)], ids=["served", "hidden"]
)
async def test_a_retry_runs_the_owed_check_of_a_version_stored_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, label: int, served: bool
) -> None:
    """Fails when a retry of a deferred delete looks up the check it owes under the name the
    call names alone: the check of a version stored in the namespace's derived shadow is
    filed under the shadow, so the retry would answer `found=false` and leave the check to
    the worker. A retry by a caller the removed version is not served (here, one whose
    scope reads the shadow's other set) answers `found=false` as for no check, leaves the
    check owed, and notes no label; whatever the retry finds, its `Server-Timing` and
    ledger row carry no statement count or bytes read, which would tell such a check from
    none."""
    ch, read = await _deferred_delete(monkeypatch, tmp_path / "run", label=label)
    assert await _checks(ch) == [(SHADOW, 0)]
    with request_work.http_owner({}):
        bag = request_work.begin()
        request_work.note_ch_summary(dict(_SUMMARY))
        out = await _as(CALLER, _delete(read))
        header = server_timing_header(5, narrowed=False)
    if served:
        assert out.tombstoned is True and out.version is not None and out.version > read
        assert await _checks(ch) == [(SHADOW, 1)]
        assert SEEN in _labels_of(bag)
    else:
        assert (out.tombstoned, out.found, out.reason) == (False, False, "")
        assert await _checks(ch) == [(SHADOW, 0)]
        assert UNSEEN not in _labels_of(bag)
    assert "ch;dur" not in header
    assert "out_ch_statements" not in request_work_columns(bag)


async def test_a_retry_leaves_owed_the_check_of_a_version_a_removal_hides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a retry runs the owed check of a version of the namespace itself that
    carries a removal entry its caller does not hold, which the caller's read of the key
    leaves out (`label_scope.removals_admit`): the answer would say the delete stands,
    telling the caller the version exists. The retry answers `found=false`, as for no
    check, leaves the check owed and notes no removal entry for the call's audit rows."""
    ch, read = await _deferred_delete(monkeypatch, tmp_path / "run", label=0, removed=(_LAPSED,))
    assert await _checks(ch) == [(NS, 0)]

    async def lapsed(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={NS: (_LAPSED,)})

    monkeypatch.setattr(label_scope, "_loader", lapsed)
    with request_work.http_owner({}):
        bag = request_work.begin()
        request_work.note_ch_summary(dict(_SUMMARY))
        out = await _as(CALLER, _delete(read))
        header = server_timing_header(5, narrowed=False)
    assert (out.tombstoned, out.found, out.reason) == (False, False, "")
    assert await _checks(ch) == [(NS, 0)]
    assert _removals_of(bag) == set()
    assert "ch;dur" not in header


class _Failed(Exception):
    """A store failed while a retry ran an owed check."""


@pytest.mark.parametrize("point", ["wait", "history", "close", "scope"])
async def test_a_retry_that_fails_before_its_caller_is_known_served_answers_as_for_no_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    point: str,
) -> None:
    """Fails when a retry whose run of the owed check fails before its caller is known to
    be served the removed version answers the deferred 503, with its `deferred` audit row,
    its `check_deferred` degradation and its warning: the same call over no check answers
    `found=false`, so for a caller the version is hidden from the 503 would tell the check
    exists. The caller here is served the version, and gets `found=false` too; the check
    stays owed to the worker. The failure is the wait for ClickHouse to hold the key's rows
    (`wait`: under Postgres, a write ClickHouse has not received within it), the history
    read (`history`), the close of the check of a version erased since (`close`), or the
    load of the label scope the caller is judged by (`scope`)."""
    ch, read = await _deferred_delete(monkeypatch, tmp_path / "run", label=0)
    assert await _checks(ch) == [(NS, 0)]

    async def fails(*_a: Any, **_kw: Any) -> Any:
        raise _Failed

    if point == "wait":
        monkeypatch.setattr(hm, "_history_in_clickhouse", fails)
    elif point == "history":
        monkeypatch.setattr(memory_repo, "fetch_version_rows", fails)
    elif point == "close":
        await KeptCH.execute(ch, "TRUNCATE TABLE loom.memory_versions")  # erased since
        monkeypatch.setattr(hm, "_close_check", fails)
    else:
        loads: list[tuple[str, ...] | None] = []

        async def loads_once(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            loads.append(targets)
            if len(loads) > 1:
                raise _Failed
            return LabelScope(targets=targets, shadows={SHADOW: (SEEN,)})

        monkeypatch.setattr(label_scope, "_loader", loads_once)
    deferred: list[Any] = []
    noted: list[tuple[Any, ...]] = []

    async def audit_deferred(input: Any) -> None:
        deferred.append(input)

    monkeypatch.setattr(hm, "_audit_deferred", audit_deferred)
    monkeypatch.setattr(hm.degradations, "partial", lambda *a, **_kw: noted.append(a))
    caplog.clear()  # the deferred call's own warning
    with caplog.at_level(logging.INFO, logger=hm.log.name):
        out = await _as(CALLER, _delete(read))
    assert (out.tombstoned, out.found, out.reason) == (False, False, "")
    assert await _checks(ch) == [(NS, 0)]
    assert deferred == [] and noted == []
    assert [r.levelno for r in caplog.records if r.name == hm.log.name] == [logging.INFO]
    assert KEY not in caplog.text and str(read) not in caplog.text


async def test_under_postgres_a_retry_finds_the_check_job_of_a_version_stored_in_the_shadow(
    authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retry under the Postgres authority looks up the check's job by the
    name the call names alone: the job the tombstone's commit inserted for a version
    stored in the shadow is named under the shadow (`pg_delete_checks.dedup_key`), so the
    retry would answer `found=false`."""
    owed = {
        "org": ORG,
        "namespace": SHADOW,
        **WHO,
        "memory_key": KEY,
        "checked": _READ,
        "tombstone": _TOMBSTONE,
        "checked_state_sha256": "",
        "refuse_value": True,
    }
    spec = pg_delete_checks.job(owed)
    looked: list[str] = []

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        if sql != pg_delete_checks._OPEN:
            return None  # the key's head is the delete's tombstone, which the read leaves out
        looked.append(str(args[2]))
        if (args[1], args[2]) != (spec.dedup_key, spec.namespace):
            return None
        return {"namespace": spec.namespace, "payload": spec.payload}

    ran: list[dict[str, Any]] = []

    async def rerun(check: dict[str, Any], **_kw: Any) -> MemoryDeleteVersionOutput:
        ran.append(check)
        return MemoryDeleteVersionOutput(tombstoned=True, version=_TOMBSTONE)

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    monkeypatch.setattr(hm, "rerun_delete_check", rerun)
    out = await _as(CALLER, _delete(_READ))
    assert out.tombstoned is True and out.version == _TOMBSTONE
    assert looked == [NS, SHADOW]
    (check,) = ran
    assert check["namespace"] == SHADOW and int(check["checked"]) == _READ


# ---- the chunks a standing delete puts back ---------------------------------------------


@pytest.mark.parametrize("newer", [True, False], ids=["hidden-write", "none"])
async def test_the_restore_of_shared_chunks_withholds_its_store_parts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, newer: bool
) -> None:
    """Fails when the restore of the chunks a removed version shares with a value search
    still serves names what its statements counted and read in `Server-Timing` or its
    ledger row: it reads the key's newest value after the removed version from history
    whatever the caller may read, so a write of a label set the caller does not read,
    landed after the check, sends more statements than no write. That write's shared
    chunks are put back all the same, and its label is noted for no audit row."""
    from server.memory.app import set_chunks

    ch = _world(monkeypatch, tmp_path / "run")
    # Longer than a row's excerpt holds, so a write of it cuts it into chunks.
    value = "The plan meets on Tuesdays. " * 200
    trace = hm.delete_version_trace(_READ)
    rows = [
        _row(_READ, SEEN, value),
        {**_row(_TOMBSTONE, SEEN, value, tombstoned=True), "source_trace": trace},
    ]
    if newer:
        rows.append(_row(_LATER, UNSEEN, value))
    await ch.insert("loom.memory", rows)
    (removed,) = await memory_repo.fetch_version_rows(ORG, SHADOW, [(KEY, _READ)])
    restored: list[frozenset[tuple[int, str]]] = []

    async def restore(*, identities: frozenset[tuple[int, str]], **_kw: Any) -> int:
        restored.append(identities)
        return len(identities)

    monkeypatch.setattr(set_chunks, "restore_set_chunks", restore)
    with request_work.http_owner({}):
        bag = request_work.begin()
        request_work.note_ch_summary(dict(_SUMMARY))
        await _as(
            CALLER,
            lambda: hm._restore_newer_chunks(
                removed, tombstone=_TOMBSTONE, op="memory.delete_version", scope=WHOLE_NAMESPACE
            ),
        )
        header = server_timing_header(5, narrowed=False)
    shared = set_chunks.passage_identities(value, "procedural")
    assert shared and restored == [shared if newer else frozenset()]
    assert "ch;dur" not in header
    assert "out_ch_statements" not in request_work_columns(bag)
    assert UNSEEN not in _labels_of(bag)
