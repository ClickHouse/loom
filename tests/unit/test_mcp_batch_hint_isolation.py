"""A batched MCP entry's ledger row carries only its own mentor hint, traffic
class, run and consumer.

A JSON-RPC batch runs its entries sequentially in one task, and each of these
lives in a ContextVar the ledger row reads (`out_hint_code`, `traffic_class`,
`run_id`, `consumer`). Left set by a call that succeeded, they would put the
previous entry's values on the next entry's row — a refusal that showed no hint
and never reached the classifier.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from server.auth.context import current_auth, set_current_auth
from server.core.ch import current_query_tag
from server.core.logging_config import request_id_var
from server.core.request_ids import bind_request
from server.identity.domain.read_scope import (
    ReadFilters,
    bind_request_read_filters,
    request_read_filters,
)
from server.llm import cache as llm_cache
from server.observability import consumer, ledger, run_context, traffic_class
from server.transport import mcp, mcp_call, mcp_outcome, mcp_primer
from tests.unit.nesting_transports import IDENT, probe, tool, wire
from tests.unit.principals import principal


def test_a_refused_entry_does_not_record_the_previous_entrys_hint_or_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str]] = []

    def _emit(op_name: str, *a: Any, **k: Any) -> None:
        seen.append(
            (
                k.get("error_code", ""),
                ledger.current_hint_code(),
                traffic_class.current_traffic_class(),
            )
        )

    async def _no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_emit_mcp_event", _emit)

    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", _emit)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)

    async def batch() -> None:
        # What a previous entry's success left behind.
        ledger.set_hint_context("unused_plane")
        traffic_class.set_current_traffic_class("bench", "claim")
        params = {"name": "loom_memory_get", "arguments": {"memory_key": 5}}
        await mcp_call._call_tool(2, params)

    asyncio.run(batch())
    assert seen == [("VALIDATION_FAILED", "", "")]


# The token of the connection that sends the handshake or the primer read, which a
# gateway presents for its subject.
_CALLER = principal(
    subject="alice@example.com",
    org="o",
    namespaces=("ns",),
    service_account=False,
    impersonated_by="sa:gateway",
    token_id="tok-alice",
)
# The principal the earlier entry's call binds. `/mcp` cannot produce this state, since
# every entry of one POST shares one verified token; it stands in for whatever the task
# holds, so a row that took the task's token names the wrong subject.
_EARLIER = principal(subject="sa:earlier", org="o", namespaces=("ns",))
_ENTRIES = {
    "initialize": ({"method": "initialize", "params": {}}, "mcp.initialize"),
    "loom_prompt": ({"method": "prompts/get", "params": {"name": "loom"}}, "prompts.loom"),
    "loom_activate": (
        {"method": "tools/call", "params": {"name": "loom_activate", "arguments": {}}},
        "loom_activate",
    ),
}


@pytest.mark.parametrize("sent", ["alone", "after_a_served_call"])
@pytest.mark.parametrize("entry", sorted(_ENTRIES))
def test_a_connection_row_names_its_own_token_and_no_earlier_entrys_state(
    monkeypatch: pytest.MonkeyPatch, entry: str, sent: str
) -> None:
    """An `initialize` and a primer read (the `loom` prompt, a `loom_activate` tool call)
    write a row of their own, sent alone or after a served call in a batch (MCP forbids
    `initialize` in one, but a client may send it): the connection's token names its
    subject, the party acting for it and its consumer, and it carries none of the call's
    hint, traffic class, run or user. Its read of the caller's defaults runs under none of
    the call's statement tag or request id: an `initialize` reads them under none, and a
    primer read under the request it binds (`_render_primer_and_emit`), the one its row
    names."""
    rows: list[Any] = []
    # The statement tag and the request id each read of the caller's defaults ran under.
    read_under: list[tuple[str, str | None]] = []

    class _Emitter:
        def emit(self, ev: Any) -> None:
            rows.append(ev)

    async def _rendered(*_a: Any, **_k: Any) -> str:
        return "primer"

    async def _no_repository(*_a: Any, **_k: Any) -> tuple[str, str]:
        return "", ""

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        read_under.append((current_query_tag(), request_id_var.get()))
        return {"org": "o", "namespace": "ns", "agent": "a"}

    monkeypatch.setattr(ledger, "get_emitter", lambda: _Emitter())
    monkeypatch.setattr(mcp, "_initialize_instructions", _rendered)
    monkeypatch.setattr(mcp, "_code_connection", _no_repository)
    monkeypatch.setattr(mcp_primer, "_loom_primer_text", _rendered)
    monkeypatch.setattr(mcp_primer, "_caller_defaults", _defaults)

    async def dispatch(req: dict[str, Any]) -> dict[str, Any] | None:
        if req["params"].get("name") == "loom_memory_get":
            # What a served `loom_memory_get` of a missing key leaves on the task.
            set_current_auth(_EARLIER)
            ledger.set_hint_context("get_miss")
            traffic_class.set_current_traffic_class("bench", "claim")
            run_context.set_ledger_run("run-1")
            consumer.set_current_consumer("harness", "self-reported")
            # The gate binds the call's scope for the token the POST verified, here naming
            # the user the call's arguments asked for, and the call tags its statements.
            bind_request_read_filters(_CALLER, ReadFilters("own_user", "bob", None))
            bind_request("memory.get", "req-earlier")
            return {"jsonrpc": "2.0", "id": req["id"], "result": {}}
        return await mcp._dispatch_request(req, auth=_CALLER, client_name="client")

    message, operation = _ENTRIES[entry]
    get = {"name": "loom_memory_get", "arguments": {"memory_key": "missing"}}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": get}
    if sent == "alone":
        asyncio.run(dispatch({"jsonrpc": "2.0", "id": 2, **message}))
    else:
        asyncio.run(mcp._dispatch_batch([call, {"jsonrpc": "2.0", "id": 2, **message}], dispatch))
    (row,) = rows
    assert (
        row.operation,
        row.subject,
        row.impersonated_by,
        row.consumer,
        row.args.get("out_hint_code"),
        row.traffic_class,
        row.run_id,
        row.user_id,
    ) == (operation, "alice@example.com", "sa:gateway", "user", None, "", "", "-")
    own = (f"{operation} {row.request_id} {row.call_tag}", row.request_id)
    assert read_under == [("", None) if entry == "initialize" else own]


# Each message that renders the caller's profile, so writes the restricted-access audit
# row of a restricted default namespace.
_RENDERS = {
    "initialize": {"method": "initialize", "params": {}},
    "discover": {"method": "server/discover", "params": {}},
    "primer_resource": {"method": "resources/read", "params": {"uri": "loom://primer"}},
    "loom_prompt": {"method": "prompts/get", "params": {"name": "loom"}},
    "loom_activate": {
        "method": "tools/call",
        "params": {"name": "loom_activate", "arguments": {}},
    },
}


@pytest.mark.parametrize("entry", sorted(_RENDERS))
def test_a_primer_renders_audit_row_names_the_tokens_consumer(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """A message that renders the caller's profile after a served call in a batch writes
    the restricted-access audit row of the caller's restricted default namespace with the
    token's consumer and token id, as the ledger row of the same render names them, not
    the consumer the call declared. The render runs under neither the call's read scope
    nor its statement tag."""
    from server.identity.app import namespace_classification
    from server.insights.app import mentor
    from server.memory.app import profile
    from tests.unit.ch_fake import RecordingCH

    recording = RecordingCH(strict=False).install(monkeypatch, "server.observability.audit")

    async def _restricted(org: str, namespace: str) -> bool:
        return True

    # The read scope and the statement tag each profile render ran under.
    rendered_under: list[tuple[ReadFilters, str]] = []

    async def _no_section(_inp: Any) -> Any:
        rendered_under.append((request_read_filters(current_auth()), current_query_tag()))
        return SimpleNamespace(section_count=0, rendered="")

    async def _defaults(auth: Any, client_name: str | None = None, **_: Any) -> dict[str, str]:
        return {"org": "o", "namespace": "ns", "agent": "a"}

    async def _no_repository(*_a: Any, **_k: Any) -> tuple[str, str]:
        return "", ""

    monkeypatch.setattr(namespace_classification, "is_restricted", _restricted)
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda *_a: True)
    monkeypatch.setattr(profile, "handle_profile_render", _no_section)
    monkeypatch.setattr(mcp_primer, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp, "_code_connection", _no_repository)
    monkeypatch.setattr(mcp_primer, "_emit_mcp_event", lambda **_k: None)
    monkeypatch.setattr(mentor, "warm_profile", lambda *_a, **_k: None)

    async def dispatch(req: dict[str, Any]) -> dict[str, Any] | None:
        if req["params"].get("name") == "loom_memory_get":
            # What a served call that declared `consumer="nightly-eval"` and asked for
            # bob's memory leaves on the task: its consumer, scope and statement tag.
            consumer.set_current_consumer("nightly-eval", "self-reported")
            bind_request_read_filters(_CALLER, ReadFilters("own_user", "bob", None))
            bind_request("memory.get", "req-earlier")
            return {"jsonrpc": "2.0", "id": req["id"], "result": {}}
        return await mcp._dispatch_request(req, auth=_CALLER, client_name="client")

    get = {"name": "loom_memory_get", "arguments": {"memory_key": "k", "consumer": "nightly-eval"}}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": get}
    render = {"jsonrpc": "2.0", "id": 2, **_RENDERS[entry]}
    answers = asyncio.run(mcp._dispatch_batch([call, render], dispatch))
    assert "result" in answers[1], answers
    (row,) = recording.inserted("audit_log")
    assert (row["event_type"], row["consumer"], row["token_id"], row["actor"]) == (
        "namespace.restricted_access",
        "user",
        "tok-alice",
        "human:alice@example.com",
    )
    assert json.loads(row["subject"])["op"] == "mcp.primer"
    ((scope, tag),) = rendered_under
    assert scope.user_id != "bob" and "req-earlier" not in tag, (scope, tag)


def test_a_later_entrys_steps_before_its_dispatch_take_no_earlier_entrys_state() -> None:
    """A batch's later entry starts the steps before its dispatch (the `tools/call` screen
    with its branch and grant reads, the rate charge, `loom_op` routing) under none of the
    earlier entry's statement tag, request id, read scope or consumer, so the query log
    and the usage measures charge none of them to the earlier entry."""
    seen: list[tuple[str, str | None, str | None, str]] = []

    async def dispatch(req: dict[str, Any]) -> dict[str, Any] | None:
        if req["id"] == 1:
            # What a served call that asked for bob's memory leaves on the task.
            bind_request("memory.get", "req-earlier")
            bind_request_read_filters(_CALLER, ReadFilters("own_user", "bob", None))
            consumer.set_current_consumer("nightly-eval", "self-reported")
        else:
            # What the entry's first step before its dispatch runs under.
            scope = request_read_filters(_CALLER)
            seen.append(
                (
                    current_query_tag(),
                    request_id_var.get(),
                    scope.user_id,
                    consumer.current_consumer(),
                )
            )
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    get = {"name": "loom_memory_get", "arguments": {"memory_key": "k", "user_id": "bob"}}
    entries = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": get} for i in (1, 2)]
    asyncio.run(mcp._dispatch_batch(entries, dispatch))
    assert seen == [("", None, None, "")]


def test_a_later_entry_starts_with_none_of_the_memory_keys_an_earlier_entry_published() -> None:
    """A cached model response lists the memory keys its context has published
    (`llm.cache.current_window_keys`), and a `memory.ask` publishes those of its window. A
    batch's later entry starts with none, so a model response it caches lists the keys of
    its own entry alone."""
    seen: list[tuple[str, ...]] = []

    async def dispatch(req: dict[str, Any]) -> dict[str, Any] | None:
        if req["id"] == 1:
            # What a served `memory.ask` whose window lists `k2` leaves on the task.
            llm_cache.set_window_keys(["k2"])
        else:
            # What a model response the entry caches lists.
            seen.append(llm_cache.current_window_keys())
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    get = {"name": "loom_memory_get", "arguments": {"memory_key": "k"}}
    entries = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": get} for i in (1, 2)]
    asyncio.run(mcp._dispatch_batch(entries, dispatch))
    assert seen == [()]


# The question of each switch and the reply the model gives it: a count whose list holds
# three items that qualify under an answer of two, and a suggestion.
_SWITCH_ASKS = {
    "recount": (
        "what is the total number of antiques I own",
        "ITEMS:\n- vase [m0] — qualifies\n- clock [m0] — qualifies\n- lamp [m0] — qualifies\n"
        "ANSWER: 2 antiques [m0]",
    ),
    "personalize": ("can you suggest a restaurant for dinner", "Try the noodle bar [m0]."),
}


@pytest.mark.parametrize("switch", sorted(_SWITCH_ASKS))
def test_a_later_entrys_ask_with_a_time_field_reads_the_recount_and_personalize_of_its_own_request(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """A batch's later entry that is a `memory.ask` with a time field and names neither
    `recount` nor `personalize` reads both as on, after an entry whose ask sent both as
    `false`: the server recounts its count answer, and its recommendation question gets
    the instruction to answer from the user's recorded preferences first. An ask that
    names a switch itself is a case of `tests/unit/test_memory_ask.py`."""
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.ask import handler, past_time, state

    question, reply = _SWITCH_ASKS[switch]
    hit = _MemorySearchHit(
        memory_key="m0",
        memory_type="semantic",
        content_excerpt="a vase, a clock and a lamp",
        distance=0.2,
        similarity=0.8,
    )
    # The instructions the model was sent, and the first line of the ask's answer.
    instructions: list[str] = []
    answered: list[str] = []

    class _Model:
        provider, model = "fake", "fake-llm"

        async def complete(self, system: str, user: str, **_k: Any) -> Any:
            instructions.append(system)
            return SimpleNamespace(text=reply)

    async def search_at(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(results=[hit], abstain_reason="", coverage=None)

    async def clients(*_a: Any, **_k: Any) -> tuple[Any, ...]:
        return _Model(), None, None, None, False, 0.0

    monkeypatch.setattr(past_time, "search_at", search_at)
    monkeypatch.setattr(handler, "_ask_clients", clients)

    async def dispatch(req: dict[str, Any]) -> dict[str, Any] | None:
        if req["id"] == 1:
            # What a served `memory.ask` that sent `recount: false` and
            # `personalize: false` leaves on the task.
            state._set_request_overrides(False, False)
        else:
            asked = MemoryAskInput(
                org="o", namespace="ns", query=question, known_as_of="2026-01-01T00:00:00Z"
            )
            answered.append((await handler.handle_memory_ask(asked)).answer.splitlines()[0])
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    ask = {"name": "loom_memory_ask", "arguments": {"query": question}}
    entries = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": ask} for i in (1, 2)]
    asyncio.run(mcp._dispatch_batch(entries, dispatch))
    if switch == "recount":
        assert answered == ["3 antiques [m0] (recounted from the listed items)"]
    else:
        assert "RECOMMENDATION question" in instructions[0]


class _Addressed(BaseModel):
    org: str
    namespace: str
    agent: str = "-"


class _Ran(BaseModel):
    ran: bool = True


def test_a_batch_entrys_screen_behind_mcp_takes_no_earlier_entrys_tag_or_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-entry batch sent to `POST /mcp`, each entry a served tool call: each entry's
    `tools/call` screen runs under no statement tag or request id, so the query log charges
    none of the second's branch and grant reads to the first entry."""
    # The statement tag and the request id each handler and each screen ran under.
    served: list[tuple[str, str | None]] = []
    screened: list[tuple[str, str | None]] = []

    async def _run(_inp: Any) -> _Ran:
        served.append((current_query_tag(), request_id_var.get()))
        return _Ran()

    async def _screen(*_a: Any, **_k: Any) -> None:
        screened.append((current_query_tag(), request_id_var.get()))

    op = probe("test.batch_screen", _Addressed, _Ran, _run, writes=False)
    wired = wire(monkeypatch, [op])
    monkeypatch.setattr(mcp, "_screen_tool_call", _screen)
    call = {"name": tool(op), "arguments": IDENT}
    entries = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": call} for i in (1, 2)]
    answers = wired.http.post("/mcp", json=entries).json()
    assert [a["result"]["isError"] for a in answers] == [False, False], answers
    (first_tag, first_id), (second_tag, second_id) = served
    # Each entry's statements carry its own request id and call tag.
    first_words, second_words = first_tag.split(" "), second_tag.split(" ")
    assert first_words[:2] == [op.name, first_id] and second_words[:2] == [op.name, second_id]
    assert len(first_words[2]) == len(second_words[2]) == 32
    assert first_words[2] != second_words[2]
    assert screened == [("", None), ("", None)]


def test_a_batch_entrys_handler_behind_mcp_starts_with_no_memory_key_an_earlier_one_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A two-entry batch sent to `POST /mcp`, each entry a served tool call. The first
    handler publishes a memory key, as a `memory.ask` publishes those of its window; the
    second handler starts with none, so a model response it caches lists no key of the
    first entry."""
    # The memory keys the second handler started with.
    started_with: list[tuple[str, ...]] = []

    async def _publishes(_inp: Any) -> _Ran:
        llm_cache.set_window_keys(["k2"])
        return _Ran()

    async def _reads(_inp: Any) -> _Ran:
        started_with.append(llm_cache.current_window_keys())
        return _Ran()

    first = probe("test.batch_publishes", _Addressed, _Ran, _publishes, writes=False)
    second = probe("test.batch_reads", _Addressed, _Ran, _reads, writes=False)
    wired = wire(monkeypatch, [first, second])
    calls = [{"name": tool(op), "arguments": IDENT} for op in (first, second)]
    entries = [
        {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": call}
        for i, call in enumerate(calls, start=1)
    ]
    answers = wired.http.post("/mcp", json=entries).json()
    assert [a["result"]["isError"] for a in answers] == [False, False], answers
    assert started_with == [()]
