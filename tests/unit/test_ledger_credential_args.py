"""The ledger row of a call says nothing of a credential the call carried.

`loom.agent_events.args` holds a digest of a call's arguments (`_sha256`) and some of them
by name. A digest of a body that holds a weak password lets a reader of the ledger test
guesses against it, so the map is built without every input field the op marks
`CREDENTIAL` (`server.core.credential_fields`): it is the same whatever the credential,
and no entry holds the credential, its digest or its length. A history rule compares that
digest with the one of the call it judges, so the policy gate and its dry run read a call
the same way."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, Field

from server.core import ch as ch_core
from server.identity.api.models_policy import PolicyCheckInput
from server.identity.app import history_policy_ops, policy_gate
from server.observability import events, ledger
from server.observability.event_args import project_args, text_digest
from server.observability.events import AgentEvent
from server.operations.base import CREDENTIAL
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit._credential_fields import input_fields, marked

SHORT = "pw"
LONG = "a-credential-of-another-length-" + "x" * 64
_IDENTITY = {"org": "acme", "namespace": "team", "agent": "a", "user_id": "-", "session_id": "-"}

# A call of each plane that takes a credential: the op, the field that carries it and the
# other arguments.
_CALLS: list[tuple[str, str, dict[str, Any]]] = [
    ("knowledge.source.rotate", "credential", {"org": "acme", "namespace": "team", "name": "eng"}),
    (
        "live.source.rotate",
        "credential",
        {"org": "acme", "namespace": "team", "name": "db", "login": "reader"},
    ),
    ("tracker.source.rotate", "password", {"org": "acme", "name": "ci", "user": "reader"}),
    ("code.repo.remote_branches", "access_token", {"org": "acme", "repo": "acme/app"}),
]
_CALL_IDS = [op_name for op_name, _, _ in _CALLS]


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, dict[str, Any]], dict[str, str]]:
    """The `args` of the ledger row a call of an op is recorded with, given its body."""
    emitter = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)

    def row_args(op_name: str, body: dict[str, Any]) -> dict[str, str]:
        ledger.emit_agent_event(
            op_name=op_name,
            identity=_IDENTITY,
            request_id="r",
            latency_ms=1,
            success=True,
            error_code="",
            raw_args=body,
        )
        return emitter.events[-1].args

    return row_args


def _says_of(args: dict[str, str], field: str, secret: str) -> list[str]:
    """The entries of `args` that say something of `secret`, sent in `field`: one under the
    field's name, or one that holds the value, its digest or its length as the entry of a
    text argument writes them (`sha256:<digest>/<length>`)."""
    digest, _, length = text_digest(secret).removeprefix("sha256:").partition("/")
    return [
        key
        for key, value in args.items()
        if key == field or secret in value or digest in value or value.endswith("/" + length)
    ]


@pytest.mark.parametrize(("op_name", "field", "rest"), _CALLS, ids=_CALL_IDS)
def test_the_row_of_a_call_is_the_same_whatever_its_credential(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    op_name: str,
    field: str,
    rest: dict[str, Any],
) -> None:
    """Fails when the map of the row, its digest included, changes with the value, the
    length or the presence of the credential, when it stays the same though another
    argument changed, or when an entry says something of the credential."""
    short, longer, none = (
        stored(op_name, {**rest, **sent}) for sent in ({field: SHORT}, {field: LONG}, {})
    )
    assert short == longer == none and "_sha256" in none
    last = next(reversed(rest))
    other = stored(op_name, {**rest, last: rest[last] + "-2", field: SHORT})
    assert other["_sha256"] != short["_sha256"]
    assert _says_of(longer, field, LONG) == []


def test_the_policy_gate_judges_a_call_by_the_map_without_its_credential() -> None:
    """Fails when the context a rule's leaves read (`$args._sha256`) changes with the
    credential of the call the gate judges."""
    op_name, field, rest = _CALLS[0]
    op = OPERATIONS_BY_NAME[op_name]
    judged = [
        policy_gate.context_for(op, _IDENTITY, {**rest, field: secret}).args
        for secret in (SHORT, LONG)
    ]
    assert judged[0] == judged[1] and "_sha256" in judged[0]
    assert judged[0] == project_args(rest, op.input_model)


async def test_a_dry_run_compares_the_digest_the_gate_compares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `policy.check` binds a leaf that compares `_sha256` to a digest that
    changes with the credential of the call it is sent."""
    op_name, field, rest = _CALLS[0]
    bound: list[Any] = []

    class _Trace:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            bound.append((params or {}).get("p_av0"))
            return [{"protected_history": 0, "n": 0}]

    async def flush_now() -> None:
        return None

    monkeypatch.setattr(ch_core, "get_client", lambda: _Trace())
    monkeypatch.setattr(events, "get_emitter", lambda: SimpleNamespace(flush_now=flush_now))
    monkeypatch.setattr(settings, "policy_mode", "enforce")
    rule = {
        "policy_id": "once",
        "effect": "forbid",
        "actions": [op_name],
        "condition": {
            "op": "formerly",
            "within": "1h",
            "operation": [op_name],
            "args_equal": {"_sha256": "$args._sha256"},
        },
    }
    for secret in (SHORT, LONG):
        await history_policy_ops.handle_policy_check(
            PolicyCheckInput(
                org="acme",
                namespace="team",
                operation=op_name,
                args={**rest, field: secret},
                rules=[rule],
            )
        )
    assert len(bound) == 2 and bound[0] == bound[1]
    assert bound[0] == project_args(rest, OPERATIONS_BY_NAME[op_name].input_model)["_sha256"]


class _Login(BaseModel):
    user: str = ""
    password: str = Field("", json_schema_extra=CREDENTIAL)


class _Nested(BaseModel):
    """A probe input whose credential sits in a model it holds; no op nests one."""

    org: str
    name: str = ""
    login: _Login | None = None
    logins: list[_Login] = Field(default_factory=list)
    by_host: dict[str, _Login] = Field(default_factory=dict)
    inner: _Nested | None = None


_SHAPES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "a nested model": lambda held: {"login": held},
    "a list of objects": lambda held: {"logins": [{"user": "first"}, held]},
    "the values of a mapping": lambda held: {"by_host": {"db-1": held}},
    "a model that holds itself": lambda held: {"inner": {"inner": {"login": held}}},
}


@pytest.mark.parametrize("shape", _SHAPES.values(), ids=list(_SHAPES))
def test_a_credential_in_a_model_the_input_holds_is_left_out(
    shape: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    """Fails when the map changes with a credential a nested model carries, or stays the
    same though another field of that model changed."""

    def projected(user: str, secret: str | None) -> dict[str, str]:
        held = {"user": user} if secret is None else {"user": user, "password": secret}
        return project_args({"org": "acme", "name": "x", **shape(held)}, _Nested)

    assert projected("reader", SHORT) == projected("reader", LONG) == projected("reader", None)
    assert projected("reader", SHORT)["_sha256"] != projected("admin", SHORT)["_sha256"]


def test_a_body_of_another_shape_than_the_model_is_projected() -> None:
    """The projection takes what a refused call sent: a value where the model holds an
    object, a body that is no object, and no model."""
    odd = {"name": "x", "login": "no-object", "logins": [1, None, "x"], "by_host": ["x"]}
    assert set(project_args(odd, _Nested)) == {"_sha256", "name"}
    assert project_args("no-object", _Nested) == {}
    assert project_args({"name": "x"}, None) == project_args({"name": "x"})


def _calls(path: str, secret: str) -> list[dict[str, Any]]:
    """The calls that send `secret` in the field at dotted `path`: a field of a nested
    model is sent both in an object and in an array of one."""
    *above, name = path.split(".")
    calls: list[dict[str, Any]] = [{name: secret}]
    for key in reversed(above):
        calls = [wrapped for call in calls for wrapped in ({key: call}, {key: [call]})]
    return calls


_MARKED = sorted(
    (op.name, path)
    for op in ALL_OPERATIONS
    for path, info in input_fields(op.input_model)
    if marked(info)
)


@pytest.mark.parametrize(("op_name", "path"), _MARKED, ids=[":".join(m) for m in _MARKED])
def test_every_field_an_op_marks_as_a_credential_is_left_out_of_its_map(
    op_name: str, path: str
) -> None:
    """Fails when an op gains a field marked `CREDENTIAL` that the map of its calls is
    built with."""
    model = OPERATIONS_BY_NAME[op_name].input_model
    for short, longer in zip(_calls(path, SHORT), _calls(path, LONG), strict=True):
        maps = [project_args({"sent": 1, **call}, model) for call in (short, longer)]
        assert maps[0] == maps[1] and "_sha256" in maps[0]
        assert _says_of(maps[1], path.rsplit(".", 1)[-1], LONG) == []
