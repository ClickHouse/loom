"""A paid `agent_events` row names its model on BOTH transports, and the
scope knobs a read was made with ride the args map.

Without them, spend cannot be attributed to a model or a read scope. These
tests assert the invariant through the same two emit paths production uses:
`observability.ledger.emit_agent_event` (HTTP) and
`transport.mcp_tools._emit_mcp_event` (MCP)."""

from __future__ import annotations

import contextvars
from typing import Any

import pytest

from server.core import request_work
from server.observability import cost_accumulator as _cost
from server.observability import ledger
from server.observability.events import AgentEvent


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


@pytest.fixture
def emitter(monkeypatch: pytest.MonkeyPatch) -> _Emitter:
    em = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: em)

    return em


_ASK_ARGS: dict[str, Any] = {
    "org": "acme",
    "namespace": "team",
    "agent": "bot",
    "user_id": "u1",
    "session_id": "s1",
    "query": "what did we decide about the cache",
    "top_k": 30,
    "read_scope": "namespace",
    "decompose": "auto",
    "world_knowledge": "forbid",
}


def _paid_ask() -> None:
    acc = _cost.begin_op()
    acc.add_llm("gpt-4.1-mini", 1200, 150)
    acc.add_embed("text-embedding-3-large", 40)


class _Result:
    def model_dump(self, **_: Any) -> dict[str, Any]:
        return {
            "answer": "we chose an LRU",
            "source": "synthesized",
            "abstain": False,
            "abstain_reason": "",
            "route_tier": "cheap",
            "grounding": "memory",
        }


def test_get_ledger_distinguishes_a_version_read_from_an_unchanged_poll(emitter: _Emitter) -> None:
    from server.memory.api.models_crud import MemoryGetOutput

    version = 2**53 + 1
    first = MemoryGetOutput(found=True, memory_id="m", version=version, value="first body")
    second = MemoryGetOutput(found=True, memory_id="m", version=version + 1, value="second body")
    poll = MemoryGetOutput(found=True, unchanged=True, memory_id="m", version=version + 1)
    metadata = MemoryGetOutput(found=True, memory_id="m", version=version + 1)
    metadata._projection = frozenset({"found", "unchanged", "memory_id", "version"})
    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
    for request, answer in enumerate((first, second, poll, metadata, MemoryGetOutput(found=False))):
        ledger.emit_agent_event(
            op_name="memory.get",
            identity=identity,
            request_id=f"req-{request}",
            latency_ms=1,
            success=True,
            error_code="",
            raw_args={"run_id": "r", "memory_key": "rule"},
            result=answer,
        )

    first_row, second_row, polled, metadata_row, missing = emitter.events
    assert (first_row.run_id, first_row.request_id, first_row.args["out_memory_id"]) == (
        "r",
        "req-0",
        "m",
    )
    assert first_row.args["out_version"] == str(version)
    assert second_row.args["out_version"] == str(version + 1)
    assert first_row.args["out_unchanged"] == second_row.args["out_unchanged"] == "false"
    assert polled.args["out_version"] == second_row.args["out_version"]
    assert polled.args["out_unchanged"] == "true"
    assert metadata_row.args["out_unchanged"] == "false"
    assert missing.args["out_found"] == "false"
    assert "first body" not in first_row.args.values()


@pytest.mark.parametrize("complete", [True, False])
def test_the_review_brief_ledger_row_records_its_complete_flag(
    emitter: _Emitter, complete: bool
) -> None:
    from server.code.api.models_review import CodeReviewBriefOutput

    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"}
    for op_name, result in (
        ("code.review_brief", CodeReviewBriefOutput(complete=complete)),
        ("knowledge.query", {"complete": True}),
    ):
        ledger.emit_agent_event(
            op_name=op_name,
            identity=identity,
            request_id="req",
            latency_ms=1,
            success=True,
            error_code="",
            raw_args={},
            result=result,
        )
    brief, other = emitter.events
    assert brief.args["out_complete"] == str(complete).lower()
    assert "out_complete" not in other.args  # another op's `complete` means something else


def test_http_row_names_model_and_scope(emitter: _Emitter) -> None:
    _paid_ask()
    ledger.emit_agent_event(
        op_name="memory.ask",
        identity={k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")},
        request_id="r1",
        latency_ms=12,
        success=True,
        error_code="",
        raw_args=_ASK_ARGS,
        result=_Result(),
    )
    (ev,) = emitter.events
    assert ev.upstream_cost_usd > 0
    assert ev.model == "gpt-4.1-mini" and ev.llm_calls == 1
    assert ev.args["read_scope"] == "namespace"
    assert ev.args["top_k"] == "30"
    assert ev.args["decompose"] == "auto"
    assert ev.args["world_knowledge"] == "forbid"
    assert ev.args["out_source"] == "synthesized"
    assert ev.args["out_abstain"] == "false"
    assert ev.args["out_grounding"] == "memory"
    assert ev.args["out_route_tier"] == "cheap"
    # the question itself never lands on the row
    assert ev.args["query"].startswith("sha256:")


def test_mcp_row_is_the_same_row(emitter: _Emitter) -> None:
    from server.transport.mcp_tools import _emit_mcp_event

    def answered() -> None:
        # The gate placed the call in its namespace, so the row keeps its arguments.
        request_work.begin().admitted = ("acme", "team")
        _paid_ask()
        _emit_mcp_event(
            "memory.ask",
            dict(_ASK_ARGS),
            15,
            True,
            "",
            "mcp-r2",
            result=_Result(),
        )

    contextvars.copy_context().run(answered)
    (ev,) = emitter.events
    assert ev.operation == "memory.ask" and ev.agent == "bot"
    assert ev.upstream_cost_usd > 0
    assert ev.model == "gpt-4.1-mini" and ev.llm_calls == 1
    assert ev.args["read_scope"] == "namespace" and ev.args["out_source"] == "synthesized"


def test_unpaid_row_has_no_model_and_that_is_the_invariant(emitter: _Emitter) -> None:
    """The alert `upstream_cost_usd > 0 AND model = ''` must be silent for
    an abstain that made no LLM call: cost 0, model ''."""
    acc = _cost.begin_op()
    acc.add_embed("text-embedding-3-large", 40)
    ledger.emit_agent_event(
        op_name="memory.ask",
        identity={k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")},
        request_id="r3",
        latency_ms=5,
        success=True,
        error_code="",
        raw_args=_ASK_ARGS,
        result={"source": "abstained", "abstain": True, "abstain_reason": "no memories matched"},
    )
    (ev,) = emitter.events
    assert ev.model == "" and ev.llm_calls == 0
    assert ev.args["out_abstain"] == "true"
    assert "out_abstain_reason" not in ev.args  # free text stays off the row
    # embeddings are priced: the row is not free, but the model column is
    # for LLM attribution and stays empty — the alert must therefore test
    # llm_calls > 0, not cost > 0, when embeddings are priced.
    assert ev.embedding_tokens == 40


def test_sweep_pass_leaves_a_worker_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.expiry import ExpiryResult, emit_sweep_event
    from server.observability import events as ev_mod

    em = _Emitter()
    monkeypatch.setattr(ev_mod, "get_emitter", lambda: em)
    res = ExpiryResult(scanned=12, tombstoned=7, demoted=3, anonymized=1, locked_skipped=1)
    emit_sweep_event(res, latency_ms=88)
    (ev,) = em.events
    assert ev.kind == "worker" and ev.operation == "memory.sweep_expired"
    assert ev.success and ev.error_code == ""
    assert ev.args["scanned"] == "12" and ev.args["tombstoned"] == "7"
    assert ev.args["demoted"] == "3" and ev.args["anonymized"] == "1"
    assert ev.args["locked_skipped"] == "1" and ev.args["failed"] == "0"
    assert ev.args["dry_run"] == "false" and ev.args["source"] == "worker"

    em.events.clear()
    emit_sweep_event(ExpiryResult(scanned=2, failures=["boom"]), latency_ms=3)
    (ev,) = em.events
    assert not ev.success and ev.error_code == "PARTIAL" and ev.args["failed"] == "1"


# --- an error row names its exception ---------------------------------------


def test_error_row_names_its_exception_bounded(emitter: _Emitter) -> None:
    _paid_ask()
    boom = KeyError("status")
    ledger.emit_agent_event(
        op_name="memory.set_from_messages",
        identity={k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")},
        request_id="r2",
        latency_ms=9000,
        success=False,
        error_code="INTERNAL_ERROR",
        raw_args=_ASK_ARGS,
        error=boom,
    )
    (ev,) = emitter.events
    assert ev.args["error_class"] == "KeyError"
    # the quoted span is redacted: the key name a caller sent never lands on the row
    assert ev.args["error"] == "'…'"
    assert ev.success is False and ev.error_code == "INTERNAL_ERROR"


def test_a_refusal_with_a_label_of_its_own_names_it(emitter: _Emitter) -> None:
    """Fails when a grants-only bot's refused read leaves no trace of why on its row: the
    row names the refusal's own bounded label beside its class."""
    from server.auth.bot_flags import BotFlagRefusal

    identity = {k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")}
    for error in (BotFlagRefusal("no", reason="grants_only_read"), PermissionError("no")):
        ledger.emit_agent_event(
            op_name="code.search",
            identity=identity,
            request_id="r3",
            latency_ms=1,
            success=False,
            error_code="AUTH_INSUFFICIENT",
            raw_args={},
            error=error,
        )
    refused, plain = emitter.events
    assert refused.args["error_class"] == "BotFlagRefusal"
    assert refused.args["refusal"] == "grants_only_read"
    assert "refusal" not in plain.args


def test_error_message_is_first_line_redacted_and_bounded() -> None:
    from server.observability.event_args import bounded_error

    cls, msg = bounded_error(ValueError('bad value "Lisbon 2021" for key\nsecond line'))
    assert cls == "ValueError" and msg == "bad value '…' for key"
    cls, msg = bounded_error(RuntimeError("x" * 500))
    assert cls == "RuntimeError" and len(msg) == 200 and msg.endswith("…")
    assert bounded_error("plain text") == ("str", "plain text")


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("duplicate node id " + repr("x' secret\""), "duplicate node id '…'"),
        ("names " + repr("x'y'z\" secret") + " twice", "names '…'"),
        ('bad value "a \\"quoted\\" secret" here', "bad value '…'"),
        ("refuses 'a\\' and 'secret' here", "refuses '…'"),
        ("refuses 'a\\\\\\' and 'secret' here", "refuses '…'"),
        ("cannot open 'C:\\Users\\secret\\' today", "cannot open '…'"),
        ("refuses 'it's the secret of users' here", "refuses '…'"),
        ("refuses 'it's secret.' for the caller's group", "refuses '…'"),
        ("'alice's and 'secret's grants", "'…'"),
        ("principal 'secret's grants cover nothing", "principal '…'"),
        ("org 'secret''s owner claim is spent", "org '…'"),
        ("the holders' bound refuses 'secret' here", "the holders'…'"),
        ("the holders' bound can't be read", "the holders'…'"),
        ("cannot open 'secret' or 'other", "cannot open '…'"),
        ("refuses 'the first line of a secret", "refuses '…'"),
        ("refuses 'the user's secret line", "refuses '…'"),
        ("refuses \"the user's secret line", "refuses '…'"),
        ("value 'a 5\" secret disk", "value '…'"),
        ("value 'I don't think it's the secret they're after", "value '…'"),
        ('bad {"k": "x", "j": "it\'s secret', "bad {'…'"),
        ('refuses "say "secret" now" here', "refuses '…'"),
        ("don't use ' in 'secret's name", "don'…'"),
        ("'tis 'secret's row", "'…'"),
        ("a 5\" disk named 'secret'", "a 5'…'"),
        ("kind'secret's row is unread", "kind'…'"),
        ("kind's-secret' is unread", "kind'…'"),
        ("kind'd-secret.' row 'x' and y'", "kind'…'"),
        ("header b'secret' is refused", "header b'…'"),
        ("header b's-secret' is refused", "header b'…'"),
        ("header b't secret' is refused", "header b'…'"),
        ("header b's.' is refused", "header b'…'"),
        ("principal b's secret's grants cover it", "principal b'…'"),
        ("bad [b't secret', b's other']", "bad [b'…'"),
        ("refuses b'x secret", "refuses b'…'"),
        ("refuses b'/etc/secret", "refuses b'…'"),
        ("x's key 'secret' fails", "x'…'"),
        ("caller's ''secret ' isn't valid", "caller'…'"),
        ('caller\'s ""secret"" isn\'t valid', "caller'…'"),
        ('refuses xy" secret', "refuses xy'…'"),
        ("refuses xy'secret", "refuses xy'…'"),
        ("CAN'T OPEN 'secret'", "CAN'…'"),
    ],
    ids=[
        "escaped_single",
        "escaped_twice",
        "escaped_double",
        "raw_backslash",
        "three_raw_backslashes",
        "value_ending_in_a_raw_backslash",
        "apostrophe_in_the_value",
        "apostrophe_in_the_value_then_a_possessive",
        "possessives_of_two_values",
        "possessive_of_a_value",
        "possessive_mark_after_a_closed_value",
        "plural_before_a_value",
        "plural_then_a_contraction",
        "unclosed_after_a_pair",
        "unclosed",
        "unclosed_with_an_apostrophe",
        "unclosed_double_with_an_apostrophe",
        "unclosed_with_an_inch_mark",
        "unclosed_with_contractions",
        "unclosed_inside_a_list_of_pairs",
        "marks_of_one_kind_inside_a_value",
        "contraction_then_a_single_mark",
        "elision_at_the_start",
        "inch_mark_before_a_value",
        "no_space_before",
        "no_space_before_a_word_ending",
        "no_space_before_then_a_pair",
        "bytes",
        "bytes_with_a_word_ending",
        "bytes_with_a_word_ending_and_a_space",
        "bytes_ending_in_a_stop",
        "bytes_then_a_possessive",
        "list_of_bytes",
        "unclosed_bytes",
        "unclosed_bytes_of_a_path",
        "possessive_after_one_character",
        "empty_pair_before_a_value",
        "empty_double_pair_before_a_value",
        "lone_double_mark_after_a_letter",
        "lone_mark_before_a_word_character",
        "upper_case_ending",
    ],
)
def test_error_message_ends_at_the_first_mark_of_a_line_it_cannot_pair(
    text: str, kept: str
) -> None:
    """Where a mark stands outside the spans, a span's closing mark stands directly before
    a word character, or a backslash escapes a mark, a span may end inside a value and the
    line may hold a value it does not close: one `'…'` stands for everything from the
    line's first mark to its end. Fails when the row keeps a part of a value the message
    quoted."""
    from server.observability.event_args import bounded_error

    assert bounded_error(ValueError(text)) == ("ValueError", kept)
    assert "secret" not in kept and "other" not in kept


def test_error_message_keeps_no_bytes_value_an_exception_echoes() -> None:
    """The `repr` of bytes opens its value directly after a letter, and each line here
    ends at that mark. Fails when the row keeps a part of a bytes value an exception of
    the standard library echoes."""
    import ipaddress

    from server.observability.event_args import bounded_error

    def raised(call: Any) -> tuple[str, str]:
        try:
            call()
        except Exception as e:  # noqa: BLE001 — the case reads whatever the call raises
            return bounded_error(e)
        raise AssertionError("the call raised nothing")

    assert raised(lambda: int(b"s secret")) == (
        "ValueError",
        "invalid literal for int() with base 10: b'…'",
    )
    assert raised(lambda: float(b"t secret")) == (
        "ValueError",
        "could not convert string to float: b'…'",
    )
    assert raised(lambda: ipaddress.ip_address(b"s secret")) == ("ValueError", "b'…'")
    assert raised(lambda: {}[b"d secret"]) == ("KeyError", "b'…'")
    assert raised(lambda: {}[b"s"]) == ("KeyError", "b'…'")
    assert raised(lambda: open(b"s secret/ll")) == (
        "FileNotFoundError",
        "[Errno 2] No such file or directory: b'…'",
    )


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (
            "the namespace's policy refuses 'secret-value' for this caller",
            "the namespace's policy refuses '…' for this caller",
        ),
        ("caller's 'secret-value' isn't valid", "caller's '…' isn't valid"),
        ("can't open 'secret'; they've moved 'other'", "can't open '…'; they've moved '…'"),
        ("I'm refusing 'secret' here", "I'm refusing '…' here"),
        (
            "they'd open 'secret'; we're past 'other'; it'll fail",
            "they'd open '…'; we're past '…'; it'll fail",
        ),
        ("v2's key 'secret' fails", "v2's key '…' fails"),
        ("eu-1's key 'secret' fails", "eu-1's key '…' fails"),
        ("café's key 'secret' fails", "café's key '…' fails"),
        ("'a/b/' doesn't exist", "'…' doesn't exist"),
        ('{"a": "it\'s"} and \'b\'', "{'…': '…'} and '…'"),
    ],
    ids=[
        "before",
        "around",
        "two_values",
        "first_person",
        "other_endings",
        "after_a_digit",
        "after_a_digit_alone",
        "after_a_letter_outside_ascii",
        "after_a_value",
        "inside_a_span",
    ],
)
def test_error_message_reads_a_words_apostrophe_as_part_of_the_word(text: str, kept: str) -> None:
    """The apostrophe of a contraction or possessive, after two word characters, a digit
    or the word "I", opens no span and is no mark left over: the spans beside it are
    replaced one by one and the words between them stay. Fails when a line that holds
    one loses the words that say what was refused."""
    from server.observability.event_args import bounded_error

    assert bounded_error(ValueError(text)) == ("ValueError", kept)


def test_error_message_with_marks_it_can_pair_keeps_the_words_between_them() -> None:
    """Spans whose marks pair are replaced one by one, an empty one too; a line whose only
    mark is a word's apostrophe, or ends a word, stays as it is; a value that ends in a
    backslash, written with two, escapes no mark."""
    from server.observability.event_args import bounded_error

    paired = bounded_error(ValueError("edge 'a' -> 'b' names no node"))[1]
    assert paired == "edge '…' -> '…' names no node"
    assert bounded_error(ValueError("got ''"))[1] == "got '…'"
    assert bounded_error(ValueError("WHERE k = 'it''s' fails"))[1] == "WHERE k = '…''…' fails"
    for alone in (
        "the row can't be read",
        "Part p1's request is longer than 4096 characters as JSON.",
        "Part 1's request is longer than 4096 characters as JSON.",
        "the 5' rail is refused",
        "the repositories' grants could not be read",
        'a 5" disk is refused',
    ):
        assert bounded_error(ValueError(alone))[1] == alone
    doubled = bounded_error(ValueError("'alice' cannot read 'o/a\\\\'; cannot fork from it"))[1]
    assert doubled == "'…' cannot read '…'; cannot fork from it"


def test_a_validation_message_it_cannot_pair_ends_the_row_at_the_whole_texts_first_mark() -> None:
    """The bound reads the joined text of a request's validation errors as one line. Fails
    when the row keeps an error that stands after a message whose marks do not pair, or
    text after the first mark of an error before it."""
    from server.observability.event_args import bounded_error, validation_error_text

    text = validation_error_text(
        [
            {"loc": ("body", "name"), "msg": "Value error, cannot read 'secret or the rest"},
            {"loc": ("body", "limit"), "msg": "Input should be greater than 0"},
        ]
    )
    assert "limit: Input should be greater than 0" in text
    assert bounded_error(text) == ("str", text[: text.index("'")] + "'…'")
    paired = text.replace("'secret", "'secret'")
    assert bounded_error(paired) == ("str", paired.replace("'secret'", "'…'"))
    after = validation_error_text(
        [
            {"loc": ("body", "kind"), "msg": "Input should be 'fact' or 'decision'"},
            {"loc": ("body", "name"), "msg": "Value error, cannot read 'secret or the rest"},
        ]
    )
    assert bounded_error(after) == ("str", "body.kind: Input should be '…'")


def test_an_identifier_error_keeps_no_identifier_of_a_line_it_cannot_pair() -> None:
    """Fails when the identifier rule keeps a span of a line whose marks do not pair: the
    span may be a part of a value, as after the prefix of a bytes value."""
    from server.observability.event_args import bounded_error

    unpaired = AttributeError("'Lisbon' object has no attribute 'it's'")
    assert bounded_error(unpaired) == ("AttributeError", "'…'")
    assert bounded_error(ImportError("cannot import name b's-secret' from 'pkg'"))[1] == (
        "cannot import name b'…'"
    )


def test_identifier_errors_keep_their_identifiers_and_nothing_else() -> None:
    """The quoted span of a NameError / UnboundLocalError /
    ImportError is a Python name, not caller text; redacting it would make the
    row useless (an UnboundLocalError reading `'…'`)."""
    from server.observability.event_args import bounded_error

    cls, msg = bounded_error(
        UnboundLocalError("cannot access local variable 'summary_hits' where it is not associated")
    )
    assert cls == "UnboundLocalError" and "'summary_hits'" in msg
    cls, msg = bounded_error(ImportError("cannot import name 'fetch_x' from 'server.memory.app.y'"))
    assert msg == "cannot import name 'fetch_x' from 'server.memory.app.y'"
    # a quoted span that is not identifier-shaped is still redacted, even on these classes
    cls, msg = bounded_error(AttributeError("'Lisbon 2021' object has no attribute 'foo'"))
    assert msg == "'…' object has no attribute 'foo'"
    # other classes keep the full redaction
    cls, msg = bounded_error(KeyError("user_secret"))
    assert msg == "'…'"
    # a word's apostrophe beside the identifiers leaves them as they are
    named = AttributeError("'Lisbon' object's attribute 'foo' is unset")
    assert bounded_error(named)[1] == "'Lisbon' object's attribute 'foo' is unset"


def test_success_row_carries_no_error_keys(emitter: _Emitter) -> None:
    ledger.emit_agent_event(
        op_name="memory.get",
        identity={k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")},
        request_id="r3",
        latency_ms=5,
        success=True,
        error_code="",
        raw_args=_ASK_ARGS,
        error=RuntimeError("ignored on success"),
    )
    (ev,) = emitter.events
    assert "error_class" not in ev.args and "error" not in ev.args


def test_paid_error_reaches_the_counter(emitter: _Emitter, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import metrics

    seen: list[str] = []
    monkeypatch.setattr(metrics, "record_paid_error", seen.append)
    _paid_ask()
    ledger.emit_agent_event(
        op_name="memory.set_from_messages",
        identity={k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")},
        request_id="r4",
        latency_ms=9000,
        success=False,
        error_code="RATE_LIMITED",
        raw_args=_ASK_ARGS,
    )
    assert seen == ["memory.set_from_messages"]
    # an unpaid failure is not a paid error (fresh accumulator, nothing spent)
    _cost.begin_op()
    ledger.emit_agent_event(
        op_name="memory.get",
        identity={k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")},
        request_id="r5",
        latency_ms=3,
        success=False,
        error_code="AUTH_INSUFFICIENT",
        raw_args=_ASK_ARGS,
    )
    assert len(seen) == 1


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_code_delivery_counts_reach_both_transport_ledgers(
    emitter: _Emitter, transport: str
) -> None:
    result = {
        "definitions": [{"body": "abc", "lessons": [{"excerpt": "note", "code_state": "fresh"}]}]
    }
    _cost.begin_op()
    if transport == "mcp":
        from server.transport.mcp_tools import _emit_mcp_event

        _emit_mcp_event("code.symbol", _ASK_ARGS, 12, True, "", "code-read", result=result)
    else:
        ledger.emit_agent_event(
            op_name="code.symbol",
            identity={
                k: _ASK_ARGS[k] for k in ("org", "namespace", "agent", "user_id", "session_id")
            },
            request_id="code-read",
            latency_ms=12,
            success=True,
            error_code="",
            result=result,
            transport="http",
        )
    (event,) = emitter.events
    assert event.args["out_source_chars"] == "3"
    assert event.args["out_lesson_rows"] == "1"
    assert event.args["out_lesson_fresh"] == "1"
    assert "abc" not in str(event.args) and "note" not in str(event.args)


def test_a_body_run_names_the_http_row_only_where_the_ops_input_declares_one(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request's receipts read the run from the op's input, else from `X-Loom-Run-Id`,
    and its op ledger row names the same run: the header's on `knowledge.get`, whose
    input has no `run_id`, whatever the body carries, and the body's on `memory.get`,
    which declares it. A row that read the raw body names `body-run` for the document
    read, a run none of that request's receipts has."""
    import dataclasses

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import http as http_mod
    from tests.unit.mcp_probe import serve_probe

    emit_event = http_mod._emit_event
    serve_probe(monkeypatch)  # the token and admission stubs; it also stubs the row
    monkeypatch.setattr(http_mod, "_emit_event", emit_event)
    monkeypatch.setattr(ledger, "_event_hold", None)
    # Each op's own arguments, and the fields of its answer that have no default.
    reads = {
        "knowledge.get": ({"source_uri": "doc://a"}, {"source_uri": "doc://a"}),
        "memory.get": ({"agent": "planner", "memory_key": "k"}, {}),
    }
    served = []
    for name, (_, answer) in reads.items():
        base = OPERATIONS_BY_NAME[name]

        async def handler(input: Any, base: Any = base, answer: Any = answer) -> Any:
            return base.output_model(found=False, **answer)

        served.append(dataclasses.replace(base, handler=handler))
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", served)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    client = TestClient(app)

    headers = {"Authorization": "Bearer alice", "X-Loom-Run-Id": "header-run"}
    named = {"org": "acme", "namespace": "n", "run_id": "body-run"}
    for name, (arguments, _) in reads.items():
        answered = client.post(f"/v1/{name}", json={**named, **arguments}, headers=headers)
        assert answered.status_code == 200, answered.text
    assert [(event.operation, event.run_id) for event in emitter.events] == [
        ("knowledge.get", "header-run"),
        ("memory.get", "body-run"),
    ]


def _private_row(emitter: _Emitter, op_name: str, result: Any) -> dict[str, str]:
    ledger.emit_agent_event(
        op_name=op_name,
        identity={"org": "o", "namespace": "n", "agent": "a", "user_id": "-", "session_id": "-"},
        request_id=f"req-{len(emitter.events)}",
        latency_ms=1,
        success=True,
        error_code="",
        raw_args={"calls": [{"op": "n/tickets/open_by_owner", "params": {"owner": "ana"}}]},
        result=result,
    )
    args = emitter.events[-1].args
    # Nothing of the request reaches the row: neither its arguments nor their digest.
    assert not {"calls", "_sha256"} & args.keys()
    return {k: v for k, v in args.items() if k.startswith("out_")}


def test_a_live_query_row_keeps_its_call_count_and_the_formats_served(emitter: _Emitter) -> None:
    from server.live.api.models import LiveCallResult, LiveCallStats, LiveQueryOutput

    table = LiveCallResult(
        id="c0",
        op="n/tickets/open_by_owner",
        status="ok",
        columns=[("title", "String")],
        rows=[["Broken export"]],
        row_count=1,
        stats=LiveCallStats(elapsed_ms=12, upstream_calls=2),
    )
    args = _private_row(emitter, "live.query", LiveQueryOutput(request_id="r", calls=[table]))
    assert args == {"out_calls": "1", "out_upstream_calls": "2", "out_format": "table"}

    def call(rows: Any, row_count: int, status: str = "ok", sent: int = 1) -> dict[str, Any]:
        return {
            "status": status,
            "columns": [["title", "String"]],
            "rows": rows,
            "row_count": row_count,
            "stats": {"elapsed_ms": 3, "upstream_calls": sent},
        }

    refused = call(None, 0, status="refused")  # a refused call returned no rows
    del refused["stats"]
    mixed = {
        "calls": [
            call("title\nBroken export\n", 1),
            call([{"title": "Broken export"}], 1, sent=0),  # a cached answer
            refused,
            call([], 0),
        ]
    }
    assert _private_row(emitter, "live.query", mixed) == {
        "out_calls": "4",
        "out_upstream_calls": "2",
        "out_format": "csv,objects",
    }
    assert _private_row(emitter, "live.query", {"calls": [call([], 0)]})["out_format"] == ""
    # A flag is no count: neither a `true` row count nor a `true` upstream count counts.
    flagged = {**call([["Broken export"]], 1), "row_count": True, "stats": {"upstream_calls": True}}
    assert _private_row(emitter, "live.query", {"calls": [flagged]}) == {
        "out_calls": "1",
        "out_upstream_calls": "0",
        "out_format": "",
    }
    # An answer without a list of calls measures nothing.
    assert _private_row(emitter, "live.query", {"status": "ok"}) == {"out_status": "ok"}
    assert _private_row(emitter, "live.query", {"calls": [call("a\n", 1)] * 257}) == {}


def test_another_payload_free_row_keeps_only_its_status(emitter: _Emitter) -> None:
    result = {"status": "ok", "calls": [{"rows": [["Broken export"]], "row_count": 1}]}
    assert _private_row(emitter, "knowledge.source.live", result) == {"out_status": "ok"}


def test_the_live_call_bound_is_the_live_query_inputs() -> None:
    from server.live.api.models import CALLS_WIRE_MAX

    assert ledger._LIVE_CALLS_MAX == CALLS_WIRE_MAX


def test_the_part_statuses_a_row_keeps_are_the_call_statuses() -> None:
    from typing import get_args

    from server.live.api.models import CallStatus

    assert set(get_args(CallStatus)) == ledger.CALL_STATUSES


def _composite(name: str, parts: list[tuple[str, str, int]], **over: Any) -> dict[str, Any]:
    return {
        "id": name,
        "op": f"n/composite/{name}",
        "status": "ok",
        "composite": {"name": name, "digest": name[0] * 64, "receipt": "r" * 64},
        "parts": [{"id": p, "kind": "search", "status": s, "elapsed_ms": ms} for p, s, ms in parts],
        **over,
    }


def test_a_live_query_row_keeps_each_composite_parts_status_and_milliseconds(
    emitter: _Emitter,
) -> None:
    from server.core.read_envelope import Coverage
    from server.live.api.models import CompositePart, LiveCallResult, LiveQueryOutput

    read = Coverage(complete=True, summary="")
    blockers = CompositePart(
        id="blockers", kind="search", status="ok", coverage=read, elapsed_ms=12
    )
    late = CompositePart(id="fixes", kind="fetch", status="cut_off", coverage=read, elapsed_ms=1500)
    composite = LiveCallResult(
        id="c0", op="n/composite/blocker_fixes", status="partial", parts=[blockers, late]
    )
    live = LiveCallResult(id="c1", op="n/events/daily", status="ok", rows=[[1]], row_count=1)
    answer = LiveQueryOutput(request_id="r", calls=[composite, live])
    row = _private_row(emitter, "live.query", answer)
    assert row["out_composite_parts"] == "ok:12,cut_off:1500"
    assert row["out_composite_part_states"] == "cut_off=1,ok=1"
    # Over dicts alike, in call order; neither a part's id nor a composite's name is kept.
    weekly = _composite("weekly", [("rows", "ok", 3)])
    both = {"calls": [_composite("blocker_fixes", [("blockers", "ok", 12)]), weekly]}
    row = _private_row(emitter, "live.query", both)
    assert {k: v for k, v in row.items() if k.startswith("out_composite")} == {
        "out_composite_parts": "ok:12,ok:3",
        "out_composite_part_states": "ok=2",
    }
    assert not {"blockers", "rows", "weekly", "blocker_fixes"} & {
        word for value in row.values() for word in value.replace(":", ",").split(",")
    }
    # A call without parts adds nothing.
    assert "out_composite_parts" not in _private_row(emitter, "live.query", {"calls": [live]})


def test_the_composite_measurements_are_bounded_and_closed(emitter: _Emitter) -> None:
    calls = [_composite(f"read{i}", [(f"part{j}", "ok", 7) for j in range(12)]) for i in range(6)]
    row = _private_row(emitter, "live.query", {"calls": calls})
    assert row["out_composite_parts"].split(",") == ["ok:7"] * 32
    assert row["out_composite_part_states"] == "ok=72"
    # A status outside the closed set, and a time that is no count, name nothing.
    odd = _composite("odd", [("a", "the plan for acme", 5), ("b", "ok", True)])
    row = _private_row(emitter, "live.query", {"calls": [odd]})
    assert row["out_composite_parts"] == "other:5,ok:0"
    assert row["out_composite_part_states"] == "ok=1,other=1"
