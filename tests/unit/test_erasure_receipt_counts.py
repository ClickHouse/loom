"""A namespace, namespace-list or user erasure's receipt as `erasure.status`,
`erasure.list` and `erasure.request` answer it to a caller with a principal, and as its
audit rows keep it: its state, steps and codes, and no count, said so in
`counts_withheld`.

Each census of those scopes counts the org's idempotency rows and instance-transfer rows,
which no caller is served whole, and their steps delete the derived shadow's rows of every
label set, so a count, a step's rows, a store reached, the rows left outside a label
reach plan or a source's copies could tell the caller of a row they cannot read. Each case
compares the answer with and without such a row: a hidden shadow turn and a transfer
bundle's org row. With auth off no reader is hidden a row, and the counts stay. CH-free."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.erasure.api.erasure import (
    ErasureListInput,
    ErasureRequestInput,
    ErasureRequestOutput,
    ErasureStatusInput,
)
from server.erasure.app import handlers, hold_waits, label_reach
from server.erasure.domain import owner_notices, receipts
from server.erasure.store import ledger as erasure_ledger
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
        "detail": json.dumps(r["detail"]),
        "steps_completed": [label_reach.STEP, "memory.delete"],
        "steps_completed_count": 2,
        "reversals_count": _reversals(hidden),
        "mirror_marked": False,
    }


def _reversals(hidden: bool) -> int:
    """A restore of a labelled memory the erasure had tombstoned counts as a reversal."""
    return 2 if hidden else 1


@pytest.fixture(autouse=True)
def _reads(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def no_fields(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def none_left(*_: Any, **__: Any) -> tuple[list[Any], bool]:
        return [], False

    monkeypatch.setattr(handlers, "_hold_fields", no_fields)
    monkeypatch.setattr(handlers, "_sources_left", none_left)
    monkeypatch.setattr(handlers, "written_left", none_left)
    set_current_auth(None)
    yield
    set_current_auth(None)


async def _status(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> Any:
    async def fetch(erasure_id: str) -> dict[str, Any]:
        return row

    async def readable(row: Any, detail: Any) -> bool:
        return True

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", readable)
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id="e1"))


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_the_status_a_principal_reads_is_the_same_with_and_without_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when `erasure.status`, read with a token, answers a count that a hidden row
    moves: what the census left or counted, the stores reached, a step's rows, the rows a
    label reach plan left outside, a source's copies, the reversals or the counts a residue
    failure wrote. Its state, steps, times and reason code are answered, and
    `counts_withheld` says the counts are left out."""
    set_current_auth(ADMIN)
    plain = await _status(monkeypatch, _ledger_row(scope_type, scope_value, hidden=False))
    hidden = await _status(monkeypatch, _ledger_row(scope_type, scope_value, hidden=True))
    assert hidden.model_dump() == plain.model_dump()
    assert (hidden.found, hidden.status, hidden.current_step, hidden.verified_at) == (
        True,
        "failed",
        14,
        ENDED,
    )
    assert hidden.counts_withheld is True
    assert (hidden.residue_count, hidden.residue, hidden.census) == (0, {}, None)
    assert (hidden.copies_reached, hidden.derived_outside_scope) == (None, None)
    assert [n.documents for n in hidden.owner_notices] == [None]
    assert hidden.failure_reason == CUT_REASON


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_with_auth_off_the_status_keeps_its_counts(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """With auth off no reader is hidden a row: the receipt answers what its census
    counted, as the host's own commands read it."""
    out = await _status(monkeypatch, _ledger_row(scope_type, scope_value, hidden=True))
    receipt = _receipt(hidden=True)
    assert not out.model_dump().get("counts_withheld")
    assert (out.residue_count, out.residue, out.census) == (
        3,
        receipt["residue"],
        receipt["census"],
    )
    assert out.copies_reached is not None and len(out.copies_reached) == len(receipt["reached"])
    assert out.failure_reason == receipt["reason"]


async def test_the_list_a_principal_reads_is_the_same_with_and_without_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `erasure.list`, read with a token, answers a residue count, a reversal
    count or the counts a residue failure wrote that a hidden row moves, for any of the
    three scopes. With auth off the rows keep them."""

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
    plain = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    hidden = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    assert hidden.model_dump() == plain.model_dump()
    assert {(r.residue_count, r.reversals_count, r.counts_withheld) for r in hidden.rows} == {
        (0, 0, True)
    }
    assert {r.failure_reason for r in hidden.rows} == {CUT_REASON}

    set_current_auth(None)
    pages.append(page(True))
    kept = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    assert {(r.residue_count, r.reversals_count) for r in kept.rows} == {(3, 2)}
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
    monkeypatch.setattr(label_reach, "plan_detail", no_plan)
    monkeypatch.setattr(handlers, "saga_session", no_session)
    monkeypatch.setattr(handlers, "begin_erasure", begin)
    monkeypatch.setattr(handlers, "_run_recorded", run)


async def _request(scope_type: str, scope_value: str) -> tuple[ErasureRequestOutput, bool]:
    """The answer, and whether the request held its store figures back."""
    with request_work.bind(request_work.RequestWork()):
        out = await handlers.handle_erasure_request(
            ErasureRequestInput(
                org=ORG, scope_type=scope_type, scope_value=scope_value, requester="r"
            )
        )
        return out, request_work.store_parts_withheld()


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_the_request_a_principal_makes_answers_the_same_with_and_without_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when `erasure.request` with a token answers its steps' rows, its residue, its
    census, the stores reached or the counts its residue failure wrote, or carries its
    statements' figures, each of which a hidden row moves: its steps delete the shadow's
    rows of every label set and the org's idempotency rows and transfer bundles. With auth
    off the answer keeps them."""
    set_current_auth(ADMIN)
    _request_stubs(monkeypatch, hidden=False)
    plain, plain_held = await _request(scope_type, scope_value)
    _request_stubs(monkeypatch, hidden=True)
    hidden, hidden_held = await _request(scope_type, scope_value)
    assert hidden.model_dump() == plain.model_dump()
    assert (hidden.erasure_id, hidden.status, hidden.verified_at) == ("e1", "failed", ENDED)
    assert hidden.counts_withheld is True
    assert {s.rows_affected for s in hidden.steps} == {0}
    assert (hidden.residue_count, hidden.residue, hidden.census) == (0, {}, None)
    assert (hidden.copies_reached, hidden.failure_reason) == (None, CUT_REASON)
    assert plain_held and hidden_held

    set_current_auth(None)
    kept, held = await _request(scope_type, scope_value)
    assert not kept.model_dump().get("counts_withheld")
    assert (kept.residue_count, kept.census) == (3, _receipt(hidden=True)["census"])
    assert not held


def _subjects(hidden: bool) -> list[dict[str, Any]]:
    """The subjects of an `erasure.completed`, an `erasure.failed` and an
    `erasure.abandoned` row, as the saga and the recovery worker build them."""
    r = _receipt(hidden)
    return [
        {
            "erasure_id": "e1",
            "steps": r["steps"],
            "census": r["census"],
            "reach_extra": r["reach_extra"],
        },
        {"erasure_id": "e1", "error": r["reason"], "steps_completed": ["a"]},
        {
            "erasure_id": "e1",
            "last_error": f"max_attempts (5) exceeded; last: {r['reason']}",
            "residue_count": sum(r["residue"].values()),
            "completed_steps": ["a"],
        },
    ]


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
def test_an_audit_row_is_the_same_with_and_without_a_hidden_row(
    scope_type: str, scope_value: str
) -> None:
    """Fails when an audit row of a namespace, namespace-list or user erasure keeps a count
    a hidden row moves: its steps' rows, its census, the rows the stores past its census
    held, its residue count or the counts its residue failure wrote. `audit.list` serves the
    row to the namespace's admins, who are no more served the shadow's rows of every label
    set, nor the org's idempotency and transfer rows, than the receipt's readers. The saga
    writes it with no caller to judge, so it keeps no count for anyone. A speaker erasure's
    row is its own rule's and keeps them."""
    row = {"scope_type": scope_type, "mirror_marked": False}
    plain = [receipts.audit_subject(row, s) for s in _subjects(hidden=False)]
    hidden = [receipts.audit_subject(row, s) for s in _subjects(hidden=True)]
    assert hidden == plain
    completed, failed, abandoned = hidden
    assert completed["census"] is None
    assert {s["rows_affected"] for s in completed["steps"]} == {0}
    assert {(e["residue"], e["rows"]) for e in completed["reach_extra"]} == {(None, None)}
    assert failed["error"] == CUT_REASON
    assert abandoned["residue_count"] == 0
    assert abandoned["last_error"] == f"max_attempts (5) exceeded; last: {CUT_REASON}"
    speaker = {"scope_type": "speaker", "mirror_marked": False}
    assert [receipts.audit_subject(speaker, s) for s in _subjects(True)] == _subjects(True)


async def test_a_completed_namespace_saga_writes_its_audit_row_without_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `erasure.completed` row a namespace saga writes keeps a step's rows,
    its census, or what the stores past its census held: the steps counted rows, so the
    row would carry them."""
    run = saga_runner(monkeypatch)
    rows: dict[str, dict[str, Any]] = {}

    async def emit(*, event_type: str, subject: dict[str, Any], **_: Any) -> None:
        rows[event_type] = subject

    monkeypatch.setattr("server.observability.audit.emit", emit)
    await run("namespace", "team")
    out = run.last["out"]
    assert out.status == "completed"
    assert any(s.rows_affected for s in out.steps)
    subject = rows["erasure.completed"]
    assert subject["census"] is None
    assert [s["step"] for s in subject["steps"]] == [s.step for s in out.steps]
    assert {s["rows_affected"] for s in subject["steps"]} == {0}
    assert all(e["residue"] is None and e["rows"] is None for e in subject["reach_extra"])


def test_every_receipt_s_scope_is_judged() -> None:
    """Fails when a scope's counts go to a reader the rule has not judged: a session's are
    withheld from every reader, the other non-person scopes' from a caller with a
    principal, and a speaker receipt's are its own rule's."""
    judged = {
        (s, caller): receipts.counts_withheld(s, caller=caller)
        for s in ("namespace", "namespace_list", "user_id", "session", "speaker")
        for caller in (True, False)
    }
    assert judged == {
        ("namespace", True): True,
        ("namespace", False): False,
        ("namespace_list", True): True,
        ("namespace_list", False): False,
        ("user_id", True): True,
        ("user_id", False): False,
        ("session", True): True,
        ("session", False): True,
        ("speaker", True): False,
        ("speaker", False): False,
    }


def test_a_mirror_receipt_says_its_counts_are_withheld() -> None:
    """A mirror's receipt is codes only for every reader (`codes_only`): its answer says
    so too."""
    out = receipts.codes_only({"residue_count": 2, "counts_withheld": False})
    assert (out["residue_count"], out["counts_withheld"]) == (0, True)
