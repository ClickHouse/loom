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
from tests.unit.head_rows import head_rows

pytestmark = [pytest.mark.asyncio, pytest.mark.seeding_read]


class _Repo:
    """The state rows of each namespace; a flat `state` answers for every namespace."""

    def __init__(self, state: dict[str, Any], by_ns: dict[str, dict[str, Any]] | None) -> None:
        self.state, self.by_ns = state, by_ns
        self.reads: list[str] = []
        self.version_keys: list[list[str]] = []

    def _of(self, ns: str) -> dict[str, Any]:
        return self.state if self.by_ns is None else self.by_ns.get(ns, {})

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        self.reads.append("get_states")
        return {k: str(self._of(ns)[k].get("value") or "") for k in keys if k in self._of(ns)}

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[Any, dict[str, Any]]:
        self.reads.append("all_state_many")
        return {(o, n): self._of(n) for o, n in pairs}

    async def state_rows_for_keys(
        self, keys: list[str], pairs: list[tuple[str, str]] | None = None
    ) -> tuple[dict[str, dict[Any, Any]], int]:
        self.reads.append("state_rows_for_keys")
        self.version_keys.append(list(keys))
        table = {
            (o, n): {
                k: (str(self._of(n)[k].get("value") or ""), str(self._of(n)[k].get("detail", "")))
                for k in keys
                if k in self._of(n)
            }
            for o, n in pairs or []
        }
        return head_rows(table, keys)


def _world(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any] | None = None,
    *,
    by_ns: dict[str, dict[str, Any]] | None = None,
) -> _Repo:
    from server.code.app.index import seed_state
    from server.core.control_state import Versioned

    store = __import__("server.code.store.index", fromlist=["CodeRepo"])
    repo = _Repo(state or {}, by_ns)
    monkeypatch.setattr(store, "CodeRepo", lambda: repo)

    async def read_many(pairs: list[tuple[str, str]]) -> list[Any]:
        """The seed documents of the namespaces, from the `seed_doc` entry a test holds
        for each: its value is the document's phase and its version the document's `rev`."""
        out: list[Any] = []
        for org, ns in pairs:
            row = repo._of(ns).get("seed_doc")
            phase, rev = (
                (str(row.get("value") or ""), int(row.get("version", 0))) if row else ("", 0)
            )
            out.append(
                Versioned(seed_state.key_for(org, ns), rev, "", "", {"phase": phase})
                if row
                else None
            )
        return out

    monkeypatch.setattr(seed_state, "read_many", read_many)
    common._AS_OF_CACHE.pop(("o", "code-feat"))
    return repo


def _op(name: str = "code.grep", *, read_only: bool = True) -> Any:
    return SimpleNamespace(name=name, read_only=read_only)


def _input(**kw: Any) -> Any:
    return SimpleNamespace(org="o", namespace="code-feat", namespaces=[], **kw)


async def test_a_namespace_between_its_copy_and_its_head_is_seeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, {"seed_doc": {"value": "heal"}})
    assert await common.seeding("o", "code-feat")


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"seed_doc": {"value": "choose"}},
        {"seed_doc": {"value": "heal"}, "git_head": {"value": "a" * 40}},
    ],
)
async def test_a_namespace_with_no_rows_to_hold_back_is_not_seeding(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> None:
    _world(monkeypatch, state)
    assert not await common.seeding("o", "code-feat")


@pytest.mark.parametrize(
    ("detail", "held_back"),
    [
        ("", False),
        ("code.reindex (was aaaaaaaaaaaa)", True),
        ("seeded", True),
        ("bootstrap", False),
        ("watermark reset", True),
        ("base abc123def456", True),
        ("backfill", True),
    ],
    ids=[
        "earlier_head",
        "manual_watermark",
        "seeded_before_the_finish",
        "bootstrap",
        "non_ancestor_reset",
        "pass_stream_base",
        "backfill",
    ],
)
async def test_a_manual_watermark_under_an_open_phase_is_no_publication(
    monkeypatch: pytest.MonkeyPatch, detail: str, held_back: bool
) -> None:
    """The review round's manual watermark: `code.reindex` wrote the watermark mid-HEAL and the phase
    stayed HEAL, yet the head row made `seeding` answer false — the manual watermark
    published unreconciled rows. A head under an open phase is a publication only when
    a build wrote it; the operator's `code.reindex` detail keeps the branch seeding. A
    `seeded` head is the finish's own: under `heal` it is the stale head a rewind that died
    before its clear left (review 4987222487), and the branch stays seeding."""
    _world(
        monkeypatch,
        {"seed_doc": {"value": "heal"}, "git_head": {"value": "a" * 40, "detail": detail}},
    )
    assert await common.seeding("o", "code-feat") is held_back


async def test_a_seeded_head_under_the_finish_is_the_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(
        monkeypatch,
        {"seed_doc": {"value": "finish"}, "git_head": {"value": "a" * 40, "detail": "seeded"}},
    )
    assert not await common.seeding("o", "code-feat")


async def test_a_read_of_a_seeding_namespace_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
    with pytest.raises(BackendUnavailableError):
        await gates.refuse_unpublished(_op(), _input())


async def test_every_namespace_of_a_fan_out_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _world(
        monkeypatch,
        by_ns={"code-feat": {"seed_doc": {"value": "copy"}}, "code-main": {}},
    )
    inp = SimpleNamespace(org="o", namespace="", namespaces=["code-main", "code-feat"])
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await gates.refuse_unpublished(_op("code.search"), inp)
    assert repo.reads == ["state_rows_for_keys"]  # one statement for the whole fan-out


@pytest.mark.parametrize(
    "detail", ["watermark reset", "base abc123def456", "backfill", "code.reindex (was b)"]
)
async def test_a_head_moved_by_a_non_build_writer_is_refused_by_the_gate(
    monkeypatch: pytest.MonkeyPatch, detail: str
) -> None:
    """The gate and `seeding` answer with one predicate: a head a non-build writer moved
    under an open phase — the ingest pass's non-ancestor reset, the pass stream's base
    advance, a backfill, the operator's reindex — is no publication, so the read op is
    refused while the seed holds copied rows."""
    _world(
        monkeypatch,
        {"seed_doc": {"value": "heal"}, "git_head": {"value": "a" * 40, "detail": detail}},
    )
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await gates.refuse_unpublished(_op(), _input())


async def test_a_real_finish_over_a_manual_head_publishes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The allowlist's other side: the manual move holds the branch back while the seed
    is open, and the finish that reconciles the copied rows publishes over it — the
    document leaves the open phases and the same head reads as published."""
    _world(
        monkeypatch,
        {
            "seed_doc": {"value": "done"},
            "git_head": {"value": "a" * 40, "detail": "code.reindex (was bbbbbbbbbbbb)"},
        },
    )
    assert not await common.seeding("o", "code-feat"), (
        "a done document is no open phase: the head stands, whatever detail wrote it"
    )


async def test_the_status_ops_and_writes_still_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
    await gates.refuse_unpublished(_op("code.index_status"), _input())
    await gates.refuse_unpublished(_op("code.refresh", read_only=False), _input())
    await gates.refuse_unpublished(_op("memory.search"), _input())


async def test_a_published_namespace_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _world(monkeypatch, {"seed_doc": {"value": ""}, "git_head": {"value": "a" * 40}})
    await gates.refuse_unpublished(_op(), _input())


async def test_a_call_that_names_no_namespace_is_gated_on_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler resolves a blank namespace to the deployment's default, so the gate
    does: a seed of the default is refused to a call that omits the name."""
    repos = importlib.import_module("server.code.domain.index.repos")
    monkeypatch.setattr(repos, "default_code_namespace", lambda org: "code-main")
    _world(monkeypatch, by_ns={"code-main": {"seed_doc": {"value": "heal"}}})
    for name in ("code.grep", "code.search"):
        with pytest.raises(BackendUnavailableError, match="code-main"):
            await gates.refuse_unpublished(
                _op(name), SimpleNamespace(org="o", namespace="", namespaces=[])
            )


@pytest.mark.parametrize("name", ["code.catch_up", "code.why"])
async def test_a_call_naming_a_seeding_repository_is_refused_despite_a_published_default(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import repo_scope

    _world(
        monkeypatch,
        by_ns={
            "code-a": {"seed_doc": {"value": "done"}},
            "code-b": {"seed_doc": {"value": "heal"}},
        },
    )

    async def requested(input_obj: Any) -> Any:
        return "o", SimpleNamespace(namespace="code-b")

    monkeypatch.setattr(repo_scope, "requested_repository", requested)
    with pytest.raises(BackendUnavailableError, match="code-b"):
        await gates.refuse_unpublished(
            _op(name), SimpleNamespace(org="o", namespace="code-a", namespaces=[], repo="b")
        )


@pytest.mark.parametrize("name", ["code.catch_up", "code.why"])
async def test_a_call_naming_a_published_repository_is_read_when_the_default_is_seeding(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app import repo_scope

    _world(
        monkeypatch,
        by_ns={
            "code-a": {"seed_doc": {"value": "heal"}},
            "code-b": {"seed_doc": {"value": "done"}},
        },
    )

    async def requested(input_obj: Any) -> Any:
        return "o", SimpleNamespace(namespace="code-b")

    monkeypatch.setattr(repo_scope, "requested_repository", requested)
    await gates.refuse_unpublished(
        _op(name), SimpleNamespace(org="o", namespace="code-a", namespaces=[], repo="b")
    )


async def test_a_removed_and_added_namespace_is_not_read_as_published_from_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The as-of cache is per process and keyed by name: a name published, removed and
    added again within its TTL holds copied rows its entry still calls published."""
    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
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
            "code-b": {"seed_doc": {"value": "heal"}},
            "code-c": {"seed_doc": {"value": "copy"}},
        },
    )
    with pytest.raises(BackendUnavailableError, match="code-b"):
        await common.require_published("o", ["code-a", "code-b", "code-c"])
    assert repo.reads == ["state_rows_for_keys"]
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

    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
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

    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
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
    "code-feat": {"seed_doc": {"value": "copy"}},
}

# (the names the caller cannot read, the refusal, its HTTP status): a caller that cannot
# read a namespace the request names is refused for that, whatever the others hold, even
# when it reads a namespace being seeded; one that reads them all is told the seeding one
# is not published.
_PRECEDENCE = [
    ({"code-feat"}, AuthInsufficientError, 403),
    ({"code-main"}, AuthInsufficientError, 403),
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


async def test_the_gate_leaves_a_fan_out_naming_an_unreadable_namespace_to_its_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request naming a namespace the caller cannot read is not refused for publication,
    whatever the other names hold: its handler's authorization refusal comes first. The
    publication of the names is read only when the caller reads every one."""
    repo = _world(monkeypatch, by_ns=_BY_NS)
    inp = SimpleNamespace(org="o", namespace="", namespaces=["code-main", "code-feat"])
    for unreadable in ({"code-main"}, {"code-feat"}, {"code-main", "code-feat"}):
        _unreadable(monkeypatch, unreadable)
        await gates.refuse_unpublished(_op("code.search"), inp)
    assert repo.reads == []
    _unreadable(monkeypatch, set())
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await gates.refuse_unpublished(_op("code.search"), inp)
    assert repo.reads == ["state_rows_for_keys"]


async def test_the_gate_leaves_a_group_call_to_the_group_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call naming a repository group is checked for publication where the group is
    authorized, member by member, after its readability: the gate reads nothing, not even
    the publication of the namespace the call names."""
    repo = _world(monkeypatch, by_ns=_BY_NS)
    _unreadable(monkeypatch, set())
    inp = SimpleNamespace(org="o", namespace="code-feat", namespaces=[], repo_group="g")
    await gates.refuse_unpublished(_op("code.search"), inp)
    assert repo.reads == []


async def test_the_http_transport_serves_a_fan_out_the_caller_reads_whole_and_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.transport import http

    _world(monkeypatch, by_ns=_PUBLISHED)
    _unreadable(monkeypatch, set())
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    ran: list[Any] = []
    op = _authorizing_search(ran)
    payload = op.input_model.model_construct(org="o", namespaces=["code-main", "code-feat"])
    await http._run_handler(op, payload, http._HttpCall(request_id="r"))
    assert len(ran) == 1


async def test_the_mcp_transport_serves_a_fan_out_the_caller_reads_whole_and_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.transport import mcp_call

    _world(monkeypatch, by_ns=_PUBLISHED)
    _unreadable(monkeypatch, set())
    ran: list[Any] = []
    op = _authorizing_search(ran)
    payload = op.input_model.model_construct(org="o", namespaces=["code-main", "code-feat"])
    await mcp_call._handle(op, payload)
    assert len(ran) == 1


# ---- a read given `repo_group`: the members the gate does not see ------------------

_PUBLISHED: dict[str, dict[str, Any]] = {
    "code-main": {"git_head": {"value": "a" * 40}},
    "code-feat": {"git_head": {"value": "b" * 40}},
}


def _group_world(monkeypatch: pytest.MonkeyPatch, unreadable: set[str]) -> None:
    """The group `g` of `code-main` and `code-feat`; the caller reads every member but
    `unreadable`, as the directory gate answers."""
    from datetime import datetime

    from server.code.app import groups, repos
    from server.code.domain.repo_groups import GroupRecord

    at = datetime(2026, 1, 1)
    record = GroupRecord(
        org="o",
        repo_group="g",
        members=("code-main", "code-feat"),
        description="",
        created_at=at,
        updated_at=at,
        is_deleted=False,
        version=1,
    )

    async def org_groups(org: str) -> tuple[Any, ...]:
        return (record,)

    async def listing_gates(auth: Any, org: str, namespaces: Any = None) -> dict[str, Any]:
        return {ns: None if ns in unreadable else True for ns in namespaces}

    async def scope_refusal(
        message: str, required_role: Any, org: str, *namespaces: str
    ) -> AuthInsufficientError:
        return AuthInsufficientError(message)

    monkeypatch.setattr(groups, "org_groups", org_groups)
    monkeypatch.setattr(repos, "listing_gates", listing_gates)
    monkeypatch.setattr(groups, "scope_refusal", scope_refusal)


def _group_search(ran: list[Any], lead: str = "code-main") -> tuple[Any, Any]:
    """The real `code.search` operation, its handler replaced by the group's own
    authorization (`groups.scope_of`) followed by a recording of the members it returns, and
    a call that names the group and `lead`, one of its members."""
    from server.code.app import groups
    from server.operations.registry import ALL_OPERATIONS

    op = next(o for o in ALL_OPERATIONS if o.name == "code.search")

    async def handler(inp: Any) -> Any:
        ran.append((await groups.scope_of(inp, op=op.name))[1])
        return op.output_model.model_construct()

    payload = op.input_model(query="q", org="o", namespace=lead, repo_group="g")
    return dataclasses.replace(op, handler=handler), payload


# (the namespace the request names, the member the caller cannot read, the refusal, its HTTP
# status): a caller that cannot read a member is refused as for any group, whichever member
# the request names, the one being seeded included; one that reads them all is told the member
# being seeded is not published.
_GROUP_REFUSALS = [
    ("code-main", {"code-feat"}, AuthInsufficientError, 403),
    ("code-main", set(), BackendUnavailableError, 503),
    ("code-feat", {"code-main"}, AuthInsufficientError, 403),
    ("code-feat", set(), BackendUnavailableError, 503),
]


@pytest.mark.parametrize(
    ("lead", "unreadable", "status"), [(n, u, s) for n, u, _, s in _GROUP_REFUSALS]
)
async def test_the_http_transport_refuses_a_group_with_a_seeding_member(
    monkeypatch: pytest.MonkeyPatch, lead: str, unreadable: set[str], status: int
) -> None:
    from fastapi import HTTPException

    from server.transport import http

    _world(monkeypatch, by_ns=_BY_NS)
    _group_world(monkeypatch, unreadable)
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    ran: list[Any] = []
    op, payload = _group_search(ran, lead)
    with pytest.raises(HTTPException) as refused:
        await http._run_handler(op, payload, http._HttpCall(request_id="r"))
    assert refused.value.status_code == status
    assert ran == []


@pytest.mark.parametrize(
    ("lead", "unreadable", "refusal"), [(n, u, r) for n, u, r, _ in _GROUP_REFUSALS]
)
async def test_the_mcp_transport_refuses_a_group_with_a_seeding_member(
    monkeypatch: pytest.MonkeyPatch, lead: str, unreadable: set[str], refusal: type[Exception]
) -> None:
    from server.transport import mcp_call

    _world(monkeypatch, by_ns=_BY_NS)
    _group_world(monkeypatch, unreadable)
    ran: list[Any] = []
    op, payload = _group_search(ran, lead)
    with pytest.raises(refusal):
        await mcp_call._handle(op, payload)
    assert ran == []


_LEADS = [("code-main", ["code-main", "code-feat"]), ("code-feat", ["code-feat", "code-main"])]


@pytest.mark.parametrize(("lead", "members"), _LEADS)
async def test_the_http_transport_serves_a_group_whose_members_are_all_published(
    monkeypatch: pytest.MonkeyPatch, lead: str, members: list[str]
) -> None:
    from server.transport import http

    _world(monkeypatch, by_ns=_PUBLISHED)
    _group_world(monkeypatch, set())
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    ran: list[Any] = []
    op, payload = _group_search(ran, lead)
    await http._run_handler(op, payload, http._HttpCall(request_id="r"))
    assert ran == [members]


@pytest.mark.parametrize(("lead", "members"), _LEADS)
async def test_the_mcp_transport_serves_a_group_whose_members_are_all_published(
    monkeypatch: pytest.MonkeyPatch, lead: str, members: list[str]
) -> None:
    from server.transport import mcp_call

    _world(monkeypatch, by_ns=_PUBLISHED)
    _group_world(monkeypatch, set())
    ran: list[Any] = []
    op, payload = _group_search(ran, lead)
    await mcp_call._handle(op, payload)
    assert ran == [members]


@pytest.mark.parametrize("op_name", ["code.callers", "code.impact"])
async def test_a_cross_repository_read_checks_each_group_member_for_publication(
    monkeypatch: pytest.MonkeyPatch, op_name: str
) -> None:
    """`code.callers` and `code.impact` reach the group's members through `side_for`, which
    no transport gate precedes for the members: a seeding one is refused, an unreadable one
    is refused as before, and published members are the side's."""
    from server.code.app import cross_repo

    _world(monkeypatch, by_ns=_BY_NS)
    _group_world(monkeypatch, set())
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await cross_repo.side_for("g", "o", "code-main", op=op_name)
    _group_world(monkeypatch, {"code-feat"})
    with pytest.raises(AuthInsufficientError):
        await cross_repo.side_for("g", "o", "code-main", op=op_name)
    _world(monkeypatch, by_ns=_PUBLISHED)
    _group_world(monkeypatch, set())
    side = await cross_repo.side_for("g", "o", "code-main", op=op_name)
    assert list(side.members) == ["code-main", "code-feat"]


# ---- a blank `repo_group` is no group, at the gate and at every handler ----------

_BLANK_GROUPS = ["", " ", "   ", "\t", "\n", " \t\n "]


@pytest.mark.parametrize("blank", _BLANK_GROUPS)
async def test_the_gate_checks_a_seeding_namespace_given_a_blank_repo_group(
    monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    """The handlers read a blank `repo_group` as none and read the namespace; the gate does
    the same, or the copied rows of a seeding namespace are served before publication."""
    from server.code.api.models_grep import CodeGrepInput

    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
    inp = CodeGrepInput.model_construct(
        org="o", namespace="code-feat", namespaces=[], repo_group=blank
    )
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await gates.refuse_unpublished(_op(), inp)


async def test_the_gate_still_leaves_a_named_group_to_its_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _world(monkeypatch, {"seed_doc": {"value": "copy"}})
    inp = SimpleNamespace(org="o", namespace="code-feat", namespaces=[], repo_group=" g ")
    await gates.refuse_unpublished(_op("code.search"), inp)
    assert repo.reads == []


async def test_the_http_transport_refuses_a_seeding_namespace_given_a_blank_repo_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from server.transport import http

    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    ran: list[Any] = []
    op = _recording_grep(ran)
    payload = op.input_model.model_construct(org="o", namespace="code-feat", repo_group="  ")
    with pytest.raises(HTTPException) as refused:
        await http._run_handler(op, payload, http._HttpCall(request_id="r"))
    assert refused.value.status_code == 503
    assert "code-feat" in str(refused.value.detail)
    assert ran == []


async def test_the_mcp_transport_refuses_a_seeding_namespace_given_a_blank_repo_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.transport import mcp_call

    _world(monkeypatch, {"seed_doc": {"value": "copy"}})
    ran: list[Any] = []
    op = _recording_grep(ran)
    payload = op.input_model.model_construct(org="o", namespace="code-feat", repo_group="  ")
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await mcp_call._handle(op, payload)
    assert ran == []


@pytest.mark.parametrize("blank", _BLANK_GROUPS)
async def test_a_presence_call_given_a_blank_repo_group_reads_the_namespace(blank: str) -> None:
    from server.code.app import presence

    inp = SimpleNamespace(org="o", namespace="code-feat", namespaces=[], repo_group=blank)
    namespaces, group = await presence._scope(inp, "code.grep")
    assert (namespaces, group) == (["code-feat"], "")


def _own_group_readers() -> list[str]:
    """Every `repo_group.strip()` under server/: a reading of the selector of its own."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2] / "server"
    return [
        f"{p.relative_to(root.parent)}:{n}"
        for p in root.rglob("*.py")
        for n, line in enumerate(p.read_text().splitlines(), 1)
        if "repo_group.strip()" in line
    ]


async def test_one_normalizer_reads_repo_group_everywhere() -> None:
    """The gate and the handlers name a group through `repo_groups.named_group`: a
    `repo_group.strip()` of its own is a second reading that can disagree with the gate."""
    assert _own_group_readers() == []


@pytest.mark.parametrize(
    ("raw", "named"),
    [("", ""), ("  ", ""), ("\t\n", ""), (" g ", "g"), ("g", "g"), (None, "")],
)
async def test_named_group_strips_and_blank_is_none(raw: Any, named: str) -> None:
    from server.code.domain.repo_groups import named_group

    assert named_group(raw) == named


# ---- a read is bound to the publication generation it was admitted at ------------------


def _flipping_grep(ran: list[Any], flip: Any, *, name: str = "code.grep") -> Any:
    """The real operation `name`, its handler replaced by one that records the call, then
    runs `flip` (what another worker writes while the read is under way)."""
    from server.operations.registry import ALL_OPERATIONS

    op = next(o for o in ALL_OPERATIONS if o.name == name)

    async def handler(inp: Any) -> Any:
        ran.append(inp)
        flip()
        return op.output_model.model_construct()

    return dataclasses.replace(op, handler=handler)


async def _serve(monkeypatch: pytest.MonkeyPatch, transport: str, op: Any, payload: Any) -> Any:
    """The call through the transport's one way to the handler; a refusal as the error the
    MCP transport raises, the HTTP one's 503 included."""
    from fastapi import HTTPException

    from server.transport import http, mcp_call

    if transport == "mcp":
        return await mcp_call._handle(op, payload)
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    try:
        return await http._run_handler(op, payload, http._HttpCall(request_id="r"))
    except HTTPException as refused:
        assert refused.status_code == 503
        raise BackendUnavailableError(str(refused.detail)) from refused


_TRANSPORTS = ["http", "mcp"]


@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_read_that_crosses_the_transition_to_copying_is_refused(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """The gate saw a published namespace; the copy lands while the handler reads. The
    answer may hold rows the copy wrote and the heal has not reconciled: it is discarded."""
    repo = _world(monkeypatch, {"git_head": {"value": "a" * 40}})

    def copy_starts() -> None:
        repo.state.pop("git_head")
        repo.state["seed_doc"] = {"value": "copy", "version": 5}

    ran: list[Any] = []
    op = _flipping_grep(ran, copy_starts)
    payload = op.input_model.model_construct(org="o", namespace="code-feat")
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await _serve(monkeypatch, transport, op, payload)
    assert len(ran) == 1  # the handler did run: the answer is what was dropped


@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_read_that_outlasts_a_whole_seed_is_refused(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """The seed started and published inside the read: the namespace is published at the
    end and not at the generation the read was admitted at."""
    repo = _world(monkeypatch, {"git_head": {"value": "a" * 40}})

    def seed_ran_and_published() -> None:
        repo.state["seed_doc"] = {"value": "", "version": 9}
        repo.state["git_head"] = {"value": "b" * 40}

    op = _flipping_grep([], seed_ran_and_published)
    payload = op.input_model.model_construct(org="o", namespace="code-feat")
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await _serve(monkeypatch, transport, op, payload)


@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_read_over_an_unchanged_generation_is_served(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """The head moving under a read (an ingest pass publishing a commit) is no seed."""
    repo = _world(
        monkeypatch,
        {"seed_doc": {"value": "", "version": 4}, "git_head": {"value": "a" * 40}},
    )

    def head_moves() -> None:
        repo.state["git_head"] = {"value": "b" * 40, "version": 8}

    ran: list[Any] = []
    op = _flipping_grep(ran, head_moves)
    payload = op.input_model.model_construct(org="o", namespace="code-feat")
    await _serve(monkeypatch, transport, op, payload)
    assert len(ran) == 1


@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_fan_out_member_that_starts_copying_mid_read_refuses_the_answer(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A namespace the handler authorizes itself (`search_fanout.authorize`) is bound too."""
    from server.code.app import search_fanout
    from server.operations.registry import ALL_OPERATIONS

    repo = _world(monkeypatch, by_ns=dict(_PUBLISHED))
    _unreadable(monkeypatch, set())
    op = next(o for o in ALL_OPERATIONS if o.name == "code.search")

    async def handler(inp: Any) -> Any:
        await search_fanout.authorize(inp.org, list(inp.namespaces), op=op.name)
        repo.by_ns["code-feat"] = {"seed_doc": {"value": "copy", "version": 3}}
        return op.output_model.model_construct()

    op = dataclasses.replace(op, handler=handler)
    payload = op.input_model.model_construct(org="o", namespaces=["code-main", "code-feat"])
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await _serve(monkeypatch, transport, op, payload)


@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_namespace_the_input_does_not_name_is_bound_where_the_handler_reaches_it(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A trunk or release branch the handler adds (`readable_subset`) is bound like a named
    one: it reads as published, then starts copying before the answer returns."""
    from server.code.app import search_fanout

    repo = _world(monkeypatch, by_ns=dict(_PUBLISHED))
    _unreadable(monkeypatch, set())
    ran: list[Any] = []

    def trunk_starts_copying() -> None:
        repo.by_ns["code-main"] = {"seed_doc": {"value": "copy", "version": 6}}

    op = _flipping_grep(ran, trunk_starts_copying, name="code.grep")

    async def handler(inp: Any) -> Any:
        readable, skipped = await search_fanout.readable_subset("o", ["code-main"])
        assert readable == ["code-main"] and not skipped
        return await inner(inp)

    inner = op.handler
    op = dataclasses.replace(op, handler=handler)
    payload = op.input_model.model_construct(org="o", namespace="code-feat")
    with pytest.raises(BackendUnavailableError, match="code-main"):
        await _serve(monkeypatch, transport, op, payload)


@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_caller_in_process_is_bound_by_the_request_it_runs_in(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """`require_published` from a handler of another plane (memory.ask's grounding, the
    tracker's duplicate check) binds the answer of the op it runs in."""
    repo = _world(monkeypatch, by_ns=dict(_PUBLISHED))
    ran: list[Any] = []

    def code_starts_copying() -> None:
        repo.by_ns["code-feat"] = {"seed_doc": {"value": "heal", "version": 2}}

    op = _flipping_grep(ran, code_starts_copying, name="memory.ask")

    async def handler(inp: Any) -> Any:
        await common.require_published("o", ["code-feat"])
        return await inner(inp)

    inner = op.handler
    op = dataclasses.replace(op, handler=handler)
    payload = op.input_model.model_construct(org="o")
    with pytest.raises(BackendUnavailableError, match="code-feat"):
        await _serve(monkeypatch, transport, op, payload)


@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_call_that_checks_no_publication_reads_none_after_the_handler(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    repo = _world(monkeypatch, {"seed_doc": {"value": "copy"}})
    op = _flipping_grep([], lambda: None, name="code.index_status")
    payload = op.input_model.model_construct(org="o", namespace="code-feat")
    await _serve(monkeypatch, transport, op, payload)
    assert repo.reads == []


async def test_a_namespace_with_cursor_rows_and_no_document_is_not_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a seed document holds a namespace back: a name with no document and only
    `code_index_state` rows is not seeding."""
    from server.code.app.index import seed_state

    _world(
        monkeypatch,
        {
            "seed_doc": {"value": "heal"},
            "chunk_id_seed": {"value": "code-main"},
            "seed_from": {"value": "code-main"},
            "git_head": {"value": ""},
        },
    )

    async def no_docs(pairs: list[tuple[str, str]]) -> list[None]:
        return [None for _ in pairs]

    monkeypatch.setattr(seed_state, "read_many", no_docs)
    assert await common.seeding_each([("o", "code-feat")]) == []
    await gates.refuse_unpublished(_op(), _input())


async def test_the_publication_read_asks_only_for_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _world(monkeypatch, {"seed_doc": {"value": "heal"}})
    await common._publication([("o", "code-feat")])
    assert repo.version_keys == [["git_head"]]
