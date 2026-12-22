"""The release leg's verdict on a tracker source's deferred privacy removals
(`server.knowledge.app.tracker_release`): every `channel_change` record is removed once
its hold is released, whatever the source reads by then."""

from __future__ import annotations

import asyncio

from server.knowledge.app import hold_release, tracker_release
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import KnowledgeSource


def _removal(rid: str) -> Removal:
    return Removal(
        removal_id=rid,
        kind="privacy",
        cause="channel_change",
        state="deferred",
        source_name="tracker",
        item_type="linear_issue",
        item_time=None,
        hold_ids=(1,),
        pass_id="p",
        source_uri=f"https://linear.app/acme/issue/ENG-{rid}",
    )


def test_every_record_is_removed_with_or_without_the_source() -> None:
    src = KnowledgeSource("acme", "eng", "tracker", "linear", "id-1", items=[{"type": "workspace"}])
    removals = [_removal("1"), _removal("2")]
    for source in (src, None):
        verdicts = asyncio.run(tracker_release.channel_change(source, removals))
        assert verdicts == {"1": "remove", "2": "remove"}


def test_the_leg_finds_the_evaluator_for_a_tracker_source() -> None:
    src = KnowledgeSource("acme", "eng", "tracker", "linear", "id-1")
    assert hold_release.evaluator_for(src, "channel_change") is tracker_release.channel_change
