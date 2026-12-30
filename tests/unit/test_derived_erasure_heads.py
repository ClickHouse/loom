"""A person erasure ends a derived memory row by the head under the name the row is stored
in, the namespace or its derived shadow, whatever the request that started the saga may
read (`derived_erasure._head`). The request's label scope of the namespace also reads the
shadow rows the requester reads, and picks a served one at the same identity, a newer one
first, over the namespace's own head: `speaker.derived` would find its judged head moved and
leave the row, and `speaker.added` would end a person's kept version, which carries the
shared row's memory_id, in place of the shared row it was asked to erase. That scope also
leaves out a row of the namespace carrying a removal entry the requester does not hold,
which the erasure still erases. A recovery pass has no caller and reads every row either
way. The rows live in loom.memory on clickhouse-local; the Postgres authority's head read
is answered by a fake."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import server.memory.app.handlers as hm
from server.auth.context import current_auth, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, naming, pg
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.memory import store as memory_repo
from server.memory.app import derived_erasure, webhooks
from server.memory.domain.lineage import MemoryKey
from server.memory.store import key_write_lock
from server.memory.store.refusals import check_clickhouse as check_consent
from server.memory.store.rows import build_first_version_row
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.usefixtures("no_blacklisted_values"),
]

ORG, NS, KEY = "o", "n", "plan"
SHADOW = naming.shadow_of(NS)
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
AT_NS: MemoryKey = (NS, "a", "-", "-", KEY)
AT_SHADOW: MemoryKey = (SHADOW, "a", "-", "-", KEY)
SHARED_ID = "00000000-0000-0000-0000-00000000000a"
OTHER_ID = "00000000-0000-0000-0000-00000000000b"
# The label sets of the shadow: the requester reads SEEN and not UNSEEN.
SEEN, UNSEEN = 11, 22
_ENTRIES = {SEEN: ["r1#0"], UNSEEN: ["r2#0"]}
# A removal entry the requester does not hold: a row of the namespace carrying it is
# hidden from the requester's reads.
_LAPSED = "r9#0"
REQUESTER = AuthInfo(
    subject="user:u1", org=ORG, namespaces=("*",), roles=(), is_service_account=False
)
# The version the erasure judged, and one written below and one above it.
_JUDGED = 1_900_000_000_000_000_000
_OLDER = _JUDGED - 5_000_000_000
_NEWER = _JUDGED + 5_000_000_000
_WRITTEN = datetime(2026, 1, 1)
_TRACE = "person erasure e1"


def _world(monkeypatch: pytest.MonkeyPatch, path: Path) -> KeptCH:
    """loom.memory and its history on clickhouse-local, behind every client the erasure
    reads and writes through."""
    from server.core import ch as ch_mod

    path.mkdir()
    ch = KeptCH(path, ddl("memory"), ddl("memory_versions"), view("memory_versions_mv"))
    monkeypatch.setattr(hm, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    for name in ("query_all", "query_one", "insert"):
        monkeypatch.setattr(ch_mod.get_client(), name, getattr(ch, name))
    return ch


class _Ended:
    """The rows whose derivatives the erasure retired and whose tombstone it announced."""

    def __init__(self) -> None:
        self.retired: list[tuple[str, int]] = []
        self.announced: list[str] = []


@pytest.fixture(autouse=True)
def ended(monkeypatch: pytest.MonkeyPatch) -> _Ended:
    monkeypatch.setattr("server.memory.store.refusals.check_clickhouse", check_consent)

    @asynccontextmanager
    async def no_lease(*_key: str) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    out = _Ended()

    async def retire(head: Any, *, version: int, op: str, **_kw: Any) -> tuple[int, int]:
        out.retired.append((head.namespace, head.version))
        return 0, 0

    async def announce(events: list[tuple[str, Any]]) -> None:
        out.announced += [event for event, _payload in events]

    monkeypatch.setattr(hm, "_retire_derived", retire)
    monkeypatch.setattr(webhooks, "announce", announce)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        # The requester's scope of a target reads the SEEN set of its shadow and hides the
        # target's rows that carry _LAPSED; a shadow named as a target is one with no
        # shadow of its own, and a pass with no caller reads the plain filter, as the
        # server's loader builds them.
        if current_auth() is None:
            return LabelScope(targets=targets)
        named = [t for t in targets or () if not naming.is_shadow(t)]
        return LabelScope(
            targets=targets,
            shadows={naming.shadow_of(t): (SEEN,) for t in named},
            unheld={t: (_LAPSED,) for t in named},
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    return out


def _row(
    namespace: str,
    version: int,
    value: str,
    *,
    label: int = 0,
    memory_id: str = SHARED_ID,
    removed: tuple[str, ...] = (),
    tombstoned: bool = False,
) -> dict[str, Any]:
    """A version of the key under `namespace`, with label set `label` (0 under the
    namespace itself), carrying the removal entries `removed`; a tombstone with
    `tombstoned`."""
    return build_first_version_row(
        {
            "org": ORG,
            "namespace": namespace,
            **WHO,
            "memory_id": memory_id,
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
    """`call` in a saga run a request with `caller` started (None: a recovery pass), in a
    task of its own so the request's auth stays out of the test's context."""

    async def bound() -> Any:
        set_current_auth(caller)
        return await call()

    return await asyncio.create_task(bound())


async def _head(ch: KeptCH, namespace: str) -> Any:
    """The key's head under `namespace`, whatever its label."""
    return await memory_repo.get_by_key_for_write(
        memory_repo.Identity(org=ORG, namespace=namespace, **WHO),
        KEY,
        strong=True,
        include_tombstoned=True,
        ch=ch,
    )


_RUNS = pytest.mark.parametrize("caller", [REQUESTER, None], ids=["request", "recovery"])


@_RUNS
async def test_an_erase_of_a_namespace_row_ends_its_head_and_not_a_newer_shadow_row(
    caller: AuthInfo | None, ended: _Ended, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the head an erase of a row of the namespace ends is read under the
    request's label scope of the namespace: it reads the newer shadow row at the same
    identity the requester reads, takes it for a write above the judged head, and leaves
    the row the erasure judged live."""
    ch = _world(monkeypatch, tmp_path / "run")
    await ch.insert(
        "loom.memory",
        [_row(NS, _JUDGED, "Tuesdays"), _row(SHADOW, _NEWER, "Thursdays", label=SEEN)],
    )
    end = await _as(caller, lambda: derived_erasure.tombstone(ORG, AT_NS, at=_JUDGED, trace=_TRACE))
    assert isinstance(end, int) and end > _JUDGED
    own = await _head(ch, NS)
    assert (own.version, own.memory_id, own.source_trace) == (end, SHARED_ID, _TRACE)
    assert own.tombstoned_at is not None and own.value == "Tuesdays"
    other = await _head(ch, SHADOW)
    assert (other.version, other.tombstoned_at, other.label_set_id) == (_NEWER, None, SEEN)
    assert ended.retired == [(NS, _JUDGED)]
    assert ended.announced == ["memory.tombstoned"]


@_RUNS
async def test_a_namespace_row_its_writer_deleted_is_judged_on_its_own_tombstone(
    caller: AuthInfo | None, ended: _Ended, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the read serves a live shadow row before the namespace's own tombstone:
    the erase of a row its writer deleted would find its judged head moved and leave its
    versions unredacted. The tombstone is the version that ends it, and nothing is
    written."""
    ch = _world(monkeypatch, tmp_path / "run")
    await ch.insert(
        "loom.memory",
        [
            _row(NS, _JUDGED, "Tuesdays", tombstoned=True),
            _row(SHADOW, _OLDER, "Thursdays", label=SEEN),
        ],
    )
    end = await _as(caller, lambda: derived_erasure.tombstone(ORG, AT_NS, at=_JUDGED, trace=_TRACE))
    assert end == _JUDGED
    own = await _head(ch, NS)
    assert own.version == _JUDGED and own.tombstoned_at is not None
    other = await _head(ch, SHADOW)
    assert (other.version, other.tombstoned_at) == (_OLDER, None)
    assert ended.retired == [] and ended.announced == []


@_RUNS
async def test_an_added_memory_ends_the_shared_row_and_not_the_kept_version_beside_it(
    caller: AuthInfo | None, ended: _Ended, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the head an added memory is ended by its id is read under the request's
    label scope of the namespace: the requester's newer kept version in the shadow carries
    the shared row's memory_id, so the erasure would tombstone that version, which it was
    not asked to erase, and leave the shared row live."""
    ch = _world(monkeypatch, tmp_path / "run")
    await ch.insert(
        "loom.memory",
        [_row(NS, _JUDGED, "Tuesdays"), _row(SHADOW, _NEWER, "Thursdays", label=SEEN)],
    )
    ok = await _as(
        caller,
        lambda: derived_erasure.tombstone_id(ORG, AT_NS, memory_id=SHARED_ID, trace=_TRACE),
    )
    assert ok is True
    own = await _head(ch, NS)
    assert own.version > _JUDGED and own.tombstoned_at is not None
    assert (own.memory_id, own.source_trace) == (SHARED_ID, _TRACE)
    kept = await _head(ch, SHADOW)
    assert (kept.version, kept.tombstoned_at, kept.memory_id) == (_NEWER, None, SHARED_ID)
    assert ended.retired == [(NS, _JUDGED)]


@_RUNS
async def test_a_namespace_row_hidden_from_the_requester_is_ended(
    caller: AuthInfo | None, ended: _Ended, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the head is read under the request's label scope of the namespace, which
    leaves out a row carrying a removal entry the requester does not hold: the erase would
    find no head and leave the row, and the end by id would answer that no live head is
    left."""
    ch = _world(monkeypatch, tmp_path / "run")
    await ch.insert("loom.memory", [_row(NS, _JUDGED, "Tuesdays", removed=(_LAPSED,))])
    end = await _as(caller, lambda: derived_erasure.tombstone(ORG, AT_NS, at=_JUDGED, trace=_TRACE))
    assert isinstance(end, int) and end > _JUDGED
    own = await _head(ch, NS)
    assert own.version == end and own.tombstoned_at is not None
    assert list(own.reach_removed) == [_LAPSED]
    assert ended.retired == [(NS, _JUDGED)]


@_RUNS
async def test_an_erase_of_a_shadow_row_ends_it_whatever_its_label(
    caller: AuthInfo | None, ended: _Ended, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A shadow row the requester does not read is ended under the shadow's name, and the
    namespace's row at the same identity, newer, is left as it is."""
    ch = _world(monkeypatch, tmp_path / "run")
    await ch.insert(
        "loom.memory",
        [
            _row(SHADOW, _JUDGED, "Thursdays", label=UNSEEN, memory_id=OTHER_ID),
            _row(NS, _NEWER, "Tuesdays"),
        ],
    )
    ok = await _as(
        caller,
        lambda: derived_erasure.tombstone_id(ORG, AT_SHADOW, memory_id=OTHER_ID, trace=_TRACE),
    )
    assert ok is True
    gone = await _head(ch, SHADOW)
    assert gone.version > _JUDGED and gone.tombstoned_at is not None
    assert (gone.label_set_id, gone.memory_id) == (UNSEEN, OTHER_ID)
    own = await _head(ch, NS)
    assert (own.version, own.tombstoned_at) == (_NEWER, None)
    assert ended.retired == [(SHADOW, _JUDGED)]


async def test_under_postgres_the_head_is_read_under_its_stored_name_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the authority's head read of a row of the namespace, in a run a request
    started, binds the shadow the requester reads beside the namespace, or a label or
    removal term: the authority would pick a shadow row, or leave out the row."""
    statements: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> None:
        statements.append((sql, args))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    assert (
        await _as(REQUESTER, lambda: derived_erasure.tombstone(ORG, AT_NS, at=1, trace="")) is None
    )
    ((sql, args),) = statements
    assert "loom.memory_current" in sql and [NS] in args
    assert all(SHADOW not in (a if isinstance(a, list) else [a]) for a in args)
    assert _LAPSED not in json.dumps(args, default=str)
    assert "->>'label_set_id')::numeric" not in sql and "?|" not in sql
