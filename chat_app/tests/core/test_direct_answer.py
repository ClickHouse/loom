"""A direct message gets one answer in its thread, asked acting for the person who sent
it; a person the platform cannot vouch for is told so, and Loom is never asked."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fake_loom import FakeLoom
from loom_chat_app.adapters.base import Target
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.turns import QUESTION, both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


async def test_a_direct_message_gets_one_answer_post_in_its_thread(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.people["member-1"] = member("member-1", email=" Ada.Lovelace@Example.COM ")
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.run_id) == ("posted", "ok", "run-1")
    [post] = platform.posts
    # A question at the top of the conversation starts the thread its answer goes in.
    assert post.target == Target("dm-1", "m1")
    assert (post.payload.entry, post.payload.place) == ("answer", "thread")
    assert post.metadata == {
        "type": "loom_answer",
        "run_id": "run-1",
        "turn_id": tid,
        "part": "answer",
        "seq": "1/1",
    }
    assert post.payload.vars["answer"] == "Deploys freeze from Friday noon [1]."
    assert fake_loom.requests == [tid] and fake_loom.questions == [QUESTION]
    assert fake_loom.headers == [
        {
            "X-Request-Id": done.request_id,
            "X-Loom-On-Behalf-Of": "ada.lovelace@example.com",
            "X-Loom-Unmapped-Person": "",
        }
    ]
    # Loom confirmed once that it acts for the person, in the admission pass; the
    # answering pass read the confirmation from the cache.
    assert [a["X-Loom-On-Behalf-Of"] for a in fake_loom.who_asked] == ["ada.lovelace@example.com"]


@pytest.mark.parametrize(
    "changes",
    [
        {"email_verified": False},
        {"email": ""},
        {"email": "  "},
        {"email": "ädä@example.com"},
        # Each folds to another person's ASCII address.
        {"email": "\u017fam@example.com"},
        {"email": "stra\u00dfe@example.com"},
        {"email": "\u212aate@example.com"},
        {"email": "ada\n@example.com"},
    ],
)
async def test_a_person_without_a_verified_email_is_told_privately_and_loom_is_not_asked(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    changes: dict[str, Any],
) -> None:
    platform.people["member-1"] = member("member-1", **changes)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    refused = await turn(store, tid)
    assert (refused.state, refused.outcome, refused.reason) == (
        "failed",
        "refused",
        "no_email",
    )
    [note] = platform.posts
    assert (note.payload.entry, note.payload.place, note.metadata["part"]) == (
        "unmapped",
        "private",
        "note",
    )
    assert note.text == "I can't tell who you are, so I can't answer."
    assert fake_loom.requests == [] and fake_loom.who_asked == []


async def test_the_refusal_says_where_to_get_help_when_the_config_names_a_place(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.people["member-1"] = member("member-1", email_verified=False)
    await put(store, platform)
    await both_passes(store, make_runner(ui={"help_pointer": "#help"}))
    [note] = platform.posts
    assert note.text == "I can't tell who you are, so I can't answer. For help: #help."
    assert fake_loom.requests == []
