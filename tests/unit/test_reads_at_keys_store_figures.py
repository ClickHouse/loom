"""The reads of memory beside the point reads of `test_keyed_read_store_figures.py`: reads
at keys, ids or a block's identity, and scans of a namespace, that prune by the names alone
and judge the rows after, over memory (`reads.kind_heads`, `rows_at_keys`, `heads_at_keys`,
`actors_by_key` and the others below), its history (`history.list_history`,
`versions_by_hashes`, `key_versions`), the links of a key's memories
(`evidence_support.key_support_count`) and at a past time (`past_time.scope_filled`,
`heads_filled`, `ladder`, `holders_at`, `key_of_id`, `_authority_heads`), the upstream
rule's ladder and change reads (`upstream_reads._ladder`, `pg_head_versions`,
`changed_upstreams`), decision rows, records and run records (`records._in_scope`,
`active_decision_records`, `decision_record_versions`, `_run_records`), working memory
(`working_memory._block_rows`, `_render_rows`, `_pg_write`), a knowledge write's pair
(`source_claims.document_pair`), and the curator's reads of memory (`curator.rows_by_key`,
`rows_by_identity`, `unpinned_ids`, `shown_chars`, `cited_evidence`, the capped
`failed_keys`, `served_days`, `receipt_reads.broad_readers` and `row_readers`, the scans
`rows_tagged`, `pinned_rows` and `citing_rows`, the proposal counts `proposal_queue` and
`proposals_filed`, the opinions' `chosen_rows`, `opinion_rows` and `opinion_texts`, and
the pass's `publication_keys`) and of the served-read log and the usage labels by id
(`curator.served_days_of`, `used_since`), each before an empty list too, and the
stewardship derivation (`stewardship.attention`). The rows and bytes such a read takes
grow with a row under the names it reads (at its keys, for a keyed read) that its caller
is not served, so a request whose label scope reads a label column holds its store
figures back (`request_work.withhold_store_parts_under`). Under the plain filter the
request holds them back in an org that may hold a labelled row
(`request_work.withhold_store_parts_in`): a table sorts by namespace name, so once the parts
merge, a granule at the edge of a namespace's rows can hold rows of a derived shadow sorted
beside it, which a read at any key there reads too. A read or a write that takes the rows
whatever its caller reads, both names among them, holds them back in such an org as well.

A defect these fail on: any of these reads whose request keeps its `ch` or `pg` figures
under a scope that reads a label set of the shadow or leaves rows of the namespace out by
their removals, or, under the plain filter and for a read or write whatever its caller
reads, in an org that may hold a labelled row; one that holds them back under the plain
filter in an org that holds none; a `working_memory.get` whose `Server-Timing` tells a
hidden block from no block; a `memory.history` whose `Server-Timing` tells a key whose
every version is hidden from a key never written; a `decision.pr_block` whose
`Server-Timing` tells runs whose every decision is hidden from runs that recorded none; a
`curator.status` `pin` section whose `Server-Timing` tells a hidden row at what it reads
from none; a `proposals` section whose `Server-Timing` tells a hidden proposal from none;
a `stewardship` section whose `Server-Timing` tells an item whose target is hidden from no
item, or a hidden row at a served item's key from none; and a `curator.opinions_request`
plan whose `Server-Timing` tells an id of a hidden proposal from an id of none.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.api.models_namespace_guide import NamespaceGuideGetOutput
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import decision_mark_reads, source_claims
from server.memory import store as memory_repo
from server.memory.api.models_curator import (
    CuratorOpinions,
    CuratorOpinionsRequestInput,
    CuratorStatusInput,
)
from server.memory.api.models_working_memory import WorkingMemoryGetInput
from server.memory.app import (
    copy_rules,
    curator_requests,
    curator_status,
    decision,
    move,
    pr_block,
    receipt_reads,
    stewardship,
    working_memory,
)
from server.memory.app.search import evidence_support
from server.memory.domain import curator as codes
from server.memory.domain.copy_rules import CopyRuleConditions
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.record_identity import KEY_HEX
from server.memory.store import copy_rules as copy_rule_store
from server.memory.store import curator as curator_store
from server.memory.store import (
    history,
    operator_edges,
    past_time,
    pg_memory,
    pg_records,
    pg_working_memory,
    reads,
    records,
    upstream_reads,
)
from server.memory.store import receipt_reads as receipt_store
from server.memory.store import stewardship as stewardship_store
from server.memory.store.reads import WriterKey
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MID = "00000000-0000-0000-0000-000000000001"
KEY = ("a", "-", "-", "k")
DECISION_KEY = f"{SCHEMA_NAME}:" + "0" * KEY_HEX
IDENTITY = memory_repo.Identity(org=ORG, namespace=NS, agent="a")
HEAD_KEYS = [(ORG, NS, *KEY), (ORG, SHADOW, *KEY)]
# A pinned fact's stored revision, as the curator's reads of pins and citing rows name it.
REVISION = {
    "id": MID,
    "version": 1,
    "namespace": NS,
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k",
}
BLOCK = SimpleNamespace(
    org=ORG,
    namespace=NS,
    agent="a",
    user_id="-",
    session_id="-",
    run_id="-",
    block_key="b",
    block_keys=["b"],
    limit=20,
)

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry a removal the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))

Read = Callable[[RecordingCH], Awaitable[Any]]


async def _holds(ch: RecordingCH) -> Any:
    label = await label_scope.scope(ORG, [NS])
    return await reads.fetch_holds(ORG, label, [(SHADOW, *KEY)], ch=ch)


async def _rows_at_keys(ch: RecordingCH) -> Any:
    label = await label_scope.scope(ORG, [NS])
    return await reads.rows_at_keys(ORG, NS, ["k"], label=label, ch=ch)


async def _departed_states(ch: RecordingCH) -> Any:
    """A knowledge read's decision parts: the state of a Rests on key that left."""
    page = await decision_mark_reads.page_decisions(ORG, [], departed=[(NS, DECISION_KEY)])
    assert page.read
    return page


# Each read at keys under the request's label scope of NS, whose condition is tested after
# the rows at the keys are read, and the curator's scans of NS, which test it after reading
# the rows under its names.
SERVED: dict[str, Read] = {
    "kind_heads": lambda ch: reads.kind_heads(ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch),
    "heads_at_keys": lambda ch: reads.heads_at_keys(ORG, [NS], ["k"], ch=ch),
    "actors_by_key": lambda ch: reads.actors_by_key(
        ORG, [(NS, "k"), (SHADOW, "k")], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "served_heads_holding": lambda ch: reads.served_heads_holding(ORG, NS, [("k", "x")], ch=ch),
    "key_holds_established_fact": lambda ch: reads.key_holds_established_fact(ORG, NS, "k", ch=ch),
    "evidence_marks": lambda ch: reads.evidence_marks(ORG, NS, ["k"], ch=ch),
    "high_memory_ids": lambda ch: reads.high_memory_ids(ORG, NS, "k", [MID], ch=ch),
    "whole_rows": lambda ch: reads.whole_rows(ORG, NS, [{"memory_id": MID, "version": 1}], ch=ch),
    "guidance_heads": lambda ch: reads.guidance_heads(HEAD_KEYS),
    "row_dates": lambda ch: reads.row_dates(HEAD_KEYS),
    "fetch_holds": _holds,
    "rows_at_keys": _rows_at_keys,
    "history list_history": lambda ch: history.list_history(
        IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch
    ),
    "history versions_by_hashes": lambda ch: history.versions_by_hashes(
        IDENTITY, "k", ["sha"], ch=ch
    ),
    "history key_versions": lambda ch: history.key_versions(ORG, NS, "k", limit=5, ch=ch),
    "pending_heads_by_keys": lambda ch: reads.pending_heads_by_keys(ORG, NS, ["k"], cap=5, ch=ch),
    "upstream ladder_versions": lambda ch: upstream_reads.ladder_versions(
        ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "upstream ladder_versions_by_name": lambda ch: upstream_reads.ladder_versions_by_name(
        ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "upstream version_states": lambda ch: upstream_reads.version_states(
        ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "upstream keys_of_ids": lambda ch: upstream_reads.keys_of_ids(
        ORG, NS, [MID], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "upstream changed_upstreams": lambda ch: upstream_reads.changed_upstreams(
        ORG, NS, {"k": datetime(2026, 1, 1, tzinfo=UTC)}, scope=WHOLE_NAMESPACE, limit=5, ch=ch
    ),
    "records key_row_facts": lambda ch: records.key_row_facts(
        ORG, NS, [DECISION_KEY], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "records decision_rows_in_scope": lambda ch: records.decision_rows_in_scope(
        ORG, NS, [DECISION_KEY], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "records active_decision_records": lambda ch: records.active_decision_records(
        ORG, NS, [DECISION_KEY], ch=ch
    ),
    "records active_decision_records writer_labels": lambda ch: records.active_decision_records(
        ORG, NS, [DECISION_KEY], writer_labels=True, ch=ch
    ),
    "records decision_record_versions": lambda ch: records.decision_record_versions(
        ORG, NS, [(DECISION_KEY, MID)], ch=ch
    ),
    "records run_decision_keys": lambda ch: records.run_decision_keys(
        ORG, NS, ["run"], per_run=5, ch=ch
    ),
    "decision.pr_block rows at keys": lambda ch: pr_block._at_keys(
        ORG, NS, [DECISION_KEY], WHOLE_NAMESPACE
    ),
    "decision.pr_block runs with no block sent": lambda ch: pr_block._read_ns(
        ORG, NS, ["run"], [], WHOLE_NAMESPACE
    ),
    "decision parts' departed states": _departed_states,
    "past versions_at": lambda ch: past_time.versions_at(
        ORG, NS, [KEY], 10, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past versions_naming": lambda ch: past_time.versions_naming(
        ORG, NS, [(KEY, 1)], whole=[(KEY, 1)], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past version_rows": lambda ch: past_time.version_rows(
        ORG, NS, [(KEY, 1)], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past ladder": lambda ch: past_time.ladder(ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch),
    "past rows_today": lambda ch: past_time.rows_today(
        ORG, NS, [KEY], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past bounds_and_heads": lambda ch: past_time.bounds_and_heads(
        ORG, NS, [KEY], 10, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past holders_at": lambda ch: past_time.holders_at(
        ORG, NS, ["k"], 10, user_id=None, scope=WHOLE_NAMESPACE, ch=ch
    ),
    "past key_of_id": lambda ch: past_time.key_of_id(ORG, NS, MID, scope=WHOLE_NAMESPACE, ch=ch),
    "working memory render": lambda ch: working_memory._render_rows(BLOCK),
    "backlinks key_support_count": lambda ch: evidence_support.key_support_count(
        ORG, NS, "k", ch=ch
    ),
    "curator rows_by_key": lambda ch: curator_store.rows_by_key(
        ORG, NS, ["k"], statuses=["active"], limit=5, ch=ch
    ),
    "curator rows_by_identity": lambda ch: curator_store.rows_by_identity(
        ORG, NS, [KEY], statuses=["active"], ch=ch
    ),
    "curator unpinned_ids": lambda ch: curator_store.unpinned_ids(
        ORG, NS, [MID], statuses=["active"], ch=ch
    ),
    "curator shown_chars": lambda ch: curator_store.shown_chars(ORG, NS, [REVISION], ch=ch),
    "curator cited_evidence": lambda ch: curator_store.cited_evidence(ORG, NS, [REVISION], ch=ch),
    "curator failed_keys": lambda ch: curator_store.failed_keys(
        ORG, NS, statuses=["active"], limit=5, ch=ch
    ),
    "curator served_days": lambda ch: curator_store.served_days(
        ORG, NS, window_days=7, min_days=3, statuses=["active"], limit=5, ch=ch
    ),
    "curator broad_readers": lambda ch: receipt_reads.broad_readers(
        ORG, NS, window_days=7, min_readers=3, min_days=3, limit=5, statuses=["active"]
    ),
    "curator row_readers": lambda ch: receipt_reads.row_readers(
        ORG, NS, ["k"], window_days=7, min_readers=3, min_days=3, limit=5, statuses=["active"]
    ),
    "curator rows_tagged": lambda ch: curator_store.rows_tagged(
        ORG, NS, "source-changed", statuses=["active"], limit=5, ch=ch
    ),
    "curator pinned_rows": lambda ch: curator_store.pinned_rows(
        ORG, NS, statuses=["active"], limit=5, ch=ch
    ),
    "curator citing_rows": lambda ch: curator_store.citing_rows(
        ORG, NS, statuses=["active"], limit=5, ch=ch
    ),
    "curator proposal_queue": lambda ch: curator_store.proposal_queue(ORG, NS, ch=ch),
    "curator proposals_filed": lambda ch: curator_store.proposals_filed(ORG, NS, ch=ch),
    "curator chosen_rows": lambda ch: curator_store.chosen_rows(ORG, NS, [MID], ch=ch),
    "curator opinion_rows": lambda ch: curator_store.opinion_rows(ORG, NS, limit=5, ch=ch),
    "curator opinion_rows by id": lambda ch: curator_store.opinion_rows(
        ORG, NS, limit=1, ids=[MID], ch=ch
    ),
    "curator opinion_texts": lambda ch: curator_store.opinion_texts(
        ORG, NS, [{"id": MID, "version": 1}], chars=10, ch=ch
    ),
    "curator publication_keys": lambda ch: curator_store.publication_keys(
        ORG, NS, prefix="", tags=[], limit=5, offset=0, ch=ch
    ),
}

# Each read under the request's label scope that only the Postgres authority sends.
PG_SERVED: dict[str, Read] = {
    "upstream pg_head_versions": lambda ch: upstream_reads.pg_head_versions(
        ORG, NS, ["k"], scope=WHOLE_NAMESPACE
    ),
    "past bounds_and_heads' Postgres heads": lambda ch: past_time._authority_heads(
        ORG, NS, [KEY], WHOLE_NAMESPACE
    ),
}

# Each read at keys that takes the rows whatever its caller reads, of one name or both.
WHATEVER: dict[str, Read] = {
    "served_key_rows": lambda ch: reads.served_key_rows(
        ORG, NS, "k", besides=("a", "-", "-"), scope=WHOLE_NAMESPACE, ch=ch
    ),
    "pending_heads_by_keys, every_row": lambda ch: reads.pending_heads_by_keys(
        ORG, NS, ["k"], cap=5, every_row=True, ch=ch
    ),
    "fact_ids_by_keys": lambda ch: reads.fact_ids_by_keys(ORG, NS, ["k"], ch=ch),
    "key_heads_across_sessions": lambda ch: reads.key_heads_across_sessions(
        ORG, NS, "a", "-", ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "rows_at_keys, a write's plain filter": lambda ch: reads.rows_at_keys(
        ORG, NS, ["k"], label=label_scope.every_row(NS), ch=ch
    ),
    "rows_at_keys, both names": lambda ch: reads.rows_at_keys(
        ORG, NS, ["k"], label=label_scope.every_row(NS, SHADOW), ch=ch
    ),
    "upstream ladder_versions, both names": lambda ch: upstream_reads.ladder_versions(
        ORG, NS, ["k"], scope=WHOLE_NAMESPACE, label=label_scope.every_row(NS, SHADOW), ch=ch
    ),
    "hidden_keys": lambda ch: reads.hidden_keys(ORG, NS, ["k"], ch=ch),
    "keys_held_in_scope": lambda ch: reads.keys_held_in_scope(
        ORG, NS, ["k"], scope=WHOLE_NAMESPACE, ch=ch
    ),
    "withheld_writer_keys": lambda ch: reads.withheld_writer_keys(
        ORG, NS, [WriterKey("a", "-", "k")], ch=ch
    ),
    "judged_heads": lambda ch: reads.judged_heads(HEAD_KEYS),
    "procedure_fields": lambda ch: reads.procedure_fields({HEAD_KEYS[1]: 1}),
    "working memory block": lambda ch: working_memory._block_rows(BLOCK),
    "knowledge document_pair": lambda ch: source_claims.document_pair(ORG, NS, "doc://a"),
    "curator served_days_of": lambda ch: curator_store.served_days_of(
        ORG, [(NS, MID)], window_days=7, ch=ch
    ),
    "curator used_since": lambda ch: curator_store.used_since(ORG, [(NS, MID)], days=30, ch=ch),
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
def clickhouse(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The ClickHouse authority, every client a recording one that answers no row."""

    def client() -> RecordingCH:
        return RecordingCH(strict=False)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(reads, "_default_client", client)
    monkeypatch.setattr(past_time, "_default_client", client)
    monkeypatch.setattr(working_memory, "get_client", client)
    monkeypatch.setattr("server.knowledge.store.documents._default_client", client)
    monkeypatch.setattr(history, "_default_client", client)
    monkeypatch.setattr(records, "_default_client", client)
    monkeypatch.setattr(upstream_reads, "_default_client", client)
    monkeypatch.setattr(decision, "get_client", client)
    monkeypatch.setattr(receipt_store, "_default_client", client)
    yield


async def _withheld(read: Read) -> bool:
    """Whether the request bag holds its store figures back once `read` ran in it."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        await read(RecordingCH(strict=False))
    return work.store_parts_withheld


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(SERVED))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_read_at_keys_under_a_scope_that_leaves_rows_out_holds_its_figures_back(
    name: str, scope: LabelScope, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(scope)
    assert await _withheld(SERVED[name])


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(SERVED))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_at_keys_under_the_plain_filter_holds_them_where_labels_may_be(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The plain filter of the target names no shadow, but once the parts merge a granule
    at the edge of the namespace's rows can hold rows of a derived shadow sorted beside it:
    the org decides. In an org with no label set and no removal entry no shadow holds a
    row."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    assert await _withheld(SERVED[name]) is possible
    assert set(asked) == {ORG}


class _Stop(Exception):
    """Raised by the keyed read a write reaches, once the write has decided its figures."""


async def _stop(*_: Any, **__: Any) -> Any:
    raise _Stop


async def _nothing(*_: Any, **__: Any) -> list[Any]:
    return []


def _copy_rule(monkeypatch: pytest.MonkeyPatch) -> Read:
    """A copy rule's preview, up to its read of every row at the destination's keys. No
    caller is bound, so `caller_view` is False, what `copy_ops.judged_as_served` answers for
    a call with no caller. It only judges outcomes after every read, so it changes nothing the
    test asserts."""

    async def kept(org: str, source: str, conditions: Any, rows: list[Any], **_: Any) -> Any:
        return rows

    monkeypatch.setattr(copy_rule_store, "candidates", _nothing)
    monkeypatch.setattr(memory_repo, "current_heads", _nothing)
    monkeypatch.setattr(copy_rules, "_served", kept)
    monkeypatch.setattr(memory_repo, "rows_at_keys", _stop)
    conditions = CopyRuleConditions(memory_type="note")
    return lambda ch: copy_rules._evaluate(
        ORG,
        NS,
        "rule",
        "source",
        conditions,
        dry_run=True,
        scope=WHOLE_NAMESPACE,
        owner_label=None,
        caller_view=False,
        now=datetime.now(UTC),
        ch=ch,
    )


def _chain(monkeypatch: pytest.MonkeyPatch) -> Read:
    """A move's chain check, whose ladder of every version at the source's key, under both
    names, is the reader's own: the shadow's name decides by the org."""
    monkeypatch.setattr(operator_edges, "edges_into", _nothing)
    source = SimpleNamespace(org=ORG, namespace=NS, memory_key="k", memory_id=MID, source_trace="")
    return lambda ch: move._keeps_chain(move._OwnRows(source, ch))


# Each write that reads every row at a key, whatever its caller reads, through a reader
# that takes the label it is given, and how it ends: the copy rule holds the figures back
# itself, so a stub stands in for its read and stops it there (`_Stop`); the move's ladder
# holds them by its own label, so it runs through the real reader.
WRITES: dict[str, tuple[Callable[[pytest.MonkeyPatch], Read], bool]] = {
    "copy rule": (_copy_rule, True),
    "move chain check": (_chain, False),
}


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(WRITES))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_write_that_reads_every_row_at_a_key_holds_its_figures_back_where_labels_may_be(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every row at the key decides, one the caller is not served too: the write's read
    holds the figures back where the org may hold such a row, the copy rule's before an
    empty list of keys too."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    make, stubbed = WRITES[name]
    read = make(monkeypatch)
    work = request_work.RequestWork()
    stops: AbstractContextManager[Any] = pytest.raises(_Stop) if stubbed else nullcontext()
    with request_work.bind(work), stops:
        await read(RecordingCH(strict=False))
    assert work.store_parts_withheld is possible
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(WHATEVER))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_whatever_the_caller_reads_holds_its_figures_back_where_labels_may_be(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Under the plain scope too, which reads no shadow: the org decides. In an org that
    holds no label set and no removal entry, no row is hidden from any reader."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    assert await _withheld(WHATEVER[name]) is possible
    assert set(asked) == {ORG}


# Each of the curator's reads at keys, ids or revisions, asked for none. What a section
# asks for can follow rows its caller is not served: the keys failed runs and the read
# record name, the ids the served-read log holds. So each read holds the figures back
# before it looks at what it was asked for, and a section that asks for nothing because
# every fact the log names is hidden reads the same as one with nothing to ask.
ASKED_FOR_NONE: dict[str, Read] = {
    "rows_by_key": lambda ch: curator_store.rows_by_key(
        ORG, NS, [], statuses=["active"], limit=5, ch=ch
    ),
    "rows_by_identity": lambda ch: curator_store.rows_by_identity(
        ORG, NS, [], statuses=["active"], ch=ch
    ),
    "unpinned_ids": lambda ch: curator_store.unpinned_ids(ORG, NS, [], statuses=["active"], ch=ch),
    "shown_chars": lambda ch: curator_store.shown_chars(ORG, NS, [], ch=ch),
    "cited_evidence": lambda ch: curator_store.cited_evidence(ORG, NS, [], ch=ch),
    "served_days_of": lambda ch: curator_store.served_days_of(ORG, [], window_days=7, ch=ch),
    "used_since": lambda ch: curator_store.used_since(ORG, [], days=30, ch=ch),
    "chosen_rows": lambda ch: curator_store.chosen_rows(ORG, NS, [], ch=ch),
    "row_readers": lambda ch: receipt_store.row_readers(
        ORG,
        NS,
        [],
        since=datetime(2026, 1, 1),
        recall_ops=["memory.search"],
        min_readers=3,
        min_days=3,
        limit=5,
        statuses=["active"],
        label=PLAIN,
        ch=ch,
    ),
    "opinion_texts": lambda ch: curator_store.opinion_texts(ORG, NS, [], chars=10, ch=ch),
}


@pytest.mark.parametrize("name", sorted(ASKED_FOR_NONE))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_curator_read_asked_for_nothing_holds_its_figures_back_where_labels_may_be(
    name: str,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """No statement is sent, and the org decides as for a read that sends one."""
    scope_of(PLAIN)
    asked = org_labels(possible)
    ch = RecordingCH(strict=False)
    work = request_work.RequestWork()
    with request_work.bind(work):
        assert not await ASKED_FOR_NONE[name](ch)
    assert not ch.calls
    assert work.store_parts_withheld is possible
    assert set(asked) == {ORG}


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_postgres_authority_holds_them_back_as_clickhouse_does(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    async def no_write(*_: Any, **__: Any) -> Any:
        return pg_working_memory.Decided(None, False)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_key_heads", nothing)
    monkeypatch.setattr(pg_memory, "live_sibling_heads", nothing)
    monkeypatch.setattr(pg_memory, "key_heads_across_sessions", nothing)
    monkeypatch.setattr(pg_working_memory, "heads", nothing)
    monkeypatch.setattr(pg_working_memory, "write", no_write)
    scope_of(PLAIN)
    org_labels(possible)
    for name in (
        "served_key_rows",
        "pending_heads_by_keys, every_row",
        "fact_ids_by_keys",
        "key_heads_across_sessions",
    ):
        assert await _withheld(WHATEVER[name]) is possible, name
    assert await _withheld(WHATEVER["working memory block"]) is possible

    async def write(ch: RecordingCH) -> Any:
        return await working_memory._pg_write({"org": ORG}, BLOCK, lambda rows: None)

    assert await _withheld(write) is possible


@pytest.mark.parametrize(
    ("scope", "possible"),
    [(READS_A_SET, False), (LEAVES_REMOVED_OUT, False), (PLAIN, True), (PLAIN, False)],
    ids=[
        "reads a set",
        "leaves removed rows out",
        "plain, org may hold labels",
        "plain, org holds none",
    ],
)
async def test_the_postgres_authority_holds_served_reads_back_by_the_scope(
    scope: LabelScope,
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Postgres branch of each read under the request's scope holds them back as its
    ClickHouse branch does: by the scope, and under the plain filter by the org."""

    async def no_heads(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def no_fact(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", no_heads)
    monkeypatch.setattr(pg_memory, "live_key_heads", _nothing)
    monkeypatch.setattr(pg_memory, "key_heads_by_name", no_heads)
    monkeypatch.setattr(pg_memory, "holds_readable_fact", no_fact)
    monkeypatch.setattr(pg_memory, "guidance_heads_in", no_heads)
    monkeypatch.setattr(pg_memory, "head_versions_at_keys", _nothing)
    monkeypatch.setattr(pg_working_memory, "blocks", _nothing)
    monkeypatch.setattr(pg_records, "kind_heads", _nothing)
    scope_of(scope)
    org_labels(possible)
    reads_at_keys = {
        **{
            name: SERVED[name]
            for name in (
                "past rows_today",
                "key_holds_established_fact",
                "guidance_heads",
                "working memory render",
                "records active_decision_records",
                "pending_heads_by_keys",
            )
        },
        **PG_SERVED,
    }
    for name, read in reads_at_keys.items():
        assert await _withheld(read) is (scope is not PLAIN or possible), name


class _VersionsCH:
    """A ClickHouse client over a key whose `hidden` versions the request may not read: a
    statement reads 4 kB a version and 4 kB more and answers none, folded into the request
    as the client folds a statement's summary."""

    def __init__(self, hidden: int) -> None:
        self.hidden = hidden

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        read = self.hidden + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return []


@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_the_history_of_a_key_whose_every_version_is_hidden_tells_none(
    scope: LabelScope, scope_of: Callable[[LabelScope], None]
) -> None:
    """The history reads every version at the key and lists none the scope leaves out, so
    an empty page reads the same for a key never written and one whose every version is
    hidden; nothing read after it holds the figures back for an empty page."""
    scope_of(scope)
    timing = {}
    for case, hidden in {"never written": 0, "every version hidden": 3}.items():
        with _request():
            ch = _VersionsCH(hidden)
            assert await history.list_history(IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch) == []
            timing[case] = server_timing_header(1, narrowed=False)
    assert timing["never written"] == timing["every version hidden"] == "app;dur=1"


class _RunsCH:
    """A ClickHouse client over runs that recorded `hidden` decisions the request may not
    read: the run-id field rows name each, whose state the label condition then drops. A
    statement reads 4 kB a row it answers and 4 kB more, folded into the request as the
    client folds a statement's summary."""

    def __init__(self, hidden: int) -> None:
        self.hidden = hidden

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows = (
            [
                {"rec": f"00000000-0000-0000-0000-00000000010{i}", "rid": "run"}
                for i in range(self.hidden)
            ]
            if "memory_record_fields" in sql
            else []
        )
        read = len(rows) + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return rows


@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_pr_block_not_yet_sent_beside_hidden_decisions_tells_none(
    scope: LabelScope, scope_of: Callable[[LabelScope], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no block in the body there is no sent key to read, so every decision the runs
    recorded being hidden leaves nothing else to read: the run records read the same for
    runs that recorded nothing in the namespace and for runs whose every decision is
    hidden."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(scope)
    timing = {}
    for case, hidden in {"recorded nothing": 0, "every decision hidden": 2}.items():
        ch = _RunsCH(hidden)
        monkeypatch.setattr(records, "_default_client", lambda ch=ch: ch)
        with _request():
            read = await pr_block._read_ns(ORG, NS, ["run"], [], WHOLE_NAMESPACE)
            assert not read.at and not read.departed
            timing[case] = server_timing_header(1, narrowed=False)
    assert timing["recorded nothing"] == timing["every decision hidden"] == "app;dur=1"


class _BlockCH:
    """A ClickHouse client over the block's rows in `rows`, each (namespace, label set),
    whose statement reads 4 kB a row it answers and 4 kB more, folded into the request as
    the client folds a statement's summary."""

    def __init__(self, rows: list[tuple[str, int]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        names = (params or {}).get("names") or ()
        rows = [
            {
                "namespace": ns,
                "block_key": "b",
                "content": f"text of set {label}",
                "char_limit": 100,
                "version": 1 + label,
                "created_at": None,
                "updated_at": None,
                "tombstoned_at": None,
                "input_namespaces": [NS] if label else [],
                "label_set_id": label,
                "reach_removed": [],
                "derived_from_run": "",
            }
            for ns, label in self.rows
            if ns in names
        ]
        read = len(rows) + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return rows


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_working_memory_get_beside_a_hidden_block_tells_none(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The block's read takes its rows under both names, a row of a set its caller does not
    read too: in an org that may hold one, `Server-Timing` is the same with and without
    it; in one that holds none, where no row is hidden, the answer keeps its `ch` part."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(working_memory, "note_served_blocks", lambda rows: None)
    # The loader read both of the shadow's sets, so the pair's split reads none by id.
    scope_of(dataclasses.replace(READS_A_SET, loaded={SHADOW: frozenset({1, 2})}))
    org_labels(possible)
    asked = WorkingMemoryGetInput(org=ORG, namespace=NS, agent="a", block_key="b")
    timing = {}
    for case, rows in {"alone": [(NS, 0)], "beside a hidden block": [(NS, 0), (SHADOW, 2)]}.items():
        ch = _BlockCH(rows)
        monkeypatch.setattr(working_memory, "get_client", lambda ch=ch: ch)
        with _request():
            out = await working_memory.handle_working_memory_get(asked)
            timing[case] = server_timing_header(1, narrowed=False)
        assert out.found and out.content == "text of set 0"
    if possible:
        assert timing["alone"] == timing["beside a hidden block"] == "app;dur=1"
    else:
        assert "ch;" in timing["alone"]


HIDDEN_ID = "00000000-0000-0000-0000-000000000003"


HIDDEN_KEY = "h"


@dataclasses.dataclass(frozen=True)
class _PinWorld:
    """What a `pin` section reads in one namespace: the ids the served-read log holds,
    each on 5 of the last days, the keys the read record holds, each read by 5 readers, and
    the rows of the memory hidden from the request at the ids and keys a read of it asks
    for. `HIDDEN_ID` and `HIDDEN_KEY` are a fact and a key only such rows hold."""

    served: tuple[str, ...] = ()
    read: tuple[str, ...] = ()
    hidden: int = 0


class _PinCH:
    """A ClickHouse client over a `_PinWorld` whose fact `MID` at key `k` is pinned, so no
    fact is a pin candidate: the day rule, which keeps its candidates alone (`pinned = 0`),
    and the read of the unpinned rows leave it out. A read of the memory takes the hidden
    rows at what it asks for and its condition drops them; a read of the log or the record
    keeps a hidden fact or key unless it is judged against the memory rows the request is
    served. A statement reads 4 kB a row it reads, folded into the request as the client
    folds a statement's summary."""

    def __init__(self, world: _PinWorld) -> None:
        self.world = world

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        judged = "loom.memory FINAL" in sql
        if "memory_served_daily" in sql:
            ids = [
                i
                for i in self.world.served
                if not (judged and i == HIDDEN_ID) and not ("pinned = 0" in sql and i == MID)
            ]
            rows = [{"id": i, "days": 5} for i in ids]
            read = len(self.world.served) + 1 + (self.world.hidden if judged else 0)
        elif "memory_versions" in sql:
            # The readers of each row under the keys asked for: the pinned fact's alone, since
            # a hidden row's receipts count for none of the rows the request is served.
            fact = {"id": MID, "memory_key": "k", "agent": "a", "user_id": "-", "session_id": "-"}
            counts = {"readers": 5, "sessions": 5, "days": 5}
            rows = [fact | counts] if "k" in params["keys"] else []
            read = len(self.world.read) + 1 + self.world.hidden
        elif "read_receipts" in sql:
            keys = [k for k in self.world.read if not (judged and k == HIDDEN_KEY)]
            rows = [{"item_key": k, "readers": 5, "sessions": 5, "days": 5} for k in keys]
            read = len(self.world.read) + 1 + (self.world.hidden if judged else 0)
        else:
            pinned = {"id": MID, "memory_key": "k", "agent": "a", "user_id": "-", "session_id": "-"}
            rows = [] if "pinned = 0" in sql else [pinned]
            read = 1 + self.world.hidden
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return rows


# Each pair of namespaces a `pin` section reads, with the section's scan cap: alone, and
# beside rows hidden from the request.
PIN_WORLDS: dict[str, tuple[int | None, _PinWorld, _PinWorld]] = {
    "a kept version at a pinned fact's key and id": (
        None,
        _PinWorld(served=(MID,), read=("k",)),
        _PinWorld(served=(MID,), read=("k",), hidden=1),
    ),
    "a hidden fact served often": (
        None,
        _PinWorld(),
        _PinWorld(served=(HIDDEN_ID,), hidden=1),
    ),
    "a hidden fact past the served-days cap": (
        1,
        _PinWorld(served=(MID,)),
        _PinWorld(served=(MID, HIDDEN_ID), hidden=1),
    ),
    "a hidden key past the breadth cap": (
        1,
        _PinWorld(read=("k",)),
        _PinWorld(read=("k", HIDDEN_KEY), hidden=1),
    ),
}


@pytest.mark.parametrize("world", sorted(PIN_WORLDS))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_pin_section_beside_a_hidden_row_tells_none(
    world: str,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `curator.status` call that asks for `pin` reads the served-read log, the read
    record, the readers of each row under the keys it names and the facts of the ids they
    and the log name, hidden ones too, and lists no fact in either world: the answer and
    `Server-Timing` are the same with and without the hidden rows, whether the section
    asks for the same ids, for one id more where the log names only a hidden fact, or
    where a hidden fact or key would take the day rule or the breadth read past its cap."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    scope_of(scope)
    cap, *worlds = PIN_WORLDS[world]
    if cap is not None:
        monkeypatch.setattr(curator_store, "SCAN_CAP", cap)

    async def running(org: str, ns: str) -> Any:
        return curator_status._Running("off", "off", None, None, [], False)

    monkeypatch.setattr(curator_status, "_running", running)
    asked = CuratorStatusInput(org=ORG, namespace=NS, sections=["pin"])
    answers, timing = [], []
    for each in worlds:
        ch = _PinCH(each)
        monkeypatch.setattr(curator_store, "_default_client", lambda ch=ch: ch)
        monkeypatch.setattr(receipt_store, "_default_client", lambda ch=ch: ch)
        with _request():
            served = await curator_status._figures_served(ORG, NS, scope)
            answers.append((await curator_status._status(asked, served=served)).pin)
            timing.append(server_timing_header(1, narrowed=False))
    alone, beside = answers
    assert alone == beside
    assert alone is not None and not alone.items and not alone.unavailable
    assert timing == ["app;dur=1", "app;dur=1"]


class _QueueCH:
    """A ClickHouse client over a namespace with no proposal the request is served. A read
    of the memory or its history takes `hidden` rows its condition drops, and every read
    answers no row. A statement reads 4 kB a row it reads, folded into the request as the
    client folds a statement's summary."""

    def __init__(self, hidden: int) -> None:
        self.hidden = hidden

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        read = 1 + (self.hidden if "FROM loom.memory" in sql else 0)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await self.query_all(sql, params)
        return None


@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_proposals_section_beside_a_hidden_proposal_tells_none(
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `curator.status` call that asks for `proposals` counts the pending proposals and
    those filed in the last 7 days over the namespace's rows and their history, a hidden
    proposal's rows too: the answer and `Server-Timing` are the same with and without
    it."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(scope)

    async def running(org: str, ns: str) -> Any:
        return curator_status._Running("off", "off", None, None, [], False)

    async def judged(org: str, ns: str, *, overridden: bool, pass_figures: bool) -> Any:
        return CuratorOpinions(), None

    monkeypatch.setattr(curator_status, "_running", running)
    monkeypatch.setattr(curator_status, "_judged", judged)
    asked = CuratorStatusInput(org=ORG, namespace=NS, sections=["proposals"])
    answers, timing = [], []
    for hidden in (0, 1):
        ch = _QueueCH(hidden)
        monkeypatch.setattr(curator_store, "_default_client", lambda ch=ch: ch)
        with _request():
            served = await curator_status._figures_served(ORG, NS, scope)
            answers.append((await curator_status._status(asked, served=served)).proposals)
            timing.append(server_timing_header(1, narrowed=False))
    alone, beside = answers
    assert alone == beside
    assert alone is not None and alone.pending == 0 and alone.filed_7d == 0
    assert timing == ["app;dur=1", "app;dur=1"]


@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_request_for_opinions_naming_a_hidden_proposal_tells_none(
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `curator.opinions_request` plan whose ids name only a proposal hidden from the
    request reads the rows at those ids, the hidden one too, and passes the id over as
    not pending: the answer and `Server-Timing` are the same as where the ids name no
    proposal."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(scope)

    async def met(org: str, ns: str) -> None:
        return None

    async def filed_s(org: str, ns: str) -> int:
        return 0

    async def guide(org: str, ns: str) -> NamespaceGuideGetOutput:
        return NamespaceGuideGetOutput(found=True, revision=1, content="Keep facts short.")

    monkeypatch.setattr(curator_requests.gates, "first_unmet", met)
    monkeypatch.setattr(curator_requests, "_newest_filed_s", filed_s)
    monkeypatch.setattr(curator_requests.gates, "guide", guide)
    asked = CuratorOpinionsRequestInput(org=ORG, namespace=NS, memory_ids=[HIDDEN_ID])
    answers, timing = [], []
    for hidden in (0, 1):
        ch = _QueueCH(hidden)
        monkeypatch.setattr(curator_store, "_default_client", lambda ch=ch: ch)
        with _request():
            answers.append(await curator_requests._request(asked))
            timing.append(server_timing_header(1, narrowed=False))
    alone, beside = answers
    assert alone == beside
    assert not alone.asked
    assert [p.code for p in alone.passed_over] == [codes.PASSED_NOT_PENDING]
    assert timing == ["app;dur=1", "app;dur=1"]


@dataclasses.dataclass(frozen=True)
class _StewardWorld:
    """What a `stewardship` section reads in one namespace: the keys of agent a's
    memories under stewardship, of which `k` is a served fact and `HIDDEN_KEY` a key only
    a row hidden from the request holds, and the rows hidden from the request at the keys
    the head read asks for."""

    items: tuple[str, ...] = ()
    hidden: int = 0


class _StewardCH:
    """A ClickHouse client over a `_StewardWorld`. The stewardship rows name every item,
    one whose target is hidden too; the head read takes the hidden rows at its keys and
    its condition drops them, so it serves `k` alone; the label heads of `HIDDEN_KEY` are
    a row of the shadow under a set no scope here reads. A statement reads 4 kB a row it
    reads, folded into the request as the client folds a statement's summary."""

    def __init__(self, world: _StewardWorld) -> None:
        self.world = world

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        params = params or {}
        if "loom.stewardship_events" in sql:
            rows = [_assigned(key) for key in self.world.items]
            read = len(rows) + 1
        elif "PREWHERE" in sql:
            keys = [k for k in params["keys"] if k[-1] == HIDDEN_KEY]
            rows = [_hidden_head(k) for k in keys]
            read = len(params["keys"])
        elif "AS value" in sql:
            rows = [{**_HEAD, "value": "text"}]
            read = 1
        else:
            rows = [_HEAD] if "k" in self.world.items else []
            read = 1 + self.world.hidden
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return [dict(r) for r in rows]


# The served fact `k` as the head read returns it.
_HEAD: dict[str, Any] = {
    "namespace": NS,
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k",
    "id": MID,
    "version": 1,
    "sensitivity": "normal",
    "value_len": 4,
    "redacted": False,
    "memory_type": "fact",
    "source_class": "observed",
    "updated_at": datetime(2026, 1, 1),
    "status": "active",
}


def _assigned(key: str) -> dict[str, Any]:
    """A stewardship row of agent a's `key`, assigned and never reviewed."""
    return {
        "target_kind": "memory",
        "target_key": key,
        "agent": "a",
        "steward": "human:ana",
        "review_every_days": 90,
        "assigned_by": "human:ana",
        "assigned_at": datetime(2026, 1, 1),
        "result": "",
        "sha256": "",
        "target_version": 0,
        "reviewed_by": "",
        "reviewed_at": datetime(2026, 1, 1),
        "target_revision": -1,
    }


def _hidden_head(key: tuple[str, ...]) -> dict[str, Any]:
    """The label head at `key` of a row of the shadow under a set no scope here reads."""
    org, _, agent, user_id, session_id, memory_key = key
    return {
        "org": org,
        "namespace": SHADOW,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": memory_key,
        "version": 1,
        "input_namespaces": [f"{NS}#0"],
        "label_set_id": 2,
        "reach_removed": [],
        "actor": "agent:a",
        "tombstoned_at": None,
        "source_trace": "",
    }


# Each pair of namespaces a `stewardship` section reads: alone, and beside rows hidden
# from the request.
STEWARD_WORLDS: dict[str, tuple[_StewardWorld, _StewardWorld]] = {
    "an item whose target is hidden": (_StewardWorld(), _StewardWorld(items=(HIDDEN_KEY,))),
    "an item whose target is hidden, beside a served one": (
        _StewardWorld(items=("k",)),
        _StewardWorld(items=("k", HIDDEN_KEY)),
    ),
    "a hidden row at a served item's key": (
        _StewardWorld(items=("k",)),
        _StewardWorld(items=("k",), hidden=1),
    ),
}


@pytest.mark.parametrize("world", sorted(STEWARD_WORLDS))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_stewardship_section_beside_a_hidden_row_tells_none(
    world: str,
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `curator.status` call that asks for `stewardship` reads the row of every item
    under stewardship, one whose target is hidden from the request too, and then the head
    of each memory target, which takes the rows at its key the request is not served:
    the answer and `Server-Timing` are the same with and without the hidden rows, whether
    they are an item's whole target or a row at a served item's key."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(scope)
    org_labels(True)

    async def running(org: str, ns: str) -> Any:
        return curator_status._Running("off", "off", None, None, [], False)

    async def no_inbox(org: str, ns: str) -> str:
        return ""

    async def standing(org: str, ns: str, stewards: Any) -> Any:
        return SimpleNamespace(problem=lambda steward: None)

    monkeypatch.setattr(curator_status, "_running", running)
    monkeypatch.setattr(curator_status.reminder_store, "reminder_inbox", no_inbox)
    monkeypatch.setattr(stewardship, "_standing", standing)
    asked = CuratorStatusInput(org=ORG, namespace=NS, sections=[codes.STEWARDSHIP])
    answers, timing = [], []
    for each in STEWARD_WORLDS[world]:
        ch = _StewardCH(each)
        monkeypatch.setattr(stewardship_store, "_default_client", lambda ch=ch: ch)
        monkeypatch.setattr(reads, "_default_client", lambda ch=ch: ch)
        with _request():
            served = await curator_status._figures_served(ORG, NS, scope)
            answers.append((await curator_status._status(asked, served=served)).stewardship)
            timing.append(server_timing_header(1, narrowed=False))
    alone, beside = answers
    assert alone == beside
    assert alone is not None and not alone.unavailable
    assert sum(alone.by_state.values()) == len(STEWARD_WORLDS[world][0].items)
    assert timing == ["app;dur=1", "app;dur=1"]


def _memory(
    table: str,
    namespace: str,
    label_set: int,
    value: str,
    version: int,
    *,
    key: str = "k",
    kind: str = "fact",
) -> str:
    entries = f"['{NS}#0']" if label_set else "[]"
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, status, memory_type) "
        f"VALUES ('{ORG}', '{namespace}', 'a', '-', '-', '{key}', '{MID}', '{value}', "
        f"{version}, {label_set}, {entries}, 'active', '{kind}')"
    )


def _block(namespace: str, label_set: int, content: str, version: int) -> str:
    entries = f"['{NS}#0']" if label_set else "[]"
    return (
        "INSERT INTO loom.working_memory (org, namespace, agent, user_id, session_id, run_id, "
        "block_key, content, version, label_set_id, input_namespaces) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', '-', 'b', '{content}', {version}, "
        f"{label_set}, {entries})"
    )


def _one(inserts: list[str]) -> str:
    """The single-row inserts as one insert of their rows."""
    head = inserts[0].split(" VALUES ", 1)[0]
    return f"{head} VALUES " + ", ".join(i.split(" VALUES ", 1)[1] for i in inserts)


HIDDEN = "hidden " + "h" * 4000
# Each statement, the tables it reads, and the row its caller is served beside the
# shadow's row of another label set at the same key.
STATEMENTS: dict[str, tuple[Read, tuple[str, ...], Callable[[str, int, str, int], str]]] = {
    "kind_heads": (
        SERVED["kind_heads"],
        ("memory",),
        lambda *a: _memory("memory", *a),
    ),
    "past versions_at": (
        SERVED["past versions_at"],
        ("memory_versions",),
        lambda *a: _memory("memory_versions", *a),
    ),
    "history list_history": (
        SERVED["history list_history"],
        ("memory_versions", "memory"),
        lambda *a: _memory("memory_versions", *a),
    ),
    "upstream ladder_versions": (
        SERVED["upstream ladder_versions"],
        ("memory_versions",),
        lambda *a: _memory("memory_versions", *a),
    ),
    "records key_row_facts": (
        SERVED["records key_row_facts"],
        ("memory",),
        lambda *a: _memory("memory", *a, key=DECISION_KEY, kind=SCHEMA_NAME),
    ),
    "working memory block": (WHATEVER["working memory block"], ("working_memory",), _block),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", sorted(STATEMENTS))
async def test_a_hidden_row_at_the_key_grows_the_rows_the_read_reads(
    name: str,
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why the figures are held back: each statement, run on clickhouse-local over the
    production table, reads one more row with the shadow's row of another label set at the
    key than with the served row alone. The two rows are written in one insert, so in
    `loom.memory` and `loom.memory_versions` they share the granule the read keeps; in a part
    of its own, `loom.memory`'s reserved-namespace index rules out the namespace's term and
    its label-set index the shadow's set, and the read skips the row. `loom.working_memory`
    is partitioned by namespace, and its block read takes the hidden row in its answer."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(READS_A_SET)
    read, tables, row = STATEMENTS[name]
    ch = RecordingCH(strict=False)
    monkeypatch.setattr(working_memory, "get_client", lambda: ch)
    await read(ch)
    (call,) = ch.calls
    served, hidden = row(NS, 0, "shared", 1), row(SHADOW, 2, HIDDEN, 2)
    read_rows = {}
    for case, rows in {"alone": [served], "beside a hidden row": [served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            answer, read_rows[case] = rows_read(
                call.sql, call.params, path=Path(path), setup=[*map(ddl, tables), _one(rows)]
            )
        assert answer, case
    assert read_rows["beside a hidden row"] > read_rows["alone"], read_rows


def _served_day(namespace: str, memory_id: str) -> str:
    return (
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served, "
        f"last_at) VALUES ('{ORG}', '{namespace}', '{memory_id}', 'a', today(), 1, now())"
    )


_MEMORY_MERGED = (
    "memory",
    _memory("memory", NS, 0, "shared", 1),
    _memory("memory", SHADOW, 2, HIDDEN, 2, key="zz"),
)
# Each read under the plain filter, its table, the row its caller is served and the
# shadow's row at another key or id, which sorts right after the target's rows.
MERGED: dict[str, tuple[Read, tuple[str, str, str]]] = {
    "kind_heads": (SERVED["kind_heads"], _MEMORY_MERGED),
    "rows_at_keys": (SERVED["rows_at_keys"], _MEMORY_MERGED),
    **{
        name: (SERVED[name], _MEMORY_MERGED)
        for name in (
            "curator rows_by_key",
            "curator rows_by_identity",
            "curator unpinned_ids",
            "curator shown_chars",
            "curator cited_evidence",
        )
    },
    "curator served_days_of": (
        WHATEVER["curator served_days_of"],
        (
            "memory_served_daily",
            _served_day(NS, MID),
            _served_day(SHADOW, "00000000-0000-0000-0000-000000000002"),
        ),
    ),
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", sorted(MERGED))
async def test_a_plain_read_reads_a_shadow_row_merged_beside_the_target(
    name: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why a read under the plain filter holds its figures back in an org that may hold a
    labelled row: the table sorts by namespace name, and here the shadow sorts right after
    the target, so once every row is in one merged part, the shadow's first row shares a
    granule with the target's last, and a read at the target's key or id reads it too,
    though the row sits at another key and the filter names no shadow. The answer is the
    same."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(PLAIN)
    org_labels(True)
    read, (table, served, hidden) = MERGED[name]
    ch = RecordingCH(strict=False)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await read(ch)
    assert work.store_parts_withheld
    (call,) = ch.calls
    answers, read_rows = {}, {}
    for case, rows in {"alone": [served], "beside a hidden row": [served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            answer, read_rows[case] = rows_read(
                call.sql,
                call.params,
                path=Path(path),
                setup=[ddl(table), *rows, f"OPTIMIZE TABLE loom.{table} FINAL"],
            )
        # each world inserts at its own clock time
        answers[case] = [{k: v for k, v in r.items() if k != "created_at"} for r in answer]
    assert answers["alone"] and answers["alone"] == answers["beside a hidden row"]
    assert read_rows["beside a hidden row"] > read_rows["alone"], read_rows
