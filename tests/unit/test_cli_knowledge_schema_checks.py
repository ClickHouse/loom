"""`loom knowledge schema-checks list|run`: the bodies and timeouts each command sends,
what it prints, which answers stop the loop, the waits it takes and its exit code.

The scripted server answers each target from its own list of answers. Every 200 answer
is built through the op's output model, so a field the server renames fails here."""

from __future__ import annotations

import argparse
import json
import threading
from typing import Any

import pytest

from server.cli import knowledge_schema_checks as cli
from server.cli import knowledge_source
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    PreconditionFailedError,
    RateLimitedError,
    ValidationError,
)
from server.operations.registry import OPERATIONS_BY_NAME

LIST = "knowledge.schema_checks.list"
RUN = "knowledge.schema_checks.run"
COMMON = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", "t"]
AT = "2030-01-02T03:04:05Z"

Answer = tuple[int, dict[str, Any]]
Target = tuple[str, str, str]


def _served(op: str, payload: dict[str, Any]) -> Answer:
    """A 200 answer as the op serves it."""
    model = OPERATIONS_BY_NAME[op].output_model
    return 200, json.loads(model.model_validate(payload).model_dump_json())


def _refused(error: LoomServerError) -> Answer:
    """A refusal as the HTTP transport serves the server's error."""
    return error.status_code, {"detail": error.to_detail()}


def _last(outcome: str) -> dict[str, Any]:
    return {
        "result_id": "r1",
        "outcome": outcome,
        "checked_at": AT,
        "of_current_content": True,
        "of_current_definition": True,
    }


def _summary(target: Target, state: str = "passed") -> dict[str, Any]:
    kind, key, agent = target
    ran = state in ("passed", "drift", "unable")
    return {
        "target_kind": kind,
        "target_key": key,
        "agent": agent,
        "source": "warehouse",
        "definition_id": "d1",
        "defined_at": AT,
        "of_current_content": state not in ("missing", "out_of_date"),
        "state": state,
        "last_result": _last(state) if ran else None,
    }


def _listed(
    targets: list[Target], states: list[str] | None = None, counts: dict[str, Any] | None = None
) -> Answer:
    states = states or ["passed"] * len(targets)
    items = [_summary(t, s) for t, s in zip(targets, states, strict=True)]
    return _served(LIST, {"items": items, "counts": counts or {"total": len(items)}})


def _ran(
    target: Target,
    outcome: str = "passed",
    reason: str | None = None,
    ok_count: int = 3,
    findings: list[dict[str, Any]] | None = None,
) -> Answer:
    kind, key, agent = target
    item = {
        **_summary(target, outcome),
        "objects": [{"database": "db", "table": "t", "column": "c"}],
        "defined_by": "admin",
    }
    result = {
        "result_id": "r1",
        "definition_id": "d1",
        "source": "warehouse",
        "outcome": outcome,
        "reason": reason,
        "checked_at": AT,
        "checked_by": "runner",
        "of_current_content": True,
        "of_current_definition": True,
        "target_version": 7,
        "target_version_text": "7",
        "ok_count": ok_count,
        "findings": findings or [],
    }
    return _served(RUN, {"item": item, "result": result})


def _finding(column: str, finding: str, expected: str = "", live: str = "") -> dict[str, Any]:
    return {
        "database": "db",
        "table": "events",
        "column": column,
        "finding": finding,
        "expected": expected,
        "live_type": live,
    }


CONFLICT = _refused(PreconditionFailedError("the check is attached to earlier content"))
DETACHED = _refused(ValidationError("a has no schema check"))
NO_ANSWER: Answer = (0, {"detail": "URLError: refused"})


def _named(status: int, body: dict[str, Any] | None = None) -> Answer:
    """An answer that is not about one target: no Loom answer, or a status with Loom's
    envelope and no wait."""
    if status == 0:
        return NO_ANSWER
    return status, body or {"detail": {"code": "SOME_CODE", "message": "refused"}}


class Scripted:
    """A server that records every call and answers each target from its own list of
    answers, and a sleep that records each wait."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.sleeps: list[float] = []
        self.lists: list[Answer] = []
        self.runs: dict[Target, list[Answer]] = {}
        self.in_flight = 0
        self.overlapped = False
        self.threads: set[int] = set()

    def post(
        self, base: str, op: str, body: dict[str, Any], token: str, timeout: float | None = None
    ) -> Answer:
        self.in_flight += 1
        self.overlapped = self.overlapped or self.in_flight > 1
        self.threads.add(threading.get_ident())
        # None: the command left `post_op`'s own default in place.
        self.calls.append({"op": op, "body": body, "timeout": timeout})
        try:
            if op == LIST:
                return self.lists.pop(0)
            assert op == RUN, f"an op the command should not call: {op}"
            target = (body["target_kind"], body["target_key"], body.get("agent", "-"))
            answers = self.runs[target]
            assert answers, f"a call the test did not script: {target}"
            return answers.pop(0)
        finally:
            self.in_flight -= 1

    def targets(
        self, *scripts: tuple[Target, list[Answer]], states: list[str] | None = None
    ) -> None:
        """List these targets, in this order, and answer each from its own script."""
        self.runs = {target: list(answers) for target, answers in scripts}
        self.lists = [_listed([target for target, _ in scripts], states)]

    def run_calls(self) -> list[Target]:
        return [
            (c["body"]["target_kind"], c["body"]["target_key"], c["body"].get("agent", "-"))
            for c in self.calls
            if c["op"] == RUN
        ]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Scripted:
    scripted = Scripted()
    monkeypatch.setattr(knowledge_source, "connect", lambda args: (args.token, "flag"))
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", scripted.post)
    monkeypatch.setattr(cli, "_sleep", scripted.sleeps.append)
    return scripted


def _go(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_schema_checks_cli(parser.add_subparsers())
    args = parser.parse_args(["schema-checks", *argv])
    return int(args.func(args))


def _all() -> int:
    return _go(["run", "--all", *COMMON])


A: Target = ("memory", "a", "-")
B: Target = ("memory", "b", "bot")
C: Target = ("document", "docs://c", "-")
D: Target = ("document", "docs://d", "-")


def test_list_prints_one_line_a_check_and_the_served_counts(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    # Under a filter the counts cover every attached check, so they differ from the items.
    counts = {"total": 9, "by_state": {"drift": 1, "never_run": 2, "passed": 6}}
    server.lists = [_listed([A, B], ["drift", "never_run"], counts)]
    assert _go(["list", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "drift\tmemory\ta\t-\twarehouse\t2030-01-02T03:04:05Z",
        "never_run\tmemory\tb\tbot\twarehouse\t-",
        "total 9\tdrift 1\tnever_run 2\tpassed 6",
    ]


def test_list_sends_the_states_it_was_given(server: Scripted) -> None:
    server.lists = [_listed([]), _listed([])]
    assert _go(["list", "--state", "drift", "--state", "unable", *COMMON]) == 0
    assert _go(["list", *COMMON]) == 0
    scope = {"org": "acme", "namespace": "docs"}
    assert server.calls == [
        {"op": LIST, "body": {**scope, "state": ["drift", "unable"]}, "timeout": None},
        {"op": LIST, "body": scope, "timeout": None},
    ]


def test_a_namespace_with_no_check_lists_the_count_line_only(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.lists = [_listed([])]
    assert _go(["list", *COMMON]) == 0
    assert capsys.readouterr().out.splitlines() == ["total 0"]


def test_a_key_with_a_control_character_is_printed_escaped(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile: Target = ("memory", "a\tb\nc\x1b[2Jd", "-")
    server.lists = [_listed([hostile])]
    server.runs = {hostile: [_ran(hostile)]}
    assert _go(["list", *COMMON]) == 0
    assert _go(["run", hostile[1], "--kind", "memory", *COMMON]) == 0
    escaped = "a\\tb\\nc\\x1b[2Jd"
    assert capsys.readouterr().out.splitlines() == [
        f"passed\tmemory\t{escaped}\t-\twarehouse\t2030-01-02T03:04:05Z",
        "total 1",
        f"passed\tmemory\t{escaped}\t-\t3",
    ]


def test_run_sends_the_target_and_the_ops_timeout(server: Scripted) -> None:
    server.runs = {B: [_ran(B)], A: [_ran(A)]}
    assert _go(["run", "b", "--kind", "memory", "--agent", "bot", *COMMON]) == 0
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 0
    scope = {"org": "acme", "namespace": "docs", "target_kind": "memory"}
    assert server.calls == [
        {"op": RUN, "body": {**scope, "target_key": "b", "agent": "bot"}, "timeout": 135},
        # Without --agent the op's default applies.
        {"op": RUN, "body": {**scope, "target_key": "a"}, "timeout": 135},
    ]
    assert cli.RUN_TIMEOUT_S == OPERATIONS_BY_NAME[RUN].client_timeout_s == 135


def test_all_runs_every_listed_target_in_the_lists_order(server: Scripted) -> None:
    states = ["missing", "passed", "out_of_date", "never_run"]
    server.targets((C, [CONFLICT]), (D, [_ran(D)]), (A, [CONFLICT]), (B, [_ran(B)]), states=states)
    assert _all() == 4
    assert server.calls[0] == {
        "op": LIST,
        "body": {"org": "acme", "namespace": "docs"},
        "timeout": None,
    }
    assert [c["op"] for c in server.calls] == [LIST, RUN, RUN, RUN, RUN]
    assert server.run_calls() == [C, D, A, B]
    scope = {"org": "acme", "namespace": "docs"}
    assert server.calls[4]["body"] == {
        **scope,
        "target_kind": "memory",
        "target_key": "b",
        "agent": "bot",
    }
    assert {c["timeout"] for c in server.calls[1:]} == {cli.RUN_TIMEOUT_S}


UNABLE_A = _ran(A, "unable", reason="timeout", ok_count=0)
DRIFT_B = _ran(B, "drift", findings=[_finding("id", "column_missing")])


@pytest.mark.parametrize(
    ("scripts", "code"),
    [
        ([(A, [_ran(A)]), (B, [_ran(B)])], 0),
        ([(C, [_ran(C)]), (A, [UNABLE_A])], 3),
        ([(A, [UNABLE_A]), (C, [CONFLICT])], 4),
        ([(C, [CONFLICT]), (B, [DRIFT_B]), (A, [UNABLE_A])], 5),
        ([(B, [DRIFT_B]), (C, [_named(401)])], 5),
        ([(A, [_ran(A)]), (C, [NO_ANSWER])], 1),
    ],
    ids=["passed", "unable", "not-run", "drift", "drift-then-401", "passed-then-no-answer"],
)
def test_the_exit_code_is_the_worst_outcome(
    server: Scripted, scripts: list[tuple[Target, list[Answer]]], code: int
) -> None:
    server.targets(*scripts)
    assert _all() == code


def test_a_409_is_reported_for_its_target_and_the_loop_goes_on(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.targets((A, [CONFLICT]), (B, [_ran(B)]))
    assert _all() == 4
    assert capsys.readouterr().out.splitlines() == [
        "not_run\tmemory\ta\t-\t"
        "HTTP 409 PRECONDITION_FAILED: the check is attached to earlier content",
        "passed\tmemory\tb\tbot\t3",
        "listed 2\tpassed 1\tunable 0\tnot_run 1\tdrift 0\tunanswered 0",
    ]
    assert server.run_calls() == [A, B]


def test_a_check_detached_since_the_list_is_not_run(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.targets((A, [DETACHED]), (B, [_ran(B)]))
    assert _all() == 4
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "not_run\tmemory\ta\t-\tHTTP 422 VALIDATION_FAILED: a has no schema check"
    assert server.run_calls() == [A, B]


WAITS = [
    OverloadedError("this check ran a moment ago", retry_after_s=7),
    BackendUnavailableError("the write fence stayed busy", retry_after_s=7),
    RateLimitedError("over the namespace's rate", retry_after_s=7),
]


@pytest.mark.parametrize("error", WAITS, ids=[e.code for e in WAITS])
def test_a_503_waits_the_seconds_it_names_once(
    server: Scripted, capsys: pytest.CaptureFixture[str], error: LoomServerError
) -> None:
    server.runs = {A: [_refused(error), _ran(A)]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 0
    assert server.sleeps == [7]
    assert server.run_calls() == [A, A]

    server.sleeps.clear()
    server.calls.clear()
    capsys.readouterr()
    server.targets((A, [_refused(error), _refused(error)]), (B, [_ran(B)]))
    assert _all() == 4
    assert server.sleeps == [7]
    assert server.run_calls() == [A, A, B]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"not_run\tmemory\ta\t-\tHTTP {error.status_code} {error.code}: ")
    assert out[1] == "passed\tmemory\tb\tbot\t3"


def test_a_wait_of_less_than_a_second_is_one_second(server: Scripted) -> None:
    server.runs = {A: [_refused(OverloadedError("busy", retry_after_s=0)), _ran(A)]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 0
    assert server.sleeps == [1]


PAGE = "<html>Service Unavailable: POST /v1/knowledge.schema_checks.run for a</html>"


@pytest.mark.parametrize(
    "answer",
    [(503, {"detail": PAGE}), (503, {"detail": {"code": "OVERLOADED", "message": "draining"}})],
    ids=["a-string-detail", "no-seconds"],
)
def test_a_refusal_that_names_no_seconds_stops_the_loop(
    server: Scripted, capsys: pytest.CaptureFixture[str], answer: Answer
) -> None:
    server.targets((A, [answer]), (B, [_ran(B)]))
    assert _all() == 1
    assert server.sleeps == []
    assert server.run_calls() == [A]
    streams = capsys.readouterr()
    assert "html" not in streams.out + streams.err
    assert streams.err.startswith(f"{RUN} → HTTP 503 ")
    assert streams.out.splitlines() == [
        "listed 2\tpassed 0\tunable 0\tnot_run 0\tdrift 0\tunanswered 2"
    ]


def test_the_waits_of_one_command_stop_at_the_budget(server: Scripted) -> None:
    older = _refused(OverloadedError("not every replica records schema checks", retry_after_s=30))
    six: list[Target] = [("memory", f"k{n}", "-") for n in range(6)]
    server.targets(*[(target, [older, older]) for target in six])
    assert _all() == 4
    assert server.sleeps == [30, 30, 30, 30]
    assert sum(server.sleeps) == cli.WAIT_BUDGET_S
    calls = server.run_calls()
    assert [calls.count(target) for target in six] == [2, 2, 2, 2, 1, 1]


@pytest.mark.parametrize("status", [0, 401, 403, 404, 500])
def test_an_answer_that_is_not_about_one_target_stops_the_loop(
    server: Scripted, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    # A build without the op answers 404 with a string detail.
    answer = (404, {"detail": "Not Found"}) if status == 404 else _named(status)
    server.targets((A, [_ran(A)]), (B, [answer]), (C, [_ran(C)]), (D, [_ran(D)]))
    assert _all() == 1
    assert server.run_calls() == [A, B]
    streams = capsys.readouterr()
    (line,) = streams.err.splitlines()
    assert line.startswith(f"{RUN} → ")
    assert "stopped at memory b (agent bot)" in line
    assert "2 targets not called" in line
    assert streams.out.splitlines() == [
        "passed\tmemory\ta\t-\t3",
        "listed 4\tpassed 1\tunable 0\tnot_run 0\tdrift 0\tunanswered 3",
    ]


def test_one_target_that_gets_no_target_answer_exits_1(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.runs = {A: [_refused(AuthInsufficientError("writer needed on docs"))]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 1
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err.splitlines() == [
        f"{RUN} → HTTP 403 AUTH_INSUFFICIENT: writer needed on docs; stopped at memory a (agent -)"
    ]


def test_drift_prints_each_finding_and_unable_prints_its_reason(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    drift = [
        _finding("id", "column_missing", expected="UInt"),
        _finding("at", "type_changed", expected="DateTime", live="String"),
    ]
    refused = [_finding("secret", "not_granted")]
    server.targets(
        (A, [_ran(A, "drift", ok_count=1, findings=drift)]),
        (B, [_ran(B, "unable", reason="access_refused", ok_count=2, findings=refused)]),
        (C, [_ran(C, "unable", reason="timeout", ok_count=0)]),
    )
    assert _all() == 5
    assert capsys.readouterr().out.splitlines() == [
        "drift\tmemory\ta\t-\t2",
        "  column_missing\tdb.events.id\tUInt\t",
        "  type_changed\tdb.events.at\tDateTime\tString",
        "unable\tmemory\tb\tbot\taccess_refused",
        "  not_granted\tdb.events.secret\t\t",
        "unable\tdocument\tdocs://c\t-\ttimeout",
        "listed 3\tpassed 0\tunable 2\tnot_run 0\tdrift 1\tunanswered 0",
    ]


@pytest.mark.parametrize(
    ("answer", "shown"),
    [
        ((200, {"item": {}, "result": {"outcome": "skipped"}}), "skipped"),
        ((200, {"item": {}}), ""),
        ((200, {"result": "passed"}), ""),
    ],
    ids=["an-unknown-outcome", "no-result", "a-result-that-is-no-object"],
)
def test_an_outcome_this_build_does_not_know_is_never_exit_0(
    server: Scripted, capsys: pytest.CaptureFixture[str], answer: Answer, shown: str
) -> None:
    server.runs = {A: [answer]}
    assert _go(["run", "a", "--kind", "memory", *COMMON]) == 4
    assert capsys.readouterr().out.splitlines() == [f"not_run\tmemory\ta\t-\t{shown}"]


def test_no_check_attached_exits_0_and_runs_nothing(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    server.lists = [_listed([])]
    assert _all() == 0
    assert [c["op"] for c in server.calls] == [LIST]
    assert capsys.readouterr().out.splitlines() == ["No schema check is attached in docs."]


LIST_FAILURES = [
    _named(403),
    _named(500),
    NO_ANSWER,
    (200, {"detail": "a page"}),
    (200, {"items": ["memory"]}),
]
LIST_FAILURE_IDS = ["403", "500", "no-answer", "a-200-with-no-items", "items-that-are-no-checks"]


@pytest.mark.parametrize("answer", LIST_FAILURES, ids=LIST_FAILURE_IDS)
@pytest.mark.parametrize("command", [["list"], ["run", "--all"]], ids=["list", "run-all"])
def test_a_failed_list_exits_1_and_runs_nothing(
    server: Scripted, capsys: pytest.CaptureFixture[str], answer: Answer, command: list[str]
) -> None:
    server.lists = [answer]
    assert _go([*command, *COMMON]) == 1
    assert [c["op"] for c in server.calls] == [LIST]
    streams = capsys.readouterr()
    assert streams.out == ""
    (line,) = streams.err.splitlines()
    if answer[0] in (0, 200):
        assert line.startswith(f"{LIST} → no Loom answer: ")
    else:
        assert line == f"{LIST} → HTTP {answer[0]} SOME_CODE: refused"


def test_a_list_refused_with_a_wait_is_read_once_more(server: Scripted) -> None:
    server.lists = [_refused(OverloadedError("a head is unsettled", retry_after_s=1)), _listed([])]
    assert _go(["list", *COMMON]) == 0
    assert server.sleeps == [1]
    assert [c["op"] for c in server.calls] == [LIST, LIST]


@pytest.mark.parametrize(
    "argv",
    [
        ["run"],
        ["run", "a", "--kind", "memory", "--all"],
        ["run", "a"],
        ["run", "--all", "--kind", "memory"],
        ["run", "--all", "--agent", "bot"],
    ],
    ids=["neither", "both", "no-kind", "kind-with-all", "agent-with-all"],
)
def test_a_wrong_command_line_is_refused_before_any_request(
    server: Scripted, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    assert _go([*argv, *COMMON]) == 2
    assert server.calls == []
    streams = capsys.readouterr()
    assert streams.out == ""
    assert len(streams.err.splitlines()) == 1


@pytest.mark.parametrize("command", [["list"], ["run", "--all"], ["run", "a", "--kind", "memory"]])
def test_an_agent_without_a_token_is_refused(
    server: Scripted, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    monkeypatch.setattr(knowledge_source, "refused_for_agent", lambda source: True)
    assert _go([*command, *COMMON]) == 2
    assert server.calls == []


def test_the_token_is_never_printed(server: Scripted, capsys: pytest.CaptureFixture[str]) -> None:
    secret = "eyJhbGciOiJub25lIn0.c2VjcmV0.c2ln"
    flags = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", secret]
    server.runs = {A: [CONFLICT]}
    assert _go(["run", "a", "--kind", "memory", *flags]) == 4
    # A proxy's page that echoes the request it refused.
    page = f"<html>POST /v1/{RUN} Authorization: Bearer {secret}</html>"
    server.targets((A, [(502, {"detail": page})]), (B, [_ran(B)]))
    assert _go(["run", "--all", *flags]) == 1
    streams = capsys.readouterr()
    assert secret not in streams.out + streams.err
    assert f"{RUN} → HTTP 502 Bad Gateway; stopped at memory a (agent -)" in streams.err


def test_five_hundred_targets_with_refusals_and_a_server_that_stops_answering(
    server: Scripted, capsys: pytest.CaptureFixture[str]
) -> None:
    refused = _refused(OverloadedError("this check ran a moment ago", retry_after_s=10))

    def script(n: int) -> tuple[Target, list[Answer]]:
        target: Target = ("memory", f"k{n:03d}", "-")
        if n == 400:
            return target, [NO_ANSWER]
        if n % 11 == 0:
            return target, [CONFLICT]
        if n % 13 == 0:
            return target, [_ran(target, "drift", findings=[_finding("id", "column_missing")])]
        if n % 7 == 0:
            return target, [refused, _ran(target)]
        return target, [_ran(target)]

    scripts = [script(n) for n in range(1, 501)]
    server.targets(*scripts)
    assert _all() == 5
    assert [c["op"] for c in server.calls].count(LIST) == 1
    assert not server.overlapped
    assert server.threads == {threading.get_ident()}
    calls = server.run_calls()
    # No call follows the one that got no answer, and the calls are in the list's order.
    assert calls[-1] == scripts[399][0]
    assert calls == sorted(calls)
    assert {c for c in calls} == {target for target, _ in scripts[:400]}
    # Twelve waits of ten seconds; after them a refused target gets one call.
    assert server.sleeps == [10] * 12
    assert sum(server.sleeps) == cli.WAIT_BUDGET_S
    assert len(server.calls) == 413
    streams = capsys.readouterr()
    assert streams.out.splitlines()[-1] == (
        "listed 500\tpassed 299\tunable 0\tnot_run 72\tdrift 28\tunanswered 101"
    )
    assert "stopped at memory k400 (agent -)" in streams.err
    assert "100 targets not called" in streams.err


@pytest.mark.parametrize("argv", [["list"], ["run", "--all"], ["run", "a", "--kind", "memory"]])
def test_a_tokenless_401_says_to_sign_in_once(
    server: Scripted,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """Fails when a 401 to a call sent without a token ends the command with the refusal
    alone, or says to sign in more than once."""
    monkeypatch.setattr(knowledge_source, "connect", lambda args: ("", "none"))
    unauthorized: Answer = (401, {"detail": {"code": "AUTH_REQUIRED", "message": "no token"}})
    server.lists, server.runs = [unauthorized], {A: [unauthorized]}
    assert _go([*argv, "--namespace", "docs", "--org", "acme", "--server-url", "http://x"]) == 1
    shown = capsys.readouterr()
    err = shown.err.splitlines()
    assert err[0] == "not signed in; run `loom login`" and len(err) == 2
    assert err[1].startswith("knowledge.schema_checks.") and "HTTP 401 AUTH_REQUIRED" in err[1]
    assert shown.out == "" and len(server.calls) == 1
