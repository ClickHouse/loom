"""The kind `namespace.register` writes on a registry row. A new name takes the kind the
call sends; with none sent, `bench` for a `traffic_class` of `bench`, else the name's. A
registered namespace keeps its stored kind when the call sends none, a bench traffic
class included, and refuses `kind: bench` over another kind with 422 `VALIDATION_FAILED`
(`reason` `bench_on_registered`), writing nothing. The route cases go through the HTTP
router and its gate, and the MCP case through the tool call, over a stand-in registry."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.transport.mcp_call as mcp_call
from server.auth.jwt import AuthInfo, mint_token
from server.core.errors import ValidationError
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


def _row(existing: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
    """The row a register writes over `existing`, a stored row's columns or None for a
    new name."""
    inp = NamespaceRegisterInput(org="org-a", **{"namespace": "team", "owner_email": "ci", **kw})
    stored = None if existing is None else {"conversation_logging_enabled": False, **existing}
    return h.registry_row(inp, stored, NOW)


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


@pytest.mark.parametrize("loom_op", [False, True], ids=["tool", "loom_op"])
def test_the_same_call_over_mcp_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory, loom_op: bool
) -> None:
    """Fails when `kind: bench` sent over MCP to a registered memory namespace, by the
    op's tool name or through `loom_op`, is not the error result `VALIDATION_FAILED`,
    or writes a row. The caller is a platform admin, whom the handler's own check admits."""
    serve_probe(monkeypatch)
    root = AuthInfo(
        subject="root",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    params: dict[str, Any] = {"name": OP.mcp_tool_name, "arguments": _body("b", kind="bench")}
    if loom_op:
        wrapped = {
            "name": "loom_op",
            "arguments": {"op": OP.name, "arguments": params["arguments"]},
        }
        req = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": wrapped}
        rewritten, early = mcp_op.route(req, toolset=None, auth=root)
        assert early is None, early
        params = rewritten["params"]
    out = asyncio.run(mcp_call._call_tool(1, params, auth=root, toolset=None))
    result = out["result"]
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
