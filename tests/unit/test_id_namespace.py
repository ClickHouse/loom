"""An op addressed by a memory id alone acts in the one namespace holding it that the
caller reaches; a namespace restored from another's snapshot keeps the ids, and a
soft-deleted namespace holds none."""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any, NamedTuple

import pytest

import server.memory.store as memory_repo
from server.core import request_work
from server.core.errors import BackendUnavailableError
from server.memory.app import id_namespace
from server.memory.app.id_namespace import namespace_for_id
from server.memory.store import reads
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.asyncio

# The directory read itself: every unit test runs with none soft-deleted and no read
# (`conftest._no_namespace_soft_deleted`).
_SOFT_DELETED = id_namespace.soft_deleted
# The id the lookups ask about: a UUID, as every stored head carries one.
_ID = "00000000-0000-4000-8000-000000000001"


class _Wired(NamedTuple):
    """What a wired lookup did: each mark of the request as the server's failure, and the
    namespaces whose grant it asked, in order."""

    noted: list[bool]
    asked: list[str]


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    holders: list[str],
    reach: dict[str, bool | None],
    deleted: Collection[str] | None = (),
    role: Role = Role.WRITER,
) -> _Wired:
    """`reach`: each holder's verdict, None for a grant that could not be read; `deleted`:
    the org's soft-deleted namespaces, None for a directory that could not be read."""
    wired = _Wired([], [])

    async def _holders(org: str, memory_id: str, **_: Any) -> list[str]:
        return holders

    async def _reach(org: str, ns: str, asked: Role = Role.VIEWER) -> bool | None:
        assert asked is role
        wired.asked.append(ns)
        return reach.get(ns, False)

    async def _deleted(org: str) -> frozenset[str]:
        if deleted is None:
            unread = BackendUnavailableError("unreadable", operation="kind_map")
            raise unread from ConnectionError("the text of the cause")
        return frozenset(deleted)

    monkeypatch.setattr(memory_repo, "namespaces_of_id", _holders)
    monkeypatch.setattr("server.auth.authz.row_reach", _reach)
    monkeypatch.setattr(id_namespace, "soft_deleted", _deleted)
    monkeypatch.setattr(
        "server.auth.fail_closed.note_answered_unverified", lambda: wired.noted.append(True)
    )
    return wired


async def test_the_one_reachable_holder_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    wired = _wire(monkeypatch, ["a", "b"], {"b": True})
    assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) == "b"
    assert wired.noted == []


async def test_a_head_under_a_target_and_its_shadow_resolves_to_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an id held under a namespace and its derived shadow counts as two
    holders (answered None), or the caller is authorized on the shadow's reserved name."""
    asked: list[str] = []

    async def _reach(org: str, ns: str, role: Role) -> bool | None:
        asked.append(ns)
        return ns == "a"

    _wire(monkeypatch, ["a", "a~derived"], {})
    monkeypatch.setattr("server.auth.authz.row_reach", _reach)
    assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) == "a"
    _wire(monkeypatch, ["a~derived"], {})
    monkeypatch.setattr("server.auth.authz.row_reach", _reach)
    assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) == "a"
    assert asked == ["a", "a"]


async def test_two_reachable_holders_answer_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _wire(monkeypatch, ["a", "b"], {"a": True, "b": True})
    assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) is None


async def test_an_unverified_holder_is_the_servers_failure_whatever_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Choosing `b` past an unread grant on `a` could pick the wrong one of two."""
    wired = _wire(monkeypatch, ["a", "b"], {"a": None, "b": True})
    assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) is None
    assert wired.noted == [True]


async def test_a_soft_deleted_copy_leaves_the_id_to_its_other_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace `namespace.delete` soft-deleted still counts as a holder:
    the caller reaches a source and the deleted copy restored from it, so the id would
    answer as a missing one until the copy is erased. The copy's grant is not asked."""
    both = {"copy": True, "source": True}
    wired = _wire(monkeypatch, ["copy", "source"], both, deleted={"copy"})
    request_work.begin()
    assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) == "source"
    assert request_work.row_namespace() == ("o", "source")
    assert wired == ([], ["source"])


async def test_a_soft_deleted_namespace_holds_no_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an op by id lands in a soft-deleted namespace, which only a call that
    names it reaches: the id's one holder is deleted and the caller reaches it, so the
    id answers as a missing one, the holder's grant is not asked and no namespace is
    noted for the call's row."""
    wired = _wire(monkeypatch, ["gone"], {"gone": True}, deleted={"gone"})
    request_work.begin()
    assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) is None
    assert request_work.row_namespace() is None
    assert wired == ([], [])


async def test_an_unread_directory_is_the_servers_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a holder is chosen while the soft-deleted namespaces could not be
    read: `b` may be a deleted copy, and its source another holder left unread. Or when
    the failed read leaves no log line: the answer is a missing id's."""
    wired = _wire(monkeypatch, ["b"], {"b": True}, deleted=None)
    request_work.begin()
    with caplog.at_level(logging.WARNING, logger=id_namespace.__name__):
        assert await namespace_for_id("o\nrg", _ID, Role.WRITER, strong=True) is None
    assert request_work.row_namespace() is None
    assert wired == ([True], [])
    (line,) = caplog.messages
    # The org escaped, the class of the cause, none of its text.
    assert "o\\nrg" in line and "ConnectionError" in line and "the text" not in line


async def test_an_unread_directory_is_logged_for_a_caller_with_no_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a worker's lookup, which has no request to mark, leaves no trace of a
    directory it could not read: its rows then read as deleted with no cause named."""
    _wire(monkeypatch, ["b"], {"b": True}, deleted=None)
    assert request_work.current() is None
    with caplog.at_level(logging.WARNING, logger=id_namespace.__name__):
        assert await id_namespace.without_soft_deleted("o", ["b"]) == []
    assert len(caplog.messages) == 1


async def test_an_id_no_namespace_holds_reads_no_directory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An id held nowhere is a missing one whatever the directory says: it is not read,
    so an unreadable one marks no request and logs nothing."""
    wired = _wire(monkeypatch, [], {}, deleted=None)
    with caplog.at_level(logging.WARNING, logger=id_namespace.__name__):
        assert await namespace_for_id("o", _ID, Role.WRITER, strong=True) is None
    assert wired.noted == [] and caplog.messages == []


async def test_a_read_of_the_past_by_id_leaves_a_soft_deleted_namespace_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the lookup of an id with no live head names a soft-deleted namespace
    whose history holds it and the caller reaches: a read by id at another time would
    count it as a second holder beside the source's history, or serve its versions
    where it alone holds the id."""
    from server.memory.app import handlers
    from server.memory.store import past_time as past_time_store

    history = ["copy", "source"]

    async def _history(org: str, memory_id: str) -> list[str]:
        return history

    both = {"copy": True, "source": True}
    wired = _wire(monkeypatch, [], both, deleted={"copy"}, role=Role.VIEWER)
    monkeypatch.setattr(past_time_store, "namespaces_of_id", _history)
    request_work.begin()
    assert await handlers._history_namespace_of_id("o", _MID) == "source"
    assert request_work.row_namespace() == ("o", "source")
    assert wired == ([], ["source"])
    history.remove("source")
    request_work.begin()
    assert await handlers._history_namespace_of_id("o", _MID) is None
    assert request_work.row_namespace() is None
    assert wired == ([], ["source"])


async def test_a_read_by_id_serves_no_row_of_a_soft_deleted_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `memory.get_by_id` reads the row of an id whose one holder is
    soft-deleted: the caller reaches the namespace, and only a call that names it reads
    it."""
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers

    async def _row(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a row of a soft-deleted namespace was read by its id")

    _wire(monkeypatch, ["gone"], {"gone": True}, deleted={"gone"}, role=Role.VIEWER)
    monkeypatch.setattr(memory_repo, "get_by_id", _row)
    out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org="o", memory_id=_MID))
    assert (out.found, out.namespace, out.memory_key) == (False, "", "")


async def test_the_directory_read_refuses_when_it_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the soft-deleted namespaces an op by id reads answer none for a
    directory that could not be read, as a fan-out's read of them does."""
    import server.core.ch as chmod
    from server.identity.app import namespace_kinds

    class _Unconnected:
        _client = None

    namespace_kinds.reset_cache()
    monkeypatch.setattr(chmod, "get_client", lambda: _Unconnected())
    with pytest.raises(BackendUnavailableError):
        await _SOFT_DELETED("o")
    assert await namespace_kinds.deleted("o") == frozenset()
    namespace_kinds.reset_cache()


async def test_the_directory_read_asks_the_registry_head_under_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the soft-deleted namespaces come from the registry's
    head snapshot, and a snapshot that cannot be read refuses as the ClickHouse read
    does."""
    import time

    from server.core import pg
    from server.core.registry_snapshots import Snapshot
    from server.identity.app import namespace_kinds

    rows = {"gone": ("memory", False), "live": ("memory", True)}

    async def _head(org: str) -> Snapshot[tuple[str, bool]]:
        return Snapshot(rows, time.monotonic(), 0, float("inf"))

    async def _down(org: str) -> Snapshot[tuple[str, bool]]:
        raise ConnectionError("down")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(namespace_kinds._listened, "snapshot", _head)
    assert await _SOFT_DELETED("o") == frozenset({"gone"})
    monkeypatch.setattr(namespace_kinds._listened, "snapshot", _down)
    with pytest.raises(BackendUnavailableError):
        await _SOFT_DELETED("o")


@pytest.mark.parametrize(
    ("reach", "filed"),
    [
        ({"b": True}, ("o", "b")),
        ({"a": True, "b": True}, None),
        ({}, None),
        ({"a": None, "b": True}, None),
    ],
)
async def test_only_the_one_reachable_holder_is_noted_for_the_calls_row(
    monkeypatch: pytest.MonkeyPatch, reach: dict[str, bool | None], filed: tuple[str, str] | None
) -> None:
    """Fails when `namespace_for_id` notes, for the call's ledger row, another namespace
    than the one reachable holder it answers, or notes one when it answers None: two
    reachable holders, none, or a holder whose grant could not be read."""
    _wire(monkeypatch, ["a", "b"], reach)
    request_work.begin()
    answer = await namespace_for_id("o", _ID, Role.WRITER, strong=True)
    assert answer == (filed[1] if filed else None)
    assert request_work.row_namespace() == filed


_MID = "11111111-1111-1111-1111-111111111111"


def _version(ns: str, version: int, *, tombstoned: bool = False) -> str:
    gone = "now()" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, version, tombstoned_at) VALUES "
        f"('o', '{ns}', 'a', '-', '-', 'k', 'fact', '\"v\"', '{_MID}', {version}, {gone})"
    )


class _LocalCH:
    """`query_all` on clickhouse-local over these rows."""

    def __init__(self, *setup: str) -> None:
        self.setup = [ddl("memory"), *setup]
        self.reads = 0

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads += 1
        return run(self.setup, sql.strip(), params)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_holder_is_a_namespace_whose_newest_version_is_live() -> None:
    ch = _LocalCH(
        _version("live", 1),
        _version("deleted", 1),
        _version("deleted", 2, tombstoned=True),
        _version("revived", 1, tombstoned=True),
        _version("revived", 2),
        _version("other-org", 1).replace("('o',", "('p',"),
    )
    assert await reads.namespaces_of_id("o", _MID, strong=False, ch=ch) == ["live", "revived"]
    assert ch.reads == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_miss_is_read_again_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reads, "read_your_writes_enabled", lambda: True)
    ch = _LocalCH(_version("deleted", 1, tombstoned=True))
    assert await reads.namespaces_of_id("o", _MID, strong=False, ch=ch) == []
    assert ch.reads == 2


async def test_verify_by_id_ignores_the_namespace_mcp_fills_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_crud import MemoryVerifyInput
    from server.memory.app import verify

    _wire(monkeypatch, ["team"], {"team": True})
    asked: list[str] = []

    async def _get_by_id(memory_id: str, *, namespace: str, **_: Any) -> Any:
        asked.append(namespace)
        return None

    monkeypatch.setattr(memory_repo, "get_by_id", _get_by_id)
    await verify._resolve_row(MemoryVerifyInput(org="o", memory_id=_ID, namespace="home"))
    assert asked == ["team"]
