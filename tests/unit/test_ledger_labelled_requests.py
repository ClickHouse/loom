"""The ledger row of a request that touched a labelled row keeps no payload.

A bot's write derived from a restricted read is stored in the target's derived shadow and
served only to a reader of every namespace it came from, but the request's row in
`loom.agent_events` is filed under the target, whose every reader reads the ledger
(`erasure.export`'s `agent_events`, `namespace.audit`'s hot keys). Its `memory_key` and
the identifiers, hashes and answer fields of its `args` name that row. So a request that
wrote, removed or was served such a row writes the row a payload-free op writes: its op,
run, timing, outcome, counters and spend, and nothing of its arguments or answer
(`request_work.args_withheld`). So does a replay of such a request's stored answer. The
row says its arguments are withheld (`ARGS_WITHHELD`), and a history policy leaf that
compares arguments reports protected history over it where it could change the verdict. In
an org that may hold a labelled row, a keyed call refused before its key's store answered,
by a rate tier, the history policy or the idempotency gate, keeps no argument either, and
in an org that holds none it keeps its arguments. A resend of a labelled answer that is
refused or runs with no key keeps none in any org, and each withheld row says so. A
payload-free op's row is as it is without labels.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
from server.auth import namespace_labels
from server.auth.jwt import AuthInfo
from server.core import audit_label, idempotency, ratelimit, request_work
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    NotFoundError,
    RateLimitedError,
    RunLabelUnavailableError,
    register_exception_handler,
)
from server.core.event_source import ARGS_WITHHELD
from server.core.nesting import MAX_NESTING
from server.identity.app import history_policy
from server.identity.app.namespace_autoregister import NewNameRefused
from server.identity.app.policy_gate import PolicyForbiddenError
from server.identity.domain import policy_rules
from server.identity.domain.policy_rules import PolicyDecision
from server.observability import event_args, ledger
from server.observability.events import AgentEvent
from server.operations import registry
from server.operations.base import Operation, Role
from server.settings import settings
from server.transport import gates, mcp_call
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.nesting_transports import Transports, probe, tool, wire
from tests.unit.test_ledger_row_handler_namespace import _authz_without_a_store, _Directory

_IDENTITY = {"org": "acme", "namespace": "c", "agent": "x", "user_id": "-", "session_id": "-"}
MEMORY_ID = "11111111-1111-1111-1111-111111111111"
# A labelled write's version row, as `memory.set` stores it in the target's shadow.
LABELLED = {
    "org": "acme",
    "namespace": "c~derived",
    "memory_id": MEMORY_ID,
    "memory_key": "summary",
    "input_namespaces": ["r1#0"],
    "label_set_id": 7,
    "reach_removed": [],
}
_SET = {
    "org": "acme",
    "namespace": "c",
    "agent": "x",
    "memory_key": "summary",
    "value": "v",
    "run_id": "run-7",
}
_ANSWER = {"memory_id": MEMORY_ID, "memory_key": "summary", "version": 3, "status": "stored"}


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


@pytest.fixture
def bag() -> Iterator[request_work.RequestWork]:
    """A request's work bag, bound for the test alone."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        yield work


@pytest.fixture
def row(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The ledger row a `memory.set` call of `_SET` answered with `_ANSWER` is written with."""
    emitter = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)

    def emitted(**overrides: Any) -> AgentEvent:
        ledger.emit_agent_event(
            **{
                "op_name": "memory.set",
                "identity": _IDENTITY,
                "request_id": "r",
                "latency_ms": 1,
                "success": True,
                "error_code": "",
                "memory_key": "summary",
                "raw_args": _SET,
                "result": _ANSWER,
                **overrides,
            }
        )
        return emitter.events[-1]

    return emitted


def _names(event: AgentEvent) -> bool:
    """Whether the row names the labelled row: its key or id, anywhere."""
    text = f"{event.memory_key} {event.args}"
    return "summary" in text or MEMORY_ID in text


def test_a_plain_request_keeps_its_arguments(bag: request_work.RequestWork, row: Any) -> None:
    assert not request_work.touched_labelled()
    event = row()
    assert event.memory_key == "summary" and event.args["memory_key"] == "summary"
    assert "_sha256" in event.args and event.args["out_memory_id"] == MEMORY_ID


def test_a_request_that_wrote_a_labelled_row_keeps_no_payload(
    bag: request_work.RequestWork, row: Any
) -> None:
    """The row keeps the call's op, outcome and spend, and nothing of its arguments (its
    key, its digest) or of its answer but the closed status."""
    audit_label.note(LABELLED)
    assert request_work.touched_labelled()
    event = row()
    assert event.operation == "memory.set" and event.success
    assert event.memory_key == "" and not _names(event), event
    assert "_sha256" not in event.args and "memory_key" not in event.args
    assert not [k for k in event.args if k.startswith("out_") and k != "out_status"]


def test_a_request_served_a_labelled_row_keeps_no_payload(
    bag: request_work.RequestWork, row: Any
) -> None:
    """A served row of a shadow with its label set or without it, one carrying a removal,
    and one whose namespace could not be read each make the row payload-free; a target
    row served with no removal, or without its label columns, does not."""
    for serve in (
        lambda: request_work.note_served_row("c~derived", label_set_id=7, reach_removed=[]),
        lambda: request_work.note_served_row("c~derived", label_set_id=None, reach_removed=None),
        lambda: request_work.note_served_row("c", label_set_id=None, reach_removed=["fin#0"]),
        request_work.note_served_unknown,
    ):
        with request_work.collect_served():
            serve()
        assert request_work.touched_labelled()
        assert not _names(row())
    with request_work.collect_served():
        request_work.note_served_row("c", label_set_id=None, reach_removed=[])
        request_work.note_served("c")
    assert not request_work.touched_labelled()
    assert _names(row())


def test_a_payload_free_row_keeps_its_run_and_its_counters_alone(
    bag: request_work.RequestWork, row: Any
) -> None:
    """The row keeps the run the call names, its counters, how its key answered it and the
    writer rule and kind of its label, closed words `doctor rollback` reads, and none of
    the sections or the cut the bag noted, which can name a document's address."""
    bag.ch_statements, bag.ch_read_rows, bag.pg_statements = 2, 40, 1
    bag.marked_sections = ["c~derived|s3://b/secret.md#intro"]
    bag.document_sections = ["c~derived|s3://b/secret.md#body"]
    bag.writer_rule, bag.writer_kind, bag.reply_cut = "person", "person", "chars:1:0"
    bag.idempotent_replay = "refused"
    plain = row()
    assert plain.args["out_marked_sections"] and plain.args["out_document_sections"]
    audit_label.note(LABELLED)
    event = row()
    assert event.run_id == "run-7" and not _names(event)
    assert (event.args["writer_rule"], event.args["writer_kind"]) == ("person", "person")
    assert "cut" not in event.args
    assert {k: v for k, v in event.args.items() if k.startswith("out_")} == {
        "out_ch_statements": "2",
        "out_ch_read_rows": "40",
        "out_ch_read_bytes": "0",
        "out_ch_elapsed_ms": "0.0",
        "out_pg_statements": "1",
        "out_pg_elapsed_ms": "0.0",
        "out_pg_wait_ms": "0.0",
        "out_idempotent_replay": "refused",
    }, event.args
    assert event.args[ARGS_WITHHELD] == "true"


def test_a_side_row_of_a_labelled_request_keeps_its_own_fields(
    bag: request_work.RequestWork, row: Any
) -> None:
    """A row of another kind the request emits, such as the deferred consistency verdict
    of `memory.ask`, carries no argument of the call and keeps the closed label every
    analysis groups by."""
    audit_label.note(LABELLED)
    event = row(
        op_name="memory.ask.consistency",
        memory_key="",
        raw_args=None,
        result={"consistency": "consistent", "consistency_score": 0.9},
        kind="verdict",
    )
    assert event.args["out_consistency"] == "consistent" and ARGS_WITHHELD not in event.args


def test_a_row_written_unnoted_leaves_the_ledger_row_whole(
    bag: request_work.RequestWork, row: Any
) -> None:
    """A version a write or delete leaves behind without serving it to its caller is not
    noted, so the caller's row keeps its own key."""
    with audit_label.unnoted():
        audit_label.note(LABELLED)
    assert not request_work.touched_labelled()
    assert row().memory_key == "summary"


def test_outside_a_request_nothing_is_touched() -> None:
    with request_work.bind(None):
        assert not request_work.touched_labelled()


class _KeyedIn(BaseModel):
    memory_key: str = ""


class _KeyedOut(BaseModel):
    ok: bool = True


async def _keyed_handler(inp: Any) -> _KeyedOut:
    return _KeyedOut()


_KEYED = Operation(
    name="memory.test_ledger_replay_probe",
    input_model=_KeyedIn,
    output_model=_KeyedOut,
    handler=_keyed_handler,
    idempotent=False,
    required_role=Role.WRITER,
)
_TARGET = gates.Target(org="acme", namespace="c", named_namespace="c", register_namespace="c")


def _keyed_call(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    """Note the key of a keyed call in the bound request, as each transport does before
    any gate whose refusal row keeps the call's arguments (`gates.key_sent`), for a token
    that names no org, so the org's label state is not read, and run its idempotency
    check, its store answering `answer`: a `CacheResult`, or the error it raised."""

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def _admitted(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(gates, "_stored_answer_admitted", _admitted)
    asyncio.run(gates.key_sent(_KEYED, "k", None))
    with contextlib.suppress(LoomServerError):
        asyncio.run(
            gates.idempotency_check(
                _KEYED, None, _TARGET, "k", _KeyedIn(memory_key="summary"), transport="http"
            )
        )


@pytest.mark.parametrize("touched", [True, False])
def test_a_replay_keeps_what_the_first_call_kept(
    bag: request_work.RequestWork, row: Any, monkeypatch: pytest.MonkeyPatch, touched: bool
) -> None:
    """A replay runs no handler, so the stored answer says whether its call touched a
    labelled row (`CacheHit.touched_labelled`): the replay of one that did keeps no payload,
    as the first call's row kept none, and the replay of one that did not keeps its key."""
    hit = idempotency.CacheHit(status_code=200, body=_ANSWER, headers={}, touched_labelled=touched)
    _keyed_call(monkeypatch, idempotency.CacheResult(hit=hit, conflict=False))
    event = row()
    assert event.args["out_idempotent_replay"] == "replayed"
    assert _names(event) is not touched
    assert (event.args.get(ARGS_WITHHELD) == "true") is touched


@pytest.mark.parametrize(
    "answer",
    [
        idempotency.CacheResult(hit=None, conflict=True, in_progress=True),
        idempotency.CacheResult(hit=None, conflict=True),
        idempotency.unanswered(),
        NotFoundError("the commit the answer is rebuilt from was erased"),
    ],
    ids=["in progress", "conflict", "store down", "erased commit"],
)
def test_a_keyed_call_refused_before_any_answer_keeps_no_argument(
    bag: request_work.RequestWork, row: Any, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    """A call whose key's first request still runs, that was sent with other arguments,
    whose store did not answer, or whose stored answer cannot be rebuilt because the commit
    it names was erased, repeats a call that may have touched a labelled row and runs
    nothing to tell: its row keeps no argument, whatever its op, and says so, so a history
    rule that compares arguments counts it as the call it may be."""
    _keyed_call(monkeypatch, answer)
    event = refused(row)
    assert event.memory_key == "" and not _names(event)
    assert event.args[ARGS_WITHHELD] == "true"


@pytest.mark.parametrize(
    "answer",
    [
        idempotency.CacheResult(hit=None, conflict=True, in_progress=True),
        idempotency.CacheResult(hit=None, conflict=True),
        idempotency.unanswered(),
        NotFoundError("the commit the answer is rebuilt from was erased"),
    ],
    ids=["in progress", "conflict", "store down", "erased commit"],
)
def test_a_keyed_call_refused_in_an_org_with_no_labelled_row_keeps_its_arguments(
    bag: request_work.RequestWork, row: Any, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    """In an org that holds no label set and no removal entry (`note_org_labels`), a keyed
    call refused before any answer is known repeats no labelled row: its row keeps its
    arguments, as a call's with no key does."""
    request_work.note_org_labels("acme", False)
    _keyed_call(monkeypatch, answer)
    event = refused(row)
    assert _names(event) and ARGS_WITHHELD not in event.args


def test_a_resend_of_a_labelled_answer_keeps_no_argument_in_any_org(
    bag: request_work.RequestWork, row: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored answer that recorded a labelled row is known to have touched one: its
    replay keeps no argument whatever the org's label state was read as."""
    request_work.note_org_labels("acme", False)
    hit = idempotency.CacheHit(status_code=200, body=_ANSWER, headers={}, touched_labelled=True)
    _keyed_call(monkeypatch, idempotency.CacheResult(hit=hit, conflict=False))
    event = row()
    assert not _names(event) and event.args[ARGS_WITHHELD] == "true"


def _label_sets(sets: tuple[tuple[str, int], ...], marks: tuple[tuple[str, str], ...]) -> LocalCH:
    """`loom.label_sets` holding, under org `acme`'s shadow `c~derived`, a set for each
    `(org, removed)` of `sets`, and `loom.acl_versions` a watermark row for each
    `(org, kind)` of `marks`."""
    inserts = [
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces, "
        f"first_at, actor, removed, version) VALUES ({org!r}, 'c~derived', {i}, ['r1#0'], "
        f"now64(3), 'x', {removed}, 1)"
        for i, (org, removed) in enumerate(sets, start=1)
    ]
    inserts += [
        f"INSERT INTO loom.acl_versions (org, kind) VALUES ({org!r}, {kind!r})"
        for org, kind in marks
    ]
    return LocalCH(ddl("label_sets"), ddl("acl_versions"), *inserts)


@pytest.mark.label_state
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("sets", "marks", "removals", "possible"),
    [
        ((), (), (), False),
        ((("acme", 0),), (), (), True),
        ((("acme", 1),), (), (), True),
        ((("other", 0),), (), (), False),
        ((), (("acme", namespace_labels.SETS),), (), True),
        ((), (("acme", "grants"), ("other", namespace_labels.SETS)), (), False),
        ((), (), ("entry",), True),
        ((), (), None, True),
        ((), (), "unread", True),
    ],
    ids=[
        "neither",
        "a live set",
        "a removed set",
        "another org's set",
        "the watermark of sets an erasure took",
        "another kind's or org's watermark",
        "a removal",
        "removals past the cap",
        "removals unread",
    ],
)
def test_an_org_may_hold_a_labelled_row_once_it_holds_a_set_or_a_removal(
    monkeypatch: pytest.MonkeyPatch,
    sets: tuple[tuple[str, int], ...],
    marks: tuple[tuple[str, str], ...],
    removals: Any,
    possible: bool,
) -> None:
    """On real SQL: an org may hold a labelled row when it holds a label set under any
    shadow, removed or not, so an org whose labels were removed after labelled writes still
    counts, or a removal entry; or when its removals cannot be read or hold more than the
    summary keeps. Another org's set does not count. An org whose watermark of label sets
    moved counts with no set: a user erasure takes the sets that hold the user's person
    entry and leaves the rows that carry them, and no erasure takes the watermark."""
    from server.core import ch, grant_cache

    grant_cache.clear()
    monkeypatch.setattr(ch, "get_client", lambda: _label_sets(sets, marks))

    async def _load_removals(org: str) -> Any:
        if removals == "unread":
            raise ConnectionError("the summary did not answer")
        return removals

    monkeypatch.setattr(namespace_labels, "_load_removals", _load_removals)
    assert asyncio.run(namespace_labels.may_hold_labelled_rows("acme")) is possible
    grant_cache.clear()


def test_unread_label_sets_count_as_a_labelled_org_and_are_warned_of_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A read of the org's label sets that fails counts as an org that may hold a labelled
    row. It is tried again once a watermark poll interval has passed, and warned of once
    however many reads fail; the read that succeeds then says so and gives the org's
    answer."""
    from server.core import grant_cache

    loads: list[str] = []
    held: list[bool] = []

    async def _load_any_set(org: str) -> bool:
        loads.append(org)
        if not held:
            raise ConnectionError("the label sets did not answer")
        return held[0]

    def poll_passes() -> None:
        namespace_labels._sets_unread_at["acme"] -= settings.acl_watermark_poll_seconds

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load_any_set", _load_any_set)
    caplog.set_level(logging.INFO, logger=namespace_labels.__name__)
    for _ in range(3):
        assert asyncio.run(namespace_labels.may_hold_labelled_rows("acme")) is True
    assert loads == ["acme"]
    poll_passes()
    assert asyncio.run(namespace_labels.may_hold_labelled_rows("acme")) is True
    assert loads == ["acme"] * 2
    held.append(False)
    poll_passes()
    assert asyncio.run(namespace_labels.may_hold_labelled_rows("acme")) is False
    assert loads == ["acme"] * 3 and "acme" not in namespace_labels._sets_unread_at
    logged = [r.levelno for r in caplog.records if r.name == namespace_labels.__name__]
    assert logged == [logging.WARNING, logging.INFO]
    grant_cache.clear()


def test_a_keyed_call_its_store_holds_no_answer_for_keeps_its_arguments(
    bag: request_work.RequestWork, row: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key the store holds no answer under runs the handler, which notes what it
    touches: once the store answered, the row keeps the call's arguments
    (`request_work.note_key_read`)."""
    _keyed_call(monkeypatch, idempotency.CacheResult(hit=None, conflict=False))
    event = row()
    assert _names(event) and ARGS_WITHHELD not in event.args


@pytest.mark.parametrize(
    "op",
    [
        dataclasses.replace(_KEYED, replays=False),
        dataclasses.replace(_KEYED, idempotent=True, required_role=Role.VIEWER),
    ],
    ids=["keeps no replay", "reads only"],
)
def test_a_key_the_store_never_reads_withholds_nothing(
    bag: request_work.RequestWork, row: Any, op: Operation
) -> None:
    """A key sent to an op whose store never answers it, one that keeps no replay or
    reads only, resends nothing: the row keeps the call's arguments from the start."""
    assert op.read_only or not op.replays
    asyncio.run(gates.key_sent(op, "k", "acme"))
    event = refused(row)
    assert _names(event) and ARGS_WITHHELD not in event.args


class _Named(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    memory_key: str = ""
    limit: int = 0


class _Found(BaseModel):
    found: bool = True


async def _found(_inp: Any) -> _Found:
    return _Found()


_CALL = {"org": "o", "namespace": "n", "agent": "a", "memory_key": "summary", "limit": 7}
_Served = tuple[Transports, Operation, list[Any]]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> _Served:
    """A probe op behind both transports, whose gate checks the namespace the call names
    (`n`, which the token reads), and the ledger rows the transports write."""
    rows: list[Any] = []
    _authz_without_a_store(monkeypatch)
    monkeypatch.setattr(event_args, "directory", lambda: _Directory())
    op = probe("test.keyed_resend_probe", _Named, _Found, _found)
    wired = wire(monkeypatch, [op], rows)
    register_exception_handler(wired.app)
    monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    return wired, op, rows


def _rate_tier_refuses(monkeypatch: pytest.MonkeyPatch) -> str:
    """The namespace rate tier is empty, for longer than an MCP call waits."""
    empty = ratelimit.CheckResult(
        allowed=False, retry_after_s=3600.0, limit=1.0, remaining=0.0, reset_s=3600.0
    )
    monkeypatch.setattr(gates, "rate_limit", lambda *_a, **_k: empty)
    return "RATE_LIMITED"


def _policy_refuses(monkeypatch: pytest.MonkeyPatch) -> str:
    """A history policy rule refuses every call."""

    async def _deny(*_a: Any, **_k: Any) -> None:
        denied = PolicyDecision("deny", ["rule-canary"], [], [], enforcing_rules=["rule-canary"])
        raise PolicyForbiddenError("denied by policy rule-canary on o/n", denied)

    monkeypatch.setattr(gates, "policy", _deny)
    return "POLICY_FORBIDDEN"


def _one_row(served: _Served, transport: str, key: str, body: dict[str, Any] | None = None) -> Any:
    """`body` (`_CALL` by default) sent over `transport` with the idempotency key `key`: the
    one row it left."""
    wired, op, rows = served
    before = len(rows)
    if transport == "http":
        wired.post(op, body or _CALL, key)
    else:
        wired.call(op, dict(body or _CALL), key)
    (row,) = rows[before:]
    return row


def _bot_cost_refuses(monkeypatch: pytest.MonkeyPatch) -> str:
    """The bot behind the call spent its daily cost."""

    async def _spent(*_a: Any, **_k: Any) -> None:
        raise RateLimitedError("the bot's daily cost is spent", reason="bot_daily_cost")

    monkeypatch.setattr(gates, "bot_cost", _spent)
    return "RATE_LIMITED"


def _admission_refuses(monkeypatch: pytest.MonkeyPatch) -> str:
    """The admission refuses a first write into a new name of another alphabet."""

    async def _new_name(*_a: Any, **_k: Any) -> None:
        raise NewNameRefused()

    monkeypatch.setattr(gates, "admitted", _new_name)
    return NewNameRefused.code


def _org_labels(monkeypatch: pytest.MonkeyPatch, possible: bool | dict[str, bool]) -> list[str]:
    """Each org the transports ask whether it may hold a labelled row, answered
    `possible`, or by org from it."""
    asked: list[str] = []

    async def _may_hold(org: str) -> bool:
        asked.append(org)
        return possible if isinstance(possible, bool) else possible[org]

    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows", _may_hold)
    return asked


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "org with no label"])
@pytest.mark.parametrize(
    "refusal",
    [_rate_tier_refuses, _bot_cost_refuses, _admission_refuses, _policy_refuses],
    ids=["rate tier", "bot cost", "admission", "history policy"],
)
def test_a_keyed_call_refused_before_its_key_is_read_keeps_no_argument(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str, labelled: bool, refusal: Any
) -> None:
    """A call sent with an idempotency key may resend one whose answer touched a labelled
    row. A gate that runs before its key's store answers, the rate tier, the bot's cost,
    the admission or the history policy, refuses it before anything can tell: in an org
    that may hold a labelled row its row keeps no argument and says so (`gates.key_sent`).
    In an org that holds none, it keeps its arguments, as the same call sent with no key
    does in either, and so does a keyed call its store answered with no stored answer. Only
    a keyed call asks about the org (`gates.note_key_org`)."""
    asked = _org_labels(monkeypatch, labelled)
    first = _one_row(served, transport, f"first-{transport}")
    assert first.success and first.args["memory_key"] == "summary"
    assert ARGS_WITHHELD not in first.args
    code = refusal(monkeypatch)
    for key in ("", f"first-{transport}", f"other-{transport}"):
        row = _one_row(served, transport, key)
        assert (row.success, row.error_code) == (False, code), key
        kept = not key or not labelled
        assert ("limit" in row.args) is kept, key
        assert (row.args.get("memory_key") == "summary") is kept, key
        assert (row.args.get(ARGS_WITHHELD) == "true") is not kept, key
        assert kept or row.memory_key == "", key
    assert asked == ["o"] * 3


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "org with no label"])
@pytest.mark.parametrize(
    "body",
    [{**_CALL, "memroy_key": "summary"}, {**_CALL, "limit": "many"}],
    ids=["misspelled argument", "invalid argument"],
)
def test_a_keyed_call_its_body_checks_refuse_keeps_its_arguments_in_an_org_with_no_label(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    labelled: bool,
    body: dict[str, Any],
) -> None:
    """The checks of a call's body run before `authorize`, so each transport reads the
    token's org as it notes the key (`gates.key_sent`). In an org that holds no labelled
    row, a keyed call refused by name or by validation keeps every argument and note the
    same call sent with no key keeps; in one that may hold a labelled row it keeps none."""
    asked = _org_labels(monkeypatch, labelled)
    plain = _one_row(served, transport, "", body)
    keyed = _one_row(served, transport, f"k-{transport}", body)
    assert not plain.success and (keyed.success, keyed.error_code) == (False, plain.error_code)
    assert plain.args["memory_key"] == "summary" and ARGS_WITHHELD not in plain.args
    if labelled:
        assert keyed.args[ARGS_WITHHELD] == "true" and keyed.memory_key == ""
        assert "memory_key" not in keyed.args and "limit" not in keyed.args
    else:
        assert (keyed.args, keyed.memory_key) == (plain.args, plain.memory_key)
    assert asked == ["o"]


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "org with no label"])
def test_a_keyed_call_refused_before_its_key_is_noted_carries_no_mark(
    served: _Served, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """HTTP's parse and early charge run before the key is noted, as MCP's early charge
    runs before its tool is resolved, and their rows keep no argument: a keyed call they
    refuse carries no mark, and its org is not read."""
    wired, op, rows = served
    asked = _org_labels(monkeypatch, labelled)
    wired.post(op, b"{not json", "k-parse")
    empty = ratelimit.CheckResult(
        allowed=False, retry_after_s=60.0, limit=1.0, remaining=0.0, reset_s=60.0
    )
    charge = ratelimit.CallerCharge("o", "alice", op.name, "", empty)
    monkeypatch.setattr(gates, "charge_call", lambda *_a: charge)
    wired.post(op, _CALL, "k-charge")
    parsed, charged = rows
    assert (parsed.error_code, charged.error_code) == ("VALIDATION_FAILED", "RATE_LIMITED")
    for refused_row in rows:
        assert not refused_row.success and ARGS_WITHHELD not in refused_row.args
        assert "memory_key" not in refused_row.args and refused_row.memory_key == ""
    assert asked == []


@pytest.mark.parametrize("token_org", ["acme", None], ids=["org token", "wildcard-org token"])
def test_a_key_sent_reads_the_token_org_and_a_wildcard_token_waits_for_authorize(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, token_org: str | None
) -> None:
    """`gates.key_sent` reads the org a token acts in, so a refusal before `authorize`
    knows whether the row keeps its arguments, and `authorize`'s read of the call's org
    (`note_key_org`) asks nothing more. A token that names no org leaves the row withheld
    until `authorize` reads the org the call acts in. The answer holds for a row filed
    under the org read alone."""
    asked = _org_labels(monkeypatch, False)
    asyncio.run(gates.key_sent(_KEYED, "k", token_org))
    assert request_work.args_withheld("acme") is (token_org is None)
    asyncio.run(gates.note_key_org("acme"))
    assert asked == ["acme"] and not request_work.args_withheld("acme")
    assert request_work.args_withheld("other")


def _token_of_another_org(monkeypatch: pytest.MonkeyPatch, wired: Transports) -> None:
    """The calls' token is a platform admin's of org `a`, which may act in org `o`
    (`authz.may_act_in_org`)."""
    admin = AuthInfo(
        subject="alice",
        org="a",
        namespaces=("n",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=True,
    )
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=admin))
    monkeypatch.setattr(wired, "auth", admin)


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize(
    "labelled",
    [{"a": False, "o": True}, {"a": True, "o": False}],
    ids=["labelled call org", "labelled token org"],
)
def test_a_keyed_call_in_another_org_than_its_token_reads_the_org_its_row_is_filed_under(
    served: _Served, monkeypatch: pytest.MonkeyPatch, transport: str, labelled: dict[str, bool]
) -> None:
    """A platform admin's token of org `a` sends keyed calls that act in org `o`, each row
    filed under `o`. `gates.key_sent` reads `a`, and `authorize` reads `o` again
    (`gates.note_key_org`), whose answer decides the row of a refusal after it: it keeps
    no argument when `o` may hold a labelled row, whatever `a` holds, and keeps them when
    `o` holds none. A refusal before `authorize` finds only `a` read, not the org of its
    row, and keeps no argument in either case."""
    wired, _op, _rows = served
    _token_of_another_org(monkeypatch, wired)
    asked = _org_labels(monkeypatch, labelled)
    checked = _one_row(served, transport, f"v-{transport}", {**_CALL, "limit": "many"})
    assert (checked.org, checked.error_code) == ("o", "VALIDATION_FAILED")
    assert checked.args[ARGS_WITHHELD] == "true" and "memory_key" not in checked.args
    assert asked == ["a"]
    _policy_refuses(monkeypatch)
    denied = _one_row(served, transport, f"p-{transport}")
    assert (denied.org, denied.error_code) == ("o", "POLICY_FORBIDDEN")
    kept = not labelled["o"]
    assert (denied.args.get("memory_key") == "summary") is kept
    assert (denied.args.get(ARGS_WITHHELD) == "true") is not kept
    assert asked == ["a", "a", "o"]


def _nested(depth: int) -> Any:
    """A list `depth` levels deep."""
    value: Any = "k"
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    "sent",
    [
        {"_idempotency_key": "", "idempotency_key": "k"},
        {"_idempotency_key": _nested(MAX_NESTING + 1)},
    ],
    ids=["empty key beside another", "key nested past the bound"],
)
def test_a_tool_call_notes_the_key_its_replay_gate_reads(
    served: _Served, monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any]
) -> None:
    """MCP notes the key `_pop_idempotency_key` later takes (`_sent_idempotency_key`): an
    empty `_idempotency_key` beside an `idempotency_key` sends no key, nor does one nested
    past the bound, which the check before validation refuses by name. So the refusal row
    of such a call keeps its arguments in an org that may hold a labelled row, as the
    replay gate reads no key of it."""
    wired, op, rows = served
    asked = _org_labels(monkeypatch, True)
    _policy_refuses(monkeypatch)
    assert wired.call(op, {**_CALL, **sent})["isError"]
    (row,) = rows
    assert ARGS_WITHHELD not in row.args and row.args["memory_key"] == "summary"
    assert asked == []


def test_a_refused_keyed_entry_withholds_nothing_of_the_next_entry_in_its_batch(
    served: _Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two tool calls run one after the other in one task, as an MCP batch runs its
    entries, and the history policy refuses both in an org that may hold a labelled row:
    the first, keyed, keeps no argument, and the second, unkeyed, keeps its own, as each
    call begins its own request (`begin_call`)."""
    wired, op, rows = served
    _org_labels(monkeypatch, True)
    _policy_refuses(monkeypatch)
    keyed = {**_CALL, "_idempotency_key": "batch-key"}

    async def _entries() -> None:
        for i, arguments in enumerate((keyed, dict(_CALL)), start=1):
            params = {"name": tool(op), "arguments": arguments}
            assert (await mcp_call._call_tool(i, params, auth=wired.auth))["result"]["isError"]

    asyncio.run(_entries())
    first, second = rows
    assert first.args[ARGS_WITHHELD] == "true" and "limit" not in first.args
    assert ARGS_WITHHELD not in second.args
    assert second.args["memory_key"] == "summary" and second.args["limit"] == "7"


async def _grant_refused(*_a: Any, **_k: Any) -> bool:
    raise AuthInsufficientError("the stored answer's grant is gone", reason="grant_missing")


async def _not_admitted(*_a: Any, **_k: Any) -> bool:
    return False


async def _admitted(*_a: Any, **_k: Any) -> bool:
    return True


async def _record_refused(*_a: Any, **_k: Any) -> None:
    raise RunLabelUnavailableError("the run record was not stored", cause="store_failed")


@pytest.mark.parametrize(
    ("admission", "record"),
    [(_grant_refused, None), (_admitted, _record_refused), (_not_admitted, None)],
    ids=["admission refuses", "record refuses", "runs with no key"],
)
def test_a_resend_of_a_labelled_answer_keeps_no_argument_whatever_answers_it(
    bag: request_work.RequestWork,
    row: Any,
    monkeypatch: pytest.MonkeyPatch,
    admission: Any,
    record: Any,
) -> None:
    """A resend whose stored answer touched a labelled row sends that call's arguments:
    its row keeps none and says so when the answer's admission refuses it, when its run's
    record refuses it (`_replay_recorded`), and when it runs as a call with no key."""
    from server.memory.app import run_reads

    hit = idempotency.CacheHit(status_code=200, body=_ANSWER, headers={}, touched_labelled=True)

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=hit, conflict=False)

    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(gates, "_stored_answer_admitted", admission)
    if record is not None:
        monkeypatch.setattr(run_reads, "recording", record)
    call = gates.idempotency_check(
        _KEYED, None, _TARGET, "k", _KeyedIn(memory_key="summary"), transport="http"
    )
    try:
        decided = asyncio.run(call)
    except LoomServerError as e:
        event = row(success=False, error_code=type(e).__name__, result=None)
    else:
        assert decided == gates.Replay()  # runs as a call with no key
        event = row()
    assert event.memory_key == "" and not _names(event)
    assert event.args[ARGS_WITHHELD] == "true"


def refused(row: Any) -> AgentEvent:
    """The row of a refused keyed `memory.set`."""
    return row(success=False, error_code="IDEMPOTENT_CONFLICT", result=None)


def test_a_stored_answer_records_whether_its_call_touched_a_labelled_row() -> None:
    """The ClickHouse row the answer is stored as carries the flag, and the hit read back
    from it does. An answer rebuilt from what an earlier send committed is judged by the
    label columns of the rows it committed: one stored in a shadow, with a label set or a
    removal, or whose journal payload holds no row counts, among plain ones too; plain rows
    alone do not, and an answer that names no revision counts, as nothing tells."""

    def stored(touched: bool) -> idempotency.CacheHit | None:
        kept = idempotency._ch_row(
            "k",
            org="acme",
            subject="s",
            body_hash="h",
            operation="memory.set",
            status_code=200,
            body=_ANSWER,
            headers={},
            row_namespace="c",
            handler_checks={},
            served_namespaces=["c"],
            served_items=(),
            ttl=idempotency.TTL,
            touched_labelled=touched,
        )
        result = idempotency._result(kept, "h")
        return result.hit if result is not None else None

    assert [getattr(stored(t), "touched_labelled", None) for t in (True, False)] == [True, False]

    def committed(*revisions: dict[str, Any]) -> bool:
        rows = [
            {
                "namespace": "c",
                "seq": seq,
                "memory_id": MEMORY_ID,
                "version": 3,
                "content_sha256": "h",
                "memory_key": "summary",
                "has_row": True,
                "label_set_id": None,
                "reach_removed": None,
                **columns,
            }
            for seq, columns in enumerate(revisions, start=1)
        ]

        class _Conn:
            async def fetch(self, *_a: Any) -> list[Any]:
                return rows

        refs = [("acme", r["namespace"], r["seq"]) for r in rows]
        hit = asyncio.run(
            idempotency._committed_hit(_Conn(), {"revisions": refs, "operation": "memory.set"})
        )
        assert hit.committed
        return hit.touched_labelled

    shadow = {"namespace": "c~derived", "label_set_id": 7, "reach_removed": []}
    assert committed(shadow)
    assert committed({"reach_removed": ["fin#0"]})
    assert committed({"has_row": False})
    assert committed({}, shadow)
    assert committed()
    assert not committed({}) and not committed({"label_set_id": 0, "reach_removed": []})
    assert not committed({}, {})


def _history(*rows: tuple[str, int, dict[str, str]]) -> LocalCH:
    """`loom.agent_events` holding, a minute ago, a row of agent `x` in `c` for each
    `(operation, success, args)`."""
    inserts = [
        "INSERT INTO loom.agent_events (ts, ingested_at, org, namespace, agent, user_id, "
        "session_id, operation, kind, success, args) VALUES (now() - INTERVAL 1 MINUTE, "
        f"now64(3), 'acme', 'c', 'x', '-', '-', {op!r}, 'request', {ok}, "
        f"map({', '.join(f'{k!r}, {v!r}' for k, v in args.items())}))"
        for op, ok, args in rows
    ]
    return LocalCH(ddl("agent_events"), ddl("agent_events_private"), *inserts)


def _verdict(ch: Any, effect: str, leaf: dict[str, Any], key: str = "summary") -> Any:
    """The verdict of a rule of `effect` over `leaf` for agent `x`'s call naming `key`."""
    ctx = policy_rules.CallContext(
        org="acme",
        namespace="c",
        agent="x",
        user_id="-",
        session_id="-",
        operation="memory.delete",
        args={"memory_key": key},
    )
    rule = policy_rules.PolicyRule(
        policy_id="guard", effect=effect, actions=["memory.delete"], condition=leaf
    )
    return asyncio.run(history_policy.evaluate_rule(rule, ctx, ch))


_SAME_KEY = {"memory_key": "$args.memory_key"}
_WITHHELD = {ARGS_WITHHELD: "true"}
_LEAVES = {
    "require formerly": ("require", {"op": "formerly", "within": "1h"}),
    "forbid count_within": (
        "forbid",
        {"op": "count_within", "within": "1h", "cmp": "gte", "value": 1},
    ),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("form", list(_LEAVES))
def test_a_leaf_that_compares_arguments_fails_closed_over_a_withheld_row(form: str) -> None:
    """On real SQL: a leaf with `args_equal` whose window holds only a row with withheld
    arguments reports protected history, as that row may be the one it asks for and would
    change its verdict; the same leaf over a row that keeps its arguments, and a leaf that
    compares none over the withheld row, judge the history."""
    effect, leaf = _LEAVES[form]
    leaf = {**leaf, "operation": ["memory.set"]}
    withheld = _history(("memory.set", 1, _WITHHELD))
    protected = _verdict(withheld, effect, {**leaf, "args_equal": _SAME_KEY})
    assert protected.holds is None and protected.protected_history
    assert _verdict(withheld, effect, leaf).holds is True
    kept = _history(("memory.set", 1, {"memory_key": "summary"}))
    judged = _verdict(kept, effect, {**leaf, "args_equal": _SAME_KEY})
    assert judged.holds is True and not judged.protected_history


# A second `memory.set` of the same key within the hour is forbidden.
_SECOND_SET = {
    "op": "count_within",
    "within": "1h",
    "cmp": "gte",
    "value": 2,
    "operation": ["memory.set"],
    "args_equal": _SAME_KEY,
}


def _refuses(verdict: Any) -> bool:
    """Whether an enforcing rule's verdict refuses the judged call: it denies, or its
    history is unknown, which `policy_gate` refuses for every enforcing op."""
    return bool(verdict.denies or verdict.protected_history)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("leaf", "refuses"),
    [
        (_SECOND_SET, True),
        ({**_SECOND_SET, "success": True}, False),
        ({**_SECOND_SET, "value": 3}, False),
    ],
    ids=["second call", "second success", "third call"],
)
def test_a_refused_keyed_call_counts_as_the_retry_it_may_be(
    bag: request_work.RequestWork,
    row: Any,
    monkeypatch: pytest.MonkeyPatch,
    leaf: dict[str, Any],
    refuses: bool,
) -> None:
    """On real SQL: a plain `memory.set` of `summary` and its retry refused while it ran.
    With its key, the retry's row is a second call, and the rule denies; withheld and
    marked, it is a call the leaf may ask about, and the verdict is unknown, which an
    enforcing rule refuses as well. A leaf that asks for a successful call counts neither
    form of the refused retry, and one whose bound the retry cannot reach keeps its
    verdict."""
    _keyed_call(monkeypatch, idempotency.CacheResult(hit=None, conflict=True, in_progress=True))
    refusal = refused(row)
    plain = ("memory.set", 1, {"memory_key": "summary"})
    keyed = _verdict(_history(plain, ("memory.set", 0, {"memory_key": "summary"})), "forbid", leaf)
    withheld = _verdict(_history(plain, ("memory.set", 0, dict(refusal.args))), "forbid", leaf)
    assert _refuses(keyed) is _refuses(withheld) is refuses
    assert withheld.protected_history is refuses and withheld.denies is False


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_failed_withheld_row_does_not_trip_a_leaf_that_asks_for_success() -> None:
    """On real SQL: a leaf that asks for a successful call does not count a failed row with
    withheld arguments, which cannot be the call it asks for; a leaf that asks for either
    does."""
    ch = _history(("memory.set", 0, _WITHHELD))
    leaf = {"op": "formerly", "within": "1h", "operation": ["memory.set"], "args_equal": _SAME_KEY}
    succeeded = _verdict(ch, "require", {**leaf, "success": True})
    assert succeeded.holds is False and not succeeded.protected_history
    assert _verdict(ch, "require", leaf).protected_history


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_bot_that_read_a_labelled_key_deletes_a_plain_key_it_just_read() -> None:
    """On real SQL, the documented rule: `require formerly memory.get` with the same key
    before a `memory.delete`. A bot whose window holds its read of a labelled key, withheld,
    and its read of a plain key may delete the plain key; deleting a key it did not read
    may be the withheld read's, so that verdict is unknown."""
    ch = _history(("memory.get", 1, _WITHHELD), ("memory.get", 1, {"memory_key": "plan"}))
    leaf = {"op": "formerly", "within": "1h", "operation": ["memory.get"], "args_equal": _SAME_KEY}
    read = _verdict(ch, "require", leaf, key="plan")
    assert read.holds is True and read.denies is False and not read.protected_history
    unread = _verdict(ch, "require", leaf, key="other")
    assert unread.holds is None and unread.protected_history


# A withheld row keeps its closed labels, `hook_event` among them.
_SESSION_START = {"hook_event": "SessionStart"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("leaf", "kept", "verdict"),
    [
        (
            {"op": "count_within", "within": "1h", "cmp": "gte", "value": 2},
            "SessionStart",
            (False, False),
        ),
        ({"op": "formerly", "within": "1h"}, "PostToolUse", (False, False)),
        ({"op": "formerly", "within": "1h"}, "SessionStart", (True, False)),
        (
            {"op": "not_since", "within": "1h", "anchor": ["memory.get"]},
            "PostToolUse",
            (False, False),
        ),
    ],
    ids=["matching row counted once", "other label", "matching label", "not_since other label"],
)
def test_a_withheld_row_is_judged_by_the_arguments_it_keeps(
    leaf: dict[str, Any], kept: str, verdict: tuple[bool, bool]
) -> None:
    """On real SQL: a leaf that compares only an argument a withheld row keeps judges the
    row by it. A row whose `hook_event` matches counts once, as a match, so `gte 2` over it
    holds no doubt; one whose `hook_event` differs is no row the leaf asks for, so neither
    a `formerly` nor a `not_since` leaf reads protected history over it."""
    operation = ["memory.delete"] if leaf["op"] == "not_since" else ["memory.get"]
    ch = _history(("memory.get", 1, {**_WITHHELD, "hook_event": kept}))
    judged = _verdict(ch, "forbid", {**leaf, "operation": operation, "args_equal": _SESSION_START})
    assert (judged.holds is True, judged.protected_history) == verdict


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_withheld_row_its_predicates_match_counts_once() -> None:
    """On real SQL: a withheld row lacks the key it withheld, which reads as an empty
    argument, so a leaf comparing that key to an empty one matches the row. It counts once,
    as a match, so `gte 2` over it holds no doubt."""
    ch = _history(("memory.get", 1, dict(_WITHHELD)))
    leaf = {"op": "count_within", "within": "1h", "cmp": "gte", "value": 2}
    full = {**leaf, "operation": ["memory.get"], "args_equal": _SAME_KEY}
    judged = _verdict(ch, "forbid", full, key="")
    assert (judged.holds, judged.protected_history) == (False, False)


class _Answered:
    """A history store that answers every leaf with `row`."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row

    async def query_all(self, sql: str, params: Any) -> list[dict[str, Any]]:
        return [dict(self.row)]


@pytest.mark.parametrize(
    ("leaf", "n", "withheld", "holds"),
    [
        ({"op": "formerly"}, 1, 2, True),
        ({"op": "formerly"}, 0, 1, None),
        ({"op": "formerly"}, 0, 0, False),
        ({"op": "count_within", "cmp": "gte", "value": 2}, 2, 1, True),
        ({"op": "count_within", "cmp": "gte", "value": 2}, 1, 1, None),
        ({"op": "count_within", "cmp": "gte", "value": 50}, 1, 1, False),
        ({"op": "count_within", "cmp": "gt", "value": 1}, 2, 3, True),
        ({"op": "count_within", "cmp": "gt", "value": 1}, 1, 1, None),
        ({"op": "count_within", "cmp": "lt", "value": 3}, 0, 2, True),
        ({"op": "count_within", "cmp": "lt", "value": 3}, 1, 2, None),
        ({"op": "count_within", "cmp": "lte", "value": 1}, 1, 1, None),
        ({"op": "count_within", "cmp": "lte", "value": 1}, 2, 1, False),
        ({"op": "count_within", "cmp": "eq", "value": 1}, 2, 1, False),
        ({"op": "count_within", "cmp": "eq", "value": 1}, 0, 2, None),
        ({"op": "count_within", "cmp": "eq", "value": 0}, 0, 0, True),
        ({"op": "count_within", "cmp": "gte", "value": 2}, 5, None, None),
    ],
)
def test_withheld_rows_make_a_leaf_unknown_only_where_they_could_change_it(
    leaf: dict[str, Any], n: int, withheld: int | None, holds: bool | None
) -> None:
    """A `formerly` leaf that matched a row holds, and a `count_within` leaf whose verdict
    is the same for every count from its rows with arguments to that plus its withheld
    rows keeps it; otherwise, or when the count cannot be read, its verdict is unknown."""
    answer = {"protected_history": 0, "n": n, "withheld": withheld}
    full = {**leaf, "within": "1h", "operation": ["memory.set"], "args_equal": _SAME_KEY}
    verdict = _verdict(_Answered(answer), "require", full)
    assert verdict.holds is holds
    assert verdict.protected_history is (holds is None)


def test_a_withheld_row_leaves_a_not_since_leaf_unknown() -> None:
    """A withheld row may be the anchor of a `not_since` leaf or the event it waits for."""
    leaf = {
        "op": "not_since",
        "within": "1h",
        "operation": ["memory.delete"],
        "anchor": ["memory.get"],
        "args_equal": _SAME_KEY,
    }
    answer = {"protected_history": 0, "anchor_ts": None, "left_ts": None}
    assert _verdict(_Answered({**answer, "withheld": 0}), "require", leaf).holds is False
    assert _verdict(_Answered({**answer, "withheld": 1}), "require", leaf).protected_history


def test_an_op_that_retains_no_payload_keeps_its_work_columns(
    bag: request_work.RequestWork, row: Any
) -> None:
    """An op that retains no payload, outside any labelled row, keeps every work column its
    bag yields, its reply budget and cut, skipped tables and answer facts among them, and
    carries no mark."""
    from server.observability.event_args import request_work_columns

    bag.ch_statements, bag.reply_chars, bag.reply_cut = 1, 4000, "chars:1:0"
    bag.schema_skipped = ["loom.mirror_items"]
    bag.answer_facts = {"rows": "3"}
    event = row(op_name="live.query", memory_key="", raw_args={"org": "acme"}, result={})
    columns = request_work_columns(bag)
    assert {"reply_chars", "cut", "schema_skipped", "out_rows"} <= set(columns)
    assert columns.items() <= event.args.items(), event.args
    assert ARGS_WITHHELD not in event.args
