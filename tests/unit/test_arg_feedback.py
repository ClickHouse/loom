"""A call with a wrong argument says how to make it right.

A bare `-32602 "Input validation failed"` gives the model nothing to act on,
since Claude Code shows it only the message. So a validation failure names the
argument and a suggestion (synonyms and containment as well as difflib, which
alone misses confusions like key_prefix, block, memory_keys, query, text),
`help` lists optional args too, and an empty `inbox.list` says it is empty
rather than answering `{}`.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

import server.transport.mcp_call as mcp_call
from server.memory.api.models_apply import ApplyTarget
from server.operations.arguments import IDENTITY_KEYS
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check, mcp_op
from server.transport._common import validation_errors
from server.transport.arg_feedback import example, feedback, guesses, optional_args, required_args
from server.transport.lean_results import lean_result


def _model(name: str) -> Any:
    return OPERATIONS_BY_NAME[name].input_model


# ------------------------------------------------ did_you_mean beyond difflib


@pytest.mark.parametrize(
    ("op", "key", "meant"),
    [
        ("memory.list", "key_prefix", "prefix"),  # synonym / stem
        ("working_memory.delete", "block", "block_key"),  # contained in
        ("working_memory.append", "text", "addition"),  # synonym
        ("tracker.similar", "query", "text"),  # synonym where `text` exists
        ("tracker.similar", "limit", "top_k"),  # a common ignored arg
        ("task.complete", "outcom", "outcome"),  # difflib still first
    ],
)
def test_the_confusions_real_sessions_made_have_a_guess(op: str, key: str, meant: str) -> None:
    assert arg_check.did_you_mean(_model(op), [key]) == {key: meant}


def test_a_nested_model_key_has_a_guess() -> None:
    assert arg_check.did_you_mean(ApplyTarget, ["memory_keys"]) == {"memory_keys": "keys"}


@pytest.mark.parametrize(
    ("op", "keys"),
    [
        # unknown keys shipped clients are known to send (from the `ignored_args`
        # log): a guess here would make a write refuse plugin traffic
        ("observe.record", ["memory_type"]),
        ("observe.crystallize", ["reason", "tags"]),
        ("task.heartbeat", ["note"]),
    ],
)
def test_client_traffic_keys_get_no_guess_so_writes_keep_serving(op: str, keys: list[str]) -> None:
    assert arg_check.did_you_mean(_model(op), keys) == {}


def test_a_synonym_counts_only_where_the_op_has_the_field() -> None:
    assert arg_check.did_you_mean(_model("memory.list"), ["query"]) == {}
    assert arg_check.closest_field("query", ["issue_number", "frames"]) is None


def test_containment_needs_a_single_candidate() -> None:
    assert arg_check.closest_field("id", ["task_id", "run_id_x"]) is None
    assert arg_check.closest_field("block", ["block_key", "separator"]) == "block_key"


def test_the_silent_working_memory_delete_is_now_refused() -> None:
    op = OPERATIONS_BY_NAME["working_memory.delete"]
    refused = arg_check.named_argument_error(
        op, {"org": "o", "namespace": "n", "agent": "a", "block": "loomcheck"}
    )
    assert refused is not None
    detail = refused.error_detail()
    assert detail["code"] == "UNKNOWN_ARGUMENT" and detail["did_you_mean"] == {"block": "block_key"}


# ----------------------------------------------------- the feedback block


def _fail(op_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    op = OPERATIONS_BY_NAME[op_name]
    full = {"org": "o", "namespace": "n", "agent": "a", **args}
    with pytest.raises(Exception) as ei:
        op.input_model.model_validate(full)
    return feedback(op, full, validation_errors(ei.value))


def test_memory_apply_names_the_nested_key_and_shows_the_corrected_call() -> None:
    msg, data = _fail(
        "memory.apply",
        {
            "target": {"memory_keys": ["test/x/a", "test/x/b"]},
            "action": "expire",
            "reason": "Retire obsolete examples",
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.memory_keys: Extra inputs are not permitted" in msg
    assert "'target.memory_keys' — did you mean 'target.keys'?" in msg
    assert "required: target, action, reason" in msg and "optional: " in msg
    assert data["example"]["target"] == {"keys": ["test/x/a", "test/x/b"]}
    assert "org" not in data["example"]  # identity stays with the server's defaults
    assert data["errors"] and data["unknown"] == {"target.memory_keys": "target.keys"}
    assert len(msg) < 600  # ~150 tokens


def test_a_key_correction_with_another_validation_error_omits_the_example() -> None:
    msg, data = _fail(
        "memory.apply", {"target": {"memory_keys": ["test/x/a"]}, "action": "expire", "reason": "r"}
    )
    assert "'target.memory_keys' — did you mean 'target.keys'?" in msg
    assert "example:" not in msg
    assert "example" not in data


def test_a_key_correction_keeps_every_write_target() -> None:
    keys = ["test/x/a", "test/x/b", "test/x/c"]
    _, data = _fail(
        "memory.apply",
        {
            "target": {"memory_keys": keys},
            "action": "expire",
            "reason": "Retire obsolete examples",
            "expire": {"ttl_seconds": 60},
        },
    )
    assert data["example"]["target"] == {"keys": keys}


def test_a_key_correction_does_not_overwrite_a_canonical_key() -> None:
    args = {"target": {"keys": ["test/x/a"], "memory_keys": ["test/x/b"]}}
    near = guesses(_model("memory.apply"), args)
    assert near == {"target.memory_keys": "target.keys"}
    assert example(OPERATIONS_BY_NAME["memory.apply"], args, near) is None


def test_literal_dotted_argument_does_not_change_a_nested_retry_target() -> None:
    message, data = _fail(
        "memory.apply",
        {
            "target.memory_keys": ["test/x/a"],
            "target": {"memory_keys": ["test/x/b"]},
            "action": "expire",
            "reason": "Retire obsolete examples",
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.memory_keys" in message
    assert "example:" not in message
    assert "example" not in data


def test_working_memory_append_names_addition() -> None:
    msg, data = _fail("working_memory.append", {"text": "hello"})
    assert "addition: Field required [missing]" in msg
    assert "'text' — did you mean 'addition'?" in msg
    assert data["example"] == {"addition": "hello"}


def test_a_required_field_correction_rechecks_the_value() -> None:
    message, data = _fail("code.grep", {"patern": "x"})
    assert "did you mean 'pattern'?" in message
    assert "example:" not in message
    assert "example" not in data


def test_a_scope_key_typo_does_not_create_a_retry_scope() -> None:
    message, data = _fail("code.grep", {"namepsace": "other-project", "patern": "a valid literal"})
    assert data["unknown"]["namepsace"] == "namespace"
    assert "example:" not in message
    assert "example" not in data


def test_nested_missing_fields_do_not_get_an_unfilled_example() -> None:
    text, detail = _fail(
        "memory.apply",
        {
            "target": {"keys": ["test/x/a"]},
            "action": "label",
            "reason": "Apply classification",
            "label": {},
        },
    )
    assert "label.tags: Field required" in text
    assert "example:" not in text
    assert "example" not in detail


def test_a_missing_required_arg_gets_a_placeholder() -> None:
    _, data = _fail("tracker.flaky", {})
    assert data["example"] == {"namespace": "n", "test_name": "…"}


def test_a_tracker_op_asks_for_its_namespace_in_help_and_in_the_retry() -> None:
    """A tracker op's `namespace` names a tracker index, which no default fills (its listed
    schema keeps it required): help names it among the required args, and a call that left
    it out gets an example that fills it."""
    row = next(r for r in mcp_op.catalog("tracker item")["ops"] if r["op"] == "tracker.item")
    assert row["required"] == ["namespace", "numbers"]
    op = OPERATIONS_BY_NAME["tracker.item"]
    arguments = {"org": "o", "agent": "a", "numbers": [1]}
    with pytest.raises(Exception) as ei:
        op.input_model.model_validate(arguments)
    message, data = feedback(op, arguments, validation_errors(ei.value))
    assert "required: namespace, numbers" in message
    assert data["example"] == {"namespace": "…", "numbers": [1]}


@pytest.mark.parametrize(
    ("op", "arguments", "field"),
    [
        ("code.read", {"path": "src/api.py", "ranges": [[1, 110, 111]]}, "ranges"),
        ("code.grep", {"pattern": "def route", "context_lines": "25"}, "context_lines"),
    ],
)
def test_the_example_does_not_repeat_a_rejected_value(
    op: str, arguments: dict[str, Any], field: str
) -> None:
    message, detail = _fail(op, arguments)
    assert field in message
    assert "example:" not in message
    assert "example" not in detail


@pytest.mark.parametrize(
    ("value", "shown"),
    [("deploy_window", {"memory_key": "deploy_window"}), ("deploy\ud800", None)],
    ids=["utf8", "lone-surrogate"],
)
def test_the_example_is_shown_only_when_utf8_can_encode_it(
    value: str, shown: dict[str, str] | None
) -> None:
    op = OPERATIONS_BY_NAME["memory.get"]
    arguments = {"org": "o", "namespace": "n", "agent": "a", "key": value}
    missing = [{"type": "missing", "loc": ("memory_key",), "msg": "Field required"}]
    message, data = feedback(op, arguments, missing)
    assert data["unknown"] == {"key": "memory_key"}
    assert data.get("example") == shown
    assert ("example:" in message) is (shown is not None)


# A key as long as an error's path holds one, of the characters whose escaped forms are
# the longest, with a line break.
_WIDE_KEY = "\U0001f600" * 63 + "\n"


@pytest.mark.parametrize(
    ("loc", "msg", "line"),
    [
        (("tags", 0), "Input should be a valid string", "tags.0: Input should be a valid string"),
        (("filter", "a b-c"), "Field required", "filter.a b-c: Field required"),
        (("filter", "a\nb"), "Field required", "filter.'a\\nb': Field required"),
        (("rules",), "Value error, no rule a\r\nb", "rules: 'no rule a\\r\\nb'"),
        (("filter", _WIDE_KEY), "Field required", f"filter.{_WIDE_KEY!r}: Field required"),
        (("rules",), "é" * 499 + "\n", "rules: (name not shown)"),
    ],
    ids=[
        "names-and-indexes",
        "a-printable-key",
        "a-line-break-in-a-key",
        "a-line-break-in-the-message",
        "a-key-at-its-length-bound",
        "a-message-that-cannot-be-listed",
    ],
)
def test_an_error_is_one_line_of_the_text(loc: tuple[Any, ...], msg: str, line: str) -> None:
    """Fails when an error makes more than one line of the text, or when a path or a
    message whose characters are all printable is not written as it is."""
    op = OPERATIONS_BY_NAME["memory.get"]
    arguments = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k"}
    message, _ = feedback(op, arguments, [{"type": "invalid", "loc": loc, "msg": msg}])
    lines = message.splitlines()
    assert lines[:3] == [
        "memory.get: invalid arguments.",
        f"{line} [invalid]",
        "required: memory_key",
    ]
    assert [text.partition(":")[0] for text in lines[3:]] == ["optional"]


def test_hidden_and_filled_identity_fields_are_never_named() -> None:
    for op in OPERATIONS_BY_NAME.values():
        names = set(required_args(op)) | set(optional_args(op))
        asked = {"namespace"} if arg_check.asks_namespace(op.name) else set()
        assert not names & (IDENTITY_KEYS - asked), op.name
        for n in names:
            extra = op.input_model.model_fields[n].json_schema_extra
            assert not (isinstance(extra, dict) and extra.get("x-mcp-hidden")), (op.name, n)


def test_guesses_skip_a_nested_value_that_is_not_an_object() -> None:
    assert guesses(_model("memory.apply"), {"target": "k"}) == {}


def test_deep_nested_misspelling_suggests_and_unknown_key_omits_example() -> None:
    msg, data = _fail(
        "memory.apply",
        {
            "target": {"filter": {"key_prefix": "notes/", "tag_any": ["stale"]}},
            "action": "expire",
            "reason": "Retire stale notes",
            "limit": 100,
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.filter.tag_any: Extra inputs are not permitted" in msg
    assert "'target.filter.tag_any' — did you mean 'target.filter.tags_any'?" in msg
    assert data["unknown"] == {"target.filter.tag_any": "target.filter.tags_any"}
    assert data["example"]["target"]["filter"] == {
        "key_prefix": "notes/",
        "tags_any": ["stale"],
    }

    msg_unknown, data_unknown = _fail(
        "memory.apply",
        {
            "target": {"filter": {"key_prefix": "notes/", "protected": False}},
            "action": "expire",
            "reason": "Retire stale notes",
            "limit": 100,
            "expire": {"ttl_seconds": 60},
        },
    )
    assert "target.filter.protected: Extra inputs are not permitted" in msg_unknown
    assert data_unknown["unknown"] == {"target.filter.protected": None}
    assert "example" not in data_unknown

    msg_label, data_label = _fail(
        "memory.apply",
        {
            "target": {"keys": ["notes/a"]},
            "action": "label",
            "reason": "Drop tag",
            "label": {"tags": ["keep"], "op": "remove"},
        },
    )
    assert "label.op: Extra inputs are not permitted" in msg_label
    assert data_label["unknown"] == {"label.op": None}
    assert "example" not in data_label

    conflict = {
        "target": {"filter": {"tags_any": ["a"], "tag_any": ["b"]}},
        "action": "delete",
        "reason": "r",
        "limit": 10,
    }
    near = guesses(_model("memory.apply"), conflict)
    assert near == {"target.filter.tag_any": "target.filter.tags_any"}
    assert example(OPERATIONS_BY_NAME["memory.apply"], conflict, near) is None


# ---------------------------------------------------- over the MCP transport


def _patched(monkeypatch: pytest.MonkeyPatch, tool: str, ran: list[Any]) -> None:
    async def _handler(inp: Any) -> Any:
        ran.append(inp)
        return {}

    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME,
        tool,
        dataclasses.replace(mcp_call.TOOLS_BY_NAME[tool], handler=_handler),
    )

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "n", "agent": "claude-code"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr("server.transport.mcp_identity.caller_org", lambda auth: "o")


def test_validation_failure_is_a_tool_result_the_model_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "loom_working_memory_append"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    resp = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": {"separator": 3}}, auth=None)
    )
    result = resp["result"]
    assert result["isError"] is True and not ran
    text = result["content"][0]["text"]
    assert "addition: Field required" in text
    assert "separator:" in text
    assert "example:" not in text
    assert result["structuredContent"]["errors"]
    assert "example" not in result["structuredContent"]


def test_explicit_scope_does_not_get_a_scope_free_retry_example(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = "loom_memory_apply"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    args = {
        "namespace": "team-b",
        "agent": "project-agent",
        "target": {"memory_keys": ["test/x/a"]},
        "action": "expire",
        "reason": "Retire obsolete examples",
        "expire": {"ttl_seconds": 60},
    }
    resp = asyncio.run(mcp_call._call_tool(1, {"name": tool, "arguments": args}, auth=None))
    result = resp["result"]
    assert result["isError"] is True and not ran
    assert "did you mean 'target.keys'?" in result["content"][0]["text"]
    assert "example:" not in result["content"][0]["text"]
    assert "example" not in result["structuredContent"]


@pytest.mark.parametrize("arguments", [{}, {"namespace": "tracker-acme"}])
def test_a_tracker_call_naming_its_namespace_keeps_the_retry_example(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    """A tracker op's `namespace` is an argument MCP asks for, not a scope its defaults
    fill, so naming it keeps the retry example, which carries it."""
    tool = "loom_tracker_flaky"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    params = {"name": tool, "arguments": dict(arguments)}
    result = asyncio.run(mcp_call._call_tool(1, params, auth=None))["result"]
    assert result["isError"] is True and not ran
    namespace = arguments.get("namespace", "…")
    assert result["structuredContent"]["example"] == {"namespace": namespace, "test_name": "…"}


def test_a_refused_write_names_its_args(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = "loom_working_memory_delete"
    ran: list[Any] = []
    _patched(monkeypatch, tool, ran)
    resp = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": {"block": "loomcheck"}}, auth=None)
    )
    result = resp["result"]
    assert result["isError"] is True and not ran
    text = result["content"][0]["text"]
    assert "'block' → 'block_key'" in text and "optional: block_key" in text


# ------------------------------------------------------------ loom_op help


def test_help_rows_carry_optional_args() -> None:
    row = next(
        r
        for r in mcp_op.catalog("working_memory.append")["ops"]
        if r["op"] == "working_memory.append"
    )
    assert row["required"] == ["addition"]
    assert row["optional"] == ["block_key", "separator"]


def test_a_help_row_shows_a_nested_args_shape() -> None:
    row = next(r for r in mcp_op.catalog("memory.apply")["ops"] if r["op"] == "memory.apply")
    assert row["required"][0] == "target{keys|filter|search|rows}"


def test_an_unknown_op_answers_the_near_ops_with_their_args() -> None:
    req = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": "tracker.similiar"}},
    }
    _, resp = mcp_op.route(req, toolset=None, auth=None)
    assert resp is not None
    body = resp["result"]["structuredContent"]
    assert body["code"] == "UNKNOWN_OP" and body["did_you_mean"][0] == "tracker.similar"
    first = body["ops"][0]
    assert first["op"] == "tracker.similar" and "text" in first["optional"]


# ------------------------------------------------------------ lean results


def test_an_empty_top_level_list_stays_a_list() -> None:
    assert lean_result({"inboxes": []}, {}) == {"inboxes": []}
    # nested empties are still dropped
    assert lean_result({"items": [{"a": 1, "tags": []}]}, {}) == {"items": [{"a": 1}]}
    assert lean_result({"note": "", "meta": {}}, {}) == {}


def test_a_set_with_the_removed_await_verdict_is_served_and_names_it() -> None:
    """`await_verdict` waited for the per-write judge, which is gone: a client that still
    sends it is served, never refused, and told the argument was ignored."""
    from server.memory.api.models_crud import MemorySetInput

    op = OPERATIONS_BY_NAME["memory.set"]
    args = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "k", "value": "v"}
    args["await_verdict"] = True
    assert arg_check.named_argument_error(op, args) is None
    MemorySetInput.model_validate(args)
    body = arg_check.response_body(op, args, {"version": 1})
    assert body["ignored_args"] == ["await_verdict"] and "did_you_mean" not in body
