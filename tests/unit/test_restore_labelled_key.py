"""`memory.restore` of a key whose versions are stored in its target's derived shadow, on
clickhouse-local against the production tables. The routing read finds the key under
either name, as the request's label scope serves it, so a deleted labelled key comes back,
and its search row comes back under the name the row is stored under. The status a
restored duplicate or conflicted row takes is judged on the rows the request reads under
the target and its shadow, never on one its label hides. Skips without the `clickhouse`
binary."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryRestoreInput, MemoryRestoreOutput
from server.memory.app import restore
from server.memory.store import key_write_lock
from server.memory.store.rows import build_first_version_row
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


def _search_row(namespace: str, version: int, **over: Any) -> dict[str, Any]:
    """The key's search row under `namespace`, as its write left it."""
    labelled = namespace == SHADOW
    return memory_repo.build_embedding_row(
        org=ORG,
        namespace=namespace,
        **WHO,
        memory_key=KEY,
        memory_type="semantic",
        content_excerpt=f'"deploys run on Thursdays" (#{KEY})',
        embedding_model="fake-test",
        embedding_dim=3,
        embedding=[0.1, 0.2, 0.3],
        memory_key_embedding=[0.3, 0.2, 0.1],
        memory_key_embedding_dim=3,
        content_sha256=sha256_value("deploys run on Thursdays"),
        version=version,
        last_reinforced_at=_WRITTEN,
        label_set_id=READ_SET if labelled else 0,
        **over,
    )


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
