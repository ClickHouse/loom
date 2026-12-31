"""The reads that follow the memories search hits name to their links: memory.search's
evidence support count (`evidence_support._evidence_support_count`), its source passages
(`payload._source_passages`, `bodies="source"`) and memory.ask's deep pass
(`deep_evidence.fetch_raw_evidence`). Each reads `loom.memory` at the identities the hits
name under the request's label condition, and the links of those memories in
`loom.memory_belief_sources` under each name they can be stored in, a derived shadow and its
target. Both prune by the names and keys alone and judge the rows after: the link table has
no identity or label column, and the label condition is tested once a memory's versions are
grouped. So the rows and bytes a statement reads grow with a row at a hit's key that the
caller is not served, and with its links: a version of another label set in the shadow, one
that carries a removal the caller does not hold, or, once the parts merge, rows of a derived
shadow in a granule at the edge of the namespace's rows. Each read holds the request's store
figures back by the scope it reads under before its first statement is sent
(`request_work.withhold_store_parts_under`), and one that sends no statement holds nothing
back.

A defect these fail on: a read whose statement is sent while the request keeps its store
figures under a scope that reads a label set of the shadow or leaves rows of the namespace
out by their removals, or under the plain filter in an org that may hold a labelled row; one
that holds them back under the plain filter in an org that holds none; one that holds them
back or asks the org when it sends no statement; and a request whose `Server-Timing` or
ledger row tells hits whose keys hold rows the caller is not served from hits whose keys
hold none.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import deep_evidence
from server.memory.app.search import evidence_support, payload
from server.memory.domain.search_types import RecordParent
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry a removal the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))


def _wire(key: str, **fields: Any) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        **fields,
    )


def _row_hit() -> _MemorySearchHit:
    hit = _wire("home")
    hit._row_identity = ("a", "alice", "-")
    return hit


def _shadow_hit() -> _MemorySearchHit:
    hit = _row_hit()
    hit._row_namespace = SHADOW
    return hit


def _record_hit() -> _MemorySearchHit:
    hit = _wire("home", source="record")
    hit._record_parent = RecordParent("00000000-0000-0000-0000-0000000000a1", "a", "alice", "-")
    return hit


def _copy_hit() -> _MemorySearchHit:
    hit = _wire("home_copy", source="shared")
    hit._row_identity = ("_shared", "-", "-")
    return hit


# Each kind of hit whose memory the evidence support count reads.
NAMING: dict[str, Callable[[], _MemorySearchHit]] = {
    "row": _row_hit,
    "labelled row": _shadow_hit,
    "record": _record_hit,
    "shared copy": _copy_hit,
}


class _LinksCH:
    """A ClickHouse client over hits whose keys also hold `hidden` links of rows the caller
    is not served. A statement reads 4 kB a link and 4 kB more, folded into the request as
    the client folds a statement's summary; the count's statement answers one link and any
    other statement none. Each statement notes whether the request held its store figures
    back when it was sent."""

    def __init__(self, hidden: int = 0) -> None:
        self.hidden = hidden
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.held.append(request_work.store_parts_withheld())
        read = self.hidden + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return [{"n": 1}] if "count() AS n" in sql else []


Read = Callable[[_LinksCH, MemorySearchInput, list[_MemorySearchHit]], Awaitable[Any]]

# Each read that follows the memories hits name to their links.
READERS: dict[str, Read] = {
    "evidence support": lambda ch, asked, hits: evidence_support._evidence_support_count(
        asked, hits
    ),
    "source passages": lambda ch, asked, hits: payload._source_passages(hits, asked),
    "deep pass": lambda ch, asked, hits: deep_evidence.fetch_raw_evidence(
        search_input=asked,
        hits=hits,
        max_chars_per_memory=1000,
        max_chars_total=4000,
        held_out=False,
        ch=ch,
    ),
}


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


@pytest.fixture
def in_request(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Awaitable[tuple[Any, str, dict[str, str], bool]]]:
    """Run a read of hits in its own HTTP request over a client: its answer, its
    `Server-Timing`, the store figures of its ledger row (`out_ch_*`) and whether the
    request holds them back."""

    async def run(
        reader: str, ch: _LinksCH, *hits: _MemorySearchHit
    ) -> tuple[Any, str, dict[str, str], bool]:
        monkeypatch.setattr(evidence_support, "get_client", lambda: ch)
        monkeypatch.setattr(payload, "get_client", lambda: ch)
        asked = MemorySearchInput(org=ORG, namespace=NS, query="q")
        bag = request_work.RequestWork()
        with request_work.http_owner({}), request_work.bind(bag):
            answer = await READERS[reader](ch, asked, list(hits))
            timing = server_timing_header(1, narrowed=False)
        columns = request_work_columns(bag)
        ledger = {k: v for k, v in columns.items() if k.startswith("out_ch_")}
        return answer, timing, ledger, bag.store_parts_withheld

    return run


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_read_under_a_scope_that_leaves_rows_out_holds_the_figures_before_it_reads(
    reader: str, scope: LabelScope, scope_of: Callable[[LabelScope], None], in_request: Any
) -> None:
    scope_of(scope)
    ch = _LinksCH()
    *_, held = await in_request(reader, ch, _row_hit(), _record_hit())
    assert ch.held and all(ch.held) and held


@pytest.mark.parametrize("hit", sorted(NAMING))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_the_count_holds_them_for_every_kind_of_hit_that_names_a_memory(
    hit: str, scope: LabelScope, scope_of: Callable[[LabelScope], None], in_request: Any
) -> None:
    scope_of(scope)
    ch = _LinksCH()
    *_, held = await in_request("evidence support", ch, NAMING[hit]())
    assert ch.held == [True] and held


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_under_the_plain_filter_holds_them_where_labels_may_be(
    reader: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    in_request: Any,
) -> None:
    """The plain filter of the target names no shadow, but once the parts merge a granule
    at the edge of the namespace's rows can hold rows of a derived shadow sorted beside it:
    the org decides. In an org with no label set and no removal entry no shadow holds a
    row, and the answer keeps its figures."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    ch = _LinksCH()
    *_, held = await in_request(reader, ch, _row_hit(), _record_hit())
    assert ch.held and ch.held == [possible] * len(ch.held) and held is possible
    assert set(asked) == {ORG}


@pytest.mark.parametrize(
    ("reader", "page"),
    [
        (
            "evidence support",
            [
                _wire("derived_aggregate", source="computed"),
                _wire("chunk:s1:0", source="chunk"),
                _wire("observation:city", source="observation"),
            ],
        ),
        ("deep pass", [_wire("derived_aggregate", source="computed"), _shadow_hit()]),
    ],
    ids=["count of computed rows, chunks and observations", "deep pass of no readable name"],
)
async def test_a_read_that_sends_no_statement_holds_nothing_back(
    reader: str,
    page: list[_MemorySearchHit],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    in_request: Any,
) -> None:
    """A computed row, a conversation chunk and an observation name no memory whose links
    the count reads, and the deep pass opens no hit under a name the labels do not read:
    no statement is sent, the org is not asked and the figures stay."""
    scope_of(PLAIN)
    asked = org_labels(True)
    ch = _LinksCH()
    _, timing, ledger, held = await in_request(reader, ch, *page)
    assert (timing, ledger, held) == ("app;dur=1", {}, False)
    assert ch.held == [] and asked == []


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (LEAVES_REMOVED_OUT, False), (PLAIN, True)],
    ids=["reads a set", "leaves removed rows out", "plain, org may hold labels"],
)
async def test_hidden_links_at_a_hits_key_tell_nothing_by_the_figures(
    reader: str,
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    in_request: Any,
) -> None:
    """The same hits with and without three links of rows the caller is not served at
    their keys: the answer, `Server-Timing` and the ledger row's store figures are the
    same, and held back."""
    scope_of(scope)
    org_labels(possible)
    alone = await in_request(reader, _LinksCH(), _row_hit())
    beside = await in_request(reader, _LinksCH(hidden=3), _row_hit())
    assert alone == beside
    assert alone[1:] == ("app;dur=1", {}, True)


@pytest.mark.parametrize("reader", sorted(READERS))
async def test_an_org_that_holds_no_labelled_row_keeps_the_figures(
    reader: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    in_request: Any,
) -> None:
    """With no label set and no removal entry every reader of the namespace reads every
    row of the key, and the request keeps its `ch` part and its ledger figures."""
    scope_of(PLAIN)
    org_labels(False)
    _, timing, ledger, held = await in_request(reader, _LinksCH(), _row_hit())
    assert not held
    assert timing == 'app;dur=1, ch;dur=1.0;desc="1 statement, 4 kB"'
    assert ledger["out_ch_statements"] == "1" and ledger["out_ch_read_rows"] == "1"
