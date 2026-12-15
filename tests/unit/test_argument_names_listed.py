"""The argument names an op does not read are listed whole, in `ignored_args` and in
`X-Loom-Ignored-Args`, or the call is refused with `422 VALIDATION_FAILED` before
validation, the idempotency gate and the handler, on both transports."""

from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
from pydantic import BaseModel

from server.core.errors import ValidationError, register_exception_handler
from server.operations import registry
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import arg_check
from tests.unit.nesting_transports import IDENT, probe, wire

_SERVER = Path(__file__).resolve().parents[2] / "server"
_SEARCH = OPERATIONS_BY_NAME["memory.search"]

# Arguments no probe op reads whose names cannot all be listed: a name UTF-8 cannot
# encode, alone and as a close match of the field `text`, one name past the bound, and
# many short names that pass it together.
_UNLISTED: dict[str, dict[str, Any]] = {
    "lone-surrogate": {"\ud800zzzz": 1},
    "lone-surrogate-near-a-field": {"text\ud800": 1},
    "long": {"n" * 200_000: 1},
    "many": {f"unread_argument_{i:04d}": 1 for i in range(300)},
}
# The longest lists that fit, by what a name costs: an identifier its JSON form, a space
# and non-ASCII text their percent-encoded form.
_AT_THE_BOUND: dict[str, list[str]] = {
    "identifier": ["a" * 2044],
    "names-of-16": [f"unread_name_{i:04d}" for i in range(102)],
    "spaces": [" " * 682],
    "non-ascii": ["東" * 227],
}
_PAST_THE_BOUND: dict[str, list[str]] = {
    "identifier": ["a" * 2045],
    "names-of-16": [f"unread_name_{i:04d}" for i in range(103)],
    "spaces": [" " * 683],
    "non-ascii": ["東" * 228],
}


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Out(BaseModel):
    ran: bool = True
    ignored_args: list[str] = []


def _refusal() -> dict[str, Any]:
    return ValidationError(arg_check.UNLISTED_NAMES_ERROR).to_detail()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.memory.api.models_apply import MemoryApplyInput

    ran: list[str] = []
    rows: list[Any] = []
    searched = [name for name in _SEARCH.input_model.model_fields if name not in IDENT]

    def _handler(name: str, unapplied: tuple[str, ...] = ()) -> Any:
        async def _run(_inp: Any) -> _Out:
            ran.append(name)
            return _Out(ignored_args=list(unapplied))

        return _run

    ops = {
        "read": probe("test.names_read", _In, _Out, _handler("read"), writes=False),
        "write": probe("test.names_write", _In, _Out, _handler("write")),
        "apply": probe("test.names_apply", MemoryApplyInput, _Out, _handler("apply")),
        # `memory.search`'s input, answered with every field of it left unapplied.
        "search": probe(
            "test.names_search",
            _SEARCH.input_model,
            _Out,
            _handler("search", tuple(searched)),
            writes=False,
        ),
    }
    wired = wire(monkeypatch, list(ops.values()), rows)
    register_exception_handler(wired.app)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    monkeypatch.setattr(arg_check, "_NOTED", set())
    return {"ops": ops, "ran": ran, "rows": rows, "wired": wired, "searched": searched}


def _bytes(body: dict[str, Any]) -> bytes:
    """The body as a client sends it: a lone surrogate is spelled as its escape."""
    return json.dumps(body, ensure_ascii=True).encode()


def _frame(response: Any) -> dict[str, Any]:
    """The tool call's frame of a `/mcp` answer, single or batched; a batch's ping is
    answered beside it."""
    assert response.status_code == 200, response.text
    body = response.json()
    if isinstance(body, dict):
        return body
    assert {"jsonrpc": "2.0", "id": 2, "result": {}} in body
    (frame,) = [f for f in body if f["id"] == 1]
    return frame  # type: ignore[no-any-return]


def _strings(value: Any) -> list[str]:
    """Every string a ledger row holds, keys of `args` included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for pair in value.items() for member in pair for s in _strings(member)]
    if isinstance(value, list | tuple):
        return [s for member in value for s in _strings(member)]
    return []


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_a_call_whose_unread_names_cannot_be_listed_is_refused_over_http(
    env: dict[str, Any], kind: str, names: str
) -> None:
    """Fails when such a call reaches validation, the idempotency gate or the handler,
    or when its answer names a key: a read and a write answer the same 422, with and
    without an idempotency key."""
    op, wired = env["ops"][kind], env["wired"]
    body = _bytes({**IDENT, **_UNLISTED[names]})
    for key in ("", "names-" + names):
        response = wired.post(op, body, key)
        assert response.status_code == 422
        assert len(response.content) < 512
        detail = response.json()["detail"]
        assert {k: detail[k] for k in ("code", "message")} == _refusal()
        assert set(detail) == {"code", "message", "category", "retryable"}
    assert env["ran"] == [] and wired.hashed == [] and wired.stored == {}
    assert arg_check._NOTED == set()


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize("batch", [False, True], ids=["frame", "batch"])
@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_a_call_whose_unread_names_cannot_be_listed_is_refused_over_mcp(
    env: dict[str, Any], kind: str, batch: bool, names: str
) -> None:
    """Fails when such a call is not answered as a tool error with the code HTTP answers,
    when the entry beside it in a batch is not answered, or when the handler ran."""
    op, wired = env["ops"][kind], env["wired"]
    frame = _frame(wired.frames(op, {**IDENT, **_UNLISTED[names]}, batch=batch))
    assert frame["result"]["isError"] is True
    told = frame["result"]["structuredContent"]
    assert {k: told[k] for k in ("code", "message", "op")} == {**_refusal(), "op": op.name}
    assert not {"field", "ignored_args", "did_you_mean", "unknown"} & set(told)
    assert env["ran"] == [] and wired.hashed == []
    assert arg_check._NOTED == set()


@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_loom_op_refuses_a_call_whose_unread_names_cannot_be_listed(
    env: dict[str, Any], names: str
) -> None:
    """Fails when a call sent through `loom_op` passes the bound its listed tool holds."""
    op, wired = env["ops"]["write"], env["wired"]
    response = wired.frames(op, {**IDENT, **_UNLISTED[names]}, batch=False, loom_op=True)
    told = _frame(response)["result"]["structuredContent"]
    assert {k: told[k] for k in ("code", "message", "op")} == {**_refusal(), "op": op.name}
    assert env["ran"] == []


@pytest.mark.parametrize("shape", sorted(_AT_THE_BOUND))
def test_names_at_the_bound_are_listed_whole_and_one_step_past_it_is_refused(
    env: dict[str, Any], shape: str
) -> None:
    """Fails when a list at the bound is refused or cut, when the header passes 2,046
    bytes of unread names, or when a list one step past the bound is served."""
    op, wired = env["ops"]["read"], env["wired"]
    names = _AT_THE_BOUND[shape]
    served = wired.post(op, {**IDENT, **dict.fromkeys(names, 1)})
    assert served.status_code == 200, served.text
    header = served.headers["X-Loom-Ignored-Args"]
    assert len(header) <= 2046
    assert [unquote(part) for part in header.split(",")] == sorted(names)
    assert served.json()["ignored_args"] == sorted(names)
    over_mcp = wired.call(op, {**IDENT, **dict.fromkeys(names, 1)})
    assert over_mcp["structuredContent"]["ignored_args"] == sorted(names)

    past = dict.fromkeys(_PAST_THE_BOUND[shape], 1)
    refused = wired.post(op, {**IDENT, **past})
    assert refused.status_code == 422
    assert refused.json()["detail"]["message"] == arg_check.UNLISTED_NAMES_ERROR
    assert wired.call(op, {**IDENT, **past})["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert env["ran"] == ["read", "read"]


def test_the_response_head_of_a_call_at_the_bound_fits_one_page(env: dict[str, Any]) -> None:
    """Fails when the bound, or the fields of `memory.search`, grow until an answer that
    lists every field of the op as unapplied and unread names at the bound has a
    response head of 4,096 bytes or more."""
    op, wired = env["ops"]["search"], env["wired"]
    (name,) = _AT_THE_BOUND["spaces"]
    served = wired.post(op, {**IDENT, "query": "q", name: 1})
    assert served.status_code == 200, served.text
    header = served.headers["X-Loom-Ignored-Args"]
    assert header == ",".join([*env["searched"], "%20" * 682])
    head = b"HTTP/1.1 200 OK\r\n" + b"".join(
        key + b": " + value + b"\r\n" for key, value in served.headers.raw
    )
    assert len(head + b"\r\n") < 4096


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize("names", sorted(_UNLISTED))
def test_the_ledger_row_of_a_refused_call_holds_no_unread_name(
    env: dict[str, Any], kind: str, names: str
) -> None:
    """Fails when a refused call leaves no row, a row that says success, or a row that
    holds an unread name: each transport files one `VALIDATION_FAILED` row under the
    call's identity, and every string of it encodes as UTF-8."""
    op, wired, rows = env["ops"][kind], env["wired"], env["rows"]
    unread = _UNLISTED[names]
    wired.post(op, _bytes({**IDENT, "text": "t", **unread}))
    wired.call(op, {**IDENT, "text": "t", **unread})
    assert [(row.operation, row.success, row.error_code) for row in rows] == [
        (op.name, False, "VALIDATION_FAILED")
    ] * 2
    for row in rows:
        assert (row.org, row.namespace, row.agent) == ("o", "n", "a")
        held = _strings(dataclasses.asdict(row))
        assert not [text for text in held if any(name in text for name in unread)]
        for text in held:
            text.encode("utf-8")


def test_the_refusal_row_of_an_op_that_retains_no_payload_holds_only_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row of `knowledge.source.live`'s refusal is filed outside the
    call's org and namespace, or holds an argument's name or value: its `memory_key`
    column is empty on both transports."""
    from fastapi import HTTPException

    from server.observability import ledger
    from server.transport import http, mcp_call

    rows: list[Any] = []
    monkeypatch.setattr(ledger, "_dispatch_event", rows.append)
    op = OPERATIONS_BY_NAME["knowledge.source.live"]
    arguments = {
        "org": "test-org",
        "namespace": "docs",
        "name": "test",
        "resource_id": "mcp://example/test",
        "memory_key": "key-canary",
        "\ud800name-canary": True,
    }
    with pytest.raises(HTTPException) as refused:
        http._checked_body(op, "r", dict(arguments), None)
    assert refused.value.status_code == 422
    assert refused.value.detail == _refusal()
    over_mcp = mcp_call._validated_input(1, op, dict(arguments), "r")
    assert over_mcp["result"]["structuredContent"] == {**_refusal(), "op": op.name}  # type: ignore[index]
    assert len(rows) == 2
    for row in rows:
        assert (row.success, row.error_code) == (False, "VALIDATION_FAILED")
        assert (row.org, row.namespace) == ("test-org", "docs")
        assert row.memory_key == ""
        assert not [text for text in _strings(dataclasses.asdict(row)) if "canary" in text]


def test_no_close_match_is_looked_up_for_names_that_cannot_be_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the refusal is made after the close-match search, whose cost grows with
    the number of names: 20,000 unread names are refused without one lookup."""

    def _looked_up(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a close match was looked up for a call that is refused")

    monkeypatch.setattr(arg_check, "closest_field", _looked_up)
    monkeypatch.setattr(arg_check, "_NOTED", set())
    unread = {f"name_{i:05d}": 1 for i in range(20_000)}
    refused = arg_check.named_argument_error(_SEARCH, {**IDENT, "query": "q", **unread})
    assert refused is not None and refused.error_detail() == _refusal()
    assert arg_check._NOTED == set()


@pytest.mark.parametrize(
    ("names", "fit"),
    [
        ([], True),
        (["a" * 2044], True),
        (["a" * 2045], False),
        ([" " * 682], True),
        ([" " * 683], False),
        (["\x01" * 340], True),
        (["\x01" * 341], False),
        (["a"] * 409, True),
        (["a"] * 410, False),
        (["\ud800"], False),
        (["fits", "\ud800"], False),
    ],
)
def test_names_fit_counts_the_longer_of_a_names_json_and_header_forms(
    names: list[str], fit: bool
) -> None:
    """Fails when a name is counted by one form only (an identifier is longest as JSON, a
    space percent-encoded, a control character as a JSON escape), when the two bytes a
    name adds are not counted, or when a name UTF-8 cannot encode is accepted."""
    assert arg_check.names_fit(names) is fit
    assert arg_check.names_fit(name for name in names) is fit


def test_a_nested_objects_unknown_keys_are_listed_whole_or_left_out(
    env: dict[str, Any],
) -> None:
    """Fails when a validation tool error names a nested key that cannot be listed, or
    lists part of an object's unknown keys: such an object's keys are all left out, and
    an object whose keys can be listed keeps its suggestion."""
    op, wired = env["ops"]["apply"], env["wired"]
    call = {**IDENT, "action": "delete", "reason": "r"}
    unlisted = "\ud800zzzz"

    def _unknown(target: dict[str, Any]) -> dict[str, Any]:
        frame = _frame(wired.frames(op, {**call, "target": target}, batch=False))
        assert frame["result"]["isError"] is True
        told = frame["result"]["structuredContent"]
        assert told["code"] == "VALIDATION_FAILED" and told["errors"]
        return told["unknown"]  # type: ignore[no-any-return]

    assert _unknown({"keys": ["k"], unlisted: 1}) == {}
    assert _unknown({"memory_keys": ["k"]}) == {"target.memory_keys": "target.keys"}
    assert _unknown({"memory_keys": ["k"], unlisted: 1}) == {}
    assert env["ran"] == []


@pytest.mark.parametrize("names", ["lone-surrogate", "long", "many"])
def test_every_op_refuses_names_that_cannot_be_listed(names: str) -> None:
    """Fails, naming the op, when an op's input keeps or forbids extra keys, so its
    unread names are not the ones this bound reads: decide then how that op's names are
    bounded."""
    served = [
        op.name
        for op in ALL_OPERATIONS
        if (refused := arg_check.named_argument_error(op, dict(_UNLISTED[names]))) is None
        or refused.error_detail() != _refusal()
    ]
    assert served == []


# Each function that reads or echoes a call's unknown keys, with why the keys it reads
# can be listed.
_ECHO_SITES: dict[str, str] = {
    "transport/arg_check.py::unknown_args": "sorts `_unknown` for the callers below",
    "transport/arg_check.py::unlisted_names_refusal": "the check itself",
    "transport/arg_check.py::ignored_block": "called after `named_argument_error`",
    "transport/arg_check.py::search_ignored_block": "called after `named_argument_error`",
    "transport/arg_check.py::named_argument_error": "the block it reads follows the check",
    "transport/arg_check.py::response_body": "a served call passed `named_argument_error`",
    "transport/arg_check.py::header_value": "a served call passed `named_argument_error`",
    "transport/arg_feedback.py::_walk_guesses": "checks `names_fit` at each level",
    "transport/arg_feedback.py::feedback": "reads what `_walk_guesses` kept",
    "transport/gates.py::with_single_user_identity": "HTTP calls it after `_checked_body`",
    "transport/lean_results.py::_with_ignored_args": "a served call passed the check",
    "transport/mcp_outcome.py::_search_answer": "a served call passed the check",
}
_ECHO_CALLS = frozenset(
    {
        "unknown_args",
        "_unknown",
        "_unknown_nested_keys",
        "ignored_block",
        "search_ignored_block",
        "did_you_mean",
        "guesses",
    }
)


_ECHO_MODULES = ("arg_check", "arg_feedback")


def _echo_sites() -> set[str]:
    """`path::function` of every function under `server/` that calls one of
    `_ECHO_CALLS`, in the two modules that define them and each module that names one of
    the two."""
    found: set[str] = set()
    for path in sorted(_SERVER.rglob("*.py")):
        source = path.read_text()
        if path.stem not in _ECHO_MODULES and not any(m in source for m in _ECHO_MODULES):
            continue
        for scope in ast.walk(ast.parse(source)):
            if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(scope):
                called = getattr(node, "func", None) if isinstance(node, ast.Call) else None
                name = getattr(called, "id", None) or getattr(called, "attr", None)
                if name in _ECHO_CALLS:
                    found.add(f"{path.relative_to(_SERVER).as_posix()}::{scope.name}")
    return found


def test_every_reader_of_unknown_keys_is_listed_with_its_reason() -> None:
    """Fails when a function starts to read a call's unknown keys: list it in
    `_ECHO_SITES` with why the keys it reads passed `names_fit`, or check them there."""
    assert _echo_sites() == set(_ECHO_SITES)


def test_every_field_name_of_the_registry_can_be_listed() -> None:
    """Fails when an op gains a field whose name alone cannot be listed, or when the 55
    longest field names no longer fit together."""
    names = {name for op in ALL_OPERATIONS for name in op.input_model.model_fields}
    assert [name for name in sorted(names) if not arg_check.names_fit([name])] == []
    assert arg_check.names_fit(sorted(names, key=len, reverse=True)[:55])


@pytest.mark.parametrize(
    ("answer", "sent_to"),
    [
        ("memory.get", "memory.delete"),
        ("memory.get", "memory.update"),
        ("memory.get", "memory.set"),
        ("memory.ask", "memory.search"),
    ],
)
def test_a_whole_answer_sent_back_as_arguments_can_be_listed(answer: str, sent_to: str) -> None:
    """Fails, naming the pair, when an answer gains fields until a client that sends the
    whole answer back as another op's arguments would be refused: the fields that op
    does not read must fit the bound."""
    fields = dict.fromkeys(OPERATIONS_BY_NAME[answer].output_model.model_fields, 1)
    unread = arg_check.unknown_args(OPERATIONS_BY_NAME[sent_to].input_model, fields)
    assert unread and arg_check.names_fit(unread)
