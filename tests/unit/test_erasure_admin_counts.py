"""The counts of a namespace or namespace-list erasure an org admin is told, and those it
is not (docs/architecture/labels.md#erasure-receipts).

A completed receipt answers an org admin of the org the rows of each step and store that
hold only the erased namespaces' rows it is served, once the request recorded, before its
steps, that the org held no labelled row, and the run that completed the saga recorded it
again; each erased name an org admin's reach does not open by itself the admin must read.
Every other step and store (the org's idempotency rows, the rows of other namespaces that
quote the scope's, the turns of other writers, one the table does not name) stays
withheld, and so does the instance-transfer step unless the admin is a platform admin too. Each case
compares the answer with and without a row the admin is not served. Any other caller, a
receipt an older build wrote or completed, and a receipt whose state lets no count through
answer no count. CH-free."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import directory as directory_mod
from server.auth import namespace_labels
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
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

ORG = "acme"
ENDED = datetime(2000, 1, 1, 12, 0, 0)
LATER = datetime(2000, 1, 1, 12, 5, 0)
STAMP = receipts.reached_stamp(ENDED)
ORG_ADMIN = AuthInfo(
    subject="owner@example.com",
    org=ORG,
    namespaces=("*",),
    roles=(Role.ORG_ADMIN,),
    is_service_account=False,
)
PLATFORM_ORG_ADMIN = replace(ORG_ADMIN, roles=(Role.ORG_ADMIN, Role.PLATFORM_ADMIN))
NAMESPACE_ADMIN = AuthInfo(
    subject="admin@example.com",
    org=ORG,
    namespaces=("team", "ops"),
    roles=(Role.ADMIN,),
    is_service_account=False,
)
SCOPES = [("namespace", "team"), ("namespace_list", json.dumps(["ops", "team"]))]
SCOPE_IDS = ["namespace", "namespace_list"]
# The state a request recorded and the completing run stamped, in an org with no labelled
# row, of names none of which an org admin's reach leaves out.
CLEAR: dict[str, Any] = {"labels": False, "hidden": [], "at": STAMP}


def _reached(hidden: bool) -> list[dict[str, Any]]:
    """The stores a completed run reached: its census left nothing in any, and a row the
    admin is not served (an idempotency row of another caller, another namespace's answer
    quoting the scope's memory, a transfer bundle, a turn another writer wrote outside the
    admin's session reach) moves the rows its step removed."""
    extra = 1 if hidden else 0
    return [
        {"store": "loom.memory", "residue": 0, "rows": 5, "step": "memory.tombstone"},
        {
            "store": "loom.conversations",
            "residue": 0,
            "rows": 3 + extra,
            "step": "conversations.tombstone",
        },
        {
            "store": "loom.idempotency",
            "residue": 0,
            "rows": 7 + extra,
            "step": "idempotency.delete",
        },
        {
            "store": "loom.code_answers",
            "residue": 0,
            "rows": 2 + extra,
            "step": "code_answers.delete",
        },
        {
            "store": "loom.instance_transfer_orgs",
            "residue": 0,
            "rows": 1 + extra,
            "step": "instance_transfers.drop",
        },
        {
            "store": receipts.PROCESS_CACHES,
            "residue": 0,
            "rows": None,
            "step": "",
            "gone_by": ENDED,
            "note": "ttl",
        },
    ]


def _census() -> dict[str, int]:
    keys = [e["store"] for e in _reached(False) if e["store"] != receipts.PROCESS_CACHES]
    return dict.fromkeys(keys, 0)


def _detail(hidden: bool, state: dict[str, Any] | None) -> dict[str, Any]:
    notice = {
        "source_id": "s1",
        "namespace": "team",
        "source": "crm",
        "documents": 4,
        "channel": "none",
        "state": "failed",
        "reason": "no_channel",
    }
    detail: dict[str, Any] = {
        receipts.COPIES_REACHED: _reached(hidden),
        receipts.REACHED_AT: STAMP,
        label_reach.OUTSIDE_KEY: 0,
        owner_notices.DETAIL_KEY: [notice],
    }
    if state is not None:
        detail["count_state"] = state
    return detail


def _row(
    scope_type: str,
    scope_value: str,
    *,
    hidden: bool,
    state: dict[str, Any] | None = CLEAR,
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "id": "e1",
        "org": ORG,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "human:owner@example.com",
        "status": status,
        "current_step": 99 if status == "completed" else 14,
        "requested_at": ENDED,
        "completed_at": ENDED,
        "failure_reason": "" if status == "completed" else "code_answers.delete: Timeout",
        "residue_count": 0,
        "residue": "{}",
        "verified_at": ENDED,
        "census": json.dumps(_census()),
        "detail": json.dumps(_detail(hidden, state), default=str),
        "steps_completed": [label_reach.STEP, "memory.tombstone"],
        "steps_completed_count": 2,
        "reversals_count": 1,
        "mirror_marked": False,
    }


def _holds(*_: Any) -> hold_waits.HoldFields:
    return hold_waits.HoldFields(
        held_skipped=3,
        waiting_on_holds=[{"hold_id": "H-7", "namespace": "team", "documents": 2, "turns": 0}],
        holds_partial=False,
    )


class _Directory:
    """`restricted` are the org's restricted namespaces; no namespace is a repository."""

    def __init__(self, restricted: frozenset[str] = frozenset()) -> None:
        self.restricted = restricted

    async def restricted_set(self, org: str) -> frozenset[str]:
        return self.restricted

    def restricted_code_namespaces(self, org: str) -> set[str]:
        return set()

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace in self.restricted

    async def is_repository(self, org: str, namespace: str, **_: Any) -> bool:
        return False


@pytest.fixture(autouse=True)
def _reads(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def none_left(*_: Any, **__: Any) -> tuple[list[Any], bool]:
        return [], False

    async def fields(op: str, org: str, erasures: Any) -> dict[str, hold_waits.HoldFields]:
        return {e[0]: _holds() for e in erasures}

    async def no_labels(org: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(handlers, "_hold_fields", fields)
    monkeypatch.setattr(handlers, "_sources_left", none_left)
    monkeypatch.setattr(handlers, "written_left", none_left)
    monkeypatch.setattr(namespace_labels, "labelled_names", no_labels)
    kept = directory_mod._directory
    directory_mod.use_directory(_Directory())  # type: ignore[arg-type]
    set_current_auth(None)
    yield
    set_current_auth(None)
    directory_mod.use_directory(kept)


async def _status(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> Any:
    async def fetch(erasure_id: str) -> dict[str, Any]:
        return row

    async def readable(row: Any, detail: Any) -> bool:
        return True

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", readable)
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id="e1"))


def _counts(out: Any) -> dict[str, tuple[int | None, int | None]]:
    return {c.store: (c.residue, c.rows) for c in out.copies_reached or []}


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_an_org_admin_reads_the_counts_of_the_scope_s_own_stores_and_no_other(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when `erasure.status` withholds from an org admin the rows and residue of a
    store only the erased namespaces hold, all of it rows the admin reads (the memories,
    the process caches), the documents a hold keeps there or its sources' copies, in an
    org that held no labelled row; or when it tells the admin a count a row it is not
    served moves: the org's idempotency rows, another namespace's answers, the instance
    transfers, other writers' turns, the rows of other namespaces a label reach plan left
    outside, or the census, which names their keys."""
    set_current_auth(ORG_ADMIN)
    plain = await _status(monkeypatch, _row(scope_type, scope_value, hidden=False))
    hidden = await _status(monkeypatch, _row(scope_type, scope_value, hidden=True))
    assert hidden.model_dump() == plain.model_dump()
    assert _counts(hidden) == {
        "loom.memory": (0, 5),
        "loom.conversations": (None, None),
        "loom.idempotency": (None, None),
        "loom.code_answers": (None, None),
        "loom.instance_transfer_orgs": (None, None),
        receipts.PROCESS_CACHES: (0, None),
    }
    assert hidden.counts_withheld is True
    assert hidden.census is None
    assert (hidden.residue_count, hidden.residue) == (0, {})
    assert hidden.held_skipped == 3
    assert [(w.hold_id, w.documents) for w in hidden.waiting_on_holds or []] == [("H-7", 2)]
    assert [n.documents for n in hidden.owner_notices] == [4]
    assert hidden.derived_outside_scope is None


async def test_a_platform_admin_who_is_an_org_admin_also_reads_the_instance_transfers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org admin who wields platform_admin is withheld the rows of the
    instance-transfer step, whose bundles it reads, or is told the idempotency rows of
    every caller, which no principal is served."""
    set_current_auth(PLATFORM_ORG_ADMIN)
    out = await _status(monkeypatch, _row("namespace", "team", hidden=True))
    counts = _counts(out)
    assert counts["loom.instance_transfer_orgs"] == (0, 2)
    assert counts["loom.memory"] == (0, 5)
    assert counts["loom.idempotency"] == (None, None)


# The stores of the conversation step, each holding turns or what they derive.
CONVERSATION_STORES = (
    "loom.conversations",
    "loom.conversation_threads",
    "loom.conversation_embeddings",
)


async def test_an_org_admin_is_told_no_count_of_the_turns_another_writer_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org admin is told how many turns, threads or turn embeddings the
    erasure removed. The erased namespace holds turns `writer@example.com` wrote, and a
    caller reads another writer's turns only within its session reach, which an org
    admin's role does not widen: those rows move counts the admin is not served, while the
    memories' rows are told."""
    set_current_auth(ORG_ADMIN)
    row = _row("namespace", "team", hidden=True)
    detail = json.loads(row["detail"])
    detail[receipts.COPIES_REACHED] += [
        {"store": store, "residue": 0, "rows": rows, "step": "conversations.tombstone"}
        for store, rows in (("loom.conversation_threads", 1), ("loom.conversation_embeddings", 4))
    ]
    row["detail"] = json.dumps(detail, default=str)
    counts = _counts(await _status(monkeypatch, row))
    assert {store: counts[store] for store in CONVERSATION_STORES} == dict.fromkeys(
        CONVERSATION_STORES, (None, None)
    )
    assert counts["loom.memory"] == (0, 5)


async def test_an_org_admin_reads_a_restricted_name_s_counts_only_while_it_reads_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restricted namespace the request recorded as one an org admin's reach does not
    open: the admin who reads it now is told its counts; one an org-wide read hides it
    from, and any admin once the name is no longer restricted (gone with the erasure), is
    told none."""
    state = {**CLEAR, "hidden": ["team"]}
    shown = {"team": True}

    async def shows(gate: Any, ns: str) -> bool:
        return shown[ns]

    monkeypatch.setattr(auth_context, "org_wide_read_shows", shows)
    directory_mod.use_directory(_Directory(frozenset({"team"})))  # type: ignore[arg-type]
    set_current_auth(ORG_ADMIN)
    told = await _status(monkeypatch, _row("namespace", "team", hidden=True, state=state))
    assert _counts(told)["loom.memory"] == (0, 5)

    shown["team"] = False
    hidden = await _status(monkeypatch, _row("namespace", "team", hidden=True, state=state))
    assert _counts(hidden)["loom.memory"] == (None, None)
    assert hidden.held_skipped is None

    shown["team"] = True
    directory_mod.use_directory(_Directory())  # type: ignore[arg-type]
    gone = await _status(monkeypatch, _row("namespace", "team", hidden=True, state=state))
    assert _counts(gone)["loom.memory"] == (None, None)


# Receipts whose counts no principal is told, each with the caller who reads it.
WITHHELD: dict[str, tuple[AuthInfo, dict[str, Any]]] = {
    "labelled_rows": (ORG_ADMIN, {"state": {**CLEAR, "labels": True}}),
    "older_build": (ORG_ADMIN, {"state": None}),
    "not_recorded_again": (ORG_ADMIN, {"state": {**CLEAR, "at": ""}}),
    "completed_by_another_run": (
        ORG_ADMIN,
        {"state": {**CLEAR, "at": receipts.reached_stamp(LATER)}},
    ),
    "failed": (ORG_ADMIN, {"status": "failed"}),
    "namespace_admin": (NAMESPACE_ADMIN, {}),
    "unknown_shape": (ORG_ADMIN, {"state": {**CLEAR, "labels": "no"}}),
}


@pytest.mark.parametrize("case", sorted(WITHHELD))
async def test_a_receipt_whose_state_or_reader_lets_no_count_through_answers_none(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A receipt answers no count, as `receipts.uncounted` cuts it, to a caller who is no
    org admin, and to any caller when its org may hold a labelled row, its state is missing
    (a row an older build registered), was not recorded again
    by the run that completed it (an older build's run, or another run since), is in a
    shape this build does not read, or the saga did not complete."""
    auth, kw = WITHHELD[case]
    set_current_auth(auth)
    out = await _status(monkeypatch, _row("namespace", "team", hidden=True, **kw))
    assert out.counts_withheld is True
    assert set(_counts(out).values()) == {(None, None)}
    assert (out.census, out.held_skipped) == (None, None)
    assert [w.documents for w in out.waiting_on_holds or []] == [0]
    assert [n.documents for n in out.owner_notices] == [None]


async def test_with_auth_off_the_status_keeps_every_count(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _status(monkeypatch, _row("namespace", "team", hidden=True))
    assert out.counts_withheld is False
    assert _counts(out)["loom.idempotency"] == (0, 8)
    assert out.census == _census()


async def test_the_list_tells_an_org_admin_a_completed_row_s_counts_and_not_a_failed_one_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `erasure.list` withholds from an org admin a completed namespace row's
    reversals and held documents, which only the scope's namespaces hold, or tells it a
    failed row's, whose counts take every store."""

    async def scope(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    def listed(r: dict[str, Any]) -> dict[str, Any]:
        state = json.loads(r["detail"]).get("count_state")
        return {**r, "count_state": "" if state is None else json.dumps(state)}

    rows = [
        listed({**_row("namespace", "team", hidden=True), "id": "e0"}),
        listed({**_row("namespace", "team", hidden=True, status="failed"), "id": "e1"}),
        listed({**_row("namespace", "team", hidden=True, state=None), "id": "e2"}),
    ]

    async def page(org: str, **_: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in rows]

    monkeypatch.setattr(handlers, "_list_scope", scope)
    monkeypatch.setattr(erasure_ledger, "list_requests", page)
    set_current_auth(ORG_ADMIN)
    out = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    told = {r.erasure_id: (r.counts_withheld, r.reversals_count, r.held_skipped) for r in out.rows}
    assert told == {"e0": (False, 1, 3), "e1": (True, 0, None), "e2": (True, 0, None)}


def _request_stubs(
    monkeypatch: pytest.MonkeyPatch, hidden: bool, *, labels: bool = False
) -> dict[str, str]:
    """`erasure.request` of a completed namespace saga: the detail its registration got,
    which the stub's run stamps as the completing run does, is kept in the dict returned."""
    seen: dict[str, str] = {}
    extra = 1 if hidden else 0

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def admin(*_: Any, **__: Any) -> bool:
        return True

    async def no_plan(*_: Any, **__: Any) -> str:
        return ""

    async def may_hold(org: str) -> bool:
        return labels

    @asynccontextmanager
    async def no_session() -> Any:
        yield

    async def begin(input: ErasureRequestInput, *, detail: str = "", **_: Any) -> Any:
        seen["registered"] = detail
        row = {"mirror_marked": False, "scope_type": input.scope_type, "org": ORG, "detail": detail}
        return input, row, "e1", ENDED

    async def run(input: Any, row: dict[str, Any], erasure_id: str, now: Any, **_: Any) -> Any:
        detail = json.loads(row["detail"] or "{}")
        if "count_state" in detail:  # the completing run records it again, stamped
            detail["count_state"]["at"] = STAMP
        row["detail"] = json.dumps(detail)
        return ErasureRequestOutput(
            erasure_id=erasure_id,
            status="completed",
            steps=[
                {"step": "memory.tombstone", "rows_affected": 5},
                {"step": "conversations.tombstone", "rows_affected": 3 + extra},
                {"step": "idempotency.delete", "rows_affected": 7 + extra},
                {"step": "instance_transfers.drop", "rows_affected": extra},
                {"step": "verify.residue", "rows_affected": 0},
            ],
            requested_at=ENDED,
            completed_at=ENDED,
            verified_at=ENDED,
            census=_census(),
            copies_reached=_reached(hidden),
        )

    monkeypatch.setattr(handlers, "_admin_of_scope_namespace", admin)
    monkeypatch.setattr(hold_waits, "require_holds_rollout", nothing)
    monkeypatch.setattr(label_reach, "plan_detail", no_plan)
    monkeypatch.setattr(namespace_labels, "may_hold_labelled_rows_now", may_hold)
    monkeypatch.setattr(handlers, "saga_session", no_session)
    monkeypatch.setattr(handlers, "begin_erasure", begin)
    monkeypatch.setattr(handlers, "_run_recorded", run)
    return seen


def _request(scope_type: str, scope_value: str) -> Callable[[], Any]:
    return lambda: handlers.handle_erasure_request(
        ErasureRequestInput(org=ORG, scope_type=scope_type, scope_value=scope_value, requester="r")
    )


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_the_org_admin_who_requests_an_erasure_reads_its_scope_s_step_rows(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str
) -> None:
    """Fails when `erasure.request` withholds from the org admin who made it the rows of a
    step that deletes only the erased namespaces' rows it reads, or tells it the rows of a
    step a row it is not served moves (another writer's turns among them), or when the
    request registers the saga without the state it read before any step."""
    set_current_auth(ORG_ADMIN)
    seen = _request_stubs(monkeypatch, hidden=False)
    plain = await _request(scope_type, scope_value)()
    _request_stubs(monkeypatch, hidden=True)
    hidden = await _request(scope_type, scope_value)()
    assert hidden.model_dump() == plain.model_dump()
    assert [(s.step, s.rows_affected, s.notes) for s in hidden.steps] == [
        ("memory.tombstone", 5, ""),
        ("conversations.tombstone", 0, "withheld"),
        ("idempotency.delete", 0, "withheld"),
        ("instance_transfers.drop", 0, "withheld"),
        ("verify.residue", 0, "withheld"),
    ]
    assert json.loads(seen["registered"] or "{}").get("count_state") == {
        "labels": False,
        "hidden": [],
        "at": "",
    }
    assert _counts(hidden)["loom.memory"] == (0, 5)
    assert _counts(hidden)["loom.idempotency"] == (None, None)
    assert (hidden.counts_withheld, hidden.census, hidden.held_skipped) == (True, None, 3)


async def test_a_request_in_an_org_that_may_hold_a_labelled_row_answers_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org's label state is read before the steps: an org that may hold a labelled row
    answers its org admin no step's rows, a shadow's rows of every label set among them."""
    set_current_auth(ORG_ADMIN)
    _request_stubs(monkeypatch, hidden=True, labels=True)
    out = await _request("namespace", "team")()
    assert {s.rows_affected for s in out.steps} == {0}
    assert set(_counts(out).values()) == {(None, None)}
    assert out.held_skipped is None
