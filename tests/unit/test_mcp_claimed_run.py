"""An MCP `decision.record` that names no run carries the run the `X-Loom-Run-Id` header
claims, when that run is an active run of the caller in the connection's default
namespace; any other claim, any other op and a named run keep what the session stamp
left. A call of an SDK connection (`x-loom-caller-type: sdk`) that names no run of its own
(the `run_id` of `run.get` or `decision.pr_block` is the run it reads), or names the
claimed one, is filed under the claimed run, and a write the session run was stamped
into carries it instead; another caller type keeps the session run, which a code read
of a session with no claim begins and files its receipts under. A call that takes its
claim begins no session run. The check runs once the call is admitted and its answer
is kept for the caller's MCP session, but for a negative one a decision checks again. A
`run.complete` that names no run takes the claim unchecked, before validation, and its
handler answers for it, which leaves the run open, and answers a claim of the session's
own run as a run the ledger does not hold. Handlers, the run read and `run.begin` are
stubbed; no ClickHouse."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import NotFoundError
from server.core.ttl_cache import TtlCache
from server.observability import invocation, run_context
from server.operations.registry import OPERATIONS_BY_NAME
from server.tasks.domain.session_runs import is_reserved_run_id
from server.transport import gates, mcp_call, mcp_op, mcp_runs
from server.transport.mcp_schemas import shaped_input_schema
from tests.unit.mcp_probe import serve_probe
from tests.unit.test_run_report import _complete, _Ledger

DEFAULTS = {"org": "acme", "namespace": "home", "agent": "claude-code"}
CLAIM = "cc-1"
DECISION = {
    "category": "storage",
    "scenario": "where the run cache lives",
    "reasoning": "one process reads it",
    "outcome": "a process-local TTL cache",
}
MAYA = SimpleNamespace(subject="sa:maya", org="acme")


class _Checks:
    """The stubbed `claimed_active_run`: answers `answer` (or raises it) and records each
    (org, namespace, run) it was asked."""

    def __init__(self, answer: bool | Exception) -> None:
        self.answer = answer
        self.asked: list[tuple[str, str, str]] = []

    async def __call__(self, org: str, namespace: str, run_id: str) -> bool:
        self.asked.append((org, namespace, run_id))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    mcp_runs.reset()
    token = run_context.claimed_run_var.set("")
    ledger = run_context.ledger_run_var.set("")
    yield
    run_context.ledger_run_var.reset(ledger)
    run_context.claimed_run_var.reset(token)
    mcp_runs.reset()


@pytest.fixture(autouse=True)
def begun(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The session runs the calls began, in order: `run.begin` is stubbed."""
    runs: list[str] = []

    async def begin(run: mcp_runs.SessionRun, *, now: float, first: bool) -> None:
        runs.append(run.run_id)

    monkeypatch.setattr(mcp_runs, "_begin", begin)
    return runs


def _checks(monkeypatch: pytest.MonkeyPatch, answer: bool | Exception) -> _Checks:
    checks = _Checks(answer)
    monkeypatch.setattr(mcp_call, "claimed_active_run", checks)
    return checks


def _claimed(
    op_name: str,
    arguments: dict[str, Any],
    *,
    claim: str = CLAIM,
    session: str = "s",
    auth: Any = MAYA,
    session_stamps: bool = True,
    caller: str = "",
) -> tuple[mcp_call._AdmittedCall, str]:
    """One admitted `tools/call` of `op_name` in MCP session `session`, whose request
    claims `claim` and declares the caller type `caller`: the session stamp, which must
    fill `run_id` exactly when `session_stamps`, then the session run and claim step, as
    `_call_tool` runs them. Returns the call as the handler gets it, and the run its ledger
    rows name when the call names none."""
    op = OPERATIONS_BY_NAME[op_name]
    arguments = {**DEFAULTS, **arguments}
    run_context.set_claimed_run(claim)
    run_caller, stamped = mcp_call._stamp_session_run(op, arguments, DEFAULTS, session)
    assert stamped is session_stamps
    admitted = mcp_call._AdmittedCall(
        req_id=1,
        op=op,
        input_obj=op.input_model.model_validate(arguments),
        arguments=arguments,
        auth=auth,
        request_id="rq",
        mcp_session_id=session,
        rl_ns="home",
        rl_org="acme",
        target=gates.Target("acme", "home", "home", "home"),
        stamped_run=stamped,
    )

    async def run_step() -> str:
        served = await mcp_call._input_with_session_run(admitted, DEFAULTS, run_caller)
        assert served is admitted.input_obj
        await mcp_runs.drain_ledger_writes()
        return run_context.current_ledger_run()

    with invocation.bind({"caller_type": caller} if caller else {}):
        ledger_run = asyncio.run(run_step())
    return admitted, ledger_run


def _call(op_name: str, arguments: dict[str, Any], **kw: Any) -> mcp_call._AdmittedCall:
    return _claimed(op_name, arguments, **kw)[0]


def test_claimed_active_run_replaces_the_session_run(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = _checks(monkeypatch, True)
    call = _call("decision.record", DECISION)
    assert call.input_obj.run_id == call.arguments["run_id"] == CLAIM
    assert call.stamped_run, "the claimed run is left out of the replay hash"
    assert checks.asked == [("acme", "home", CLAIM)]


def test_a_team_decision_in_another_namespace_takes_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A team decision goes in the repository's trunk code namespace. The session stamps
    it there too, and the claim is still checked where the run lives: the connection's
    default namespace."""
    checks = _checks(monkeypatch, True)
    call = _call("decision.record", {**DECISION, "namespace": "code-acme"})
    assert call.input_obj.run_id == CLAIM
    assert checks.asked == [("acme", "home", CLAIM)]


@pytest.mark.parametrize("unstamped", ["begin-failed", "no-session"])
def test_an_unstamped_call_still_takes_the_claim(
    monkeypatch: pytest.MonkeyPatch, unstamped: str
) -> None:
    """The session stamp leaves no run while a failed begin waits out its interval, and
    on a request with no Mcp-Session-Id. The input still named none, so it takes the
    claim, kept out of the replay hash as a stamp is."""
    checks = _checks(monkeypatch, True)
    session = "s"
    if unstamped == "begin-failed":
        run_id = mcp_runs.session_label(session, DEFAULTS, mcp_runs.Caller().subject, "")
        mcp_runs._BEGIN_FAILED_AT.put(run_id, time.monotonic())
    else:
        session = ""
    call = _call("decision.record", DECISION, session=session, session_stamps=False)
    assert call.input_obj.run_id == call.arguments["run_id"] == CLAIM
    assert call.stamped_run
    assert checks.asked == [("acme", "home", CLAIM)]


@pytest.mark.parametrize("answer", [False, RuntimeError("run_state unreachable")])
def test_inactive_or_foreign_run_keeps_the_session_run(
    monkeypatch: pytest.MonkeyPatch, answer: bool | Exception
) -> None:
    """A claim that is no active run of the caller, or a check that fails, leaves the
    session's `mcp-` run, and the next decision checks again."""
    checks = _checks(monkeypatch, answer)
    for _ in range(2):
        call = _call("decision.record", DECISION)
        stamped = call.arguments["run_id"]
        assert is_reserved_run_id(stamped) and stamped.startswith("mcp-")
        assert call.input_obj.run_id == stamped
    assert len(checks.asked) == 2


def test_no_claim_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = _checks(monkeypatch, True)
    call = _call("decision.record", DECISION, claim="")
    assert call.input_obj.run_id == call.arguments["run_id"]
    assert call.input_obj.run_id.startswith("mcp-")
    assert checks.asked == []


@pytest.mark.parametrize("run_id", ["cx-7", CLAIM])
def test_named_run_is_kept(monkeypatch: pytest.MonkeyPatch, run_id: str) -> None:
    """A decision that names a run is not checked, the claimed run included."""
    checks = _checks(monkeypatch, True)
    call = _call("decision.record", {**DECISION, "run_id": run_id}, session_stamps=False)
    assert call.input_obj.run_id == call.arguments["run_id"] == run_id
    assert not call.stamped_run
    assert checks.asked == []


def test_other_ops_are_not_claimed(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = _checks(monkeypatch, True)
    call = _call("memory.set", {"memory_key": "k", "value": "v"})
    assert call.arguments["run_id"].startswith("mcp-")
    assert call.input_obj.run_id == call.arguments["run_id"]
    assert checks.asked == []


def test_positive_answer_is_cached_per_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """One check per caller's MCP session: another session, or a token of another subject
    or of another org claim sending the same session id, is checked on its own."""
    checks = _checks(monkeypatch, True)
    for _ in range(2):
        assert _call("decision.record", DECISION).input_obj.run_id == CLAIM
    assert len(checks.asked) == 1
    _call("decision.record", DECISION, session="s2")
    assert len(checks.asked) == 2
    _call("decision.record", DECISION, auth=SimpleNamespace(subject="sa:omar", org="acme"))
    assert len(checks.asked) == 3
    # The same subject under a token of every org, acting in the same org and namespace.
    every_org = SimpleNamespace(subject="sa:maya", org="*")
    for _ in range(2):
        assert _call("decision.record", DECISION, auth=every_org).input_obj.run_id == CLAIM
    assert len(checks.asked) == 4
    _call("decision.record", DECISION)
    assert len(checks.asked) == 4


def test_an_sdk_read_is_filed_under_the_claimed_run(
    monkeypatch: pytest.MonkeyPatch, begun: list[str]
) -> None:
    """The read's input names no run, since a `run_id` there filters; its ledger rows name
    the claimed run, and no session run begins."""
    checks = _checks(monkeypatch, True)
    call, ledger_run = _claimed(
        "search.query", {"query": "deploy"}, session_stamps=False, caller="sdk"
    )
    assert ledger_run == CLAIM
    assert "run_id" not in call.arguments and not call.stamped_run
    assert checks.asked == [("acme", "home", CLAIM)]
    assert begun == []


@pytest.mark.parametrize("op_name", ["run.get", "decision.pr_block"])
def test_an_sdk_read_of_another_run_is_filed_under_the_claimed_run(
    monkeypatch: pytest.MonkeyPatch, begun: list[str], op_name: str
) -> None:
    """`run.get` and `decision.pr_block` name in their `run_id` the run they read, which
    is no run of the caller's: on an SDK connection whose claim holds the call is filed
    under the claimed run, as over HTTP, and no session run begins. The run it reads
    stays in its input."""
    checks = _checks(monkeypatch, True)
    call, ledger_run = _claimed(op_name, {"run_id": "cx-7"}, session_stamps=False, caller="sdk")
    assert ledger_run == CLAIM
    assert call.input_obj.run_id == call.arguments["run_id"] == "cx-7"
    assert not call.stamped_run
    assert checks.asked == [("acme", "home", CLAIM)]
    assert begun == [] and len(mcp_runs._RUNS) == 0


@pytest.mark.parametrize("caller", ["sdk", ""])
def test_a_run_read_over_mcp_files_its_receipts_under_the_callers_run(
    monkeypatch: pytest.MonkeyPatch, begun: list[str], caller: str
) -> None:
    """Through `_call_tool`, with the run the transport binds: `run.get` of run `cx-7`
    files its receipts under the claimed run on an SDK connection whose claim holds, and
    begins no session run; on any other connection, under the session's run, which the
    call begins. Never under the run it reads."""
    from server.core import instances
    from server.memory.api.models_decision import DecisionRow
    from server.memory.app import after_write, read_receipts
    from server.memory.store import read_receipts as receipts_store
    from server.settings import settings
    from server.tasks.api.models_run import RunGetOutput
    from tests.unit.mcp_probe import serve_probe
    from tests.unit.test_read_receipts import _receipts_wrapper

    probe = serve_probe(monkeypatch)
    _checks(monkeypatch, True)
    op = OPERATIONS_BY_NAME["run.get"]
    decision = DecisionRow(memory_key="decision:cache", namespace="home", version=3)

    async def _get(_input: Any) -> RunGetOutput:
        return RunGetOutput(found=True, decisions=[decision])

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return DEFAULTS

    monkeypatch.setattr(_receipts_wrapper(op.handler), "__wrapped__", _get)
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    receipts: list[dict[str, Any]] = []
    monkeypatch.setattr(read_receipts.RECEIPTS, "enqueue", receipts.extend)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    live = [{"schema_version": receipts_store.MIGRATION_V2}]
    monkeypatch.setattr(instances, "live_rows", lambda: live)
    headers = {"x-loom-caller-type": caller} if caller else {}
    params = {"name": op.mcp_tool_name, "arguments": {"namespace": "home", "run_id": "cx-7"}}

    async def _go() -> dict[str, Any]:
        run_context.set_claimed_run(CLAIM)
        with invocation.mcp_call(params, headers, op.name, toolset="full"):
            out = await mcp_call._call_tool(
                1, params, auth=probe["tokens"]["alice"], mcp_session_id="s"
            )
        await mcp_runs.drain_ledger_writes()
        await after_write.drain()
        return out

    out = asyncio.run(_go())
    assert out["result"]["isError"] is False, out
    filed = {(r["operation"], r["item_key"], r["run_id"]) for r in receipts}
    if caller:
        assert filed == {("run.get", "decision:cache", CLAIM)} and begun == []
    else:
        [session_run] = begun
        assert session_run.startswith("mcp-")
        assert filed == {("run.get", "decision:cache", session_run)}


def test_a_code_only_sessions_reads_file_their_receipts_under_the_sessions_run(
    monkeypatch: pytest.MonkeyPatch, begun: list[str]
) -> None:
    """Through `_call_tool`: a session whose only calls are `code.search` and
    `code.symbol`, whose inputs take no run, begins the session's run on its first call,
    and both reads file their receipts under that run."""
    from server.code.api.models_search import CodeSearchOutput
    from server.code.api.models_symbol import CodeSymbolOutput
    from server.core import instances
    from server.memory.app import after_write, read_receipts
    from server.memory.store import read_receipts as receipts_store
    from server.settings import settings
    from tests.unit.receipt_fakes import code_unit
    from tests.unit.test_read_receipts import _receipts_wrapper

    probe = serve_probe(monkeypatch)
    answers = {
        "code.search": CodeSearchOutput(results=[code_unit(lessons=[])], route="hybrid"),
        "code.symbol": CodeSymbolOutput(definitions=[code_unit(unit_id="u2", lessons=[])]),
    }
    for name, answer in answers.items():

        async def _read(_input: Any, answer: Any = answer) -> Any:
            return answer

        handler = _receipts_wrapper(OPERATIONS_BY_NAME[name].handler)
        monkeypatch.setattr(handler, "__wrapped__", _read)

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return DEFAULTS

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    receipts: list[dict[str, Any]] = []
    monkeypatch.setattr(read_receipts.RECEIPTS, "enqueue", receipts.extend)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    live = [{"schema_version": receipts_store.MIGRATION_V2}]
    monkeypatch.setattr(instances, "live_rows", lambda: live)
    calls = [("code.search", {"query": "q"}), ("code.symbol", {"name": "f"})]

    async def _go() -> None:
        for name, arguments in calls:
            op = OPERATIONS_BY_NAME[name]
            params = {"name": op.mcp_tool_name, "arguments": {"namespace": "home", **arguments}}
            with invocation.mcp_call(params, {}, op.name, toolset="full"):
                out = await mcp_call._call_tool(
                    1, params, auth=probe["tokens"]["alice"], mcp_session_id="s"
                )
            assert out["result"]["isError"] is False, out
        await mcp_runs.drain_ledger_writes()
        await after_write.drain()

    asyncio.run(_go())
    [session_run] = begun
    assert session_run.startswith("mcp-")
    assert {(r["operation"], r["item_key"], r["run_id"]) for r in receipts} == {
        ("code.search", "u1", session_run),
        ("code.symbol", "u2", session_run),
    }


def test_an_sdk_write_carries_the_claimed_run(
    monkeypatch: pytest.MonkeyPatch, begun: list[str]
) -> None:
    _checks(monkeypatch, True)
    call, ledger_run = _claimed("memory.set", {"memory_key": "k", "value": "v"}, caller="sdk")
    assert call.input_obj.run_id == call.arguments["run_id"] == ledger_run == CLAIM
    assert call.stamped_run, "the claimed run is left out of the replay hash"
    assert begun == []


def test_only_a_call_that_falls_back_to_the_session_run_begins_it(
    monkeypatch: pytest.MonkeyPatch, begun: list[str]
) -> None:
    """An SDK connection whose claim holds, on its reads and writes, and a decision that
    takes its claim begin no session run, so a helper's session leaves no empty run; the
    first call that falls back to the session run begins it."""
    _checks(monkeypatch, True)
    for _ in range(2):
        _claimed("search.query", {"query": "deploy"}, session_stamps=False, caller="sdk")
        _claimed("memory.set", {"memory_key": "k", "value": "v"}, caller="sdk")
        _claimed(
            "memory.set",
            {"memory_key": "k", "value": "v", "run_id": CLAIM},
            session_stamps=False,
            caller="sdk",
        )
        _call("decision.record", DECISION)
    assert begun == [] and len(mcp_runs._RUNS) == 0
    _, ledger_run = _claimed(
        "search.query", {"query": "deploy"}, claim="", session_stamps=False, caller="sdk"
    )
    assert ledger_run.startswith("mcp-") and begun == [ledger_run]


@pytest.mark.parametrize("caller", ["agent", ""])
def test_another_caller_keeps_the_session_run(monkeypatch: pytest.MonkeyPatch, caller: str) -> None:
    """A coding-agent plugin's connection claims its run on every call; only a decision
    takes it."""
    checks = _checks(monkeypatch, True)
    _, ledger_run = _claimed(
        "search.query", {"query": "deploy"}, session_stamps=False, caller=caller
    )
    write = _call("memory.set", {"memory_key": "k", "value": "v"}, caller=caller)
    assert ledger_run.startswith("mcp-")
    assert write.arguments["run_id"] == ledger_run
    assert checks.asked == []


@pytest.mark.parametrize("answer", [False, RuntimeError("run_state unreachable")])
def test_an_sdk_claim_that_does_not_hold_keeps_the_session_run(
    monkeypatch: pytest.MonkeyPatch, answer: bool | Exception, begun: list[str]
) -> None:
    _checks(monkeypatch, answer)
    _, ledger_run = _claimed(
        "search.query", {"query": "deploy"}, session_stamps=False, caller="sdk"
    )
    write = _call("memory.set", {"memory_key": "k", "value": "v"}, caller="sdk")
    assert ledger_run.startswith("mcp-") and begun == [ledger_run]
    assert write.input_obj.run_id == write.arguments["run_id"] == ledger_run


def test_an_sdk_connection_reads_a_claim_that_does_not_hold_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection that claims its run on every call reads a negative answer once an
    interval; a decision checks it again, so a run begun a moment ago is found, and its
    positive answer is then kept for every call."""
    checks = _checks(monkeypatch, False)
    for _ in range(2):
        _, ledger_run = _claimed(
            "search.query", {"query": "deploy"}, session_stamps=False, caller="sdk"
        )
        assert ledger_run.startswith("mcp-")
    assert len(checks.asked) == 1
    checks.answer = True
    assert _call("decision.record", DECISION, caller="sdk").input_obj.run_id == CLAIM
    _, ledger_run = _claimed(
        "search.query", {"query": "deploy"}, session_stamps=False, caller="sdk"
    )
    assert ledger_run == CLAIM
    assert len(checks.asked) == 2


def test_a_failed_check_is_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = _checks(monkeypatch, RuntimeError("run_state unreachable"))
    for _ in range(2):
        _claimed("search.query", {"query": "deploy"}, session_stamps=False, caller="sdk")
    assert len(checks.asked) == 2
    assert len(mcp_call._CLAIMED) == len(mcp_call._UNCLAIMED) == 0


def test_claims_that_do_not_hold_never_drop_another_callers_active_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any connection may declare itself an SDK and claim a fresh run on each call: those
    negative answers are kept apart, so another caller's active run stays kept even with
    room for one."""
    monkeypatch.setattr(mcp_call, "_CLAIMED", TtlCache(60.0, name="test.claimed", maxsize=1))
    asked: list[str] = []

    async def active(org: str, namespace: str, run_id: str) -> bool:
        asked.append(run_id)
        return run_id == CLAIM

    monkeypatch.setattr(mcp_call, "claimed_active_run", active)
    assert _call("decision.record", DECISION).input_obj.run_id == CLAIM
    omar = SimpleNamespace(subject="sa:omar", org="acme")
    for n in range(3):
        _claimed(
            "search.query",
            {"query": "deploy"},
            claim=f"fresh-{n}",
            auth=omar,
            session_stamps=False,
            caller="sdk",
        )
    _, ledger_run = _claimed(
        "search.query", {"query": "deploy"}, session_stamps=False, caller="sdk"
    )
    assert ledger_run == CLAIM
    assert asked == [CLAIM, "fresh-0", "fresh-1", "fresh-2"]


def test_an_sdk_call_that_names_a_run_keeps_it(
    monkeypatch: pytest.MonkeyPatch, begun: list[str]
) -> None:
    """A run other than the claimed one is the caller's own: the call is not checked and
    falls back to the session run."""
    checks = _checks(monkeypatch, True)
    call, ledger_run = _claimed(
        "memory.search", {"query": "q", "run_id": "r-9"}, session_stamps=False, caller="sdk"
    )
    assert call.input_obj.run_id == "r-9" and ledger_run != CLAIM
    assert checks.asked == []
    assert ledger_run.startswith("mcp-") and begun == [ledger_run]


@pytest.mark.parametrize(
    ("op_name", "arguments"),
    [("memory.set", {"memory_key": "k", "value": "v"}), ("decision.record", DECISION)],
)
def test_an_sdk_call_that_names_its_claimed_run_takes_it(
    monkeypatch: pytest.MonkeyPatch, begun: list[str], op_name: str, arguments: dict[str, Any]
) -> None:
    """The toolset helpers stamp the run they claim into a write: the write is filed under
    it with its arguments as sent, its run kept in the replay hash, and no session run
    begins."""
    checks = _checks(monkeypatch, True)
    call, ledger_run = _claimed(
        op_name, {**arguments, "run_id": CLAIM}, session_stamps=False, caller="sdk"
    )
    assert call.input_obj.run_id == call.arguments["run_id"] == ledger_run == CLAIM
    assert not call.stamped_run
    assert checks.asked == [("acme", "home", CLAIM)]
    assert begun == [] and len(mcp_runs._RUNS) == 0


def test_an_sdk_call_that_names_a_claim_that_does_not_hold_begins_the_session_run(
    monkeypatch: pytest.MonkeyPatch, begun: list[str]
) -> None:
    _checks(monkeypatch, False)
    call, ledger_run = _claimed(
        "memory.set",
        {"memory_key": "k", "value": "v", "run_id": CLAIM},
        session_stamps=False,
        caller="sdk",
    )
    assert call.input_obj.run_id == call.arguments["run_id"] == CLAIM
    assert ledger_run.startswith("mcp-") and begun == [ledger_run]


# ------------------------------------------------------------------ an agent's report


@pytest.fixture
def report(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Sends a `run.complete` over a connection that claims `claim`, by its own tool or
    through `loom_op`, and returns the answer and the runs the handler was given."""
    probe = serve_probe(monkeypatch)
    base = OPERATIONS_BY_NAME["run.complete"]
    runs: list[str] = []

    async def handler(input: Any) -> Any:
        runs.append(input.run_id)
        return base.output_model(run_id=input.run_id, status="active", duration_ms=1)

    def send(
        *,
        claim: str = CLAIM,
        defaults: bool = True,
        through_loom_op: bool = False,
        handled: Any = handler,
        **arguments: Any,
    ) -> tuple[dict[str, Any], list[str]]:
        async def caller_defaults(auth: Any, client_name: str | None = None) -> Any:
            return {**DEFAULTS, "namespace": "n"} if defaults else None

        op = dataclasses.replace(base, handler=handled)
        monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, op)
        monkeypatch.setattr(mcp_call, "_caller_defaults", caller_defaults)
        params = {"name": op.mcp_tool_name, "arguments": {"status": "completed", **arguments}}
        if through_loom_op:
            params = {
                "name": "loom_op",
                "arguments": {"op": op.name, "arguments": params["arguments"]},
            }
            call = {"id": 1, "method": "tools/call", "params": params}
            routed, early = mcp_op.route(call, toolset=None, auth=probe["tokens"]["alice"])
            assert early is None
            params = routed["params"]
        run_context.set_claimed_run(claim)
        out = asyncio.run(
            mcp_call._call_tool(
                1, params, auth=probe["tokens"]["alice"], mcp_session_id="s", client_name="cc"
            )
        )
        return out["result"], runs

    return send


@pytest.mark.parametrize("through_loom_op", [False, True])
@pytest.mark.parametrize("run", [{}, {"run_id": "-"}])
def test_a_report_that_names_no_run_takes_the_claim(
    report, run: dict[str, str], through_loom_op: bool
) -> None:
    answer, runs = report(through_loom_op=through_loom_op, **run)
    assert answer["isError"] is False, answer
    assert runs == [CLAIM]
    assert report(run_id="r-named")[1] == [CLAIM, "r-named"]


@pytest.mark.parametrize(
    "call",
    [{"claim": ""}, {"defaults": False, "org": "acme", "namespace": "n"}, {"namespace": "m"}],
)
def test_a_report_with_no_claim_to_take_is_refused(report, call: dict[str, Any]) -> None:
    """Never the session's own run: no claim, a caller with no defaults, and a namespace
    the claimed run is not in leave `run_id` missing."""
    answer, runs = report(**call)
    assert answer["isError"] is True and runs == []
    assert "run_id: Field required" in answer["content"][0]["text"]


def test_a_claim_the_ledger_does_not_hold_is_not_found(
    report, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.tasks.app import run as h

    async def absent(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(h.runs_store, "fetch_run", absent)
    answer, _ = report(handled=h.handle_run_complete)
    assert answer["isError"] is True
    assert answer["structuredContent"]["code"] == NotFoundError.code


def _refusal(answer: dict[str, Any], run_id: str) -> tuple[str, str]:
    """The code and the message of a refused call, with the id the message names taken
    out."""
    refused = answer["structuredContent"]
    return refused["code"], str(refused["message"]).replace(run_id, "<id>")


@pytest.mark.parametrize("named", [False, True])
def test_a_report_on_the_sessions_own_run_is_not_found(
    report, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    """The header is the caller's to set, so a claim is no more the transport's word than
    a `run_id` is: a report that takes or names the id of its session's run is answered
    as one the ledger does not hold, with the row there, and adds nothing to it."""
    from server.memory import store as memory_repo
    from server.tasks.app import run as h

    session_run = mcp_runs.session_label("s", DEFAULTS, "alice", "")
    assert is_reserved_run_id(session_run)
    ch = _Ledger(run_id=session_run, environment="mcp")
    ch.install(monkeypatch, "server.tasks.app.run")
    monkeypatch.setattr(memory_repo, "record_usage_event", ch.record)
    run = {"run_id": session_run} if named else {"claim": session_run}
    answer, _ = report(handled=h.handle_run_complete, memories_used=["a"], **run)
    assert answer["isError"] is True, answer
    assert answer["structuredContent"]["code"] == NotFoundError.code
    assert ch.events == [] and len(ch.versions) == 1 and ch.row["memories_used"] == []
    # The id apart, it is the answer to an ordinary id the ledger does not hold.
    ch.versions.clear()
    absent, _ = report(handled=h.handle_run_complete, memories_used=["a"], run_id="r-none")
    assert _refusal(answer, session_run) == _refusal(absent, "r-none")


def test_a_report_through_the_claim_leaves_the_run_to_the_application_that_began_it(
    report, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SDK's `run_scope` begins its run over HTTP with no plugin's `environment` and claims
    it on its agent's connection: the model's call must not decide how the scope ended."""
    from server.memory import store as memory_repo
    from server.tasks.app import run as h

    ch = _Ledger(environment="")
    ch.install(monkeypatch, "server.tasks.app.run")
    monkeypatch.setattr(memory_repo, "record_usage_event", ch.record)

    def model_says(**run: str) -> str:
        answer, _ = report(claim="r1", handled=h.handle_run_complete, memories_used=["a"], **run)
        return answer["structuredContent"]["status"]

    assert model_says() == ch.row["status"] == "active"
    end = _complete(status="failed", memories_used=["a", "b"])
    assert (end.status, end.already_closed, ch.row["status"]) == ("failed", False, "failed")
    # `a` was judged by the model's report, `b` by the scope's close.
    assert ch.counts() == [
        ("a", "used", 1),
        ("a", "evidence", 1),
        ("b", "used", 1),
        ("b", "harm", 1),
    ]


def test_a_call_that_names_the_claimed_run_closes_it(
    report, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.tasks.app import run as h

    ch = _Ledger(environment="")
    ch.install(monkeypatch, "server.tasks.app.run")
    answer, _ = report(claim="r1", run_id="r1", handled=h.handle_run_complete)
    assert answer["structuredContent"]["status"] == ch.row["status"] == "completed"


def test_the_listed_schema_lets_a_report_leave_the_run_out() -> None:
    schema = shaped_input_schema(OPERATIONS_BY_NAME["run.complete"])
    assert schema["required"] == ["status"] and "run_id" in schema["properties"]


def test_the_loom_op_catalog_lets_a_report_leave_the_run_out() -> None:
    """The row a client reads whose listing leaves the tool out."""
    row = mcp_op.catalog("run.complete")["ops"][0]
    assert (row["op"], row["required"]) == ("run.complete", ["status"])
    assert row["optional"].count("run_id") == 1
