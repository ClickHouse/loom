"""The online answer judge on live ClickHouse, in this process, with a fake judge model.

The judge's share of the home namespace's daily cap is read from the spend ledger: a
`worker.answer_judge` row past the share skips the answer with no judge row, and without
one the judge writes its row, which a second judgment of the run replaces. A spend that
cannot be read skips it too. An answer erased while it waited, by its asker's erasure or
by an erasure of a namespace it read, is skipped before any call; an erasure that runs
between the judge's last read and its write meets a judge row stamped with the answer
row's `ts`, which the erasure's census counts and its next run deletes.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from server.assistant.app import answer_judge as aj
from server.assistant.app.answer_record import record_answer
from server.assistant.app.feedback import Labeler
from server.assistant.domain.feedback import FinishedAnswer, answer_digest
from server.assistant.store import feedback as feedback_store
from server.core import instances
from server.core.ch import CHClient
from server.core.datetimes import naive_utc_now_ms
from server.erasure.store import census, mutations, steps_ledgers
from server.memory.domain.trust import actor_for
from server.observability import budget, capture_consent
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

HOME, READ = "support", "policies"
# Every column a judge row writes (`feedback_store.judge_row`).
JUDGE_COLUMNS = (
    "answered_at",
    "ts",
    "org",
    "namespace",
    "run_id",
    "kind",
    "labeler",
    "labeler_kind",
    "label",
    "criteria",
    "answer_sha256",
    "fingerprint",
    "namespaces_read",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "retention_days",
)
ANSWER = "The refund window is 30 days [doc:kb://acme/refunds.md § Window]."
JUDGE_MODEL = "judge-model-1"


class FakeJudge:
    """Answers every criterion `yes` and counts its calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        self.calls += 1
        return SimpleNamespace(text=json.dumps({"verdict": "yes"}))


@dataclass
class World:
    ch: CHClient
    org: str
    asker: str
    judge: FakeJudge


@pytest.fixture
async def w(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """A ready judge at rate 1 on a fake model, consent `all`, every replica migrated and
    a 1.00 USD daily cap; spend, answers and erasures are ClickHouse's."""
    from tests.integration import _in_process

    judge = FakeJudge()
    config = aj.config_for(JUDGE_MODEL, 32_000, 400)
    monkeypatch.setattr(settings, "answer_judge_sample_rate", 1.0)
    monkeypatch.setattr(settings, "answer_judge_cap_share", 0.05)
    monkeypatch.setattr(settings, "default_daily_cost_cap_usd", 1.0)
    monkeypatch.setattr(aj, "_ready_config", lambda: config)
    monkeypatch.setattr(aj, "get_llm_client_without_fallback", lambda model: judge)
    monkeypatch.setattr(aj, "emit_worker_cost_event_for", lambda **kw: None)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": 10**6}])

    async def consent(org: str, namespaces: list[str]) -> str:
        return "all"

    monkeypatch.setattr(capture_consent, "resolve_most_restrictive", consent)
    monkeypatch.setattr(aj, "_skips", Counter())
    asker = f"ada-{uuid.uuid4().hex[:6]}@example.com"
    async with _in_process.stores() as ch:
        yield World(ch, unique_org("answer-judge"), asker, judge)


async def _recorded(w: World, home: str = HOME) -> aj.QueuedAnswer:
    """A finished answer asked in `home` that read READ too, recorded as the runtime
    records it and queued as its hook queues it."""
    asked_s = int(time.time())
    answered_at = naive_utc_now_ms()
    answer = FinishedAnswer(
        org=w.org,
        home=home,
        run_id=f"assistant-{uuid.uuid4().hex}",
        answer_sha256=answer_digest(ANSWER),
        namespaces_read=(home, READ),
        citations=(),
        audience="",
    )
    asker = Labeler(
        key=w.asker,
        kind="person",
        user_id=w.asker,
        actor=actor_for(w.asker, is_service_account=False),
    )
    assert await record_answer(answer, asker=asker, answered_at=answered_at, asked_s=asked_s)
    return aj.QueuedAnswer(
        org=w.org,
        namespace=home,
        namespaces_read=answer.namespaces_read,
        carried=frozenset({(w.org, READ)}),
        run_id=answer.run_id,
        answered_at=answered_at,
        answer_sha256=answer.answer_sha256,
        user_id=w.asker,
        question="How long is the refund window?",
        answer=ANSWER,
        evidence=("Refunds are accepted for 30 days.",),
    )


async def _judge_rows(w: World, run_id: str) -> list[dict[str, Any]]:
    return await w.ch.query_all(
        f"SELECT {', '.join(JUDGE_COLUMNS)} FROM {feedback_store.TABLE} FINAL"
        " WHERE org = {org:String} AND run_id = {run_id:String} AND kind = 'judge'",
        params={"org": w.org, "run_id": run_id},
    )


async def _answer_ts(w: World, run_id: str) -> datetime:
    row = await w.ch.query_one(
        f"SELECT ts FROM {feedback_store.TABLE} FINAL"
        " WHERE org = {org:String} AND run_id = {run_id:String} AND kind = 'answer'",
        params={"org": w.org, "run_id": run_id},
    )
    assert row is not None
    ts: datetime = row["ts"]
    return ts


async def _user_residue(w: World, at: datetime) -> int:
    with mutations.recorded_scope(at):
        found = await census.table_residue(
            w.org, "user_id", w.asker, ch=w.ch, spellings=[w.asker.lower()], contact_keys=[]
        )
    return found[feedback_store.TABLE]


async def test_the_judges_share_of_the_cap_is_read_from_the_spend_ledger(w: World) -> None:
    item = await _recorded(w)
    now = datetime.now(UTC).replace(tzinfo=None)
    spent = {
        "ts": now,
        "ingested_at": now,
        "org": w.org,
        "namespace": HOME,
        "agent": "-",
        "user_id": w.asker,
        "session_id": "-",
        "operation": aj.OPERATION,
        "request_id": uuid.uuid4().hex,
        "latency_ms": 1,
        "upstream_cost_usd": Decimal("0.06"),
    }
    await w.ch.insert("loom.agent_events", [spent])
    await aj._judge_one(item)
    assert (aj._skips, w.judge.calls, await _judge_rows(w, item.run_id)) == (
        Counter(cap=1),
        0,
        [],
    )
    # Another namespace of the org has spent nothing: judged, and judged again in place.
    other = await _recorded(w, home="billing")
    await aj._judge_one(other)
    await aj._judge_one(other)
    stored = await aj._stored_answer(other)
    assert stored is not None
    fp = aj.fingerprint(aj.config_for(JUDGE_MODEL, 32_000, 400))
    verdicts = dict.fromkeys(aj.CRITERIA, "yes")
    written = feedback_store.judge_row(
        other.org,
        stored,
        label="correct",
        verdicts=verdicts,
        fingerprint=fp,
        actor=aj.JUDGE_ACTOR,
    )
    assert set(written) == set(JUDGE_COLUMNS)
    assert await _judge_rows(w, other.run_id) == [written]
    assert w.judge.calls == 6


async def test_a_spend_that_cannot_be_read_judges_nothing(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = await _recorded(w)

    async def unreachable(*args: Any, **kw: Any) -> bool:
        raise ConnectionError("ClickHouse is unreachable")

    monkeypatch.setattr(budget, "operation_over_share", unreachable)
    await aj._judge_one(item)
    assert (aj._skips, w.judge.calls, await _judge_rows(w, item.run_id)) == (
        Counter(cap=1),
        0,
        [],
    )


async def test_an_askers_erasure_before_the_judgment_leaves_nothing_to_judge(w: World) -> None:
    item = await _recorded(w)
    at = datetime.now(UTC) + timedelta(seconds=1)
    with mutations.recorded_scope(at):
        await steps_ledgers.delete_answer_feedback_by_user(w.org, [w.asker.lower()], ch=w.ch)
    await aj._judge_one(item)
    assert (aj._skips, w.judge.calls, await _judge_rows(w, item.run_id)) == (
        Counter(gone=1),
        0,
        [],
    )
    assert await _user_residue(w, at) == 0


async def test_an_erasure_of_a_namespace_the_answer_read_leaves_nothing_to_judge(
    w: World,
) -> None:
    item = await _recorded(w)
    await steps_ledgers.delete_answer_feedback_by_namespace(w.org, READ, ch=w.ch)
    await aj._judge_one(item)
    assert (aj._skips, w.judge.calls, await _judge_rows(w, item.run_id)) == (
        Counter(gone=1),
        0,
        [],
    )
    found = await census.table_residue(w.org, "namespace", READ, ch=w.ch)
    assert found[feedback_store.TABLE] == 0


async def test_an_erasure_that_runs_before_the_judge_row_lands_counts_it_and_deletes_it(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = await _recorded(w)
    stored_ts = await _answer_ts(w, item.run_id)
    at = datetime.now(UTC) + timedelta(seconds=1)
    insert_rows = feedback_store.insert_rows

    async def erased_first(rows: list[dict[str, Any]]) -> None:
        with mutations.recorded_scope(at):
            await steps_ledgers.delete_answer_feedback_by_user(w.org, [w.asker.lower()], ch=w.ch)
        await insert_rows(rows)

    monkeypatch.setattr(feedback_store, "insert_rows", erased_first)
    await aj._judge_one(item)
    [row] = await _judge_rows(w, item.run_id)
    assert row["ts"] == stored_ts and row["user_id"] == w.asker
    assert await _user_residue(w, at) == 1
    with mutations.recorded_scope(at):
        await steps_ledgers.delete_answer_feedback_by_user(w.org, [w.asker.lower()], ch=w.ch)
    assert await _user_residue(w, at) == 0
