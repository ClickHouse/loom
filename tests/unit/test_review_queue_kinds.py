"""decision.review_queue's review kinds (`server.memory.app.review_queue`): each row names
every kind its decision waits for, whatever `kind` listed it, a pending proposed revision
with its changes and source, a mined decision no person confirmed, or an owner no person
confirmed, and to a writer alone an owner who left; a recorded decision is listed under no
item; a row whose reads no longer find a kind it was listed for is dropped; a `kind` asks
the page for that kind alone; `owner_inactive` is refused below writer; and a decision
stored in the namespace's derived shadow is offered no correct or accept and never waits
for a new owner, since decision.review corrects no decision stored there."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.errors import AuthInsufficientError
from server.core.hashing import served_content_sha256
from server.core.request_work import RequestWork, bind
from server.memory.app import decision_trust
from server.memory.app import review_queue as rq
from server.memory.app.decision_trust import CallerIds
from server.memory.domain.lineage import Quote
from server.memory.domain.review_state import DEFAULT_KINDS, REVIEW_KINDS
from server.memory.store import review_queue as store
from server.memory.store.decision_proposals import Proposal
from server.memory.store.decision_reviews import RecordsRead
from server.memory.store.records import DecisionRecord
from tests.unit.test_review_queue import (
    _KEY_NAMES,
    _NAMES,
    ANA,
    CY,
    NOW,
    NS,
    READ_SET,
    SHADOW,
    _edge,
    _facts,
    _list,
    _Queue,
    _record,
    _row,
    queued,
)


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    async def origins(org: str, cites: Any) -> dict[str, str]:
        return dict.fromkeys(cites, "email")

    monkeypatch.setattr(decision_trust, "fallback_origins", origins)
    yield from queued(monkeypatch)


def _decision(row: Any, body: dict[str, Any], rid: str = "rec-1") -> DecisionRecord:
    return DecisionRecord(
        row.memory_key,
        json.dumps(body),
        NOW - timedelta(days=3),
        False,
        rid,
        (row.agent, row.user_id, row.session_id),
    )


def _proposal(row: Any, base: str = "rec-1") -> Proposal:
    said = NOW - timedelta(days=1)
    return Proposal(
        key=(row.namespace, row.agent, row.user_id, row.session_id, row.memory_key),
        proposal_id="p1",
        base_record_id=base,
        record_json=json.dumps({"outcome": "Ship on Monday", "category": "release"}),
        source_class="derived",
        said_at=said,
        doc_namespace=NS,
        source_uri="mail://t1",
        doc_user_id="u1",
        quotes=(Quote("ship on monday", None, "", None, None, None, ""),),
        state="pending",
        decided_by="",
        decided_at=None,
        created_at=said,
        version=2,
    )


def _recorded(queue: _Queue, n: int, kinds: tuple[str, ...], **over: Any) -> Any:
    """A decision a person recorded, listed with `kinds` under no item."""
    row = _row(n, agent="planner", source_resource_id="", **over)
    queue.heads[str(row.memory_id)] = row
    queue.keys.append(
        store.QueueKey(
            memory_key=row.memory_key,
            memory_id=str(row.memory_id),
            doc_namespace="",
            source_uri="",
            origin="recorded",
            item_time=NOW - timedelta(days=n),
            has_flags=False,
            caller_item=False,
            kinds=kinds,
            agent="planner",
        )
    )
    return row


def _confirmed(queue: _Queue, n: int, kinds: tuple[str, ...], **over: Any) -> Any:
    """A meeting decision a person confirmed, listed with `kinds`: only a mined decision
    takes a proposed revision, and only a confirmed one keeps it from a new version."""
    row = queue.add(n)
    if over:
        row = row.model_copy(update=over)
        queue.heads[str(row.memory_id)] = row
    queue.keys[-1] = queue.keys[-1]._replace(kinds=kinds)
    sha = served_content_sha256(row.value)
    queue.records.append(_record(str(row.memory_id), "confirm", f"human:{CY}", 1, sha))
    return row


async def test_a_mined_decisions_revision_is_listed_with_its_changes(queue: _Queue) -> None:
    row = _confirmed(queue, 1, ("proposed_revision",))
    queue.decisions.append(_decision(row, {"outcome": "Ship on Friday", "category": "release"}))
    queue.proposals[row.memory_key] = [_proposal(row)]
    queue.writer = True
    out = await _list()
    (served,) = out.rows
    assert (served.kind, served.kinds, served.origin) == (
        "proposed_revision",
        ["proposed_revision"],
        "meeting",
    )
    assert served.confirmation.state == "confirmed" and served.quote is not None
    rev = served.proposed_revision
    assert rev is not None and not rev.stale
    assert [(c.field, c.current, c.proposed) for c in rev.changes] == [
        ("outcome", "Ship on Friday", "Ship on Monday")
    ]
    assert rev.source.origin == "email" and rev.quotes[0].text == "ship on monday"
    assert {"accept", "decline"} <= set(served.review_actions)


async def test_a_sensitive_rows_revision_holds_no_words_and_takes_no_accept(
    queue: _Queue,
) -> None:
    row = _confirmed(queue, 1, ("proposed_revision",), sensitivity="high")
    queue.decisions.append(_decision(row, {"outcome": "Ship on Friday"}))
    queue.proposals[row.memory_key] = [_proposal(row)]
    queue.writer = True
    (served,) = (await _list()).rows
    rev = served.proposed_revision
    assert rev is not None and rev.changes[0].field == "outcome"
    assert rev.changes[0].current == rev.changes[0].proposed == rev.quotes[0].text == ""
    assert served.review_refusals.get("accept") == "sensitive"
    assert "decline" in served.review_actions


async def test_a_people_lead_is_listed_until_a_person_confirms_the_owner(queue: _Queue) -> None:
    row = _recorded(queue, 2, ("people_lead",))
    queue.decisions.append(
        _decision(row, {"outcome": "Ship", "owner": "Ann", "owner_basis": "field"})
    )
    (served,) = (await _list()).rows
    assert served.kinds == ["people_lead"] and served.owner == "Ann"
    assert served.use_guidance is not None
    assert "people_unconfirmed" in served.use_guidance.reasons
    queue.decisions[0] = _decision(
        row, {"outcome": "Ship", "owner": "Ann", "owner_basis": "reviewed"}
    )
    assert (await _list()).rows == []


async def test_a_revision_decided_since_the_page_drops_its_kind(queue: _Queue) -> None:
    row = _confirmed(queue, 1, ("proposed_revision", "people_lead"))
    queue.decisions.append(
        _decision(row, {"outcome": "Ship", "owner": "Ann", "owner_basis": "field"})
    )
    (served,) = (await _list()).rows
    assert served.kinds == ["people_lead"] and served.proposed_revision is None


async def test_a_kind_asks_the_page_for_that_kind_alone(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    async def inactive_keys(org: str) -> Any:
        asked.append(org)
        return type("Left", (), {"owner_tags": {"decision:owner:k1": 1}})()

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    await _list(kind="people_lead", origin="email")
    f = queue.queue_calls[-1][0]
    assert (f.kinds, f.origins) == (("people_lead",), ("email",)) and asked == []
    queue.writer = True
    await _list(kind="owner_inactive")
    assert queue.queue_calls[-1][0].kinds == ("owner_inactive",) and asked == ["o"]


@pytest.mark.parametrize("writer", [False, None])
async def test_owners_who_left_are_listed_to_a_writer_alone(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, writer: bool | None
) -> None:
    """Fails when a reader below writer, or one whose grant could not be read, is listed
    the decisions whose owner left, or when the directory is read for them."""
    asked: list[str] = []

    async def inactive_keys(org: str) -> Any:
        asked.append(org)
        return type("Left", (), {"owner_tags": {"decision:owner:k1": 1}})()

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    queue.writer = writer
    with pytest.raises(AuthInsufficientError) as e:
        await _list(kind="owner_inactive")
    assert e.value.to_detail()["reason"] == "writer_required"
    assert asked == [] and queue.queue_calls == []


async def test_a_row_names_every_kind_whatever_kind_listed_it(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row's kinds are only those its filter asked for: a decision listed for
    its people that also holds a proposed revision serves the revision with the kind that
    offers its accept, and one whose owner left names it to a writer, never to a
    reader."""

    async def inactive_keys(org: str) -> Any:
        return type("Left", (), {"owner_tags": {"decision:owner:k1": 1}})()

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    row = _confirmed(queue, 1, ("people_lead",), tags=["decision:owner:k1"])
    queue.decisions.append(
        _decision(row, {"outcome": "Ship on Friday", "owner": "Ann", "owner_basis": "field"})
    )
    queue.proposals[row.memory_key] = [_proposal(row)]
    queue.writer = True
    (served,) = (await _list(kind="people_lead")).rows
    assert (served.kind, served.kinds) == (
        "proposed_revision",
        ["proposed_revision", "people_lead", "owner_inactive"],
    )
    assert served.proposed_revision is not None and "accept" in served.review_actions
    queue.writer = False
    (served,) = (await _list(kind="people_lead")).rows
    assert served.kinds == ["proposed_revision", "people_lead"]


@pytest.mark.parametrize("stored", [NS, SHADOW], ids=["namespace", "shadow"])
async def test_a_decision_stored_in_the_shadow_waits_for_no_rewrite(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """A decision listed for its people, with a pending proposed revision kept under the
    namespace and an owner whose account left, served to an admin, then to a reader below
    writer. Stored in the namespace's derived shadow by a labelled write, it fails when
    its row offers correct or accept, or names either among the reader's refusals: a
    reviewer's version is written with no label beside the decision's records, which the
    namespace alone keeps, so decision.review refuses both as for a decision with no live
    record. It fails too when the row names owner_inactive, since decision.review corrects
    no decision stored there. Confirm, reject and decline stay offered, and withdraw once
    the admin's own confirmation stands, as on the decision stored in the namespace."""

    async def inactive_keys(org: str) -> Any:
        return type("Left", (), {"owner_tags": {"decision:owner:k1": 1}})()

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {naming.shadow_of(t): (READ_SET,) for t in targets or ()}
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    monkeypatch.setattr(label_scope, "_loader", load)
    row = _confirmed(queue, 1, ("people_lead",), tags=["decision:owner:k1"])
    queue.decisions.append(
        _decision(row, {"outcome": "Ship on Friday", "owner": "Ann", "owner_basis": "field"})
    )
    queue.proposals[row.memory_key] = [_proposal(row)]
    queue.heads[str(row.memory_id)] = row.model_copy(
        update={"namespace": stored, "label_set_id": READ_SET if stored == SHADOW else 0}
    )
    queue.writer = queue.admin = True  # Cy's confirmation stands: a mark needs an admin
    rewrites = stored == NS
    (served,) = (await _list(kind="people_lead")).rows
    kinds = ["proposed_revision", "people_lead"]
    assert served.kinds == ([*kinds, "owner_inactive"] if rewrites else kinds)
    offered = ["confirm", "correct", "reject", "accept", "decline"]
    assert served.review_actions == (offered if rewrites else ["confirm", "reject", "decline"])
    assert served.review_refusals == {} and served.review_refusal_text == {}
    sha = served_content_sha256(row.value)
    queue.records.append(_record(str(row.memory_id), "confirm", f"human:{ANA}", 2, sha))
    (served,) = (await _list(kind="people_lead")).rows
    offered = ["correct", "reject", "withdraw", "accept", "decline"]
    assert served.review_actions == (offered if rewrites else ["reject", "withdraw", "decline"])
    queue.writer = queue.admin = False  # a reader: each action but her withdraw is refused
    (served,) = (await _list(kind="people_lead")).rows
    refused = ["correct", "reject", "accept", "decline"] if rewrites else ["reject", "decline"]
    assert served.review_actions == ["withdraw"]
    assert served.review_refusals == dict.fromkeys(refused, "writer_required")
    assert list(served.review_refusal_text) == refused


async def test_a_high_decision_names_no_owner_who_left(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `high` decision is served without its people, so no row says its owner left.
    Fails when a writer's row of a `high` decision whose owner left names
    `owner_inactive` among its kinds, or loses the kind it is listed for."""

    async def inactive_keys(org: str) -> Any:
        return type("Left", (), {"owner_tags": {"decision:owner:k1": 1}})()

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    row = _confirmed(queue, 1, ("people_lead",), tags=["decision:owner:k1"], sensitivity="high")
    queue.decisions.append(
        _decision(row, {"outcome": "Ship on Friday", "owner": "Ann", "owner_basis": "field"})
    )
    queue.writer = True
    (served,) = (await _list(kind="people_lead")).rows
    assert served.kinds == ["people_lead"] and served.sensitivity == "high"


@pytest.mark.parametrize(
    ("kind", "left", "withheld"),
    [
        ("owner_inactive", True, True),
        ("owner_inactive", False, False),
        ("people_lead", True, False),
    ],
)
async def test_a_list_by_the_owners_who_left_withholds_its_store_parts(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, kind: str, left: bool, withheld: bool
) -> None:
    """The `owner_inactive` arm refuses a `high` decision the tags of the owners who left
    found, so a list that reads by them leaves the statements counted and the bytes read
    out of `Server-Timing`, whatever it listed. Fails when such a list answers them, or
    when one that binds no such tag (another kind, nobody who left) withholds them."""

    async def inactive_keys(org: str) -> Any:
        tags = {"decision:owner:k1": 1} if left else {}
        return type("Left", (), {"owner_tags": tags})()

    monkeypatch.setattr(rq.decision_owners, "inactive_keys", inactive_keys)
    queue.writer = True
    bag = RequestWork()
    with bind(bag):
        await _list(kind=kind)
    assert bag.store_parts_withheld is withheld


async def test_an_item_filter_lists_no_recorded_decision(queue: _Queue) -> None:
    """Fails when a filter by an item or a source lists recorded decisions, which no item
    holds, beside that item's."""
    for over in ({"source_uri": "zoom://m1"}, {"source": "zoom"}):
        await _list(**over)
        assert "recorded" not in queue.queue_calls[-1][0].origins
    await _list()
    assert queue.queue_calls[-1][0].origins[-1] == "recorded"
    await _list(origin="email", source_uri="mail://t1")
    assert queue.queue_calls[-1][0].origins == ("email",)


def test_mine_holds_the_decisions_the_caller_confirmed() -> None:
    """Fails when `participant_mine` leaves out a decision the caller confirmed or
    corrected and did not withdraw, or reads review records for no caller."""
    f = store.QueueFilters(origins=("meeting",), since=None, kinds=DEFAULT_KINDS)
    params = store.queue_keys_params(
        "o", NS, f, aliases=(), caller="human:ana@acme.com", after=None, limit=20
    )
    assert params["caller"] == "human:ana@acme.com"
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False, params=params)
    g = sql[sql.index("g AS (") :]
    assert "max(caller_item) OR max((row_namespace, mid) IN (" in g
    assert "actor = {caller:String}" in g
    assert "action IN ('confirm', 'correct')" in g and "action = 'withdraw'" in g
    # Under the names the request reads, each record for the row stored under its name: a
    # review is recorded under its row's own name. The caller's records are read once.
    assert (
        g.count(f"WHERE org = {{org:String}} AND {_KEY_NAMES} AND actor = {{caller:String}}") == 1
    )
    assert "SELECT namespace, memory_id," in g and "GROUP BY namespace, memory_id" in g
    assert "namespace = {ns:String}" not in g
    nobody = store.queue_keys_params("o", NS, f, aliases=(), caller="", after=None, limit=20)
    assert "caller" not in nobody
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False, params=nobody)
    assert "decision_reviews" not in sql


def test_mine_holds_the_decisions_the_caller_owns_or_decided() -> None:
    """Fails when `participant_mine` leaves out a decision whose people tags name the
    caller while an item they did not take part in speaks for it, keeps one whose tags do
    not, or when the page statement is bound no value for a caller with no tag or key."""
    tags = ("decision:owner:k1", "decision:maker:k1")
    f = store.QueueFilters(origins=("meeting",), since=None, kinds=REVIEW_KINDS)
    params = store.queue_keys_params(
        "o",
        NS,
        f,
        aliases=(),
        caller="",
        after=None,
        limit=20,
        person_keys={"k1"},
        people_tags=tags,
    )
    assert (params["people_tags"], params["person_keys"]) == (list(tags), ["k1"])
    nobody = store.queue_keys_params("o", NS, f, aliases=(), caller="", after=None, limit=20)
    assert (nobody["people_tags"], nobody["person_keys"]) == ([""], [""])
    row = _row(1)
    later = _edge(row, source_uri="zoom://later")
    docs = decision_trust.CitedDocs({NS}, {later.address: _facts("zoom://later")}, set())

    def mine(row_tags: list[str]) -> bool:
        kept = rq._fold(row.model_copy(update={"tags": row_tags}), RecordsRead({}, frozenset()))
        assert kept is not None
        kept.origin, kept.edge, kept.page_item = "meeting", later, (NS, "zoom://m1")
        return rq._mine(kept, "human:ana@acme.com", CallerIds(), frozenset(tags), docs)

    assert [mine([tag]) for tag in tags] == [True, True]
    assert not mine(["decision:owner:k2"])


def test_mine_does_not_hold_a_decision_by_an_owner_served_as_a_name_alone() -> None:
    """Fails when `participant_mine` keeps a per-item decision the page matched only by
    the tag of an owner a read serves as a name alone, though its edge quotes the item the
    page listed it by, or a recorded one so matched; or leaves out one whose item the
    caller took part in."""
    row = _row(1).model_copy(update={"tags": ["decision:owner:k1"]})
    edge = _edge(row)
    ids = CallerIds(("ana@acme.com",), frozenset({"k1"}))

    def mine(*emails: str, served: bool = False, recorded: bool = False) -> bool:
        kept = rq._fold(row, RecordsRead({}, frozenset()))
        assert kept is not None
        kept.origin, kept.page_item = "meeting", edge.address
        kept.edge = None if recorded else edge
        docs = decision_trust.CitedDocs({NS}, {edge.address: _facts("zoom://m1", *emails)}, set())
        tags = frozenset({"decision:owner:k1"})
        return rq._mine(kept, "human:ana@acme.com", ids, tags, docs, owner_served=served)

    assert mine(served=True) and mine(served=True, recorded=True)
    assert not mine() and not mine(recorded=True)
    assert mine("ana@acme.com")


def test_each_kind_holds_only_the_keys_of_its_window() -> None:
    """Fails when an arm of `x` carries keys of every date into the joins, when an owner
    who left, a version stated again or one the list does not admit is windowed, or when
    the decision rows are read by a key that is no prefix of the table's sort key."""
    f = store.QueueFilters(origins=("meeting",), since=NOW, kinds=REVIEW_KINDS)
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False, params={})
    x = sql[sql.index("x AS (") : sql.index("xe AS (")]
    revision, returned, lead, owner, unadmitted = x.split("UNION ALL")
    assert "said_at >= {since:DateTime64(3, 'UTC')}" in revision
    assert "{since:" not in returned
    assert "ifNull(valid_at, created_at), 3, 'UTC') >= {since:DateTime64(3, 'UTC')}" in lead
    assert "{since:" not in owner
    assert "{since:" not in unadmitted
    assert "toString(memory_id) IN {unadmitted:Array(String)}" in unadmitted
    xk = sql[sql.index("xk AS (") : sql.index("u AS (")]
    assert "{since:" not in xk
    xm = sql[sql.index("xm AS (") : sql.index("xk AS (")]
    assert "(agent, user_id, session_id, memory_key)" in xm


def test_the_decision_row_kinds_read_under_the_label_condition_alone_by_row() -> None:
    """Fails when a kind read from decision rows keeps only the namespace's own rows beside
    the label condition, which lets in the rows of the namespace's derived shadow the
    request reads; or when it names no row, so `xk` pairs it with every row of its
    identity, as it pairs a kind read elsewhere."""
    f = store.QueueFilters(origins=("meeting",), since=None, kinds=REVIEW_KINDS)
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False, params={}, owner_tags=["t"])
    x = sql[sql.index("x AS (") : sql.index("xe AS (")]
    revision, returned, lead, owner, unadmitted = x.split("UNION ALL")
    for arm in (returned, owner, unadmitted):
        where = arm.split("FROM loom.memory FINAL\n", 1)[1].splitlines()[0].strip()
        assert where == f"WHERE org = {{org:String}} AND {_NAMES}"
        assert "toString(memory_id) AS mid" in arm
    for arm in (revision, lead):
        assert "'' AS mid" in arm
    xk = sql[sql.index("xk AS (") : sql.index("u AS (")]
    assert "(x.mid = '' OR x.mid = xm.mid)" in xk


def test_an_owner_who_left_is_listed_by_the_status_its_count_reads() -> None:
    """Fails when the `owner_inactive` arm, the predicate the worklist count shares, keeps
    a decision status the decision rows of `xm` leave out: a conflicted decision whose
    owner left would be counted and never listed."""
    f = store.QueueFilters(origins=("meeting",), since=None, kinds=("owner_inactive",))
    params: dict[str, Any] = {}
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False, params=params, owner_tags=["t"])
    owner = sql[sql.index("x AS (") : sql.index("xe AS (")]
    xm = sql[sql.index("xm AS (") : sql.index("xk AS (")]
    assert "status = 'active'" in owner and "status = 'active'" in xm
    assert "conflicted" not in owner


def test_the_other_kinds_are_read_once_into_an_array() -> None:
    """Fails when `x`, which three CTEs name, is a WITH subquery ClickHouse would run at
    each of them, rather than a scalar it computes once."""
    f = store.QueueFilters(origins=("meeting",), since=None, kinds=REVIEW_KINDS)
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False, params={})
    x = sql[sql.index("x AS (") : sql.index("xe AS (")]
    assert "arrayJoin((" in x and "SELECT groupArray((agent, user_id" in x
    assert sql.count("FROM loom.decision_proposals FINAL") == 1


def test_a_key_filter_fills_the_arms_and_leaves_no_marker() -> None:
    f = store.QueueFilters(
        origins=("meeting",), since=None, kinds=REVIEW_KINDS, memory_key="decision:1"
    )
    sql = store.queue_keys_sql(f, _NAMES, _KEY_NAMES, after=False, params={})
    assert "/*" not in sql
    x = sql[sql.index("x AS (") : sql.index("xe AS (")]
    assert x.count("memory_key = {memory_key:String}") == 5
