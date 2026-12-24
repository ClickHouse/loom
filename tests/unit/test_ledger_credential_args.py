"""The argument map of a call's ledger row says nothing of a credential the call carried.

`loom.agent_events.args` holds a digest of a call's arguments (`_sha256`) and some of them
by name. A digest of a body that holds a weak password lets a reader of the ledger test
guesses against it, so the map is built without every input field the op marks
`CREDENTIAL` (`server.core.credential_fields`) and without an argument that could be one
under another name (`event_args.read_args`): it is the same whatever the credential, and
no entry holds the credential, its digest or its length. A history rule compares that
digest with the one of the call it judges, so the policy gate and its dry run read a call
the same way."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Annotated, Any, TypedDict, get_args

import pytest
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    ValidationError,
)

from server.core import ch as ch_core
from server.core.credential_fields import alias_keys, carries_credential
from server.identity.api.models_policy import PolicyCheckInput
from server.identity.app import history_policy_ops, policy_gate
from server.observability import event_args, events, ledger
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


# A credential sent under a name the op's input does not declare: to an op that takes one
# under another name, and to an op that takes none under a name that marks a credential.
# Under `value` a row holds the digest of a text argument and under `label` an argument as
# it was sent.
_OTHER_NAMES: list[tuple[str, str, dict[str, Any]]] = [
    ("live.source.add", "password", {"org": "acme", "namespace": "team", "name": "db"}),
    ("knowledge.source.add", "bot_token", {"org": "acme", "namespace": "team", "name": "eng"}),
    ("tracker.source.rotate", "pasword", {"org": "acme", "name": "ci", "user": "reader"}),
    ("tracker.source.rotate", "value", {"org": "acme", "name": "ci", "user": "reader"}),
    ("live.source.rotate", "label", {"org": "acme", "namespace": "team", "name": "db"}),
    ("tracker.source.inspect", "pass", {"org": "acme", "name": "ci"}),
    ("knowledge.source.update", "credential", {"org": "acme", "namespace": "team", "name": "eng"}),
    ("knowledge.source.update", "apiKey", {"org": "acme", "namespace": "team", "name": "eng"}),
]


@pytest.mark.parametrize(
    ("op_name", "key", "rest"), _OTHER_NAMES, ids=[f"{op}:{key}" for op, key, _ in _OTHER_NAMES]
)
def test_a_credential_under_a_name_the_op_does_not_declare_is_left_out(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    op_name: str,
    key: str,
    rest: dict[str, Any],
) -> None:
    """Fails when the map of the row changes with the value, the length or the presence
    of an argument the op does not declare, on an op that takes a credential or under a
    name that marks one."""
    short, longer, none = (
        stored(op_name, {**rest, **sent}) for sent in ({key: SHORT}, {key: LONG}, {})
    )
    assert short == longer == none and "_sha256" in none
    assert _says_of(longer, key, LONG) == []


def test_an_argument_that_is_no_credential_stays_in_the_map(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
) -> None:
    """Fails when the row of an op that takes a credential loses a key the transports
    read, or when the digest of an op that takes none and marks no field `LEDGER_HIDDEN`
    stops covering an argument it does not declare whose name marks no credential."""
    rest = {"org": "acme", "namespace": "team", "name": "db"}
    assert stored("live.source.add", {**rest, "consumer": "sdk"})["consumer"] == "sdk"
    # A switch, a number and nothing under a key the transports read stay in the digest too.
    plain = stored("live.source.add", rest)["_sha256"]
    for key, value in (
        ("explain", True),
        ("traffic_class", 7),
        ("consumer", 1.5),
        ("explain", None),
    ):
        assert stored("live.source.add", {**rest, key: value})["_sha256"] != plain
    # The op of the check below takes no credential and hides no field, either of which
    # drops every argument it does not declare.
    sync_now = OPERATIONS_BY_NAME["knowledge.source.sync_now"].input_model
    assert not carries_credential(sync_now) and not event_args._ledger_hidden(sync_now)
    red, blue = (
        stored("knowledge.source.sync_now", {**rest, "colour": c}) for c in ("red", "blue")
    )
    assert red["_sha256"] != blue["_sha256"]


def test_the_row_of_a_search_keeps_the_entries_of_the_arguments_its_input_declares(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
) -> None:
    """Fails when the row of an op that takes no credential, built through its input
    model, loses the entry of an argument the model declares (the digest of a text, an
    identifier, the count of a list), or when its digest leaves an argument out."""
    sent = {
        "query": "deploy",
        "snippet_chars": 200,
        "format": "table",
        "fields": ["title", "uri"],
        "kinds": ["wiki", "tickets"],
    }
    row = stored("search.query", {"org": "acme", "namespace": "team", **sent})
    assert {key: row.get(key) for key in sent} == {
        "query": text_digest("deploy"),
        "snippet_chars": "200",
        "format": "table",
        "fields": "title,uri",
        "kinds": "2",
    }
    assert row["_sha256"] == project_args(sent, None)["_sha256"]


@pytest.mark.parametrize(("op_name", "field", "rest"), _CALLS, ids=_CALL_IDS)
def test_the_row_of_a_dry_run_is_the_same_whatever_the_credential_of_the_call_it_judges(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    op_name: str,
    field: str,
    rest: dict[str, Any],
) -> None:
    """Fails when the row of a `policy.check` call changes with the credential of the call
    it holds under `args`, or stays the same though another argument of that call
    changed."""

    def row(judged: dict[str, Any]) -> dict[str, str]:
        body = {"org": "acme", "namespace": "team", "operation": op_name, "args": judged}
        return stored("policy.check", body)

    short, longer, none = (row({**rest, **sent}) for sent in ({field: SHORT}, {field: LONG}, {}))
    assert short == longer == none and "_sha256" in none
    last = next(reversed(rest))
    assert row({**rest, last: rest[last] + "-2"})["_sha256"] != none["_sha256"]


@pytest.mark.parametrize("operation", ["no.such.op", ["knowledge.source.rotate"]])
def test_the_row_of_a_dry_run_of_no_op_is_built_without_the_arguments_it_holds(
    stored: Callable[[str, dict[str, Any]], dict[str, str]], operation: Any
) -> None:
    """Fails when the row of a `policy.check` call whose `operation` names no op changes
    with what it holds under `args`: no input model says which of them is a credential."""
    rows = [
        stored("policy.check", {"org": "acme", "namespace": "team", "operation": operation, **held})
        for held in (
            {"args": {"credential": SHORT}},
            {"args": {"credential": LONG}},
            {"args": LONG},
        )
    ]
    assert rows[0] == rows[1] == rows[2]
    # An `operation` that names no op is left out too, and nothing else is left to digest.
    assert "_sha256" not in rows[0]


@pytest.mark.parametrize(
    "operation",
    [
        lambda secret: {"name": "knowledge.source.rotate", "args": {"credential": secret}},
        lambda secret: ["knowledge.source.rotate", {"credential": secret}],
        lambda secret: secret,
    ],
    ids=["an-object", "a-list", "text-that-names-no-op"],
)
def test_the_row_of_a_dry_run_keeps_of_an_operation_the_name_of_an_op_alone(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    operation: Callable[[str], Any],
) -> None:
    """Fails when the row of a `policy.check` call changes with an `operation` that names
    no op (the judged call itself, or any text, can be sent there, and no input model
    reads it), or stays the same whichever op it names."""
    own = {"org": "acme", "namespace": "team", "consumer": "sdk"}
    short, longer = (
        stored("policy.check", {**own, "operation": operation(s)}) for s in (SHORT, LONG)
    )
    assert short == longer == stored("policy.check", own)
    assert short["consumer"] == "sdk", "a key the transports read stays"
    named = [
        stored("policy.check", {**own, "operation": name})["_sha256"]
        for name in ("knowledge.source.rotate", "memory.get")
    ]
    assert len({short["_sha256"], *named}) == 3


# A value nothing reads under a key the server reads of any op: an object or a list under
# a key the transports read, and under the key of the redaction mark anything but the mark.
_UNREAD: list[tuple[str, Callable[[str], Any]]] = [
    ("_restricted", lambda secret: {"name": "eng", "credential": secret}),
    ("_restricted", lambda secret: secret),
    ("consumer", lambda secret: {"name": "eng", "credential": secret}),
    ("traffic_class", lambda secret: [secret]),
    ("explain", lambda secret: {"credential": secret}),
    ("idempotency_key", lambda secret: [{"credential": secret}]),
    ("_idempotency_key", lambda secret: {"credential": secret}),
]
# The body of a call of each kind without such a key: one that holds another call, one of
# an op that takes a credential and one of an op that takes none.
_BODIES: dict[str, dict[str, Any]] = {
    "policy.check": {"org": "acme", "namespace": "team", "operation": "knowledge.source.rotate"},
    "knowledge.source.rotate": {"org": "acme", "namespace": "team", "name": "eng"},
    "knowledge.source.update": {"org": "acme", "namespace": "team", "name": "eng"},
}


@pytest.mark.parametrize("op_name", list(_BODIES))
@pytest.mark.parametrize(
    ("key", "sent"), _UNREAD, ids=[f"{key}-{n}" for n, (key, _) in enumerate(_UNREAD)]
)
def test_a_value_nothing_reads_under_a_key_of_any_op_is_left_out(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    op_name: str,
    key: str,
    sent: Callable[[str], Any],
) -> None:
    """Fails when the row of a call changes with a value under a key the server reads of
    any op that nothing reads there: a whole call, credential and all, can be sent as an
    object or a list under a key the transports read, or under the key of the mark of a
    restricted namespace."""
    own = _BODIES[op_name]
    short, longer = (stored(op_name, {**own, key: sent(s)}) for s in (SHORT, LONG))
    assert short == longer == stored(op_name, own) and "_sha256" in short


# A key the transports read, with an op that declares it and the rest of a call of the op.
# The two ops that declare `traffic_class` keep no argument in their row.
_DECLARED: list[tuple[str, str, dict[str, Any]]] = [
    ("memory.search", "explain", {"query": "q"}),
    ("task.create", "idempotency_key", {"title": "t"}),
    ("code.search", "consumer", {"query": "q"}),
]


_SHAPES_NOTHING_READS = pytest.mark.parametrize(
    "shape", [lambda s: {"credential": s}, lambda s: [s]], ids=["object", "list"]
)


@pytest.mark.parametrize(
    ("op_name", "key", "rest"), _DECLARED, ids=[f"{op}:{key}" for op, key, _ in _DECLARED]
)
@_SHAPES_NOTHING_READS
def test_a_value_nothing_reads_under_a_key_of_any_op_the_op_declares_is_left_out(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    op_name: str,
    key: str,
    rest: dict[str, Any],
    shape: Callable[[str], Any],
) -> None:
    """Fails when the row of a call changes with an object or a list under a key the
    transports read that the op declares: the input model reads none there, and a whole
    call, credential and all, can be sent as one."""
    assert key in OPERATIONS_BY_NAME[op_name].input_model.model_fields
    own = {"org": "acme", "namespace": "team", **rest}
    short, longer = (stored(op_name, {**own, key: shape(s)}) for s in (SHORT, LONG))
    assert short == longer == stored(op_name, own) and "_sha256" in short


@pytest.mark.parametrize("key", ["org", "namespace", "agent", "user_id", "session_id"])
@_SHAPES_NOTHING_READS
def test_the_row_of_a_dry_run_keeps_no_object_under_an_identity_key_of_the_call_it_judges(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    key: str,
    shape: Callable[[str], Any],
) -> None:
    """Fails when the row of a `policy.check` call changes with an object or a list its
    `args` hold under an identity key the judged op declares: the identity keys of the
    judged call are no columns of this row, so they are part of its digest, and a whole
    call can be sent as the value of one. Text there stays in the digest."""
    op_name = "memory.search"
    assert key in OPERATIONS_BY_NAME[op_name].input_model.model_fields

    def row(held: dict[str, Any]) -> dict[str, str]:
        body = {"org": "acme", "namespace": "team", "operation": op_name, "args": held}
        return stored("policy.check", body)

    rest = {"query": "q"}
    sent = ({key: shape(SHORT)}, {key: shape(LONG)}, {})
    short, longer, none = (row({**rest, **held}) for held in sent)
    assert short == longer == none and "_sha256" in none
    assert row({**rest, key: "other"})["_sha256"] != none["_sha256"]


def test_every_input_refuses_an_object_and_a_list_under_a_key_of_any_op_it_declares() -> None:
    """Fails when an input model reads an object or a list under an identity key or a key
    the transports read: the map leaves such a value out whatever the op declares, so the
    digest of a call that model accepts would no longer cover it."""
    read = []
    for op in ALL_OPERATIONS:
        model = op.input_model
        # Every key the model reads, by a field's name or alias, whatever it does with
        # undeclared arguments: a model that keeps them declares none to the map.
        reads = {
            key
            for name, info in model.model_fields.items()
            for key in (name, *alias_keys(info.alias), *alias_keys(info.validation_alias))
        }
        for key in sorted(event_args._ANY_OP_KEYS & reads):
            for value in ({"k": "v"}, ["v"]):
                try:
                    model.model_validate({key: value})
                except ValidationError as refused:
                    # At the key itself: an error below it is of a model or a list the
                    # field reads there.
                    if any(e["loc"] == (key,) for e in refused.errors()):
                        continue
                read.append(f"{op.name}:{key}:{type(value).__name__}")
    assert not read


class _Tree(RootModel[list["_Tree"]]):
    """A root model whose root holds the model itself."""


class _HoldsATree(BaseModel):
    name: str
    tree: _Tree
    password: Annotated[str, Field(json_schema_extra=CREDENTIAL)] = ""


def test_a_root_model_that_holds_itself_is_read_once() -> None:
    """Fails when the walk of the models an input holds does not end on a root model that
    holds itself: the row of a call of such an input would lose its arguments."""
    assert _Tree in get_args(_Tree.model_fields["root"].annotation)  # the root holds the model
    body = {"name": "eng", "tree": [[], [[]]]}
    short, longer = (project_args({**body, "password": s}, _HoldsATree) for s in (SHORT, LONG))
    assert short == longer == project_args(body, _HoldsATree) and "_sha256" in short


def test_the_mark_of_a_restricted_namespace_stays_in_the_map_as_the_server_writes_it() -> None:
    """Fails when the digest of a call stops covering the mark `redact_args` adds, or
    covers another value sent under its key."""
    model = OPERATIONS_BY_NAME["knowledge.source.update"].input_model
    unmarked = project_args({"name": "eng"}, model)
    assert project_args({"name": "eng", "_restricted": 1}, model) != unmarked
    for other in (True, "1", 2, 1.0, [1]):
        assert project_args({"name": "eng", "_restricted": other}, model) == unmarked


@pytest.mark.parametrize("key", ["run_id", "consumer", "idempotency_key", "_restricted"])
def test_the_row_of_a_dry_run_keeps_no_key_of_any_op_the_call_it_judges_does_not_declare(
    stored: Callable[[str, dict[str, Any]], dict[str, str]], key: str
) -> None:
    """Fails when the row of a `policy.check` call changes with what its `args` hold under
    an identity key, a key the transports read or the mark, where the judged op does not
    declare the key: the server reads those of the call it serves, never of one that call
    holds. A key the judged op declares stays."""
    op_name, _, rest = _CALLS[2]
    assert key not in OPERATIONS_BY_NAME[op_name].input_model.model_fields

    def row(held: dict[str, Any]) -> dict[str, str]:
        body = {"org": "acme", "namespace": "team", "operation": op_name, "args": held}
        return stored("policy.check", body)

    short, longer, none = (row({**rest, **sent}) for sent in ({key: SHORT}, {key: LONG}, {}))
    assert short == longer == none and "_sha256" in none
    assert row({**rest, "org": "other"})["_sha256"] != none["_sha256"]


def test_a_model_that_keeps_undeclared_arguments_declares_none_of_them() -> None:
    """Fails when the map of a call whose input model keeps undeclared arguments changes
    with an argument whose name marks a credential, or when such a model is read as
    declaring what it is sent."""

    class _Open(BaseModel):
        model_config = ConfigDict(extra="allow")
        name: str = ""

    plain = project_args({"name": "eng"}, _Open)
    for secret in (SHORT, LONG):
        assert project_args({"name": "eng", "password": secret}, _Open) == plain
    assert event_args.declared_args({"name": "eng", "consumer": "sdk"}, _Open) == {
        "consumer": "sdk"
    }


def test_the_row_of_a_dry_run_of_a_dry_run_is_built_without_the_call_that_one_holds(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
) -> None:
    """Fails when the row of a `policy.check` call that judges a `policy.check` call
    changes with what that call holds under `args`: a third call, which no input model
    reads, so its credential would be digested."""

    def row(secret: str) -> dict[str, str]:
        held = {"name": "eng", "credential": secret}
        judged = {"operation": "knowledge.source.rotate", "args": held}
        return stored("policy.check", {"operation": "policy.check", "args": judged})

    short, longer = row(SHORT), row(LONG)
    assert short == longer == stored("policy.check", {"operation": "policy.check"})
    assert "_sha256" in short


@pytest.mark.parametrize(
    ("op_name", "field"), [("live.query", "handle"), ("org.sso.set", "issuer")]
)
def test_the_row_of_a_dry_run_of_an_op_that_keeps_no_payload_is_built_without_its_arguments(
    stored: Callable[[str, dict[str, Any]], dict[str, str]], op_name: str, field: str
) -> None:
    """Fails when the row of a `policy.check` call changes with an argument of a call
    whose own row keeps none of its arguments (`retains_no_payload`)."""
    assert "_sha256" not in stored(op_name, {"org": "acme", field: "one"})
    rows = [
        stored("policy.check", {"org": "acme", "namespace": "team", "operation": op_name, **held})
        for held in (
            {"args": {"org": "acme", field: "one"}},
            {"args": {"org": "acme", field: "two"}},
            {},
        )
    ]
    assert rows[0] == rows[1] == rows[2] and "_sha256" in rows[0]


@pytest.mark.parametrize(
    "held",
    [
        lambda secret: {"arguments": {"name": "eng", "credential": secret}},
        lambda secret: {"name": "eng", "label": secret},
    ],
    ids=["under-another-name", "beside-the-operation"],
)
def test_the_row_of_a_dry_run_keeps_no_argument_the_dry_run_does_not_declare(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
    held: Callable[[str], dict[str, Any]],
) -> None:
    """Fails when the row of a `policy.check` call changes with an argument that op does
    not declare: a judged call sent under another name than `args`, which no input model
    reads, so its credential would be digested."""
    own = {"org": "acme", "namespace": "team", "operation": "knowledge.source.rotate"}
    short, longer = (stored("policy.check", {**own, **held(s)}) for s in (SHORT, LONG))
    assert short == longer == stored("policy.check", own) and "_sha256" in short


def test_the_row_of_a_dry_run_whose_call_is_no_object_is_built_without_it(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
) -> None:
    """Fails when the row of a `policy.check` call that names an op changes with an `args`
    that is no object: the credential itself can be sent there."""
    own = {"org": "acme", "namespace": "team", "operation": "knowledge.source.rotate"}
    rows = [stored("policy.check", {**own, "args": sent}) for sent in (SHORT, LONG, [LONG])]
    assert rows[0] == rows[1] == rows[2] == stored("policy.check", own)
    assert "_sha256" in rows[0]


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


def test_the_row_of_a_call_stores_the_digest_the_policy_gate_judges_it_by(
    stored: Callable[[str, dict[str, Any]], dict[str, str]],
) -> None:
    """Fails when the ledger row of a call that carries a credential stores another digest
    than the one the gate judged the call by: a rule's `_sha256` leaf would compare the
    call with no row of it."""
    op_name, field, rest = _CALLS[0]
    body = {**rest, field: LONG}
    judged = policy_gate.context_for(OPERATIONS_BY_NAME[op_name], _IDENTITY, body).args
    assert stored(op_name, body)["_sha256"] == judged["_sha256"]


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
    token: str = Field("", alias="apiToken", json_schema_extra=CREDENTIAL)
    key: str = Field(
        "",
        validation_alias=AliasChoices("signingKey", AliasPath("keys", "signing")),
        json_schema_extra=CREDENTIAL,
    )


class _Logins(RootModel[list[_Login]]):
    pass


class _Nested(BaseModel):
    """A probe input whose credential sits in a model it holds; no op nests one."""

    org: str
    name: str = ""
    login: _Login | None = None
    logins: list[_Login] = Field(default_factory=list)
    by_host: dict[str, _Login] = Field(default_factory=dict)
    inner: _Nested | None = None
    rooted: _Logins | None = None


_SHAPES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "a nested model": lambda held: {"login": held},
    "a list of objects": lambda held: {"logins": [{"user": "first"}, held]},
    "the values of a mapping": lambda held: {"by_host": {"db-1": held}},
    "a model that holds itself": lambda held: {"inner": {"inner": {"login": held}}},
    "a root model": lambda held: {"rooted": [held]},
}
# The keys a nested credential is sent under: the field's name, its alias, one of several
# aliases, the first step of an alias path, and a name the model does not declare.
_SENT_AS: dict[str, Callable[[str], dict[str, Any]]] = {
    "its name": lambda secret: {"password": secret},
    "its alias": lambda secret: {"apiToken": secret},
    "one of its aliases": lambda secret: {"signingKey": secret},
    "an alias path": lambda secret: {"keys": {"signing": secret}},
    "another name": lambda secret: {"pass": secret},
}


@pytest.mark.parametrize("sent_as", _SENT_AS.values(), ids=list(_SENT_AS))
@pytest.mark.parametrize("shape", _SHAPES.values(), ids=list(_SHAPES))
def test_a_credential_in_a_model_the_input_holds_is_left_out(
    shape: Callable[[dict[str, Any]], dict[str, Any]],
    sent_as: Callable[[str], dict[str, Any]],
) -> None:
    """Fails when the map changes with a credential a nested model carries, under any key
    it can be sent as, or stays the same though another field of that model changed."""

    def projected(user: str, secret: str | None) -> dict[str, str]:
        held = {"user": user} if secret is None else {"user": user, **sent_as(secret)}
        return project_args({"org": "acme", "name": "x", **shape(held)}, _Nested)

    assert projected("reader", SHORT) == projected("reader", LONG) == projected("reader", None)
    assert projected("reader", SHORT)["_sha256"] != projected("admin", SHORT)["_sha256"]


# What a call the input refuses can send where it holds a model: the credential in place
# of the object, of an item, of a root model's list and of the mapping, and a mapping
# sent one level short, whose values are read where objects are.
_NO_OBJECT: dict[str, Callable[[str], dict[str, Any]]] = {
    "in place of the object": lambda secret: {"login": secret},
    "in place of an item": lambda secret: {"logins": [1, None, secret, {"password": secret}]},
    "in place of a root model's list": lambda secret: {"rooted": secret},
    "in place of the mapping": lambda secret: {"by_host": [secret]},
    "a mapping one level short": lambda secret: {"by_host": {"user": "u", "password": secret}},
}


@pytest.mark.parametrize("sent", _NO_OBJECT.values(), ids=list(_NO_OBJECT))
def test_a_value_that_is_no_object_where_the_input_holds_a_model_is_left_out(
    sent: Callable[[str], dict[str, Any]],
) -> None:
    """The row of a refused call is built from what it sent. Fails when the map changes
    with a value sent where the input holds a model that carries a credential: the value
    can be the credential."""
    short, longer = (
        project_args({"name": "x", **sent(secret)}, _Nested) for secret in (SHORT, LONG)
    )
    assert short == longer and set(short) == {"_sha256", "name"}


def test_a_body_that_is_no_object_and_a_call_of_no_op_are_projected() -> None:
    """Fails when a body that is no object is projected to anything, or when the body of
    a name no op has, which no input model reads, is not projected."""
    assert project_args("no-object", _Nested) == {}
    assert set(project_args({"name": "x"}, None)) == {"_sha256", "name"}


def _fails(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("no walk")


def test_a_removal_that_fails_stores_no_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a failure to leave the credentials out stores a digest of what the call
    sent."""
    monkeypatch.setattr(event_args, "without_credentials", _fails)
    assert project_args({"user": "x", "password": SHORT}, _Login) == {}


def test_a_dry_run_whose_call_cannot_be_read_is_recorded_without_the_arguments_of_that_call(
    monkeypatch: pytest.MonkeyPatch, stored: Callable[[str, dict[str, Any]], dict[str, str]]
) -> None:
    """Fails when the row of a `policy.check` call is not written, or is built with the
    arguments of the call it judges, because their credentials could not be left out:
    it is the row of the same call without them."""
    op_name, field, rest = _CALLS[0]
    judged_model = OPERATIONS_BY_NAME[op_name].input_model
    read = event_args.read_args

    def read_unless_judged(raw: dict[Any, Any], model: type[BaseModel] | None) -> dict[Any, Any]:
        if model is judged_model:
            raise RuntimeError("no walk")
        return read(raw, model)

    monkeypatch.setattr(event_args, "read_args", read_unless_judged)
    own = {"org": "acme", "namespace": "team", "operation": op_name}
    row = stored("policy.check", {**own, "args": {**rest, field: SHORT}})
    assert row["_sha256"] == project_args(own, PolicyCheckInput)["_sha256"]
    assert row == stored("policy.check", own)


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
        maps = [project_args({"consumer": "sdk", **call}, model) for call in (short, longer)]
        assert maps[0] == maps[1] and "_sha256" in maps[0]
        assert _says_of(maps[1], path.rsplit(".", 1)[-1], LONG) == []


class _Key(TypedDict):
    secret: Annotated[str, Field(json_schema_extra=CREDENTIAL)]


class _HeldByNoModel(BaseModel):
    key: _Key | None = None


class _MarkedInAUnion(BaseModel):
    key: Annotated[str, Field(json_schema_extra=CREDENTIAL)] | None = None


def _marked_in(schema: Any) -> int:
    """How many places of a JSON schema carry the mark, at any depth."""
    if isinstance(schema, dict):
        own = schema.get("x-loom-credential") is True
        return own + sum(_marked_in(value) for value in schema.values())
    if isinstance(schema, list):
        return sum(_marked_in(value) for value in schema)
    return 0


def _marks(model: type[BaseModel]) -> tuple[int, int]:
    """How many places the JSON schema of `model` marks as carrying a credential, in
    every type it holds, and how many fields the census above walks as marked."""
    declared = _marked_in(model.model_json_schema())
    return declared, len({id(info) for _, info in input_fields(model) if marked(info)})


def test_every_mark_of_an_input_sits_where_the_census_walks() -> None:
    """Fails when an op's input marks a field under a holder that is no model (a typed
    dict, a dataclass, a named type alias) or on one member of a field's union: the
    census has no case for it, and neither the map of a call nor the key of a stored
    answer's hash reads its mark."""
    unwalked = sorted(op.name for op in ALL_OPERATIONS if len(set(_marks(op.input_model))) != 1)
    assert unwalked == []
    assert _marks(_Nested) == (3, 3)
    for unread in (_HeldByNoModel, _MarkedInAUnion):
        assert _marks(unread) == (1, 0) and not carries_credential(unread)
