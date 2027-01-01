"""The ops that carry a contract number keep the schemas pinned in
`tests/unit/snapshots/stable_op_contracts.json`, and a change to them follows the
contract rules of `server.operations.stable_contracts`."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import os
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel, Field, create_model

from server.assistant.api.models_chat import (
    CHAT_EVENTS,
    ChatCompletionsRequest,
    ChatContentPart,
    ChatRequestMessage,
)
from server.assistant.app import routes, runtime
from server.auth.route_models import WhoamiAnswer
from server.core.read_envelope import Envelope
from server.knowledge.api.models_knowledge import KnowledgeGetOutput
from server.operations.deprecations import DEPRECATIONS, Deprecation, Side, Status
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.route_contracts import ROUTE_CONTRACTS, RouteContract
from server.operations.stable_contracts import (
    ContractChange,
    check_bumps,
    diff_contract,
    envelope_conformance,
    flatten,
    route_entry,
    snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = REPO_ROOT / "tests/unit/snapshots/stable_op_contracts.json"
UPDATE = os.environ.get("LOOM_UPDATE_CONTRACT_SNAPSHOT") == "1"
COMMAND = "LOOM_UPDATE_CONTRACT_SNAPSHOT=1 .venv/bin/python -m pytest tests/unit/test_stable_op_contracts.py"
ROWS = "server/operations/deprecations.py"
CHAT_ROUTE = "/v1/assistant/chat/completions"


def test_snapshot_matches_registry() -> None:
    current = snapshot()
    pinned = json.loads(SNAPSHOT.read_text(encoding="utf-8")) if SNAPSHOT.exists() else {}
    if UPDATE:
        errors = check_bumps(pinned, current, DEPRECATIONS)
        assert not errors, "\n".join(errors)
        SNAPSHOT.write_text(json.dumps(current, sort_keys=True, indent=1) + "\n", encoding="utf-8")
        return
    if pinned != current:
        lines = [c.line() for c in diff_contract(pinned, current)]
        pytest.fail(
            "stable_op_contracts.json differs from the registry:\n"
            + "\n".join(lines or ["(the version or the layout differs)"])
            + f"\nRun {COMMAND}"
        )


def test_a_contract_needs_stable() -> None:
    pinned = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["ops"]
    with_contract = {op.name for op in ALL_OPERATIONS if op.contract >= 1}
    assert (
        sorted(op.name for op in ALL_OPERATIONS if op.contract >= 1 and op.maturity != "stable")
        == []
    )
    assert sorted(with_contract) == sorted(pinned)
    assert all(entry["contract"] >= 1 for entry in pinned.values())


# The stable set: the ops and routes whose schemas are pinned, with their contracts. No
# other op carries a contract. `knowledge.get` starts at 1, its `coverage` the extraction
# report: the `changed` row at 2 announces the shared block, which a later rise makes it
# once a release carries the row. The stable ops that label what they store are at 2: a
# bot's write that declares nothing after reading nothing is refused there.
STABLE_SET = {
    "assistant.ask": 1,
    "assistant.feedback.submit": 1,
    "delegation.consent_link": 1,
    "delegation.list": 1,
    "identity.members_in": 1,
    "insights.catalog": 1,
    "insights.query": 1,
    "knowledge.bulk_add": 2,
    "knowledge.catalog": 1,
    "knowledge.get": 1,
    "knowledge.query": 1,
    "live.query": 1,
    "memory.bulk_set": 2,
    "memory.set": 2,
    "search.query": 1,
    "stewardship.get": 1,
    "working_memory.set": 2,
}
STABLE_ROUTES = {"/oauth/token": 1, "/v1/assistant/chat/completions": 1, "/v1/whoami": 1}


def test_the_stable_set_is_complete() -> None:
    assert {op.name: op.contract for op in ALL_OPERATIONS if op.contract >= 1} == STABLE_SET
    pinned_routes = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["routes"]
    assert {key: entry["contract"] for key, entry in pinned_routes.items()} == STABLE_ROUTES
    assert set(pinned_routes["/oauth/token"]) == {"contract", "maturity", "response", "error"}
    # The chat route's body, its whole answer and each `loom.*` event it streams; its
    # refusals answer the shared error envelope.
    assert set(pinned_routes[CHAT_ROUTE]) == {
        "contract",
        "maturity",
        "request",
        "response",
        *(f"event:{name}" for name in CHAT_EVENTS),
    }
    assert (
        Deprecation(
            "knowledge.get",
            "coverage",
            "output",
            "changed",
            2,
            "`extraction` holds the extraction report; `coverage` becomes the shared coverage block.",
        )
        in DEPRECATIONS
    )


def _keys_read(tree: ast.AST, mapping: str) -> set[str]:
    """The keys `tree` reads from the dict named `mapping`, by `.get(key)` or `[key]`: a
    constant, or a comprehension's variable over a tuple of constants."""
    loops = {
        gen.target.id: gen.iter
        for gen in ast.walk(tree)
        if isinstance(gen, ast.comprehension) and isinstance(gen.target, ast.Name)
    }
    read: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=ast.Attribute(value=ast.Name(id=name), attr="get"), args=[key, *_]):
                pass
            case ast.Subscript(value=ast.Name(id=name), slice=key):
                pass
            case _:
                continue
        if name != mapping:
            continue
        if isinstance(key, ast.Name):
            over = loops.get(key.id)
            assert isinstance(over, ast.Tuple), ast.unparse(node)
            keys = over.elts
        else:
            keys = [key]
        for k in keys:
            assert isinstance(k, ast.Constant) and isinstance(k.value, str), ast.unparse(node)
            read.add(k.value)
    return read


def test_chat_route_reads_only_declared_keys() -> None:
    """The chat route parses its body itself: each key `routes.py` reads from the body,
    and each key `runtime.admitted_messages` reads from a message (`m`) and from a content
    part (`p`), is a field of the pinned request, and each field is read. The
    traffic-class classifier the route hands the body to reads the hint keys any call may
    carry (`request_hint`), which stay outside the contract as they do for every op."""
    route = ast.parse(Path(routes.__file__).read_text(encoding="utf-8"))
    parser = ast.parse(inspect.getsource(runtime.admitted_messages))
    assert _keys_read(route, "payload") == set(ChatCompletionsRequest.model_fields)
    assert _keys_read(parser, "m") == set(ChatRequestMessage.model_fields)
    assert _keys_read(parser, "p") == set(ChatContentPart.model_fields)


class _Part(BaseModel):
    """A part."""

    label: str = Field(description="What the part is called.", examples=["a"])


class _Piece(BaseModel):
    label: str = Field(title="Label")


class _Worded(BaseModel):
    """One wording."""

    parts: list[_Part] = Field(default_factory=list, description="The parts.")


class _Reworded(BaseModel):
    """Another wording, another model name for the items."""

    parts: list[_Piece] = Field(default_factory=list, title="Parts")


def test_whoami_fields_are_pinned() -> None:
    """Dropping a field `/v1/whoami` answers is a breaking change to the pinned route."""
    fields = {
        name: (info.annotation, info)
        for name, info in WhoamiAnswer.model_fields.items()
        if name != "holds_own_grant"
    }
    lesser = create_model("WhoamiAnswer", __base__=BaseModel, **fields)  # type: ignore[call-overload]
    whoami = next(r for r in ROUTE_CONTRACTS if r.key == "/v1/whoami")
    pinned = snapshot()
    current = {
        **pinned,
        "routes": {
            **pinned["routes"],
            "/v1/whoami": route_entry(dataclasses.replace(whoami, response=lesser)),
        },
    }
    changes = diff_contract(pinned, current)
    assert ContractChange("route:/v1/whoami", "response", "holds_own_grant", "removed", True) in (
        changes
    )
    assert check_bumps(pinned, current, DEPRECATIONS) != []


def test_flatten_ignores_wording_and_def_names() -> None:
    assert flatten(_Worded, side="output") == flatten(_Reworded, side="output")
    assert flatten(_Worded, side="output")["parts[].label"] == {
        "type": ["string"],
        "required": True,
    }


class _Node(BaseModel):
    name: str
    children: list[_Node] = Field(default_factory=list)


def test_flatten_cuts_recursion() -> None:
    flat = flatten(_Node, side="output")
    assert flat["children[]"] == {"recursion": "$", "required": True}
    assert sorted(flat) == ["$", "children", "children[]", "name"]


def test_output_schemas_use_validation_mode() -> None:
    flat = flatten(KnowledgeGetOutput, side="output")
    assert {"found", "source_uri", "coverage", "extraction", "items[].source_uri"} <= flat.keys()


class _In(BaseModel):
    q: str = Field(max_length=200)
    ref: str | None = None
    mode: Literal["a", "b", "c"] = "a"


class _Out(BaseModel):
    total: int
    note: str = ""
    state: Literal["ok", "partial"] = "ok"
    items: list[_Part] = Field(default_factory=list)


class _InLessRef(BaseModel):
    q: str = Field(max_length=200)
    mode: Literal["a", "b", "c"] = "a"


class _InOptionalAdded(_In):
    extra: str = ""


class _InRequiredAdded(_In):
    need: str


class _InNotNull(BaseModel):
    q: str = Field(max_length=200)
    ref: str = ""
    mode: Literal["a", "b", "c"] = "a"


class _InEnumLost(BaseModel):
    q: str = Field(max_length=200)
    ref: str | None = None
    mode: Literal["a", "b"] = "a"


class _InDefault(BaseModel):
    q: str = Field(max_length=200)
    ref: str | None = None
    mode: Literal["a", "b", "c"] = "b"


class _InShorter(BaseModel):
    q: str = Field(max_length=100)
    ref: str | None = None
    mode: Literal["a", "b", "c"] = "a"


class _OutEnumAdded(BaseModel):
    total: int
    note: str = ""
    state: Literal["ok", "partial", "empty"] = "ok"
    items: list[_Part] = Field(default_factory=list)


class _OutLessNote(BaseModel):
    total: int
    state: Literal["ok", "partial"] = "ok"
    items: list[_Part] = Field(default_factory=list)


class _OutNoteRequired(BaseModel):
    total: int
    note: str
    state: Literal["ok", "partial"] = "ok"
    items: list[_Part] = Field(default_factory=list)


class _OutTotalOptional(BaseModel):
    total: int = 0
    note: str = ""
    state: Literal["ok", "partial"] = "ok"
    items: list[_Part] = Field(default_factory=list)


class _OutTotalNullable(BaseModel):
    total: int | None
    note: str = ""
    state: Literal["ok", "partial"] = "ok"
    items: list[_Part] = Field(default_factory=list)


class _Bare(BaseModel):
    pass


class _Counted(BaseModel):
    count: int = 0


class _OutItemsBare(BaseModel):
    total: int
    note: str = ""
    state: Literal["ok", "partial"] = "ok"
    items: list[_Bare] = Field(default_factory=list)


class _OutItemsRetyped(BaseModel):
    total: int
    note: str = ""
    state: Literal["ok", "partial"] = "ok"
    items: list[_Counted] = Field(default_factory=list)


class _OutItemsRenamed(BaseModel):
    total: int
    note: str = ""
    state: Literal["ok", "partial"] = "ok"
    items: list[_Piece] = Field(default_factory=list)


def _snap(
    inp: type[BaseModel] = _In, out: type[BaseModel] = _Out, *, contract: int = 1
) -> dict[str, Any]:
    entry = {
        "contract": contract,
        "maturity": "stable",
        "input": flatten(inp, side="input"),
        "output": flatten(out, side="output"),
    }
    return {"version": 1, "ops": {"x.read": entry}, "routes": {}}


@pytest.mark.parametrize(
    ("inp", "out", "change"),
    [
        (_InLessRef, _Out, ("input", "ref", "removed", True)),
        (_InOptionalAdded, _Out, ("input", "extra", "added", False)),
        (_InRequiredAdded, _Out, ("input", "need", "required_added", True)),
        (_InNotNull, _Out, ("input", "ref", "type_changed", True)),
        (_InEnumLost, _Out, ("input", "mode", "enum_removed", True)),
        (_In, _OutEnumAdded, ("output", "state", "enum_added", False)),
        (_InDefault, _Out, ("input", "mode", "default_changed", True)),
        (_InShorter, _Out, ("input", "q", "bound_tightened", True)),
        (_In, _OutLessNote, ("output", "note", "removed", True)),
        (_In, _OutNoteRequired, ("output", "note", "required_added", False)),
        (_In, _OutTotalOptional, ("output", "total", "required_dropped", True)),
        (_In, _OutTotalNullable, ("output", "total", "type_changed", True)),
    ],
)
def test_diff_kinds(
    inp: type[BaseModel], out: type[BaseModel], change: tuple[str, str, str, bool]
) -> None:
    changes = diff_contract(_snap(), _snap(inp, out))
    assert ContractChange("x.read", *change) in changes


class _OneDraft(BaseModel):
    draft: Literal["mine"] = "mine"


class _TwoDrafts(BaseModel):
    draft: Literal["mine", "theirs"] = "mine"


class _Pick(BaseModel):
    pick: _Part | str


class _PickMore(BaseModel):
    pick: _Part | _In | str


class _PickSwapped(BaseModel):
    pick: _In | _Part | str


@pytest.mark.parametrize(
    ("old", "new", "changes"),
    [
        # A one-value `Literal` is pinned as a `const`: a second value widens it.
        (
            _OneDraft,
            _TwoDrafts,
            [
                ("input", "draft", "enum_added", False),
                ("output", "draft", "enum_added", False),
            ],
        ),
        (
            _TwoDrafts,
            _OneDraft,
            [
                ("input", "draft", "enum_removed", True),
                ("output", "draft", "enum_removed", False),
            ],
        ),
        # A branch beside one of its type is a branch added, not the first one renamed.
        (
            _Pick,
            _PickMore,
            [
                ("input", "pick|object#1", "added", False),
                ("input", "pick", "type_widened", False),
                ("output", "pick|object#1", "added", False),
                ("output", "pick", "type_changed", True),
            ],
        ),
        # ... wherever it goes among them.
        (
            _Pick,
            _PickSwapped,
            [
                ("input", "pick|object#0", "added", False),
                ("input", "pick", "type_widened", False),
                ("output", "pick|object#0", "added", False),
                ("output", "pick", "type_changed", True),
            ],
        ),
        # Two branches of one type swapped are no change.
        (_PickMore, _PickSwapped, []),
    ],
)
def test_diff_pairs_values_and_branches_by_what_they_hold(
    old: type[BaseModel], new: type[BaseModel], changes: list[tuple[str, str, str, bool]]
) -> None:
    got = diff_contract(_snap(old, old), _snap(new, new))
    assert got == [ContractChange("x.read", *change) for change in changes]


class _Report(BaseModel):
    unit: str = ""
    total: int = 0


class _OpenReport(BaseModel):
    report: dict[str, Any] | None = None


class _ModelReport(BaseModel):
    report: _Report | None = None


class _AnyValue(BaseModel):
    value: Any = ""


class _AnyOrNullValue(BaseModel):
    value: Any | None = ""


class _StrValue(BaseModel):
    value: str = ""


class _Sets(BaseModel):
    sets: dict[str, int] = Field(default_factory=dict, max_length=8)
    tags: list[str] = Field(default_factory=list)


class _FewerSets(BaseModel):
    sets: dict[str, int] = Field(default_factory=dict, max_length=4)
    tags: set[str] = Field(default_factory=set)


@pytest.mark.parametrize(
    ("old", "new", "changes"),
    [
        # An open map retyped to a model loses the values of every other key.
        (
            _OpenReport,
            _ModelReport,
            [
                ("input", "report{}", "removed", True),
                ("input", "report.total", "added", False),
                ("input", "report.unit", "added", False),
                ("output", "report{}", "removed", True),
                ("output", "report.total", "added", False),
                ("output", "report.unit", "added", False),
            ],
        ),
        # A value of any type that takes one has lost every other, and one that takes any
        # gains them: a client may send more, and a reader meets values it did not.
        (
            _AnyValue,
            _StrValue,
            [("input", "value", "type_changed", True), ("output", "value", "type_changed", True)],
        ),
        (
            _StrValue,
            _AnyValue,
            [("input", "value", "type_widened", False), ("output", "value", "type_changed", True)],
        ),
        # Any value holds null already.
        (_AnyValue, _AnyOrNullValue, []),
        # Fewer keys in a map, or no repeats in a list, narrow what a client may send.
        (
            _Sets,
            _FewerSets,
            [
                ("input", "sets", "bound_tightened", True),
                ("input", "tags", "bound_tightened", True),
            ],
        ),
    ],
)
def test_diff_reads_maps_bounds_and_values_of_any_type(
    old: type[BaseModel], new: type[BaseModel], changes: list[tuple[str, str, str, bool]]
) -> None:
    got = diff_contract(_snap(old, old), _snap(new, new))
    assert got == [ContractChange("x.read", *change) for change in changes]


def test_a_map_retyped_to_a_model_needs_a_rise() -> None:
    old = _snap(_In, _OpenReport)
    assert check_bumps(old, _snap(_In, _ModelReport), []) == [
        f"x.read: report{{}} removed is a breaking change; raise contract from 1 to 2 and add "
        f"its row to {ROWS}"
    ]
    risen = _snap(_In, _ModelReport, contract=2)
    assert check_bumps(old, risen, [_row("report", "changed")]) == []


def test_a_route_is_pinned_side_by_side() -> None:
    route = RouteContract("/v1/x", 1, request=_In, response=_Out, error=_Part, events={"hit": _Out})
    entry = route_entry(route)
    assert sorted(entry) == ["contract", "error", "event:hit", "maturity", "request", "response"]
    pinned = {"version": 1, "ops": {}, "routes": {route.key: entry}}
    # A request is sent, an event read: a tighter request bound and an event field removed
    # both break the route.
    changed = dataclasses.replace(route, request=_InShorter, events={"hit": _OutLessNote})
    after = {"version": 1, "ops": {}, "routes": {route.key: route_entry(changed)}}
    assert diff_contract(pinned, after) == [
        ContractChange("route:/v1/x", "event:hit", "note", "removed", True),
        ContractChange("route:/v1/x", "request", "q", "bound_tightened", True),
    ]
    assert check_bumps(pinned, after, []) == [
        f"route:/v1/x: note removed is a breaking change; raise contract from 1 to 2 and add "
        f"its row to {ROWS}",
        f"route:/v1/x: q bound_tightened is a breaking change; raise contract from 1 to 2 and "
        f"add its row to {ROWS}",
    ]


def test_a_route_side_that_comes_or_goes_is_named_at_its_root() -> None:
    route = RouteContract("/v1/x", 1, response=_Out, events={"hit": _Out})
    pinned = {"version": 1, "ops": {}, "routes": {route.key: route_entry(route)}}
    quiet = dataclasses.replace(route, events={})
    after = {"version": 1, "ops": {}, "routes": {route.key: route_entry(quiet)}}
    assert diff_contract(pinned, after) == [
        ContractChange("route:/v1/x", "event:hit", "$", "removed", True)
    ]
    assert diff_contract(after, pinned) == [
        ContractChange("route:/v1/x", "event:hit", "$", "added", False)
    ]
    # The side that went is what its row names.
    assert check_bumps(pinned, after, []) == [
        f"route:/v1/x: event:hit removed is a breaking change; raise contract from 1 to 2 and "
        f"add its row to {ROWS}"
    ]
    risen_route = route_entry(dataclasses.replace(quiet, contract=2))
    risen = {"version": 1, "ops": {}, "routes": {route.key: risen_route}}
    gone = Deprecation("/v1/x", "event:hit", "output", "removed", 2, "Read `response` instead.")
    assert check_bumps(pinned, risen, []) == [
        f"route:/v1/x: contract 2 has no row in {ROWS} naming event:hit (output)"
    ]
    assert check_bumps(pinned, risen, [gone]) == []


def test_a_renamed_model_is_no_change() -> None:
    assert diff_contract(_snap(), _snap(_In, _OutItemsRenamed)) == []
    # A path added under a new field is named once, at the field.
    assert diff_contract(_snap(), _snap(_InOptionalAdded, _Out)) == [
        ContractChange("x.read", "input", "extra", "added", False)
    ]


def _row(
    field: str,
    status: Status = "removed",
    contract: int = 2,
    side: Side = "output",
    removes: tuple[str, ...] = (),
) -> Deprecation:
    return Deprecation(
        "x.read", field, side, status, contract, "Read `total` instead.", removes=removes
    )


def test_bump_rules() -> None:
    old = _snap()
    broken = _snap(_In, _OutLessNote)
    assert check_bumps(old, broken, []) == [
        f"x.read: note removed is a breaking change; raise contract from 1 to 2 and add its row to {ROWS}"
    ]
    assert check_bumps(old, _snap(_In, _OutLessNote, contract=3), [_row("note", contract=3)]) == [
        "x.read: contract went from 1 to 3; a contract rises by one"
    ]
    bumped = _snap(_In, _OutLessNote, contract=2)
    assert check_bumps(old, bumped, []) == [
        f"x.read: contract 2 has no row in {ROWS} naming note (output)"
    ]
    assert check_bumps(old, bumped, [_row("note", "deprecated", 2, "input")]) == [
        f"x.read: contract 2 has no row in {ROWS} naming note (output)"
    ]
    assert check_bumps(old, bumped, [_row("note")]) == []
    # A meaning change with the same shape: a `changed` row at the new contract.
    same = _snap(contract=2)
    assert check_bumps(old, same, [_row("note", "changed")]) == []
    assert check_bumps(old, same, []) == [
        "x.read: contract 2 names no breaking change and no `changed` row"
    ]
    # A row that names `removes` describes the whole change under its field.
    narrowed = _snap(_In, _OutItemsBare, contract=2)
    removes = _row("items", "changed", removes=("items[].label",))
    assert check_bumps(old, narrowed, [removes]) == []
    retyped = _snap(_In, _OutItemsRetyped, contract=2)
    assert check_bumps(old, retyped, [removes]) == [
        "x.read: contract 2 row on items names `removes`, but the change under it is "
        "items[].count added, items[].label removed; `removes` names a change that only "
        "removes those paths"
    ]
    assert check_bumps(old, retyped, [_row("items", "changed")]) == []
    assert check_bumps(old, same, [_row("items", "changed", removes=("items[].label",))]) == [
        "x.read: contract 2 row on items names `removes`, but the change under it is "
        "nothing; `removes` names a change that only removes those paths"
    ]
    # An additive change needs no rise.
    assert check_bumps(old, _snap(_InOptionalAdded, _Out), []) == []
    gone = {"version": 1, "ops": {}, "routes": {}}
    assert check_bumps(old, gone, []) == [
        "x.read: left the stable set with no `removed` row for the op"
    ]
    assert check_bumps(old, gone, [_row("", "removed", 2, "input")]) == []
    assert check_bumps(_snap(contract=2), _snap(contract=1), []) == [
        "x.read: contract went from 2 to 1; a contract rises by one"
    ]
    # An op pinned for the first time may start at any contract.
    assert check_bumps(gone, _snap(contract=2), []) == []
    experimental = _snap()
    experimental["ops"]["x.read"]["maturity"] = "experimental"
    assert check_bumps(gone, experimental, []) == [
        "x.read: contract 1 declared on an experimental op; a contract needs maturity stable"
    ]


class _WrongTruncated(Envelope):
    truncated: int = 0  # type: ignore[assignment]


class _StringNext(Envelope):
    next: str | None = None


class _NoEnvelope(BaseModel):
    found: bool = False


def test_envelope_conformance() -> None:
    pinned = [op for op in ALL_OPERATIONS if op.contract >= 1 and op.read_only]
    assert pinned
    # `knowledge.get` answers its extraction report under `coverage` until contract 2, which
    # its `changed` row announces, makes it the shared block on the envelope.
    assert {op.name: envelope_conformance(op) for op in pinned} == {
        op.name: [] for op in pinned
    } | {"knowledge.get": ["knowledge.get: output does not subclass Envelope"]}
    base = OPERATIONS_BY_NAME["search.query"]
    assert envelope_conformance(dataclasses.replace(base, output_model=_WrongTruncated)) == [
        "search.query: truncated differs from the shared envelope"
    ]
    assert envelope_conformance(dataclasses.replace(base, output_model=_StringNext)) == [
        "search.query: next is not a NextCall"
    ]
    assert envelope_conformance(dataclasses.replace(base, output_model=_NoEnvelope)) == [
        "search.query: output does not subclass Envelope"
    ]
    # An op that changes state answers no envelope.
    assert envelope_conformance(OPERATIONS_BY_NAME["memory.set"]) == []
