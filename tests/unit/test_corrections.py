"""Corrections: the id, the reference rules, the fleet gate, opening and resuming, who
reads and lists them, and cancelling one, with the store, the leases and the reference
reads replaced."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth.jwt import AuthInfo
from server.core.cursors import encode_bound_cursor
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import honours_read_scope
from server.knowledge.api.models_corrections import (
    KnowledgeCorrectionsCancelInput,
    KnowledgeCorrectionsGetInput,
    KnowledgeCorrectionsListInput,
    KnowledgeCorrectionsOpenInput,
)
from server.knowledge.app import corrections as corrections_app
from server.knowledge.app import record_writes, report_refs
from server.knowledge.app.report_refs import RefRead
from server.knowledge.domain import corrections as rules
from server.knowledge.store import corrections as corrections_store
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.test_knowledge_reports import _Fleet

ORG, NS = "o", "ns"
MEMORY = f"memory:{uuid.UUID(int=7)}"
ROOT = Path(__file__).resolve().parents[2]
MOVED = ("_require_rollout", "_stamped", "_person", "_maintainer", "_claim", "_fenced_insert")
_EVERY_REPLICA = corrections_app.every_replica_stores_corrections


class _Store:
    """loom.corrections as its latest versions, and what each reference reads as."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.inserts: list[dict[str, Any]] = []
        self.fences: list[list[str]] = []
        self.claims: list[str] = []
        # A reference nobody reads, and one only an admin reads.
        self.missing: set[str] = set()
        self.admin_only: set[str] = set()
        self.reads: list[list[str]] = []
        self.listings: list[dict[str, Any]] = []

    async def latest(self, org: str, namespace: str, correction_id: str, **_: Any) -> Any:
        row = self.rows.get(correction_id)
        return dict(row) if row else None

    async def newest_attempt(self, org: str, namespace: str, low: str, high: str, **_: Any) -> Any:
        ids = sorted(i for i in self.rows if low <= i < high)
        return dict(self.rows[ids[-1]]) if ids else None

    async def insert_version(self, row: dict[str, Any], **_: Any) -> None:
        stored = {c: row[c] for c in corrections_store.COLUMNS}
        self.inserts.append(stored)
        self.rows[row["correction_id"]] = stored

    async def list_corrections(self, org: str, namespace: str, **asked: Any) -> Any:
        """Every stored row, newest id first, cut at the limit: the statement's filters
        are its own and run as SQL in test_corrections_list_sql.py."""
        self.listings.append(asked)
        rows = sorted(self.rows.values(), key=lambda r: r["correction_id"], reverse=True)
        return [{**r, "interrupted": False} for r in rows][: asked["limit"]]

    async def read_each(
        self, scope: dict[str, Any], refs: list[str], *, admin: bool, person: str | None
    ) -> list[RefRead | None]:
        self.reads.append(list(refs))
        return [
            None
            if ref in self.missing or (ref in self.admin_only and not admin)
            else RefRead(3, "a" * 64, "bob" if ref.startswith("report:") else "")
            for ref in refs
        ]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    s = _Store()
    for name in ("latest", "newest_attempt", "insert_version", "list_corrections"):
        monkeypatch.setattr(corrections_store, name, getattr(s, name))
    monkeypatch.setattr(report_refs, "read_each", s.read_each)
    monkeypatch.setattr(
        corrections_app, "every_replica_stores_corrections", AsyncMock(return_value=True)
    )

    @asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        s.claims.append(name)
        yield True

    monkeypatch.setattr(record_writes.leases, "holding", holding)

    @asynccontextmanager
    async def fenced(names: list[str], **_: Any) -> AsyncIterator[Any]:
        s.fences.append(names)
        yield lambda _uncertain: None

    monkeypatch.setattr(record_writes.lease_writes, "fenced_many", fenced)

    async def same(org: str, subject: str) -> str:
        return subject

    monkeypatch.setattr(record_writes, "folded_person", same)

    async def no_grant(org: str, namespace: str, subject: str) -> None:
        """The namespace holds no grant row, so a token's claim decides its role."""

    monkeypatch.setattr("server.auth.authz.grant_role_for", no_grant)
    _erasure(monkeypatch, False)
    return s


def _erasure(monkeypatch: pytest.MonkeyPatch, running: bool) -> list[set[str] | None]:
    asked: list[set[str] | None] = []

    async def since(org: str, namespace: str, since_s: int, people: set[str] | None) -> bool:
        asked.append(people)
        return running

    monkeypatch.setattr("server.knowledge.app.gaps.erasure_since", since)
    return asked


def _as(monkeypatch: pytest.MonkeyPatch, subject: str | None, role: Role = Role.WRITER) -> None:
    auth = (
        None
        if subject is None
        else AuthInfo(
            subject=subject, org=ORG, namespaces=(NS,), roles=(role,), is_service_account=False
        )
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


def _open(**kw: Any) -> Any:
    body = {"org": ORG, "namespace": NS, "inputs": ["report:r1", MEMORY], **kw}
    return asyncio.run(
        corrections_app.handle_knowledge_corrections_open(KnowledgeCorrectionsOpenInput(**body))
    )


def _get(correction_id: str) -> Any:
    return asyncio.run(
        corrections_app.handle_knowledge_corrections_get(
            KnowledgeCorrectionsGetInput(org=ORG, namespace=NS, correction_id=correction_id)
        )
    )


def test_the_id_is_the_same_for_the_same_opener_and_inputs_in_any_order() -> None:
    base = rules.base_id(ORG, NS, "human:alice", ["report:r1", MEMORY])
    assert base == rules.base_id(ORG, NS, "human:alice", [MEMORY, "report:r1"])
    assert base.startswith("cor-") and len(base) == 24
    others = {
        rules.base_id(ORG, NS, "human:bob", ["report:r1", MEMORY]),
        rules.base_id(ORG, "other", "human:alice", ["report:r1", MEMORY]),
        rules.base_id("p", NS, "human:alice", ["report:r1", MEMORY]),
        rules.base_id(ORG, NS, "human:alice", ["report:r1"]),
    }
    assert base not in others and len(others) == 4
    cid = rules.correction_id(base, 3)
    assert cid == f"{base}-03" and re.fullmatch(rules.ID_PATTERN, cid)
    low, high = rules.attempt_range(base)
    # Every attempt of the base, and no id of a base that only starts the same.
    assert all(low <= rules.correction_id(base, n) < high for n in (1, 20))
    assert not low <= f"{base}0-01" < high


def test_interrupted_is_computed_from_idle_time(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = datetime(2030, 1, 1, 12, 0, 0)
    assert not rules.interrupted("open", at, 60, at + timedelta(seconds=60))
    assert rules.interrupted("open", at, 60, at + timedelta(seconds=61))
    assert not rules.interrupted("closed", at, 60, at + timedelta(days=1))
    assert not rules.interrupted("cancelled", at, 60, at + timedelta(days=1))
    # Through the read: the clock moves and nothing is written.
    clock = [at]
    monkeypatch.setattr(corrections_app, "naive_utc_now", lambda: clock[0])
    _as(monkeypatch, "alice")
    cid = _open(limits={"max_idle_s": 120}).correction.correction_id
    assert not _get(cid).correction.interrupted
    clock[0] = at + timedelta(seconds=121)
    assert _get(cid).correction.interrupted
    assert len(store.inserts) == 1
    store.rows[cid]["state"] = "closed"
    assert not _get(cid).correction.interrupted


def test_the_report_record_still_writes_through_the_shared_helpers() -> None:
    tree = ast.parse((ROOT / "server/knowledge/app/reports.py").read_text(encoding="utf-8"))
    defined = {
        n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert not defined & set(MOVED)
    shared = {name.lstrip("_") for name in MOVED}
    assert shared <= set(vars(record_writes))


def test_the_migration_constant_names_the_table_s_file() -> None:
    migrations = ROOT / "schemas" / "migrations"
    assert (migrations / f"{rules.CORRECTIONS_MIGRATION:03d}_corrections.sql").exists()


@pytest.mark.parametrize("deployment", [False, True])
def test_writes_wait_for_the_fleet(
    store: _Store, monkeypatch: pytest.MonkeyPatch, deployment: bool
) -> None:
    from server.core import ch, instances
    from server.settings import settings

    at = rules.CORRECTIONS_MIGRATION
    fleet = _Fleet(
        [
            {"deployment": int(deployment), "schema_version": at},
            {"deployment": int(not deployment), "schema_version": at - 1},
        ]
    )
    monkeypatch.setattr(settings, "deployment", deployment)
    monkeypatch.setattr(ch, "get_client", lambda: fleet)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": at}])
    monkeypatch.setattr(corrections_app, "every_replica_stores_corrections", _EVERY_REPLICA)
    _as(monkeypatch, "alice")
    with pytest.raises(OverloadedError) as refused:
        _open()
    assert refused.value.extra["retry_after_s"] == 30 and store.inserts == []
    # A replica of this deployment kind one migration behind holds the open too.
    fleet.rows[0]["schema_version"], fleet.rows[1]["schema_version"] = at - 1, at
    with pytest.raises(OverloadedError):
        _open()
    # No fleet view is no fleet.
    fleet.rows.clear()
    with pytest.raises(OverloadedError):
        _open()
    assert store.inserts == []
    fleet.rows.extend({"deployment": d, "schema_version": at} for d in (0, 1))
    assert _open().correction.state == "open"


@pytest.mark.parametrize(
    "inputs",
    [
        ["suite:s1"],
        ["report:r1", "report:r1"],
        [f"run:r{n}" for n in range(11)],
        ["memory:not-a-uuid"],
        ["memory:ABCDEF00-0000-4000-8000-000000000007"],
        ["report:" + "r" * 65],
        ["document:" + "d" * 513],
        ["run:"],
        ["no-kind"],
        [],
    ],
)
def test_a_reference_of_an_unknown_kind_or_form_is_refused(
    store: _Store, monkeypatch: pytest.MonkeyPatch, inputs: list[str]
) -> None:
    with pytest.raises(rules.CorrectionRefused):
        rules.check_inputs(inputs)
    _as(monkeypatch, "alice")
    with pytest.raises((ValidationError, PydanticValidationError)):
        _open(inputs=inputs)
    assert store.inserts == [] and store.reads == []


def test_each_kind_is_a_reference_and_a_document_keeps_its_address_whole() -> None:
    refs = [
        "report:r1",
        MEMORY,
        "document:https://example.com/a:b",
        "gap:g1",
        "run:r1",
        "reflection:r1",
    ]
    rules.check_inputs(refs)  # refuses none of the six kinds
    assert rules.split_ref(refs[2]) == ("document", "https://example.com/a:b")


def test_a_limit_out_of_range_is_refused() -> None:
    for limits in ({"max_stages": 21}, {"max_refs": 0}, {"max_usd": 1001}, {"max_idle_s": 59}):
        with pytest.raises(PydanticValidationError):
            KnowledgeCorrectionsOpenInput(org=ORG, namespace=NS, inputs=["run:r1"], limits=limits)


def test_open_stores_the_row_and_a_repeat_resumes_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    asked = _erasure(monkeypatch, False)
    out = _open(user_id="carol", run_id="-", limits={"max_usd": 2.5})
    first = out.correction
    assert not out.resumed and (first.version, first.attempt, first.state) == (1, 1, "open")
    row = store.rows[first.correction_id]
    assert (row["opened_by"], row["actor"], row["source_class"]) == (
        "human:alice",
        "human:alice",
        "asserted",
    )
    # The caller's person, the report's filer and the row's own user.
    assert row["people"] == ["alice", "bob", "carol"] and asked == [{"alice", "bob", "carol"}]
    assert row["report_ids"] == ["r1"] and row["run_id"] == ""
    assert json.loads(row["limits"]) == {"max_stages": 20, "max_refs": 50, "max_usd": 2.5}
    assert json.loads(row["inputs"]) == [
        {"ref": "report:r1", "kind": "report", "revision": 3, "sha256": "a" * 64},
        {"ref": MEMORY, "kind": "memory", "revision": 3, "sha256": "a" * 64},
    ]
    assert store.fences == [[rules.writer_lease_name(ORG)]]
    assert first.inputs[1].revision_text == "3" and first.limits.max_idle_s == 3600
    assert (first.actions, first.action_reasons) == (["cancel"], {})
    # The repeat names the inputs in another order, other limits and a run: all ignored.
    again = _open(inputs=[MEMORY, "report:r1"], user_id="carol", run_id="r9", limits={})
    assert again.resumed and again.correction == first
    assert len(store.inserts) == 1 and len(store.reads) == 1
    assert store.claims[0] == store.claims[1] == rules.claim_name(ORG, NS, first.correction_id[:-3])


def test_a_finished_correction_is_followed_by_the_next_attempt_until_the_twentieth(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    first = _open().correction
    store.rows[first.correction_id]["state"] = "closed"
    store.rows[first.correction_id]["plan_state"] = "awaiting_review"
    # A plan that waits for review is still the opener's: the same attempt comes back.
    assert _open().resumed
    store.rows[first.correction_id]["plan_state"] = "applied"
    second = _open()
    assert not second.resumed and second.correction.attempt == 2
    assert second.correction.correction_id == first.correction_id[:-2] + "02"
    last = dict(store.rows[second.correction.correction_id], state="cancelled", attempt=20)
    last["correction_id"] = first.correction_id[:-2] + "20"
    store.rows[last["correction_id"]] = last
    store.rows[second.correction.correction_id]["state"] = "closed"
    before = len(store.inserts)
    with pytest.raises(PreconditionFailedError) as refused:
        _open()
    assert refused.value.to_detail()["reason"] == "attempts_exhausted"
    assert len(store.inserts) == before


def test_an_unreadable_input_refuses_the_open_as_an_absent_one(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    details = []
    for hidden in (store.missing, store.admin_only):
        hidden.add(MEMORY)
        with pytest.raises(ValidationError) as refused:
            _open()
        details.append(refused.value.to_detail())
        hidden.clear()
    assert details[0] == details[1]
    assert (details[0]["reason"], details[0]["index"]) == ("input_not_found", 1)
    assert store.inserts == []


def test_a_blank_opener_is_refused(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, None)
    with pytest.raises(ValidationError) as refused:
        _open()
    assert refused.value.to_detail()["reason"] == "signed_out"
    assert store.inserts == [] and store.reads == []


def test_an_erasure_that_reaches_the_row_stores_nothing(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    _erasure(monkeypatch, True)
    with pytest.raises(ErasureRunningError):
        _open()
    assert store.inserts == []


def test_a_contended_claim_asks_for_a_retry(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def held_elsewhere(name: str, **_: Any) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(record_writes.leases, "holding", held_elsewhere)
    _as(monkeypatch, "alice")
    with pytest.raises(OverloadedError) as refused:
        _open()
    assert refused.value.extra["retry_after_s"] == 1 and store.inserts == []


def test_only_the_opener_and_an_admin_read_a_correction(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id
    store.admin_only.add("report:r1")
    store.missing.add(MEMORY)
    # The opener reads the inputs as stored, without a read.
    reads = len(store.reads)
    mine = _get(cid).correction
    assert [i.ref for i in mine.inputs] == ["report:r1", MEMORY] and len(store.reads) == reads
    _as(monkeypatch, "bob")
    assert (
        _get(cid).model_dump()
        == _get(cid[:-2] + "09").model_dump()
        == {
            "found": False,
            "correction": None,
        }
    )
    _as(monkeypatch, "erin", Role.ADMIN)
    seen = _get(cid).correction
    assert seen.opened_by == "human:alice"
    # The admin reads the report now; the memory is gone, so only its kind is served.
    assert seen.inputs[0].model_dump() == mine.inputs[0].model_dump()
    assert seen.inputs[1].model_dump() == {
        "ref": "",
        "kind": "memory",
        "revision": 0,
        "revision_text": "0",
        "sha256": "",
    }


def test_an_admin_whose_person_cannot_be_resolved_still_reads(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app.people import PersonUnresolved

    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id

    async def unfolded(org: str, subject: str) -> str:
        raise PersonUnresolved("the directory could not be read")

    monkeypatch.setattr(record_writes, "folded_person", unfolded)
    _as(monkeypatch, "erin", Role.ADMIN)
    assert _get(cid).found
    _as(monkeypatch, "bob")
    with pytest.raises(BackendUnavailableError):
        _get(cid)


def test_a_memory_is_read_by_id_without_being_served(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.memory.store as memory_repo
    from server.memory.app import handlers

    live = SimpleNamespace(
        version=9,
        value="The plan is $10.",
        agent="cli",
        user_id="carol",
        session_id="-",
        status="active",
        requires_review=False,
        sensitivity="",
        expires_at=None,
    )
    past = datetime(2000, 1, 1)
    rows = {"live": live, "expired": SimpleNamespace(**{**vars(live), "sensitivity": "high"})}
    rows["expired"].expires_at = past
    asked: list[dict[str, Any]] = []

    async def get_by_id(memory_id: str, **kw: Any) -> Any:
        asked.append(kw)
        return rows.get(memory_id)

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    found = asyncio.run(handlers.readable_by_id(ORG, NS, "live"))
    assert found is not None and (found.version, found.user_id) == (9, "carol")
    assert found.content_sha256 == served_content_sha256(live.value)
    # A tombstoned or absent row, and a `high` row past its retention, read as nothing.
    assert asyncio.run(handlers.readable_by_id(ORG, NS, "absent")) is None
    assert asyncio.run(handlers.readable_by_id(ORG, NS, "expired")) is None
    # Read in the named namespace, inside the request's read scope.
    assert all(kw["org"] == ORG and kw["namespace"] == NS and "scope" in kw for kw in asked)


def test_a_server_job_opens_with_its_own_actor(store: _Store) -> None:
    caller = corrections_app.Caller("pipeline:curator", "", True)
    body = KnowledgeCorrectionsOpenInput(org=ORG, namespace=NS, inputs=["gap:g1"])
    out = asyncio.run(corrections_app.open_correction(body, caller))
    row = store.rows[out.correction.correction_id]
    assert (row["opened_by"], row["people"]) == ("pipeline:curator", [])
    read = asyncio.run(
        corrections_app.read_correction(ORG, NS, out.correction.correction_id, caller)
    )
    assert read.found and read.correction == out.correction


def test_the_ops_are_writer_ops_a_narrowed_token_cannot_reach() -> None:
    for name in ("open", "get", "list", "cancel"):
        op = OPERATIONS_BY_NAME[f"knowledge.corrections.{name}"]
        assert (op.required_role, op.idempotent, op.maturity) == (Role.WRITER, True, "experimental")
        # A cancel is a decision on a record and is audited; no other op of the family is.
        assert op.audit == (name == "cancel")
        assert not honours_read_scope(op.name)


def test_a_conflict_carries_its_free_fields_beside_the_hash() -> None:
    detail = PreconditionFailedError("no", reason="attempts_exhausted").to_detail()
    assert (detail["reason"], detail["current_sha256"]) == ("attempts_exhausted", "")
    assert "reason" not in PreconditionFailedError("no", current_sha256="a").to_detail()


# ---- the listing and the cancel


def _list(**kw: Any) -> Any:
    return asyncio.run(
        corrections_app.handle_knowledge_corrections_list(
            KnowledgeCorrectionsListInput(org=ORG, namespace=NS, **kw)
        )
    )


def _cancel(correction_id: str, reason: str = "The host stopped.") -> Any:
    return asyncio.run(
        corrections_app.handle_knowledge_corrections_cancel(
            KnowledgeCorrectionsCancelInput(
                org=ORG, namespace=NS, correction_id=correction_id, reason=reason
            )
        )
    )


def test_actions_name_only_registered_ops() -> None:
    assert rules._REVIEW_ACTIONS, "the table lists the review calls"
    for name, states in rules._REVIEW_ACTIONS.items():
        assert f"knowledge.corrections.{name}" in OPERATIONS_BY_NAME, name
        assert states <= {"open", "closed", "cancelled"}
    for state in ("open", "closed", "cancelled"):
        offered, refused = rules.actions({"state": state})
        assert set(offered) | set(refused) == set(rules._REVIEW_ACTIONS)


def test_cancel_is_offered_to_the_opener_and_an_admin_while_open(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rules.actions({"state": "open"}) == (["cancel"], {})
    for state in ("closed", "cancelled"):
        assert rules.actions({"state": state}) == ([], {"cancel": "state"})
    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id
    assert _get(cid).correction.actions == ["cancel"]
    _as(monkeypatch, "erin", Role.ADMIN)
    seen = _get(cid).correction
    assert (seen.actions, seen.action_reasons) == (["cancel"], {})
    _cancel(cid)
    after = _get(cid).correction
    assert (after.actions, after.action_reasons) == ([], {"cancel": "state"})


def test_a_cancel_writes_the_next_version_inside_the_fence(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    opened = _open().correction
    first = dict(store.rows[opened.correction_id])
    asked = _erasure(monkeypatch, False)
    _as(monkeypatch, "erin", Role.ADMIN)
    out = _cancel(opened.correction_id, "  The host stopped.\n").correction
    second = store.inserts[-1]
    assert {k for k in second if second[k] != first[k]} == {
        "version",
        "state",
        "reason",
        "decided_by",
        "actor",
        "updated_at",
    }
    assert (second["version"], second["state"], second["reason"]) == (
        2,
        "cancelled",
        "The host stopped.",
    )
    assert (second["decided_by"], second["actor"], second["source_class"]) == (
        "erin",
        "human:erin",
        "asserted",
    )
    assert second["updated_at"].microsecond % 1000 == 0
    assert (out.version, out.state, out.reason, out.decided_by) == (
        2,
        "cancelled",
        "The host stopped.",
        "erin",
    )
    # The claim is the open's, on the id base; the fence is the organisation's, and the
    # erasure check names the row's people and the canceller.
    base = rules.base_of(opened.correction_id)
    assert rules.correction_id(base, 1) == opened.correction_id
    assert store.claims[-1] == rules.claim_name(ORG, NS, base) == store.claims[0]
    assert store.fences[-1] == [rules.writer_lease_name(ORG)]
    assert asked == [{"alice", "bob", "erin"}]
    # A repeat answers the stored correction and writes nothing, whatever its reason.
    written = len(store.inserts)
    again = _cancel(opened.correction_id, "Another reason.").correction
    assert again.model_dump() == out.model_dump() and len(store.inserts) == written


def test_a_closed_correction_refuses_a_cancel_with_its_state(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id
    store.rows[cid] = {**store.rows[cid], "version": 2, "state": "closed"}
    written = len(store.inserts)
    with pytest.raises(PreconditionFailedError) as refused:
        _cancel(cid)
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"], detail["state"]) == (
        409,
        "state",
        "closed",
    )
    assert len(store.inserts) == written


def test_a_stranger_is_answered_as_for_a_missing_id_before_any_claim(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id
    claims, written = len(store.claims), len(store.inserts)
    _as(monkeypatch, "bob")
    answers = []
    for target in (cid, cid[:-2] + "09"):
        with pytest.raises(NotFoundError) as refused:
            _cancel(target)
        answers.append((refused.value.status_code, refused.value.to_detail()))
    assert answers[0] == answers[1] and answers[0][0] == 404
    assert (len(store.claims), len(store.inserts)) == (claims, written)

    # A busy correction asks its reader for a retry, and still answers a stranger 404.
    @asynccontextmanager
    async def busy(name: str, **_: Any) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(record_writes.leases, "holding", busy)
    with pytest.raises(NotFoundError):
        _cancel(cid)
    _as(monkeypatch, "alice")
    with pytest.raises(OverloadedError) as retry:
        _cancel(cid)
    assert retry.value.extra["retry_after_s"] == 1 and len(store.inserts) == written


def test_a_cancel_waits_for_the_fleet_and_needs_a_person(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app.people import PersonUnresolved

    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id
    written = len(store.inserts)
    monkeypatch.setattr(
        corrections_app, "every_replica_stores_corrections", AsyncMock(return_value=False)
    )
    with pytest.raises(OverloadedError) as refused:
        _cancel(cid)
    assert refused.value.extra["retry_after_s"] == 30
    monkeypatch.setattr(
        corrections_app, "every_replica_stores_corrections", AsyncMock(return_value=True)
    )

    async def unfolded(org: str, subject: str) -> str:
        raise PersonUnresolved("the directory could not be read")

    monkeypatch.setattr(record_writes, "folded_person", unfolded)
    # An admin's read goes on without a person; a cancel stores one, so it refuses.
    _as(monkeypatch, "erin", Role.ADMIN)
    with pytest.raises(BackendUnavailableError):
        _cancel(cid)
    assert len(store.inserts) == written


@pytest.mark.parametrize(
    ("reason", "code"),
    [("", ""), ("   ", ""), ("x" * 501, ""), ('{"password": "hunter2xyz"}', "sensitive_text")],
)
def test_a_reason_is_trimmed_bounded_and_screened(
    store: _Store, monkeypatch: pytest.MonkeyPatch, reason: str, code: str
) -> None:
    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id
    written = len(store.inserts)
    with pytest.raises(ValidationError) as refused:
        _cancel(cid, reason)
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["field"]) == (422, "reason")
    assert detail.get("reason", "") == code and "hunter2" not in json.dumps(detail)
    assert len(store.inserts) == written
    assert corrections_app.screened(f" {'x' * 500} ", "label") == "x" * 500


def test_a_writer_lists_their_own_and_an_admin_every_correction(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    cid = _open().correction.correction_id
    out = _list(states=["open"], plan_states=["applied"], interrupted=True, report_id="r1", limit=7)
    assert [i.correction_id for i in out.items] == [cid] and out.next_cursor == ""
    assert store.listings[-1] == {
        "limit": 8,
        "opener": "human:alice",
        "states": ["open"],
        "plan_states": ["applied"],
        "interrupted": True,
        "report_id": "r1",
        "after": None,
    }
    # No filter sent is no filter bound; an admin's statement names no opener.
    _as(monkeypatch, "erin", Role.ADMIN)
    _list(states=[], plan_states=[])
    assert store.listings[-1] == {
        "limit": 51,
        "opener": None,
        "states": None,
        "plan_states": None,
        "interrupted": None,
        "report_id": "",
        "after": None,
    }
    # A caller no token names, who administers nothing, reads an empty list unasked.
    asked = len(store.listings)
    nobody = corrections_app.Caller("", None, False)
    listed = asyncio.run(
        corrections_app.list_corrections(
            KnowledgeCorrectionsListInput(org=ORG, namespace=NS), nobody
        )
    )
    assert listed.model_dump() == {"items": [], "next_cursor": ""} and len(store.listings) == asked


def test_the_cursor_is_the_last_row_and_reads_back_in_its_namespace_only(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    ids = sorted(
        (_open(inputs=[f"run:{n}"]).correction.correction_id for n in range(3)), reverse=True
    )
    first = _list(limit=2)
    assert [i.correction_id for i in first.items] == ids[:2] and first.next_cursor
    _list(limit=2, cursor=first.next_cursor)
    at, after_id = store.listings[-1]["after"]
    assert after_id == ids[1] and at == store.rows[ids[1]]["updated_at"]
    # The last page carries no cursor.
    assert _list(limit=3).next_cursor == ""
    other = encode_bound_cursor([corrections_app.LIST_OP, ORG, "another"], at, after_id)
    for bad in ("bm90LWEtY3Vyc29y", other):
        with pytest.raises(ValidationError):
            _list(cursor=bad)
    with pytest.raises(PydanticValidationError):
        _list(limit=101)
