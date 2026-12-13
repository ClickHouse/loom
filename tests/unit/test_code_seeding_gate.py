"""A namespace being built from a base is not readable until it is published
(`gates.refuse_unpublished`, `common.seeding`)."""

from __future__ import annotations

import dataclasses
import importlib
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import common
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.transport import gates

pytestmark = [pytest.mark.asyncio, pytest.mark.seeding_read]


class _Repo:
    """The state rows of each namespace; a flat `state` answers for every namespace."""

    def __init__(self, state: dict[str, Any], by_ns: dict[str, dict[str, Any]] | None) -> None:
        self.state, self.by_ns = state, by_ns
        self.reads: list[str] = []

    def _of(self, ns: str) -> dict[str, Any]:
        return self.state if self.by_ns is None else self.by_ns.get(ns, {})

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        self.reads.append("get_states")
        return {k: str(self._of(ns)[k].get("value") or "") for k in keys if k in self._of(ns)}

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[Any, dict[str, Any]]:
        self.reads.append("all_state_many")
        return {(o, n): self._of(n) for o, n in pairs}


def _world(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any] | None = None,
    *,
    by_ns: dict[str, dict[str, Any]] | None = None,
) -> _Repo:
    store = __import__("server.code.store.index", fromlist=["CodeRepo"])
    repo = _Repo(state or {}, by_ns)
    monkeypatch.setattr(store, "CodeRepo", lambda: repo)
    common._AS_OF_CACHE.pop(("o", "code-feat"))
    return repo


def _op(name: str = "code.grep", *, read_only: bool = True) -> Any:
    return SimpleNamespace(name=name, read_only=read_only)


def _input(**kw: Any) -> Any:
    return SimpleNamespace(org="o", namespace="code-feat", namespaces=[], **kw)


async def test_a_namespace_between_its_copy_and_its_head_is_seeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "heal"}})
    assert await common.seeding("o", "code-feat")


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"seed_cursor": {"value": "choose"}},
        {"seed_cursor": {"value": "heal"}, "git_head": {"value": "a" * 40}},
    ],
)
async def test_a_namespace_with_no_rows_to_hold_back_is_not_seeding(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    _world(monkeypatch, state)
    assert not await common.seeding("o", "code-feat")


async def test_a_read_of_a_seeding_namespace_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    with pytest.raises(BackendUnavailableError):
        await gates.refuse_unpublished(_op(), _input())


async def test_every_namespace_of_a_fan_out_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _world(
        monkeypatch,
        by_ns={"code-feat": {"seed_cursor": {"value": "copy"}}, "code-main": {}},
    )
    inp = SimpleNamespace(org="o", namespace="", namespaces=["code-main", "code-feat"])
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await gates.refuse_unpublished(_op("code.search"), inp)
    assert repo.reads == ["all_state_many"]  # one statement for the whole fan-out


async def test_the_status_ops_and_writes_still_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    await gates.refuse_unpublished(_op("code.index_status"), _input())
    await gates.refuse_unpublished(_op("code.refresh", read_only=False), _input())
    await gates.refuse_unpublished(_op("memory.search"), _input())


async def test_a_published_namespace_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_cursor": {"value": ""}, "git_head": {"value": "a" * 40}})
    await gates.refuse_unpublished(_op(), _input())


async def test_a_call_that_names_no_namespace_is_gated_on_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler resolves a blank namespace to the deployment's default, so the gate
    does: a seed of the default is refused to a call that omits the name."""
    repos = importlib.import_module("server.code.domain.index.repos")
    monkeypatch.setattr(repos, "default_code_namespace", lambda org: "code-main")
    _world(monkeypatch, by_ns={"code-main": {"seed_cursor": {"value": "heal"}}})
    for name in ("code.grep", "code.search"):
        with pytest.raises(BackendUnavailableError, match="code-main"):
            await gates.refuse_unpublished(
                _op(name), SimpleNamespace(org="o", namespace="", namespaces=[])
            )


async def test_a_removed_and_added_namespace_is_not_read_as_published_from_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The as-of cache is per process and keyed by name: a name published, removed and
    added again within its TTL holds copied rows its entry still calls published."""
    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    common._AS_OF_CACHE.put(("o", "code-feat"), ({"git_head": "a" * 40}, ""))
    assert await common.seeding("o", "code-feat")
    with pytest.raises(BackendUnavailableError):
        await gates.refuse_unpublished(_op(), _input())


async def test_require_published_refuses_the_first_seeding_namespace_in_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _world(
        monkeypatch,
        by_ns={
            "code-a": {},
            "code-b": {"seed_cursor": {"value": "heal"}},
            "code-c": {"seed_cursor": {"value": "copy"}},
        },
    )
    with pytest.raises(BackendUnavailableError, match="code-b"):
        await common.require_published("o", ["code-a", "code-b", "code-c"])
    assert repo.reads == ["all_state_many"]
    await common.require_published("o", ["code-a"])
    await common.require_published("o", [])


async def test_the_fan_out_authorization_and_the_gate_share_the_one_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app import search_fanout

    asked: list[tuple[str, list[str]]] = []

    async def require(org: str, namespaces: Any) -> None:
        asked.append((org, list(namespaces)))

    async def reach(org: str, ns: str, role: Any) -> bool:
        return True

    import server.auth.authz as authz

    monkeypatch.setattr(common, "require_published", require)
    monkeypatch.setattr(authz, "row_in_scope", reach)
    await search_fanout.authorize("o", ["code-a", "code-b"])
    await gates.refuse_unpublished(_op("code.search"), _input())
    assert asked == [("o", ["code-a", "code-b"]), ("o", ["code-feat"])]


def _recording_grep(ran: list[Any]) -> Any:
    """The real `code.grep` operation, its handler replaced by one that records a call."""
    from server.operations.registry import ALL_OPERATIONS

    op = next(o for o in ALL_OPERATIONS if o.name == "code.grep")

    async def handler(inp: Any) -> Any:
        ran.append(inp)
        return op.output_model.model_construct()

    return dataclasses.replace(op, handler=handler)


async def test_the_http_transport_refuses_a_seeding_namespace_before_the_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`http._run_handler` is the HTTP call's one way to the handler: it passes the gate."""
    from fastapi import HTTPException

    from server.transport import http

    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    ran: list[Any] = []
    op = _recording_grep(ran)
    payload = op.input_model.model_construct(org="o", namespace="code-feat")
    with pytest.raises(HTTPException) as refused:
        await http._run_handler(op, payload, http._HttpCall(request_id="r"))
    assert refused.value.status_code == 503
    assert "code-feat" in str(refused.value.detail)
    assert ran == []


async def test_the_mcp_transport_refuses_a_seeding_namespace_before_the_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mcp_call._handle` is the MCP call's one way to the handler: it passes the gate."""
    from server.transport import mcp_call

    _world(monkeypatch, {"seed_cursor": {"value": "copy"}})
    ran: list[Any] = []
    op = _recording_grep(ran)
    payload = op.input_model.model_construct(org="o", namespace="code-feat")
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await mcp_call._handle(op, payload)
    assert ran == []


def _unreadable(monkeypatch: pytest.MonkeyPatch, names: set[str]) -> None:
    """The caller reads every namespace but `names`, as the authorization check answers."""
    import server.auth.authz as authz

    async def reach(org: str, ns: str, role: Any = None) -> bool | None:
        return ns not in names

    monkeypatch.setattr(authz, "row_reach", reach)


def _authorizing_search(ran: list[Any]) -> Any:
    """The real `code.search` operation, its handler replaced by the fan-out's own
    authorization (`search_fanout.authorize`) followed by a recording of the call."""
    from server.code.app import search_fanout
    from server.operations.registry import ALL_OPERATIONS

    op = next(o for o in ALL_OPERATIONS if o.name == "code.search")

    async def handler(inp: Any) -> Any:
        await search_fanout.authorize(inp.org, list(inp.namespaces), op=op.name)
        ran.append(inp)
        return op.output_model.model_construct()

    return dataclasses.replace(op, handler=handler)


_BY_NS: dict[str, dict[str, Any]] = {
    "code-main": {"git_head": {"value": "a" * 40}},
    "code-feat": {"seed_cursor": {"value": "copy"}},
}

# (the names the caller cannot read, the refusal, its HTTP status): a caller that cannot
# read a seeding namespace is told that, whatever its state; one that can is told it is
# not published.
_PRECEDENCE = [
    ({"code-feat"}, AuthInsufficientError, 403),
    ({"code-main", "code-feat"}, AuthInsufficientError, 403),
    (set(), BackendUnavailableError, 503),
]


@pytest.mark.parametrize(("unreadable", "status"), [(u, s) for u, _, s in _PRECEDENCE])
async def test_the_http_transport_authorizes_a_fan_out_before_it_checks_publication(
    monkeypatch: pytest.MonkeyPatch, unreadable: set[str], status: int
) -> None:
    from fastapi import HTTPException

    from server.transport import http

    _world(monkeypatch, by_ns=_BY_NS)
    _unreadable(monkeypatch, unreadable)
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    ran: list[Any] = []
    op = _authorizing_search(ran)
    payload = op.input_model.model_construct(org="o", namespaces=["code-main", "code-feat"])
    with pytest.raises(HTTPException) as refused:
        await http._run_handler(op, payload, http._HttpCall(request_id="r"))
    assert refused.value.status_code == status
    assert ran == []


@pytest.mark.parametrize(("unreadable", "refusal"), [(u, r) for u, r, _ in _PRECEDENCE])
async def test_the_mcp_transport_authorizes_a_fan_out_before_it_checks_publication(
    monkeypatch: pytest.MonkeyPatch, unreadable: set[str], refusal: type[Exception]
) -> None:
    from server.transport import mcp_call

    _world(monkeypatch, by_ns=_BY_NS)
    _unreadable(monkeypatch, unreadable)
    ran: list[Any] = []
    op = _authorizing_search(ran)
    payload = op.input_model.model_construct(org="o", namespaces=["code-main", "code-feat"])
    with pytest.raises(refusal):
        await mcp_call._handle(op, payload)
    assert ran == []


async def test_the_gate_checks_only_the_fan_out_namespaces_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace the caller cannot read is left to the handler's refusal; the publication
    of the others is still checked, so a handler that skips an unreadable one never reads a
    namespace being seeded."""
    repo = _world(monkeypatch, by_ns=_BY_NS)
    _unreadable(monkeypatch, {"code-main"})
    inp = SimpleNamespace(org="o", namespace="", namespaces=["code-main", "code-feat"])
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await gates.refuse_unpublished(_op("code.search"), inp)
    assert repo.reads == ["get_states"]  # the one namespace the caller reads
    _unreadable(monkeypatch, {"code-main", "code-feat"})
    await gates.refuse_unpublished(_op("code.search"), inp)
