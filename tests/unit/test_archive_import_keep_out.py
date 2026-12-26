"""An archive import under a keep-out entry of its namespace, over the real sync turn and
the real `discussion_writes.write_item` (docs/architecture/document-sources.md, "Archive
import"): a kept-out person's messages are stored as the placeholder, each document still
written, and counted `excluded: person` with no id of theirs anywhere in the job, the
preview counting what the run stores. A document the entry erased whole is neither
planned nor written while it still names the person, and a name the document shows that
the preview or the write cannot read pauses the import, while one only an excluded
author's left-out posts hold does not. Removing the entry later brings none of their
messages into an imported copy, and a second import of the export writes nothing. A legal
hold keeps the person's messages and counts none, and a credential only in a kept-out
message refuses nothing, nor does a form or a credential only in what the source's strip
rules remove. The count's words ("stored at most as a placeholder") hold for a document
the entry erased whole and one refused, which store nothing."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.erasure.domain import keep_out
from server.knowledge.app import (
    discussion_writes,
    source_exclusions,
    source_profile,
    source_sync,
    source_sync_slack,
    suppression,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, TurnMap
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.slack_archive import ArchiveCounts
from server.knowledge.domain.source_exclusions import Exclusion
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.observability import audit
from tests.unit.slack_fake import SCOPES, TEAM
from tests.unit.test_knowledge_source_slack import DESIGN, _added, _turn, _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import BEN, _answer, _Docs, _msg, _thread, _ts
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_source_sync_slack_archive import LINKS, OLD, Leg, _excluding
from tests.unit.test_knowledge_source_sync_slack_archive import leg as leg
from tests.unit.test_slack_speaker_suppression import _person, _stripping, _suppressor, _Writes

# The real write, kept before the `docs` fixture replaces it.
WRITE_ITEM = discussion_writes.write_item
BEN_EMAIL = "ben@example.com"
BEN_NAME = "Ben Ode"
T1_AT = OLD + timedelta(hours=2)  # Ana's thread with two replies from Ben
T2_AT = OLD + timedelta(hours=3)  # Ben's thread, both messages his
DAY_URI = slack_domain.day_address(TEAM, DESIGN, OLD.date())
T1_URI = slack_domain.thread_address(TEAM, DESIGN, _ts(T1_AT))
T2_URI = slack_domain.thread_address(TEAM, DESIGN, _ts(T2_AT))
# Ben's messages in each document of the export, by address.
BENS = {
    DAY_URI: ["my own note"],
    T1_URI: ["reply 0", "reply 1"],
    T2_URI: ["ben starts", "ben again"],
}
KEY = "AKIA" + "Q7" * 8  # a cloud key's shape, joined while the test runs


@dataclass
class KeptOut:
    """What the real write did: the `speaker.suppressed` and wait rows, the texts it handed
    the store by address (each noted in `docs` too, so later turns read the copies back),
    and every audit row of the leg."""

    writes: _Writes
    stored: dict[str, list[str]] = field(default_factory=dict)
    audits: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def ended(self) -> dict[str, Any]:
        (subject,) = [s for e, s in self.audits if e == "knowledge.source.archive_import.ended"]
        return subject


@pytest.fixture
def kept_out(
    request: pytest.FixtureRequest,
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[KeptOut]:
    """The real write over `docs`; an indirect parameter names the legal holds that cover
    each address."""
    state = KeptOut(_Writes(monkeypatch, holds=getattr(request, "param", ())))

    async def write_document(
        src: KnowledgeSource,
        f: Any,
        uri: str,
        content: str,
        *,
        turn_map: TurnMap,
        item_meta: ItemMeta,
        extra_metadata: dict[str, Any] | None,
        **kw: Any,
    ) -> bool:
        # The source's strip and the store's own keep-out test, as `write_document` runs
        # them before it writes.
        content = await source_profile.strip_text(src, content)
        if await kw["suppressor"].kept_out_by(uri, f["name"], content):
            return False
        state.stored.setdefault(uri, []).append(content)
        item = DiscussionItem(item_meta, f["name"], content, turn_map, extra_metadata or {})
        return await docs.write_item(src, f, item, **kw)

    async def emit(event: str, *, subject: dict[str, Any], **_: Any) -> None:
        state.audits.append((event, subject))

    world.slack.users[BEN]["profile"] = {"email": BEN_EMAIL}
    monkeypatch.setattr(source_sync_slack.discussion_writes, "write_item", WRITE_ITEM)
    monkeypatch.setattr(source_sync, "write_document", write_document)
    monkeypatch.setattr(audit, "emit", emit)
    yield state


def _export(world: _World, *, ana_root: str = "the plan", ben_reply: str = "reply 0") -> None:
    """In `design`, all long before the floor: a channel-day of one message each from Ana
    and Ben, Ana's thread T1 with Ben's two replies, and Ben's thread T2 of two messages."""
    world.slack.messages[DESIGN] = [
        _msg(OLD, "kickoff"),
        _msg(OLD + timedelta(hours=1), "my own note", BEN),
    ]
    ts = _thread(
        world, DESIGN, T1_AT, [T1_AT + timedelta(minutes=5), T1_AT + timedelta(minutes=10)]
    )
    root, first = world.slack.threads[(DESIGN, ts)][:2]
    root["text"], first["text"] = ana_root, ben_reply
    t2 = _ts(T2_AT)
    parent = _msg(T2_AT, "ben starts", BEN, thread_ts=t2, reply_count=1)
    parent["latest_reply"] = _ts(T2_AT + timedelta(minutes=5))
    world.slack.messages[DESIGN].append(parent)
    world.slack.threads[(DESIGN, t2)] = [
        parent,
        _msg(T2_AT + timedelta(minutes=5), "ben again", BEN, thread_ts=t2),
    ]


def _imported(
    world: _World, leg: Leg, monkeypatch: pytest.MonkeyPatch, *, person: dict[str, list[str]]
) -> tuple[KnowledgeSource, Any, ArchiveCounts]:
    """The export previewed and imported under the person's entry: the source, the job
    and the preview's counts."""
    src = _added(world, links=LINKS)
    _export(world)
    world.suppressor = _suppressor(_person(**person))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    preview = ArchiveCounts.from_json(leg.row(job).counts)
    leg.confirm(job)
    _turn(world, src, monkeypatch)
    assert leg.row(job).state == "done"
    return src, job, preview


@pytest.mark.parametrize(
    "person", [{"slack_user_ids": [BEN]}, {"emails": [BEN_EMAIL]}], ids=["member_id", "email"]
)
def test_a_kept_out_person_is_not_written_and_is_counted_without_their_id(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch, person: Any
) -> None:
    _, job, preview = _imported(world, leg, monkeypatch, person=person)

    assert preview.skipped == {"excluded: person": 5}
    assert (preview.documents, preview.messages) == (3, 7)
    assert leg.run_counts(job).to_json() == preview.to_json()
    # Every document is written, Ben's messages each the placeholder.
    assert sorted(kept_out.stored) == sorted(BENS)
    for uri, bodies in BENS.items():
        (text,) = kept_out.stored[uri]
        assert text.count(PLACEHOLDER) == len(bodies)
        assert not any(body in text for body in bodies) and BEN_NAME not in text
    # Ben's own thread is written as placeholders only: one of the three documents, and
    # Ana's two messages the only ones counted written.
    assert preview.messages - sum(preview.skipped.values()) == 2
    rows = [row for event, subjects in kept_out.writes.audits for row in subjects]
    assert {e for e, _ in kept_out.writes.audits} == {suppression.SUPPRESSED_EVENT}
    assert sorted(r["turns"] for r in rows) == [1, 2, 2]
    assert {r["entry_id"] for r in rows} == {"sx_1"} and kept_out.writes.waits == []
    # The job and its end name no one.
    row = leg.row(job)
    said = json.dumps([row.counts, row.preview, row.checkpoint, kept_out.ended()])
    assert not any(who in said for who in (BEN, BEN_EMAIL, BEN_NAME, "Ben"))
    assert kept_out.ended()["skipped"] == {"excluded: person": 5}


def test_after_the_entry_is_removed_the_imported_copies_stay_without_the_person(
    world: _World, docs: _Docs, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, _, _ = _imported(world, leg, monkeypatch, person={"slack_user_ids": [BEN]})
    written = len(docs.items)
    world.suppressor = None  # what `erasure.suppressions_remove` leaves: no active entry
    for _ in range(2):
        world.advance(900)
        _turn(world, src, monkeypatch)

    # Live sync writes no version at an imported address, so no word of Ben's comes back.
    assert [docs.written().count(u) for u in BENS] == [1, 1, 1]
    for uri, bodies in BENS.items():
        assert not any(b in text for text in docs.versions[uri].values() for b in bodies)
    # A second import of the same export finds every address held and writes nothing.
    again = leg.job(world, src)
    _turn(world, src, monkeypatch)
    counts = ArchiveCounts.from_json(leg.row(again).counts)
    assert leg.row(again).state == "previewed"
    assert (counts.documents, counts.skipped) == (0, {"already_imported": 7})
    leg.confirm(again)
    _turn(world, src, monkeypatch)
    assert leg.row(again).state == "done" and len(docs.items) == written


def test_a_document_the_entry_erased_whole_is_neither_planned_nor_written(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _export(world)
    t2 = _ts(T2_AT)  # Ana's reply in Ben's thread still writes his email
    world.slack.threads[(DESIGN, t2)].append(
        _msg(T2_AT + timedelta(minutes=10), f"ask {BEN_EMAIL}", thread_ts=t2)
    )
    base = _suppressor(_person(slack_user_ids=[BEN]))
    forms = keep_out.form_sha256(base.org, keep_out.Identifiers(emails=[BEN_EMAIL]), [])
    erased = replace(base.entries[0], added=frozenset({address_sha256(T2_URI)}), forms=forms)
    world.suppressor = suppression.Suppressor.of(base.org, [erased])
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    preview = ArchiveCounts.from_json(leg.row(job).counts)
    leg.confirm(job)
    _turn(world, src, monkeypatch)

    # The thread is kept out whole, Ana's reply with it, in the preview and the run alike.
    assert preview.skipped == {"excluded: person": 6}
    assert (preview.documents, preview.messages) == (2, 8)
    assert leg.row(job).state == "done" and T2_URI not in kept_out.stored
    assert leg.run_counts(job).to_json() == preview.to_json()


def test_a_name_the_write_cannot_read_again_pauses_the_import(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _export(world)
    world.suppressor = _suppressor(_person(emails=[BEN_EMAIL]))  # his email alone names him
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    judge = source_sync_slack._ArchiveSide.judge

    async def names_lost_after(side: Any, cid: str, item: Any) -> Any:
        judged = await judge(side, cid, item)
        source_sync_slack._CACHE.clear()  # the names the judge read expire before the write
        for _ in range(2):  # Ana's lookup and Ben's
            world.slack.queue("users.info", httpx.Response(500, json={"ok": False}))
        return judged

    monkeypatch.setattr(source_sync_slack._ArchiveSide, "judge", names_lost_after)
    _turn(world, src, monkeypatch)

    # Shown by id, Ben would be missed and his messages stored: the write waits instead.
    assert leg.row(job).paused_reason == "participants_unreadable"
    assert kept_out.stored == {}


def test_a_name_the_preview_cannot_read_pauses_it_with_nothing_counted(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No rule compares names: the entry alone makes the preview read every name strictly.
    source_sync_slack._CACHE.clear()
    src = _added(world, links=LINKS)
    _export(world)
    world.suppressor = _suppressor(_person(emails=[BEN_EMAIL]))
    world.slack.queue("users.info", httpx.Response(500, json={"ok": False}))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)

    # Shown by id, Ben would be missed and his messages counted written: the preview waits.
    row = leg.row(job)
    assert (row.state, row.paused_reason) == ("previewing", "participants_unreadable")
    assert ArchiveCounts.from_json(row.counts) == ArchiveCounts.from_json(job.counts)
    assert kept_out.stored == {}


def test_a_name_only_an_excluded_author_holds_may_stay_unread_at_the_write(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    _excluding(monkeypatch)
    src = _added(world, links=LINKS)
    _export(world)
    world.slack.threads[(DESIGN, _ts(T1_AT))][0].update(_answer(T1_AT, "Returns too."))
    world.suppressor = _suppressor(_person(emails=[BEN_EMAIL]))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    # Every name the documents show was read by the preview; the app's, never shown, fails.
    world.slack.queue("users.info", httpx.Response(500, json={"ok": False}))
    _turn(world, src, monkeypatch)

    assert world.slack.answers["users.info"] == []
    assert (leg.row(job).state, leg.row(job).paused_reason) == ("done", "")
    (text,) = kept_out.stored[T1_URI]
    assert "Returns too." not in text and text.count(PLACEHOLDER) == 2


@pytest.mark.parametrize("kept_out", [(4,)], indirect=True)
def test_a_source_hold_keeps_the_person_and_counts_none(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.held = HeldSet({"eng-slack": (4,)}, {})
    _, job, preview = _imported(world, leg, monkeypatch, person={"slack_user_ids": [BEN]})

    assert "excluded: person" not in preview.skipped and preview.documents == 3
    assert leg.run_counts(job).to_json() == preview.to_json()
    for uri, bodies in BENS.items():
        (text,) = kept_out.stored[uri]
        assert PLACEHOLDER not in text and all(b in text for b in bodies)  # a hold wins
    # One wait row per document, for the release to erase Ben's turns there.
    waits = kept_out.writes.waits
    assert sorted(n for w in waits for n in w["turns"].values()) == [1, 2, 2]
    assert kept_out.writes.audits == []


@pytest.mark.parametrize(
    ("where", "refused"), [("ben_reply", False), ("ana_root", True)], ids=["ben", "ana"]
)
def test_a_credential_only_in_a_kept_out_message_is_not_refused(
    world: _World,
    leg: Leg,
    kept_out: KeptOut,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    refused: bool,
) -> None:
    src = _added(world, links=LINKS)
    _export(world, **{where: f"the key is {KEY}"})
    world.suppressor = _suppressor(_person(slack_user_ids=[BEN]))
    world.set_controls(src)
    world.controls[src.name]["secret_policy"] = "refuse"  # the policy the turn binds
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    preview = ArchiveCounts.from_json(leg.row(job).counts)
    leg.confirm(job)
    _turn(world, src, monkeypatch)

    if refused:  # Ana's own words hold it: the thread is refused, Ben's replies kept out
        assert preview.skipped == {"excluded: person": 5, "secret_refused": 1}
        assert T1_URI not in kept_out.stored
    else:  # the placeholder replaces Ben's reply, so the stored text holds no value
        assert preview.skipped == {"excluded: person": 5}
        (text,) = kept_out.stored[T1_URI]
        assert KEY not in text and text.count(PLACEHOLDER) == 2
    assert leg.run_counts(job).to_json() == preview.to_json()


def test_a_form_or_a_credential_only_in_stripped_boilerplate_keeps_nothing_out(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write strips the source's boilerplate before its keep-out test and its screen,
    and the preview reads the text the same way: Ben's thread, erased whole, is written
    once his email is only in a footer, and Ana's thread is not refused for a key there."""
    src = _added(world, links=LINKS)
    _export(world, ana_root=f"the plan [footer: {KEY}]")
    t2 = _ts(T2_AT)
    world.slack.threads[(DESIGN, t2)].append(
        _msg(T2_AT + timedelta(minutes=10), f"noted [footer: ask {BEN_EMAIL}]", thread_ts=t2)
    )
    _stripping(monkeypatch, r" \[footer:[^\]]*\]")
    base = _suppressor(_person(slack_user_ids=[BEN]))
    forms = keep_out.form_sha256(base.org, keep_out.Identifiers(emails=[BEN_EMAIL]), [])
    erased = replace(base.entries[0], added=frozenset({address_sha256(T2_URI)}), forms=forms)
    world.suppressor = suppression.Suppressor.of(base.org, [erased])
    world.set_controls(src)
    world.controls[src.name]["secret_policy"] = "refuse"
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    preview = ArchiveCounts.from_json(leg.row(job).counts)
    leg.confirm(job)
    _turn(world, src, monkeypatch)

    assert preview.skipped == {"excluded: person": 5}
    assert (preview.documents, preview.messages) == (3, 8)
    assert leg.run_counts(job).to_json() == preview.to_json()
    stored = [text for texts in kept_out.stored.values() for text in texts]
    assert sorted(kept_out.stored) == sorted(BENS) and "footer" not in "".join(stored)


def test_the_count_keys_are_the_reason_names(
    world: _World, leg: Leg, kept_out: KeptOut, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.slack.scopes = SCOPES + ",reactions:read"
    src = _added(world, links=LINKS)
    world.set_controls(src, optout_reaction="no_entry_sign")
    _export(world)
    reacted = {"name": "no_entry_sign", "users": [BEN], "count": 1}
    world.slack.threads[(DESIGN, _ts(T1_AT))][0]["reactions"] = [reacted]

    async def listed(src: KnowledgeSource) -> tuple[Exclusion, ...]:
        return (Exclusion(T2_URI, "", ""),)

    monkeypatch.setattr(source_exclusions, "held", listed)
    world.suppressor = _suppressor(_person(slack_user_ids=[BEN]))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)

    counts = ArchiveCounts.from_json(leg.row(job).counts)
    assert counts.skipped == {"opted_out": 3, "excluded": 2, "excluded: person": 1}
    assert (counts.documents, counts.messages) == (1, 7)
