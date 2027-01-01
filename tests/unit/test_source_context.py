"""Work for a registered source books to it. A sync turn tags its statements
`worker.<name>.turn st_<32 hex> <call tag>` and writes one worker row of that operation
under that turn id and call tag with the source in `args['source_id']`, whatever it spent,
holding its own spend alone; a mirror's turn writes none. A request that proved a source
carries it on its own row, and an MCP call starts with no source. `cost.summary` joins the
query-log CPU to the rows by the call tag."""

from __future__ import annotations

import contextvars
import re
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch, source_context
from server.insights.api.models_reads import AuditReadsInput
from server.knowledge.app import source_sync
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.memory.api.models_crud import MemoryGetInput
from server.observability import cost_accumulator, ledger
from server.observability.event_args import project_args
from server.observability.events import AgentEvent
from server.transport._common import begin_call
from server.workers.cost_event import emit_worker_cost_event_for

ORG, NS = "acme", "team-a"
SOURCE_ID = "5f0c1d2e-0000-4000-8000-000000000001"
OTHER_SOURCE_ID = "5f0c1d2e-0000-4000-8000-000000000002"
IDENTITY = {"org": ORG, "namespace": NS, "agent": "agent-a", "user_id": "-", "session_id": "-"}
TURN_ID = re.compile(r"st_[0-9a-f]{32}")
CALL_TAG = re.compile(r"[0-9a-f]{32}")


@pytest.fixture
def worker_rows(monkeypatch: pytest.MonkeyPatch) -> list[AgentEvent]:
    rows: list[AgentEvent] = []
    monkeypatch.setattr(
        "server.observability.events.get_emitter", lambda: SimpleNamespace(emit=rows.append)
    )
    return rows


@pytest.fixture
def request_rows(monkeypatch: pytest.MonkeyPatch) -> list[AgentEvent]:
    rows: list[AgentEvent] = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=rows.append))
    return rows


def _isolated(fn: Any) -> Any:
    """`fn()` in a context of its own, so a note never reaches another test."""
    return contextvars.copy_context().run(fn)


def _request_row(**raw_args: Any) -> None:
    ledger.emit_agent_event(
        op_name="knowledge.source_worker.turn",
        identity=IDENTITY,
        request_id="req-1",
        latency_ms=1,
        success=True,
        error_code="",
        raw_args=raw_args,
    )


def test_a_turn_tags_its_statements_with_the_operation_and_its_own_id() -> None:
    def turn() -> tuple[str, str, source_context.SourceTurn]:
        with source_context.for_source(SOURCE_ID, operation="worker.knowledge_source_sync") as t:
            assert source_context.current() == t
            return ch.current_query_tag(), source_context.ledger_args()["source_id"], t

    tag, booked, t = _isolated(turn)
    assert TURN_ID.fullmatch(t.turn_id)
    assert t.turn_id.startswith(source_context.TURN_ID_PREFIX)
    assert CALL_TAG.fullmatch(t.call_tag)
    assert tag == f"worker.knowledge_source_sync {t.turn_id} {t.call_tag}"
    assert booked == SOURCE_ID
    assert source_context.current() is None


def test_a_worker_row_inside_a_turn_carries_the_turn_id_and_the_source(
    worker_rows: list[AgentEvent],
) -> None:
    def turn() -> source_context.SourceTurn:
        with source_context.for_source(SOURCE_ID, operation="worker.knowledge_source_sync") as t:
            cost_accumulator.begin_op().add_embed("text-embedding-3-small", 500)
            emit_worker_cost_event_for(
                org=ORG,
                namespace=NS,
                operation="worker.knowledge_source_sync",
                started=time.monotonic(),
            )
            return t

    t = _isolated(turn)
    (row,) = worker_rows
    assert (row.kind, row.request_id, row.args["source_id"]) == ("worker", t.turn_id, SOURCE_ID)
    assert row.call_tag == t.call_tag
    assert row.embedding_tokens == 500


def test_a_worker_row_outside_a_turn_names_no_source(worker_rows: list[AgentEvent]) -> None:
    def work() -> None:
        cost_accumulator.begin_op().add_embed("text-embedding-3-small", 500)
        emit_worker_cost_event_for(
            org=ORG, namespace=NS, operation="worker.code_ingest", started=time.monotonic()
        )

    _isolated(work)
    (row,) = worker_rows
    assert (row.request_id, row.call_tag) == ("", "")
    assert "source_id" not in row.args


def test_a_sync_turn_writes_one_row_with_its_source_and_turn_id_when_it_spent_nothing(
    worker_rows: list[AgentEvent],
) -> None:
    src = KnowledgeSource(org=ORG, namespace=NS, name="docs", kind="notion", source_id=SOURCE_ID)

    def turn() -> tuple[source_context.SourceTurn, str]:
        with source_sync._turn_row(src, source_sync.WORKER):
            t = source_context.current()
            assert t is not None
            return t, ch.current_query_tag()

    t, tag = _isolated(turn)
    (row,) = worker_rows
    # An operation of its own: the mining calls' share of the cap does not read it.
    operation = "worker.knowledge_source_sync.turn"
    assert (row.org, row.namespace, row.operation) == (ORG, NS, operation)
    assert (row.request_id, row.call_tag, row.args["source_id"]) == (
        t.turn_id,
        t.call_tag,
        SOURCE_ID,
    )
    assert tag == f"{operation} {t.turn_id} {t.call_tag}"
    assert (row.upstream_cost_usd, row.embedding_tokens, row.llm_calls) == (0.0, 0, 0)


def test_a_sync_turn_row_holds_its_own_spend_and_leaves_the_enclosing_spend_alone(
    worker_rows: list[AgentEvent],
) -> None:
    src = KnowledgeSource(org=ORG, namespace=NS, name="chat", kind="slack", source_id=SOURCE_ID)

    def turn() -> int:
        outer = cost_accumulator.begin_op()
        outer.add_embed("text-embedding-3-small", 100)
        with source_sync._turn_row(src, source_sync.WORKER):
            inner = cost_accumulator.current()
            assert inner is not None and inner is not outer
            inner.add_embed("text-embedding-3-small", 700)
        return outer.embed_tokens

    assert _isolated(turn) == 100
    (row,) = worker_rows
    assert row.embedding_tokens == 700


def test_a_mirrored_sources_turn_writes_no_row_and_names_no_source(
    worker_rows: list[AgentEvent],
) -> None:
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="drive",
        kind="gdrive",
        source_id=SOURCE_ID,
        credential_mode="shared",
        access=MIRRORED_ACCESS,
    )

    def turn() -> source_context.SourceTurn | None:
        with source_sync._turn_row(src, source_sync.WORKER):
            return source_context.current()

    assert _isolated(turn) is None
    assert worker_rows == []


def test_a_request_that_proved_a_source_carries_it_and_an_mcp_call_starts_with_none(
    request_rows: list[AgentEvent],
) -> None:
    """Fails when the row of a request that proved a source names another source than
    that one, whatever its arguments name; or when the row of a request that proved none
    names one, with or without a `source_id` argument."""

    def calls() -> None:
        source_context.note(SOURCE_ID)
        _request_row()
        # The entry is the source the request proved, whatever its arguments name.
        _request_row(source_id=OTHER_SOURCE_ID)
        begin_call()
        _request_row()
        _request_row(source_id=OTHER_SOURCE_ID)

    _isolated(calls)
    proved, named, next_call, unproved = request_rows
    assert proved.args["source_id"] == SOURCE_ID
    assert named.args["source_id"] == SOURCE_ID
    assert "source_id" not in next_call.args
    assert "source_id" not in unproved.args


def test_a_row_copies_no_source_id_argument() -> None:
    """Fails when the map of a call's arguments holds an entry under `source_id`, for an
    op that declares the field, one that does not, or a name no op has."""
    assert "source_id" in AuditReadsInput.model_fields
    for model in (AuditReadsInput, MemoryGetInput, None):
        assert set(project_args({"source_id": SOURCE_ID}, model)) == {"_sha256"}
