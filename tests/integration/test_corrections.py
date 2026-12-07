"""Corrections against a real ClickHouse. Who opens and reads one goes through the server
with tokens of distinct people: the stored row and the served record, a repeat that
resumes, an input the caller cannot read, another writer and an admin. The store, erasure
and failure cases run the functions in process with the caller set through the auth seam:
both erasure steps, the twenty-first attempt, a lost reply and an erasure that lands
between the input read and the insert."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.auth.jwt import AuthInfo  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from server.core.datetimes import naive_utc_now  # noqa: E402
from server.core.errors import (  # noqa: E402
    ErasureRunningError,
    PreconditionFailedError,
    ValidationError,
)
from server.erasure.store import steps_ledgers  # noqa: E402
from server.knowledge.api.models_corrections import (  # noqa: E402
    KnowledgeCorrectionsGetInput,
    KnowledgeCorrectionsOpenInput,
)
from server.knowledge.api.models_reports import KnowledgeReportsSubmitInput  # noqa: E402
from server.knowledge.app import corrections as corrections_app  # noqa: E402
from server.knowledge.app import report_refs  # noqa: E402
from server.knowledge.app import reports as reports_app  # noqa: E402
from server.knowledge.domain import corrections as rules  # noqa: E402
from server.knowledge.store import corrections as corrections_store  # noqa: E402
from server.memory.app.provenance import writer_actor  # noqa: E402
from server.operations.base import Role  # noqa: E402
from server.tasks.api.models_run import RunBeginInput  # noqa: E402
from server.tasks.app.run import handle_run_begin  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_knowledge_reports_reads import _Team  # noqa: E402

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "corrections"


@pytest.fixture(autouse=True)
async def _ch_connected() -> AsyncIterator[None]:
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


@pytest.fixture
async def team(control_plane_url: str, mint_test_token: Callable[..., str]) -> AsyncIterator[_Team]:
    made = _Team(control_plane_url, mint_test_token, "corr")
    await made.paced()
    yield made
    await made.paced(clear=True)
    await made.http.aclose()


async def _versions(org: str, namespace: str) -> list[dict[str, Any]]:
    """Every stored version of the namespace's corrections, unmerged: the test's own read."""
    rows = await get_client().query_all(
        "SELECT * FROM loom.corrections WHERE org = {org:String} AND namespace = {ns:String}"
        " ORDER BY correction_id, version SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace},
    )
    return [dict(r) for r in rows]


async def _inputs(team: _Team, token: str) -> dict[str, dict[str, Any]]:
    """A report, a fact and a document `token`'s person wrote, each as its own op serves it."""
    key = {"agent": "cli", "memory_key": "pricing/plan"}
    await team.call(token, "memory.set", **key, value="The plan is $10 a month.")
    memory = await team.call(token, "memory.get", **key)
    filed = await team.call(
        token, "knowledge.reports.submit", agent="cli", kind="missing", problem="No refund policy."
    )
    uri = "docs/pricing:2030.md"
    await team.call(
        token, "knowledge.add", source_uri=uri, title="Pricing", content="The plan is $10."
    )
    document = await team.call(token, "knowledge.get", source_uri=uri)
    return {
        f"report:{filed['report_id']}": {"revision": filed["version"], "sha256": ""},
        f"memory:{memory['memory_id']}": {
            "revision": int(memory["version_text"]),
            "sha256": memory["content_sha256"],
        },
        f"document:{uri}": {
            "revision": document["revision"],
            "sha256": document["content_sha256"],
        },
    }


async def test_open_stores_every_column_and_get_reads_it_back(team: _Team) -> None:
    ann = team.token("ann", "writer")
    read = await _inputs(team, ann)
    refs = list(read)
    limits = {"max_stages": 5, "max_refs": 12, "max_usd": 1.5, "max_idle_s": 600}
    out = await team.call(
        ann,
        "knowledge.corrections.open",
        agent="cli",
        session_id="s1",
        inputs=refs,
        limits=limits,
        run_id="-",
    )
    correction = out["correction"]
    cid = correction["correction_id"]
    assert out["resumed"] is False and re.fullmatch(rules.ID_PATTERN, cid)
    served_inputs = [
        {
            "ref": ref,
            "kind": ref.partition(":")[0],
            "revision": read[ref]["revision"],
            "revision_text": str(read[ref]["revision"]),
            "sha256": read[ref]["sha256"],
        }
        for ref in refs
    ]
    opener = f"human:{team.name('ann')}"
    assert correction == {
        "correction_id": cid,
        "version": 1,
        "namespace": team.ns,
        "agent": "cli",
        "user_id": "-",
        "session_id": "s1",
        "opened_by": opener,
        "attempt": 1,
        "run_id": "",
        "state": "open",
        "result": "",
        "reason": "",
        "cost_usd": 0.0,
        "limits": limits,
        "inputs": served_inputs,
        "interrupted": False,
        "actions": [],
        "action_reasons": {},
        "opened_at": correction["opened_at"],
        "updated_at": correction["updated_at"],
    }
    got = await team.call(ann, "knowledge.corrections.get", correction_id=cid)
    assert got == {"found": True, "correction": correction}

    (row,) = await _versions(team.org, team.ns)
    assert row["opened_at"] == row["updated_at"]
    stored = {k: v for k, v in row.items() if k not in ("opened_at", "updated_at")}
    assert stored == {
        "org": team.org,
        "namespace": team.ns,
        "agent": "cli",
        "user_id": "-",
        "session_id": "s1",
        "correction_id": cid,
        "version": 1,
        "attempt": 1,
        "opened_by": opener,
        "people": [team.name("ann")],
        "report_ids": [refs[0].partition(":")[2]],
        "run_id": "",
        "inputs": row["inputs"],
        "limits": row["limits"],
        "max_idle_s": 600,
        "state": "open",
        "result": "",
        "reason": "",
        "stages": "[]",
        "cost_usd": 0.0,
        "plan": "",
        "plan_sha256": "",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "outcomes": "[]",
        "decided_by": "",
        "decision_reason": "",
        "actor": opener,
        "source_class": "asserted",
    }
    assert json.loads(row["limits"]) == {"max_stages": 5, "max_refs": 12, "max_usd": 1.5}
    assert json.loads(row["inputs"]) == [
        {k: v for k, v in i.items() if k != "revision_text"} for i in served_inputs
    ]


async def test_open_twice_returns_the_same_correction(team: _Team) -> None:
    ann = team.token("ann", "writer")
    run = (await team.call(ann, "run.begin", agent="cli", goal="Check the price."))["run_id"]
    first = await team.call(ann, "knowledge.corrections.open", inputs=[f"run:{run}"])
    again = await team.call(
        ann, "knowledge.corrections.open", inputs=[f"run:{run}"], limits={"max_stages": 2}
    )
    assert again == {"correction": first["correction"], "resumed": True}
    assert len(await _versions(team.org, team.ns)) == 1


async def test_an_unreadable_input_refuses_the_open_as_an_absent_one(team: _Team) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    run = (await team.call(ann, "run.begin", agent="cli", goal="Check the price."))["run_id"]
    bens = await team.call(
        ben, "knowledge.reports.submit", agent="cli", kind="missing", problem="No returns policy."
    )
    answers = []
    for report_id in (bens["report_id"], "0" * 32):
        got = await team.send(
            ann, "knowledge.corrections.open", inputs=[f"run:{run}", f"report:{report_id}"]
        )
        answers.append((got.status_code, got.json()["detail"]))
    assert answers[0] == answers[1]
    status, detail = answers[0]
    assert (status, detail["code"]) == (422, "VALIDATION_FAILED")
    assert (detail["reason"], detail["index"]) == ("input_not_found", 1)
    assert bens["report_id"] not in json.dumps(detail)
    assert await _versions(team.org, team.ns) == []
    # The filer opens on it, and so does an admin.
    for token in (ben, team.token("mia", "admin")):
        opened = await team.call(
            token, "knowledge.corrections.open", inputs=[f"report:{bens['report_id']}"]
        )
        assert opened["resumed"] is False


async def test_another_writer_reads_a_correction_as_missing_and_an_admin_reads_it(
    team: _Team,
) -> None:
    ann, ben = team.token("ann", "writer"), team.token("ben", "writer")
    admin = team.token("mia", "admin")
    read = await _inputs(team, ann)
    refs = list(read)
    cid = (await team.call(ann, "knowledge.corrections.open", inputs=refs))["correction"][
        "correction_id"
    ]
    missing = cid[:-2] + "07"
    theirs = await team.call(ben, "knowledge.corrections.get", correction_id=cid)
    assert theirs == await team.call(ben, "knowledge.corrections.get", correction_id=missing)
    assert theirs == {"found": False, "correction": None}
    # A viewer does not reach the op at all.
    refused = await team.send(
        team.token("vic", "viewer"), "knowledge.corrections.get", correction_id=cid
    )
    assert refused.status_code == 403
    mine = (await team.call(ann, "knowledge.corrections.get", correction_id=cid))["correction"]
    seen = (await team.call(admin, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert seen == mine
    # The fact is deleted: the admin cannot read it now, the opener reads what was stored.
    await team.call(ann, "memory.delete", agent="cli", memory_key="pricing/plan")
    after = (await team.call(admin, "knowledge.corrections.get", correction_id=cid))["correction"]
    assert after["inputs"][1] == {
        "ref": "",
        "kind": "memory",
        "revision": 0,
        "revision_text": "0",
        "sha256": "",
    }
    assert [after["inputs"][0], after["inputs"][2]] == [mine["inputs"][0], mine["inputs"][2]]
    assert (await team.call(ann, "knowledge.corrections.get", correction_id=cid))[
        "correction"
    ] == mine


async def test_twenty_concurrent_opens_of_one_input_set_leave_one_open_correction(
    team: _Team,
) -> None:
    ann = team.token("ann", "writer")
    run = (await team.call(ann, "run.begin", agent="cli", goal="Check the price."))["run_id"]
    answers = await asyncio.gather(
        *(team.send(ann, "knowledge.corrections.open", inputs=[f"run:{run}"]) for _ in range(20))
    )
    # A contended claim or fence asks for a retry; nothing else is refused.
    assert {a.status_code for a in answers} <= {200, 503}
    opened = [a.json() for a in answers if a.status_code == 200]
    assert opened and len({o["correction"]["correction_id"] for o in opened}) == 1
    assert [o["resumed"] for o in opened].count(False) == 1
    rows = await _versions(team.org, team.ns)
    assert [(r["state"], r["attempt"], r["version"]) for r in rows] == [("open", 1, 1)]


# ---- in process, with the caller set through the auth seam


def _as(
    monkeypatch: pytest.MonkeyPatch, org: str, subject: str | None, role: Role, **claims: Any
) -> None:
    auth = (
        None
        if subject is None
        else AuthInfo(
            subject=subject,
            org=org,
            namespaces=(NS,),
            roles=(role,),
            is_service_account=bool(claims.get("creator")),
            **claims,
        )
    )
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)


@pytest.fixture
def rolled_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet gates pass: no server of this build heartbeats for an in-process call."""
    ready = AsyncMock(return_value=True)
    monkeypatch.setattr(corrections_app, "every_replica_stores_corrections", ready)
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", ready)


async def _open(org: str, inputs: list[str], **kw: Any) -> Any:
    return await corrections_app.handle_knowledge_corrections_open(
        KnowledgeCorrectionsOpenInput(org=org, namespace=NS, agent="cli", inputs=inputs, **kw)
    )


async def _run(org: str) -> str:
    out = await handle_run_begin(
        RunBeginInput(org=org, namespace=NS, agent="cli", goal="Check the price.")
    )
    return f"run:{out.run_id}"


async def _report(org: str) -> str:
    filed = await reports_app.handle_knowledge_reports_submit(
        KnowledgeReportsSubmitInput(
            org=org, namespace=NS, agent="cli", kind="missing", problem="No refund policy."
        )
    )
    return f"report:{filed.report_id}"


@pytest.mark.usefixtures("rolled_out")
async def test_a_blank_opener_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrb")
    _as(monkeypatch, org, None, Role.WRITER)
    ref = await _run(org)
    with pytest.raises(ValidationError) as refused:
        await _open(org, [ref])
    assert (refused.value.status_code, refused.value.to_detail()["reason"]) == (422, "signed_out")
    assert await _versions(org, NS) == []


@pytest.mark.usefixtures("rolled_out")
async def test_namespace_erasure_removes_the_correction(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrn")
    _as(monkeypatch, org, "alice", Role.WRITER)
    ref = await _run(org)
    opened = await _open(org, [ref])
    row = await corrections_store.latest(org, NS, opened.correction.correction_id)
    assert row is not None
    await corrections_store.insert_version({**row, "namespace": "other"})
    await corrections_store.insert_version({**row, "version": 2, "state": "closed"})
    assert await _versions(org, NS)
    await steps_ledgers.delete_corrections_by_namespace(org, NS)
    assert await _versions(org, NS) == []
    assert len(await _versions(org, "other")) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_filer_removes_the_correction(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrf")
    _as(monkeypatch, org, "bob", Role.WRITER)
    report = await _report(org)
    run = await _run(org)
    # An admin opens on bob's report; the row rests on bob although alice opened it.
    _as(monkeypatch, org, "alice", Role.ADMIN)
    on_report = (await _open(org, [report])).correction.correction_id
    on_run = (await _open(org, [run])).correction.correction_id
    row = await corrections_store.latest(org, NS, on_report)
    assert row is not None and row["people"] == ["alice", "bob"]
    await corrections_store.insert_version({**row, "version": 2, "state": "closed"})
    await steps_ledgers.delete_corrections_by_user(org, ["bob"])
    left = await _versions(org, NS)
    assert [r["correction_id"] for r in left] == [on_run]
    assert "bob" not in json.dumps(left, default=str)


@pytest.mark.usefixtures("rolled_out")
async def test_erasing_the_opener_of_a_service_account_token_removes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corrs")
    _as(monkeypatch, org, "sa:maria-bot", Role.WRITER, creator="maria")
    ref = await _run(org)
    opened = (await _open(org, [ref])).correction
    row = await corrections_store.latest(org, NS, opened.correction_id)
    assert row is not None
    # The account's principal is not maria's name: `people` is what ties the row to her.
    assert (row["opened_by"], row["actor"], row["people"]) == (
        "process:sa:maria-bot",
        "process:sa:maria-bot",
        ["maria"],
    )
    await steps_ledgers.delete_corrections_by_user(org, ["maria"])
    assert await _versions(org, NS) == []


@pytest.mark.usefixtures("rolled_out")
async def test_a_twenty_first_attempt_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    org = unique_org("corrt")
    _as(monkeypatch, org, "alice", Role.WRITER)
    ref = await _run(org)
    first = (await _open(org, [ref])).correction
    row = await corrections_store.latest(org, NS, first.correction_id)
    assert row is not None
    base = rules.base_id(org, NS, writer_actor(), [ref])
    assert first.correction_id == rules.correction_id(base, 1)
    for attempt in range(1, rules.MAX_ATTEMPTS + 1):
        finished = {
            **row,
            "correction_id": rules.correction_id(base, attempt),
            "attempt": attempt,
            "version": 2,
            "state": "closed" if attempt % 2 else "cancelled",
        }
        await corrections_store.insert_version(finished)
    newest = await corrections_store.newest_attempt(org, NS, *rules.attempt_range(base))
    assert newest is not None and (newest["attempt"], newest["version"]) == (20, 2)
    with pytest.raises(PreconditionFailedError) as refused:
        await _open(org, [ref])
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"]) == (409, "attempts_exhausted")
    # Twenty attempts and no twenty-first; a merge may already have folded a version.
    stored = {r["correction_id"] for r in await _versions(org, NS)}
    assert stored == {rules.correction_id(base, n) for n in range(1, rules.MAX_ATTEMPTS + 1)}


@pytest.mark.usefixtures("rolled_out")
async def test_an_open_whose_reply_is_lost_is_answered_by_its_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corrl")
    _as(monkeypatch, org, "alice", Role.WRITER)
    ref = await _run(org)
    insert = corrections_store.insert_version

    async def lands_then_fails(row: dict[str, Any]) -> None:
        await insert(row)
        raise ConnectionError("the reply was lost")

    monkeypatch.setattr(corrections_store, "insert_version", lands_then_fails)
    with pytest.raises(ConnectionError):
        await _open(org, [ref])
    monkeypatch.setattr(corrections_store, "insert_version", insert)
    (stored,) = await _versions(org, NS)
    retry = await _open(org, [ref])
    assert retry.resumed and retry.correction.correction_id == stored["correction_id"]
    assert retry.correction.version == 1 and len(await _versions(org, NS)) == 1


@pytest.mark.usefixtures("rolled_out")
async def test_an_erasure_between_the_input_read_and_the_insert_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corre")
    _as(monkeypatch, org, "bob", Role.WRITER)
    report = await _report(org)
    _as(monkeypatch, org, "alice", Role.ADMIN)
    read_each = report_refs.read_each
    erasure = {
        "id": uuid.uuid4(),
        "org": org,
        "scope_type": "user_id",
        "scope_value": "bob",
        "requester": "test",
        "status": "in_progress",
        "failure_reason": "",
        "version": time.time_ns(),
    }

    async def then_bob_is_erased(*args: Any, **kw: Any) -> Any:
        reads = await read_each(*args, **kw)
        await get_client().insert("loom.erasure_requests", [erasure])
        return reads

    monkeypatch.setattr(report_refs, "read_each", then_bob_is_erased)
    try:
        with pytest.raises(ErasureRunningError):
            await _open(org, [report])
        assert await _versions(org, NS) == []
        # A sentinel write lands beside it: the table takes rows, the refusal stored none.
        monkeypatch.setattr(report_refs, "read_each", read_each)
        _as(monkeypatch, org, "carol", Role.WRITER)
        opened = await _open(org, [await _run(org)])
        rows = await _versions(org, NS)
        assert [r["correction_id"] for r in rows] == [opened.correction.correction_id]
        assert "bob" not in json.dumps(rows, default=str)
    finally:
        # A recovery worker would otherwise run this saga.
        await get_client().execute(
            "DELETE FROM loom.erasure_requests WHERE org = {org:String}", {"org": org}
        )


@pytest.mark.usefixtures("rolled_out")
async def test_get_serves_an_interrupted_correction_to_its_opener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("corri")
    _as(monkeypatch, org, "alice", Role.WRITER)
    opened = (await _open(org, [await _run(org)], limits={"max_idle_s": 60})).correction
    ask = KnowledgeCorrectionsGetInput(org=org, namespace=NS, correction_id=opened.correction_id)
    got = await corrections_app.handle_knowledge_corrections_get(ask)
    assert got.found and got.correction == opened
    later = naive_utc_now() + timedelta(seconds=61)
    monkeypatch.setattr(corrections_app, "naive_utc_now", lambda: later)
    idle = await corrections_app.handle_knowledge_corrections_get(ask)
    assert idle.correction is not None and idle.correction.interrupted
    assert len(await _versions(org, NS)) == 1
