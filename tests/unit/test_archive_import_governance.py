"""An archive import writes nothing live sync would not, and every path that removes a
live copy reaches an imported one (docs/architecture/document-sources.md, "Archive
import"), over the real sync turn, an export built from the fake workspace and job rows
held in memory: a private, shared or deleted channel writes nothing, and a channel that
turns private or is deleted after the import has its imported copies removed, at most
`CHANNEL_REMOVALS_PER_TURN` a turn, while a member-access source's private channel is
imported read by its members; an excluded address, a participant rule and the opt-out
reaction keep out what they keep out of a live write, each counted under its reason;
retention keeps out what it would remove, by the last message; a bot's message is
written marked as a bot's, and the answer app's posts are not written."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.knowledge.app import source_exclusions, source_sync_slack
from server.knowledge.domain import access_list
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.slack_archive import ArchiveCounts
from server.knowledge.domain.source_exclusions import Exclusion
from server.knowledge.domain.sources import KnowledgeSource, mirror_uri
from tests.unit import test_slack_private_options as private_options
from tests.unit.slack_fake import TEAM
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    RANDOM,
    _added,
    _stored,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_slack_gate import CAROL, _reacted, _rule, _with_reactions
from tests.unit.test_knowledge_source_sync_slack import (
    BEN,
    DAY,
    _answer,
    _Docs,
    _msg,
    _stored_entry,
    _thread,
)
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_source_sync_slack_archive import OLD, Leg, _excluding
from tests.unit.test_knowledge_source_sync_slack_archive import leg as leg
from tests.unit.test_slack_private_options import MEMBERS, SECRET
from tests.unit.test_slack_private_options import private as private
from tests.unit.test_slack_private_turn import mirror as mirror

PLANS = "C0123ABCG"  # a fourth channel, deleted after the export was made
ALL = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP, RANDOM, PLANS)]


def _day(cid: str, at: Any = OLD) -> str:
    return slack_domain.day_address(TEAM, cid, at.date())


def _thread_at(ts: str, cid: str = DESIGN) -> str:
    return slack_domain.thread_address(TEAM, cid, ts)


def _imported_addresses(docs: _Docs, job: Any) -> list[str]:
    """The addresses whose written metadata carries the job, in write order."""
    return [
        item.meta.address
        for _, item, _ in docs.items
        if dict(item.metadata).get("source_import_job") == job.job_id
    ]


def _run(world: _World, leg: Leg, src: KnowledgeSource, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A job of the fake workspace's export previewed, confirmed and imported in turns; the
    preview's counts must equal the import's."""
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    preview = leg.row(job).counts
    leg.confirm(job)
    _turn(world, src, monkeypatch)
    assert leg.row(job).state == "done"
    assert leg.run_counts(job).to_json() == preview
    return job


def _text(docs: _Docs, uri: str) -> str:
    (text,) = [item.text for _, item, _ in docs.items if item.meta.address == uri]
    return text


# ---- channels ----------------------------------------------------------------------------


def test_private_shared_and_deleted_channels_write_nothing(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.slack.channel(PLANS, "plans")
    src = _added(world, links=ALL)
    for cid in (DESIGN, LEADERSHIP, RANDOM, PLANS):
        world.slack.messages[cid] = [_msg(OLD, f"said in {cid}")]
    job = leg.job(world, src)  # the export holds every channel
    world.slack.channel(LEADERSHIP, "leadership", private=True)
    world.slack.channel(RANDOM, "random", external=True)
    del world.slack.channels[PLANS]
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    _turn(world, src, monkeypatch)

    counts = ArchiveCounts.from_json(leg.row(job).counts)
    assert leg.row(job).state == "done" and _imported_addresses(docs, job) == [_day(DESIGN)]
    reasons = {cid: (c.reason, c.days) for cid, c in counts.by_channel.items()}
    assert reasons == {
        DESIGN: ("", 0),
        LEADERSHIP: ("channel_private", 1),
        RANDOM: ("channel_external", 1),
        PLANS: ("channel_not_found", 1),
    }
    # Their day files are counted, never read.
    assert counts.not_read == {"channel_private": 1, "channel_external": 1, "channel_not_found": 1}


def test_a_private_policy_channel_imports(
    world: _World, docs: _Docs, leg: Leg, mirror: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member-access source's private channel is imported as live sync writes it: under
    the source's suffix, read by the channel's members."""
    private_options._added(world, MEMBERS)
    src = _stored(world)
    world.slack.messages[SECRET] = [_msg(OLD, "kickoff")]
    ts = _thread(world, SECRET, DAY, [DAY + timedelta(minutes=5)])  # live sync's
    job = _run(world, leg, src, monkeypatch)

    day = mirror_uri(_day(SECRET), src.source_id)
    assert _imported_addresses(docs, job) == [day]
    members = access_list.AccessList(emails=("ann@example.com", "cat@example.com"))
    lists = {item.meta.address: kw["permissions"] for _, item, kw in docs.items}
    assert lists == {mirror_uri(_thread_at(ts, SECRET), src.source_id): members, day: members}


def _two_imported(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> tuple[KnowledgeSource, list[str]]:
    """`design`'s channel-day and one thread, imported."""
    src = _added(world, links=ALL[:1])
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff")]
    ts = _thread(world, DESIGN, OLD + timedelta(hours=1), [OLD + timedelta(hours=2)])
    job = _run(world, leg, src, monkeypatch)
    imported = _imported_addresses(docs, job)
    assert sorted(imported) == sorted([_day(DESIGN), _thread_at(ts)])
    return src, imported


def test_a_channel_turned_private_later_loses_imported_documents_in_one_turn(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, imported = _two_imported(world, docs, leg, monkeypatch)
    world.slack.channel(DESIGN, "design", private=True)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("channel_change", imported)]
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert _stored_entry(world)["removal"] == "done" and len(docs.removals) == 1


def test_a_channel_s_removals_past_the_turn_s_bound_go_on_next_turn(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, imported = _two_imported(world, docs, leg, monkeypatch)
    monkeypatch.setattr(source_sync_slack, "CHANNEL_REMOVALS_PER_TURN", 1)
    world.slack.channel(DESIGN, "design", private=True)
    for _ in range(3):
        world.advance(900)
        _turn(world, src, monkeypatch)
    assert docs.removals == [("channel_change", [u]) for u in imported]


def test_a_deleted_channel_retires_its_imported_copies(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, imported = _two_imported(world, docs, leg, monkeypatch)
    del world.slack.channels[DESIGN]
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", imported)]


# ---- exclusions, rules and the opt-out reaction --------------------------------------


def test_an_excluded_address_is_not_written(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=ALL[:1])
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff")]
    ts = _thread(world, DESIGN, OLD + timedelta(hours=1), [OLD + timedelta(hours=2)])

    async def listed(src: KnowledgeSource) -> tuple[Exclusion, ...]:
        return (Exclusion(_thread_at(ts), "", ""),)

    monkeypatch.setattr(source_exclusions, "held", listed)
    job = _run(world, leg, src, monkeypatch)
    assert _imported_addresses(docs, job) == [_day(DESIGN)]
    assert leg.run_counts(job).skipped == {"excluded": 2}


def test_a_participant_rule_keeps_out_a_member_s_threads_and_day_messages(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=ALL[:1])
    world.slack.users[CAROL] = {"id": CAROL, "real_name": "Carol Dunn", "profile": {}}
    world.slack.messages[DESIGN] = [
        _msg(OLD, "kickoff"),
        _msg(OLD + timedelta(minutes=1), "carol's aside", CAROL),
    ]
    joined = _thread(world, DESIGN, OLD + timedelta(hours=1), [OLD + timedelta(hours=2)])
    world.slack.threads[(DESIGN, joined)][1].update(user=CAROL, text="carol replies")
    apart = _thread(world, DESIGN, OLD + timedelta(hours=3), [OLD + timedelta(hours=4)])
    _rule(world, "r_1", "participant", {"slack_user_id": CAROL}, age_s=7200)
    job = _run(world, leg, src, monkeypatch)

    assert sorted(_imported_addresses(docs, job)) == sorted([_day(DESIGN), _thread_at(apart)])
    assert leg.run_counts(job).skipped == {"rule": 3}  # the thread's two, and one day message
    day = _text(docs, _day(DESIGN))
    assert "kickoff" in day and "carol" not in day.lower()


def test_the_opt_out_reaction_keeps_out_a_thread_and_a_message(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_reactions(world)
    src = _added(world, links=ALL[:1])
    world.set_controls(src, optout_reaction="no_entry_sign")
    world.slack.messages[DESIGN] = [
        _msg(OLD, "kickoff"),
        _reacted(_msg(OLD + timedelta(minutes=1), "leave me out", BEN)),
    ]
    out = _thread(world, DESIGN, OLD + timedelta(hours=1), [OLD + timedelta(hours=2)])
    _reacted(world.slack.threads[(DESIGN, out)][0])
    kept = _thread(world, DESIGN, OLD + timedelta(hours=3), [OLD + timedelta(hours=4)])
    job = _run(world, leg, src, monkeypatch)

    assert sorted(_imported_addresses(docs, job)) == sorted([_day(DESIGN), _thread_at(kept)])
    assert leg.run_counts(job).skipped == {"opted_out": 3}  # the thread whole, one message
    day = _text(docs, _day(DESIGN))
    assert "kickoff" in day and "leave me out" not in day


# ---- retention ---------------------------------------------------------------------------


def test_nothing_past_retention_is_written(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention judges a thread by its last message, as live retention reads its item
    time: a thread started past the cut-off with a reply inside it is written without
    its older messages, as a live write of it is."""
    src = _added(world, links=ALL[:1], backfill_days=7)
    world.set_controls(src, retention_days=30)
    now = world.now[0]
    past_day = now - timedelta(days=41)
    world.slack.messages[DESIGN] = [_msg(past_day, "an old day")]
    gone = _thread(world, DESIGN, now - timedelta(days=45), [now - timedelta(days=40)])
    alive = _thread(world, DESIGN, now - timedelta(days=40, hours=2), [now - timedelta(days=10)])
    job = _run(world, leg, src, monkeypatch)

    assert _imported_addresses(docs, job) == [_thread_at(alive)]
    # The day and the thread past it whole, and the older root of the one kept.
    assert leg.run_counts(job).skipped == {"retention": 4}
    text = _text(docs, _thread_at(alive))
    assert "reply 0" in text and "the plan" not in text
    assert _thread_at(gone) not in docs.written()


# ---- bots --------------------------------------------------------------------------------


def test_bot_messages_are_marked_machine_authored(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=ALL[:1])
    bot = {
        **_msg(OLD + timedelta(minutes=1), "deploy finished", ""),
        "subtype": "bot_message",
        "bot_id": "B0000DEP1",
        "username": "deploys",
    }
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff"), bot]
    job = _run(world, leg, src, monkeypatch)

    assert _imported_addresses(docs, job) == [_day(DESIGN)]
    ((_, item, _),) = docs.items
    assert [turn.author_kind for turn in item.turn_map.turns] == ["person", "bot"]
    assert "deploy finished" in item.text


def test_the_answer_app_s_posts_are_not_written(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    _excluding(monkeypatch)
    src = _added(world, links=ALL[:1])
    world.slack.messages[DESIGN] = [
        _msg(OLD, "kickoff"),
        _answer(OLD + timedelta(minutes=1), "Refunds take five days."),
    ]
    ts = _thread(world, DESIGN, OLD + timedelta(hours=1), [OLD + timedelta(hours=2)])
    world.slack.threads[(DESIGN, ts)][0].update(_answer(OLD + timedelta(hours=1), "Returns too."))
    job = _run(world, leg, src, monkeypatch)

    # The thread the app started keeps the reply a person wrote.
    assert sorted(_imported_addresses(docs, job)) == sorted([_day(DESIGN), _thread_at(ts)])
    assert leg.run_counts(job).skipped == {"answer_app_post": 2}
    day, thread = _text(docs, _day(DESIGN)), _text(docs, _thread_at(ts))
    assert "kickoff" in day and "Refunds" not in day
    assert "reply 0" in thread and "Returns" not in thread


@pytest.mark.parametrize(
    ("entries", "written"),
    [
        ([slack_domain.ANSWER_APP_AUTHOR, "B0000APP1"], False),
        ([slack_domain.ANSWER_APP_AUTHOR], True),
    ],
    ids=["bot_id_entry", "default_list"],
)
def test_without_message_metadata_the_app_bot_id_entry_excludes_its_posts(
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    entries: list[str],
    written: bool,
) -> None:
    """An export can hold the app's post without the metadata that marks it: the app's bot
    id in the source's list leaves it out, and the default list alone writes it."""
    _excluding(monkeypatch)
    src = _added(world, links=ALL[:1])
    world.set_controls(src)
    world.controls[src.name]["exclude_authors"] = entries
    post = _answer(OLD + timedelta(minutes=1), "Refunds take five days.")
    del post["metadata"]
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff"), post]
    job = _run(world, leg, src, monkeypatch)

    assert ("Refunds take five days." in _text(docs, _day(DESIGN))) is written
    assert leg.run_counts(job).skipped == ({} if written else {"answer_app_post": 1})
