"""namespace.worklist: kinds in the fixed order with each kind's whole count, a kind
above the caller's role named and never counted, a kind whose lister fails named as
unavailable, `kinds` choosing what is listed, the reviews that need a person as entries
in the stewardship list's order, the served probe only when no ranked row
was served, the authority's head check after the limit, every read inside the published
barrier, and no partial answer from the statements."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.auth import agents
from server.core.errors import BackendUnavailableError, OverloadedError
from server.identity.api import models_worklist
from server.identity.api.models_worklist import (
    NamespaceWorklistInput,
    NamespaceWorklistOutput,
    WorklistItem,
)
from server.identity.app import namespace_validate, namespace_worklist
from server.memory.api.models_stewardship import StewardshipItem, StewardshipReview
from server.memory.app import stewardship as stewardship_app
from server.memory.app import worklist as worklist_app
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.domain import stewardship as stewardship_rules
from server.memory.domain import trust
from server.memory.domain.worklist import (
    KINDS,
    LISTING_ROLES,
    OWNER_SETTLES,
    Caller,
    Entry,
    Kind,
)
from server.memory.store import lifecycle
from server.memory.store import worklist as worklist_store
from server.observability import degradations
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_op
from tests.unit.ch_fake import RecordingCH

AT = datetime(2026, 1, 2, 3, 4, 5)
RANKING = "LIMIT {lim:UInt32} BY kind"
USAGE = "FROM loom.memory_usage_totals"
PROBE = "SELECT 1 AS served"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _row(kind: str, n: int, *, total: int = 1, served: int = 0, **kw: Any) -> dict[str, Any]:
    """One row of the ranking statement, as ClickHouse answers it."""
    return {
        "kind": kind,
        "id": _id(n),
        "memory_key": f"k{n}",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "version": 7,
        "redacted_at": None,
        "source_class": "agent",
        "sensitivity": "normal",
        "updated_at": AT,
        "verified_by": "",
        "verified_at": None,
        "served_count": served,
        "served_agents": 1 if served else 0,
        "last_served_at": AT if served else None,
        "total": total,
        **kw,
    }


def _ch(ranked: list[dict[str, Any]], *, usage: Any = (), probe: Any = ()) -> RecordingCH:
    return (
        RecordingCH()
        .on(RANKING, ranked)
        .on(USAGE, usage if callable(usage) else list(usage))
        .on(PROBE, probe if callable(probe) else list(probe))
    )


def _run(**kw: Any) -> NamespaceWorklistOutput:
    inp = NamespaceWorklistInput(org="o", namespace="n", **kw)
    return asyncio.run(namespace_worklist.handle_namespace_worklist(inp))


# The order every answer keeps: what is served wrong first, then what waits unserved. A
# kind is added to the table at its place in this list.
FIXED_ORDER = [
    "conflict",
    "definition_dispute",
    "evidence_changed",
    "report",
    "stale_verification",
    "review",
    "proposal",
    "curator_draft",
    "skill_draft",
    "correction",
]


def _kind(name: str, listing_role: str = "viewer") -> Kind:
    """A kind that is not a memory row, for a test to add to the table."""
    return Kind(
        kind=name,
        reason=f"Why a {name} waits.",
        settle_op="memory.verify",
        settle_role="writer",
        row=False,
        listing_role=listing_role,
    )


def _entry(kind: str, n: int) -> Entry:
    return Entry(
        kind=kind,
        target_kind="document",
        target_key=f"doc/{n}",
        agent="-",
        ref=f"ref-{n}",
        revision=n,
        state="open",
        label=f"Document {n}",
        waiting_since=AT,
    )


class _Lister:
    """A lister that records the limit of each call and answers `total` entries' worth:
    at most `limit` entries, or raises `error`."""

    def __init__(self, kind: str, total: int = 3, error: Exception | None = None) -> None:
        self.kind, self.total, self.error = kind, total, error
        self.limits: list[int] = []
        self.callers: list[Caller] = []
        self.inside: list[bool] = []

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        assert (org, namespace) == ("o", "n")
        self.limits.append(limit)
        self.callers.append(caller)
        self.inside.append(pg_validation._published.get())
        if self.error is not None:
            raise self.error
        return self.total, True, [_entry(self.kind, n) for n in range(min(limit, self.total))]


# The kinds of memory rows, which the ranking statement reads.
ROW_KINDS = tuple(k for k in KINDS if k.row)
ROWS = [k.kind for k in ROW_KINDS]


def _table(monkeypatch: pytest.MonkeyPatch, *kinds: Kind, **listers: _Lister) -> dict[str, _Lister]:
    """The kinds of memory rows with `kinds` appended, each read by its lister: a test
    of the table's rules names its own kinds, whatever the table holds."""
    monkeypatch.setattr(worklist_app, "KINDS", (*ROW_KINDS, *kinds))
    monkeypatch.setattr(worklist_app, "LISTERS", dict(listers))
    return listers


def _as(monkeypatch: pytest.MonkeyPatch, role: str, subject: str = "ann") -> None:
    """The call is made by a caller with `role` on the namespace."""

    async def caller(org: str, namespace: str) -> Caller:
        return Caller(role, subject)

    monkeypatch.setattr(namespace_worklist, "caller_on", caller)


@pytest.fixture(autouse=True)
def under_stewardship(monkeypatch: pytest.MonkeyPatch) -> list[StewardshipItem]:
    """The namespace's items as the stewardship derivation answers them: none until a
    test adds one."""
    items: list[StewardshipItem] = []

    async def attention(org: str, namespace: str, now: datetime) -> stewardship_app.Attention:
        assert (org, namespace) == ("o", "n")
        return stewardship_app.Attention(items=tuple(items))

    monkeypatch.setattr(stewardship_app, "attention", attention)
    return items


ASSIGNED = datetime(2026, 1, 1, 9, tzinfo=UTC)
REVIEWED = datetime(2026, 2, 1, 9, tzinfo=UTC)
RAN_OUT = datetime(2026, 5, 2, 9, tzinfo=UTC)


def _steward_item(key: str, state: str | None, **over: Any) -> StewardshipItem:
    """An item as `stewardship.list` serves it, in `state`, whose steward can act."""
    fields: dict[str, Any] = {
        "target_kind": "memory",
        "target_key": key,
        "agent": "docs",
        "steward": "ana@example.com",
        "responsible": "ana@example.com",
        "review_every_days": 90,
        "assigned_by": "process:lead",
        "assigned_at": ASSIGNED,
        "state": state,
    }
    if state == "overdue":
        # Only a confirmed review that ran out makes an item overdue.
        fields |= {"last_review": _reviewed(), "next_review_at": RAN_OUT}
    return StewardshipItem(**{**fields, **over})


def _reviewed(result: str = "confirmed") -> StewardshipReview:
    return StewardshipReview(
        reviewed_by="human:ana@example.com",
        reviewed_at=REVIEWED,
        result=result,
        target_version=7,
        target_version_text="7",
    )


def _review_kind(out: NamespaceWorklistOutput) -> Any:
    return next(k for k in out.kinds if k.kind == "review")


def test_every_state_before_due_is_listed_and_due_and_current_are_not(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when a state before `due` is missing, or when `due`, `current` or an item
    whose stewardship ended is listed or counted."""
    under_stewardship.extend(_steward_item(f"k/{s}", s) for s in stewardship_rules.STATES)
    under_stewardship.append(_steward_item("k/ended", None, review_every_days=0))
    _ch([]).install(monkeypatch)
    out = _run()
    waiting = [
        "missing",
        "never_reviewed",
        "out_of_date",
        "correction_requested",
        "needs_evidence",
        "overdue",
    ]
    assert [e.state for e in out.entries] == waiting
    review = _review_kind(out)
    assert (review.total, review.truncated, review.capped) == (len(waiting), False, False)
    assert out.not_listed == []
    # An entry names the item and its state, and nothing of its steward or its content.
    assert out.entries[1].model_dump() == {
        "kind": "review",
        "target_kind": "memory",
        "target_key": "k/never_reviewed",
        "agent": "docs",
        "ref": "",
        "revision": None,
        "state": "never_reviewed",
        "label": "k/never_reviewed",
        "waiting_since": ASSIGNED.replace(tzinfo=None),
    }
    # Counted without being listed, the kind keeps its whole count.
    out = _run(kinds=[])
    assert (_review_kind(out).total, out.entries) == (len(waiting), [])


def test_a_never_reviewed_target_waits_since_its_assignment(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when an entry waits since another time than the one its state names: the
    assignment with no review or no live item, the last review while that review asks
    for something or the content changed, and the end of a confirmed review."""
    under_stewardship.extend(
        [
            _steward_item("never", "never_reviewed"),
            # An unavailable item keeps its last review and waits since its assignment.
            _steward_item("gone", "missing", last_review=_reviewed()),
            _steward_item("edited", "out_of_date", last_review=_reviewed()),
            _steward_item(
                "wrong", "correction_requested", last_review=_reviewed("correction_requested")
            ),
            _steward_item("unproven", "needs_evidence", last_review=_reviewed("needs_evidence")),
            _steward_item("late", "overdue", last_review=_reviewed(), next_review_at=RAN_OUT),
        ]
    )
    _ch([]).install(monkeypatch)
    since = {e.target_key: e.waiting_since for e in _run().entries}
    assigned, reviewed, ran_out = (t.replace(tzinfo=None) for t in (ASSIGNED, REVIEWED, RAN_OUT))
    assert since == {
        "never": assigned,
        "gone": assigned,
        "edited": reviewed,
        "wrong": reviewed,
        "unproven": reviewed,
        "late": ran_out,
    }


def test_a_waiting_item_with_no_time_leaves_the_review_kind_unavailable(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when an entry is served with the time of the read as the time it waits
    since: an overdue item whose review names no end has no such time."""
    under_stewardship.extend(
        [
            _steward_item("never", "never_reviewed"),
            _steward_item("late", "overdue", next_review_at=None),
        ]
    )
    _ch([_row("conflict", 1)]).install(monkeypatch)
    out = _run()
    assert out.entries == []
    assert [k.kind for k in out.kinds] == ["conflict", "stale_verification", "proposal"]
    assert [n.model_dump() for n in out.not_listed] == [
        {
            "kind": "review",
            "cause": "unavailable",
            "listing_role": "viewer",
            "code": "INTERNAL_ERROR",
        }
    ]


def test_review_entries_keep_the_stewardship_lists_order(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when the entries are ordered or cut by another rule than the list's: an
    item whose steward has a problem first, then by state, then the earliest next
    review, then the address."""
    later = RAN_OUT + timedelta(days=3)
    under_stewardship.extend(
        [
            _steward_item("b/late", "overdue", next_review_at=later, last_review=_reviewed()),
            _steward_item("a/late", "overdue", next_review_at=RAN_OUT, last_review=_reviewed()),
            _steward_item("z/never", "never_reviewed"),
            # A memory and a document can share a key: the kind ends the order.
            _steward_item("a/never", "never_reviewed"),
            _steward_item("a/never", "never_reviewed", target_kind="document", agent="-"),
            _steward_item("c/late", "overdue", problem="steward_no_grant", responsible=""),
            _steward_item("d/soon", "due", problem="steward_revoked", responsible=""),
        ]
    )
    _ch([]).install(monkeypatch)
    out = _run(limit=100)
    listed = [(e.target_key, e.target_kind, e.agent) for e in out.entries]
    assert listed == [
        ("c/late", "memory", "docs"),
        ("a/never", "document", "-"),
        ("a/never", "memory", "docs"),
        ("z/never", "memory", "docs"),
        ("a/late", "memory", "docs"),
        ("b/late", "memory", "docs"),
    ]
    waits = [i for i in under_stewardship if i.state != "due"]
    assert listed == [
        (i.target_key, i.target_kind, i.agent)
        for i in sorted(waits, key=stewardship_app.listing_key)
    ]
    # The cut keeps the head of that order, and the count stays whole.
    cut = _run(limit=2)
    assert [(e.target_key, e.target_kind) for e in cut.entries] == [
        ("c/late", "memory"),
        ("a/never", "document"),
    ]
    assert (_review_kind(cut).total, _review_kind(cut).truncated) == (6, True)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (OverloadedError("a memory changed while its state was read; retry"), "OVERLOADED"),
        (stewardship_app.Attention(too_large=True), "INTERNAL_ERROR"),
    ],
    ids=("a moved head", "a state read at its cap"),
)
def test_a_stewardship_read_that_raises_makes_the_review_kind_unavailable(
    monkeypatch: pytest.MonkeyPatch, failure: Any, code: str
) -> None:
    """Fails when the call fails, when another kind is lost, or when the kind answers a
    count for a namespace whose items were not all read."""

    async def attention(org: str, namespace: str, now: datetime) -> stewardship_app.Attention:
        if isinstance(failure, Exception):
            raise failure
        assert isinstance(failure, stewardship_app.Attention)
        return failure

    monkeypatch.setattr(stewardship_app, "attention", attention)
    _ch([_row("conflict", 1, total=4), _row("proposal", 2)]).install(monkeypatch)
    with degradations.scoped():
        out = _run()
        noted = degradations.current()
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 4),
        ("stale_verification", 0),
        ("proposal", 1),
    ]
    assert [i.kind for i in out.items] == ["conflict", "proposal"]
    assert [n.model_dump() for n in out.not_listed] == [
        {"kind": "review", "cause": "unavailable", "listing_role": "viewer", "code": code}
    ]
    assert out.entries == []
    assert noted == ["namespace.worklist: kind_unavailable (review)"]


def test_the_kinds_are_answered_in_the_fixed_order(monkeypatch: pytest.MonkeyPatch) -> None:
    table = [k.kind for k in KINDS]
    assert set(table) <= set(FIXED_ORDER)
    assert table == [name for name in FIXED_ORDER if name in table]
    _ch([]).install(monkeypatch)
    assert [k.kind for k in _run().kinds] == table


def test_every_kind_names_a_registered_settling_op_a_listing_role_and_a_rule_version() -> None:
    for k in KINDS:
        # The op a kind names is a registered one that takes the role it names.
        assert OPERATIONS_BY_NAME[k.settle_op].required_role.name.lower() == k.settle_role
        assert k.listing_role in LISTING_ROLES == ("viewer", "writer", "admin")
        assert k.rule_version >= 1
    # The kinds of memory rows are listed to every reader of the namespace.
    assert [(k.row, k.listing_role, k.rule_version) for k in ROW_KINDS] == [(True, "viewer", 1)] * 3
    # A kind that is not a memory row has its lister.
    assert {k.kind for k in KINDS if not k.row} == set(worklist_app.LISTERS) == {"review"}
    review = next(k for k in KINDS if k.kind == "review")
    assert (review.listing_role, review.settle_op, review.settle_role, review.rule_version) == (
        "viewer",
        "stewardship.review",
        "writer",
        1,
    )


def test_a_reason_names_the_owning_agent_exactly_while_the_owner_rule_lists_its_settling_op() -> (
    None
):
    for k in KINDS:
        assert (OWNER_SETTLES in k.reason) == (k.settle_op in agents.OWNER_OPS), k.kind
    # The rule lists one kind's op and not another's, so the check above compares both directions.
    assert any(k.settle_op in agents.OWNER_OPS for k in KINDS)
    assert any(k.settle_op not in agents.OWNER_OPS for k in KINDS)


def test_the_conflict_kind_keeps_the_role_its_operation_declares() -> None:
    conflict = next(k for k in KINDS if k.kind == "conflict")
    declared = OPERATIONS_BY_NAME["conflicts.resolve"].required_role.name.lower()
    assert (conflict.settle_op, conflict.settle_role) == ("conflicts.resolve", declared)
    assert conflict.reason == (
        "The row contradicts another live row of the namespace; both stay marked as "
        "conflicted until the pair is settled. An admin of the namespace settles it; in an "
        "agent's own namespace that agent settles it too."
    )


def test_a_kind_above_the_callers_role_is_named_in_not_listed_with_no_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listers = _table(
        monkeypatch,
        _kind("review", "admin"),
        _kind("report", "writer"),
        review=_Lister("review"),
        report=_Lister("report"),
    )
    _ch([_row("conflict", 1)]).install(monkeypatch)
    _as(monkeypatch, "writer")
    # Named or not, the kind is withheld.
    for asked in (None, ["review"], []):
        out = _run(kinds=asked)
        assert [k.kind for k in out.kinds] == [*ROWS, "report"]
        assert [n.model_dump() for n in out.not_listed] == [
            {"kind": "review", "cause": "role", "listing_role": "admin", "code": ""}
        ]
        assert all(e.kind != "review" for e in out.entries)
        assert "review" not in out.unknown_kinds
    assert listers["review"].limits == []
    # The kind at the caller's own role is read, and the lister is told who asks.
    assert listers["report"].limits == [10, 0, 0]
    assert listers["report"].callers[0] == Caller("writer", "ann")

    _as(monkeypatch, "admin")
    out = _run()
    assert out.not_listed == []
    review = next(k for k in out.kinds if k.kind == "review")
    assert (review.total, review.listing_role, review.capped) == (3, "admin", True)
    assert [e.kind for e in out.entries] == ["review"] * 3 + ["report"] * 3

    _as(monkeypatch, "viewer")
    assert [n.kind for n in _run().not_listed] == ["review", "report"]


def test_a_lister_that_raises_makes_its_kind_unavailable_and_the_rest_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _table(
        monkeypatch,
        _kind("report"),
        _kind("review"),
        _kind("correction"),
        report=_Lister("report", error=BackendUnavailableError("the store is away")),
        review=_Lister("review", total=2),
        correction=_Lister("correction", error=RuntimeError("secret text of a row")),
    )
    _ch([_row("conflict", 1, total=4)]).install(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=worklist_app.log.name), degradations.scoped():
        out = _run()
        noted = degradations.current()
    # The response says it is smaller than the whole, by kind and with no error text.
    assert noted == [
        "namespace.worklist: kind_unavailable (report)",
        "namespace.worklist: kind_unavailable (correction)",
    ]
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 4),
        ("stale_verification", 0),
        ("proposal", 0),
        ("review", 2),
    ]
    assert [(n.kind, n.cause, n.code) for n in out.not_listed] == [
        ("report", "unavailable", "BACKEND_UNAVAILABLE"),
        ("correction", "unavailable", "INTERNAL_ERROR"),
    ]
    assert [i.kind for i in out.items] == ["conflict"]
    assert [e.kind for e in out.entries] == ["review", "review"]
    # One line a failed kind, with the kind and the error's class and not its text.
    logged = [r.getMessage() for r in caplog.records]
    assert logged == [
        "worklist kind report could not be read: BackendUnavailableError",
        "worklist kind correction could not be read: RuntimeError",
    ]


def test_a_kind_with_no_lister_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _table(monkeypatch, _kind("report"))
    _ch([]).install(monkeypatch)
    out = _run()
    assert [(n.kind, n.cause, n.code) for n in out.not_listed] == [
        ("report", "unavailable", "INTERNAL_ERROR")
    ]
    assert [k.kind for k in out.kinds] == ROWS


def test_kinds_lists_only_the_named_kinds_and_counts_every_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listers = _table(
        monkeypatch,
        _kind("report"),
        _kind("review"),
        report=_Lister("report", total=7),
        review=_Lister("review", total=1),
    )
    ranked = [
        _row("conflict", 1, total=5, served=2),
        _row("proposal", 2, total=3),
        _row("proposal", 3, total=3),
    ]
    ch = _ch(ranked).install(monkeypatch)
    # A name given twice counts once.
    out = _run(kinds=["proposal", "report", "proposal"], limit=2)
    assert [(k.kind, k.total, k.truncated) for k in out.kinds] == [
        ("conflict", 5, True),
        ("stale_verification", 0, False),
        ("proposal", 3, True),
        ("report", 7, True),
        ("review", 1, False),
    ]
    assert [(i.kind, i.memory_id) for i in out.items] == [
        ("proposal", _id(2)),
        ("proposal", _id(3)),
    ]
    assert [e.kind for e in out.entries] == ["report", "report"]
    assert out.unknown_kinds == []
    # A row kind is listed, so the statement keeps the call's limit; the rows of the kind
    # that was not named are dropped before the usage read.
    assert ch.statements(RANKING)[0].params["lim"] == 2
    assert ch.statements(USAGE)[0].params["ids"] == [_id(2), _id(3)]
    # A kind that was not named is counted with a limit of 0.
    assert (listers["report"].limits, listers["review"].limits) == ([2], [0])
    # The conflict that was not listed was served: the namespace records served reads.
    assert out.served_recorded is True and ch.statements(PROBE) == []


def test_an_empty_kinds_lists_nothing_and_counts_every_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listers = _table(monkeypatch, _kind("report"), report=_Lister("report", total=7))
    ranked = [_row("conflict", 1, total=5), _row("proposal", 2, total=3)]
    ch = _ch(ranked).install(monkeypatch)
    out = _run(kinds=[], limit=50)
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 5),
        ("stale_verification", 0),
        ("proposal", 3),
        ("report", 7),
    ]
    assert (out.items, out.entries, out.not_listed, out.unknown_kinds) == ([], [], [], [])
    # One row a kind carries the kind's whole count; no row is listed, so no usage read.
    assert ch.statements(RANKING)[0].params["lim"] == 1
    assert ch.statements(USAGE) == []
    assert listers["report"].limits == [0]
    # No ranked row was served: the probe still tells whether the namespace records any.
    assert len(ch.statements(PROBE)) == 1 and out.served_recorded is False


def test_an_unknown_kind_name_is_skipped_and_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _ch([_row("conflict", 1), _row("proposal", 2)]).install(monkeypatch)
    out = _run(kinds=["later_kind", "conflict", "later_kind", "other"])
    assert out.unknown_kinds == ["later_kind", "other"]
    assert [i.kind for i in out.items] == ["conflict"]
    assert [k.kind for k in out.kinds] == [k.kind for k in KINDS]
    # Only unknown names: nothing is listed and every kind is counted.
    out = _run(kinds=["later_kind"])
    assert (out.items, out.unknown_kinds) == ([], ["later_kind"])
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 1),
        ("stale_verification", 0),
        ("review", 0),
        ("proposal", 1),
    ]
    assert ch.statements(RANKING)[1].params["lim"] == 1


def test_a_row_item_keeps_every_field_it_had_and_none_is_null() -> None:
    # The fields a released typed client requires of an item, with the two that may be
    # null. A field renamed, dropped or made nullable breaks that client.
    required = {
        "kind": str,
        "memory_key": str,
        "memory_id": str,
        "version": int,
        "agent": str,
        "user_id": str,
        "session_id": str,
        "source_class": str,
        "sensitivity": str,
        "updated_at": datetime,
        "served_count": int,
        "served_agents": int,
        "last_served_at": datetime | None,
        "used_count": int,
        "harm_count": int,
    }
    optional = {"verified_by": (str, ""), "verified_at": (datetime | None, None)}
    fields = WorklistItem.model_fields
    assert set(fields) == set(required) | set(optional)
    for name, annotation in required.items():
        assert (fields[name].annotation, fields[name].is_required()) == (annotation, True), name
    for name, (annotation, default) in optional.items():
        assert (fields[name].annotation, fields[name].default) == (annotation, default), name
    # An answer of a build that names no entry, kind not listed or unknown name parses.
    old = {
        "org": "o",
        "namespace": "n",
        "computed_at": AT,
        "window_days": 30,
        "kinds": [
            {
                "kind": "conflict",
                "total": 0,
                "truncated": False,
                "reason": "r",
                "settle_op": "conflicts.resolve",
                "settle_role": "admin",
            }
        ],
        "items": [],
        "served_recorded": False,
        "served_covers": "c",
    }
    parsed = NamespaceWorklistOutput.model_validate(old)
    assert (parsed.entries, parsed.not_listed, parsed.unknown_kinds) == ([], [], [])
    assert (parsed.kinds[0].listing_role, parsed.kinds[0].capped) == ("viewer", False)


@pytest.mark.parametrize(("auth_required", "listed"), [(False, True), (True, False)])
def test_a_call_with_no_principal_lists_an_admin_kind_only_where_auth_is_off(
    monkeypatch: pytest.MonkeyPatch, auth_required: bool, listed: bool
) -> None:
    from server.settings import settings

    listers = _table(monkeypatch, _kind("review", "admin"), review=_Lister("review"))
    _ch([]).install(monkeypatch)
    monkeypatch.setattr(namespace_worklist, "current_auth", lambda: None)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_required)
    out = _run()
    assert ("review" in [k.kind for k in out.kinds]) is listed
    assert ([n.cause for n in out.not_listed] == ["role"]) is not listed
    assert (listers["review"].limits == [10]) is listed


@pytest.mark.parametrize("held", ["viewer", "writer", "admin"])
def test_the_callers_role_is_the_highest_the_gate_admits(
    monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    from server.auth.authz import CachedGate
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    auth = AuthInfo(
        subject="ann", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=False
    )
    asked: list[tuple[str, str]] = []

    async def admits(self: Any, namespace: str, role: Role) -> bool:
        assert (self.auth, self.org) == (auth, "o")
        asked.append((namespace, role.name.lower()))
        return role <= Role[held.upper()]

    monkeypatch.setattr(namespace_worklist, "current_auth", lambda: auth)
    monkeypatch.setattr(CachedGate, "admits", admits)
    assert asyncio.run(namespace_worklist.caller_on("o", "n")) == Caller(held, "ann")
    # The gate is asked, the highest role first: a claim alone names no role.
    assert asked[0] == ("n", "admin") and all(ns == "n" for ns, _ in asked)


def test_sections_follow_the_kind_table_and_a_row_is_listed_once_per_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The statement orders by served reads across kinds, so the kinds arrive mixed.
    verified = {"verified_by": "human:alice", "verified_at": AT}
    ranked = [
        _row("proposal", 1, total=2, served=9),
        _row("conflict", 2, total=2, served=5),
        # A conflicted row whose verification went stale is one row of each kind.
        _row("stale_verification", 2, total=2, served=5, **verified),
        _row("proposal", 3, total=2),
        _row("stale_verification", 5, total=2, **verified),
        _row("conflict", 4, total=2),
    ]
    _ch(ranked).install(monkeypatch)
    out = _run()
    table = [k.kind for k in KINDS]
    assert [k.kind for k in out.kinds] == table
    assert table == ["conflict", "stale_verification", "review", "proposal"]
    assert [(i.kind, i.memory_id) for i in out.items] == [
        ("conflict", _id(2)),
        ("conflict", _id(4)),
        ("stale_verification", _id(2)),
        ("stale_verification", _id(5)),
        ("proposal", _id(1)),
        ("proposal", _id(3)),
    ]
    assert len({(i.kind, i.memory_id) for i in out.items}) == len(out.items)
    # Who verified and when are the row's, under any kind; empty and null when never.
    assert [(i.verified_by, i.verified_at) for i in out.items] == [
        ("", None),
        ("", None),
        ("human:alice", AT),
        ("human:alice", AT),
        ("", None),
        ("", None),
    ]
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].settle_op, by_kind["conflict"].settle_role) == (
        "conflicts.resolve",
        "admin",
    )
    assert (by_kind["proposal"].settle_op, by_kind["proposal"].settle_role) == (
        "memory.proposal_decide",
        "admin",
    )
    stale = by_kind["stale_verification"]
    assert (stale.settle_op, stale.settle_role) == ("memory.verify", "writer")
    # "stale" alone names a stale code link elsewhere: the reason says what went stale.
    assert "verification" in stale.reason
    # No item is under stewardship here: none is an entry.
    assert (out.entries, out.not_listed, out.unknown_kinds) == ([], [], [])


def test_the_kind_table_and_its_predicates_name_the_same_kinds() -> None:
    # A predicate for each kind of memory rows and for no other, in the table's order.
    assert [k.kind for k in KINDS if k.row] == list(worklist_store.KIND_SQL)
    sql = worklist_store._statement("")
    for kind, predicate in worklist_store.KIND_SQL.items():
        assert f"if({predicate}, '{kind}', '')" in sql
        # A predicate that holds an OR of its own is one operand of the filter.
        assert f"({predicate})" in sql.split("tombstoned_at IS NULL", 1)[1]


def test_validate_and_the_worklist_share_one_stale_predicate() -> None:
    hashes = (
        "verified_sha256 = '' OR content_sha256 IN ('', '0') OR verified_sha256 != content_sha256"
    )
    assert trust.STALE_SQL == f"verified_by != '' AND ({hashes})"
    kind = worklist_store.KIND_SQL["stale_verification"]
    assert kind == f"status IN ('active', 'conflicted') AND {trust.STALE_SQL}"
    check = namespace_validate._CHECKS["stale_verification"][2]
    assert f"AND {trust.STALE_SQL}" in " ".join(check.split())
    # Neither module spells a hash column of its own: a second copy of the predicate
    # would let the two reads disagree on which rows are stale.
    for module in (worklist_store, namespace_validate):
        assert "verified_sha256" not in inspect.getsource(module), module.__name__


def test_truncated_is_total_over_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Two listed of five conflicts; two listed of two proposals.
    ranked = [
        _row("conflict", 1, total=5),
        _row("conflict", 2, total=5),
        _row("proposal", 3, total=2),
        _row("proposal", 4, total=2),
    ]
    ch = _ch(ranked).install(monkeypatch)
    out = _run(limit=2)
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].total, by_kind["conflict"].truncated) == (5, True)
    # As many listed as the limit, and none left out.
    assert (by_kind["proposal"].total, by_kind["proposal"].truncated) == (2, False)
    assert ch.statements(RANKING)[0].params["lim"] == 2


def test_the_served_probe_runs_only_when_every_listed_count_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch([_row("conflict", 1), _row("proposal", 2, served=3)]).install(monkeypatch)
    assert _run().served_recorded is True
    assert ch.statements(PROBE) == []

    # No listed row was served, and the namespace recorded no served read.
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    assert _run().served_recorded is False
    assert len(ch.statements(PROBE)) == 1

    # No listed row was served, but another key of the namespace was.
    ch = _ch([_row("conflict", 1)], probe=[{"served": 1}]).install(monkeypatch)
    assert _run().served_recorded is True
    assert len(ch.statements(PROBE)) == 1

    # An empty list is probed too.
    ch = _ch([]).install(monkeypatch)
    out = _run()
    assert (out.items, out.entries, out.served_recorded) == ([], [], False)
    assert [k.total for k in out.kinds] == [0] * len(KINDS)
    assert len(ch.statements(PROBE)) == 1


def test_the_window_is_bound_as_a_utc_day_and_the_usage_read_names_the_listed_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worklist_app, "naive_utc_now", lambda: datetime(2026, 3, 10, 23, 59, 59))
    usage = [{"mid": _id(1), "used": 4, "harm": 1}]
    ch = _ch([_row("conflict", 1), _row("conflict", 2)], usage=usage).install(monkeypatch)
    out = _run(window_days=7)
    # day > since: the seven days that end today.
    assert ch.statements(RANKING)[0].params["since"] == date(2026, 3, 3)
    assert ch.statements(PROBE)[0].params["since"] == date(2026, 3, 3)
    assert ch.statements(USAGE)[0].params["ids"] == [_id(1), _id(2)]
    assert [(i.used_count, i.harm_count) for i in out.items] == [(4, 1), (0, 0)]
    assert out.window_days == 7


@pytest.mark.parametrize("failing", [RANKING, USAGE, PROBE])
def test_a_failed_statement_fails_the_call(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    def boom(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError(f"statement failed: {failing}")

    ch = RecordingCH()
    for needle, rows in ((RANKING, [_row("conflict", 1)]), (USAGE, []), (PROBE, [])):
        ch.on(needle, boom if needle == failing else rows)
    ch.install(monkeypatch)
    with pytest.raises(RuntimeError, match="statement failed"):
        _run()


def test_a_row_the_authority_no_longer_serves_is_dropped_and_stays_in_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    ranked = [
        _row("conflict", 1, total=3),
        _row("conflict", 2, total=3),
        _row("proposal", 3, total=1),
    ]

    def ranking(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append(f"ranked lim={params['lim']}")
        return ranked

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        order.append(f"heads {len(keys)}")
        # k1 moved on to a newer version, k3 was deleted; k2 is at the version read.
        return {
            ("o", "n", "bot", "-", "-", "k1"): {"version": 8, "redacted_at": None},
            ("o", "n", "bot", "-", "-", "k2"): {"version": 7, "redacted_at": None},
        }

    async def admit(org: str, namespaces: Any) -> bool:
        return False

    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle.pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_validation, "admit", admit)
    ch = RecordingCH().on(RANKING, ranking).on(USAGE, []).on(PROBE, []).install(monkeypatch)
    out = _run(limit=2)
    # The head check reads the rows the limit kept, after the statement.
    assert order == ["ranked lim=2", "heads 3"]
    assert [(i.kind, i.memory_id) for i in out.items] == [("conflict", _id(2))]
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].total, by_kind["conflict"].truncated) == (3, True)
    assert (by_kind["proposal"].total, by_kind["proposal"].truncated) == (1, False)
    # The usage read names only what is still listed.
    assert ch.statements(USAGE)[0].params["ids"] == [_id(2)]


def test_every_statement_runs_inside_the_published_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted: list[tuple[str, list[str]]] = []
    inside: list[bool] = []

    async def admit(org: str, namespaces: Any) -> bool:
        admitted.append((org, list(namespaces)))
        return False

    def read(rows: list[dict[str, Any]]) -> Any:
        def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            inside.append(pg_validation._published.get())
            return rows

        return answer

    monkeypatch.setattr(pg_validation, "admit", admit)
    ch = RecordingCH()
    ch.on(RANKING, read([_row("conflict", 1)])).on(USAGE, read([])).on(PROBE, read([]))
    ch.install(monkeypatch)
    _run()
    assert admitted == [("o", ["n"])]
    assert inside == [True, True, True]
    assert pg_validation._published.get() is False


def test_every_lister_runs_inside_the_read_barrier(monkeypatch: pytest.MonkeyPatch) -> None:
    admitted: list[tuple[str, list[str]]] = []

    async def admit(org: str, namespaces: Any) -> bool:
        admitted.append((org, list(namespaces)))
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    listers = _table(
        monkeypatch,
        _kind("report"),
        _kind("review"),
        report=_Lister("report"),
        review=_Lister("review", error=RuntimeError("away")),
    )
    _ch([_row("conflict", 1)]).install(monkeypatch)
    _run(kinds=["report"])
    # One barrier for the call; a listed kind, a counted kind and a failing one read in it.
    assert admitted == [("o", ["n"])]
    assert (listers["report"].inside, listers["review"].inside) == ([True], [True])
    assert pg_validation._published.get() is False


def test_the_barriers_refusal_fails_the_call_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def behind(org: str, namespaces: Any) -> bool:
        raise ProjectionBehindError("the projection is behind")

    monkeypatch.setattr(pg_validation, "admit", behind)
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    with pytest.raises(ProjectionBehindError):
        _run()
    assert ch.calls == []


def test_computed_at_is_read_once_the_barrier_let_the_reads_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [datetime(2026, 3, 10, 23, 59, 59)]

    async def admit(org: str, namespaces: Any) -> bool:
        # The wait for the projection crosses 00:00 UTC.
        now[0] = datetime(2026, 3, 11, 0, 0, 1)
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(namespace_worklist, "naive_utc_now_seconds", lambda: now[0])
    monkeypatch.setattr(worklist_app, "naive_utc_now", lambda: now[0])
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    out = _run(window_days=7)
    assert out.computed_at == datetime(2026, 3, 11, 0, 0, 1)
    # The window counts back from the day of `computed_at`.
    since = ch.statements(RANKING)[0].params["since"]
    assert since == out.computed_at.date() - timedelta(days=7)


def test_window_and_limit_bounds() -> None:
    for bad in ({"window_days": 0}, {"window_days": 91}, {"limit": 0}, {"limit": 101}):
        with pytest.raises(ValidationError):
            NamespaceWorklistInput(org="o", namespace="n", **bad)
    for good in ({"window_days": 1}, {"window_days": 90}, {"limit": 1}, {"limit": 100}):
        NamespaceWorklistInput(org="o", namespace="n", **good)
    default = NamespaceWorklistInput(org="o", namespace="n")
    assert (default.window_days, default.limit, default.kinds) == (30, 10, None)
    # At most 20 names of at most 64 characters, so an echoed unknown name stays small.
    for bad in (["k"] * 21, ["k" * 65]):
        with pytest.raises(ValidationError):
            NamespaceWorklistInput(org="o", namespace="n", kinds=bad)
    NamespaceWorklistInput(org="o", namespace="n", kinds=["k" * 64] * 20)


def test_the_wire_text_names_no_op() -> None:
    """A field comment is a reference row and a docstring a tool or schema description:
    an op named there is renamed or marked by no listing. Op names travel as values."""
    handler_doc = namespace_worklist.handle_namespace_worklist.__doc__ or ""
    texts = {
        "models": inspect.getsource(models_worklist),
        "handler docstring": handler_doc,
    }
    for where, text in texts.items():
        named = sorted({m for m in re.findall(mcp_op.OP_MENTION, text) if m in OPERATIONS_BY_NAME})
        assert not named, f"{where} names {named}"
    # The built-in chat shows the handler docstring as the tool's text: one sentence.
    assert handler_doc.strip() == (
        "List what waits for a person's decision in one namespace, by kind."
    )
    assert (NamespaceWorklistInput.__doc__ or "").startswith(handler_doc.strip())


def test_the_call_is_read_only_and_listed_on_no_default_roster() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.toolsets import listed_under_all

    op = OPERATIONS_BY_NAME["namespace.worklist"]
    assert op.read_only and op.maturity == "experimental"
    assert not listed_under_all(op)
    # A token narrowed below the namespace is refused: the served counts have no user
    # or session to narrow by.
    assert not honours_read_scope("namespace.worklist")
