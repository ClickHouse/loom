"""server/core/per_item_scope.py: the one resolution of a request's per-item scope from
its op's census class, the field it sent, its client build and the automatic mark."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import pytest

from server.core import per_item_scope
from server.core.client_build import EARLIER_AUTOMATIC_READS, PER_ITEM_RELEASE, parse
from server.core.per_item_scope import (
    BULK_LIMIT,
    RECALL_LIMIT,
    CensusClass,
    Items,
    OwnKept,
    PerItemScope,
    RequestFacts,
    Rows,
    admits,
    limit_of,
    refusing,
    resolve,
    served_limit,
)
from server.core.read_envelope import Applied
from server.operations.content import CENSUS

READ, BULK, RECALL, RENDERED = (
    CensusClass.READ,
    CensusClass.BULK,
    CensusClass.RECALL,
    CensusClass.RENDERED,
)
NONE, OWN, ADMITTED = Rows.NONE, Rows.OWN, Rows.ADMITTED
# A deliberate read: an MCP tool call, which is never an earlier client's.
MCP = RequestFacts(op="knowledge.search", transport="mcp")
# A recall read and a bulk read over MCP, which a clamp binds by their class.
PACK = RequestFacts(op="context.pack", transport="mcp")
LIST = RequestFacts(op="memory.list", transport="mcp")


@pytest.fixture
def unbound() -> Iterator[None]:
    """Nothing bound, as outside a request the transport bound."""
    per_item_scope.clear()
    yield


def _cell(
    cls: CensusClass | None, sent: per_item_scope.Sent, facts: RequestFacts = MCP
) -> tuple[Items, Rows, bool]:
    scope = resolve(cls, sent, facts)
    return scope.items, scope.rows, scope.counts


@pytest.mark.parametrize(
    ("cls", "sent", "cell"),
    [
        (BULK, None, (Items.NONE, OWN, True)),
        (READ, None, (Items.ADMITTED, ADMITTED, False)),
        (RECALL, None, (Items.NONE, NONE, True)),
        (BULK, False, (Items.NONE, NONE, True)),
        (READ, False, (Items.NONE, NONE, True)),
        (RECALL, False, (Items.NONE, NONE, True)),
        (BULK, "own", (Items.NONE, OWN, True)),
        (READ, "own", (Items.NONE, OWN, True)),
        (RECALL, "own", (Items.NONE, OWN, True)),
        (BULK, True, (Items.ADMITTED, ADMITTED, True)),
        (READ, True, (Items.ADMITTED, ADMITTED, False)),
        (RECALL, True, (Items.ADMITTED, ADMITTED, True)),
        # A rendered block serves neither, whatever the request says.
        (RENDERED, None, (Items.NONE, NONE, False)),
        (RENDERED, True, (Items.NONE, NONE, False)),
        # An op that serves no content reads what a write names as a read does.
        (None, None, (Items.ADMITTED, ADMITTED, False)),
    ],
)
def test_every_cell_of_the_table(
    cls: CensusClass | None, sent: per_item_scope.Sent, cell: tuple[Items, Rows, bool]
) -> None:
    assert _cell(cls, sent) == cell


@pytest.mark.parametrize(
    ("cls", "automatic", "clamp"),
    [
        (BULK, False, {BULK_LIMIT}),
        (BULK, True, {BULK_LIMIT, RECALL_LIMIT}),
        (READ, False, set()),
        (READ, True, {RECALL_LIMIT}),
        (RECALL, False, {RECALL_LIMIT}),
    ],
)
def test_true_names_the_limits_that_bound_it_and_counts_when_any_does(
    cls: CensusClass, automatic: bool, clamp: set[str]
) -> None:
    scope = resolve(cls, True, RequestFacts(op="x", transport="http", automatic=automatic))
    assert (scope.clamp, scope.counts) == (clamp, bool(clamp))


@pytest.mark.parametrize("cls", [BULK, READ, RECALL])
def test_no_limit_bounds_a_dashboard_session(cls: CensusClass) -> None:
    facts = RequestFacts(op="x", transport="http", automatic=True, caller_kind="dashboard")
    scope = resolve(cls, True, facts)
    assert (scope.items, scope.clamp, scope.counts) == (Items.ADMITTED, frozenset(), False)


@pytest.mark.parametrize(
    ("transport", "header", "earlier"),
    [
        ("http", None, True),
        ("http", "loom-py/1.4.2", True),
        ("http", "loom-py/1.5.0", False),
        ("http", "loom-py/1.6.1", False),
        ("http", "loom-go/0.1.0", True),
        ("http", "loom-go/0.2.0", False),
        # A client the map does not name is no build.
        ("http", "my-script/9.0.0", True),
        ("mcp", None, False),
    ],
)
def test_an_earlier_clients_automatic_read_serves_its_own_rows_and_counts(
    transport: Literal["http", "mcp"], header: str | None, earlier: bool
) -> None:
    facts = RequestFacts(op="memory.search", transport=transport, build=parse(header))
    expected = (Items.ADMITTED, OWN, True) if earlier else (Items.ADMITTED, ADMITTED, False)
    assert _cell(READ, None, facts) == expected


def test_no_limit_bounds_a_persons_export() -> None:
    """Only the export of the data held about one person: an operator's export of a
    namespace takes the limits."""
    persons = RequestFacts(
        op="erasure.export", transport="http", automatic=True, persons_export=True
    )
    scope = resolve(READ, True, persons)
    assert (scope.items, scope.rows, scope.clamp, scope.counts) == (
        Items.ADMITTED,
        ADMITTED,
        frozenset(),
        False,
    )
    namespace = RequestFacts(op="erasure.export", transport="http", automatic=True)
    assert resolve(READ, True, namespace).clamp == {RECALL_LIMIT}


def test_the_earlier_client_rule_reads_only_its_ops_and_only_with_no_field() -> None:
    http = RequestFacts(op="memory.list", transport="http")
    assert _cell(READ, None, http) == (Items.ADMITTED, ADMITTED, False)
    asked = RequestFacts(op="memory.search", transport="http")
    assert _cell(READ, True, asked) == (Items.ADMITTED, ADMITTED, False)


def test_a_scope_keeps_who_asked_and_what() -> None:
    facts = RequestFacts(op="x", transport="mcp", caller_kind="people", own_actor="user:ana")
    scope = resolve(BULK, "own", facts)
    assert (scope.caller_kind, scope.own_actor, scope.requested) == ("people", "user:ana", "own")


ANA = OwnKept("ana", "human:ana")


def _own_kept(cls: CensusClass | None, sent: per_item_scope.Sent, **facts: object) -> object:
    base: dict[str, object] = {
        "op": "memory.list",
        "transport": "http",
        "automatic": True,
        "own_actor": ANA.actor,
        "own_kept": ANA,
    }
    return resolve(cls, sent, RequestFacts(**{**base, **facts})).own_kept  # type: ignore[arg-type]


def test_an_automatic_read_that_serves_its_own_per_item_rows_carries_its_kept_rows() -> None:
    ana = ANA
    assert _own_kept(READ, True) == ana
    assert _own_kept(BULK, True) == ana
    assert _own_kept(RECALL, True) == ana
    # A kept row is a per-item row the caller's writer wrote: a read that serves its own
    # such rows serves it.
    assert _own_kept(BULK, "own") == ana
    assert _own_kept(READ, "own") == ana
    assert _own_kept(RECALL, "own") == ana
    assert _own_kept(BULK, None) == ana
    # A read that serves no per-item row could serve no such row, so it does not pay for the
    # term.
    assert _own_kept(READ, False) is None
    assert _own_kept(BULK, False) is None
    assert _own_kept(RECALL, None) is None
    assert _own_kept(RENDERED, True) is None
    # Nor does a read the client did not make on its own, or one by a caller whose writes
    # keep no rows for a person (`per_item_facts.caller_own_kept`).
    assert _own_kept(READ, True, automatic=False) is None
    assert _own_kept(READ, True, transport="mcp", automatic=False) is None
    assert _own_kept(READ, True, own_kept=None) is None


def test_an_earlier_client_s_read_that_sends_no_field_carries_its_kept_rows() -> None:
    """An earlier release's store marks no read and sends no field: its reads of its own rows
    read its kept saves back as this release's automatic reads do. Fails when a read of this
    release's build, an MCP tool call, a read that sends the field, one that serves no
    per-item row, a deliberate read of another op or a dashboard session's read takes the
    term."""
    earlier = {"automatic": False, "build": parse("loom-py/1.4.2")}
    assert _own_kept(BULK, None, **earlier) == ANA
    assert _own_kept(BULK, None, op="memory.bulk_get", **earlier) == ANA
    assert _own_kept(READ, None, op="memory.get", **earlier) == ANA
    # No build, as the Java SDK sends.
    assert _own_kept(BULK, None, automatic=False) == ANA
    # A read built on the store's reads is one the caller chose to make.
    assert _own_kept(READ, None, op="procedure.list", **earlier) is None
    assert _own_kept(BULK, None, op="memory.keys", **earlier) is None
    current = parse(f"loom-py/{PER_ITEM_RELEASE['loom-py']}")
    assert _own_kept(BULK, None, automatic=False, build=current) is None
    assert _own_kept(READ, None, op="memory.get", automatic=False, transport="mcp") is None
    assert _own_kept(BULK, "own", **earlier) is None
    assert _own_kept(READ, True, **earlier) is None
    assert _own_kept(RECALL, None, **earlier) is None
    # No store reads through a dashboard session, which names no build: the previous
    # release's dashboard sends no field.
    assert _own_kept(BULK, None, automatic=False, caller_kind="dashboard") is None
    assert _own_kept(READ, None, op="memory.get", automatic=False, caller_kind="dashboard") is None


def test_nothing_bound_serves_nothing_and_counts_nothing(unbound: None) -> None:
    assert per_item_scope.current() == per_item_scope.UNBOUND
    assert (per_item_scope.UNBOUND.items, per_item_scope.UNBOUND.rows) == (Items.NONE, NONE)
    assert per_item_scope.UNBOUND.own_kept is None
    per_item_scope.note_left_out([("acl-1", "doc://a")])
    assert per_item_scope.applied_entry() is None


def test_a_counting_scope_answers_one_entry_with_each_item_left_out_once(unbound: None) -> None:
    per_item_scope.bind(resolve(RECALL, None, MCP))
    # No read of the request counted yet: the answer is told nothing.
    assert per_item_scope.applied_entry() is None
    per_item_scope.note_left_out()
    assert per_item_scope.applied_entry() == Applied(
        field="include_per_item",
        requested=None,
        served={"items": "none", "rows": "none"},
        reason="left_out",
        left_out=0,
    )
    per_item_scope.note_left_out([("acl-1", "doc://a"), ("acl-1", "doc://b")])
    per_item_scope.note_left_out([("acl-1", "doc://a")])  # another leg finds it again
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 2


def test_the_entry_names_the_callers_own_sections_it_served(unbound: None) -> None:
    """Each once, sorted, and only once a read counted; nothing outside a request."""
    per_item_scope.note_own_sections(["persona"])
    assert per_item_scope.own_sections() == []
    per_item_scope.bind(resolve(RECALL, "own", MCP))
    per_item_scope.note_own_sections(["style", "persona"])
    per_item_scope.note_own_sections(["style"])
    assert per_item_scope.own_sections() == ["persona", "style"]
    assert per_item_scope.applied_entry() is None
    per_item_scope.note_left_out()
    entry = per_item_scope.applied_entry()
    assert entry is not None
    assert entry.served == {"items": "none", "rows": "own", "own_sections": ["persona", "style"]}


@pytest.mark.parametrize(
    ("scope", "serves", "checks_rows"),
    [
        (resolve(RECALL, "own", PACK), True, True),
        (resolve(RECALL, False, PACK), True, True),
        (resolve(BULK, True, LIST), True, False),
        (resolve(BULK, True, LIST), False, True),
    ],
    ids=["own", "false", "true, clamped", "true, a count"],
)
def test_a_read_that_checks_its_rows_items_checks_rows_alone_where_none_is_served(
    scope: PerItemScope, serves: bool, checks_rows: bool, unbound: None
) -> None:
    """Every item its check admits and every row it admits, so a label scope render reads
    them whatever rows the request serves (`rows_served`), under no collection limit and
    counting nothing; a request that serves documents still reads as one that serves them,
    and marks, unless the read serves none of the rows it checks (a count), which carries
    nothing it notes to the request's answer."""
    sets = frozenset({("team~derived", 7)})
    per_item_scope.bind(scope)
    with per_item_scope.checking_rows(sets, serves=serves):
        held = per_item_scope.current()
        assert per_item_scope.rows_served() is Rows.ADMITTED
        per_item_scope.note_uncounted()
    assert per_item_scope.uncounted() is serves
    assert (held.items, held.rows, held.clamp, held.counts) == (
        Items.ADMITTED,
        Rows.ADMITTED,
        frozenset(),
        False,
    )
    assert (held.checks_rows, held.checked_sets) == (checks_rows, sets)
    assert per_item_scope.current() == scope


def test_a_listings_rows_count_beside_the_items_left_out(unbound: None) -> None:
    """Fails when the rows a listing's total leaves out are not counted beside the items
    the request's other reads left out, or are dropped with the block that counted them."""
    per_item_scope.bind(resolve(BULK, "own", LIST))
    per_item_scope.note_left_out([("acl-1", "doc://a")])
    with per_item_scope.bound(resolve(BULK, "own", LIST)):
        per_item_scope.note_left_out(rows=2)
    entry = per_item_scope.applied_entry()
    assert entry is not None and (entry.served, entry.left_out) == (
        {"items": "none", "rows": "own"},
        3,
    )


def test_a_failed_count_names_no_number(unbound: None) -> None:
    """A partial count would read as exact; the next request counts afresh."""
    per_item_scope.bind(resolve(RECALL, None, MCP))
    per_item_scope.note_left_out([("acl-1", "doc://a")])
    per_item_scope.note_uncounted()
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None
    per_item_scope.bind(resolve(RECALL, None, MCP))
    per_item_scope.note_left_out()
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 0


async def test_a_counting_read_that_does_not_finish_names_no_number(unbound: None) -> None:
    """What a failed or cancelled read counted by then is partial; one that finishes
    answers its count."""
    per_item_scope.bind(resolve(RECALL, None, MCP))
    with per_item_scope.counting():
        per_item_scope.note_left_out([("acl-1", "doc://a")])
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 1

    async def read(fails: bool) -> None:
        with per_item_scope.counting():
            per_item_scope.note_left_out([("acl-1", "doc://b")])
            if fails:
                raise RuntimeError("a leg failed")
            await asyncio.sleep(3600)

    for fails in (True, False):
        per_item_scope.bind(resolve(RECALL, None, MCP))
        task = asyncio.create_task(read(fails))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(RuntimeError if fails else asyncio.CancelledError):
            await task
        entry = per_item_scope.applied_entry()
        assert entry is not None and entry.left_out is None, fails


def test_the_entry_names_the_items_and_the_rows_served_apart(unbound: None) -> None:
    """An earlier client's search serves admitted items and only its own rows."""
    facts = RequestFacts(op="knowledge.search", transport="http")
    per_item_scope.bind(resolve(READ, None, facts))
    per_item_scope.note_left_out()
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.served == {"items": "admitted", "rows": "own"}


def test_a_scope_that_does_not_count_answers_no_entry(unbound: None) -> None:
    per_item_scope.bind(resolve(READ, None, MCP))
    per_item_scope.note_left_out([("acl-1", "doc://a")])
    assert per_item_scope.applied_entry() is None


def test_a_block_binding_ends_with_the_block(unbound: None) -> None:
    scope = PerItemScope(Items.ADMITTED, ADMITTED)
    with per_item_scope.bound(scope):
        assert per_item_scope.current() is scope
    assert per_item_scope.current() == per_item_scope.UNBOUND


def test_what_a_block_counts_is_the_requests(unbound: None) -> None:
    """Fails when a read the request makes under a scope of its own (a profile's sections,
    a snapshot) drops what it counted, the limit it named or a count that failed with its
    block: the answer would read as exact, or as left alone by a limit."""
    clamped = resolve(BULK, True, LIST)
    per_item_scope.bind(clamped)
    with per_item_scope.bound(clamped):
        per_item_scope.note_left_out([("acl-1", "doc://a")])
        per_item_scope.note_clamped(BULK_LIMIT)
    assert per_item_scope.applied_entry() == Applied(
        field="include_per_item",
        requested=True,
        served={"items": "admitted", "rows": "admitted"},
        setting=BULK_LIMIT,
        reason="clamped",
        left_out=1,
    )
    # A block whose scope counts nothing still fails the request's count.
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, ADMITTED)):
        per_item_scope.note_uncounted()
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None


async def test_a_block_reads_the_collection_limits_of_its_request(unbound: None) -> None:
    """Fails when a block bound inside a request reads a collection's limits again: a limit
    changed between the two reads would clamp one answer by both values."""
    loop = asyncio.get_running_loop()
    per_item_scope.bind(resolve(RECALL, True, PACK))
    per_item_scope.limits_read()[("acme", "c")] = read = loop.create_future()
    with per_item_scope.bound(resolve(RECALL, True, PACK)):
        assert per_item_scope.limits_read()[("acme", "c")] is read
        per_item_scope.limits_read()[("acme", "d")] = loop.create_future()
    assert set(per_item_scope.limits_read()) == {("acme", "c"), ("acme", "d")}


async def test_a_block_apart_keeps_the_limits_it_reads_to_itself(unbound: None) -> None:
    """Fails when a read of a collection's limits made in a block whose reads rows the
    caller may not read decide (`limits_apart`, `bound` with `limits_apart`) reaches the
    request: a later plan would skip a statement for it, or fail on a read that failed
    there. The block still starts from the request's reads."""
    loop = asyncio.get_running_loop()
    per_item_scope.bind(resolve(RECALL, True, PACK))
    per_item_scope.limits_read()[("acme", "c")] = read = loop.create_future()
    for block in (
        per_item_scope.limits_apart(),
        per_item_scope.bound(resolve(RECALL, True, PACK), carries=False, limits_apart=True),
    ):
        with block:
            assert per_item_scope.limits_read()[("acme", "c")] is read
            per_item_scope.limits_read()[("acme", "d")] = loop.create_future()
        assert set(per_item_scope.limits_read()) == {("acme", "c")}


def test_a_set_of_rows_left_out_counts_once_and_marks_each_read_that_counts_rows(
    unbound: None,
) -> None:
    """Fails when a scope taken again by a read that counts rows (`counting_rows`) after a
    read that does not leaves the request uncounted, or when its documents count twice."""
    per_item_scope.bind(resolve(BULK, True, LIST))
    documents = frozenset({("acl-1", "doc://a"), ("acl-1", "doc://b")})
    per_item_scope.note_rows_left_out(documents)
    assert per_item_scope.applied_entry() is None
    with per_item_scope.counting_rows():
        per_item_scope.note_rows_left_out(documents)
    entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out == 2


@pytest.mark.parametrize(
    ("stored", "served"),
    [("", ""), ("any", "any"), ("people", "people"), ("off", "off"), ("everyone", "off")],
)
def test_a_stored_limit_this_build_does_not_know_serves_as_off(stored: str, served: str) -> None:
    assert served_limit(stored) == served
    assert limit_of(stored, "any") == (served or "any")


@pytest.mark.parametrize(
    ("limit", "admitted"),
    [
        ("any", {"dashboard", "people", "other"}),
        ("people", {"dashboard", "people"}),
        ("off", {"dashboard"}),
        ("everyone", {"dashboard"}),
    ],
)
def test_each_limit_admits_its_callers(limit: str, admitted: set[str]) -> None:
    kinds: tuple[per_item_scope.CallerKind, ...] = ("dashboard", "people", "other")
    assert {kind for kind in kinds if admits(limit, kind)} == admitted


def test_the_recall_limit_refuses_before_the_bulk_one_and_only_within_the_clamp() -> None:
    automatic_bulk = resolve(
        BULK, True, RequestFacts(op="memory.list", transport="http", automatic=True)
    )
    assert automatic_bulk.clamp == {RECALL_LIMIT, BULK_LIMIT}
    both_off = {RECALL_LIMIT: "off", BULK_LIMIT: "off"}
    assert refusing(automatic_bulk, both_off) == RECALL_LIMIT
    assert refusing(automatic_bulk, {RECALL_LIMIT: "any", BULK_LIMIT: "off"}) == BULK_LIMIT
    assert refusing(automatic_bulk, {RECALL_LIMIT: "any", BULK_LIMIT: "any"}) is None
    deliberate_bulk = resolve(BULK, True, LIST)
    assert refusing(deliberate_bulk, {RECALL_LIMIT: "off", BULK_LIMIT: "any"}) is None
    person = resolve(
        RECALL, True, RequestFacts(op="context.pack", transport="http", caller_kind="people")
    )
    assert refusing(person, {RECALL_LIMIT: "people", BULK_LIMIT: "off"}) is None
    assert refusing(person, {RECALL_LIMIT: "off", BULK_LIMIT: "off"}) == RECALL_LIMIT


def test_a_clamp_names_the_limit_of_its_scope_that_left_content_out(unbound: None) -> None:
    per_item_scope.bind(resolve(RECALL, True, PACK))
    with per_item_scope.counting():
        per_item_scope.note_clamped(BULK_LIMIT)  # outside this scope's clamp: not named
    entry = per_item_scope.applied_entry()
    assert entry is not None and (entry.reason, entry.setting) == ("left_out", None)
    per_item_scope.note_clamped(RECALL_LIMIT)
    assert per_item_scope.applied_entry() == Applied(
        field="include_per_item",
        requested=True,
        served={"items": "admitted", "rows": "admitted"},
        setting=RECALL_LIMIT,
        reason="clamped",
        left_out=0,
    )


def test_the_dashboard_asks_for_per_item_content_where_a_read_would_serve_less() -> None:
    """The bulk and recall reads and the earlier clients' automatic ones, all but the
    snapshot, whose download keeps none."""
    source = (Path(__file__).parents[2] / "frontend" / "src" / "api.ts").read_text()
    block = re.search(r"PER_ITEM_READS: ReadonlySet<string> = new Set\(\[(.*?)\]\)", source, re.S)
    assert block is not None
    sent = set(re.findall(r'"([a-z_.]+)"', block.group(1)))
    narrower = {op for op, cls in CENSUS.items() if cls in (BULK, RECALL)}
    assert sent == (narrower | EARLIER_AUTOMATIC_READS) - {"namespace.snapshot"}


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        # A connection that names nothing reads the caller's own rows, as `own` does.
        (None, (Items.NONE, OWN, frozenset(), True)),
        ("own", (Items.NONE, OWN, frozenset(), True)),
        (False, (Items.NONE, NONE, frozenset(), True)),
        # The server reads the profile on its own: `true` takes the recall limit.
        (True, (Items.ADMITTED, ADMITTED, frozenset({RECALL_LIMIT}), True)),
    ],
)
def test_the_primers_profile_reads_as_its_connection_asks(
    sent: per_item_scope.Sent, expected: tuple[Items, Rows, frozenset[str], bool]
) -> None:
    scope = per_item_scope.primer_scope(sent, RequestFacts(op="profile.render", transport="mcp"))
    assert (scope.items, scope.rows, scope.clamp, scope.counts) == expected


def test_no_limit_bounds_the_primer_of_a_dashboard_session() -> None:
    facts = RequestFacts(op="profile.render", transport="mcp", caller_kind="dashboard")
    scope = per_item_scope.primer_scope(True, facts)
    assert (scope.rows, scope.clamp, scope.counts) == (ADMITTED, frozenset(), False)


@pytest.mark.parametrize(
    ("raw", "sent"),
    [
        ("own", "own"),
        (" OWN ", "own"),
        ("true", True),
        ("Yes", True),
        ("on", True),
        ("1", True),
        ("false", False),
        ("NO", False),
        ("off", False),
        ("0", False),
        # Nothing, and a value that is none of them, read as a URL that names none.
        (None, None),
        ("", None),
        ("mine", None),
        ("2", None),
    ],
)
def test_a_connections_value_reads_as_the_fields(
    raw: str | None, sent: per_item_scope.Sent
) -> None:
    assert per_item_scope.connection_value(raw) == sent
