"""The ledger row of a call whose arguments, the answer fields the row copies or its error
message hold a per-item decision's key, alone or within a text such as a decision's address
or a citation, keeps no argument of the call: its `memory_key` column is empty, and its
`args` hold no entry, digest, answer field or error message of the call, and say
`args_withheld`, so a history policy leaf that compares arguments counts the row as a call it
may ask about. That holds for a served call, one answered as for a missing key, one addressed
by id whose answer names the key, one addressed by a decision's address, a validation refusal
and a call whose handler failed, over HTTP and MCP alike, and for an answer the check cannot
read. A per-item key carries a digest of the list origin of the item its decision was mined
from, and the row's readers are every reader of the collection it is filed in. A call of an
ordinary key or address, a decision's of the whole collection included, keeps its key and its
arguments, and so does a call whose answer names a per-item key only in a field the row keeps
a count of, such as the keys a `memory.ask` answer cites."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, field_serializer

from server.core.errors import register_exception_handler
from server.core.event_source import ARGS_WITHHELD
from server.knowledge.domain.addresses import decision_address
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
# The address a links graph names a per-item decision by, and a node's `cut.next` sends as
# `source_uri`: the key's `:` percent-encoded.
ITEM_ADDRESS = decision_address("team", ITEM)
PLAIN_ADDRESS = decision_address("team", PLAIN)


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


class _Read(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    source_uri: str


class _Linked(BaseModel):
    source_uri: str = ""
    prompt_blocks: dict[str, int] = {}


class _Unreadable(BaseModel):
    memory_key: str = ""

    @field_serializer("memory_key")
    def _refuse(self, value: str) -> str:
        raise ValueError(f"cannot write {value}")


@pytest.mark.parametrize(
    ("args", "result"),
    [
        pytest.param({**IDENT, "memory_key": ITEM}, None, id="key"),
        pytest.param({**IDENT, "keys": [PLAIN, ITEM]}, None, id="key-list"),
        pytest.param({**IDENT, "items": [{"memory_key": ITEM, "value": "v"}]}, None, id="nested"),
        pytest.param({**IDENT, "weights": {ITEM: 1}}, None, id="object-key"),
        pytest.param({**IDENT, "source_uri": ITEM_ADDRESS}, None, id="address"),
        pytest.param(
            {**IDENT, "source_uri": decision_address("team", ITEM, "v1")}, None, id="version"
        ),
        pytest.param(
            {**IDENT, "source_uri": ITEM_ADDRESS.replace("%3A", "%3a")}, None, id="lower-escape"
        ),
        pytest.param({**IDENT, "source_uri": f"memory:team/{ITEM}"}, None, id="citation"),
        pytest.param({**IDENT, "query": f"what did {ITEM} decide"}, None, id="in-a-text"),
        pytest.param(
            {**IDENT, "memory_id": MEMORY_ID},
            _Answer(found=True, memory_key=ITEM),
            id="answer-model",
        ),
        pytest.param({**IDENT, "memory_id": MEMORY_ID}, {"memory_key": ITEM}, id="answer-object"),
        pytest.param({**IDENT}, {"removed": (PLAIN, ITEM)}, id="answer-list"),
        pytest.param({**IDENT}, {"prompt_blocks": {PLAIN: 3, ITEM: 120}}, id="answer-map-key"),
        pytest.param({**IDENT}, {"source_uri": ITEM_ADDRESS}, id="answer-address"),
        pytest.param({**IDENT}, _Linked(source_uri=ITEM_ADDRESS), id="answer-address-model"),
        pytest.param(
            {**IDENT},
            {"advisories": [f"still_undecided: {ITEM!r} holds this text"]},
            id="answer-text",
        ),
    ],
)
def test_a_call_that_names_a_per_item_key_keeps_no_argument(
    args: dict[str, Any], result: Any
) -> None:
    """Fails when a per-item key in an argument, at any depth or as an object's key, or in
    a top-level identifier field of the answer the row copies, a string, a list's or a
    numeric map's key, leaves the row its arguments, alone or within a decision's address,
    of the decision or a version, a citation or a text."""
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
        pytest.param(
            {**IDENT, "source_uri": PLAIN_ADDRESS},
            {"source_uri": PLAIN_ADDRESS},
            id="collection-address",
        ),
        pytest.param(
            {**IDENT, "source_uri": decision_address("team", f"{PLAIN}~s{'c' * 8}")},
            None,
            id="disambiguated-address",
        ),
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
    """Fails when a call whose arguments and answer's fields name only ordinary keys or
    their addresses, a decision's of the whole collection and a disambiguated one among them,
    or name a per-item key only in an answer field the row copies none of or in upper case,
    is filed with no argument."""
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


def test_an_error_naming_a_per_item_key_withholds_the_arguments() -> None:
    """Fails when the error of a call whose arguments and answer name no per-item key, but
    whose message names one, leaves the row its arguments, or an error naming an ordinary
    key withholds them."""
    assert _common.ledger_withholds_arguments(IDENT, error=RuntimeError(f"no row at {ITEM}"))
    assert not _common.ledger_withholds_arguments(IDENT, error=RuntimeError(f"no row at {PLAIN}"))


def test_an_answer_the_check_cannot_read_withholds_the_arguments(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when an answer whose dump raises lets the exception out of the check, or leaves
    the row its arguments, or when the log line names what the failed dump held."""
    with caplog.at_level("WARNING", logger=_common.__name__):
        assert _common.ledger_withholds_arguments(IDENT, _Unreadable(memory_key=ITEM))
    assert caplog.records
    assert ORIGIN_DIGEST not in caplog.text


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

    async def _link(inp: _Read) -> _Linked:
        return _Linked(source_uri=inp.source_uri)

    async def _blocks(_inp: _Read) -> _Linked:
        return _Linked(prompt_blocks={PLAIN: 3, ITEM: 120})

    ops = {
        "served": probe("test.item_key_get", _Keyed, _Answer, _get, writes=False),
        "missing": probe("test.item_key_miss", _Keyed, _Answer, _miss, writes=False),
        "by_id": probe("test.item_key_by_id", _ById, _Answer, _by_id, writes=False),
        "failed": probe("test.item_key_fails", _Keyed, _Answer, _fail, writes=False),
        "cited": probe("test.item_key_cite", _Keyed, MemoryAskOutput, _cite, writes=False),
        "linked": probe("test.item_key_link", _Read, _Linked, _link, writes=False),
        "blocks": probe("test.item_key_blocks", _Read, _Linked, _blocks, writes=False),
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


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize(
    ("outcome", "source_uri"),
    [
        pytest.param("linked", ITEM_ADDRESS, id="address"),
        pytest.param("blocks", "doc://handbook", id="answer-map-key"),
    ],
)
def test_the_row_of_a_call_naming_a_per_item_address_holds_nothing_of_it(
    env: dict[str, Any], outcome: str, source_uri: str, transport: str
) -> None:
    """Fails when the row of a call that reads a per-item decision at its address, as a
    links graph's `cut.next` does, or whose answer's numeric map is keyed by a per-item key,
    holds the list origin's digest in any field or keeps an argument or answer entry."""
    row = _row(env, outcome, transport, {**IDENT, "source_uri": source_uri})
    assert row.memory_key == ""
    assert row.args[ARGS_WITHHELD] == "true"
    assert ORIGIN_DIGEST not in repr(row)
    assert not {"source_uri", "_sha256", "out_source_uri", "out_prompt_blocks"} & row.args.keys()


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_the_row_of_a_call_naming_an_ordinary_address_keeps_it(
    env: dict[str, Any], transport: str
) -> None:
    """Fails when a call that reads a decision of the whole collection at its address loses
    the address in its arguments or its answer, or says `args_withheld`."""
    row = _row(env, "linked", transport, {**IDENT, "source_uri": PLAIN_ADDRESS})
    assert ARGS_WITHHELD not in row.args
    assert row.args["source_uri"] == row.args["out_source_uri"] == PLAIN_ADDRESS
    assert "_sha256" in row.args
