"""The analysis event views' outcome columns as ClickHouse computes them: the views Loom
writes, run on clickhouse-local over the production event tables, read rows built by the
ledger's own projection under a signed scope. A read's `returned_items`, a failed call's
`error_class`, the `bot` behind a call and its `mirror_marked`, and what a marked row
shows of each."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.gates import mixed_version
from server.core.errors import NotFoundError
from server.core.sql_literal import sql_string
from server.insights.domain import analysis as boundary
from server.observability import event_args, sli
from server.observability.events import AgentEvent
from server.observability.ledger import _error_args
from server.observability.store.event_reads import MASKED_EVENT_COLUMNS
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from tests.unit import clickhouse_local

KEY = bytes(range(32))
NAMES = boundary.SettingNames("SQL_")
ORG, NS = "acme", "team"
QUERY_ID = "analysis-event-views-1"
SELECTED = "request_id, returned_items, error_class, bot, success, mirror_marked"
MESSAGE = "memory 'deploy/notes' was not found in this namespace"

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)


def _slo(operation: str) -> str:
    """The `slo_class` a transport writes on a call of `operation`."""
    op = OPERATIONS_BY_NAME[operation]
    return sli.slo_class(operation, writes=not op.read_only, admin=op.required_role >= Role.ADMIN)


def _row(
    request_id: str,
    operation: str,
    *,
    result: dict[str, Any] | None = None,
    error: Exception | None = None,
    marked: bool = False,
    bot: str = "",
) -> dict[str, Any]:
    """A request's ledger row as `emit_agent_event` builds it: its answer projected by
    `event_args.project_result`, its error by the ledger's own `_error_args`."""
    args = event_args.project_result(result, op_name=operation) if result is not None else {}
    if error is not None:
        args.update(_error_args(error, keep_error_message=True))
    row = AgentEvent(
        ts=datetime.now(UTC),
        org=ORG,
        namespace=NS,
        agent="reader",
        user_id="-",
        session_id="-",
        operation=operation,
        request_id=request_id,
        latency_ms=5,
        success=error is None,
        error_code=getattr(error, "code", ""),
        kind="request",
        args=args,
        slo_class=_slo(operation),
        mirror_marked=marked,
        bot=bot,
    ).to_row()
    # The column's default stamps it: JSON carries no DateTime64 the table parses alike.
    del row["ts"]
    # No call is bound here, so the tag is '', which JSON cannot parse as a UUID either.
    del row["call_tag"]
    return row


ORDINARY = [
    _row(
        "search-hits",
        "memory.search",
        result={"results": [{"key": "a"}, {"key": "b"}, {"key": "c"}]},
        bot="helper",
    ),
    _row(
        "bulk-found",
        "memory.bulk_get",
        result={"results": {"a": {}, "b": {}}, "missing": ["c"]},
    ),
    # Two memory hits, a knowledge section that abstained over two and one conversation.
    _row(
        "sectioned",
        "search.query",
        result={
            "memory": {"results": [{}, {}], "abstain": False},
            "knowledge": {"results": [{}, {}], "abstain": True},
            "conversations": {"results": [{}]},
        },
    ),
    # Abstentions that still handed back their evidence.
    _row(
        "search-abstained",
        "memory.search",
        result={"results": [{"key": "a"}, {"key": "b"}], "abstain": True},
    ),
    _row(
        "sectioned-abstained",
        "search.query",
        result={
            "memory": {"results": [{}], "abstain": True},
            "knowledge": {"results": [{}, {}], "abstain": True},
        },
    ),
    _row(
        "docs-found",
        "knowledge.get",
        result={"items": [{"found": True}, {"found": True}, {"found": False}]},
    ),
    _row("get-found", "memory.get", result={"found": True, "key": "a"}),
    _row("get-missed", "memory.get", result={"found": False, "key": "z"}),
    _row("search-empty", "memory.search", result={"results": [], "abstain": True}),
    _row("get-failed", "memory.get", error=NotFoundError(MESSAGE)),
    # A served read whose row records no answer, as an idempotent replay's.
    _row("get-unrecorded", "memory.get"),
    # Ops whose answer's `found` says that their target existed.
    _row("delete-found", "memory.delete", result={"found": True, "key": "a"}),
    _row("retry-found", "knowledge.ingest_retry", result={"found": True}),
]
# Marked requests whose stored map holds what an ordinary row's would: the views mask it.
MARKED = [
    _row(
        "marked-hits",
        "memory.search",
        result={"results": [{"key": "a"}, {"key": "b"}]},
        marked=True,
        bot="helper",
    ),
    _row("marked-failed", "memory.get", error=NotFoundError(MESSAGE), marked=True, bot="helper"),
]


@pytest.fixture(scope="module")
def events(tmp_path_factory: pytest.TempPathFactory) -> clickhouse_local.KeptCH:
    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("needs the clickhouse binary")
    path: Path = tmp_path_factory.mktemp("analysis-event-views")
    ch = clickhouse_local.KeptCH(
        path, clickhouse_local.ddl("agent_events"), clickhouse_local.ddl("agent_events_private")
    )
    # A view's DDL reads the scope settings, as `store.write_entities` sends them.
    provisioning = boundary.provisioning_settings(NAMES)
    ch.create(
        *(f"SET {name} = {sql_string(str(value))}" for name, value in provisioning.items()),
        *boundary.event_views_sql("`loom`", NAMES, KEY, MASKED_EVENT_COLUMNS),
    )
    _insert(ch, "agent_events", ORDINARY)
    _insert(ch, "agent_events_private", MARKED)
    return ch


def _insert(ch: clickhouse_local.KeptCH, table: str, rows: list[dict[str, Any]]) -> None:
    """`rows` in one statement, read in the table's own types: an inferred structure
    would read `args` as a Nullable tuple, which no Map column takes."""
    types = {
        r["name"]: r["type"]
        for r in asyncio.run(
            ch.query_all(
                "SELECT name, type FROM system.columns "
                f"WHERE database = 'loom' AND table = {sql_string(table)}"
            )
        )
    }
    cols = ", ".join(rows[0])
    structure = sql_string(", ".join(f"{c} {types[c]}" for c in rows[0]))
    data = "\n".join(json.dumps(r) for r in rows)
    asyncio.run(
        ch.execute(
            f"INSERT INTO loom.{table} ({cols}) "
            f"SELECT {cols} FROM format(JSONEachRow, {structure}, $${data}$$)"
        )
    )


def _read(ch: clickhouse_local.KeptCH, sql: str) -> list[dict[str, Any]]:
    """`sql`'s rows under the signed scope of (ORG, NS), as `insights.query` sends it."""
    scope = boundary.scope_settings(NAMES, KEY, ORG, [NS], int(time.time()) + 3600, QUERY_ID)
    query_id = scope.pop("query_id")
    signed = ", ".join(f"{name} = {sql_string(value)}" for name, value in scope.items())
    return asyncio.run(ch.query_all(f"{sql} SETTINGS {signed}", settings={"query_id": query_id}))


def _by_id(ch: clickhouse_local.KeptCH, view: str) -> dict[str, dict[str, Any]]:
    return {r["request_id"]: r for r in _read(ch, f"SELECT {SELECTED} FROM loom.{view}")}


@needs_clickhouse
@pytest.mark.parametrize("view", boundary.EVENT_VIEWS)
def test_the_views_columns_are_the_catalogs(events: clickhouse_local.KeptCH, view: str) -> None:
    described = _read(events, f"DESCRIBE TABLE loom.{view}")
    table = next(t for t in boundary.TABLES if t.name == view)
    assert [(r["name"], r["type"]) for r in described] == [(c.name, c.type) for c in table.columns]


@needs_clickhouse
@pytest.mark.parametrize("view", boundary.EVENT_VIEWS)
def test_a_read_counts_the_items_it_returned(events: clickhouse_local.KeptCH, view: str) -> None:
    rows = _by_id(events, view)
    returned: dict[str, int | None] = {
        "search-hits": 3,
        "bulk-found": 2,
        # Every section's hits, an abstaining section's included.
        "sectioned": 5,
        "search-abstained": 2,
        "sectioned-abstained": 3,
        # The documents a read of several found.
        "docs-found": 2,
        "get-found": 1,
    }
    assert {k: rows[k]["returned_items"] for k in returned} == returned
    assert all(rows[k]["success"] and rows[k]["error_class"] == "" for k in returned)
    assert all(rows[k]["mirror_marked"] == 0 for k in returned)


@needs_clickhouse
@pytest.mark.parametrize("view", boundary.EVENT_VIEWS)
def test_an_empty_read_counts_none(events: clickhouse_local.KeptCH, view: str) -> None:
    rows = _by_id(events, view)
    assert [rows[k]["returned_items"] for k in ("get-missed", "search-empty")] == [0, 0]
    assert [rows[k]["error_class"] for k in ("get-missed", "search-empty")] == ["", ""]
    # A 0 is a served read proven empty, never a row that records no count.
    empty = _read(events, f"SELECT request_id FROM loom.{view} WHERE returned_items = 0")
    assert sorted(r["request_id"] for r in empty) == ["get-missed", "search-empty"]


@needs_clickhouse
@pytest.mark.parametrize("view", boundary.EVENT_VIEWS)
def test_a_served_read_with_no_recorded_answer_counts_null(
    events: clickhouse_local.KeptCH, view: str
) -> None:
    unrecorded = _by_id(events, view)["get-unrecorded"]
    assert unrecorded["success"] is True
    assert unrecorded["returned_items"] is None


@needs_clickhouse
@pytest.mark.parametrize("view", boundary.EVENT_VIEWS)
def test_a_failed_call_shows_its_exception_class_and_never_its_message(
    events: clickhouse_local.KeptCH, view: str
) -> None:
    failed = _by_id(events, view)["get-failed"]
    assert failed == {
        "request_id": "get-failed",
        "returned_items": None,
        "error_class": "NotFoundError",
        "bot": "",
        "success": False,
        "mirror_marked": 0,
    }
    (every,) = _read(events, f"SELECT * FROM loom.{view} WHERE request_id = 'get-failed'")
    assert not any("not found" in str(value) for value in every.values())


@needs_clickhouse
@pytest.mark.parametrize("view", boundary.EVENT_VIEWS)
def test_a_write_or_admin_op_that_found_its_target_counts_null(
    events: clickhouse_local.KeptCH, view: str
) -> None:
    rows = _by_id(events, view)
    assert [_slo("memory.delete"), _slo("knowledge.ingest_retry")] == ["write", "admin"]
    assert [rows[k]["returned_items"] for k in ("delete-found", "retry-found")] == [None, None]


@needs_clickhouse
def test_a_marked_row_shows_its_mark_and_bot_and_no_outcome(
    events: clickhouse_local.KeptCH,
) -> None:
    rows = _by_id(events, boundary.EVENTS_VIEW)
    assert rows["search-hits"]["bot"] == "helper"
    for request_id in ("marked-hits", "marked-failed"):
        assert rows[request_id] == {
            "request_id": request_id,
            "returned_items": None,
            "error_class": "",
            "bot": "helper",
            "success": False,
            "mirror_marked": 1,
        }
    # Masked before a predicate on the derived columns runs.
    outcome = "returned_items > 0 OR error_class != ''"
    found = _read(events, f"SELECT request_id FROM loom.{boundary.EVENTS_VIEW} WHERE {outcome}")
    assert sorted(r["request_id"] for r in found) == [
        "bulk-found",
        "docs-found",
        "get-failed",
        "get-found",
        "search-abstained",
        "search-hits",
        "sectioned",
        "sectioned-abstained",
    ]
    uncounted = "returned_items IS NULL"
    found = _read(events, f"SELECT request_id FROM loom.{boundary.EVENTS_VIEW} WHERE {uncounted}")
    assert sorted(r["request_id"] for r in found) == [
        "delete-found",
        "get-failed",
        "get-unrecorded",
        "marked-failed",
        "marked-hits",
        "retry-found",
    ]
    assert not {"marked-hits", "marked-failed"} & set(_by_id(events, boundary.ORDINARY_EVENTS_VIEW))


def _records_a_count(operation: str) -> bool:
    """Whether a call of `operation` can answer with a key `returned_items` reads
    (`event_args.project_result`): `out_found` of a top-level `found`, `out_found_n` of a
    bulk read's `results` and `missing`, or `out_served_n` of the lists
    `event_args.SERVED_LISTS` names for it."""
    model = OPERATIONS_BY_NAME[operation].output_model
    fields = set(model.model_fields) if model is not None else set()
    return (
        "found" in fields
        or {"results", "missing"} <= fields
        or bool(event_args.SERVED_LISTS.get(operation))
    )


def test_a_count_reads_on_exactly_the_read_only_ops_that_record_one() -> None:
    # The views tell a read by its row's SLO class: a write op's `found` counts no item.
    recording = [op for op in ALL_OPERATIONS if _records_a_count(op.name)]
    assert {"memory.get", "memory.bulk_get", "search.query", "memory.delete"} <= {
        op.name for op in recording
    }
    mismatched = [
        op.name for op in recording if (_slo(op.name) in boundary.READ_SLO_CLASSES) != op.read_only
    ]
    assert mismatched == []


@needs_clickhouse
def test_the_gates_stored_read_of_an_ordinary_row_is_what_the_view_answers(
    events: clickhouse_local.KeptCH,
) -> None:
    """The mixed-version gate reads each ordinary event it wrote from loom.agent_events
    itself (`mixed_version.stored_event_columns`) and expects the ordinary view to answer
    that row. On every ordinary row the two reads agree, the columns the view computes
    from the row included."""
    view = next(t for t in boundary.TABLES if t.name == boundary.ORDINARY_EVENTS_VIEW)
    named = ", ".join(f"toString({c.name})" for c in view.columns)
    answered = _read(events, f"SELECT request_id, [{named}] AS row FROM loom.{view.name}")
    stored = mixed_version.stored_event_columns(view)
    read = asyncio.run(
        events.query_all(f"SELECT request_id, [{stored}] AS row FROM loom.agent_events")
    )
    assert len(read) == len(answered) == len(ORDINARY)
    assert {r["request_id"]: r["row"] for r in read} == {
        r["request_id"]: r["row"] for r in answered
    }
