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
shows. A version stated again lists a row of the namespace's derived shadow the request's
label condition admits, as the worklist counts it; an owner who left never lists one,
since decision.review corrects no decision stored there.
Skips without the `clickhouse` binary."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.memory.store import review_queue as store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run, view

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
    sql = store.queue_keys_sql(f, NAMES, KEYS, after=False, params=params)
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
    sql = store.queue_keys_sql(f, names, key_names, after=False, params=params, owner_tags=[OWNER])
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


ENTRY = "finance#1:everyone"
# The writer's active record of decision:9 in the namespace, written with no removal, whose
# owner a person has yet to confirm.
LEAD = [
    ddl("memory_record_fields"),
    "INSERT INTO loom.memory_record_fields (org, namespace, schema_name, record_id, field_name,"
    " field_type, value_string) VALUES"
    f" ('{ORG}', '{NS}', 'decision', '{_id(90)}', 'owner_basis', 'string', 'asserted')",
]


def _writer_row(namespace: str, n: int, version: int, *, set_id: int = 0, removed: str = "") -> str:
    """A version of the writer's decision:9 under `namespace`, row id `n`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status, label_set_id, reach_removed,"
        f" input_namespaces) VALUES ('{ORG}', '{namespace}', 'writer', '-', '-', 'decision:9',"
        f" 'decision', 'Decided.', {version}, '{_id(n)}', 'active', {set_id},"
        f" {[removed] if removed else []}, ['r1#0'])"
    )


# The namespace and its shadow each hold a live row of the writer's decision:9, as a labelled
# write leaves them when retiring the other version fails. The namespace's row took the
# removal after its record (`RESTATED`, `LEAD`) was written; the shadow's row carries a set
# the request reads.
REMOVED_SINCE = [
    *TABLES,
    *RESTATED,
    *LEAD,
    _writer_row(NS, 31, 1),
    _writer_row(NS, 31, 2, removed=ENTRY),
    _writer_row(SHADOW, 32, 1, set_id=READ_SET),
]
# That world without the namespace's row and the record written as its copy.
WITHOUT_HIDDEN = [
    *TABLES,
    ddl("memory_records"),
    ddl("memory_record_fields"),
    _writer_row(SHADOW, 32, 1, set_id=READ_SET),
]


async def _record_kinds(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    unheld: tuple[str, ...],
    setup: list[str],
    *,
    key: str = "",
) -> tuple[list[tuple[str, list[str]]], int]:
    """The rows and `total` of `kind`'s key page, at the one key `key` when it names one,
    for a request that reads set 7 of the shadow and does not hold `unheld`
    (`store.queue_keys`)."""

    async def scope_of(org: str, targets: Any) -> label_scope.LabelScope:
        unread = {NS: unheld} if unheld else {}
        return label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (READ_SET,)}, unheld=unread)

    monkeypatch.setattr(label_scope, "scope", scope_of)
    f = store.QueueFilters(origins=("recorded",), since=None, kinds=(kind,), memory_key=key)
    page = await store.queue_keys(ORG, NS, f, aliases=(), after=None, limit=10, ch=LocalCH(*setup))
    return sorted((k.memory_id, list(k.kinds)) for k in page.rows), page.total


@pytest.mark.parametrize("key", ["", "decision:9"], ids=["any key", "at its key"])
@pytest.mark.parametrize("kind", ["people_lead", "returned"])
async def test_a_record_whose_writer_row_the_request_does_not_read_lists_no_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str, key: str
) -> None:
    """Fails while the page judges the active record a kind is read from by its own label
    alone: the record pairs with the shadow's row of its writer's identity, which the
    request reads, so the page lists and counts that row as waiting by a record whose
    writer's row the request does not read, which the handler's read of the active records
    leaves out (`records.active_decision_records`). It answers as a world without that row
    and its record answers; a request that holds the removal lists both rows. A page at
    one key reads the writers' rows at that key alone, and answers the same."""
    hidden = await _record_kinds(monkeypatch, kind, (ENTRY,), REMOVED_SINCE, key=key)
    assert hidden == ([], 0)
    assert await _record_kinds(monkeypatch, kind, (ENTRY,), WITHOUT_HIDDEN, key=key) == hidden
    assert await _record_kinds(monkeypatch, kind, (), REMOVED_SINCE, key=key) == (
        [(_id(31), [kind]), (_id(32), [kind])],
        2,
    )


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


def _rejected(
    n: int,
    namespace: str,
    label_set: int = 0,
    removed: tuple[str, ...] = (),
    *,
    status: str = "rejected",
) -> str:
    """Decision `n`'s row, which a person marked wrong, stored `status`: `active` where
    ClickHouse's copy of it lags a Postgres head that holds the mark."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, status, label_set_id, reach_removed) VALUES"
        f" ('{ORG}', '{namespace}', 'writer', '-', '-', 'decision:{n}', 'decision',"
        f" 'Decided.', 1, '{_id(n)}', '{status}', {label_set}, {list(removed)})"
    )


# The marked view's statement under each memory authority: a copy of the Postgres heads in
# `loom.memory` pairs a mark with its row whatever status it holds (`mirrored`), and the
# request's label condition keeps the same rows under both.
AUTHORITIES = pytest.mark.parametrize("mirrored", [False, True], ids=["clickhouse", "postgres"])


@AUTHORITIES
def test_the_marked_view_lists_and_counts_the_marks_of_the_rows_the_request_reads(
    mirrored: bool,
) -> None:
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
        sql = store.marked_keys_sql(
            names, key_names, memory_key=False, after=False, mirrored=mirrored
        )
        rows = run(setup, sql, params)
        return sorted(r["mid"] for r in rows), int(rows[0]["total"]) if rows else 0

    assert marked(READS) == ([_id(9), _id(11)], 2)
    unheld = label_scope.LabelScope(
        targets=(NS,), shadows={SHADOW: (READ_SET,)}, unheld={NS: ("doc-b2",)}
    )
    assert marked(unheld) == ([_id(9)], 1)
    assert marked(label_scope.LabelScope(targets=(NS,))) == ([_id(11)], 1)


def _marked(setup: list[str], *, mirrored: bool) -> tuple[list[str], int]:
    """The marked view's ids and `total` for a request that reads set 7 of the shadow."""
    params: dict[str, Any] = {"org": ORG, "ns": NS, "shadow": SHADOW, "limit_plus_one": 11}
    names = label_scope.namespaces_sql(READS, params)
    key_names = label_scope.key_sql(READS, params)
    sql = store.marked_keys_sql(names, key_names, memory_key=False, after=False, mirrored=mirrored)
    rows = run(setup, sql, params)
    return sorted(r["mid"] for r in rows), int(rows[0]["total"]) if rows else 0


@AUTHORITIES
@pytest.mark.parametrize("version", [UNREAD_VERSION, 0], ids=["unread_version", "older_build"])
def test_the_marked_view_lists_and_counts_no_mark_of_a_version_the_request_does_not_read(
    version: int, mirrored: bool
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
    hidden = [*setup, _review("reject", version=version)]
    assert _marked(hidden, mirrored=mirrored) == ([], 0)
    assert _marked([*setup, _review("reject")], mirrored=mirrored) == ([_id(9)], 1)


# Marks of the shadow's decision 9 and the namespace's decision 11, which the request reads,
# and of the shadow's decision 10, under a set it does not read, each row still `active` in
# ClickHouse, as a copy behind the Postgres heads that hold the marks stores it.
STALE_MARKS = [
    ddl("decision_reviews"),
    ddl("decision_rederivations"),
    *MEMORY,
    _rejected(9, SHADOW, READ_SET, status="active"),
    _review("reject"),
    _rejected(10, SHADOW, READ_SET + 1, status="active"),
    _review("reject", n=10),
    _rejected(11, NS, status="active"),
    _review("reject", n=11, namespace=NS),
]


@pytest.mark.parametrize(
    ("postgres", "listed"),
    [(True, [_id(9), _id(11)]), (False, [])],
    ids=["postgres", "clickhouse"],
)
async def test_the_marked_view_pairs_a_mark_with_its_row_whatever_a_copy_of_it_says(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, listed: list[str]
) -> None:
    """Fails under the Postgres memory authority when the view keeps a mark only while
    ClickHouse's copy of its row is `rejected`: a copy behind the Postgres head leaves
    every mark out of the page and `total`, so the handler's read of the heads, which
    decides `rejected` there, never runs. Fails too when the view lists or counts the mark
    of the row under a set the request does not read, or, under the ClickHouse authority,
    whose rows are the heads, a mark of an active row."""

    async def scope_of(org: str, targets: Any) -> label_scope.LabelScope:
        return READS

    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    page = await store.marked_keys(
        ORG, NS, memory_key="", after=None, limit=10, ch=LocalCH(*STALE_MARKS)
    )
    assert (sorted(m.memory_id for m in page.rows), page.total) == (listed, len(listed))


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


@AUTHORITIES
def test_a_mark_is_placed_by_the_record_of_its_own_row(mirrored: bool) -> None:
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
        sql = store.marked_keys_sql(
            names, key_names, memory_key=False, after=False, mirrored=mirrored
        )
        return [(r["mid"], r["marked_at"]) for r in run(setup, sql, params)]

    assert marks([*tables, *shared, *kept]) == [(_id(42), "2026-01-02 00:00:00.000")]
    assert marks([*tables, *kept]) == []


def _open_decision(n: int, tag: str, sensitivity: str) -> str:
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
    setup = [*TABLES, _open_decision(3, tag, ""), _open_decision(4, tag, "high")]
    f = store.QueueFilters(origins=("recorded",), since=None, kinds=("owner_inactive",))
    params = store.queue_keys_params(ORG, NS, f, aliases=(), caller="", after=None, limit=10)
    params["ls_t0"] = NS
    sql = store.queue_keys_sql(f, NAMES, KEYS, after=False, params=params, owner_tags=[tag])
    listed = [(r["memory_key"], int(r["total"])) for r in run(setup, sql, params)]
    assert listed == [("decision:3", 1)]
