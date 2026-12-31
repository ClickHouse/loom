"""decision.review_queue's waiting page (S-Q1, `review_queue.queue_keys_sql`) on
clickhouse-local against the real `loom.decision_sources`, `loom.decision_proposals`,
`loom.decision_rederivations`, `loom.memory` and `loom.discussion_turns`: a decision
whose newest live edge supports a pending proposed revision is selected, filtered and
counted by its own source, the one that speaks for it, under the unconfirmed and the
proposed revision kinds alike; one with no other live edge is still listed by the
proposal's; and the `owner_inactive` kind lists and counts the open decisions of an owner
who left that are not `high`.

A defect these fail on: a page that keeps or drops such a decision by the proposal's
edge, so `has_check_flags` and `participant_mine` judge a source the served row never
shows. Skips without the `clickhouse` binary."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.store import review_queue as store
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "ns"
NAMES = "(namespace = {ls_t0:String})"
TABLES = (
    ddl("decision_sources"),
    ddl("decision_proposals"),
    ddl("decision_rederivations"),
    ddl("memory"),
    ddl("discussion_turns"),
)
FLAGGED = '[{"field": "number", "value": "Friday"}]'


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _head(n: int) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status) VALUES"
        f" ('{ORG}', '{NS}', 'loom-decisions', '-', '-', 'decision:{n}', 'decision',"
        f" 'Decided.', 1, '{_id(n)}', 'active')"
    )


def _edge(
    n: int,
    uri: str,
    origin: str,
    days: int,
    record_id: str,
    *,
    flags: str = "[]",
    speaker_keys: tuple[str, ...] = (),
) -> str:
    return (
        "INSERT INTO loom.decision_sources (org, namespace, agent, memory_key, doc_namespace,"
        " source_uri, memory_id, origin, item_type, item_time, check_flags, state,"
        " speaker_keys, record_ids, version) VALUES"
        f" ('{ORG}', '{NS}', 'loom-decisions', 'decision:{n}', '{NS}', '{uri}', '{_id(n)}',"
        f" '{origin}', 'meeting_transcript', now64(3) - INTERVAL {days} DAY, '{flags}', 'live',"
        f" {list(speaker_keys)}, ['{record_id}'], 1)"
    )


def _proposal(n: int, proposal_id: str, uri: str, days: int) -> str:
    return (
        "INSERT INTO loom.decision_proposals (org, namespace, agent, memory_key, proposal_id,"
        " said_at, doc_namespace, source_uri, state) VALUES"
        f" ('{ORG}', '{NS}', 'loom-decisions', 'decision:{n}', '{proposal_id}',"
        f" now64(3) - INTERVAL {days} DAY, '{NS}', '{uri}', 'pending')"
    )


# Decision 1: a flagged meeting the caller spoke in states it, and a later chat holds a
# pending proposal to change it. Decision 2: only the proposal's chat edge is live, and
# its proposal is the newer one, so both kinds page decision 2 first.
SETUP = [
    *TABLES,
    _head(1),
    _edge(1, "zoom://m1", "meeting", 3, "rec-1", flags=FLAGGED, speaker_keys=("k-ana",)),
    _edge(1, "slack://c1", "chat", 2, "p-1"),
    _proposal(1, "p-1", "slack://c1", 2),
    _head(2),
    _edge(2, "slack://c2", "chat", 1, "p-2"),
    _proposal(2, "p-2", "slack://c2", 1),
]


def _page(kind: str, **over: Any) -> list[tuple[str, str]]:
    f = store.QueueFilters(origins=("meeting", "chat"), since=None, kinds=(kind,), **over)
    params = store.queue_keys_params(
        ORG, NS, f, aliases=(), caller="", after=None, limit=10, person_keys=("k-ana",)
    )
    params["ls_t0"] = NS
    sql = store.queue_keys_sql(f, NAMES, after=False, params=params)
    return [(r["memory_key"], r["source_uri"]) for r in run(SETUP, sql, params)]


@pytest.mark.parametrize("kind", ["unconfirmed", "proposed_revision"])
def test_a_decision_is_paged_by_its_own_source_never_its_proposals(kind: str) -> None:
    """Fails when the page lists, flags or counts as the caller's a decision by the edge
    of a pending proposal while its own source is live, or drops one whose only live edge
    is the proposal's."""
    own = ("decision:1", "zoom://m1")
    assert _page(kind) == [("decision:2", "slack://c2"), own]
    assert _page(kind, has_check_flags=True) == [own]
    assert _page(kind, has_check_flags=False) == [("decision:2", "slack://c2")]
    assert _page(kind, participant_mine=True) == [own]


def _owned(n: int, tag: str, sensitivity: str) -> str:
    """An open decision a person recorded, owned by the person `tag` names."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status, tags, sensitivity) VALUES"
        f" ('{ORG}', '{NS}', 'planner', '-', '-', 'decision:{n}', 'decision', 'Decided.', 1,"
        f" '{_id(n)}', 'active', ['decision', '{tag}'], '{sensitivity}')"
    )


def test_an_owner_who_left_lists_and_counts_no_high_decision() -> None:
    """Two open decisions of one owner who left, one of them `high`. Fails when the
    `owner_inactive` page lists the `high` one or its `total` counts it: the kind takes
    the decisions the worklist entry of that owner counts."""
    tag = "decision:owner:k-left"
    setup = [*TABLES, _owned(3, tag, ""), _owned(4, tag, "high")]
    f = store.QueueFilters(origins=("recorded",), since=None, kinds=("owner_inactive",))
    params = store.queue_keys_params(ORG, NS, f, aliases=(), caller="", after=None, limit=10)
    params["ls_t0"] = NS
    sql = store.queue_keys_sql(f, NAMES, after=False, params=params, owner_tags=[tag])
    listed = [(r["memory_key"], int(r["total"])) for r in run(setup, sql, params)]
    assert listed == [("decision:3", 1)]
