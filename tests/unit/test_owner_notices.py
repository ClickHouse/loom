"""An erasure's notices to the owners of the table and push sources it reached
(server/erasure/app/owner_notices.py, server/erasure/domain/owner_notices.py):

- capture records one notice per source that owns a reached copy, with the owner webhook
  while it takes the notice, else mail to a verified address, else none (failed at once);
  a run again keeps the first run's record, the record holds no address, the sources
  past the bound are counted by namespace, and an address that cannot be read fails it;
- notify sends each pending notice once, a webhook notice only once every process sends
  it as one, keeps what it sent when a send or an address read fails or is cancelled,
  and reads the address again;
- the recovery pass settles an enqueued notice by its delivery's end within the delivery
  records' life from its enqueue, sends a completed erasure's pending notices with one read
  of each namespace's webhooks and of the registrants a pass, reads on from the last full
  batch, and writes the row only while it reads as it did, counting it once it landed;
- the receipt lists the notices a reader's view shows, a mirror receipt without counts,
  and the CLI prints them;
- the Postgres ledger keeps a namespace erasure's detail without its notices;
- the email names the source, the count and the erasure, and nothing else.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loom.cli_erasure_saga import status_lines

from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView
from server.erasure.api.erasure import ErasureStatusInput
from server.erasure.app import handlers, label_reach
from server.erasure.app import owner_notices as app
from server.erasure.app.handlers import _detail_notices, _detail_of
from server.erasure.domain import owner_notices as domain
from server.erasure.domain.owner_notices import NoticeRecord
from server.erasure.domain.receipts import codes_only
from server.erasure.store import census, pg_ledger
from server.erasure.store import ledger as erasure_ledger
from server.identity.app import admin_mail, mail
from server.knowledge.app import owner_sources
from server.knowledge.app.owner_sources import OwnerSource
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
    holds_owner_data,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource, retired
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as sources_store
from server.memory.app import webhooks
from server.memory.store import webhooks as webhook_store
from server.operations.base import Role
from server.settings import settings
from tests.unit import speaker_world as sw
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG = "acme"
NOW = datetime(2026, 12, 1, 12, 0)
ROOT = Path(__file__).resolve().parents[2]
TABLE = OwnerSource("11111111-1111-4111-8111-111111111111", "handbook", "pages", "ann", "wh1")
PUSH = OwnerSource("22222222-2222-4222-8222-222222222222", "handbook", "pushed", "bob", "")
SILENT = OwnerSource("33333333-3333-4333-8333-333333333333", "handbook", "quiet", "agent:x", "")
IDLE = OwnerSource("44444444-4444-4444-8444-444444444444", "handbook", "idle", "ann", "")
local_ch = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@dataclass
class World:
    """The facts capture and notify read, and what they sent."""

    sources: list[OwnerSource] = field(default_factory=lambda: [TABLE, PUSH, SILENT, IDLE])
    copies: Counter[str] = field(
        default_factory=lambda: Counter(
            {TABLE.source_id: 3, PUSH.source_id: 2, SILENT.source_id: 1}
        )
    )
    hooks: set[tuple[str, str]] = field(default_factory=lambda: {("handbook", "wh1")})
    mailboxes: dict[str, str] = field(
        default_factory=lambda: {"ann": "ann@example.com", "bob": "bob@example.com"}
    )
    mail_on: bool = True
    mail_takes: bool = True
    fleet_ready: bool = True
    announced: list[dict[str, Any]] = field(default_factory=list)
    mailed: list[dict[str, Any]] = field(default_factory=list)
    reads: Counter[str] = field(default_factory=Counter)
    refuse_announce: BaseException | None = None
    refuse_mailbox: BaseException | None = None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def active_in(org: str, namespaces: Sequence[str]) -> list[OwnerSource]:
        w.reads["active_in"] += 1
        return list(w.sources)

    async def by_ids(org: str, ids: Any) -> list[OwnerSource]:
        w.reads["by_ids"] += 1
        return [s for s in w.sources if s.source_id in set(ids)]

    async def copies_in(org: str, namespaces: Sequence[str], ids: Sequence[str]) -> Counter[str]:
        return Counter({i: w.copies[i] for i in ids if w.copies[i]})

    async def registrants(org: str, ids: Any) -> dict[str, str]:
        w.reads["registrants"] += 1
        return {s.source_id: s.registrant for s in w.sources if s.source_id in set(ids)}

    async def taking(org: str, namespace: str, event: str) -> frozenset[str]:
        w.reads["taking"] += 1
        return frozenset(hook for ns, hook in w.hooks if ns == namespace)

    async def announce_notice(org: str, namespace: str, webhook_id: str, **kw: Any) -> str:
        if w.refuse_announce is not None:
            raise w.refuse_announce
        w.announced.append({"namespace": namespace, "webhook_id": webhook_id, **kw})
        return f"ev-{kw['source_id'][:4]}"

    async def owner_mailbox(org: str, subject: str) -> str:
        w.reads["mailbox"] += 1
        if w.refuse_mailbox is not None:
            raise w.refuse_mailbox
        return w.mailboxes.get(subject, "")

    async def send_owner_notice(to: str, **kw: Any) -> bool:
        w.mailed.append({"to": to, **kw})
        return w.mail_takes

    async def fleet_at_cached(migration: int) -> bool:
        assert migration == domain.OWNER_NOTICE_MIGRATION
        w.reads["fleet"] += 1
        return w.fleet_ready

    monkeypatch.setattr(owner_sources, "active_in", active_in)
    monkeypatch.setattr(owner_sources, "by_ids", by_ids)
    monkeypatch.setattr(owner_sources, "copies_in", copies_in)
    monkeypatch.setattr(owner_sources, "registrants", registrants)
    monkeypatch.setattr(webhooks, "taking", taking)
    monkeypatch.setattr(webhooks, "announce_notice", announce_notice)
    monkeypatch.setattr(admin_mail, "owner_mailbox", owner_mailbox)
    monkeypatch.setattr(mail, "can_send", lambda: w.mail_on)
    monkeypatch.setattr(mail, "send_owner_notice", send_owner_notice)
    monkeypatch.setattr(app.instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(app, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(app, "_settle_after", None)
    return w


def _row(detail: str = "") -> dict[str, Any]:
    return {"id": "e-1", "org": ORG, "detail": detail}


def _recorded(detail: str) -> tuple[list[NoticeRecord], dict[str, int]]:
    """The notices, and the sources past their bound, the receipt reads from a ledger
    row's `detail`."""
    return _detail_notices(_detail_of({"detail": detail}))


def _notices(detail: str) -> dict[str, NoticeRecord]:
    return {n.source: n for n in _recorded(detail)[0]}


def _saver(row: dict[str, Any], saved: list[str]) -> Callable[[], Any]:
    """The running checkpoint, as a list of the details it wrote."""

    async def save() -> None:
        saved.append(row["detail"])

    return save


async def _notify(row: dict[str, Any], saved: list[str] | None = None) -> int:
    return await app.notify_namespace(ORG, row, _saver(row, [] if saved is None else saved))


# ------------------------------------------------------------ capture


async def test_capture_picks_each_sources_channel_and_keeps_no_address(world: World) -> None:
    row = _row()
    assert await app.capture_namespace(ORG, ["handbook", "handbook~derived"], row) == 3
    got = _notices(row["detail"])
    # The source with no reached copy gets no notice.
    assert set(got) == {"pages", "pushed", "quiet"}
    assert (got["pages"].channel, got["pages"].webhook_id, got["pages"].documents) == (
        "webhook",
        "wh1",
        3,
    )
    assert (got["pushed"].channel, got["pushed"].state, got["pushed"].documents) == (
        "mail",
        "pending",
        2,
    )
    assert (got["quiet"].channel, got["quiet"].state, got["quiet"].reason) == (
        "none",
        "failed",
        "no_channel",
    )
    assert "example.com" not in row["detail"] and "bob" not in row["detail"]
    assert domain.CUT_KEY not in json.loads(row["detail"])


async def test_capture_reads_each_namespaces_hooks_and_each_registrants_address_once(
    world: World,
) -> None:
    """Fails when capture reads the webhook registry once a source, or an address once a
    source rather than once an account."""
    twin = OwnerSource("55555555-5555-4555-8555-555555555555", "handbook", "twin", "ann", "wh1")
    later = OwnerSource("66666666-6666-4666-8666-666666666666", "handbook", "later", "bob", "")
    world.sources += [twin, later]
    world.copies.update({twin.source_id: 1, later.source_id: 1})
    row = _row()
    assert await app.capture_namespace(ORG, "handbook", row) == 5
    assert (world.reads["taking"], world.reads["mailbox"]) == (1, 2)


async def test_a_webhook_that_no_longer_takes_the_notice_falls_back_to_mail(world: World) -> None:
    world.hooks.clear()
    world.mail_on = False
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    got = _notices(row["detail"])
    # ann has a verified address, but this server sends no mail.
    assert (got["pages"].channel, got["pages"].reason) == ("none", "no_channel")
    assert got["pushed"].channel == "none"


async def test_an_address_that_cannot_be_read_fails_the_capture(world: World) -> None:
    """Fails when a failed read of the identity directory is recorded as no channel, so
    the owner is never told while a run again would have found the address."""
    world.refuse_mailbox = RuntimeError("directory read timed out")
    row = _row()
    with pytest.raises(RuntimeError):
        await app.capture_namespace(ORG, "handbook", row)
    assert row["detail"] == ""
    world.refuse_mailbox = None
    await app.capture_namespace(ORG, "handbook", row)
    assert _notices(row["detail"])["pushed"].channel == "mail"


async def test_a_capture_run_again_keeps_the_first_runs_record(world: World) -> None:
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    first = row["detail"]
    world.copies[TABLE.source_id] = 0  # the sources retired since
    assert await app.capture_namespace(ORG, "handbook", row) == 3
    assert row["detail"] == first and world.reads["active_in"] == 1


async def test_capture_keeps_the_rest_of_the_detail(world: World) -> None:
    row = _row(json.dumps({"other": 1}))
    await app.capture_namespace(ORG, "handbook", row)
    assert json.loads(row["detail"])["other"] == 1


async def test_capture_records_at_most_its_bound_and_counts_the_rest_by_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "MAX_NOTICES", 2)
    row = _row()
    assert await app.capture_namespace(ORG, "handbook", row) == 2
    notices, cut = _recorded(row["detail"])
    assert len(notices) == 2 and cut == {"handbook": 1}
    # The cut stays through notify's rewrite.
    await _notify(row)
    assert _recorded(row["detail"])[1] == {"handbook": 1}


# ------------------------------------------------------------ notify


async def test_notify_sends_each_notice_on_its_channel(world: World) -> None:
    row, saved = _row(), []
    await app.capture_namespace(ORG, "handbook", row)
    assert await _notify(row, saved) == 2
    got = _notices(row["detail"])
    assert (got["pages"].state, got["pages"].event_id) == ("enqueued", "ev-1111")
    assert got["pages"].enqueued_at == NOW.isoformat(timespec="seconds")
    assert got["pushed"].state == "delivered"
    assert got["quiet"].state == "failed"
    assert saved == [row["detail"]]
    (sent,) = world.announced
    assert (sent["webhook_id"], sent["source"], sent["documents"], sent["erasure_id"]) == (
        "wh1",
        "pages",
        3,
        "e-1",
    )
    (mailed,) = world.mailed
    assert (mailed["to"], mailed["source"], mailed["documents"]) == ("bob@example.com", "pushed", 2)
    # A run again sends nothing twice, and counts nothing it did not send.
    assert await _notify(row) == 0
    assert len(world.announced) == 1 and len(world.mailed) == 1


async def test_a_webhook_notice_waits_until_every_process_sends_it_as_one(world: World) -> None:
    """Fails when notify enqueues a notice an older build's delivery worker would read as
    a memory event, or holds back the email, which no other build takes part in."""
    world.fleet_ready = False
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    assert await _notify(row) == 1
    got = _notices(row["detail"])
    assert (got["pages"].state, got["pushed"].state) == ("pending", "delivered")
    assert world.announced == []


async def test_a_notice_fails_when_its_channel_went_away(world: World) -> None:
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    world.hooks.clear()
    world.mail_takes = False
    await _notify(row)
    got = _notices(row["detail"])
    assert (got["pages"].state, got["pages"].reason) == ("failed", "webhook_missing")
    assert (got["pushed"].state, got["pushed"].reason) == ("failed", "mail_refused")


async def test_mail_turned_off_or_an_address_gone_fails_the_mail_notice(world: World) -> None:
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    world.mailboxes.clear()
    await _notify(row)
    assert _notices(row["detail"])["pushed"].reason == "no_channel"

    row = _row()
    world.mailboxes["bob"] = "bob@example.com"
    await app.capture_namespace(ORG, "handbook", row)
    world.mail_on = False
    await _notify(row)
    assert _notices(row["detail"])["pushed"].reason == "mail_off"


async def test_an_address_that_cannot_be_read_fails_the_notify_step(world: World) -> None:
    """Fails when notify records a mail notice `no_channel` on a failed address read, which
    a run again of the step would have sent."""
    world.sources = [TABLE, PUSH]
    row, saved = _row(), []
    await app.capture_namespace(ORG, "handbook", row)
    world.refuse_mailbox = RuntimeError("directory read timed out")
    with pytest.raises(RuntimeError):
        await _notify(row, saved)
    got = _notices(saved[-1])
    assert (got["pages"].state, got["pushed"].state) == ("enqueued", "pending")
    world.refuse_mailbox = None
    assert await _notify(row) == 1
    assert _notices(row["detail"])["pushed"].state == "delivered"
    assert len(world.announced) == 1 and len(world.mailed) == 1


@pytest.mark.parametrize("stop", [RuntimeError("outbox insert refused"), asyncio.CancelledError()])
async def test_a_step_stopped_mid_way_saves_what_it_sent(world: World, stop: BaseException) -> None:
    """Fails when a notify step that a failed insert or the call's deadline stops does not
    checkpoint the email it already sent, so a run again would send it twice."""
    world.sources = [PUSH, TABLE]
    row, saved = _row(), []
    await app.capture_namespace(ORG, "handbook", row)
    world.refuse_announce = stop
    with pytest.raises(type(stop)):
        await _notify(row, saved)
    (kept,) = saved
    got = _notices(kept)
    assert (got["pushed"].state, got["pages"].state) == ("delivered", "pending")
    world.refuse_announce = None
    await _notify(row)
    assert _notices(row["detail"])["pages"].state == "enqueued"
    assert len(world.mailed) == 1


async def test_a_namespace_with_no_owner_source_sends_nothing(world: World) -> None:
    world.sources = []
    row = _row()
    assert await app.capture_namespace(ORG, "handbook", row) == 0
    assert await _notify(row) == 0
    assert _recorded(row["detail"]) == ([], {}) and world.announced == []


# ------------------------------------------------------------ a person erasure


@dataclass
class Run:
    org: str = ORG
    erasure_id: str = "e-2"
    detail: dict[str, Any] = field(default_factory=dict)
    saved: list[str] = field(default_factory=list)
    items: dict[str, list[tuple[str, str, str, str]]] = field(default_factory=dict)

    async def recorded(self, kind: str, namespace: str | None) -> AsyncIterator[list[Any]]:
        if rows := self.items.get(kind):
            yield rows

    async def save(self) -> None:
        self.saved.append(json.dumps(self.detail, sort_keys=True))


async def test_a_person_erasure_counts_the_copies_it_recorded_by_source(world: World) -> None:
    copy = f"source-doc:{TABLE.source_id}:"
    run = Run(
        detail={"counts": {"documents_rewritten": 2}},
        items={
            "document": [
                ("document", "handbook", copy + "a", ""),
                ("document", "handbook", copy + "b", ""),
                ("document", "handbook", "doc://member/page", ""),
            ],
            "deleted": [("deleted", "acl-1", copy + "c", "")],
        },
    )
    assert await app.capture_speaker(run) == 1  # type: ignore[arg-type]
    (notice,) = domain.notices_of(run.detail) or []
    assert (notice.source, notice.documents, notice.channel) == ("pages", 3, "webhook")
    assert run.detail["counts"] == {"documents_rewritten": 2} and run.saved
    assert await app.notify_speaker(run) == 1  # type: ignore[arg-type]
    assert (domain.notices_of(run.detail) or [])[0].state == "enqueued"


async def test_a_person_erasure_of_no_copy_reads_no_source(world: World) -> None:
    run = Run(items={"document": [("document", "handbook", "doc://member/page", "")]})
    assert await app.capture_speaker(run) == 0  # type: ignore[arg-type]
    assert domain.notices_of(run.detail) == [] and world.reads["by_ids"] == 0


# ------------------------------------------------------------ settling


def _enqueued(event_id: str, source: str = "pages", at: datetime | None = None) -> NoticeRecord:
    return NoticeRecord(
        source_id=f"id-{source}",
        namespace="handbook",
        source=source,
        documents=1,
        channel="webhook",
        webhook_id="wh1",
        state="enqueued",
        event_id=event_id,
        enqueued_at=at.isoformat(timespec="seconds") if at else "",
    )


def test_a_delivery_end_settles_an_enqueued_notice() -> None:
    n, old = _enqueued("ev-1", at=NOW), NOW - timedelta(days=4)

    def end(outcome: Any, kept_from: datetime, completed_at: datetime | None = old) -> Any:
        return domain.settled(n, outcome, kept_from=kept_from, completed_at=completed_at)

    before = NOW - timedelta(seconds=1)
    assert end("delivered", before).state == "delivered"
    assert end("removed", before).reason == "webhook_missing"
    assert end("dead", before).reason == "webhook_dead"
    # The delivery records are kept from the enqueue, not from the erasure's completion.
    assert end(None, before) == n
    assert end(None, NOW).reason == "webhook_unknown"
    # A record with no enqueue time that parses is dated by its erasure's completion.
    n = _enqueued("ev-1")
    assert end(None, before).reason == "webhook_unknown"
    assert end(None, before, None) == n
    mailed = NoticeRecord("id", "handbook", "pushed", 1, "mail", state="delivered")
    assert domain.settled(mailed, "dead", kept_from=NOW, completed_at=old) == mailed


@dataclass
class Ledger:
    """The completed rows the settle pass reads, what it asked and what it wrote."""

    rows: list[dict[str, Any]]
    asked: list[tuple[str, ...]] = field(default_factory=list)
    afters: list[Any] = field(default_factory=list)
    events: list[list[tuple[str, str]]] = field(default_factory=list)
    written: list[tuple[str, str, str]] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)
    # Whether a rewrite lands, as another writer's since would keep it from.
    lands: bool = True


@pytest.fixture
def ledger(world: World, monkeypatch: pytest.MonkeyPatch) -> Ledger:
    led = Ledger(rows=[])

    async def completed_detail_with(
        needles: Sequence[str], *, after: Any, limit: int
    ) -> list[dict[str, Any]]:
        led.asked.append(tuple(needles))
        led.afters.append(after)
        return led.rows[:limit]

    async def rewrite_detail(erasure_id: str, *, was: str, detail: str) -> bool:
        led.written.append((erasure_id, was, detail))
        return led.lands

    async def notice_outcomes(events: Sequence[tuple[str, str]]) -> dict[str, str]:
        led.events.append(list(events))
        return {e: o for e, o in led.outcomes.items() if e in {eid for _o, eid in events}}

    monkeypatch.setattr(app.erasure_ledger, "completed_detail_with", completed_detail_with)
    monkeypatch.setattr(app.erasure_ledger, "rewrite_detail", rewrite_detail)
    monkeypatch.setattr(webhooks, "notice_outcomes", notice_outcomes)
    monkeypatch.setattr(app, "naive_utc_now", lambda: NOW + timedelta(hours=1))
    return led


def _completed(erasure_id: str, notices: list[NoticeRecord], at: datetime = NOW) -> dict[str, Any]:
    detail = app._dumps(domain.with_notices({}, notices))
    return {"id": erasure_id, "org": ORG, "detail": detail, "completed_at": at}


async def test_settle_writes_a_row_only_when_a_notice_moved(ledger: Ledger) -> None:
    ledger.rows = [
        _completed("e-1", [_enqueued("ev-1"), _enqueued("ev-2", "b")]),
        _completed("e-2", [_enqueued("ev-3")]),
        _completed("e-3", [_enqueued("ev-4")], NOW - timedelta(days=4)),
    ]
    ledger.outcomes = {"ev-1": "delivered", "ev-2": "removed"}
    moved, old = ledger.rows[0]["detail"], ledger.rows[2]["detail"]

    assert await app.settle() == 2
    assert ledger.asked == [app._OPEN] and all(n in moved for n in app._OPEN[:1])
    # Every row's waiting events are read in one call.
    assert ledger.events == [[(ORG, "ev-1"), (ORG, "ev-2"), (ORG, "ev-3"), (ORG, "ev-4")]]
    (first, last) = ledger.written
    assert first[:2] == ("e-1", moved) and last[:2] == ("e-3", old)
    assert [(n.state, n.reason) for n in _recorded(first[2])[0]] == [
        ("delivered", ""),
        ("failed", "webhook_missing"),
    ]
    assert [n.reason for n in _recorded(last[2])[0]] == ["webhook_unknown"]
    assert app._OPEN[0] not in first[2]


async def test_settle_sends_the_pending_notices_of_a_completed_erasure(
    world: World, ledger: Ledger
) -> None:
    """Fails when a notice a completed erasure left pending, held for the rollout or left
    by a build without the notify step, is never sent, or when a webhook one is enqueued
    before every process sends it as one."""
    pending = [
        NoticeRecord(TABLE.source_id, "handbook", "pages", 3, "webhook", webhook_id="wh1"),
        NoticeRecord(PUSH.source_id, "handbook", "pushed", 2, "mail"),
    ]
    ledger.rows = [_completed("e-1", pending)]
    world.fleet_ready = False
    assert await app.settle() == 1
    got = _notices(ledger.written[-1][2])
    assert (got["pages"].state, got["pushed"].state) == ("pending", "delivered")
    assert world.announced == [] and len(world.mailed) == 1

    ledger.rows = [{**ledger.rows[0], "detail": ledger.written[-1][2]}]
    world.fleet_ready = True
    assert await app.settle() == 1
    got = _notices(ledger.written[-1][2])
    assert (got["pages"].state, got["pages"].event_id) == ("enqueued", "ev-1111")
    assert len(world.announced) == 1 and len(world.mailed) == 1


async def test_a_notice_the_pass_sent_late_is_kept_from_its_enqueue(
    world: World, ledger: Ledger
) -> None:
    """Fails when a webhook notice the recovery pass enqueues for an erasure completed
    longer ago than the delivery records are kept is failed as unknown on the next pass,
    while its delivery is still under way."""
    old = NOW - timedelta(days=4)
    pending = NoticeRecord(TABLE.source_id, "handbook", "pages", 3, "webhook", webhook_id="wh1")
    ledger.rows = [_completed("e-1", [pending], old)]
    assert await app.settle() == 1
    (sent,) = _recorded(ledger.written[-1][2])[0]
    assert sent.state == "enqueued"

    ledger.rows = [{**ledger.rows[0], "detail": ledger.written[-1][2]}]
    assert await app.settle() == 0
    assert len(ledger.written) == 1


async def test_a_pass_reads_each_namespaces_webhooks_and_the_registrants_once(
    world: World, ledger: Ledger
) -> None:
    """Fails when the recovery pass reads a namespace's webhooks, or the registrants,
    again for each completed erasure it sends pending notices of."""

    def pending(source: OwnerSource, channel: Any) -> NoticeRecord:
        hook = source.owner_webhook if channel == "webhook" else ""
        return NoticeRecord(source.source_id, "handbook", source.name, 1, channel, webhook_id=hook)

    ledger.rows = [
        _completed("e-1", [pending(TABLE, "webhook"), pending(PUSH, "mail")]),
        _completed("e-2", [pending(TABLE, "webhook"), pending(PUSH, "mail")]),
    ]
    assert await app.settle() == 2
    assert (world.reads["taking"], world.reads["registrants"], world.reads["mailbox"]) == (1, 1, 1)
    assert len(world.announced) == 2 and len(world.mailed) == 2


async def test_settle_reads_on_from_the_last_full_batch(ledger: Ledger) -> None:
    """Fails when a pass reads the same oldest rows again while their deliveries are under
    way, so a later erasure's notices would never settle."""
    ledger.rows = [
        _completed("e-1", [_enqueued("ev-1")]),
        _completed("e-2", [_enqueued("ev-2")], NOW + timedelta(minutes=1)),
    ]
    await app.settle(limit=2)
    await app.settle(limit=2)
    ledger.rows = ledger.rows[:1]
    await app.settle(limit=2)
    await app.settle(limit=2)
    last = (NOW + timedelta(minutes=1), "e-2")
    assert ledger.afters == [None, last, last, None]


async def test_settle_logs_a_move_only_once_it_wrote_it(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ledger.rows = [_completed("e-1", [_enqueued("ev-1")])]
    ledger.outcomes = {"ev-1": "delivered"}

    ledger.lands = False
    with caplog.at_level(logging.INFO, logger=app.log.name):
        # Another writer moved the row on since the read: nothing landed, nothing counted.
        assert await app.settle() == 0
    assert ledger.written and "owner notice" not in caplog.text
    ledger.lands = True
    with caplog.at_level(logging.INFO, logger=app.log.name):
        assert await app.settle() == 1
    assert "state=delivered" in caplog.text
    caplog.clear()

    async def refused(erasure_id: str, *, was: str, detail: str) -> bool:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(app.erasure_ledger, "rewrite_detail", refused)
    with caplog.at_level(logging.INFO, logger=app.log.name), pytest.raises(RuntimeError):
        await app.settle()
    assert "owner notice" not in caplog.text


# ------------------------------------------------------------ the record and the receipt


def test_a_record_entry_that_does_not_parse_is_left_out() -> None:
    good = domain.encoded([_enqueued("ev-1")])[0]
    detail = {
        domain.DETAIL_KEY: [good, {"source": "x"}, {**good, "state": "lost"}, "junk"],
        domain.CUT_KEY: {"handbook": "2", "other": "many"},
    }
    assert domain.notices_of(detail) == [_enqueued("ev-1")]
    assert domain.cut_of(detail) == {"handbook": 2}
    assert domain.notices_of({}) is None and domain.cut_of({domain.CUT_KEY: [1]}) == {}
    assert _recorded("not json") == ([], {}) and _recorded("") == ([], {})


def test_the_postgres_ledger_keeps_a_namespace_erasures_detail_without_its_notices() -> None:
    """Fails when the Postgres ledger keeps the notices of a namespace erasure's `detail`:
    a replay after a restore writes the row again from it, and the recovery pass would
    send a notice still pending there again."""
    plan = {label_reach.PLAN_KEY: "org"}
    noticed = app._dumps(domain.with_notices(plan, [_enqueued("ev-1")], cut={"handbook": 2}))
    assert (
        json.loads(pg_ledger._kept_detail({"scope_type": "namespace", "detail": noticed})) == plan
    )
    alone = app._dumps(domain.with_notices({}, [_enqueued("ev-1")]))
    assert pg_ledger._kept_detail({"scope_type": "namespace_list", "detail": alone}) == ""
    assert pg_ledger._kept_detail({"scope_type": "namespace", "detail": "not json"}) == "not json"
    assert pg_ledger._kept_detail({"scope_type": "speaker", "detail": noticed}) == ""


def test_a_mirror_receipt_names_the_notices_without_their_counts() -> None:
    receipt = {"owner_notices": [{"source": "pages", "documents": 3, "state": "delivered"}]}
    assert codes_only(receipt)["owner_notices"] == [
        {"source": "pages", "documents": None, "state": "delivered"}
    ]


def _speaker_row(**extra: Any) -> dict[str, Any]:
    """A completed person erasure of `sw.NS` whose notices name a source in its scope, one
    in a namespace the reader's view shows, and one in a namespace it hides."""
    notices = [
        NoticeRecord("s-1", sw.NS, "pages", 3, "webhook", webhook_id="wh1", state="delivered"),
        NoticeRecord("s-2", "open", "pushed", 2, "mail", state="delivered"),
        NoticeRecord("s-3", "vault", "zqcanary", 1, "mail", state="delivered"),
    ]
    cut = {sw.NS: 2, "open": 1, "vault": 5}
    return {
        "id": "00000000-0000-4000-8000-000000000001",
        "org": sw.ORG,
        "scope_type": "speaker",
        "scope_value": sw.stored(sw.request(namespaces=[sw.NS])),
        "requester": "ops@example.com",
        "status": "completed",
        "current_step": 9,
        "failure_reason": "",
        "requested_at": NOW,
        "completed_at": NOW,
        "residue_count": 0,
        "verified_at": NOW,
        "residue": "{}",
        "census": "{}",
        "purge": True,
        "detail": app._dumps(domain.with_notices({}, notices, cut=cut)),
        **extra,
    }


async def test_a_person_receipt_names_a_notice_only_where_the_reader_sees_its_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a person receipt lists, or counts in its cut, a source of a namespace
    the view its read was decided on hides, when it leaves out one in its scope or in a
    namespace the view shows, or when a mirror-marked receipt shows a count to a reader
    who is no platform admin."""
    row = _speaker_row()
    reader = AuthInfo(
        subject="dana@acme.com",
        org=sw.ORG,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )

    async def fetch(*_: Any, **__: Any) -> dict[str, Any]:
        return row

    async def view(*_: Any, **__: Any) -> OrgWideView:
        return OrgWideView(hidden=frozenset({"vault"}), readable=frozenset())

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_holds(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(handlers.erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", view)
    monkeypatch.setattr(handlers.auth_context, "current_auth", lambda: reader)
    monkeypatch.setattr(handlers, "_set_derived_fields", nothing)
    monkeypatch.setattr(handlers, "_set_added_fields", nothing)
    monkeypatch.setattr(handlers, "_hold_fields", no_holds)

    out = await handlers.handle_erasure_status(ErasureStatusInput(erasure_id=row["id"]))
    assert [(n.namespace, n.source, n.documents) for n in out.owner_notices] == [
        (sw.NS, "pages", 3),
        ("open", "pushed", 2),
    ]
    assert out.owner_notices_cut == 3
    assert "zqcanary" not in out.model_dump_json()

    row = _speaker_row(mirror_marked=True)
    out = await handlers.handle_erasure_status(ErasureStatusInput(erasure_id=row["id"]))
    assert [(n.source, n.documents) for n in out.owner_notices] == [
        ("pages", None),
        ("pushed", None),
    ]


def test_an_erasures_own_notices_are_no_residue_of_its_namespace() -> None:
    (outbox,) = [s for s in census._CENSUS if s.table == "loom.memory_webhook_outbox"]
    assert "'source.erasure_notice'" in (outbox.not_residue or "")
    assert "'memory.erased'" in (outbox.not_residue or "")


def test_the_gate_is_its_own_migration() -> None:
    """Fails when the notice gate's number names no migration file, or another's."""
    migrations = ROOT / "schemas" / "migrations"
    (path,) = migrations.glob(f"{domain.OWNER_NOTICE_MIGRATION:03d}_*.sql")
    assert path.name == f"{domain.OWNER_NOTICE_MIGRATION}_owner_notice_gate.sql"


def test_the_cli_prints_each_owner_notice() -> None:
    lines = status_lines(
        {
            "erasure_id": "e-1",
            "scope_type": "namespace",
            "scope_value": "handbook",
            "status": "completed",
            "owner_notices": [
                {
                    "source": "pages",
                    "namespace": "handbook",
                    "channel": "webhook",
                    "state": "failed",
                    "reason": "webhook_dead",
                    "documents": 3,
                },
                {
                    "source": "pushed",
                    "namespace": "handbook",
                    "channel": "mail",
                    "state": "delivered",
                    "reason": "",
                    "documents": None,
                },
            ],
            "owner_notices_cut": 4,
        }
    )
    assert (
        "Owner of handbook/pages, 3 copies: webhook, failed (webhook_dead); "
        "raw records owner managed"
    ) in lines
    assert "Owner of handbook/pushed: mail, delivered; raw records owner managed" in lines
    assert "Owners not told: 4 sources past the notices one erasure sends" in lines


def test_the_email_names_the_source_the_count_and_the_erasure_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mail_from", "loom@example.com")
    msg = mail._owner_notice(
        "ann@example.com",
        source="pages",
        namespace="handbook",
        documents=12,
        erasure_id="e-1",
        url="https://loom.example.com/library?namespace=handbook&sources=open",
    )
    body = msg.get_content()
    assert msg["Subject"] == "Erasure notice for the source pages on Loom"
    assert "12 documents" in body and "e-1" in body and "remain in your system" in body
    assert body.count("@") == 0


# ------------------------------------------------------------ the sources


def _assigned(
    reader: str, name: str = "pages", source_id: str = TABLE.source_id
) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader=reader,
        ref="pages-1",
        generation=1,
        profile_digest="ab" * 32,
        selection="listed",
        changed_since=False,
        max_documents=2000,
        paused=False,
    )
    return encode_assigned_source(
        org=ORG,
        namespace="handbook",
        name=name,
        source_id=source_id,
        worker_subject="sa:pages-sync",
        registrant="ann",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="*"),),
    )


def test_only_a_table_or_push_source_holds_its_owners_data_retired_or_not() -> None:
    assert holds_owner_data(_assigned("table")) and holds_owner_data(_assigned("push"))
    assert holds_owner_data(retired(_assigned("table"), pending_delete=True))
    assert not holds_owner_data(_assigned("pages"))
    assert not holds_owner_data(
        KnowledgeSource(org=ORG, namespace="handbook", name="w", kind="web", source_id="x")
    )


async def test_by_id_only_a_table_or_push_source_is_read_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _assigned("table"),
        _assigned("push", "pushed", PUSH.source_id),
        _assigned("pages", "plain", IDLE.source_id),
    ]
    asked: list[list[str]] = []

    async def latest_by_id(org: str, source_ids: list[str]) -> list[KnowledgeSource]:
        asked.append(list(source_ids))
        return [r for r in rows if r.source_id in source_ids]

    async def owner_webhooks(org: str, keys: Any) -> dict[tuple[str, str, str], str]:
        return {("handbook", "pages", TABLE.source_id): "wh1"}

    monkeypatch.setattr(owner_sources.store, "latest_by_id", latest_by_id)
    monkeypatch.setattr(owner_sources.catalog_store, "owner_webhooks", owner_webhooks)
    ids = [TABLE.source_id, PUSH.source_id, IDLE.source_id]
    found = await owner_sources.by_ids(ORG, ids)
    assert [(s.name, s.registrant, s.owner_webhook) for s in found] == [
        ("pages", "ann", "wh1"),
        ("pushed", "ann", ""),
    ]
    assert await owner_sources.registrants(ORG, [PUSH.source_id, PUSH.source_id]) == {
        PUSH.source_id: "ann"
    }
    assert asked == [sorted(ids), [PUSH.source_id]]


async def test_copies_are_counted_in_every_namespace_the_erasure_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    async def count_copies_by_source(org: str, namespace: str, ids: Any) -> dict[str, int]:
        asked.append(namespace)
        return {TABLE.source_id: 2} if namespace != "handbook~derived" else {TABLE.source_id: 1}

    monkeypatch.setattr(owner_sources.store, "count_copies_by_source", count_copies_by_source)
    namespaces = ["handbook", "handbook~derived", "acl-1"]
    got = await owner_sources.copies_in(ORG, namespaces, [TABLE.source_id])
    assert got == {TABLE.source_id: 5} and asked == namespaces
    assert await owner_sources.copies_in(ORG, namespaces, []) == {} and len(asked) == 3


# ------------------------------------------------------------ the statements


async def test_the_reads_of_cards_and_attempts_carry_their_keys() -> None:
    ch = RecordingCH().on("owner_webhook", []).on("memory_webhook_attempts", [])
    await catalog_store.owner_webhooks(ORG, [("handbook", "pages", TABLE.source_id)], ch=ch)
    await webhook_store.ended_events(["ev-1"], since=NOW, ch=ch)
    assert await webhook_store.ended_events([], since=NOW, ch=ch) == {}
    cards, attempts = ch.calls
    assert cards.params["keys"] == [("handbook", "pages", TABLE.source_id)]
    assert "owner_webhook != ''" in cards.sql
    assert attempts.params == {"since": NOW, "ids": ["ev-1"]}
    assert "status IN ('delivered', 'dead')" in attempts.sql


def _ledger_row(erasure_id: str, status: str, detail: str, at: datetime) -> dict[str, Any]:
    return {
        "id": erasure_id,
        "org": ORG,
        "scope_type": "namespace",
        "scope_value": "handbook",
        "requester": "ops@example.com",
        "status": status,
        "requested_at": at,
        "completed_at": at if status == "completed" else None,
        "version": 1,
        "detail": detail,
    }


@local_ch
async def test_the_settle_statements_read_by_cursor_and_rewrite_a_row_that_did_not_move(
    tmp_path: Path,
) -> None:
    """Against the ledger's own table: the read keeps to completed rows with an open
    notice, pages by completion time and id, and the rewrite keeps every other column,
    lands one version above, and writes nothing once `detail` moved on."""
    kept = KeptCH(tmp_path, ddl("erasure_requests"))
    at = datetime.now().replace(microsecond=0) - timedelta(hours=2)
    waiting = app._dumps(domain.with_notices({}, [_enqueued("ev-1")]))
    pending = app._dumps(
        domain.with_notices({}, [NoticeRecord("s", "handbook", "pushed", 1, "mail")])
    )
    sent = NoticeRecord("s", "handbook", "pushed", 1, "mail", state="delivered")
    settled = app._dumps(domain.with_notices({}, [sent]))
    first, second, done, running = (str(uuid.uuid4()) for _ in range(4))
    await kept.insert(
        "loom.erasure_requests",
        [
            _ledger_row(first, "completed", waiting, at),
            _ledger_row(second, "completed", pending, at + timedelta(minutes=1)),
            _ledger_row(done, "completed", settled, at),
            _ledger_row(running, "in_progress", waiting, at),
        ],
    )

    page = await erasure_ledger.completed_detail_with(app._OPEN, after=None, limit=1, ch=kept)
    assert [str(r["id"]) for r in page] == [first]
    after = (page[0]["completed_at"], str(page[0]["id"]))
    page = await erasure_ledger.completed_detail_with(app._OPEN, after=after, limit=1, ch=kept)
    assert [str(r["id"]) for r in page] == [second]

    assert await erasure_ledger.rewrite_detail(first, was=waiting, detail=settled, ch=kept)
    assert not await erasure_ledger.rewrite_detail(first, was=waiting, detail="{}", ch=kept)
    (row,) = await kept.query_all(
        "SELECT detail, version, completed_at, status, requester FROM loom.erasure_requests "
        "FINAL WHERE id = {id:UUID}",
        {"id": first},
    )
    assert (row["detail"], int(row["version"]), row["status"]) == (settled, 2, "completed")
    assert (row["completed_at"], row["requester"]) == (at, "ops@example.com")


@local_ch
async def test_a_notice_outcome_is_its_newest_attempts_end_in_the_attempts_table(
    tmp_path: Path,
) -> None:
    kept = KeptCH(tmp_path, ddl("memory_webhook_attempts"))
    at = datetime.now().replace(microsecond=0)

    def attempt(event_id: str, status: str, version: int, error: str = "") -> dict[str, Any]:
        return {
            "event_id": event_id,
            "status": status,
            "attempts": version,
            "next_attempt_at": at,
            "last_error": error,
            "recorded_at": at,
            "version": version,
        }

    await kept.insert(
        "loom.memory_webhook_attempts",
        [
            attempt("ev-1", "leased", 1),
            attempt("ev-1", "delivered", 2),
            attempt("ev-2", "dead", 1, "the webhook was removed"),
            attempt("ev-3", "dead", 1),
            attempt("ev-3", "failed", 2),
        ],
    )
    got = await webhook_store.ended_events(
        ["ev-1", "ev-2", "ev-3", "ev-4"], since=at - timedelta(days=1), ch=kept
    )
    assert got == {"ev-1": ("delivered", ""), "ev-2": ("dead", "the webhook was removed")}


@local_ch
async def test_a_name_assigned_again_holds_only_its_new_source(tmp_path: Path) -> None:
    """Fails when the read by id answers a source whose name now holds another one."""
    kept = KeptCH(tmp_path, ddl("knowledge_sources"))
    old, new = str(uuid.uuid4()), str(uuid.uuid4())

    def version(source_id: str, n: int, registrant: str) -> dict[str, Any]:
        return {
            "org": ORG,
            "namespace": "handbook",
            "name": "pages",
            "kind": "web",
            "source_id": source_id,
            "registrant_subject": registrant,
            "active": True,
            "version": n,
        }

    await kept.insert("loom.knowledge_sources", [version(old, 1, "ann"), version(new, 2, "bob")])
    assert await sources_store.latest_by_id(ORG, [old], ch=kept) == []
    (found,) = await sources_store.latest_by_id(ORG, [old, new], ch=kept)
    assert (found.source_id, found.registrant_subject) == (new, "bob")
