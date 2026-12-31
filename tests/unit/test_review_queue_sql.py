"""decision.review_queue's waiting page (S-Q1, `review_queue.queue_keys_sql`) on
clickhouse-local against the real `loom.decision_sources`, `loom.decision_proposals`,
`loom.decision_rederivations`, `loom.memory` and `loom.discussion_turns`: a decision
whose newest live edge supports a pending proposed revision is selected, filtered and
counted by its own source, the one that speaks for it, under the unconfirmed and the
proposed revision kinds alike; one with no other live edge is still listed by the
proposal's.

A defect these fail on: a page that keeps or drops such a decision by the proposal's
edge, so `has_check_flags` and `participant_mine` judge a source the served row never
shows. A version stated again lists a row of the namespace's derived shadow the request's
label condition admits, as the worklist counts it; an owner who left never lists one,
since decision.review corrects no decision stored there.
Skips without the `clickhouse` binary."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.memory.store import decision_reviews
from server.memory.store import review_queue as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "o", "ns"
NAMES = "(namespace = {ls_t0:String})"
KEYS = "namespace = {ns:String}"
# `loom.memory` with the history its view keeps, which a shadow row's review records are
# tested against.
MEMORY = (ddl("memory"), ddl("memory_versions"), view("memory_versions_mv"))
TABLES = (
    ddl("decision_sources"),
    ddl("decision_proposals"),
    ddl("decision_rederivations"),
    *MEMORY,
    ddl("discussion_turns"),
)
FLAGGED = '[{"field": "number", "value": "Friday"}]'


def _history(reads: label_scope.LabelScope, params: dict[str, Any]) -> str:
    """The condition `reads` renders over the history, as `review_queue.queue_keys` binds it."""
    return label_scope.namespaces_sql(reads, params, prefix="lh", table="loom.memory_versions")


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
    sql = store.queue_keys_sql(f, NAMES, KEYS, history_names=NAMES, after=False, params=params)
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


SHADOW = naming.shadow_of(NS)
READ_SET = 7
OWNER = "decision:owner:k-ana"
# The record of a writer's decision:9, kept in the namespace, which a narrowing stated
# again.
RESTATED = [
    ddl("memory_records"),
    "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name,"
    " memory_key, identity_agent, status, version) VALUES"
    f" ('{_id(90)}', '{ORG}', '{NS}', '{_id(91)}', 'decision', 'decision:9', 'writer',"
    " 'active', 1)",
    "INSERT INTO loom.decision_rederivations (org, namespace, agent, memory_key, record_id,"
    " removal_id, cause, due_at, state, on_fail, next_at, version) VALUES"
    f" ('{ORG}', '{NS}', 'writer', 'decision:9', '{_id(90)}', 'r', 'removed', now64(3),"
    " 'done', 'move', now64(3), 1)",
]
# That decision's row, which a labelled write stored in the shadow, its owner tag carried.
SHADOW_SETUP = [
    *TABLES,
    *RESTATED,
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, version, memory_id, status, tags, label_set_id, input_namespaces)"
    f" VALUES ('{ORG}', '{SHADOW}', 'writer', '-', '-', 'decision:9', 'decision',"
    f" 'Decided.', 1, '{_id(9)}', 'active', ['{OWNER}'], {READ_SET}, ['r1#0'])",
]


def _shadow_page(
    kind: str,
    reads: label_scope.LabelScope,
    setup: list[str] = SHADOW_SETUP,
    *,
    caller: str = "",
    **over: Any,
) -> list[tuple[str, str, list[str]]]:
    f = store.QueueFilters(origins=("recorded",), since=None, kinds=(kind,), **over)
    params = store.queue_keys_params(ORG, NS, f, aliases=(), caller=caller, after=None, limit=10)
    names = label_scope.namespaces_sql(reads, params)
    key_names = label_scope.key_sql(reads, params)
    history = _history(reads, params)
    sql = store.queue_keys_sql(
        f, names, key_names, history_names=history, after=False, params=params, owner_tags=[OWNER]
    )
    return [(r["mid"], r["item_time"], list(r["kinds"])) for r in run(setup, sql, params)]


READS = label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (READ_SET,)})


# `owner_unadmitted` is read on a collection's mirror alone (`_unadmitted_leg`), a reserved
# name whose derived shadow the label loader never reads: its arm's statement is checked in
# tests/unit/test_review_queue_kinds.py.
def test_a_decision_row_in_the_shadow_the_request_reads_is_listed() -> None:
    """Fails when a kind read from decision rows keeps only the namespace's own rows
    beside the label condition, which lets in the shadow's rows the request reads: the
    queue misses a decision the worklist counts."""
    (listed,) = _shadow_page("returned", READS)
    assert (listed[0], listed[2]) == (_id(9), ["returned"])
    # A request that reads no set of the shadow lists nothing.
    assert _shadow_page("returned", label_scope.LabelScope(targets=(NS,))) == []


def _owned(namespace: str, n: int, said: str, label_set: int) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status, tags, valid_at, label_set_id)"
        f" VALUES ('{ORG}', '{namespace}', 'writer', '-', '-', 'decision:9', 'decision',"
        f" 'Decided.', {n}, '{_id(n)}', 'active', ['{OWNER}'], '{said}', {label_set})"
    )


# The namespace and its shadow each hold a live row of one decision's identity, as a
# labelled write leaves them when retiring the other version fails; the request reads both.
BOTH_NAMES = [
    *TABLES,
    _owned(NS, 31, "2026-01-02 00:00:00", 0),
    _owned(SHADOW, 32, "2026-01-05 00:00:00", READ_SET),
]


def test_each_row_of_an_identity_live_under_both_names_is_listed_at_its_own_time() -> None:
    """Fails when a kind read from a decision row pairs with every row of its identity, so
    each row is listed at whichever row's time the grouping meets first, and the order and
    the cursor move between reads."""
    assert _shadow_page("returned", READS, [*BOTH_NAMES, *RESTATED]) == [
        (_id(32), "2026-01-05 00:00:00.000", ["returned"]),
        (_id(31), "2026-01-02 00:00:00.000", ["returned"]),
    ]


def test_a_decision_row_in_the_shadow_never_waits_for_a_new_owner() -> None:
    """A decision whose owner left, stored in the shadow under a set the request reads.
    Fails when the owner_inactive arm, whose predicate the worklist count shares
    (`open_owned_sql`), lists the shadow's row: decision.review corrects no decision
    stored there, so the row would wait for an action no reviewer can take. The row of the
    namespace is listed."""
    assert _shadow_page("owner_inactive", READS) == []
    assert _shadow_page("owner_inactive", READS, BOTH_NAMES) == [
        (_id(31), "2026-01-02 00:00:00.000", ["owner_inactive"])
    ]


CY = "human:cy@acme.com"


def _review(
    action: str, actor: str = CY, *, n: int = 9, namespace: str = SHADOW, version: int = 1
) -> str:
    """A review of decision `n`, recorded under `namespace` on its row's `version`: the
    shadow's decision's under the shadow, as decision.review records it under the name its
    row is stored in."""
    return (
        "INSERT INTO loom.decision_reviews (org, namespace, memory_id, at, review_id, agent,"
        " memory_key, action, via, actor, reviewed_version) VALUES"
        f" ('{ORG}', '{namespace}', '{_id(n)}', now64(3), 'r-{action}-{n}', 'writer',"
        f" 'decision:{n}', '{action}', 'decision.review', '{actor}', {version})"
    )


# An earlier version of decision 9 in the shadow's history, under a set the request does not
# read: a record made on it, or one an older build stored with no version, counts for no row.
UNREAD_VERSION = 5
HIDDEN_VERSION = (
    "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_id, memory_type, value, version, label_set_id, input_namespaces) VALUES"
    f" ('{ORG}', '{SHADOW}', 'writer', '-', '-', 'decision:9', '{_id(9)}', 'decision',"
    f" 'Decided.', {UNREAD_VERSION}, {READ_SET + 1}, ['r1#0'])"
)


@pytest.mark.parametrize(
    ("action", "filters"),
    [("needs_evidence", {"needs_evidence": True}), ("confirm", {"participant_mine": True})],
    ids=["needs_evidence", "participant_mine"],
)
def test_a_review_recorded_under_the_shadow_meets_its_filter(
    action: str, filters: dict[str, Any]
) -> None:
    """Fails when the review records a filter reads are those of the namespace alone: a
    steward's request for evidence, or the caller's confirmation, of a decision the request
    reads in the shadow is recorded under the shadow, and the filter drops the decision.
    Fails too when a record under another name than the row's counts for the row: every
    other reader of the records takes a record for the row stored under its name."""
    setup = [*SHADOW_SETUP, ddl("decision_reviews")]
    assert _shadow_page("returned", READS, setup, caller=CY, **filters) == []
    elsewhere = [*setup, _review(action, namespace=NS)]
    assert _shadow_page("returned", READS, elsewhere, caller=CY, **filters) == []
    (listed,) = _shadow_page("returned", READS, [*setup, _review(action)], caller=CY, **filters)
    assert listed[0] == _id(9)


@pytest.mark.parametrize("version", [UNREAD_VERSION, 0], ids=["unread_version", "older_build"])
@pytest.mark.parametrize(
    ("action", "filters"),
    [("needs_evidence", {"needs_evidence": True}), ("confirm", {"participant_mine": True})],
    ids=["needs_evidence", "participant_mine"],
)
def test_a_shadow_record_of_a_version_the_request_does_not_read_meets_no_filter(
    action: str, filters: dict[str, Any], version: int
) -> None:
    """A steward's request for evidence, or the caller's confirmation, of the shadow's
    decision made on a version of its row the request does not read, or stored by an older
    build with no version. Fails when the page counts every record of the row's name and
    id, which lists and counts the decision under the filter by a record no read of it
    folds."""
    setup = [*SHADOW_SETUP, HIDDEN_VERSION, ddl("decision_reviews")]
    hidden = [*setup, _review(action, version=version)]
    assert _shadow_page("returned", READS, hidden, caller=CY, **filters) == []


def _withdraw(version: int) -> str:
    """The caller's withdraw of their confirm of the shadow's decision 9 (`_review`), made
    on `version` of its row."""
    return (
        "INSERT INTO loom.decision_reviews (org, namespace, memory_id, at, review_id, agent,"
        " memory_key, action, via, actor, withdraws, reviewed_version) VALUES"
        f" ('{ORG}', '{SHADOW}', '{_id(9)}', now64(3), 'r-withdraw-9', 'writer',"
        f" 'decision:9', 'withdraw', 'decision.review', '{CY}', 'r-confirm-9', {version})"
    )


@pytest.mark.parametrize("version", [UNREAD_VERSION, 0], ids=["unread_version", "older_build"])
def test_a_withdraw_of_a_version_the_request_does_not_read_takes_back_no_confirmation(
    version: int,
) -> None:
    """The caller's confirm of the shadow's decision on version 1, which the request reads,
    and their withdraw of it made on a version the request does not read, or stored by an
    older build with no version. Fails when the page counts every withdraw of the row's
    name and id: the caller's filter drops a decision whose every read folds the confirm
    as standing. A withdraw made on version 1 takes the confirmation back."""
    setup = [*SHADOW_SETUP, HIDDEN_VERSION, ddl("decision_reviews"), _review("confirm")]
    mine = {"caller": CY, "participant_mine": True}
    (listed,) = _shadow_page("returned", READS, [*setup, _withdraw(version)], **mine)
    assert listed[0] == _id(9)
    assert _shadow_page("returned", READS, [*setup, _withdraw(1)], **mine) == []


def test_a_record_is_counted_by_the_versions_of_its_own_row_key() -> None:
    """The caller's confirm of the shadow's decision 9, made on version 5 of its row, which
    the request does not read, while another row key of the same id (a person's own kept
    version) holds a version 5 the request reads, on which the caller left a request for
    evidence. Fails when a record is matched on its name, id and version alone: the
    confirm counts by the other row key's version, and the caller's filter lists the
    decision by a record no read of its row folds."""
    other = (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_id, memory_type, value, version, label_set_id, input_namespaces)"
        f" VALUES ('{ORG}', '{SHADOW}', 'writer', 'ana', '-', 'decision:9', '{_id(9)}',"
        f" 'decision', 'Decided.', {UNREAD_VERSION}, {READ_SET}, ['r1#0'])"
    )
    asked = (
        "INSERT INTO loom.decision_reviews (org, namespace, memory_id, at, review_id, agent,"
        " user_id, memory_key, action, via, actor, reviewed_version) VALUES"
        f" ('{ORG}', '{SHADOW}', '{_id(9)}', now64(3), 'r-asked', 'writer', 'ana',"
        f" 'decision:9', 'needs_evidence', 'decision.review', '{CY}', {UNREAD_VERSION})"
    )
    setup = [*SHADOW_SETUP, HIDDEN_VERSION, other, ddl("decision_reviews"), asked]
    hidden = [*setup, _review("confirm", version=UNREAD_VERSION)]
    assert _shadow_page("returned", READS, hidden, caller=CY, participant_mine=True) == []


def _rejected(n: int, namespace: str, label_set: int = 0, removed: tuple[str, ...] = ()) -> str:
    """Decision `n`'s row, which a person marked wrong."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status, label_set_id, reach_removed) VALUES"
        f" ('{ORG}', '{namespace}', 'writer', '-', '-', 'decision:{n}', 'decision',"
        f" 'Decided.', 1, '{_id(n)}', 'rejected', {label_set}, {list(removed)})"
    )


def test_the_marked_view_lists_and_counts_the_marks_of_the_rows_the_request_reads() -> None:
    """Fails when the marked view reads the reject records of the namespace alone, so a mark
    of a decision the request reads in the shadow, recorded under the shadow, is missed; or
    when it lists or counts in `total` a mark whose rejected row the request's label
    condition leaves out: a row of the shadow under a set the request does not read, or a
    row of the namespace that carries a removal the request does not hold. Fails too when
    a mark recorded under another name than its row's counts for the row."""
    setup = [
        ddl("decision_reviews"),
        ddl("decision_rederivations"),
        *MEMORY,
        _rejected(9, SHADOW, READ_SET),
        _review("reject"),
        _rejected(10, SHADOW, READ_SET + 1),
        _review("reject", n=10),
        _rejected(11, NS, removed=("doc-b2",)),
        _review("reject", n=11, namespace=NS),
        _rejected(12, NS),
        _review("reject", n=12),
    ]

    def marked(reads: label_scope.LabelScope) -> tuple[list[str], int]:
        params: dict[str, Any] = {"org": ORG, "ns": NS, "shadow": SHADOW, "limit_plus_one": 11}
        names = label_scope.namespaces_sql(reads, params)
        key_names = label_scope.key_sql(reads, params)
        history = _history(reads, params)
        sql = store.marked_keys_sql(
            names, key_names, history_names=history, memory_key=False, after=False
        )
        rows = run(setup, sql, params)
        return sorted(r["mid"] for r in rows), int(rows[0]["total"]) if rows else 0

    assert marked(READS) == ([_id(9), _id(11)], 2)
    unheld = label_scope.LabelScope(
        targets=(NS,), shadows={SHADOW: (READ_SET,)}, unheld={NS: ("doc-b2",)}
    )
    assert marked(unheld) == ([_id(9)], 1)
    assert marked(label_scope.LabelScope(targets=(NS,))) == ([_id(11)], 1)


def _marked(setup: list[str]) -> tuple[list[str], int]:
    """The marked view's ids and `total` for a request that reads set 7 of the shadow."""
    params: dict[str, Any] = {"org": ORG, "ns": NS, "shadow": SHADOW, "limit_plus_one": 11}
    names = label_scope.namespaces_sql(READS, params)
    key_names = label_scope.key_sql(READS, params)
    history = _history(READS, params)
    sql = store.marked_keys_sql(
        names, key_names, history_names=history, memory_key=False, after=False
    )
    rows = run(setup, sql, params)
    return sorted(r["mid"] for r in rows), int(rows[0]["total"]) if rows else 0


@pytest.mark.parametrize("version", [UNREAD_VERSION, 0], ids=["unread_version", "older_build"])
def test_the_marked_view_lists_and_counts_no_mark_of_a_version_the_request_does_not_read(
    version: int,
) -> None:
    """The shadow's decision 9, rejected at version 1 under a set the request reads, whose
    only mark was made on a version of its row the request does not read, or stored by an
    older build with no version. Fails when the view lists and counts in `total` every
    reject record of the row's name and id: decision.review and every read of the decision
    serve it with no `marked_wrong`. A mark made on version 1 is listed."""
    setup = [
        ddl("decision_reviews"),
        ddl("decision_rederivations"),
        *MEMORY,
        _rejected(9, SHADOW, READ_SET),
        HIDDEN_VERSION,
    ]
    assert _marked([*setup, _review("reject", version=version)]) == ([], 0)
    assert _marked([*setup, _review("reject")]) == ([_id(9)], 1)


PERSON = "ben@acme.com"


def _version(n: int, namespace: str, user: str, status: str, said: str, **over: Any) -> str:
    """A version of decision `n` stored under `namespace` for `user`: with a kept entry in
    its label (`kept`), its person's kept version, which keeps the decision's id beside
    the shared one."""
    entries = [label_scope.kept_entry(user)] if over.get("kept") else []
    tags = list(over.get("tags", ()))
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status, tags, valid_at, label_set_id,"
        " input_namespaces) VALUES"
        f" ('{ORG}', '{namespace}', 'writer', '{user}', '-', 'decision:{n}', 'decision',"
        f" 'Decided.', 1, '{_id(n)}', '{status}', {tags}, '{said}',"
        f" {READ_SET if namespace == SHADOW else 0}, {entries})"
    )


def test_a_persons_kept_version_of_a_decision_is_never_listed() -> None:
    """Fails when a kind read from decision rows lists a person's kept version: the queue
    would list a decision whose shared version waits for no reviewer, at the kept
    version's time, under the decision's id. The request reads the kept version's set."""
    kept = _version(41, SHADOW, PERSON, "active", "2026-01-05 00:00:00", kept=True, tags=[OWNER])
    unowned = _version(41, NS, "-", "active", "2026-01-02 00:00:00")
    assert _shadow_page("owner_inactive", READS, [*TABLES, unowned, kept]) == []
    owned = _version(41, NS, "-", "active", "2026-01-02 00:00:00", tags=[OWNER])
    assert _shadow_page("owner_inactive", READS, [*TABLES, owned, kept]) == [
        (_id(41), "2026-01-02 00:00:00.000", ["owner_inactive"])
    ]


def _mark(n: int, user: str, at: str) -> str:
    """A reject record of decision `n`'s version stored in the shadow for `user`."""
    return (
        "INSERT INTO loom.decision_reviews (org, namespace, memory_id, at, review_id, agent,"
        " user_id, memory_key, action, via, actor, reviewed_version) VALUES"
        f" ('{ORG}', '{SHADOW}', '{_id(n)}', '{at}', 'r-{user}-{n}', 'writer', '{user}',"
        f" 'decision:{n}', 'reject', 'decision.review', '{CY}', 1)"
    )


def test_a_mark_is_placed_by_the_record_of_its_own_row() -> None:
    """The shared version of decision 42 and its person's kept version, which keeps its
    id, are both rejected in the shadow, each with a reject record of its own identity.
    Fails when a record pairs with any rejected row of its name and id, so the kept
    version's newer mark moves the shared decision in the view, or when the kept version
    alone lists a mark."""
    tables = [ddl("decision_reviews"), ddl("decision_rederivations"), *MEMORY]
    kept = [
        _version(42, SHADOW, PERSON, "rejected", "2026-01-01 00:00:00", kept=True),
        _mark(42, PERSON, "2026-01-05 00:00:00"),
    ]
    shared = [
        _version(42, SHADOW, "-", "rejected", "2026-01-01 00:00:00"),
        _mark(42, "-", "2026-01-02 00:00:00"),
    ]

    def marks(setup: list[str]) -> list[tuple[str, str]]:
        params: dict[str, Any] = {"org": ORG, "ns": NS, "shadow": SHADOW, "limit_plus_one": 11}
        names = label_scope.namespaces_sql(READS, params)
        key_names = label_scope.key_sql(READS, params)
        history = _history(READS, params)
        sql = store.marked_keys_sql(
            names, key_names, history_names=history, memory_key=False, after=False
        )
        return [(r["mid"], r["marked_at"]) for r in run(setup, sql, params)]

    assert marks([*tables, *shared, *kept]) == [(_id(42), "2026-01-02 00:00:00.000")]
    assert marks([*tables, *kept]) == []


# Decision 9 of the shadow, its head at version 5 under the set the request reads, and its
# version 4, which the caller wrote under a set the request reads on its own rows alone.
OWN_SET, OWN_VERSION, HEAD_VERSION = READ_SET + 2, 4, 5
OWN_ROWS = label_scope.LabelScope(
    targets=(NS,),
    shadows={SHADOW: (READ_SET,)},
    own_only={SHADOW: frozenset({OWN_SET})},
    own_actor=CY,
)


def _shadow_versions(status: str) -> list[str]:
    """Decision 9's head in the shadow at `HEAD_VERSION`, with `status`, and the caller's own
    version `OWN_VERSION` in its history."""
    return [
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status, tags, label_set_id,"
        f" input_namespaces) VALUES ('{ORG}', '{SHADOW}', 'writer', '-', '-', 'decision:9',"
        f" 'decision', 'Decided.', {HEAD_VERSION}, '{_id(9)}', '{status}', ['{OWNER}'],"
        f" {READ_SET}, ['r1#0'])",
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_id, memory_type, value, version, label_set_id, input_namespaces,"
        f" actor) VALUES ('{ORG}', '{SHADOW}', 'writer', '-', '-', 'decision:9', '{_id(9)}',"
        f" 'decision', 'Decided.', {OWN_VERSION}, {OWN_SET}, ['r1#0'], '{CY}')",
    ]


def _reads(monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return dataclasses.replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


async def _folded(ch: KeptCH) -> list[str]:
    """The review ids `decision_reviews.records_of` folds for decision 9 served at its head."""
    apart = decision_reviews.Apart(SHADOW, "writer", "-", "-", "decision:9", _id(9), HEAD_VERSION)
    read = await decision_reviews.records_of(ORG, [(SHADOW, _id(9))], apart=[apart], ch=ch)
    return [r.review_id for r in read.by_id.get(_id(9), [])]


@pytest.mark.parametrize(
    ("action", "filters"),
    [("needs_evidence", {"needs_evidence": True}), ("confirm", {"participant_mine": True})],
    ids=["needs_evidence", "participant_mine"],
)
async def test_a_record_on_the_readers_own_version_is_counted_as_the_answer_folds_it(
    action: str, filters: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A steward's request for evidence, or the caller's confirmation, made on the caller's
    own version of the shadow's decision under a set the request reads on its own rows
    alone, while the head is under a set it reads in full. The answer folds the record
    (`decision_reviews.records_of`), so the page lists the decision under its filter and
    counts it in `total`. Fails when the page renders the history condition with no table,
    which has no own-row term, so the row shows a confirmation or a request for evidence
    that its filter and its count leave out. A request that reads no set on its own rows
    neither folds the record nor lists or counts the decision."""
    ch = KeptCH(
        tmp_path,
        *TABLES,
        *RESTATED,
        *_shadow_versions("active"),
        ddl("decision_reviews"),
        _review(action, version=OWN_VERSION),
    )
    f = store.QueueFilters(origins=("recorded",), since=None, kinds=("returned",), **filters)
    seen = {}
    for name, scope in {"own rows": OWN_ROWS, "no own rows": READS}.items():
        _reads(monkeypatch, scope)
        page = await store.queue_keys(
            ORG, NS, f, aliases=(), caller=CY, after=None, limit=10, ch=ch
        )
        seen[name] = (await _folded(ch), [k.memory_id for k in page.rows], page.total)
    assert seen == {
        "own rows": ([f"r-{action}-9"], [_id(9)], 1),
        "no own rows": ([], [], 0),
    }


async def test_a_mark_on_the_readers_own_version_is_listed_as_the_answer_folds_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The caller's mark of the shadow's decision, rejected at its head under a set the
    request reads in full, made on the caller's own version under a set the request reads
    on its own rows alone. Fails when the marked view renders the history condition with no
    table: the answer folds the mark, and the view neither lists nor counts it. A request
    that reads no set on its own rows does neither."""
    ch = KeptCH(
        tmp_path,
        ddl("decision_reviews"),
        ddl("decision_rederivations"),
        *MEMORY,
        *_shadow_versions("rejected"),
        _review("reject", version=OWN_VERSION),
    )
    seen = {}
    for name, scope in {"own rows": OWN_ROWS, "no own rows": READS}.items():
        _reads(monkeypatch, scope)
        page = await store.marked_keys(ORG, NS, memory_key="", after=None, limit=10, ch=ch)
        seen[name] = (await _folded(ch), [m.memory_id for m in page.rows], page.total)
    assert seen == {
        "own rows": (["r-reject-9"], [_id(9)], 1),
        "no own rows": ([], [], 0),
    }


def _on_kept(action: str, withdraws: str = "") -> str:
    """The caller's review of the person's kept version of decision 9, made on its version
    1 and recorded at its own row key, which keeps the decision's id: a withdraw names the
    record it takes back, which can be one of the shared row's."""
    return (
        "INSERT INTO loom.decision_reviews (org, namespace, memory_id, at, review_id, agent,"
        " user_id, memory_key, action, via, actor, withdraws, reviewed_version) VALUES"
        f" ('{ORG}', '{SHADOW}', '{_id(9)}', now64(3), 'r-kept-{action}', 'writer',"
        f" '{PERSON}', 'decision:9', '{action}', 'decision.review', '{CY}', '{withdraws}', 1)"
    )


@pytest.mark.parametrize("action", ["needs_evidence", "confirm"])
async def test_a_record_at_another_row_key_of_the_id_counts_for_no_listed_row(
    action: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The shadow's shared decision 9 and a person's kept version of it, which keeps its id
    at the person's own row key, both under the set the request reads, with a steward's
    request for evidence or the caller's confirmation made on the kept version. The answer
    folds that record for the kept version alone, so the shared row's page is the one it
    has with no record: no filter lists it, and neither `total` nor `participant_items`
    counts it. The same review made on the shared row is folded, listed and counted, and a
    withdraw of it stored at the kept version's key, which the shared row's answer does not
    fold, takes nothing back there. Fails when the page matches a record to the row it
    lists by name and id alone."""
    _reads(monkeypatch, READS)
    kept = _version(9, SHADOW, PERSON, "active", "2026-01-01 00:00:00", kept=True)
    base = [*SHADOW_SETUP, kept, ddl("decision_reviews")]
    setups = {
        "none": base,
        "on the kept version": [*base, _on_kept(action)],
        "on the shared row": [*base, _review(action)],
        "withdrawn at the kept version's key": [
            *base,
            _review(action),
            _on_kept("withdraw", withdraws=f"r-{action}-9"),
        ],
    }
    views = {
        "evidence": {"needs_evidence": True},
        "mine": {"participant_mine": True},
        "all": {},
    }
    seen = {}
    for name, setup in setups.items():
        ch = KeptCH(tmp_path / name.replace(" ", "-"), *setup)
        apart = decision_reviews.Apart(SHADOW, "writer", "-", "-", "decision:9", _id(9), 1)
        read = await decision_reviews.records_of(ORG, [(SHADOW, _id(9))], apart=[apart], ch=ch)
        pages = {}
        for view_name, filters in views.items():
            f = store.QueueFilters(
                origins=("recorded",), since=None, kinds=("returned",), **filters
            )
            page = await store.queue_keys(
                ORG, NS, f, aliases=(), caller=CY, after=None, limit=10, ch=ch
            )
            pages[view_name] = (
                [k.memory_id for k in page.rows],
                page.total,
                page.participant_items,
            )
        seen[name] = ([r.review_id for r in read.by_id.get(_id(9), [])], pages)
    unreviewed = ([], {"evidence": ([], 0, 0), "mine": ([], 0, 0), "all": ([_id(9)], 1, 0)})
    evidence = action == "needs_evidence"
    reviewed = (
        [f"r-{action}-9"],
        {
            "evidence": ([_id(9)], 1, 0) if evidence else ([], 0, 0),
            "mine": ([], 0, 0) if evidence else ([_id(9)], 1, 1),
            "all": ([_id(9)], 1, 0 if evidence else 1),
        },
    )
    assert seen == {
        "none": unreviewed,
        "on the kept version": unreviewed,
        "on the shared row": reviewed,
        "withdrawn at the kept version's key": reviewed,
    }
