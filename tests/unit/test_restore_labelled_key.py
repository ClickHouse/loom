"""`memory.restore` of a key whose versions are stored in its target's derived shadow, on
clickhouse-local against the production tables. The routing read finds the key under
either name, as the request's label scope serves it, so a deleted labelled key comes back,
and its search row comes back under the name the row is stored under; the key's live
version under the other name is superseded. The status a restored duplicate or conflicted
row takes is judged on the rows the request reads under the target and its shadow, never
on one its label hides. Skips without the `clickhouse` binary."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.errors import BackendUnavailableError
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryRestoreInput, MemoryRestoreOutput
from server.memory.app import restore
from server.memory.store import key_write_lock
from server.memory.store.rows import build_first_version_row, next_version
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, TARGET, SHADOW = "acme", "c", "c~derived"
READ_SET, OTHER_SET = 7, 8
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
DUPLICATE_ID = "11111111-1111-1111-1111-111111111111"
# When the rows were written: a memory row's reinforcement stamp, which its search row
# carries too.
_WRITTEN = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=2)
ORIGINAL_ID = "22222222-2222-2222-2222-222222222222"


def _loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope as its loader builds it: of the target, the target's rows and
    its shadow's `READ_SET` rows; of any other name, that name's rows alone, a shadow's
    every row included."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets == (TARGET,):
            return LabelScope(targets=targets, shadows={SHADOW: (READ_SET,)})
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> KeptCH:
    local = KeptCH(tmp_path, ddl("memory"))
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    _loader(monkeypatch)
    return local


def _row(memory_id: str, key: str, namespace: str, **over: Any) -> dict[str, Any]:
    """A version row of `key`, labelled `READ_SET` when stored in the shadow."""
    labelled = namespace == SHADOW
    return build_first_version_row(
        {
            "org": ORG,
            "namespace": namespace,
            **WHO,
            "memory_id": memory_id,
            "memory_key": key,
            "memory_type": "semantic",
            "value": '"deploys run on Thursdays"',
            "content_sha256": sha256_value("deploys run on Thursdays"),
            "confidence": 1.0,
            "version": 100,
            "input_namespaces": ["r1#0"] if labelled else [],
            "label_set_id": READ_SET if labelled else 0,
            **over,
        },
        now=_WRITTEN,
    )


async def _standing_of_duplicate(ch: KeptCH, original_namespace: str, label: int) -> str:
    """The status a restore brings back for a shadow row deleted while a duplicate of a
    row stored under `original_namespace` with the label set `label`."""
    original = _row(ORIGINAL_ID, "orig", original_namespace)
    if original_namespace == SHADOW:
        original["label_set_id"] = label
    duplicate = _row(DUPLICATE_ID, "dup", SHADOW, status="duplicate", duplicate_of=ORIGINAL_ID)
    await ch.insert("loom.memory", [original, duplicate])
    row = await memory_repo.get_by_key(
        memory_repo.Identity(org=ORG, namespace=TARGET, **WHO),
        "dup",
        scope=restore.WHOLE_NAMESPACE,
        ch=ch,
    )
    assert row is not None and row.namespace == SHADOW
    return await restore._standing(row, "duplicate", ch=ch)


async def test_a_labelled_duplicate_stays_one_behind_an_original_of_its_target(
    ch: KeptCH,
) -> None:
    """Fails when the original is read under the shadow's name alone: an original stored
    in the target is then never found, and the duplicate comes back `active` beside it."""
    assert await _standing_of_duplicate(ch, TARGET, 0) == "duplicate"


@pytest.mark.parametrize(
    ("label", "status"), [(READ_SET, "duplicate"), (OTHER_SET, "active")], ids=["read", "hidden"]
)
async def test_a_labelled_duplicate_is_judged_by_an_original_its_caller_reads(
    ch: KeptCH, label: int, status: str
) -> None:
    """Fails when the original is read under the shadow's plain filter, which admits every
    row of the shadow: a restore then answers `duplicate` over an original whose label the
    caller does not hold, which tells it that row is there."""
    assert await _standing_of_duplicate(ch, SHADOW, label) == status


@pytest.mark.parametrize(
    ("namespace", "label", "status"),
    [(TARGET, 0, "conflicted"), (SHADOW, READ_SET, "conflicted"), (SHADOW, OTHER_SET, "active")],
    ids=["target", "read", "hidden"],
)
async def test_a_labelled_conflicted_row_is_judged_by_the_peers_its_caller_reads(
    ch: KeptCH, namespace: str, label: int, status: str
) -> None:
    """A peer still in conflict that lists the row back keeps it `conflicted` when the
    caller reads that peer, under the target or its shadow, and only then."""
    peer = _row(ORIGINAL_ID, "peer", namespace, status="conflicted", conflict_with=[DUPLICATE_ID])
    if namespace == SHADOW:
        peer["label_set_id"] = label
    row = _row(DUPLICATE_ID, "mine", SHADOW, status="conflicted", conflict_with=[ORIGINAL_ID])
    await ch.insert("loom.memory", [peer, row])
    found = await memory_repo.get_by_key(
        memory_repo.Identity(org=ORG, namespace=TARGET, **WHO),
        "mine",
        scope=restore.WHOLE_NAMESPACE,
        ch=ch,
    )
    assert found is not None
    assert await restore._standing(found, "conflicted", ch=ch) == status


# ---- the routing read and the search row ------------------------------------------------

KEY = "plan"
MEMORY_ID = "33333333-3333-3333-3333-333333333333"
_DELETED = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=1)
# The columns a restore of a deleted row writes anew; every other one comes back as stored.
_RESTORED = {"version", "updated_at", "tombstoned_at"}
# The columns a restore's search row writes anew over the deleted one.
_SEARCH_RESTORED = {"version", "created_at", "tombstoned_at"}


@pytest.fixture
def restoring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[KeptCH, list[tuple[str, Any]]]:
    """A restore's database, with the key's lease, its announcement and its graph reopen
    left out; the announced events are kept."""
    from server.memory.app import triple_projections, webhooks

    local = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        clickhouse_local.view("memory_versions_mv"),
        clickhouse_local.ddl_less_vector_codec("memory_embeddings"),
    )
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    monkeypatch.setattr(restore, "get_client", lambda: local)
    _loader(monkeypatch)

    @asynccontextmanager
    async def no_lease(*_key: str) -> AsyncIterator[None]:
        yield

    announced: list[tuple[str, Any]] = []

    async def announce(changes: list[tuple[str, Any]]) -> bool:
        announced.extend(changes)
        return True

    async def no_facts(*_: Any, **__: Any) -> None:
        return None

    async def unrecorded(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    monkeypatch.setattr(webhooks, "announce", announce)
    monkeypatch.setattr(triple_projections, "reconcile_row_facts", no_facts)
    monkeypatch.setattr("server.observability.audit.emit_strict", unrecorded)
    return local, announced


def _search_row(
    namespace: str, version: int, text: str = "deploys run on Thursdays", **over: Any
) -> dict[str, Any]:
    """The key's search row of `text` under `namespace`, as its write left it."""
    labelled = namespace == SHADOW
    columns: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        **WHO,
        "memory_key": KEY,
        "memory_type": "semantic",
        "content_excerpt": f'"{text}" (#{KEY})',
        "embedding_model": "fake-test",
        "embedding_dim": 3,
        "embedding": [0.1, 0.2, 0.3],
        "memory_key_embedding": [0.3, 0.2, 0.1],
        "memory_key_embedding_dim": 3,
        "content_sha256": sha256_value(text),
        "version": version,
        "last_reinforced_at": _WRITTEN,
        "label_set_id": READ_SET if labelled else 0,
    }
    return memory_repo.build_embedding_row(**{**columns, **over})


async def _stored(ch: KeptCH, table: str, namespace: str) -> list[dict[str, Any]]:
    return await ch.query_all(
        f"SELECT * FROM {table} FINAL WHERE namespace = {{ns:String}} AND memory_key = {{k:String}}",
        {"ns": namespace, "k": KEY},
    )


def _changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    assert set(before) == set(after)
    return {c for c in after if after[c] != before[c]}


async def _seed(ch: KeptCH, *, over_plain: bool, **shadow: Any) -> None:
    """The key stored in the shadow with `shadow`'s columns, and its search row there;
    with `over_plain`, over a plain version of the target that the labelled write
    superseded, with its search row tombstoned with it."""
    if over_plain:
        await ch.insert(
            "loom.memory",
            [
                _row(MEMORY_ID, KEY, TARGET, version=50, tombstoned_at=_DELETED),
            ],
        )
        await ch.insert("loom.memory_embeddings", [_search_row(TARGET, 50, tombstoned_at=_DELETED)])
    await ch.insert("loom.memory", [_row(MEMORY_ID, KEY, SHADOW, **shadow)])
    deleted = shadow.get("tombstoned_at")
    await ch.insert("loom.memory_embeddings", [_search_row(SHADOW, 100, tombstoned_at=deleted)])


def _restore_input() -> MemoryRestoreInput:
    return MemoryRestoreInput(org=ORG, namespace=TARGET, memory_key=KEY, **WHO)


@pytest.mark.parametrize("over_plain", [False, True], ids=["born_labelled", "over_plain"])
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_deleted_labelled_key_comes_back_under_its_shadow(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], over_plain: bool
) -> None:
    """Fails when the restore routes by the target's head alone: a key stored only in the
    shadow answers `restored=false`, and one whose plain version the labelled write
    superseded brings its search row back under the target, where every reader of the
    target finds the labelled text."""
    ch, announced = restoring
    await _seed(ch, over_plain=over_plain, version=100, tombstoned_at=_DELETED)
    (deleted,) = await _stored(ch, "loom.memory", SHADOW)
    (deleted_search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)
    plain_before = await _stored(ch, "loom.memory", TARGET)
    plain_search_before = await _stored(ch, "loom.memory_embeddings", TARGET)

    out = await restore.handle_memory_restore(_restore_input())

    assert (out.restored, out.from_status, out.memory_id) == (True, "tombstoned", MEMORY_ID)
    (head,) = await _stored(ch, "loom.memory", SHADOW)
    assert _changed(deleted, head) == _RESTORED
    assert head["tombstoned_at"] is None and int(head["version"]) == out.version
    (search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)
    assert _changed(deleted_search, search) == _SEARCH_RESTORED
    assert search["tombstoned_at"] is None and int(search["version"]) == out.version
    # The target's rows are as they were.
    assert await _stored(ch, "loom.memory", TARGET) == plain_before
    assert await _stored(ch, "loom.memory_embeddings", TARGET) == plain_search_before
    [(event, row)] = announced
    assert event == "memory.restored" and row["namespace"] == SHADOW


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_deleted_labelled_key_its_caller_does_not_read_answers_as_missing(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
) -> None:
    """A labelled key of a set the caller's scope does not read answers as a key with no
    version, and nothing is written."""
    ch, announced = restoring
    await _seed(ch, over_plain=False, version=100, tombstoned_at=_DELETED, label_set_id=OTHER_SET)
    before = await _stored(ch, "loom.memory", SHADOW)

    out = await restore.handle_memory_restore(_restore_input())

    assert out == MemoryRestoreOutput(restored=False)
    assert await _stored(ch, "loom.memory", SHADOW) == before
    assert await _stored(ch, "loom.memory", TARGET) == []
    assert announced == []


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_the_undo_of_a_labelled_supersession_serves_its_shadow_search_row_again(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
) -> None:
    """Fails when the Undo routes by the target's head alone (`restored=false`), or
    serves the target's search rows again in place of the shadow's."""
    ch, _ = restoring
    retired = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await ch.insert(
        "loom.memory",
        [
            _row(
                MEMORY_ID,
                KEY,
                SHADOW,
                version=100,
                status="superseded",
                superseded_by=ORIGINAL_ID,
                invalid_at=retired,
            )
        ],
    )
    await ch.insert(
        "loom.memory_embeddings",
        [_search_row(SHADOW, 100, status="superseded", invalid_at=retired)],
    )
    (superseded,) = await _stored(ch, "loom.memory", SHADOW)
    (superseded_search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)

    out = await restore.handle_memory_restore(_restore_input())

    assert (out.restored, out.from_status, out.memory_id) == (True, "superseded", MEMORY_ID)
    (head,) = await _stored(ch, "loom.memory", SHADOW)
    assert _changed(superseded, head) == {
        "version",
        "updated_at",
        "status",
        "superseded_by",
        "invalid_at",
    }
    assert (head["status"], head["superseded_by"], head["invalid_at"]) == ("active", "", None)
    (search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)
    assert _changed(superseded_search, search) == {"version", "status", "invalid_at"}
    assert (search["status"], search["invalid_at"]) == ("active", None)
    assert await _stored(ch, "loom.memory", TARGET) == []
    assert await _stored(ch, "loom.memory_embeddings", TARGET) == []


@pytest.mark.parametrize("how", ["deleted", "superseded"])
@pytest.mark.parametrize(
    ("memory_type", "tags"),
    [("decision", ["decision"]), ("requirement", []), ("semantic", ["decision"])],
    ids=["decision", "requirement", "tagged"],
)
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_kind_row_stored_in_the_shadow_is_not_restored(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], how: str, memory_type: str, tags: list[str]
) -> None:
    """A decision's or another kind's row stored in the shadow, which a previous build or
    memory.move stored there, deleted or retired: its restore is refused 422
    `label_too_wide`, cause `record`, naming no namespace, and nothing is written. Its
    typed record is stored in the target, and no write stores such a row in the shadow
    now. Fails when the restore brings the row back in the shadow."""
    from server.core.errors import LabelTooWideError

    ch, announced = restoring
    gone: dict[str, Any] = (
        {"tombstoned_at": _DELETED}
        if how == "deleted"
        else {"status": "superseded", "superseded_by": ORIGINAL_ID, "invalid_at": _DELETED}
    )
    shadow = _row(MEMORY_ID, KEY, SHADOW, memory_type=memory_type, tags=tags, **gone)
    await ch.insert("loom.memory", [shadow])
    before = await _stored(ch, "loom.memory", SHADOW)

    with pytest.raises(LabelTooWideError) as refused:
        await restore.handle_memory_restore(_restore_input())

    extra = refused.value.extra
    assert (extra["cause"], extra["limit"], extra["namespaces"]) == ("record", 0, [])
    assert await _stored(ch, "loom.memory", SHADOW) == before
    assert await _stored(ch, "loom.memory", TARGET) == []
    assert announced == []


LABELLED_ID = "44444444-4444-4444-4444-444444444444"
# The columns the tombstone of a superseded version writes anew.
_SUPERSEDED = {"version", "updated_at", "tombstoned_at", "source_trace"}


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_restore_supersedes_the_keys_live_version_under_the_other_name(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller deleted the key's plain version in the target; a write it is not served
    then stored a labelled version in the shadow, which superseded nothing live. Fails
    when the restore leaves that version live: the key then holds a current version under
    each name. It is tombstoned as a keyed write supersedes it, with its search row,
    and nothing announces it."""
    ch, announced = restoring
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)
    friday = "deploys run on Fridays"
    await ch.insert(
        "loom.memory", [_row(MEMORY_ID, KEY, TARGET, version=100, tombstoned_at=_DELETED)]
    )
    await ch.insert("loom.memory_embeddings", [_search_row(TARGET, 100, tombstoned_at=_DELETED)])
    labelled = _row(
        LABELLED_ID,
        KEY,
        SHADOW,
        version=200,
        value=f'"{friday}"',
        content_sha256=sha256_value(friday),
        label_set_id=OTHER_SET,
    )
    await ch.insert("loom.memory", [labelled])
    await ch.insert(
        "loom.memory_embeddings", [_search_row(SHADOW, 200, friday, label_set_id=OTHER_SET)]
    )
    (deleted,) = await _stored(ch, "loom.memory", TARGET)
    (deleted_search,) = await _stored(ch, "loom.memory_embeddings", TARGET)
    (live,) = await _stored(ch, "loom.memory", SHADOW)
    (live_search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)

    out = await restore.handle_memory_restore(_restore_input())

    assert (out.restored, out.from_status, out.memory_id) == (True, "tombstoned", MEMORY_ID)
    (head,) = await _stored(ch, "loom.memory", TARGET)
    assert _changed(deleted, head) == _RESTORED
    (search,) = await _stored(ch, "loom.memory_embeddings", TARGET)
    assert _changed(deleted_search, search) == _SEARCH_RESTORED
    (superseded,) = await _stored(ch, "loom.memory", SHADOW)
    assert _changed(live, superseded) == _SUPERSEDED
    assert superseded["source_trace"] == "superseded:label"
    assert superseded["tombstoned_at"] is not None
    assert int(superseded["version"]) > int(live["version"])
    (superseded_search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)
    assert _changed(live_search, superseded_search) == {"version", "tombstoned_at"}
    assert superseded_search["tombstoned_at"] is not None
    [(event, row)] = announced
    assert (event, row["namespace"]) == ("memory.restored", TARGET)


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_an_undelete_in_the_shadow_whose_search_row_was_left_deleted_is_finished(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
) -> None:
    """The key's labelled version was deleted and restored in the shadow, and the restore's
    answer and its search row were lost. Fails when the retry reads the key's history
    under the target, which holds none: it answers `restored=false` and the search row
    stays deleted."""
    ch, announced = restoring
    for version, deleted in ((100, None), (150, _DELETED), (200, None)):
        await ch.insert(
            "loom.memory", [_row(MEMORY_ID, KEY, SHADOW, version=version, tombstoned_at=deleted)]
        )
    await ch.insert("loom.memory_embeddings", [_search_row(SHADOW, 150, tombstoned_at=_DELETED)])
    (deleted_search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)
    (head,) = await _stored(ch, "loom.memory", SHADOW)

    out = await restore.handle_memory_restore(_restore_input())

    assert out == MemoryRestoreOutput(
        restored=True, memory_id=MEMORY_ID, version=200, from_status="tombstoned"
    )
    assert await _stored(ch, "loom.memory", SHADOW) == [head]
    (search,) = await _stored(ch, "loom.memory_embeddings", SHADOW)
    assert _changed(deleted_search, search) == _SEARCH_RESTORED
    assert search["tombstoned_at"] is None and int(search["version"]) == 200
    assert await _stored(ch, "loom.memory", TARGET) == []
    assert await _stored(ch, "loom.memory_embeddings", TARGET) == []
    assert announced == []


# ---- what the supersede of the other name leaves --------------------------------------

FRIDAY = "deploys run on Fridays"
REMOVED = "gone#0"


def _labelled(version: int, label: int = OTHER_SET, **over: Any) -> dict[str, Any]:
    """The key's version `version` of `FRIDAY` in the shadow, of the label set `label`."""
    return _row(
        LABELLED_ID,
        KEY,
        SHADOW,
        version=version,
        value=f'"{FRIDAY}"',
        content_sha256=sha256_value(FRIDAY),
        label_set_id=label,
        **over,
    )


async def _restore_over(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    other: dict[str, Any],
    *,
    deleted_status: str = "active",
) -> tuple[MemoryRestoreOutput, dict[str, Any], list[dict[str, Any]]]:
    """Restore the key's plain version deleted in the target at `deleted_status`, with
    `other` stored under the shadow, once the restored row is checked against the deleted
    one in full: the answer, the shadow's row before the restore, and the shadow's rows
    after it."""
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)
    await ch.insert(
        "loom.memory",
        [
            _row(
                MEMORY_ID,
                KEY,
                TARGET,
                version=100,
                status=deleted_status,
                tombstoned_at=_DELETED,
            )
        ],
    )
    await ch.insert("loom.memory", [other])
    (deleted,) = await _stored(ch, "loom.memory", TARGET)
    (before,) = await _stored(ch, "loom.memory", SHADOW)
    out = await restore.handle_memory_restore(_restore_input())
    assert (out.restored, out.from_status, out.memory_id) == (True, "tombstoned", MEMORY_ID)
    (head,) = await _stored(ch, "loom.memory", TARGET)
    assert _changed(deleted, head) == _RESTORED
    assert head["tombstoned_at"] is None and int(head["version"]) == out.version
    return out, before, await _stored(ch, "loom.memory", SHADOW)


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_version_under_the_other_name_newer_than_the_restore_stays_live(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain `memory.set`, which takes no key lock, stores a labelled version in the
    shadow after the restore's row is in and before the restore reads the key's heads.
    Fails when the restore tombstones it: the older restored value then wins over a write
    whose caller was told it succeeded."""
    ch, _ = restoring
    newer: dict[str, Any] = {}
    read = memory_repo.live_heads_of_key

    async def lands_first(*args: Any, **kw: Any) -> list[memory_repo.MemoryRow]:
        if not newer:
            newer.update(_labelled(next_version()))
            await ch.insert("loom.memory", [newer])
        return await read(*args, **kw)

    monkeypatch.setattr(memory_repo, "live_heads_of_key", lands_first)
    out, _, shadow = await _restore_over(ch, monkeypatch, _labelled(200))

    assert int(newer["version"]) > out.version
    # Only the newest row of the shadow is left after the merge: the later write, live.
    (live,) = shadow
    assert int(live["version"]) == int(newer["version"])
    assert live["tombstoned_at"] is None and live["source_trace"] == ""


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_kept_version_under_the_other_name_stays_live(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow holds a person's kept version of the key, which sits beside the shared
    one. Fails when the restore of the shared version tombstones it."""
    ch, _ = restoring
    kept = _labelled(200, input_namespaces=[label_scope.kept_entry("dana")])
    _, before, shadow = await _restore_over(ch, monkeypatch, kept)
    assert shadow == [before]


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_restored_kept_version_supersedes_nothing(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller's own kept version of the key was deleted in the shadow; the shared
    version in the target carries a removal the caller does not hold. Fails when the
    restore of the kept version tombstones the shared one, which every other reader reads."""
    ch, _ = restoring
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets == (TARGET,):
            return LabelScope(
                targets=targets, shadows={SHADOW: (READ_SET,)}, unheld={TARGET: (REMOVED,)}
            )
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    kept = _labelled(
        100,
        READ_SET,
        input_namespaces=[label_scope.kept_entry("dana")],
        tombstoned_at=_DELETED,
    )
    shared = _row(MEMORY_ID, KEY, TARGET, version=200, reach_removed=[REMOVED])
    await ch.insert("loom.memory", [kept, shared])
    (deleted,) = await _stored(ch, "loom.memory", SHADOW)
    target_before = await _stored(ch, "loom.memory", TARGET)

    out = await restore.handle_memory_restore(_restore_input())

    assert (out.restored, out.from_status, out.memory_id) == (True, "tombstoned", LABELLED_ID)
    (head,) = await _stored(ch, "loom.memory", SHADOW)
    assert _changed(deleted, head) == _RESTORED
    assert await _stored(ch, "loom.memory", TARGET) == target_before


@pytest.mark.parametrize("rule", [True, False], ids=["agents_call", "rule_off"])
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_version_only_a_person_may_change_stays_from_a_call_the_rule_judges(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch, rule: bool
) -> None:
    """A person pinned the key's version in the shadow. Fails when a call the namespace's
    protection rule judges, an agent's, tombstones it, which only a person may do; with
    the rule off it is superseded as any version is."""
    from server.memory.domain import protection
    from server.memory.store import protection_gate

    async def judged(org: str, namespace: str, **_: Any) -> Any:
        return frozenset({(org, TARGET)}) if rule else protection.NONE

    monkeypatch.setattr(protection_gate, "of", judged)
    ch, _ = restoring
    pinned = _labelled(200, pinned=True, pinned_by="human:dana")

    _, before, (after,) = await _restore_over(ch, monkeypatch, pinned)

    if rule:
        assert after == before
    else:
        assert _changed(before, after) == _SUPERSEDED
        assert after["source_trace"] == "superseded:label"


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_failed_read_of_the_keys_heads_leaves_the_restored_row(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the restore answers an error once its row is in, or takes the row back:
    the restored row stands, and the version under the other name is left to reads,
    which resolve the pair by the served version."""
    ch, announced = restoring

    async def fails(*_: Any, **__: Any) -> list[memory_repo.MemoryRow]:
        raise BackendUnavailableError("the head read failed", operation="memory.restore")

    monkeypatch.setattr(memory_repo, "live_heads_of_key", fails)

    _, before, shadow = await _restore_over(ch, monkeypatch, _labelled(200))

    assert shadow == [before]
    [(event, row)] = announced
    assert (event, row["namespace"]) == ("memory.restored", TARGET)


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_restore_of_a_live_key_leaves_both_names_versions(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `namespace.rollback` reinstated a plain version of the key in the target and a
    newer labelled one in the shadow, which the caller reads. Fails when its
    `memory.restore`, which stores no row and answers `restored=false`, tombstones the
    plain version: every reader without the label then loses the key."""
    ch, announced = restoring
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)

    async def no_undo(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(restore, "_an_undos_restore", no_undo)
    await ch.insert("loom.memory", [_row(MEMORY_ID, KEY, TARGET, version=100)])
    await ch.insert("loom.memory", [_labelled(200, READ_SET)])
    plain = await _stored(ch, "loom.memory", TARGET)
    labelled = await _stored(ch, "loom.memory", SHADOW)

    out = await restore.handle_memory_restore(_restore_input())

    assert out == MemoryRestoreOutput(restored=False, memory_id=LABELLED_ID, version=200)
    assert await _stored(ch, "loom.memory", TARGET) == plain
    assert await _stored(ch, "loom.memory", SHADOW) == labelled
    assert announced == []


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_retired_version_restored_retired_leaves_the_other_names_version_live(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retired version of the target was swept by id (`tombstoned`); a reader of the
    label then stored version 200 in the shadow. A caller whose labels hide it restores the
    key, which comes back `superseded`, serving nothing. Fails when that restore tombstones
    version 200: the key is then left with no current version."""
    ch, _ = restoring
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)
    retired = _DELETED - timedelta(hours=1)
    await ch.insert(
        "loom.memory",
        [
            _row(
                MEMORY_ID,
                KEY,
                TARGET,
                version=100,
                status="superseded",
                superseded_by=ORIGINAL_ID,
                invalid_at=retired,
            )
        ],
    )
    await ch.insert(
        "loom.memory",
        [
            _row(
                MEMORY_ID,
                KEY,
                TARGET,
                version=150,
                status="tombstoned",
                superseded_by=ORIGINAL_ID,
                invalid_at=retired,
                tombstoned_at=_DELETED,
            )
        ],
    )
    (swept,) = await _stored(ch, "loom.memory", TARGET)
    await ch.insert("loom.memory", [_labelled(200)])
    (live,) = await _stored(ch, "loom.memory", SHADOW)

    out = await restore.handle_memory_restore(_restore_input())

    assert (out.restored, out.from_status, out.memory_id) == (True, "tombstoned", MEMORY_ID)
    (head,) = await _stored(ch, "loom.memory", TARGET)
    assert _changed(swept, head) == _RESTORED | {"status"}
    assert (head["status"], head["tombstoned_at"]) == ("superseded", None)
    assert await _stored(ch, "loom.memory", SHADOW) == [live]


@pytest.mark.parametrize(
    ("status", "superseded"), [("proposed", False), ("active", True)], ids=["proposal", "fact"]
)
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_restored_proposal_leaves_an_accepted_fact_under_the_other_name(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    superseded: bool,
) -> None:
    """The deleted version of the target is a proposal, or an accepted fact; the shadow
    holds an accepted fact of the key. Fails when the restored proposal tombstones that
    fact, which a proposal's write never retires, or when a restored fact leaves it live
    beside the restored one."""
    ch, _ = restoring
    _, before, (after,) = await _restore_over(
        ch, monkeypatch, _labelled(200), deleted_status=status
    )
    if superseded:
        assert _changed(before, after) == _SUPERSEDED
        assert after["source_trace"] == "superseded:label"
    else:
        assert after == before


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_retried_undo_that_landed_supersedes_the_other_name(
    restoring: tuple[KeptCH, list[tuple[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Undo of the target version's retirement landed at 200 and its answer was lost
    before it read the shadow, which holds version 180. Fails when the retry finishes the
    Undo and leaves version 180 live beside it."""
    ch, _ = restoring
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)

    async def its_undo(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(restore, "_an_undos_restore", its_undo)
    retired = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await ch.insert(
        "loom.memory",
        [
            _row(
                MEMORY_ID,
                KEY,
                TARGET,
                version=100,
                status="superseded",
                superseded_by=ORIGINAL_ID,
                invalid_at=retired,
            )
        ],
    )
    await ch.insert("loom.memory", [_row(MEMORY_ID, KEY, TARGET, version=200)])
    await ch.insert("loom.memory_embeddings", [_search_row(TARGET, 200)])
    await ch.insert("loom.memory", [_labelled(180)])
    target_before = await _stored(ch, "loom.memory", TARGET)
    (live,) = await _stored(ch, "loom.memory", SHADOW)

    out = await restore.handle_memory_restore(_restore_input())

    assert out == MemoryRestoreOutput(
        restored=True, memory_id=MEMORY_ID, version=200, from_status="superseded"
    )
    assert await _stored(ch, "loom.memory", TARGET) == target_before
    (superseded,) = await _stored(ch, "loom.memory", SHADOW)
    assert _changed(live, superseded) == _SUPERSEDED
    assert superseded["source_trace"] == "superseded:label"


# ---- two worlds: a version under the other name the caller is not served ---------------


def _noted(monkeypatch: pytest.MonkeyPatch, ch: KeptCH, running: Any) -> None:
    """Every statement of the restore's database and of the process's client noted on the
    running world, with whether the request counted it; so is a read of the namespace's
    protection rule, which judges every call and which only a version a person stands
    behind takes."""
    from server.core import ch as core_ch
    from server.memory.store import protection_gate

    def noting(client: Any, name: str) -> None:
        method = getattr(client, name)

        async def noted(first: Any, *a: Any, **kw: Any) -> Any:
            what = first if name == "insert" else " ".join(str(first).split())[:50]
            running.note(f"{name} {what}")
            return await method(first, *a, **kw)

        monkeypatch.setattr(client, name, noted)

    for name in ("insert", "query_all", "execute"):
        noting(ch, name)
    for name in ("insert", "query_all", "query_one", "execute"):
        noting(core_ch.get_client(), name)

    async def rule(org: str, namespace: str, **_: Any) -> Any:
        running.note("protection rule")
        return frozenset({(org, TARGET)})

    monkeypatch.setattr(protection_gate, "of", rule)


def _deleted_plain(memory_id: str, key: str, **over: Any) -> dict[str, Any]:
    """The plain version of `key` in the target, deleted, or as `over` leaves it."""
    return _row(memory_id, key, TARGET, version=100, **{"tombstoned_at": _DELETED, **over})


def _restore_of(key: str, **over: Any) -> Any:
    """`memory.restore` of `key`, answering what does not name the key's own row."""

    async def call() -> Any:
        out = await restore.handle_memory_restore(
            MemoryRestoreInput(org=ORG, namespace=TARGET, memory_key=key, **WHO, **over)
        )
        return out.model_dump(exclude={"memory_id", "version"})

    return call


def _in_requests(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> Any:
    """The running world restores note their statements on, in an org that may hold a
    labelled row (which holds every such request's store figures back), with the settle of
    a restored row's facts left out: it reads the graph, which this database lacks."""
    from tests.unit.test_hidden_removals_private import _org_labelled, _Running

    caplog.set_level(logging.WARNING)
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)
    _org_labelled(monkeypatch, True)

    async def settled(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr("server.memory.app.triple_projections.settle_single_valued", settled)
    running = _Running()
    _noted(monkeypatch, ch, running)
    return running


_HIDDEN_KEY, _ALONE_KEY, _WARM_KEY = KEY, "alone", "warm"
_IDS = {
    _HIDDEN_KEY: MEMORY_ID,
    _ALONE_KEY: "55555555-5555-5555-5555-555555555555",
    _WARM_KEY: "66666666-6666-6666-6666-666666666666",
}
_RETIRED = {"status": "superseded", "superseded_by": ORIGINAL_ID, "tombstoned_at": None}


async def _two_worlds(
    ch: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    other: dict[str, Any],
    *,
    how: str,
) -> tuple[Any, Any]:
    """The restore of a key whose plain version in the target was deleted (`how` is
    `undelete`) or retired (`undo`, the Undo of that retirement), beside `other`, a live
    version of the key under the shadow, and the same restore of a key with no version
    there, each in an HTTP request of its own after a first restore that fills the
    process's caches; their worlds."""
    from tests.unit.test_hidden_removals_private import _call

    over = _RETIRED if how == "undo" else {}
    sent = {"if_superseded_by": ORIGINAL_ID} if how == "undo" else {}
    await ch.insert("loom.memory", [_deleted_plain(_IDS[k], k, **over) for k in _IDS])
    await ch.insert("loom.memory", [other])
    running = _in_requests(ch, monkeypatch, caplog)
    await _call(running, _restore_of(_WARM_KEY, **sent), caplog)
    over_hidden = await _call(running, _restore_of(_HIDDEN_KEY, **sent), caplog)
    alone = await _call(running, _restore_of(_ALONE_KEY, **sent), caplog)
    assert over_hidden.answer == alone.answer and over_hidden.answer["restored"] is True
    return over_hidden, alone


@pytest.mark.parametrize("how", ["undelete", "undo"])
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_restore_over_a_hidden_version_under_the_other_name_counts_as_one_over_none(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    """Fails when a restore that supersedes a version of its key under the other name, one
    the caller is not served, sends that version's tombstone or what retires with it as
    statements the request counts (its `Server-Timing`, ledger row and trace would show
    work the same restore of a key with no such version does not do), leaves it for after
    its answer, or answers, notes or logs under its request id otherwise than that
    restore. The version is tombstoned before the answer, as a keyed write supersedes it."""
    from tests.unit.test_hidden_removals_private import _same_request

    ch, _ = restoring
    over_hidden, alone = await _two_worlds(ch, monkeypatch, caplog, _labelled(200), how=how)
    _same_request(over_hidden, alone)
    assert ("insert loom.memory", False) in over_hidden.sent
    (superseded,) = await _stored(ch, "loom.memory", SHADOW)
    assert superseded["tombstoned_at"] is not None
    assert superseded["source_trace"] == "superseded:label"


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_hidden_version_a_person_stands_behind_is_judged_apart_and_stays(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A person pinned the key's version under the shadow, which the caller is not served,
    and the namespace's protection rule judges the agent's restore. Fails when the read of
    that rule, which a key with no such version never sends, counts for the request, or
    when the version is tombstoned: only a person may change it, so it stays, as one the
    caller is served would."""
    from tests.unit.test_hidden_removals_private import _same_request

    ch, _ = restoring
    pinned = _labelled(200, pinned=True, pinned_by="human:dana")
    over_hidden, alone = await _two_worlds(ch, monkeypatch, caplog, pinned, how="undelete")
    _same_request(over_hidden, alone)
    assert ("protection rule", False) in over_hidden.sent
    assert ("protection rule", True) not in over_hidden.sent
    (left,) = await _stored(ch, "loom.memory", SHADOW)
    assert left["tombstoned_at"] is None and int(left["version"]) == 200


@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_failed_tombstone_of_a_hidden_version_is_logged_from_no_request(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a restore whose tombstone of a hidden version under the other name fails
    answers, counts, notes or logs under its request id otherwise than the restore of a
    key with no such version, or when the failure is not logged for the operator: the
    warning carries no request id, and the version stays for the key's next write."""
    from server.memory.app import handlers
    from tests.unit.test_hidden_removals_private import _same_request

    async def refused(rows: Any, **_: Any) -> list[Any]:
        raise RuntimeError("the store refused the tombstone")

    monkeypatch.setattr(handlers, "tombstone_unannounced", refused)
    ch, _ = restoring
    over_hidden, alone = await _two_worlds(ch, monkeypatch, caplog, _labelled(200), how="undelete")
    _same_request(over_hidden, alone)
    # The process's own lines (a graph mark this database cannot record) go apart in both.
    restores = [
        [m for m in w.apart if m.startswith("memory.restore")] for w in (over_hidden, alone)
    ]
    assert restores == [
        ["memory.restore: 1 row(s) the request is not served stay: RuntimeError"],
        [],
    ]
    (left,) = await _stored(ch, "loom.memory", SHADOW)
    assert left["tombstoned_at"] is None


# The caller's actor, whose own shadow version of a label set that carries items the
# per-item mode `own` serves it.
_ME = "agent:a"


def _own_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope of the target reads the shadow's `READ_SET`, which carries items,
    and the caller is `_ME`: under the per-item mode `own`, a version of that set is served
    only when `_ME` wrote it."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets == (TARGET,):
            return LabelScope(
                targets=targets,
                shadows={SHADOW: (READ_SET,)},
                per_item={SHADOW: frozenset({READ_SET})},
                own_actor=_ME,
            )
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.mark.parametrize("mode", ["admitted", "own"])
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_a_served_version_under_the_other_name_is_superseded_on_the_request(
    restoring: tuple[KeptCH, list[tuple[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """The Undo of the target version's retirement landed at 200 and its answer was lost;
    the shadow holds version 180, which the caller reads: one of a plain label set, or
    under the per-item mode `own` the caller's own version of a set that carries items,
    which the key's read serves it as its writer. Fails when the retry tombstones that
    version as private work, as when the split judges it on no table, where `own` reads as
    `none`: the caller is served it, so its removal is the request's and counts."""
    from server.core.per_item_scope import Rows
    from tests.unit.test_hidden_removals_private import _call

    async def its_undo(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(restore, "_an_undos_restore", its_undo)
    ch, _ = restoring
    await ch.insert("loom.memory", [_row(MEMORY_ID, KEY, TARGET, version=200)])
    await ch.insert("loom.memory", [_labelled(180, READ_SET, actor=_ME)])
    running = _in_requests(ch, monkeypatch, caplog)
    if mode == "own":
        _own_items(monkeypatch)
    undo = _restore_of(KEY, if_superseded_by=ORIGINAL_ID)

    async def call() -> Any:
        with label_scope.per_item_ceiling(Rows(mode)):
            return await undo()

    world = await _call(running, call, caplog)

    assert (world.answer["restored"], world.answer["from_status"]) == (True, "superseded")
    assert ("insert loom.memory", True) in world.sent
    assert ("insert loom.memory", False) not in world.sent
    (superseded,) = await _stored(ch, "loom.memory", SHADOW)
    assert superseded["tombstoned_at"] is not None
    assert superseded["source_trace"] == "superseded:label"
