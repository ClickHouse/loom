"""Speaker erasure on a Slack thread: the suppressor every discussion write applies
(`suppression.Suppressor`, inside `discussion_writes.write_item`) finds a person by Slack
member ID or email through the thread's turn map, replaces their messages with the
placeholder, keeps them under a legal hold, and never retitles a chat. The Slack turn has
no suppressor call of its own."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.knowledge.app import source_sync_slack, suppression
from server.knowledge.domain import slack
from server.knowledge.domain.discussion import DiscussionItem
from server.knowledge.domain.slack import Person
from server.knowledge.domain.speaker_text import PLACEHOLDER

ORG = "acme"
CID = "C0123ABCD"
AT = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
ANA, BEN = "U0123ABCD", "U0123ABCE"
PEOPLE = {ANA: Person(ANA, "Ana Lima", "ana@example.com"), BEN: Person(BEN, "Ben Ode")}


def _person(**identifiers: list[str]) -> sm.HashedPerson:
    request = {"namespaces": ["eng"], "identifiers": identifiers}
    stored = scopes.hash_speaker_scope(
        ORG,
        scopes.parse_speaker_scope(json.dumps(request)),
        preview_sha256="",
        narrowed={},
        decisions_reach="scope",
    )
    return sm.HashedPerson.of_scope(ORG, scopes.parse_speaker_scope(stored))


def _suppressor(person: sm.HashedPerson) -> suppression.Suppressor:
    entry = sm.SuppressionEntry(
        entry_id="sx_1",
        erasure_id="er_1",
        reference="T-1",
        person=person,
        retitle_later=True,
        retitled=frozenset(),
        selected={},
        kept_titles=frozenset(),
        decision_reach=("eng",),
        include_naming_decisions=False,
        state="active",
    )
    return suppression.Suppressor.of(ORG, [entry])


def _msg(at: datetime, text: str, user: str, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": slack.ts_of(at), "user": user, "text": text, **kw}


def _thread() -> DiscussionItem:
    ts = slack.ts_of(AT)
    rendered = slack.render(
        [
            _msg(AT, "Ana Lima thinks we ship on Friday", ANA, thread_ts=ts),
            _msg(AT + timedelta(minutes=5), "Agreed", BEN, thread_ts=ts),
            _msg(AT + timedelta(minutes=9), "Done", ANA, thread_ts=ts),
        ],
        item_type="slack_thread",
        channel_id=CID,
        channel_name="design",
        team_url="https://acme.slack.com/",
        thread_ts=ts,
        people=PEOPLE,
    )
    assert rendered is not None
    address = slack.thread_address("T0123ABCD", CID, ts)
    title = "#design · thread started 14:02 UTC · 3 Dec 2026"
    meta = slack.rendered_meta(
        rendered,
        item_id=f"{CID}/{ts}",
        address=address,
        title=title,
        channel_id=CID,
        channel_name="design",
        thread_ts=ts,
    )
    return DiscussionItem(meta, title, rendered.text, rendered.turn_map, {"source_kind": "slack"})


def test_a_member_id_or_an_email_replaces_the_persons_messages_and_keeps_the_title() -> None:
    item = _thread()
    for person in (_person(slack_user_ids=[ANA]), _person(emails=["ana@example.com"])):
        r = _suppressor(person).apply(item, held=False)
        assert (r.dropped, r.kept_for_holds, r.entries) == (2, 0, ("sx_1",))
        assert r.item.text.count(PLACEHOLDER) == 2
        assert "ship on Friday" not in r.item.text and "Done" not in r.item.text
        assert "Ben Ode (14:07 UTC): Agreed" in r.item.text
        assert [p.store_id for p in r.item.turn_map.participants] == [BEN]
        # A chat keeps its channel's title, even with retitle_later.
        assert r.item.title == item.title


def test_a_held_thread_is_written_whole_and_counts_the_kept_messages() -> None:
    item = _thread()
    r = _suppressor(_person(slack_user_ids=[ANA])).apply(item, held=True)
    assert r.item is item
    assert (r.dropped, r.kept_for_holds) == (0, 2)


def test_another_member_is_not_matched() -> None:
    item = _thread()
    r = _suppressor(_person(slack_user_ids=["U0999ZZZZ"])).apply(item, held=False)
    assert r.item is item and r.entries == ()


def test_the_slack_turn_has_no_suppressor_call_of_its_own() -> None:
    """The suppressor runs inside `write_item`; the turn hashes the rendering before it, so
    a re-check of a suppressed thread finds it unchanged and never writes erased words."""
    text = Path(source_sync_slack.__file__).read_text(encoding="utf-8")
    assert "suppression." not in text and "Suppressor" not in text and ".apply(" not in text
