# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""`namespace.restore`'s supersede of each restored key's live head under the other name (the
target's derived shadow for a row restored into the target, the target for one restored into
the shadow), on clickhouse-local against the production tables. A head the caller is served
is tombstoned on the request, as statements it counts; one it is not served is tombstoned on
the request too, before the answer, as private work (`labels.remove_unserved`), so the
restore sends, counts, notes and logs under its request id what the same restore of a key
with no such head does. Only the rows the restore wrote supersede. The cases on
clickhouse-local skip without the `clickhouse` binary."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core import label_scope
from server.core.per_item_scope import Rows
from server.identity.api.models import _SnapshotMemoryRow
from server.memory.app import snapshot_rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH
from tests.unit.test_namespace_restore_existing_target import (
    wire,  # noqa: F401 — fixture reuse
)
from tests.unit.test_restore_labelled_key import (
    _ALONE_KEY,
    _ME,
    _WARM_KEY,
    KEY,
    ORG,
    READ_SET,
    SHADOW,
    TARGET,
    WHO,
    _in_requests,
    _labelled,
    _own_items,
    _row,
    _stored,
    restoring,  # noqa: F401 — fixture reuse
)

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")
_local = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# Above every stored version, as a restore's `time_ns` base is.
_VERSION_BASE = 10**18


def _planned(key: str, **label: Any) -> snapshot_rows.RestoredRow:
    """The payload row of `key`, with the label it names (`label`'s entries, or none)."""
    return snapshot_rows.RestoredRow.as_sent(
        _SnapshotMemoryRow(
            memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
            **WHO,
            run_id="-",
            memory_key=key,
            memory_type="semantic",
            value='"deploys run on Thursdays"',
            confidence=1.0,
            source_trace="",
            pinned=False,
            **label,
        )
    )


def _restored(key: str, **label: Any) -> list[dict[str, Any]]:
    """The version row a restore of `key` writes into the target (or, with entries in
    `label`, into its shadow) for the caller `_ME`, as `restore_rows` builds it."""
    return snapshot_rows.restore_rows(
        [_planned(key, **label)],
        org=ORG,
        target_namespace=TARGET,
        rebind_agent=None,
        version_base=_VERSION_BASE,
        actor=_ME,
    )


def _supersede(rows: list[dict[str, Any]], ch: KeptCH) -> Any:
    """The restore's supersede once `rows` are in, as `handle_namespace_restore` calls it:
    nothing of it reaches the restore's answer."""

    async def call() -> None:
        await ch.insert("loom.memory", rows)
        await snapshot_rows.supersede_other_names(rows, ch=ch)

    return call


async def _two_worlds(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    other: dict[str, Any],
) -> tuple[Any, Any]:
    """The supersede of a plain restored row of `KEY`, whose shadow holds `other`, and of
    one of a key with no version there, each in an HTTP request of its own after a first
    restore that fills the process's caches; their worlds. Each load of the request's label
    scope is noted with the statements, as the load reads the caller's grants and sets."""
    from tests.unit.test_hidden_removals_private import _call

    await ch.insert("loom.memory", [other])
    running = _in_requests(ch, monkeypatch, caplog)
    load = label_scope._loader
    assert load is not None

    async def noted(org: str, targets: tuple[str, ...] | None) -> Any:
        running.note("label scope")
        return await load(org, targets)

    monkeypatch.setattr(label_scope, "_loader", noted)
    await _call(running, _supersede(_restored(_WARM_KEY), ch), caplog)
    over_hidden = await _call(running, _supersede(_restored(KEY), ch), caplog)
    alone = await _call(running, _supersede(_restored(_ALONE_KEY), ch), caplog)
    return over_hidden, alone


@_local
async def test_a_restore_over_a_hidden_head_under_the_other_name_counts_as_one_over_none(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a restore whose key holds a head under the shadow of a label set the
    caller does not read sends that head's tombstone, or what retires with it, as
    statements the request counts (its write trace, ledger row and, outside a labelled org,
    `Server-Timing` would show work the same restore of a key with no such head does not
    do), leaves it for after its answer, or notes or logs under its request id otherwise
    than that restore. The head is still tombstoned before the answer."""
    from tests.unit.test_hidden_removals_private import _same_request

    ch, _ = restoring
    over_hidden, alone = await _two_worlds(ch, monkeypatch, caplog, _labelled(200))
    _same_request(over_hidden, alone)
    assert ("label scope", True) in alone.sent
    assert ("insert loom.memory", False) in over_hidden.sent
    (superseded,) = await _stored(ch, "loom.memory", SHADOW)
    assert superseded["tombstoned_at"] is not None
    assert superseded["source_trace"] == "superseded:label"


@_local
async def test_a_failed_tombstone_of_a_hidden_head_is_logged_from_no_request(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when the restore whose tombstone of a hidden head under the other name fails
    is itself refused, or counts, notes or logs under its request id otherwise than the
    restore of a key with no such head, or when the failure is not logged for the
    operator: the warning carries no request id, and the head stays for the key's next
    write."""
    from server.memory.app import handlers
    from tests.unit.test_hidden_removals_private import _same_request

    async def refused(rows: Any, **_: Any) -> list[Any]:
        raise RuntimeError("the store refused the tombstone")

    monkeypatch.setattr(handlers, "tombstone_unannounced", refused)
    ch, _ = restoring
    over_hidden, alone = await _two_worlds(ch, monkeypatch, caplog, _labelled(200))
    _same_request(over_hidden, alone)
    restores = [
        [m for m in w.apart if m.startswith("namespace.restore")] for w in (over_hidden, alone)
    ]
    assert restores == [
        ["namespace.restore: 1 row(s) the request is not served stay: RuntimeError"],
        [],
    ]
    (left,) = await _stored(ch, "loom.memory", SHADOW)
    assert left["tombstoned_at"] is None


@_local
async def test_a_failed_tombstone_of_a_served_head_fails_the_restore(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The key's head under the shadow is one the caller reads, and its tombstone fails.
    Fails when the restore answers, as when the served head's failure is logged and left
    the way a hidden head's is: the restore's own removal failed, and it writes no audit
    row, so a retry restores the snapshot again. The head stays for the key's next write."""
    from server.memory.app import handlers
    from tests.unit.test_hidden_removals_private import _call

    async def refused(rows: Any, **_: Any) -> list[Any]:
        raise RuntimeError("the store refused the tombstone")

    monkeypatch.setattr(handlers, "tombstone_unannounced", refused)
    ch, _ = restoring
    await ch.insert("loom.memory", [_labelled(200, READ_SET)])
    running = _in_requests(ch, monkeypatch, caplog)

    with pytest.raises(RuntimeError, match="refused the tombstone"):
        await _call(running, _supersede(_restored(KEY), ch), caplog)

    (left,) = await _stored(ch, "loom.memory", SHADOW)
    assert left["tombstoned_at"] is None


@_local
@pytest.mark.parametrize("mode", ["admitted", "own", "plain"])
async def test_a_served_head_under_the_other_name_is_superseded_on_the_request(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """The key's head under the other name is one the caller reads: a shadow version of a
    label set it reads (`admitted`), under the per-item mode `own` its own shadow version
    of a set that carries items (`own`), or the target's plain version beside a row
    restored into the shadow (`plain`). Fails when that head is tombstoned as private work,
    as when the split judges it on no table, where `own` reads as `none`: the caller is
    served it, so its removal is the request's and counts."""
    from tests.unit.test_hidden_removals_private import _call

    ch, _ = restoring
    if mode == "plain":
        held, rows = TARGET, _restored(KEY, input_namespaces=["ops#5"])
        await ch.insert("loom.memory", [_row(str(uuid.uuid4()), KEY, TARGET, version=200)])
    else:
        held, rows = SHADOW, _restored(KEY)
        await ch.insert("loom.memory", [_labelled(200, READ_SET, actor=_ME)])
    running = _in_requests(ch, monkeypatch, caplog)
    if mode == "own":
        _own_items(monkeypatch)
    supersede = _supersede(rows, ch)

    async def call() -> Any:
        with label_scope.per_item_ceiling(Rows.OWN if mode == "own" else Rows.ADMITTED):
            return await supersede()

    world = await _call(running, call, caplog)

    assert ("insert loom.memory", True) in world.sent
    assert ("insert loom.memory", False) not in world.sent
    (superseded,) = await _stored(ch, "loom.memory", held)
    assert superseded["tombstoned_at"] is not None
    assert superseded["source_trace"] == "superseded:label"


async def test_a_row_the_insert_left_out_supersedes_nothing(
    wire: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The insert left out one of the restore's rows: its memory turned protected after the
    plan was checked (`late`). Fails when the supersede is handed that row too: the live
    head of its key under the other name would be tombstoned though the restore wrote
    nothing at that key, a removal its writer did not ask for."""
    from server.identity.app import namespace_snapshot
    from server.operations.base import Role
    from tests.unit.test_namespace_restore_existing_target import _restore_input

    install, _grants = wire
    install(None, "kim@x", Role.WRITER)
    written, late = _restored(_ALONE_KEY), _restored(KEY)
    planned = [_planned(_ALONE_KEY), _planned(KEY)]
    counts = snapshot_rows.RestoreCounts()
    superseded: list[Any] = []

    async def plan(*_: Any) -> Any:
        return namespace_snapshot._Restored([*written, *late], planned, 0, 0, counts)

    async def unrefused(*_: Any, **__: Any) -> None:
        return None

    async def insert(rows: Any, **_: Any) -> tuple[bool, list[Any]]:
        return False, list(late)

    async def supersede(rows: Any, **_: Any) -> None:
        superseded.extend(rows)

    monkeypatch.setattr(namespace_snapshot, "_restore_payload", plan)
    monkeypatch.setattr(snapshot_rows, "refuse_forgotten", unrefused)
    monkeypatch.setattr(snapshot_rows, "insert_version_rows", insert)
    monkeypatch.setattr(snapshot_rows, "supersede_other_names", supersede)

    out = await namespace_snapshot.handle_namespace_restore(_restore_input())

    assert out.restored and out.counts["skipped_protected"] == 1
    assert superseded == written
