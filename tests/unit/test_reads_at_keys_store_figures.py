"""The reads beside the point reads of `test_keyed_read_store_figures.py` that prune by the
names alone and judge the rows after: reads at keys, ids or a block's identity over memory
(`reads.kind_heads`, `rows_at_keys`, `heads_at_keys`, `actors_by_key` and the others below),
its history (`history.list_history`, `versions_by_hashes`, `key_versions`,
`status_at_version`) and at a past time (`past_time.scope_filled`, `heads_filled`, `ladder`,
`holders_at`, `key_of_id`, `_authority_heads`), the upstream rule's ladder and change reads
(`upstream_reads._ladder`, `pg_head_versions`, `changed_upstreams`), decision rows, records,
record histories and run records (`records._in_scope`, `active_decision_records`,
`_record_history`, `_run_records`), a decision's review records
(`decision_reviews.records_of`), the record plane's reads at keys and record ids
(`records.scoped_record_rows`, `kind_record_history`, `decision_record_versions`,
`record_query.record_heads`, `hidden_records`, `record_field_states`,
`history_audience_cost`, and `memory.record.query`'s and `memory.record.history`'s read of
records by id, `server.memory.app.records._records_by_ids`) and over a namespace's records
(`memory.record.query`'s page statement, now, for an audience and at a past time, and the
count `record_query.active_record_tally`), working memory (`working_memory._block_rows`,
`_render_rows`, `_pg_write`) and a knowledge write's pair (`source_claims.document_pair`).
The rows and bytes such a read takes grow with a row its caller is not served, so a request
whose label scope reads a label column holds its store figures back
(`request_work.withhold_store_parts_under`). Under the plain filter the request holds them
back in an org that may hold a labelled row (`request_work.withhold_store_parts_in`): a
table sorts by namespace name, so once the parts merge, a granule at the edge of a
namespace's rows can hold rows of a derived shadow sorted beside it, which a read at any key
there reads too. A read or a write that takes the rows whatever its caller reads, both names
among them, holds them back in such an org as well. A read of no key sends nothing and holds
nothing back.

A defect these fail on: any of these reads whose request keeps its `ch` or `pg` figures
under a scope that reads a label set of the shadow or leaves rows of the namespace out by
their removals, or, under the plain filter and for a read or write whatever its caller
reads, in an org that may hold a labelled row; one that holds them back under the plain
filter in an org that holds none; one that decides on its scope less the versions an open
publication request lets in, so that such a request alone holds nothing back; one that holds
them back only after a statement, ClickHouse's or Postgres's, has run
(`ch_fake.holds_figures`); a read of no key that sends a statement or holds them back; a
`working_memory.get` whose `Server-Timing` tells a hidden block from no block; a
`memory.history` whose `Server-Timing` tells a key whose every version is hidden from a key
never written; a `decision.pr_block` whose `Server-Timing` tells runs whose every decision
is hidden from runs that recorded none; a request through one of the record plane's reads
(`knowledge.links.confirm`, `knowledge.links.audit`, `question.ask`, `run.get`,
`knowledge.source.worker_assign_preview`, `memory.record.query`, `memory.record.history`,
`namespace.inventory`) whose `Server-Timing` or ledger row tells a record hidden at the key
from none there; and a `memory.record.query`, now, for an audience or at a past time, whose
answer, `Server-Timing` or ledger row tells a record that only its writer's memory row hides
from no record, or that holds the figures back only after its page statement.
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
from unittest import mock

import pytest

from server.auth import reach
from server.core import label_scope, pg, request_work
from server.core.errors import NotFoundError
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.api.models_findings import KnowledgeLinksConfirmInput
from server.knowledge.app import decision_mark_reads, document_rules, findings, source_claims
from server.knowledge.domain.findings import finding_address
from server.memory import store as memory_repo
from server.memory.api.models_records import MemoryRecordHistoryInput, MemoryRecordQueryInput
from server.memory.api.models_working_memory import WorkingMemoryGetInput
from server.memory.app import (
    copy_rules,
    decision,
    decision_current,
    move,
    past_time_records,
    pr_block,
    record_scope,
    working_memory,
)
from server.memory.app import past_time as past_time_app
from server.memory.app import records as records_app
from server.memory.domain.copy_rules import CopyRuleConditions
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.record_identity import KEY_HEX
from server.memory.store import copy_rules as copy_rule_store
from server.memory.store import (
    decision_reviews,
    history,
    operator_edges,
    past_time,
    pg_memory,
    pg_records,
    pg_working_memory,
    reads,
    record_query,
    records,
    upstream_reads,
)
from server.memory.store.reads import WriterKey
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.ch_fake import (
    HELD_AT_STATEMENTS,
    HoldSeeingCH,
    RecordingCH,
    holds_figures,
    pg_statement,
)
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.memory_rows import memory_head

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
MID = "00000000-0000-0000-0000-000000000001"
KEY = ("a", "-", "-", "k")
DECISION_KEY = f"{SCHEMA_NAME}:" + "0" * KEY_HEX
# One writer's decision at DECISION_KEY, as the record reads name it, and a record schema.
WRITER = (DECISION_KEY, "a", "-", "-")
RECORD_SCHEMA = "contact"
IDENTITY = memory_repo.Identity(org=ORG, namespace=NS, agent="a")
HEAD_KEYS = [(ORG, NS, *KEY), (ORG, SHADOW, *KEY)]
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
# A scope whose one part past the plain filter is an open publication request naming the
# reader, which lets in a version of the shadow on the live heads alone.
CARRIES_A_REQUEST = LabelScope(
    targets=(NS,), requested={SHADOW: (RequestedRow(MID, 1, "sha", "dest"),)}, org=ORG
)
# A decision stored in the derived shadow, served at version 1, as a review's records are
# read for it (`decision_reviews.Apart`).
APART = decision_reviews.Apart(SHADOW, *KEY, MID, 1)

Read = Callable[[RecordingCH], Awaitable[Any]]


def _shadow_row() -> Any:
    """The decision `APART` names, as a review reads its head."""
    return memory_head(org=ORG, namespace=SHADOW, agent="a", memory_id=MID, version=1)


async def _holds(ch: RecordingCH) -> Any:
    label = await label_scope.scope(ORG, [NS])
    return await reads.fetch_holds(ORG, label, [(SHADOW, *KEY)], ch=ch)


async def _rows_at_keys(ch: RecordingCH) -> Any:
    label = await label_scope.scope(ORG, [NS])
    return await reads.rows_at_keys(ORG, NS, ["k"], label=label, ch=ch)


async def _history_audience_cost(ch: RecordingCH) -> Any:
    """memory.record.history for an audience: the versions of the record it left out."""
    label = await label_scope.scope(ORG, [NS])
    return await record_query.history_audience_cost(ORG, MID, label, ch=ch)


async def _active_record_tally(ch: RecordingCH) -> Any:
    """The count of the namespace's records under the scope `records_scope` takes, which
    holds the figures back before the count's statement."""
    label = await record_scope.records_scope(ORG, NS)
    return await record_query.active_record_tally(ORG, NS, label, ch=ch)


async def _departed_states(ch: RecordingCH) -> Any:
    """A knowledge read's decision parts: the state of a Rests on key that left."""
    page = await decision_mark_reads.page_decisions(ORG, [], departed=[(NS, DECISION_KEY)])
    assert page.read
    return page


# A record time before every record: memory.record.query reads the version history there.
BEFORE = datetime(2020, 1, 1, tzinfo=UTC)
ASKED = MemoryRecordQueryInput(org=ORG, namespace=NS, schema_name=RECORD_SCHEMA)


def _record_query(at: datetime | None) -> Read:
    """`memory.record.query` of the schema's records, now or at the record time `at`."""
    asked = ASKED.model_copy(update={"known_as_of": at})
    return lambda ch: records_app.handle_memory_record_query(asked)


async def _record_query_for_audience(ch: RecordingCH) -> Any:
    """`memory.record.query` for an audience that narrows the read. The transports leave
    `Server-Timing`'s store parts out of such an answer, so the hold keeps its ledger row's
    figures."""
    with mock.patch.object(reach, "narrowed", lambda: True):
        return await records_app.handle_memory_record_query(ASKED)


# memory.record.query's paths, each holding before its page statement.
RECORD_QUERIES: dict[str, Read] = {
    "now": _record_query(None),
    "for an audience": _record_query_for_audience,
    "at a past time": _record_query(BEFORE),
}


# Each read at keys under the request's label scope of NS, whose condition is tested after
# the rows at the keys are read.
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
    "history status_at_version": lambda ch: history.status_at_version(_shadow_row(), 1, ch=ch),
    "decision reviews records_of, a row in the shadow": lambda ch: decision_reviews.records_of(
        ORG, [(SHADOW, MID)], apart=[APART], ch=ch
    ),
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
    "records run_decision_keys": lambda ch: records.run_decision_keys(
        ORG, NS, ["run"], per_run=5, ch=ch
    ),
    "records decision_record_history": lambda ch: records.decision_record_history(
        ORG, NS, [DECISION_KEY], ch=ch
    ),
    "records kind_record_history": lambda ch: records.kind_record_history(
        ORG, NS, SCHEMA_NAME, [WRITER], ch=ch
    ),
    "records decision_record_versions": lambda ch: records.decision_record_versions(
        ORG, NS, [(DECISION_KEY, MID)], ch=ch
    ),
    "record_query record_heads": lambda ch: record_query.record_heads(
        ORG, NS, RECORD_SCHEMA, [("k", MID)], ch=ch
    ),
    "record_query record_field_states": lambda ch: record_query.record_field_states(
        ORG, NS, RECORD_SCHEMA, [MID], ch=ch
    ),
    "record_query history_audience_cost": _history_audience_cost,
    "record_query active_record_tally": _active_record_tally,
    "memory.record records by id": lambda ch: records_app._records_by_ids(
        ORG, NS, [MID], schema_name=RECORD_SCHEMA, memory_keys=["k"]
    ),
    "memory.record history by id": lambda ch: records_app._records_by_ids(
        ORG, NS, [MID], history=True
    ),
    **{f"memory.record.query {name}": query for name, query in RECORD_QUERIES.items()},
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
        ORG, NS, [(KEY, 1)], 10, scope=WHOLE_NAMESPACE, ch=ch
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
    "pending_heads_by_keys": lambda ch: reads.pending_heads_by_keys(ORG, NS, ["k"], cap=5, ch=ch),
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
    "decision reviews records_of": lambda ch: decision_reviews.records_of(ORG, [(NS, MID)], ch=ch),
    "records held_decision_record_history": lambda ch: records.held_decision_record_history(
        ORG, NS, [DECISION_KEY], ch=ch
    ),
    "records scoped_record_rows for a write": lambda ch: records.scoped_record_rows(
        ORG, [(NS, RECORD_SCHEMA, "k")], for_write=True, ch=ch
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
def clickhouse(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The ClickHouse authority, every client a recording one that answers no row."""

    def client() -> RecordingCH:
        return HoldSeeingCH(strict=False)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(reads, "_default_client", client)
    monkeypatch.setattr(past_time, "_default_client", client)
    monkeypatch.setattr(working_memory, "get_client", client)
    monkeypatch.setattr("server.knowledge.store.documents._default_client", client)
    monkeypatch.setattr(history, "_default_client", client)
    monkeypatch.setattr(records, "_default_client", client)
    monkeypatch.setattr(upstream_reads, "_default_client", client)
    monkeypatch.setattr(decision, "get_client", client)
    monkeypatch.setattr(decision_reviews, "_default_client", client)
    monkeypatch.setattr(record_query, "_default_client", client)
    monkeypatch.setattr(records_app, "get_client", client)
    monkeypatch.setattr(past_time_records, "get_client", client)
    monkeypatch.setattr(past_time_app, "_fence", _no_fence)
    yield


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(SERVED))
@pytest.mark.parametrize(
    "scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["reads a set", "leaves removed rows out"]
)
async def test_a_read_at_keys_under_a_scope_that_leaves_rows_out_holds_its_figures_back(
    name: str, scope: LabelScope, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(scope)
    assert await holds_figures(SERVED[name])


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
    assert await holds_figures(SERVED[name]) is possible
    assert set(asked) == {ORG}


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(SERVED))
async def test_a_read_decides_its_hold_on_the_scope_the_request_holds(
    name: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """A read that renders its condition with no requested version
    (`label_scope.without_requested`) decides its hold on the scope before it drops them,
    which an open publication request makes one that reads a label column: it holds the
    figures back even where the org check answers that the org holds no labelled row."""
    scope_of(CARRIES_A_REQUEST)
    org_labels(False)
    assert await holds_figures(SERVED[name])


# Each of those reads given no key, or none it can read by (an id that is no UUID).
NO_KEY: dict[str, Read] = {
    "decision reviews records_of": lambda ch: decision_reviews.records_of(ORG, [], ch=ch),
    "decision reviews records_of, an id that is no UUID": lambda ch: decision_reviews.records_of(
        ORG, [(SHADOW, "not-an-id")], apart=[APART._replace(memory_id="not-an-id")], ch=ch
    ),
    "records decision_record_history": lambda ch: records.decision_record_history(
        ORG, NS, [], ch=ch
    ),
    "records held_decision_record_history": lambda ch: records.held_decision_record_history(
        ORG, NS, [], ch=ch
    ),
    "records kind_record_history": lambda ch: records.kind_record_history(
        ORG, NS, SCHEMA_NAME, [], ch=ch
    ),
    "records decision_record_versions": lambda ch: records.decision_record_versions(
        ORG, NS, [], ch=ch
    ),
    "records scoped_record_rows": lambda ch: records.scoped_record_rows(ORG, [], ch=ch),
    "record_query hidden_records": lambda ch: record_query.hidden_records(ORG, NS, [], ch=ch),
    "memory.record records by id": lambda ch: records_app._records_by_ids(ORG, NS, []),
}


@pytest.mark.usefixtures("clickhouse")
@pytest.mark.parametrize("name", sorted(NO_KEY))
async def test_a_read_of_no_key_sends_nothing_and_holds_nothing_back(
    name: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Under a scope that reads a label set, in an org that may hold a labelled row: a read
    with nothing to read reads no row it could hide, so its request keeps its figures."""
    scope_of(READS_A_SET)
    org_labels(True)
    ch = HoldSeeingCH(strict=False)
    assert not await holds_figures(NO_KEY[name], ch)
    assert ch.calls == []


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    ("scope", "possible", "held"),
    [
        (LEAVES_REMOVED_OUT, False, True),
        (READS_A_SET, True, True),
        (READS_A_SET, False, False),
        (PLAIN, True, True),
        (PLAIN, False, False),
    ],
    ids=[
        "leaves removed rows out",
        "reads a set, org may hold labels",
        "reads a set, org holds none",
        "plain, org may hold labels",
        "plain, org holds none",
    ],
)
async def test_a_record_head_read_of_a_namespaces_own_records_holds_its_figures_back_by_its_scope(
    authority: str,
    scope: LabelScope,
    possible: bool,
    held: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`records.scoped_record_rows`, which `knowledge.links.confirm` and the record ends of
    `knowledge.links.audit` read, names no shadow (`label_scope.without_shadows`): a scope
    that leaves removed records of the namespace out holds the figures back, and one whose
    only rows to leave out are a shadow's holds them where the org may hold a labelled row,
    as the plain filter does, since a merged granule at the edge of the namespace's records
    can hold records of a shadow sorted beside it. The Postgres heads decide alike."""
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg_records, "scoped_heads", pg_statement(list))
    scope_of(scope)
    org_labels(possible)
    assert (
        await holds_figures(
            lambda ch: records.scoped_record_rows(ORG, [(NS, RECORD_SCHEMA, "k")], ch=ch)
        )
        is held
    )


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_records_a_writers_row_hides_hold_the_figures_back_before_their_first_statement(
    authority: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`record_query.hidden_records` reads only under a scope that leaves removed rows of the
    namespace out, which reads a label column: it holds the figures back before its first
    statement, whatever it finds, though no writer's row it then judges by is read."""
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg_records, "hidden_heads", pg_statement(set))
    scope_of(LEAVES_REMOVED_OUT)
    org_labels(False)
    assert await holds_figures(lambda ch: record_query.hidden_records(ORG, NS, [MID], ch=ch))


@pytest.mark.parametrize("scope", [READS_A_SET, PLAIN], ids=["reads a set", "plain"])
async def test_a_scope_that_leaves_no_row_of_the_namespace_out_judges_no_record_by_its_writer(
    scope: LabelScope,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """Nothing is read, so nothing is held back."""
    scope_of(scope)
    org_labels(True)
    ch = HoldSeeingCH(strict=False)
    assert not await holds_figures(lambda c: record_query.hidden_records(ORG, NS, [MID], ch=c), ch)
    assert ch.calls == []


class _Stop(Exception):
    """Raised by the keyed read a write reaches, once the write has decided its figures."""


async def _stop(*_: Any, **__: Any) -> Any:
    raise _Stop


async def _nothing(*_: Any, **__: Any) -> list[Any]:
    return []


def _copy_rule(monkeypatch: pytest.MonkeyPatch) -> Read:
    """A copy rule's evaluation, up to its read of every row at the destination's keys."""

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
    assert await holds_figures(WHATEVER[name]) is possible
    assert set(asked) == {ORG}


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_the_postgres_authority_holds_them_back_as_clickhouse_does(
    possible: bool,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nothing = pg_statement(list)
    no_write = pg_statement(lambda: pg_working_memory.Decided(None, False))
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
        "pending_heads_by_keys",
        "fact_ids_by_keys",
        "key_heads_across_sessions",
    ):
        assert await holds_figures(WHATEVER[name]) is possible, name
    assert await holds_figures(WHATEVER["working memory block"]) is possible

    async def write(ch: RecordingCH) -> Any:
        return await working_memory._pg_write({"org": ORG}, BLOCK, lambda rows: None)

    assert await holds_figures(write) is possible


@pytest.mark.parametrize(
    ("scope", "possible"),
    [
        (READS_A_SET, False),
        (LEAVES_REMOVED_OUT, False),
        (CARRIES_A_REQUEST, False),
        (PLAIN, True),
        (PLAIN, False),
    ],
    ids=[
        "reads a set",
        "leaves removed rows out",
        "carries a request",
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

    no_heads, nothing = pg_statement(dict), pg_statement(list)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", no_heads)
    monkeypatch.setattr(pg_memory, "key_heads_by_name", no_heads)
    monkeypatch.setattr(pg_memory, "holds_readable_fact", pg_statement(lambda: False))
    monkeypatch.setattr(pg_memory, "guidance_heads_in", no_heads)
    monkeypatch.setattr(pg_memory, "head_versions_at_keys", nothing)
    monkeypatch.setattr(pg_working_memory, "blocks", nothing)
    monkeypatch.setattr(pg_records, "kind_heads", nothing)
    monkeypatch.setattr(pg_records, "heads_of_pairs", nothing)
    monkeypatch.setattr(pg_records, "heads_by_ids", pg_statement(lambda: ([], {})))
    # The journal answers the version's status, so no ClickHouse statement follows it.
    monkeypatch.setattr(pg_memory, "status_at_version", pg_statement(lambda: "active"))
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
                "history status_at_version",
                "records decision_record_versions",
            )
        },
        **PG_SERVED,
        # The records of a schema with no key are no heads: these ids have one each.
        "memory.record heads by id": lambda ch: records_app._records_by_ids(ORG, NS, [MID]),
    }
    for name, read in reads_at_keys.items():
        assert await holds_figures(read) is (scope is not PLAIN or possible), name


class _VersionsCH:
    """A ClickHouse client over a key beside which `hidden` rows the request may not read
    sit (versions at the key, or a shadow's rows in a merged granule at the edge of the
    namespace's): a statement reads 4 kB a row and 4 kB more and answers none, folded into
    the request as the client folds a statement's summary."""

    def __init__(self, hidden: int) -> None:
        self.hidden = hidden

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        read = self.hidden + 1
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return []

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> None:
        await self.query_all(sql, params, **kw)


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


FINDING = finding_address(NS, RECORD_SCHEMA, "k")


async def _links_confirm(ch: RecordingCH) -> Any:
    """`knowledge.links.confirm` of a finding whose record the caller is not served, or
    that has none: 404 either way."""
    asked = KnowledgeLinksConfirmInput(
        org=ORG, namespace=NS, finding=FINDING, from_address="doc://a"
    )
    with pytest.raises(NotFoundError):
        await findings.handle_knowledge_links_confirm(asked)


# The record reads at keys, record ids or a namespace's records, each named by the function
# the test calls and the request paths through it that no earlier read held the figures
# back for.
RECORD_PATHS: dict[str, Read] = {
    "findings.handle_knowledge_links_confirm (scoped_record_rows)": _links_confirm,
    "findings.resolve_records, knowledge.links.audit's record ends (scoped_record_rows)": (
        lambda ch: findings.resolve_records(ORG, [NS], [FINDING])
    ),
    "decision.decision_versions, question.ask and run.get (decision_record_versions)": (
        lambda ch: decision.decision_versions(ORG, NS, [(DECISION_KEY, MID)])
    ),
    "decision_current.held_versions_by_key, knowledge.source.worker_assign_preview "
    "(kind_record_history)": (
        lambda ch: decision_current.held_versions_by_key(ORG, NS, [DECISION_KEY])
    ),
    **{f"records.handle_memory_record_query {n}": q for n, q in RECORD_QUERIES.items()},
    "records.handle_memory_record_history": lambda ch: records_app.handle_memory_record_history(
        MemoryRecordHistoryInput(org=ORG, namespace=NS, record_id=MID)
    ),
    "record_query.history_audience_cost, memory.record.history for an audience": SERVED[
        "record_query history_audience_cost"
    ],
    # The count namespace.inventory, a public grant's counts and a label change's counts read.
    "records.record_tally (active_record_tally)": lambda ch: records_app.record_tally(ORG, NS),
}


@pytest.fixture
def record_world(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    """The ClickHouse authority, a finding schema that declares a link and a request that
    reads whole namespaces; each call makes the client of a world with `hidden` rows the
    request is not served beside the keys every record read reads."""

    async def schema(*_: Any) -> dict[str, Any]:
        return {"status": "active", "link_json": "{}"}

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(document_rules, "require_person", lambda *_: None)
    monkeypatch.setattr(records_app, "schema_row", schema)
    monkeypatch.setattr(findings, "loads_link", lambda raw: object())
    monkeypatch.setattr(findings, "request_narrowed", lambda: False)
    monkeypatch.setattr(past_time_app, "_fence", _no_fence)

    def world(hidden: int, client: type[_VersionsCH] = _VersionsCH) -> _VersionsCH:
        ch = client(hidden)
        monkeypatch.setattr(records, "_default_client", lambda: ch)
        monkeypatch.setattr(record_query, "_default_client", lambda: ch)
        monkeypatch.setattr(records_app, "get_client", lambda: ch)
        monkeypatch.setattr(past_time_records, "get_client", lambda: ch)
        return ch

    return world


async def _no_fence(*_: Any) -> past_time_app.Fence:
    """The read of the erasure ledger, a statement of the request, noted as `HoldSeeingCH`
    notes one: no erasure reaches the namespace."""
    HELD_AT_STATEMENTS.append(request_work.store_parts_withheld())
    return past_time_app.Fence()


async def _figures(path: Read, ch: Any) -> tuple[str, dict[str, str]]:
    """`Server-Timing` and the ledger row's columns of a request that takes `path`."""
    with _request() as work:
        await path(ch)
        timing = server_timing_header(1, narrowed=False)
    return timing, request_work_columns(work)


@pytest.mark.parametrize("name", sorted(RECORD_PATHS))
@pytest.mark.parametrize(
    "scope",
    [READS_A_SET, LEAVES_REMOVED_OUT, PLAIN],
    ids=["reads a set", "leaves removed rows out", "plain"],
)
async def test_a_record_read_beside_a_hidden_row_tells_none(
    name: str,
    scope: LabelScope,
    record_world: Callable[..., Any],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """In an org that may hold a labelled row, the request's `Server-Timing` and its ledger
    row read the same with and without a row it is not served beside the keys the record
    read takes: a record of another label set at the key, one of the namespace that
    carries a removal the caller does not hold, or a shadow's row in a merged granule at
    the edge of the namespace's rows, which the plain filter reads too."""
    scope_of(scope)
    org_labels(True)
    seen = {
        case: await _figures(RECORD_PATHS[name], record_world(hidden))
        for case, hidden in {"alone": 0, "beside a hidden row": 1}.items()
    }
    assert seen["alone"] == seen["beside a hidden row"], seen
    timing, columns = seen["alone"]
    assert timing == "app;dur=1"
    assert not any(c.startswith(("out_ch_", "out_pg_")) for c in columns), columns


@pytest.mark.parametrize("name", sorted(RECORD_PATHS))
async def test_a_record_read_in_an_org_with_no_labelled_row_keeps_its_figures(
    name: str,
    record_world: Callable[..., Any],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """No shadow holds a row and no reader is left out of one, so the request's figures
    tell nothing hidden and it keeps them."""
    scope_of(PLAIN)
    org_labels(False)
    timing, columns = await _figures(RECORD_PATHS[name], record_world(0))
    assert "ch;" in timing
    assert columns["out_ch_statements"] != "0"


# A record of the namespace, one row that answers every statement memory.record.query sends
# for it: its page row, current row, version row, writer and field. The writer is judged by
# its memory row at the key (`record_query.hidden_records`), which the test installs.
RECORD_ROW = {
    "record_id": MID,
    "rid": MID,
    "schema_name": RECORD_SCHEMA,
    "memory_key": "k",
    "org": ORG,
    "namespace": NS,
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "record_json": "{}",
    "status": "active",
    "since": "current",
    "version": 1,
    "next_version": 0,
    "retired": False,
    "retired_now": False,
    "field_name": "name",
    "value_state": "value",
}


class _RecordsCH(_VersionsCH):
    """`_VersionsCH` over a namespace that holds `hidden` such records: each statement
    answers every one of them."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        await super().query_all(sql, params, **kw)
        return [dict(RECORD_ROW) for _ in range(self.hidden)]


def _writers_rows(removed: list[str]) -> Callable[..., Awaitable[dict[Any, dict[str, Any]]]]:
    """Each writer's memory row at its key, carrying the removal entries `removed`."""

    async def heads(keys: list[Any], **_: Any) -> dict[Any, dict[str, Any]]:
        return {k: {"namespace": NS, "reach_removed": removed} for k in keys}

    return heads


@pytest.mark.parametrize("name", sorted(RECORD_QUERIES))
async def test_a_record_query_beside_a_record_its_writers_row_hides_tells_none(
    name: str,
    record_world: Callable[..., Any],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.record.query's page statement judges a record by its own label alone, so it
    finds a record whose writer's memory row took a removal since, which the check of that
    row then drops: the answer, `Server-Timing` and the ledger row read the same with and
    without such a record, whatever the page statement found."""
    monkeypatch.setattr(record_query, "label_heads_by_identity_keys", _writers_rows(["other"]))
    scope_of(LEAVES_REMOVED_OUT)
    org_labels(True)
    seen = {}
    for case, hidden in {"no record": 0, "a record its writer's row hides": 1}.items():
        ch = record_world(hidden, _RecordsCH)
        with _request() as work:
            out = await RECORD_QUERIES[name](ch)
            timing = server_timing_header(1, narrowed=False)
        seen[case] = (out.rows, out.truncated, timing, request_work_columns(work))
    assert seen["no record"] == seen["a record its writer's row hides"], seen
    rows, _, timing, columns = seen["no record"]
    assert (rows, timing) == ([], "app;dur=1")
    assert not any(c.startswith(("out_ch_", "out_pg_")) for c in columns), columns


@pytest.mark.parametrize("name", sorted(RECORD_QUERIES))
async def test_a_record_query_serves_the_record_when_its_writers_row_hides_nothing(
    name: str,
    record_world: Callable[..., Any],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control of the test above: the same record, whose writer's memory row carries
    no removal, is served, so the record that test leaves out is the one the check of its
    writer's row drops."""
    monkeypatch.setattr(record_query, "label_heads_by_identity_keys", _writers_rows([]))
    scope_of(LEAVES_REMOVED_OUT)
    org_labels(True)
    ch = record_world(1, _RecordsCH)
    with _request():
        out = await RECORD_QUERIES[name](ch)
    assert [(r.record_id, r.field_states) for r in out.rows] == [(MID, {"name": "value"})]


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


def _record(
    namespace: str, label_set: int, value: str, version: int, *, schema: str, key: str
) -> str:
    """An active record of `schema` at `key` by the writer `WRITER` names, holding `value`."""
    entries = f"['{NS}#0']" if label_set else "[]"
    return (
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_name, memory_key, "
        "identity_agent, record_json, version, label_set_id, input_namespaces) VALUES "
        f"('{MID}', '{ORG}', '{namespace}', '{schema}', '{key}', 'a', '{value}', {version}, "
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
    "records kind_record_history": (
        SERVED["records kind_record_history"],
        ("memory_records",),
        lambda *a: _record(*a, schema=SCHEMA_NAME, key=DECISION_KEY),
    ),
    "record_query record_heads": (
        SERVED["record_query record_heads"],
        ("memory_records",),
        lambda *a: _record(*a, schema=RECORD_SCHEMA, key="k"),
    ),
    "record_query active_record_tally": (
        SERVED["record_query active_record_tally"],
        ("memory_records",),
        lambda *a: _record(*a, schema=RECORD_SCHEMA, key="k"),
    ),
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


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", ["kind_heads", "rows_at_keys"])
async def test_a_plain_read_reads_a_shadow_row_merged_beside_the_target(
    name: str,
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why a read under the plain filter holds its figures back in an org that may hold a
    labelled row: the table sorts by namespace name, and here the shadow sorts right after
    the target, so once every row is in one merged part, the shadow's first row shares a
    granule with the target's last, and a read at the target's key reads it too, though
    the row sits at another key and the filter names no shadow. The answer is the same."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope_of(PLAIN)
    org_labels(True)
    ch = RecordingCH(strict=False)
    work = request_work.RequestWork()
    with request_work.bind(work):
        await SERVED[name](ch)
    assert work.store_parts_withheld
    (call,) = ch.calls
    served = _memory("memory", NS, 0, "shared", 1)
    hidden = _memory("memory", SHADOW, 2, HIDDEN, 2, key="zz")
    answers, read_rows = {}, {}
    for case, rows in {"alone": [served], "beside a hidden row": [served, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            answer, read_rows[case] = rows_read(
                call.sql,
                call.params,
                path=Path(path),
                setup=[ddl("memory"), *rows, "OPTIMIZE TABLE loom.memory FINAL"],
            )
        # each world inserts at its own clock time
        answers[case] = [{k: v for k, v in r.items() if k != "created_at"} for r in answer]
    assert answers["alone"] and answers["alone"] == answers["beside a hidden row"]
    assert read_rows["beside a hidden row"] > read_rows["alone"], read_rows
