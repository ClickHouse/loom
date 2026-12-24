"""An erasure's notices to the owners of the table and push sources it reached
(server/erasure/app/owner_notices.py, server/erasure/domain/owner_notices.py):

- capture records one notice per source that owns a reached copy, with the owner webhook
  while it takes the notice, else mail to a verified address, else none (failed at once);
  a run again keeps the first run's record, and the record holds no address;
- notify sends each pending notice once, keeps what it sent when a send fails, and reads
  the address again;
- the recovery pass settles an enqueued notice by its delivery's end, and writes the row
  only while it reads as it did;
- the receipt lists the notices, a mirror receipt without counts, and the CLI prints them;
- the email names the source, the count and the erasure, and nothing else.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest
from loom.cli_erasure_saga import status_lines

from server.erasure.app import owner_notices as app
from server.erasure.app.handlers import _detail_notices
from server.erasure.domain import owner_notices as domain
from server.erasure.domain.owner_notices import OwnerNotice
from server.erasure.domain.receipts import codes_only
from server.erasure.store import census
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
from server.memory.app import webhooks
from server.memory.store import webhooks as webhook_store
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
NOW = datetime(2026, 12, 1, 12, 0)
TABLE = OwnerSource("11111111-1111-4111-8111-111111111111", "handbook", "pages", "ann", "wh1")
PUSH = OwnerSource("22222222-2222-4222-8222-222222222222", "handbook", "pushed", "bob", "")
SILENT = OwnerSource("33333333-3333-4333-8333-333333333333", "handbook", "quiet", "agent:x", "")
IDLE = OwnerSource("44444444-4444-4444-8444-444444444444", "handbook", "idle", "ann", "")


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
    announced: list[dict[str, Any]] = field(default_factory=list)
    mailed: list[dict[str, Any]] = field(default_factory=list)
    reads: Counter[str] = field(default_factory=Counter)
    refuse_announce: bool = False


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

    async def registrant_of(org: str, namespace: str, name: str, source_id: str) -> str:
        return next((s.registrant for s in w.sources if s.source_id == source_id), "")

    async def takes(org: str, namespace: str, webhook_id: str, event: str) -> bool:
        return (namespace, webhook_id) in w.hooks

    async def announce_notice(org: str, namespace: str, webhook_id: str, **kw: Any) -> str:
        if w.refuse_announce:
            raise RuntimeError("outbox insert refused")
        w.announced.append({"namespace": namespace, "webhook_id": webhook_id, **kw})
        return f"ev-{kw['source_id'][:4]}"

    async def owner_mailbox(org: str, subject: str) -> str:
        return w.mailboxes.get(subject, "")

    async def send_owner_notice(to: str, **kw: Any) -> bool:
        w.mailed.append({"to": to, **kw})
        return w.mail_takes

    monkeypatch.setattr(owner_sources, "active_in", active_in)
    monkeypatch.setattr(owner_sources, "by_ids", by_ids)
    monkeypatch.setattr(owner_sources, "copies_in", copies_in)
    monkeypatch.setattr(owner_sources, "registrant_of", registrant_of)
    monkeypatch.setattr(webhooks, "takes", takes)
    monkeypatch.setattr(webhooks, "announce_notice", announce_notice)
    monkeypatch.setattr(admin_mail, "owner_mailbox", owner_mailbox)
    monkeypatch.setattr(mail, "can_send", lambda: w.mail_on)
    monkeypatch.setattr(mail, "send_owner_notice", send_owner_notice)
    return w


def _row(detail: str = "") -> dict[str, Any]:
    return {"id": "e-1", "org": ORG, "detail": detail}


def _notices(detail: str) -> dict[str, OwnerNotice]:
    return {n.source: n for n in _detail_notices(detail)}


# ------------------------------------------------------------ capture


async def test_capture_picks_each_sources_channel_and_keeps_no_address(world: World) -> None:
    row = _row()
    assert await app.capture_namespace(ORG, ["handbook", "handbook~derived"], row) == 0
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


async def test_a_webhook_that_no_longer_takes_the_notice_falls_back_to_mail(world: World) -> None:
    world.hooks.clear()
    world.mail_on = False
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    got = _notices(row["detail"])
    # ann has a verified address, but this server sends no mail.
    assert (got["pages"].channel, got["pages"].reason) == ("none", "no_channel")
    assert got["pushed"].channel == "none"


async def test_a_capture_run_again_keeps_the_first_runs_record(world: World) -> None:
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    first = row["detail"]
    world.copies[TABLE.source_id] = 0  # the sources retired since
    await app.capture_namespace(ORG, "handbook", row)
    assert row["detail"] == first and world.reads["active_in"] == 1


async def test_capture_keeps_the_rest_of_the_detail(world: World) -> None:
    row = _row(json.dumps({"other": 1}))
    await app.capture_namespace(ORG, "handbook", row)
    assert json.loads(row["detail"])["other"] == 1


async def test_capture_records_at_most_its_bound(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "MAX_NOTICES", 2)
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    assert len(_detail_notices(row["detail"])) == 2


# ------------------------------------------------------------ notify


async def test_notify_sends_each_notice_on_its_channel(world: World) -> None:
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    assert await app.notify_namespace(ORG, row) == 2
    got = _notices(row["detail"])
    assert (got["pages"].state, got["pages"].event_id) == ("enqueued", "ev-1111")
    assert got["pushed"].state == "delivered"
    assert got["quiet"].state == "failed"
    (sent,) = world.announced
    assert (sent["webhook_id"], sent["source"], sent["documents"], sent["erasure_id"]) == (
        "wh1",
        "pages",
        3,
        "e-1",
    )
    (mailed,) = world.mailed
    assert (mailed["to"], mailed["source"], mailed["documents"]) == ("bob@example.com", "pushed", 2)
    # A run again sends nothing twice.
    assert await app.notify_namespace(ORG, row) == 2
    assert len(world.announced) == 1 and len(world.mailed) == 1


async def test_a_notice_fails_when_its_channel_went_away(world: World) -> None:
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    world.hooks.clear()
    world.mail_takes = False
    await app.notify_namespace(ORG, row)
    got = _notices(row["detail"])
    assert (got["pages"].state, got["pages"].reason) == ("failed", "webhook_missing")
    assert (got["pushed"].state, got["pushed"].reason) == ("failed", "mail_refused")


async def test_mail_turned_off_or_an_address_gone_fails_the_mail_notice(world: World) -> None:
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    world.mailboxes.clear()
    await app.notify_namespace(ORG, row)
    assert _notices(row["detail"])["pushed"].reason == "no_channel"

    row = _row()
    world.mailboxes["bob"] = "bob@example.com"
    await app.capture_namespace(ORG, "handbook", row)
    world.mail_on = False
    await app.notify_namespace(ORG, row)
    assert _notices(row["detail"])["pushed"].reason == "mail_off"


async def test_a_notice_not_stored_fails_the_step_and_keeps_what_was_sent(world: World) -> None:
    world.sources = [PUSH, TABLE]
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    world.refuse_announce = True
    with pytest.raises(RuntimeError):
        await app.notify_namespace(ORG, row)
    got = _notices(row["detail"])
    assert (got["pushed"].state, got["pages"].state) == ("delivered", "pending")
    world.refuse_announce = False
    await app.notify_namespace(ORG, row)
    assert _notices(row["detail"])["pages"].state == "enqueued"
    assert len(world.mailed) == 1


async def test_a_namespace_with_no_owner_source_sends_nothing(world: World) -> None:
    world.sources = []
    row = _row()
    await app.capture_namespace(ORG, "handbook", row)
    assert await app.notify_namespace(ORG, row) == 0
    assert _detail_notices(row["detail"]) == [] and world.announced == []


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
    await app.capture_speaker(run)  # type: ignore[arg-type]
    (notice,) = domain.notices_of(run.detail) or []
    assert (notice.source, notice.documents, notice.channel) == ("pages", 3, "webhook")
    assert run.detail["counts"] == {"documents_rewritten": 2} and run.saved
    assert await app.notify_speaker(run) == 1  # type: ignore[arg-type]
    assert (domain.notices_of(run.detail) or [])[0].state == "enqueued"


async def test_a_person_erasure_of_no_copy_reads_no_source(world: World) -> None:
    run = Run(items={"document": [("document", "handbook", "doc://member/page", "")]})
    await app.capture_speaker(run)  # type: ignore[arg-type]
    assert domain.notices_of(run.detail) == [] and world.reads["by_ids"] == 0


# ------------------------------------------------------------ settling


def _enqueued(event_id: str, source: str = "pages") -> OwnerNotice:
    return OwnerNotice(
        source_id=f"id-{source}",
        namespace="handbook",
        source=source,
        documents=1,
        channel="webhook",
        webhook_id="wh1",
        state="enqueued",
        event_id=event_id,
    )


def test_a_delivery_end_settles_an_enqueued_notice() -> None:
    n = _enqueued("ev-1")
    assert domain.settled(n, "delivered", expired=False).state == "delivered"
    assert domain.settled(n, "removed", expired=False).reason == "webhook_missing"
    assert domain.settled(n, "dead", expired=False).reason == "webhook_dead"
    assert domain.settled(n, None, expired=False) == n
    assert domain.settled(n, None, expired=True).reason == "webhook_unknown"
    mailed = OwnerNotice("id", "handbook", "pushed", 1, "mail", state="delivered")
    assert domain.settled(mailed, "dead", expired=True) == mailed


async def test_settle_writes_a_row_only_when_a_notice_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moved = app._dumps(domain.with_notices({}, [_enqueued("ev-1"), _enqueued("ev-2", "b")]))
    still = app._dumps(domain.with_notices({}, [_enqueued("ev-3")]))
    old = app._dumps(domain.with_notices({}, [_enqueued("ev-4")]))
    rows = [
        {"id": "e-1", "org": ORG, "detail": moved, "completed_at": NOW},
        {"id": "e-2", "org": ORG, "detail": still, "completed_at": NOW},
        {"id": "e-3", "org": ORG, "detail": old, "completed_at": NOW - timedelta(days=4)},
    ]
    written: list[tuple[str, str, str]] = []

    async def completed_detail_with(needle: str, *, limit: int) -> list[dict[str, Any]]:
        assert needle in moved and limit == app.SETTLE_BATCH
        return rows

    async def rewrite_detail(erasure_id: str, *, was: str, detail: str) -> None:
        written.append((erasure_id, was, detail))

    async def notice_outcomes(org: str, ids: Sequence[str]) -> dict[str, str]:
        return {"ev-1": "delivered", "ev-2": "removed"}

    monkeypatch.setattr(app.erasure_ledger, "completed_detail_with", completed_detail_with)
    monkeypatch.setattr(app.erasure_ledger, "rewrite_detail", rewrite_detail)
    monkeypatch.setattr(webhooks, "notice_outcomes", notice_outcomes)
    monkeypatch.setattr(app, "naive_utc_now", lambda: NOW + timedelta(hours=1))

    assert await app.settle() == 2
    (first, last) = written
    assert first[:2] == ("e-1", moved) and last[:2] == ("e-3", old)
    assert [(n.state, n.reason) for n in _detail_notices(first[2])] == [
        ("delivered", ""),
        ("failed", "webhook_missing"),
    ]
    assert [n.reason for n in _detail_notices(last[2])] == ["webhook_unknown"]
    assert app._WAITING not in first[2]


# ------------------------------------------------------------ the record and the receipt


def test_a_record_entry_that_does_not_parse_is_left_out() -> None:
    good = domain.encoded([_enqueued("ev-1")])[0]
    detail = {domain.DETAIL_KEY: [good, {"source": "x"}, {**good, "state": "lost"}, "junk"]}
    assert domain.notices_of(detail) == [_enqueued("ev-1")]
    assert domain.notices_of({}) is None
    assert _detail_notices("not json") == [] and _detail_notices("") == []


def test_a_mirror_receipt_names_the_notices_without_their_counts() -> None:
    receipt = {"owner_notices": [{"source": "pages", "documents": 3, "state": "delivered"}]}
    assert codes_only(receipt)["owner_notices"] == [
        {"source": "pages", "documents": None, "state": "delivered"}
    ]


def test_an_erasures_own_notices_are_no_residue_of_its_namespace() -> None:
    (outbox,) = [s for s in census._CENSUS if s.table == "loom.memory_webhook_outbox"]
    assert "'source.erasure_notice'" in (outbox.not_residue or "")
    assert "'memory.erased'" in (outbox.not_residue or "")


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
        }
    )
    assert (
        "Owner of handbook/pages, 3 copies: webhook, failed (webhook_dead); "
        "raw records owner managed"
    ) in lines
    assert "Owner of handbook/pushed: mail, delivered; raw records owner managed" in lines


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


async def test_a_name_assigned_again_is_another_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """By id, a source is read from the latest row of its name; one whose name now holds
    another registration, or another reader, is left out."""
    rows = {
        "pages": _assigned("table"),
        "pushed": _assigned("push", "pushed", PUSH.source_id),
        "moved": _assigned("table", "moved", "99999999-9999-4999-8999-999999999999"),
        "plain": _assigned("pages", "plain", IDLE.source_id),
    }
    ids = {
        TABLE.source_id: "pages",
        PUSH.source_id: "pushed",
        SILENT.source_id: "moved",
        IDLE.source_id: "plain",
    }

    async def names_by_id(org: str, source_ids: list[str]) -> list[tuple[str, str, str]]:
        return [(i, "handbook", ids[i]) for i in source_ids if i in ids]

    async def latest_source(org: str, namespace: str, name: str) -> KnowledgeSource:
        return rows[name]

    async def owner_webhooks(org: str, keys: Any) -> dict[tuple[str, str, str], str]:
        return {("handbook", "pages", TABLE.source_id): "wh1"}

    monkeypatch.setattr(owner_sources.store, "names_by_id", names_by_id)
    monkeypatch.setattr(owner_sources.store, "latest_source", latest_source)
    monkeypatch.setattr(owner_sources.catalog_store, "owner_webhooks", owner_webhooks)
    found = await owner_sources.by_ids(ORG, list(ids))
    assert [(s.name, s.registrant, s.owner_webhook) for s in found] == [
        ("pages", "ann", "wh1"),
        ("pushed", "ann", ""),
    ]
    assert await owner_sources.registrant_of(ORG, "handbook", "moved", SILENT.source_id) == ""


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


async def test_the_settle_statements_read_and_rewrite_one_row_by_its_key() -> None:
    ch = RecordingCH().on("FROM loom.erasure_requests FINAL", [])
    await erasure_ledger.completed_detail_with(app._WAITING, limit=5, ch=ch)
    await erasure_ledger.rewrite_detail("e-1", was="old", detail="new", ch=ch)
    read, rewrite = ch.calls
    assert "status = 'completed'" in read.sql and "LIMIT {limit:UInt32}" in read.sql
    assert read.params == {"needle": app._WAITING, "limit": 5}
    # The kept row is read as it is, the new detail and version replace it after the filter.
    inner = rewrite.sql.partition(" FROM (")[2]
    assert "detail = {was:String}" in inner and "id = {id:UUID}" in inner
    assert "{detail:String} AS detail, version + 1 AS version" in rewrite.sql
    assert rewrite.params == {"id": "e-1", "was": "old", "detail": "new"}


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
