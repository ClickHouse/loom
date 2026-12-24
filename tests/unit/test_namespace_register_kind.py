"""The kind `namespace.register` writes on a registry row. A new name takes the kind the
call sends; with none sent, `bench` for a `traffic_class` of `bench`, else the name's. A
name with no registry row that holds rows takes `bench` from its name only: outside the
bench prefixes it refuses `kind: bench` with 422 `VALIDATION_FAILED` (`reason`
`bench_on_in_use`), writing nothing, and a bench traffic class sent with no kind leaves
its kind to its name. A registered namespace keeps its stored kind when the call sends
none, a bench traffic class included, and refuses `kind: bench` over another kind with
422 `VALIDATION_FAILED` (`reason` `bench_on_registered`), writing nothing. The route
cases go through the HTTP router and its gate, and the MCP cases through the tool call,
over a stand-in registry and a stand-in census of the names that hold rows."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.transport.mcp_call as mcp_call
from server.auth import authz
from server.auth.jwt import AuthInfo, mint_token
from server.core.errors import BackendUnavailableError, ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace as h
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_op
from tests.unit.mcp_probe import serve_probe
from tests.unit.test_scoped_token_cross_namespace_ops import (
    MAP,
    ORG,
    SUBJECT,
    _Directory,
    _post,
    _register,
    _registered,
    _token,
)
from tests.unit.test_scoped_token_cross_namespace_ops import directory as directory  # the fixture
from tests.unit.test_scoped_token_cross_namespace_ops import http as http  # the fixture

NOW = datetime(2026, 9, 28, 12, 0, 0)
# When the stand-in registry's rows were registered.
REGISTERED = datetime(2026, 9, 1)
OP = OPERATIONS_BY_NAME["namespace.register"]
CLASS_TAG = "traffic_class:"
# Names with no registry row under which rows are stored: one outside the bench prefixes
# and one under `bench-`.
HELD = "held"
BENCH_HELD = "bench-held"


def _row(existing: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
    """The row a register writes over `existing`, a stored row's columns or None for a
    new name. `holds_rows` is the builder's own input, handed on only when given."""
    holds = {"holds_rows": kw.pop("holds_rows")} if "holds_rows" in kw else {}
    inp = NamespaceRegisterInput(org="org-a", **{"namespace": "team", "owner_email": "ci", **kw})
    stored = None if existing is None else {"conversation_logging_enabled": False, **existing}
    return h.registry_row(inp, stored, NOW, **holds)


def _class_tags(row: dict[str, Any]) -> list[str]:
    return [t for t in row["tags"] if t.startswith(CLASS_TAG)]


@pytest.mark.parametrize("stored", ["memory", "code", "collection", "tracker", ""])
def test_a_registered_namespace_of_another_kind_refuses_kind_bench(stored: str) -> None:
    """Fails when the builder answers a row for `kind: bench` sent to a registered
    namespace whose stored kind is another one, an empty stored kind included, which
    reads as `memory`."""
    with pytest.raises(ValidationError) as refused:
        _row({"kind": stored}, kind="bench")
    detail = refused.value.to_detail()
    assert (detail["code"], detail["field"], detail["reason"]) == (
        "VALIDATION_FAILED",
        "kind",
        "bench_on_registered",
    )
    # The text names the namespace and its stored kind, and what to send.
    assert (
        "'team'" in detail["message"] and f"a {stored or 'memory'} namespace" in detail["message"]
    )
    assert "leave kind out" in detail["message"]


def test_a_soft_deleted_namespace_of_another_kind_refuses_kind_bench() -> None:
    """Fails when the builder answers a row for `kind: bench` sent with `active: true`
    to a soft-deleted namespace of another kind: a registry row of either state is a
    registered namespace."""
    with pytest.raises(ValidationError) as refused:
        _row({"kind": "memory", "active": False}, kind="bench", active=True)
    assert refused.value.to_detail()["reason"] == "bench_on_registered"


@pytest.mark.parametrize("stored", ["memory", "code"])
def test_a_bench_traffic_class_leaves_a_registered_namespaces_kind(stored: str) -> None:
    """Fails when a `traffic_class` of `bench` sent with no kind writes another kind
    than the stored one, or leaves the stored class tag beside its own."""
    row = _row(
        {"kind": stored, "tags": ["team:a", "traffic_class:production"]}, traffic_class="bench"
    )
    assert row["kind"] == stored
    assert _class_tags(row) == ["traffic_class:bench"]
    assert "team:a" in row["tags"]


def _body(namespace: str, **fields: Any) -> dict[str, Any]:
    return {**_register(namespace), **fields}


def _own_token() -> str:
    """A token the subject uses itself, writer in its org with no role map: the one that
    completes the registration of `z`, which the subject's first write registered."""
    return mint_token(
        subject=SUBJECT,
        org=ORG,
        namespaces=["home"],
        roles=["writer"],
        ttl_seconds=300,
        is_service_account=False,
    )


def test_an_admin_is_refused_kind_bench_on_a_registered_namespace_and_nothing_is_written(
    http: TestClient, directory: _Directory
) -> None:
    """Fails when `kind: bench` sent to a registered memory namespace answers 200 or
    writes a row: for a token with admin there, and for the owner a first write named."""
    for namespace, token in (("b", _token(MAP)), ("z", _own_token())):
        r = _post(http, "namespace.register", _body(namespace, kind="bench"), token)
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert (detail["code"], detail["field"], detail["reason"]) == (
            "VALIDATION_FAILED",
            "kind",
            "bench_on_registered",
        ), detail
        assert directory.written == []
    # The admin is still served: a call that sends no kind writes the row.
    r = _post(http, "namespace.register", _body("b"))
    assert r.status_code == 200, r.text
    assert directory.names() == [("loom.namespaces", "b")]


def test_kind_bench_on_a_soft_deleted_namespace_is_refused_and_nothing_is_written(
    http: TestClient, directory: _Directory
) -> None:
    """Fails when `kind: bench` sent with `active: true` to a soft-deleted memory
    namespace answers 200 or writes a row."""
    directory.rows["b"] = _registered("b", active=False)
    r = _post(http, "namespace.register", _body("b", kind="bench", active=True), _token(MAP))
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["reason"] == "bench_on_registered", r.text
    assert directory.written == []


def test_a_caller_the_gate_does_not_admit_gets_its_refusal_first(
    http: TestClient, directory: _Directory
) -> None:
    """Fails when a caller without admin on the registered namespace is answered the
    kind's 422, which names a stored kind, in place of the gate's 403."""
    r = _post(http, "namespace.register", _body("a", kind="bench"))
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "reason" not in r.json()["detail"]
    assert directory.written == []


def test_a_bench_traffic_class_sent_to_a_registered_namespace_writes_its_stored_kind(
    http: TestClient, directory: _Directory
) -> None:
    """Fails when a `traffic_class` of `bench` sent with no kind to a registered memory
    namespace writes a row of another kind, a new birth date or no class tag."""
    r = _post(http, "namespace.register", _body("b", traffic_class="bench"))
    assert r.status_code == 200, r.text
    ((table, (row,)),) = directory.written
    assert table == "loom.namespaces"
    assert (row["namespace"], row["kind"], row["created_at"]) == ("b", "memory", REGISTERED)
    assert _class_tags(row) == ["traffic_class:bench"]


def test_a_dry_run_of_kind_bench_on_a_registered_namespace_answers_its_preview(
    http: TestClient, directory: _Directory
) -> None:
    """A dry run builds no row: it answers its preview and writes nothing."""
    r = _post(http, "namespace.register", _body("b", kind="bench", dry_run=True))
    assert r.status_code == 200, r.text
    assert r.json()["registered"] is False
    assert directory.written == []


def _over_mcp(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], *, loom_op: bool
) -> dict[str, Any]:
    """The result of `namespace.register` called over MCP by a platform admin, by the
    op's tool name or through `loom_op`."""
    serve_probe(monkeypatch)
    root = AuthInfo(
        subject="root",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    params: dict[str, Any] = {"name": OP.mcp_tool_name, "arguments": arguments}
    if loom_op:
        wrapped = {"name": "loom_op", "arguments": {"op": OP.name, "arguments": arguments}}
        req = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": wrapped}
        rewritten, early = mcp_op.route(req, toolset=None, auth=root)
        assert early is None, early
        params = rewritten["params"]
    out = asyncio.run(mcp_call._call_tool(1, params, auth=root, toolset=None))
    result: dict[str, Any] = out["result"]
    return result


@pytest.mark.parametrize("loom_op", [False, True], ids=["tool", "loom_op"])
def test_the_same_call_over_mcp_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory, loom_op: bool
) -> None:
    """Fails when `kind: bench` sent over MCP to a registered memory namespace, by the
    op's tool name or through `loom_op`, is not the error result `VALIDATION_FAILED`,
    or writes a row. The caller is a platform admin, whom the handler's own check admits."""
    result = _over_mcp(monkeypatch, _body("b", kind="bench"), loom_op=loom_op)
    assert result["isError"] is True, result
    shown = result["structuredContent"]
    assert (shown["code"], shown["reason"]) == ("VALIDATION_FAILED", "bench_on_registered"), shown
    assert directory.written == []


@pytest.mark.parametrize(
    ("namespace", "call", "kind"),
    [
        ("team", {"kind": "bench"}, "bench"),
        ("team", {"traffic_class": "bench"}, "bench"),
        ("bench-team", {}, "bench"),
        ("team", {}, "memory"),
        # The kind sent wins over the class: a harness that keeps its namespaces.
        ("team", {"kind": "memory", "traffic_class": "bench"}, "memory"),
        ("bench-team", {"kind": "memory"}, "memory"),
        ("team", {"kind": "code"}, "code"),
    ],
)
def test_a_new_name_takes_the_kind_sent_then_the_class_then_the_name(
    namespace: str, call: dict[str, Any], kind: str
) -> None:
    assert _row(None, namespace=namespace, **call)["kind"] == kind


@pytest.mark.parametrize(
    ("call", "kind"),
    [
        ({"kind": "bench"}, "bench"),
        ({}, "bench"),
        ({"traffic_class": "bench"}, "bench"),
        ({"traffic_class": "production"}, "bench"),
        # The call that keeps a throwaway namespace.
        ({"kind": "memory"}, "memory"),
    ],
)
def test_a_registered_bench_namespace_keeps_its_kind_until_another_is_sent(
    call: dict[str, Any], kind: str
) -> None:
    assert _row({"kind": "bench"}, **call)["kind"] == kind


@pytest.mark.parametrize("stored", ["memory", "code", "collection", "tracker"])
def test_a_registered_namespace_keeps_its_kind_whatever_its_name(stored: str) -> None:
    """Fails when a call that sends no kind to a registered namespace under a bench
    prefix writes another kind than the stored one."""
    assert _row({"kind": stored}, namespace="bench-team")["kind"] == stored
    assert _row({"kind": stored}, namespace="bench-team", description="changed")["kind"] == stored
    # Another kind sent replaces the stored one.
    assert _row({"kind": stored}, kind="code")["kind"] == "code"


def test_an_empty_stored_kind_reads_as_memory() -> None:
    """Fails when a registered row whose stored kind is empty is classified by its name:
    every reader of the row reads it as a memory namespace."""
    assert _row({"kind": ""}, namespace="bench-team")["kind"] == "memory"
    assert _row({}, namespace="bench-team", traffic_class="bench")["kind"] == "memory"


# ---- a name with no registry row that holds rows ----


@dataclass
class _Census:
    """What the in-use census was asked: the namespace and the keywords sent, less `ch`.
    With `unreadable`, the read that leaves out a request's own rows raises."""

    asks: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    unreadable: bool = False

    def less_own_rows(self) -> list[str]:
        """The namespaces read with `skip_request_traces`: the builder's read."""
        return [namespace for namespace, sent in self.asks if sent.get("skip_request_traces")]


@pytest.fixture
def census(monkeypatch: pytest.MonkeyPatch, directory: _Directory) -> _Census:
    """The census the gate and the builder read: the registered names hold rows, and so do
    `held` and `bench-held`, which have no registry row."""
    seen = _Census()

    class _Names:
        async def in_use(self, org: str, namespace: str, **sent: Any) -> bool:
            sent.pop("ch", None)
            seen.asks.append((namespace, sent))
            if seen.unreadable and sent.get("skip_request_traces"):
                raise BackendUnavailableError("the census could not be read")
            return org == ORG and (namespace in directory.rows or namespace in (HELD, BENCH_HELD))

    monkeypatch.setattr("server.auth.directory.directory", _Names)
    return seen


def _admin_of(*namespaces: str) -> str:
    """The cases' token with admin on each of `namespaces` too."""
    return _token({**MAP, **dict.fromkeys(namespaces, "admin")})


def test_a_name_that_holds_rows_refuses_kind_bench() -> None:
    """Fails when the builder answers a row for `kind: bench` sent to a name outside the
    bench prefixes that has no registry row and holds rows."""
    with pytest.raises(ValidationError) as refused:
        _row(None, kind="bench", holds_rows=True)
    detail = refused.value.to_detail()
    assert (detail["code"], detail["field"], detail["reason"]) == (
        "VALIDATION_FAILED",
        "kind",
        "bench_on_in_use",
    )
    # The text names the namespace, and what to send.
    assert "'team'" in detail["message"]
    assert "leave kind out to register it as a memory namespace" in detail["message"]
    assert "register a new name as bench" in detail["message"]


def test_a_bench_traffic_class_leaves_the_kind_of_a_name_that_holds_rows_to_its_name() -> None:
    """Fails when a `traffic_class` of `bench` sent with no kind to a name outside the
    bench prefixes that holds rows writes kind `bench`, or no class tag."""
    row = _row(None, traffic_class="bench", holds_rows=True)
    assert row["kind"] == "memory"
    assert _class_tags(row) == ["traffic_class:bench"]


def test_an_admin_is_refused_kind_bench_on_a_name_that_holds_rows_and_nothing_is_written(
    http: TestClient, directory: _Directory, census: _Census
) -> None:
    """Fails when `kind: bench` sent by a token with admin on a name that holds rows and
    has no registry row answers 200 or writes a row, or when the builder's read counts
    the rows the request wrote about itself."""
    r = _post(http, "namespace.register", _body(HELD, kind="bench"), _admin_of(HELD))
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["field"], detail["reason"]) == (
        "VALIDATION_FAILED",
        "kind",
        "bench_on_in_use",
    ), detail
    assert directory.written == []
    assert census.asks == [(HELD, {"skip_request_traces": True})]
    # The admin is still served: a call that sends no kind writes the row and the grant.
    r = _post(http, "namespace.register", _body(HELD), _admin_of(HELD))
    assert r.status_code == 200, r.text
    assert directory.names() == [("loom.namespaces", HELD), ("loom.namespace_grants", HELD)]


def test_a_bench_traffic_class_sent_to_a_name_that_holds_rows_registers_a_memory_namespace(
    http: TestClient, directory: _Directory, census: _Census
) -> None:
    """Fails when a `traffic_class` of `bench` sent with no kind to a name that holds
    rows is refused, or writes a row of kind `bench` or without the class tag."""
    r = _post(http, "namespace.register", _body(HELD, traffic_class="bench"), _admin_of(HELD))
    assert r.status_code == 200, r.text
    assert directory.names() == [("loom.namespaces", HELD), ("loom.namespace_grants", HELD)]
    (_, (row,)), (_, (grant,)) = directory.written
    assert row["kind"] == "memory"
    assert _class_tags(row) == ["traffic_class:bench"]
    assert (grant["subject"], grant["role"]) == (SUBJECT, "admin")


@pytest.mark.parametrize("loom_op", [False, True], ids=["tool", "loom_op"])
def test_the_same_call_over_mcp_refuses_kind_bench_on_a_name_that_holds_rows(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory, census: _Census, loom_op: bool
) -> None:
    """Fails when `kind: bench` sent over MCP to a name that holds rows and has no
    registry row, by the op's tool name or through `loom_op`, is not the error result
    `VALIDATION_FAILED`, or writes a row."""

    async def _plain(org: str, namespace: str) -> bool:
        return False

    # A first registration asks the gate, which reads whether the name is restricted.
    monkeypatch.setattr(authz, "may_be_restricted", _plain)
    result = _over_mcp(monkeypatch, _body(HELD, kind="bench"), loom_op=loom_op)
    assert result["isError"] is True, result
    shown = result["structuredContent"]
    assert (shown["code"], shown["reason"]) == ("VALIDATION_FAILED", "bench_on_in_use"), shown
    assert directory.written == []


def test_a_caller_the_gate_does_not_admit_on_a_name_that_holds_rows_gets_its_refusal_first(
    http: TestClient, directory: _Directory, census: _Census
) -> None:
    """Fails when a caller without admin on a name that holds rows is answered the
    kind's 422, which says the name holds rows, in place of the gate's 403, or when the
    builder's read runs for that caller."""
    token = _token({**MAP, HELD: "writer"})
    r = _post(http, "namespace.register", _body(HELD, kind="bench"), token)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "reason" not in r.json()["detail"]
    assert directory.written == []
    assert census.less_own_rows() == []


def test_only_a_bench_ask_of_a_name_outside_the_prefixes_reads_whether_it_holds_rows(
    http: TestClient, directory: _Directory, census: _Census
) -> None:
    """Fails when the builder's read is left out for a first registration that would
    make a name outside the bench prefixes `bench`, or runs for any other call: one that
    asks for no bench kind, one that names a name under a bench prefix, or one that
    names a registered namespace."""
    # A writer's bench ask of a free name: the gate's read, then the builder's.
    writer = _token({**MAP, "fresh": "writer"})
    r = _post(http, "namespace.register", _body("fresh", kind="bench"), writer)
    assert r.status_code == 200, r.text
    assert directory.written[0][1][0]["kind"] == "bench"
    assert census.asks == [("fresh", {}), ("fresh", {"skip_request_traces": True})]

    for namespace, fields, kind in (
        (HELD, {}, "memory"),
        (BENCH_HELD, {}, "bench"),
        ("b", {"traffic_class": "bench"}, "memory"),
    ):
        directory.written.clear()
        census.asks.clear()
        r = _post(http, "namespace.register", _body(namespace, **fields), _admin_of(namespace))
        assert r.status_code == 200, r.text
        assert directory.written[0][0] == "loom.namespaces"
        assert directory.written[0][1][0]["kind"] == kind, namespace
        assert census.less_own_rows() == [], namespace


def test_a_dry_run_of_kind_bench_on_a_name_that_holds_rows_answers_its_preview(
    http: TestClient, directory: _Directory, census: _Census
) -> None:
    """A dry run builds no row: it answers its preview, reads nothing more and writes
    nothing."""
    body = _body(HELD, kind="bench", dry_run=True)
    r = _post(http, "namespace.register", body, _admin_of(HELD))
    assert r.status_code == 200, r.text
    assert r.json()["registered"] is False
    assert directory.written == []
    assert census.less_own_rows() == []


def test_a_census_that_cannot_be_read_writes_nothing(
    http: TestClient, directory: _Directory, census: _Census
) -> None:
    """Fails when a first registration that would make a name outside the bench prefixes
    `bench` writes a row while the census of the name cannot be read."""
    census.unreadable = True
    for fields in ({"kind": "bench"}, {"traffic_class": "bench"}):
        r = _post(http, "namespace.register", _body(HELD, **fields), _admin_of(HELD))
        assert r.status_code == 503, r.text
        assert r.json()["detail"]["code"] == "BACKEND_UNAVAILABLE"
        assert directory.written == []


@pytest.mark.parametrize(
    ("namespace", "call", "kind"),
    [
        # Under a bench prefix the name's kind is `bench`, whatever it holds.
        ("bench-team", {}, "bench"),
        ("bench-team", {"kind": "bench"}, "bench"),
        ("bench-team", {"traffic_class": "bench"}, "bench"),
        ("bench-team", {"kind": "memory"}, "memory"),
        # Outside the prefixes every kind but `bench` is written as sent.
        ("team", {}, "memory"),
        ("team", {"kind": "memory"}, "memory"),
        ("team", {"kind": "code"}, "code"),
        ("team", {"kind": "memory", "traffic_class": "bench"}, "memory"),
    ],
)
def test_a_name_that_holds_rows_takes_bench_from_its_name_only(
    namespace: str, call: dict[str, Any], kind: str
) -> None:
    assert _row(None, namespace=namespace, holds_rows=True, **call)["kind"] == kind
