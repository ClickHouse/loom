"""The ledger row of a call whose arguments, or the answer fields the row copies, name a
per-item decision's key keeps no argument of the call: its `memory_key` column is empty, and
its `args` hold no entry, digest, answer field or error message of the call, and say
`args_withheld`, so a history policy leaf that compares arguments counts the row as a call it
may ask about. That holds for a served call, one answered as for a missing key, one addressed
by id whose answer names the key, a validation refusal and a call whose handler failed, over
HTTP and MCP alike. A per-item key carries a digest of the list origin of the item its
decision was mined from, and the row's readers are every reader of the collection it is filed
in. A call of an ordinary key, a decision's of the whole collection included, keeps its key
and its arguments, and so does a call whose answer names a per-item key only in a field the
row keeps a count of, such as the keys a `memory.ask` answer cites."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel

from server.core.errors import register_exception_handler
from server.core.event_source import ARGS_WITHHELD
from server.memory.api.models_ask import MemoryAskOutput
from server.memory.domain.decision_scope import decision_key, item_key
from server.observability import event_args
from server.operations import registry
from server.transport import _common
from tests.unit.nesting_transports import IDENT, Transports, probe, wire

ITEM = item_key("deploy", "How releases roll out", "drive:folder-1")
PLAIN = decision_key("deploy", "How releases roll out")
# The list origin's digest the per-item key carries: no field of a row may hold it.
ORIGIN_DIGEST = ITEM.rpartition("~")[2]
MEMORY_ID = "11111111-1111-1111-1111-111111111111"


class _Keyed(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    memory_key: str = ""
    keys: list[str] = []
    note: str = ""


class _ById(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    memory_id: str


class _Answer(BaseModel):
    found: bool = False
    memory_key: str = ""
    memory_id: str = ""


@pytest.mark.parametrize(
    ("args", "result"),
    [
        pytest.param({**IDENT, "memory_key": ITEM}, None, id="key"),
        pytest.param({**IDENT, "keys": [PLAIN, ITEM]}, None, id="key-list"),
        pytest.param({**IDENT, "items": [{"memory_key": ITEM, "value": "v"}]}, None, id="nested"),
        pytest.param({**IDENT, "weights": {ITEM: 1}}, None, id="object-key"),
        pytest.param(
            {**IDENT, "memory_id": MEMORY_ID},
            _Answer(found=True, memory_key=ITEM),
            id="answer-model",
        ),
        pytest.param({**IDENT, "memory_id": MEMORY_ID}, {"memory_key": ITEM}, id="answer-object"),
        pytest.param({**IDENT}, {"removed": (PLAIN, ITEM)}, id="answer-list"),
        pytest.param({**IDENT}, {"prompt_blocks": {PLAIN: 3, ITEM: 120}}, id="answer-map-key"),
    ],
)
def test_a_call_that_names_a_per_item_key_keeps_no_argument(
    args: dict[str, Any], result: Any
) -> None:
    """Fails when a per-item key in an argument, at any depth or as an object's key, or in
    a top-level identifier field of the answer the row copies, a string, a list's or a
    numeric map's key, leaves the row its arguments."""
    assert _common.ledger_withholds_arguments(args, result)


@pytest.mark.parametrize(
    ("args", "result"),
    [
        pytest.param(
            {**IDENT, "memory_key": PLAIN, "keys": ["note-1", PLAIN]},
            _Answer(found=True, memory_key=PLAIN),
            id="collection-key",
        ),
        pytest.param({**IDENT, "memory_key": f"{PLAIN}~s{'c' * 8}"}, None, id="disambiguated"),
        pytest.param({**IDENT, "query": f"what did {ITEM} decide"}, None, id="in-a-text"),
        # A row keeps no entry of an answer's nested fields, only counts of them.
        pytest.param({**IDENT}, {"results": [{"memory_key": ITEM}]}, id="answer-hit"),
        # Nor of a top-level field outside `IDENTIFIER_KEYS`, such as the keys an ask cites.
        pytest.param({**IDENT}, MemoryAskOutput(memory_keys=[PLAIN, ITEM]), id="answer-cited"),
        pytest.param({**IDENT}, {"found_keys": (PLAIN, ITEM)}, id="answer-other-list"),
        # A row keeps a list's first items, and a map's keys only when its values are numbers.
        pytest.param(
            {**IDENT},
            {"removed": [PLAIN] * event_args._MAX_LIST_ITEMS + [ITEM]},
            id="answer-past-list",
        ),
        pytest.param({**IDENT}, {"prompt_blocks": {ITEM: "text"}}, id="answer-text-map"),
        pytest.param({**IDENT, "memory_key": ITEM.upper()}, None, id="upper-case"),
    ],
)
def test_a_call_that_names_no_per_item_key_keeps_its_arguments(
    args: dict[str, Any], result: Any
) -> None:
    """Fails when a call whose arguments and answer's fields name only ordinary keys, a
    decision's of the whole collection and a disambiguated one among them, or name a per-item
    key only inside a text or in an answer field the row copies none of, is filed with no
    argument."""
    assert not _common.ledger_withholds_arguments(args, result)


def test_an_unplaced_row_reads_only_the_answer_fields_it_keeps() -> None:
    """Fails when the answer of a call no check placed in a namespace, whose row keeps none
    of the answer's names, withholds the arguments for a per-item key in a name field, or
    keeps them for one in a field such a row keeps (`ledger_keeps_result_names`)."""
    named = {"memory_key": ITEM}
    assert not _common.ledger_withholds_arguments(IDENT, named, keep_result_names=False)
    assert _common.ledger_withholds_arguments(IDENT, named)
    mapped = {"prompt_blocks": {ITEM: 120}}
    assert _common.ledger_withholds_arguments(IDENT, mapped, keep_result_names=False)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    rows: list[Any] = []

    async def _get(inp: _Keyed) -> _Answer:
        return _Answer(found=True, memory_key=inp.memory_key, memory_id=MEMORY_ID)

    async def _miss(_inp: _Keyed) -> _Answer:
        return _Answer()

    async def _by_id(inp: _ById) -> _Answer:
        return _Answer(found=True, memory_key=ITEM, memory_id=inp.memory_id)

    async def _fail(inp: _Keyed) -> _Answer:
        raise RuntimeError(f"no row at {inp.memory_key}")

    async def _cite(_inp: _Keyed) -> MemoryAskOutput:
        return MemoryAskOutput(
            answer="a", memory_keys=[PLAIN, ITEM], memory_key_versions=["1", "1"]
        )

    ops = {
        "served": probe("test.item_key_get", _Keyed, _Answer, _get, writes=False),
        "missing": probe("test.item_key_miss", _Keyed, _Answer, _miss, writes=False),
        "by_id": probe("test.item_key_by_id", _ById, _Answer, _by_id, writes=False),
        "failed": probe("test.item_key_fails", _Keyed, _Answer, _fail, writes=False),
        "cited": probe("test.item_key_cite", _Keyed, MemoryAskOutput, _cite, writes=False),
    }
    wired = wire(monkeypatch, list(ops.values()), rows)
    register_exception_handler(wired.app)
    for op in ops.values():
        monkeypatch.setitem(registry.OPERATIONS_BY_NAME, op.name, op)
    return {**ops, "wired": wired, "rows": rows}


def _row(env: dict[str, Any], outcome: str, transport: str, body: dict[str, Any]) -> Any:
    """The one row `body` leaves over `transport` when its call is served, answered as for
    a missing key, addressed by id, refused at validation or fails in its handler."""
    wired: Transports = env["wired"]
    op = env["served" if outcome == "refused" else outcome]
    if transport == "http":
        status = {"refused": 422, "failed": 500}.get(outcome, 200)
        assert wired.post(op, body).status_code == status
    elif outcome == "failed":
        assert "error" in wired.frames(op, body, batch=False).json()
    else:
        assert wired.call(op, body)["isError"] is (outcome == "refused")
    (row,) = env["rows"]
    assert row.transport == transport
    return row


_BODIES: dict[str, dict[str, Any]] = {
    "served": {**IDENT, "memory_key": ITEM, "note": "n"},
    "missing": {**IDENT, "memory_key": ITEM, "note": "n"},
    "by_id": {**IDENT, "memory_id": MEMORY_ID},
    # A refusal of another field, the per-item key in a list beside it.
    "refused": {**IDENT, "keys": [ITEM], "note": ["not", "text"]},
    "failed": {**IDENT, "memory_key": ITEM},
}


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("outcome", sorted(_BODIES))
def test_the_row_of_a_call_naming_a_per_item_key_holds_nothing_of_it(
    env: dict[str, Any], outcome: str, transport: str
) -> None:
    """Fails when the row of a call whose arguments or answer name a per-item key holds the
    key or its list origin's digest in any field, its `memory_key` column or an `args` entry,
    digest, answer field or error message included, or does not say `args_withheld`."""
    row = _row(env, outcome, transport, _BODIES[outcome])
    assert row.memory_key == ""
    assert row.args[ARGS_WITHHELD] == "true"
    assert ORIGIN_DIGEST not in repr(row)
    assert not {"memory_key", "memory_id", "_sha256", "note", "keys", "error"} & row.args.keys()
    assert not [key for key in row.args if key.startswith("out_memory")]


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_row_of_a_call_naming_an_ordinary_key_keeps_it(
    env: dict[str, Any], transport: str
) -> None:
    """Fails when a served call of a decision of the whole collection loses its key, its
    arguments or its answer's names, or says `args_withheld`. MCP files no `memory_key`
    column."""
    body = {**IDENT, "memory_key": PLAIN, "note": "n"}
    row = _row(env, "served", transport, body)
    assert row.memory_key == (PLAIN if transport == "http" else "")
    assert ARGS_WITHHELD not in row.args
    assert row.args["memory_key"] == row.args["out_memory_key"] == PLAIN
    assert row.args["out_memory_id"] == MEMORY_ID
    assert "_sha256" in row.args


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_row_of_an_answer_citing_a_per_item_key_keeps_its_arguments(
    env: dict[str, Any], transport: str
) -> None:
    """Fails when a call whose answer names a per-item key only among the keys a
    `memory.ask` answer cites, of which its row keeps no entry, is filed with no argument,
    or its row holds the key or its list origin's digest in any field."""
    body = {**IDENT, "memory_key": PLAIN, "note": "n"}
    row = _row(env, "cited", transport, body)
    assert ARGS_WITHHELD not in row.args
    assert row.args["memory_key"] == PLAIN
    assert "_sha256" in row.args
    assert ORIGIN_DIGEST not in repr(row)
