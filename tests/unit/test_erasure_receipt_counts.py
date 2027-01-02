"""A namespace, namespace-list or user erasure's receipt as `erasure.status`,
`erasure.list` and `erasure.request` answer it to a caller with a principal, and as its
audit rows are served to one: its state, steps, codes and stores reached, and no count,
said so in `counts_withheld`.

Each census of those scopes counts the org's idempotency rows and instance-transfer rows,
which no caller is served whole, and their steps delete the derived shadow's rows of every
label set, so a count, a step's rows, a store's residue, the rows left outside a label
reach plan, a source's copies or the documents a hold keeps could tell the caller of a row
they cannot read. Each case compares the answer with and without such a row: a hidden
shadow turn and a transfer bundle's org row. With auth off no reader is hidden a row, and
the counts stay. CH-free."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, get_args

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.erasure.api.erasure import (
    ErasureListInput,
    ErasureRequestInput,
    ErasureRequestOutput,
    ErasureStatusInput,
    ScopeType,
)
from server.erasure.app import handlers, hold_waits, label_reach
from server.erasure.domain import owner_notices, receipts
from server.erasure.domain.failure_reason import caller_audit_subject
from server.erasure.store import ledger as erasure_ledger
from server.insights.app import audit as audit_app
from server.insights.store.audit import AuditRow
from server.operations.base import Role
from tests.unit.erasure_saga_stub import saga_runner

ORG = "acme"
ENDED = datetime(2000, 1, 1, 12, 0, 0)
ADMIN = AuthInfo(
    subject="admin@example.com",
    org=ORG,
    namespaces=("team", "ops"),
    roles=(Role.ADMIN,),
    is_service_account=False,
)
SCOPES = [
    ("namespace", "team"),
    ("namespace_list", json.dumps(["ops", "team"])),
    ("user_id", "u-7"),
]
SCOPE_IDS = ["namespace", "namespace_list", "user_id"]
CUT_REASON = "verify.residue: ErasureResidueError"


def _receipt(hidden: bool) -> dict[str, Any]:
    """What a failed run left and counted, with or without a row its readers are not
    served: a turn under a label in the derived shadow and a transfer bundle's org row."""
    extra = 1 if hidden else 0
    residue = {"loom.memory": 1}
    if hidden:
        residue |= {"loom.conversations": 1, "loom.instance_transfer_orgs": 1}
    census = {
        "loom.memory": 1,
        "loom.conversations": extra,
        "loom.idempotency": 0,
        "loom.instance_transfer_orgs": extra,
    }
    reached = [
        {"store": k, "residue": n, "rows": 2 + extra, "step": f"{k}.delete"}
        for k, n in census.items()
    ]
    reached.append(
        {
            "store": receipts.NONCURRENT_RESIDUE,
            "residue": extra,
            "rows": None,
            "step": "",
            "note": "noncurrent_days:3",
            "gone_by": ENDED,
        }
    )
    steps = [
        {"step": "memory.delete", "rows_affected": 2},
        {"step": "conversations.delete", "rows_affected": 3 + extra},
        {"step": "idempotency.delete", "rows_affected": 5 + extra},
        {"step": "instance_transfers.drop", "rows_affected": extra},
        {"step": "verify.residue", "rows_affected": 0},
    ]
    notice = {
        "source_id": "s1",
        "namespace": "team",
        "source": "crm",
        "documents": 4 + extra,
        "channel": "none",
        "state": "failed",
        "reason": "no_channel",
    }
    detail = {
        receipts.COPIES_REACHED: reached,
        receipts.REACHED_AT: receipts.reached_stamp(ENDED),
        label_reach.OUTSIDE_KEY: 2 + extra,
        owner_notices.DETAIL_KEY: [notice],
    }
    reach_extra = [
        {"store": receipts.NONCURRENT_RESIDUE, "residue": 0, "rows": 6 + extra, "step": ""},
        {"store": receipts.MIRRORS, "residue": 0, "rows": 1 + extra, "step": ""},
    ]
    return {
        "residue": residue,
        "census": census,
        "reached": reached,
        "steps": steps,
        "detail": detail,
        "reach_extra": reach_extra,
        "reason": f"verify.residue: ErasureResidueError: residue after erasure: {residue}",
    }


def _ledger_row(scope_type: str, scope_value: str, hidden: bool) -> dict[str, Any]:
    r = _receipt(hidden)
    return {
        "id": "e1",
        "org": ORG,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "human:ana@example.com",
        "status": "failed",
        "current_step": 14,
        "requested_at": ENDED,
        "completed_at": ENDED,
        "failure_reason": r["reason"],
        "residue_count": sum(r["residue"].values()),
        "residue": json.dumps(r["residue"]),
        "verified_at": ENDED,
        "census": json.dumps(r["census"]),
        "detail": json.dumps(r["detail"], default=str),
        "steps_completed": [label_reach.STEP, "memory.delete"],
        "steps_completed_count": 2,
        "reversals_count": _reversals(hidden),
        "mirror_marked": False,
    }


def _reversals(hidden: bool) -> int:
    """A restore of a labelled memory the erasure had tombstoned counts as a reversal."""
    return 2 if hidden else 1


def _holds(hidden: bool) -> hold_waits.HoldFields:
    """The erasure's hold fields: a hold keeps the derived shadow's documents too."""
    extra = 1 if hidden else 0
    return hold_waits.HoldFields(
        held_skipped=3 + extra,
        waiting_on_holds=[
            {"hold_id": "H-7", "namespace": "team", "documents": 2 + extra, "turns": 0},
            {"hold_id": None, "namespace": "team", "documents": 1, "turns": 0},
        ],
        holds_partial=False,
    )


def _held(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> None:
    """Each erasure an answer asks about holds `_holds(hidden)`."""

    async def fields(op: str, org: str, erasures: Any) -> dict[str, hold_waits.HoldFields]:
        return {e[0]: _holds(hidden) for e in erasures}

    monkeypatch.setattr(handlers, "_hold_fields", fields)


@pytest.fixture(autouse=True)
def _reads(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def none_left(*_: Any, **__: Any) -> tuple[list[Any], bool]:
        return [], False

    _held(monkeypatch, hidden=False)
    monkeypatch.setattr(handlers, "_sources_left", none_left)
    monkeypatch.setattr(handlers, "written_left", none_left)
    set_current_auth(None)
    yield
    set_current_auth(None)


async def _status(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, hidden: bool
) -> Any:
    row = _ledger_row(scope_type, scope_value, hidden)

    async def fetch(erasure_id: str) -> dict[str, Any]:
        return row

    async def readable(row: Any, detail: Any) -> bool:
        return True

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", readable)
    _held(monkeypatch, hidden)
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id="e1"))


def _stores(hidden: bool) -> list[tuple[str, str, str]]:
    """Each store reached as a withheld receipt keeps it: its key, step and note."""
    return [(c["store"], c["step"], c.get("note", "")) for c in _receipt(hidden)["reached"]]


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_the_status_a_principal_reads_is_the_same_with_and_without_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when `erasure.status`, read with a token, answers a count that a hidden row
    moves: what the census left or counted, a store's residue or rows, a step's rows, the
    rows a label reach plan left outside, a source's copies, the documents a hold keeps,
    the reversals or the counts a residue failure wrote; or when it drops the stores
    reached, which no row sets. Its state, steps, times, holds and reason code are
    answered, and `counts_withheld` says the counts are left out."""
    set_current_auth(ADMIN)
    plain = await _status(monkeypatch, scope_type, scope_value, hidden=False)
    hidden = await _status(monkeypatch, scope_type, scope_value, hidden=True)
    assert hidden.model_dump() == plain.model_dump()
    assert (hidden.found, hidden.status, hidden.current_step, hidden.verified_at) == (
        True,
        "failed",
        14,
        ENDED,
    )
    assert hidden.counts_withheld is True
    assert (hidden.residue_count, hidden.residue, hidden.census) == (0, {}, None)
    assert hidden.derived_outside_scope is None
    reached = hidden.copies_reached or []
    assert [(c.store, c.step, c.note) for c in reached] == _stores(hidden=True)
    assert {(c.residue, c.rows) for c in reached} == {(None, None)}
    assert reached[-1].gone_by == ENDED
    assert [n.documents for n in hidden.owner_notices] == [None]
    assert hidden.held_skipped is None
    assert [(w.hold_id, w.documents) for w in hidden.waiting_on_holds or []] == [
        ("H-7", 0),
        (None, 0),
    ]
    assert hidden.failure_reason == CUT_REASON


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_with_auth_off_the_status_keeps_its_counts(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """With auth off no reader is hidden a row: the receipt answers what its census
    counted, as the host's own commands read it."""
    out = await _status(monkeypatch, scope_type, scope_value, hidden=True)
    receipt = _receipt(hidden=True)
    assert not out.model_dump().get("counts_withheld")
    assert (out.residue_count, out.residue, out.census) == (
        3,
        receipt["residue"],
        receipt["census"],
    )
    assert [c.residue for c in out.copies_reached or []] == [
        c["residue"] for c in receipt["reached"]
    ]
    assert out.held_skipped == 4
    assert [w.documents for w in out.waiting_on_holds or []] == [3, 1]
    assert out.failure_reason == receipt["reason"]


async def test_the_list_a_principal_reads_is_the_same_with_and_without_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `erasure.list`, read with a token, answers a residue count, a reversal
    count, the documents a hold keeps or the counts a residue failure wrote that a hidden
    row moves, for any of the three scopes. With auth off the rows keep them."""

    async def scope(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    def page(hidden: bool) -> list[dict[str, Any]]:
        return [{**_ledger_row(t, v, hidden), "id": f"e{i}"} for i, (t, v) in enumerate(SCOPES)]

    pages: list[list[dict[str, Any]]] = []

    async def rows(org: str, **_: Any) -> list[dict[str, Any]]:
        return pages.pop(0)

    monkeypatch.setattr(handlers, "_list_scope", scope)
    monkeypatch.setattr(erasure_ledger, "list_requests", rows)
    set_current_auth(ADMIN)
    pages.extend([page(False), page(True)])
    _held(monkeypatch, hidden=False)
    plain = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    _held(monkeypatch, hidden=True)
    hidden = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    assert hidden.model_dump() == plain.model_dump()
    assert {(r.residue_count, r.reversals_count, r.counts_withheld) for r in hidden.rows} == {
        (0, 0, True)
    }
    assert {r.failure_reason for r in hidden.rows} == {CUT_REASON}
    assert {r.held_skipped for r in hidden.rows} == {None}
    assert {(w.hold_id, w.documents) for r in hidden.rows for w in r.waiting_on_holds or []} == {
        ("H-7", 0),
        (None, 0),
    }

    set_current_auth(None)
    pages.append(page(True))
    kept = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    assert {(r.residue_count, r.reversals_count, r.held_skipped) for r in kept.rows} == {(3, 2, 4)}
    assert not any(r.model_dump().get("counts_withheld") for r in kept.rows)


def _request_stubs(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def admin(*_: Any, **__: Any) -> bool:
        return True

    async def no_plan(*_: Any, **__: Any) -> str:
        return ""

    @asynccontextmanager
    async def no_session() -> Any:
        yield

    async def begin(input: ErasureRequestInput, **_: Any) -> Any:
        return input, {"mirror_marked": False, "scope_type": input.scope_type}, "e1", ENDED

    async def run(input: Any, row: Any, erasure_id: str, now: Any, **_: Any) -> Any:
        r = _receipt(hidden)
        return ErasureRequestOutput(
            erasure_id=erasure_id,
            status="failed",
            steps=r["steps"],
            requested_at=ENDED,
            completed_at=ENDED,
            residue_count=sum(r["residue"].values()),
            residue=r["residue"],
            verified_at=ENDED,
            census=r["census"],
            copies_reached=r["reached"],
            failure_reason=r["reason"],
        )

    monkeypatch.setattr(handlers, "_admin_of_scope_namespace", admin)
    monkeypatch.setattr(hold_waits, "require_holds_rollout", nothing)
    monkeypatch.setattr(handlers, "require_session_rollout", nothing)
    monkeypatch.setattr(label_reach, "plan_detail", no_plan)
    monkeypatch.setattr(handlers, "saga_session", no_session)
    monkeypatch.setattr(handlers, "begin_erasure", begin)
    monkeypatch.setattr(handlers, "_run_recorded", run)
    _held(monkeypatch, hidden)


async def _held_back(call: Callable[[], Awaitable[Any]]) -> tuple[Any, bool]:
    """`call`'s answer, and whether its request held its store figures back."""
    with request_work.bind(request_work.RequestWork()):
        out = await call()
        return out, request_work.store_parts_withheld()


def _request(scope_type: str, scope_value: str) -> Callable[[], Awaitable[Any]]:
    return lambda: handlers.handle_erasure_request(
        ErasureRequestInput(org=ORG, scope_type=scope_type, scope_value=scope_value, requester="r")
    )


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_the_request_a_principal_makes_answers_the_same_with_and_without_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when `erasure.request` with a token answers its steps' rows, its residue, its
    census, a store's residue or rows, the documents a hold keeps or the counts its residue
    failure wrote, or carries its statements' figures, each of which a hidden row moves:
    its steps delete the shadow's rows of every label set and the org's idempotency rows
    and transfer bundles. With auth off the answer keeps them."""
    set_current_auth(ADMIN)
    _request_stubs(monkeypatch, hidden=False)
    plain, plain_held = await _held_back(_request(scope_type, scope_value))
    _request_stubs(monkeypatch, hidden=True)
    hidden, hidden_held = await _held_back(_request(scope_type, scope_value))
    assert hidden.model_dump() == plain.model_dump()
    assert (hidden.erasure_id, hidden.status, hidden.verified_at) == ("e1", "failed", ENDED)
    assert hidden.counts_withheld is True
    assert {s.rows_affected for s in hidden.steps} == {0}
    assert (hidden.residue_count, hidden.residue, hidden.census) == (0, {}, None)
    reached = hidden.copies_reached or []
    assert [(c.store, c.step, c.note) for c in reached] == _stores(hidden=True)
    assert {(c.residue, c.rows) for c in reached} == {(None, None)}
    assert hidden.held_skipped is None
    assert hidden.failure_reason == CUT_REASON
    assert plain_held and hidden_held

    set_current_auth(None)
    kept, held = await _held_back(_request(scope_type, scope_value))
    assert not kept.model_dump().get("counts_withheld")
    assert (kept.residue_count, kept.census) == (3, _receipt(hidden=True)["census"])
    assert (kept.held_skipped, held) == (4, False)


# Each op that runs a saga through the handlers' module: `collection.delete` erases its
# namespace, `person.remove` with `erase_rows` its user, `conversation.delete` its session.
_RUNS: dict[str, tuple[str, Callable[[], Awaitable[Any]]]] = {
    "collection.delete": (
        "namespace_list",
        lambda: handlers.erase_namespace(ORG, "c", requester="r"),
    ),
    "person.remove": ("user_id", lambda: handlers.erase_user(ORG, "u-7", requester="r")),
    "conversation.delete": (
        "session",
        lambda: handlers.erase_session(ORG, "team", "t-1", requester="r"),
    ),
}


@pytest.mark.parametrize("op", sorted(_RUNS))
async def test_each_op_that_runs_a_saga_holds_its_store_figures_as_erasure_request_does(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an op that runs a namespace, user or session saga for a caller with a
    principal carries its statements' figures in `Server-Timing` and its ledger row: its
    steps read and delete rows the caller is not served, as `erasure.request`'s do. With
    auth off a namespace or user saga's figures stay; a session's counts go to no reader."""
    scope_type, call = _RUNS[op]
    _request_stubs(monkeypatch, hidden=True)
    set_current_auth(ADMIN)
    assert (await _held_back(call))[1] is True
    set_current_auth(None)
    assert (await _held_back(call))[1] is (scope_type == "session")


def _subjects(scope_type: str, hidden: bool) -> list[tuple[str, dict[str, Any]]]:
    """The `erasure.completed`, `erasure.failed` and `erasure.abandoned` rows of a saga, as
    the saga and the recovery worker build them."""
    r = _receipt(hidden)
    return [
        (
            "erasure.completed",
            {
                "erasure_id": "e1",
                "scope_type": scope_type,
                "steps": r["steps"],
                "census": r["census"],
                "reach_extra": r["reach_extra"],
            },
        ),
        ("erasure.failed", {"erasure_id": "e1", "error": r["reason"], "steps_completed": ["a"]}),
        (
            "erasure.abandoned",
            {
                "erasure_id": "e1",
                "last_error": f"max_attempts (5) exceeded; last: {r['reason']}",
                "residue_count": sum(r["residue"].values()),
                "completed_steps": ["a"],
            },
        ),
    ]


def _served(scope_type: str, hidden: bool, **reader: Any) -> list[dict[str, Any]]:
    """Each row's subject, as the saga writes it, read by `reader`."""
    row = {"scope_type": scope_type, "mirror_marked": False}
    return [
        json.loads(
            caller_audit_subject(
                event, json.dumps(receipts.audit_subject(row, subject)), org=ORG, **reader
            )
        )
        for event, subject in _subjects(scope_type, hidden)
    ]


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
def test_an_audit_row_a_principal_reads_is_the_same_with_and_without_a_hidden_row(
    scope_type: str, scope_value: str
) -> None:
    """Fails when an audit row of a namespace, namespace-list or user erasure is served to
    a caller with a principal (`audit.list`, `erasure.export`, the evidence pack) with a
    count a hidden row moves: its steps' rows, its census, the rows the stores past its
    census held, its residue count or the counts its residue failure wrote. The saga
    writes the row whole, and each read cuts it."""
    plain = _served(scope_type, hidden=False)
    hidden = _served(scope_type, hidden=True)
    assert hidden == plain
    completed, failed, abandoned = hidden
    assert completed["census"] is None
    assert [s["step"] for s in completed["steps"]] == [s["step"] for s in _receipt(True)["steps"]]
    assert {s["rows_affected"] for s in completed["steps"]} == {0}
    assert [e["store"] for e in completed["reach_extra"]] == [
        receipts.NONCURRENT_RESIDUE,
        receipts.MIRRORS,
    ]
    assert {(e["residue"], e["rows"]) for e in completed["reach_extra"]} == {(None, None)}
    assert failed["error"] == CUT_REASON
    assert abandoned["residue_count"] == 0
    assert abandoned["last_error"] == f"max_attempts (5) exceeded; last: {CUT_REASON}"


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
def test_the_saga_writes_an_audit_row_whole_and_auth_off_reads_it_so(
    scope_type: str, scope_value: str
) -> None:
    """Fails when the saga writes a namespace, namespace-list or user erasure's audit row
    without its counts, which would then outlive the ledger row for no reader, or when a
    caller with no principal, from whom no row is hidden, is served the row cut."""
    row = {"scope_type": scope_type, "mirror_marked": False}
    whole = [s for _, s in _subjects(scope_type, hidden=True)]
    assert [receipts.audit_subject(row, s) for s in whole] == whole
    assert _served(scope_type, hidden=True, reads_counts=True) == whole


def test_a_speaker_saga_s_completed_row_keeps_its_counts_and_a_session_s_keeps_none() -> None:
    """A speaker receipt's counts are its own rule's: its completed row is served whole. A
    session saga's counts go to no reader: its rows are written without them, and read so
    with auth off too. A failed or abandoned row names no scope, so a caller with a
    principal reads it without its counts whatever the scope."""
    speaker = _served("speaker", hidden=True)
    assert speaker[0] == _subjects("speaker", hidden=True)[0][1]
    assert speaker[1]["error"] == CUT_REASON
    for reader in ({}, {"reads_counts": True}):
        completed, failed, abandoned = _served("session", hidden=True, **reader)
        assert (completed["census"], failed["error"], abandoned["residue_count"]) == (
            None,
            CUT_REASON,
            0,
        )


async def test_a_row_written_with_counts_before_this_build_is_served_without_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `audit.list` serves a caller with a principal the counts an older build
    stored in a namespace erasure's `erasure.completed` row: the org's idempotency rows its
    `idempotency.delete` step removed and the census counted. The row is answered without
    them and without its `row_hash`, which covers the stored subject. With auth off it is
    answered as stored."""
    stored = {
        "erasure_id": "e1",
        "scope_type": "namespace",
        "scope_value": "team",
        "requester": "human:ana@example.com",
        "steps": [{"step": "idempotency.delete", "rows_affected": 41}],
        "census": {"loom.idempotency": 0, "loom.memory": 0},
    }
    row = AuditRow(
        ts=ENDED,
        event_type="erasure.completed",
        org=ORG,
        namespace="team",
        actor="human:ana@example.com",
        subject=json.dumps(stored, sort_keys=True),
        request_id="e1",
        row_hash="a" * 64,
    )

    async def none_read(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset()

    async def none_administered(*_: Any, **__: Any) -> set[str]:
        return set()

    monkeypatch.setattr(audit_app, "readable_names", none_read)
    monkeypatch.setattr(audit_app, "listed_namespaces", none_read)
    monkeypatch.setattr(audit_app, "administered_namespaces", none_administered)
    set_current_auth(ADMIN)
    [cut] = await audit_app._answered(ORG, [row], notes=False)
    set_current_auth(None)
    [whole] = await audit_app._answered(ORG, [row], notes=False)
    served = json.loads(cut.subject)
    assert served["steps"] == [{"step": "idempotency.delete", "rows_affected": 0}]
    assert served["census"] is None
    assert cut.row_hash == ""
    assert (json.loads(whole.subject), whole.row_hash) == (stored, "a" * 64)


async def test_a_completed_namespace_saga_writes_its_audit_row_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `erasure.completed` row a namespace saga writes leaves its steps'
    rows or census out: the row is the copy of the receipt that outlives the ledger row,
    cut as each caller reads it."""
    run = saga_runner(monkeypatch)
    rows: dict[str, dict[str, Any]] = {}

    async def emit(*, event_type: str, subject: dict[str, Any], **_: Any) -> None:
        rows[event_type] = subject

    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr("server.observability.audit.emit_strict", emit)
    await run("namespace", "team")
    out = run.last["out"]
    assert out.status == "completed"
    subject = rows["erasure.completed"]
    assert subject["census"] == out.census
    assert [(s["step"], s["rows_affected"]) for s in subject["steps"]] == [
        (s.step, s.rows_affected) for s in out.steps
    ]
    assert any(s["rows_affected"] for s in subject["steps"])
    served = json.loads(caller_audit_subject("erasure.completed", json.dumps(subject), org=ORG))
    assert {s["rows_affected"] for s in served["steps"]} == {0}
    assert served["census"] is None


def test_every_scope_is_judged_and_one_the_rule_does_not_name_withholds() -> None:
    """Fails when a scope's counts go to a reader the rule has not judged: a speaker
    receipt's are its own rule's, the namespace, namespace-list and user scopes' go to a
    caller with no principal alone, and any other scope's, a session's or one added to
    `ScopeType` later, to no reader."""
    # scope -> (withheld from a caller with a principal, withheld from one without)
    judged = {
        "namespace": (True, False),
        "namespace_list": (True, False),
        "user_id": (True, False),
        "speaker": (False, False),
    }
    for scope in (*get_args(ScopeType), "", "a-scope-not-yet-named"):
        answered = tuple(receipts.counts_withheld(scope, caller=c) for c in (True, False))
        assert answered == judged.get(scope, (True, True)), scope


def test_a_mirror_receipt_says_its_counts_are_withheld() -> None:
    """A mirror's receipt is codes only for every reader (`codes_only`): its answer says
    so too."""
    out = receipts.codes_only({"residue_count": 2, "counts_withheld": False})
    assert (out["residue_count"], out["counts_withheld"]) == (0, True)
