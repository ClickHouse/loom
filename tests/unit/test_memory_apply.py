"""memory.apply — the scope grammar, with the repo stubbed.

Validation: exactly one target, limit required for filter/search, the
action block must be present, agent='*' refused. Execution: dry run lists
would_apply rows and writes nothing; a locked row is a refused row; label
and demote write version rows and mirror; filter SQL pins the identity and
detects truncation.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_apply import MemoryApplyInput
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.apply_ops import handle_memory_apply
from server.memory.store import MemoryRow
from server.settings import settings

_NOW = datetime(2026, 9, 12, 12, 0, 0)
_ID = {"org": "test", "namespace": "personal", "agent": "cursor"}


def _row(key: str, **overrides: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": f"33333333-3333-3333-3333-{abs(hash(key)) % 10**12:012d}",
        "org": "test",
        "namespace": "personal",
        "agent": "cursor",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"v:{key}",
        "confidence": 0.8,
        "version": 100,
        "pinned": False,
        "created_at": _NOW - timedelta(days=3),
        "expires_at": None,
        "tags": ["q3", "infra"],
    }
    base.update(overrides)
    return MemoryRow(**base)


# ---------------------------------------------------------------- validation


def test_target_must_name_exactly_one() -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        MemoryApplyInput(**_ID, target={}, action="delete", reason="r")
    with pytest.raises(ValidationError, match="exactly one"):
        MemoryApplyInput(
            **_ID,
            target={"keys": ["a"], "filter": {"tags_any": ["x"]}},
            action="delete",
            reason="r",
            limit=5,
        )
    with pytest.raises(ValidationError, match="at least one predicate"):
        MemoryApplyInput(**_ID, target={"filter": {}}, action="delete", reason="r", limit=5)


def test_filter_and_search_need_a_limit_and_keys_do_not() -> None:
    with pytest.raises(ValidationError, match="needs `limit`"):
        MemoryApplyInput(
            **_ID, target={"filter": {"tags_any": ["q3"]}}, action="delete", reason="r"
        )
    with pytest.raises(ValidationError, match="needs `limit`"):
        MemoryApplyInput(
            **_ID, target={"search": {"query": "migration"}}, action="delete", reason="r"
        )
    inp = MemoryApplyInput(**_ID, target={"keys": ["a", "b"]}, action="delete", reason="r")
    assert inp.dry_run is True and inp.target.kind == "keys"


def test_action_block_reason_and_wildcard_agent() -> None:
    with pytest.raises(ValidationError, match="needs its `lock` block"):
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="lock", reason="r")
    with pytest.raises(ValidationError, match="exactly one of ttl_seconds"):
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="expire", reason="r", expire={})
    with pytest.raises(ValidationError, match="exactly one of confidence_delta"):
        MemoryApplyInput(
            **_ID,
            target={"keys": ["a"]},
            action="demote",
            reason="r",
            demote={"confidence_delta": -0.1, "confidence_factor": 0.5},
        )
    with pytest.raises(ValidationError):
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="delete", reason="")
    with pytest.raises(ValidationError, match="memory.clear"):
        MemoryApplyInput(
            org="test",
            namespace="personal",
            agent="*",
            target={"keys": ["a"]},
            action="delete",
            reason="r",
        )


@pytest.mark.parametrize(
    ("body", "loc"),
    [
        (
            {
                "target": {"filter": {"key_prefix": "notes/", "protected": False}},
                "action": "expire",
                "expire": {"ttl_seconds": 60},
                "limit": 10,
            },
            ("target", "filter", "protected"),
        ),
        (
            {"target": {"filter": {"protected": False}}, "action": "delete", "limit": 10},
            ("target", "filter", "protected"),
        ),
        (
            {
                "target": {"filter": {"key_prefix": "notes/", "tag_any": ["stale"]}},
                "action": "delete",
                "limit": 10,
            },
            ("target", "filter", "tag_any"),
        ),
        (
            {
                "target": {"search": {"query": "notes", "min_similarity": 0.9}},
                "action": "delete",
                "limit": 10,
            },
            ("target", "search", "min_similarity"),
        ),
        ({"target": {"keys": ["a"], "extra": True}, "action": "delete"}, ("target", "extra")),
        (
            {
                "target": {"keys": ["a"]},
                "action": "expire",
                "expire": {"ttl_seconds": 60, "extra": True},
            },
            ("expire", "extra"),
        ),
        (
            {
                "target": {"keys": ["a"]},
                "action": "lock",
                "lock": {"mode": "read_only", "extra": True},
            },
            ("lock", "extra"),
        ),
        (
            {
                "target": {"keys": ["a"]},
                "action": "label",
                "label": {"tags": ["keep"], "op": "remove"},
            },
            ("label", "op"),
        ),
        (
            {
                "target": {"keys": ["a"]},
                "action": "demote",
                "demote": {"confidence_factor": 0.5, "extra": True},
            },
            ("demote", "extra"),
        ),
    ],
)
def test_nested_objects_refuse_unknown_keys(body: dict[str, Any], loc: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError) as ei:
        MemoryApplyInput(**_ID, reason="r", **body)
    assert any(e["type"] == "extra_forbidden" and e["loc"] == loc for e in ei.value.errors())


_NARROWING = ("pinned", "verified", "has_files")


@pytest.mark.parametrize(
    "predicates",
    [*({name: value} for name in _NARROWING for value in (True, False)), dict.fromkeys(_NARROWING)],
    ids=str,
)
def test_a_protected_predicate_alone_is_not_a_filter(predicates: dict[str, Any]) -> None:
    """`pinned`, `verified` and `has_files` only narrow: a filter of them alone would
    select every row of the identity that carries, or lacks, a mark."""
    predicates = {name: False if value is None else value for name, value in predicates.items()}
    with pytest.raises(ValidationError, match="at least one predicate that selects"):
        MemoryApplyInput(**_ID, target={"filter": predicates}, action="delete", reason="r", limit=5)
    # Beside a selecting predicate each is accepted, and left out it is not tested.
    given = MemoryApplyInput(
        **_ID,
        target={"filter": {"tags_any": ["q3"], **predicates}},
        action="delete",
        reason="r",
        limit=5,
    ).target.filter
    assert given is not None
    assert {name: getattr(given, name) for name in _NARROWING} == {
        name: predicates.get(name) for name in _NARROWING
    }


def test_an_unknown_predicate_is_refused() -> None:
    """A filter key this build does not know is refused, never ignored: a build without
    the narrowing predicates must not write to the rows `pinned: false` leaves out."""
    with pytest.raises(ValidationError) as ei:
        MemoryApplyInput(
            **_ID,
            target={"filter": {"tags_any": ["q3"], "protected": False}},
            action="delete",
            reason="r",
            limit=5,
        )
    assert [(e["type"], e["loc"]) for e in ei.value.errors()] == [
        ("extra_forbidden", ("target", "filter", "protected"))
    ]


@pytest.mark.parametrize("dry_run", [True, False])
def test_unknown_nested_key_is_refused_over_http_and_mcp_before_handler(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    import asyncio
    import dataclasses

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.transport.mcp_call as mcp_call
    from server.memory.api.models_apply import MemoryApplyOutput
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)

    http_calls: list[Any] = []
    mcp_calls: list[Any] = []

    async def _stub_out(calls: list[Any], inp: Any) -> MemoryApplyOutput:
        calls.append(inp)
        return MemoryApplyOutput(action=inp.action, dry_run=inp.dry_run, target=inp.target.kind)

    op = dataclasses.replace(
        OPERATIONS_BY_NAME["memory.apply"],
        handler=lambda inp: _stub_out(http_calls, inp),
    )
    app = FastAPI()
    app.add_api_route("/v1/memory.apply", http_mod._make_endpoint(op), methods=["POST"])
    client = TestClient(app)

    tool = "loom_memory_apply"
    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME,
        tool,
        dataclasses.replace(
            mcp_call.TOOLS_BY_NAME[tool],
            handler=lambda inp: _stub_out(mcp_calls, inp),
        ),
    )

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return dict(_ID)

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)

    body = {
        **_ID,
        "action": "expire",
        "reason": "expire stale notes",
        "limit": 100,
        "dry_run": dry_run,
        "expire": {"ttl_seconds": 86400},
        "target": {"filter": {"key_prefix": "notes/", "protected": False}},
    }

    resp = client.post("/v1/memory.apply", json=body)
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and http_calls == []
    assert any(
        e["type"] == "extra_forbidden" and e["loc"] == ["target", "filter", "protected"]
        for e in detail["errors"]
    )

    result = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": dict(body)}, auth=None)
    )["result"]
    assert result["isError"] is True and mcp_calls == []
    assert result["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert "target.filter.protected" in result["content"][0]["text"]
    assert "example" not in result["structuredContent"]
    assert any(
        e["type"] == "extra_forbidden" and e["loc"] == ["target", "filter", "protected"]
        for e in result["structuredContent"]["errors"]
    )

    top_unknown = {
        **_ID,
        "action": "expire",
        "reason": "expire stale notes",
        "dry_run": dry_run,
        "expire": {"ttl_seconds": 86400},
        "target": {"keys": ["notes/a"]},
        "pinned": False,
    }
    served = client.post("/v1/memory.apply", json=top_unknown)
    assert served.status_code == 200 and served.json()["ignored_args"] == ["pinned"]
    assert len(http_calls) == 1

    top_typo = {k: v for k, v in top_unknown.items() if k != "pinned"} | {"dryrun": True}
    refused = client.post("/v1/memory.apply", json=top_typo)
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "UNKNOWN_ARGUMENT"
    assert len(http_calls) == 1


# ---------------------------------------------------------------- execution


class _CH:
    def __init__(self, filter_rows: list[dict[str, Any]] | None = None) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.executes: list[tuple[str, dict[str, Any]]] = []
        self.query_alls: list[tuple[str, dict[str, Any]]] = []
        self.filter_rows = filter_rows or []
        self.heads = {}

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        self.executes.append((sql, params or {}))

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.query_alls.append((sql, params or {}))
        if "FROM loom.memory_refusals" in sql:
            return []
        if "FROM loom.memory FINAL" in sql and "keys" in (params or {}):
            return [self.heads[key] for key in params["keys"] if key in self.heads]
        return self.filter_rows

    async def query_one(self, *_: Any, **__: Any) -> dict[str, Any] | None:
        return None


def _stub(monkeypatch: pytest.MonkeyPatch, rows_by_key: dict[str, MemoryRow], ch: _CH) -> None:
    from server.memory.store.rows import build_memory_version_row, identity_key

    ch.heads = {identity_key(row): build_memory_version_row(row) for row in rows_by_key.values()}
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.handlers.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.stack.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.restore.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.write.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.update.get_client", lambda: ch)
    monkeypatch.setattr("server.memory.app.lock.get_client", lambda: ch)

    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return rows_by_key.get(key)

    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)


@pytest.mark.asyncio
async def test_dry_run_lists_rows_and_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    _stub(
        monkeypatch, {"a": _row("a"), "b": _row("b", lock_mode="read_only", lock_reason="hold")}, ch
    )
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"keys": ["a", "b", "missing", "a"]}, action="delete", reason="stale"
        )
    )
    assert out.matched == 2 and out.would_apply == 1 and out.refused == 1 and out.applied == 0
    by = {r.memory_key: r for r in out.rows}
    assert by["a"].status == "would_apply"
    assert by["b"].status == "refused" and "locked read_only" in by["b"].detail
    assert ch.inserts == []


_SHA, _EARLIER = "a" * 64, "b" * 64


@pytest.mark.parametrize(
    ("columns", "verified"),
    [
        ({"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": _SHA}, True),
        ({"verified_by": "process:ci", "verified_sha256": _SHA, "content_sha256": _SHA}, True),
        # attested for an earlier content
        ({"verified_by": "human:bob", "verified_sha256": _EARLIER, "content_sha256": _SHA}, False),
        # an actor and no attested hash
        ({"verified_by": "human:bob", "verified_sha256": "", "content_sha256": _SHA}, False),
        # the stored hash is unset
        ({"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": ""}, False),
        ({"verified_by": "human:bob", "verified_sha256": "0", "content_sha256": "0"}, False),
        ({"content_sha256": _SHA}, False),
    ],
)
def test_verified_is_an_attestation_of_the_current_content(
    columns: dict[str, str], verified: bool
) -> None:
    from server.memory.app import apply

    assert apply._marks(_row("k", **columns)) == {
        "pinned": False,
        "verified": verified,
        "has_files": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_every_row_carries_its_marks_and_protected_totals_them(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Each row says whether it is pinned, verified or carries file rules, whatever its
    status, and `protected` counts each mark over the rows of the answer."""
    attested = {"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": _SHA}
    rows = {
        "plain": _row("plain"),
        "pinned": _row("pinned", pinned=True),
        "both": _row("both", pinned=True, **attested),
        "files": _row("files", files=["src/*.py"]),
        # refused by its lock, and marked all the same
        "locked": _row("locked", lock_mode="read_only", lock_reason="hold", **attested),
    }
    ch = _CH()
    _stub(monkeypatch, rows, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"keys": list(rows)},
            action="label",
            label={"tags": ["q3"]},  # every row has the tag already: a noop when enforced
            reason="r",
            dry_run=dry_run,
        )
    )
    marks = {r.memory_key: (r.pinned, r.verified, r.has_files) for r in out.rows}
    assert marks == {
        "plain": (False, False, False),
        "pinned": (True, False, False),
        "both": (True, True, False),
        "files": (False, False, True),
        "locked": (False, True, False),
    }
    assert {r.status for r in out.rows} == {"would_apply" if dry_run else "noop"}
    assert out.protected.model_dump() == {"pinned": 2, "verified": 2, "has_files": 1}
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_a_refused_row_carries_its_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    _stub(
        monkeypatch,
        {"a": _row("a", pinned=True, lock_mode="read_only", lock_reason="hold")},
        ch,
    )
    out = await handle_memory_apply(
        MemoryApplyInput(**_ID, target={"keys": ["a"]}, action="delete", reason="stale")
    )
    [row] = out.rows
    assert (row.status, row.pinned, row.verified, row.has_files) == ("refused", True, False, False)
    assert out.protected.model_dump() == {"pinned": 1, "verified": 0, "has_files": 0}


@pytest.mark.asyncio
async def test_enforcing_delete_goes_through_the_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"keys": ["a"]}, action="delete", reason="stale", dry_run=False
        )
    )
    assert out.applied == 1 and out.rows[0].status == "applied" and out.rows[0].version
    table, rows = next((table, rows) for table, rows in ch.inserts if table == "loom.memory")
    assert table == "loom.memory" and rows[0]["tombstoned_at"] is not None
    assert ch.inserts[0][0] == "loom.memory_refusals"


@pytest.mark.asyncio
async def test_a_failed_row_reports_the_error_kind_not_its_text(
    monkeypatch: pytest.MonkeyPatch,
    memory_insert_keeper: Any,
) -> None:
    """An unexpected failure's text (a statement, another row's values) stays in the
    server log; the row names the kind of error only."""

    class _Failing(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise RuntimeError("Code: 62. SELECT value FROM loom.memory WHERE org = 'other'")

    ch = _Failing()
    _stub(monkeypatch, {"a": _row("a")}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"keys": ["a"]}, action="delete", reason="stale", dry_run=False
        )
    )
    (row,) = out.rows
    assert row.status == "failed"
    assert row.detail == "RuntimeError: see the server log, request_id=-"
    assert "loom.memory" not in row.detail
    # An unanswered insert keeps its fence until admitted sends expire.
    memory_insert_keeper.advance(1000)
    # the id an operator looks the traceback up by
    from server.core.logging_config import request_id_var

    bound = request_id_var.set("req-42")
    try:
        out = await handle_memory_apply(
            MemoryApplyInput(
                **_ID, target={"keys": ["a"]}, action="delete", reason="stale", dry_run=False
            )
        )
    finally:
        request_id_var.reset(bound)
    assert out.rows[0].detail == "RuntimeError: see the server log, request_id=req-42"


@pytest.mark.asyncio
async def test_a_typed_refusal_is_a_refused_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.errors import AuthInsufficientError

    class _Refusing(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise AuthInsufficientError("this token may not delete here")

    _stub(monkeypatch, {"a": _row("a")}, _Refusing())
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"keys": ["a"]}, action="delete", reason="stale", dry_run=False
        )
    )
    (row,) = out.rows
    assert (row.status, row.detail) == (
        "refused",
        "AUTH_INSUFFICIENT: this token may not delete here",
    )


@pytest.mark.asyncio
async def test_a_typed_error_keeps_its_code_and_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Loom error's message is written for the caller (a retry hint, say)."""
    from server.core.errors import OverloadedError

    class _Busy(_CH):
        async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
            raise OverloadedError("every connection is busy; retry shortly")

    _stub(monkeypatch, {"a": _row("a")}, _Busy())
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"keys": ["a"]}, action="delete", reason="stale", dry_run=False
        )
    )
    (row,) = out.rows
    assert row.status == "failed"
    assert row.detail == "OVERLOADED: every connection is busy; retry shortly"


@pytest.mark.asyncio
async def test_label_and_demote_write_version_rows_and_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reemits: list[tuple[str, dict[str, Any]]] = []

    async def _reemit(org, ns, agent, user_id, session_id, key, *, ch=None, **overrides):
        reemits.append((key, overrides))
        return 1

    monkeypatch.setattr("server.memory.store.reemit_embedding_rows_for_key", _reemit)
    ch = _CH()
    _stub(monkeypatch, {"a": _row("a"), "b": _row("b", tags=["q3", "done"])}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"keys": ["a", "b"]},
            action="label",
            reason="close q3",
            dry_run=False,
            label={"tags": ["done"], "mode": "add"},
        )
    )
    assert out.applied == 1 and out.noop == 1  # b already carried "done"
    written = ch.inserts[0][1][0]
    assert written["memory_key"] == "a" and written["tags"] == ["q3", "infra", "done"]
    assert ch.executes == []  # No UPDATE on the vector table
    assert reemits == [("a", {"tags": ["q3", "infra", "done"]})]

    ch2 = _CH()
    _stub(
        monkeypatch,
        {"a": _row("a", confidence=0.8), "c": _row("c", lock_mode="read_only", lock_reason="x")},
        ch2,
    )
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"keys": ["a", "c"]},
            action="demote",
            reason="aging",
            dry_run=False,
            demote={"confidence_factor": 0.5},
        )
    )
    assert out.applied == 1 and out.refused == 1  # read_only refuses a value write
    assert ch2.inserts[0][1][0]["confidence"] == 0.4
    assert ch2.executes == []
    assert reemits[-1] == ("a", {"confidence": 0.4})


@pytest.mark.asyncio
async def test_filter_resolution_pins_the_identity_and_reports_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # three raw rows back for limit=2 → truncated
    raw = [
        {
            **_row(k).model_dump(),
            "memory_id": _row(k).memory_id,
            "value": f'"v:{k}"',
            "value_json": "{}",
        }
        for k in ("x", "y", "z")
    ]
    ch = _CH(filter_rows=raw)
    _stub(monkeypatch, {}, ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"filter": {"tags_any": ["q3"], "created_before": _NOW, "confidence_lte": 0.9}},
            action="delete",
            reason="cleanup",
            limit=2,
        )
    )
    assert out.target == "filter" and out.matched == 2 and out.truncated is True
    sql, params = ch.query_alls[0]
    for col in (
        "org = {org:String}",
        "namespace = {ns:String}",
        "agent = {agent:String}",
        "user_id = {uid:String}",
        "session_id = {sid:String}",
    ):
        assert col in sql, col
    assert "hasAny(tags, {tags_any:Array(String)})" in sql and "created_at < {cb:DateTime}" in sql
    assert "confidence <= {cl:Float32}" in sql and params["lim"] == 3
    assert "ALTER" not in sql and "FINAL" in sql
    # No narrowing predicate was given: the statement tests no mark.
    assert "pinned =" not in sql and "verified_by" not in sql.split("WHERE")[1]
    assert "(files)" not in sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("predicates", "clauses"),
    [
        (
            {"pinned": False, "verified": False, "has_files": True},
            ["pinned = 0", "NOT (verified_by != ''", "notEmpty(files)"],
        ),
        (
            {"pinned": True, "verified": True, "has_files": False},
            ["pinned = 1", "AND (verified_by != ''", "empty(files)"],
        ),
    ],
)
async def test_a_narrowing_predicate_adds_a_constant_clause(
    monkeypatch: pytest.MonkeyPatch, predicates: dict[str, bool], clauses: list[str]
) -> None:
    ch = _CH()
    _stub(monkeypatch, {}, ch)
    body = {"target": {"filter": {"tags_any": ["q3"], **predicates}}, "limit": 2}
    await handle_memory_apply(MemoryApplyInput(**_ID, action="delete", reason="cleanup", **body))
    sql, params = ch.query_alls[0]
    where = sql.split("WHERE")[1]
    for clause in clauses:
        assert f"\n          AND {clause}" in where or f" {clause}" in where, clause
    # Each clause is a constant: the statement binds what it bound without them.
    assert set(params) == {"org", "ns", "agent", "uid", "sid", "lim", "tags_any"}


@pytest.mark.asyncio
async def test_search_target_touches_only_the_callers_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The search reads across agents, users and sessions, and every hit's key
    # also exists under the caller's own identity. Only the hit that IS the
    # caller's row may be acted on: never another owner's row, and never a
    # same-key row of the caller's that the search did not match.
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    record = _search_hit("rec", sid="s2")
    record._row_identity = None  # a record names no row: its key is read under the caller
    hits = [
        record,
        _search_hit("rec"),  # the caller's own row of that key, already read once
        # another owner's row of a key the caller holds too
        _search_hit("both", agent="other-agent"),
        _search_hit("both"),
        _search_hit("mine"),
        _search_hit("theirs", agent="other-agent"),
        _search_hit("other_user", uid="u2"),
        _search_hit("other_session", sid="s2"),
    ]

    asked: list[Any] = []

    async def _search(inp: Any) -> Any:
        asked.append(inp)
        return SimpleNamespace(results=hits, top_k_ceiling=0)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    reads: list[tuple[str, str, str, str]] = []

    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        reads.append((identity.agent, identity.user_id, identity.session_id, key))
        return _row(key, agent=identity.agent, user_id=identity.user_id)

    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"search": {"query": "q3"}}, action="delete", reason="r", limit=10
        )
    )
    assert out.matched == 3 and [r.memory_key for r in out.rows] == ["rec", "both", "mine"]
    assert reads == [
        ("cursor", "-", "-", "rec"),
        ("cursor", "-", "-", "both"),
        ("cursor", "-", "-", "mine"),
    ]
    # every session, so a long value's set chunks are found; over-fetched for other owners' rows
    assert (asked[0].session_id, asked[0].top_k) == (None, 33)
    # it reads one row past `limit`, so `truncated` means another row of the caller's exists
    reads.clear()
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"search": {"query": "q3"}}, action="delete", reason="r", limit=1
        )
    )
    assert [r.memory_key for r in out.rows] == ["rec"] and out.truncated is True
    assert reads == [("cursor", "-", "-", "rec"), ("cursor", "-", "-", "both")]
    # with a per-key cap of 1 the window still reaches one past `limit`
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 1)
    asked.clear()
    out = await handle_memory_apply(
        MemoryApplyInput(
            **_ID, target={"search": {"query": "q3"}}, action="delete", reason="r", limit=1
        )
    )
    assert asked[0].top_k == 2 and out.truncated is True


def _search_hit(
    key: str, similarity: float = 0.9, *, agent: str = "cursor", uid: str = "-", sid: str = "-"
) -> Any:
    h = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=key,
        distance=1 - similarity,
        similarity=similarity,
        user_id=uid,
        session_id=sid,
    )
    h._row_identity = (agent, uid, sid)  # as every fact leg stamps it
    return h


async def _apply_search(
    monkeypatch: pytest.MonkeyPatch, hits: list[Any], *, ceiling: int = 0, **search: Any
) -> Any:
    async def _search(_: Any) -> Any:
        return SimpleNamespace(results=hits, top_k_ceiling=ceiling)

    async def _get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow | None:
        return _row(key, agent=identity.agent)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr("server.memory.store.get_by_key", _get_by_key)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    return await handle_memory_apply(
        MemoryApplyInput(
            **_ID,
            target={"search": {"query": "q", **search}},
            action="delete",
            reason="r",
            limit=10,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("other_rows", "ceiling", "truncated"),
    [(32, 0, True), (31, 0, False), (19, 20, True), (18, 20, False)],  # 20: a token's ceiling
)
async def test_a_full_search_window_may_hold_more_of_the_callers_rows(
    monkeypatch: pytest.MonkeyPatch, other_rows: int, ceiling: int, truncated: bool
) -> None:
    # limit 10 asks for 33 hits at the per-key cap of 3, or as many as the ceiling serves;
    # the search does not filter by writer, so a full window says more may match whoever
    # holds its last hits
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    hits = [_search_hit("mine"), *(_search_hit(f"k{i}", agent="x") for i in range(other_rows))]
    out = await _apply_search(monkeypatch, hits, ceiling=ceiling)
    assert [r.memory_key for r in out.rows] == ["mine"] and out.truncated is truncated


@pytest.mark.asyncio
async def test_min_score_is_a_hits_least_similarity(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = [_search_hit(k, sim) for k, sim in (("close", 0.8), ("at", 0.7), ("far", 0.6))]
    out = await _apply_search(monkeypatch, hits, min_score=0.7)
    assert [r.memory_key for r in out.rows] == ["close", "at"]


def test_apply_op_is_a_writer_op_and_audited() -> None:
    from server.operations.base import Role
    from server.operations.registry import ALL_OPERATIONS

    op = {o.name: o for o in ALL_OPERATIONS}["memory.apply"]
    assert op.required_role == Role.WRITER and op.audit


def test_a_newer_head_is_judged_by_the_filter_as_clickhouse_judges_it() -> None:
    """Under Postgres a filter target's newer head is applied to only while it still
    matches, compared as ClickHouse compares the read: `created_at` to the second and
    `confidence` as a Float32."""
    from server.core.numbers import float32
    from server.memory.api.models_apply import ApplyFilter
    from server.memory.app import apply

    # 0.3 as a Float32 is a hair above 0.3: ClickHouse still finds it `<= 0.3`.
    row = _row("k", confidence=float32(0.3), created_at=_NOW.replace(microsecond=400_000))
    assert float32(0.3) > 0.3 and apply._matches(ApplyFilter(confidence_lte=0.3), row)
    # Within the second of `created_after`, as a DateTime compares it.
    assert apply._matches(ApplyFilter(created_after=_NOW.replace(microsecond=900_000)), row)
    assert not apply._matches(ApplyFilter(created_before=_NOW.replace(microsecond=900_000)), row)
    assert not apply._matches(ApplyFilter(tags_all=["q3", "missing"]), row)
    assert apply._matches(ApplyFilter(tags_any=["infra"], key_prefix="k"), row)
    assert not apply._matches(ApplyFilter(memory_type="episodic"), row)
    assert not apply._matches(ApplyFilter(source_trace="elsewhere"), row)


def test_every_filter_field_can_reject_a_newer_head() -> None:
    """Each filter field, set so the row fails it, rejects the row: a field added later
    with no check in `_matches` would apply to heads the ClickHouse read leaves out."""
    from server.memory.api.models_apply import ApplyFilter
    from server.memory.app import apply

    row = _row("k", confidence=0.8, source_trace="t")
    failing = {
        "memory_type": "episodic",
        "tags_any": ["missing"],
        "tags_all": ["q3", "missing"],
        "key_prefix": "other",
        "created_before": _NOW - timedelta(days=30),
        "created_after": _NOW,
        "confidence_lte": 0.5,
        "source_trace": "elsewhere",
        # the row is not pinned, not verified and carries no file rule
        "pinned": True,
        "verified": True,
        "has_files": True,
    }
    assert set(failing) == set(ApplyFilter.model_fields)
    for name, value in failing.items():
        # A narrowing predicate is not a filter alone: it stands beside one the row meets.
        beside = {"key_prefix": "k"} if name in _NARROWING else {}
        assert apply._matches(ApplyFilter(**beside), row) if beside else True
        assert not apply._matches(ApplyFilter(**beside, **{name: value}), row), name


def test_a_narrowing_predicate_of_false_rejects_a_head_that_carries_the_mark() -> None:
    """A head pinned, verified or given file rules after ClickHouse's copy was written is
    left out by the predicate of `false`, and kept by the predicate of `true`."""
    from server.memory.api.models_apply import ApplyFilter
    from server.memory.app import apply

    marked = {
        "pinned": {"pinned": True},
        "verified": {"verified_by": "human:bob", "verified_sha256": _SHA, "content_sha256": _SHA},
        "has_files": {"files": ["src/*.py"]},
    }
    assert set(marked) == set(_NARROWING)
    for name, columns in marked.items():
        row = _row("k", **columns)
        assert not apply._matches(ApplyFilter(key_prefix="k", **{name: False}), row), name
        assert apply._matches(ApplyFilter(key_prefix="k", **{name: True}), row), name
        assert apply._matches(ApplyFilter(key_prefix="k"), row), name
