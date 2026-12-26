"""The status command says whether answers run normally, slowly or not at all, and names
only the namespaces of the answer set the asker's catalogue lists."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from conftest import READY, Backend, Clock
from fake_loom import FakeLoom
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.readiness import Failure, State
from loom_chat_app.store.base import Store

from core.catalogs import answer, card, replies
from core.turns import both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

ASKER = "member-1@example.com"
GENERIC = "I answer from the sources set up for this workspace."
WORDS = {"slow": "Answers are slow right now.", "normal": "Answering normally."}


async def status(store: Store, platform: MemoryPlatform, runner: Runner, key: str = "m1") -> str:
    await put(store, platform, key, text="status")
    await both_passes(store, runner)
    return replies(platform)[-1]


def waiting(wait_s: float) -> State:
    return State(0.0, (), (), ("handbook",), slot_wait_s=wait_s)


async def test_a_queue_within_half_its_wait_answers_normally(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs[ASKER] = answer(card("Team wiki"))
    runner = make_runner(readiness=lambda: waiting(60), limits={"queue_wait_s": 120})
    assert await status(store, platform, runner) == (
        "Answering normally.\nI answer from: handbook."
    )
    assert fake_loom.ops == ["knowledge.catalog"]


async def test_a_queue_past_half_its_wait_is_slow(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(readiness=lambda: waiting(61), limits={"queue_wait_s": 120})
    reply = await status(store, platform, runner)
    assert reply.startswith("Answers are slow right now.\n")


async def test_a_follow_up_waiting_behind_its_asker_s_answer_is_no_wait_for_a_slot(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
) -> None:
    for key in ("q1", "q2"):  # two direct messages in a row
        await put(store, platform, key, requester="member-2", conversation="dm-2")
        admitting = await store.pick_stored("replica-b", 30)
        assert admitting is not None
        assert await store.mark_admitted(admitting.turn_id, "replica-b")
    assert await store.pick("replica-b", 30) is not None  # the first one's answer runs
    backend.clock.advance(20)  # the second waits behind it, past half of 30 s
    state = waiting(await store.slot_wait())
    runner = make_runner(readiness=lambda: state, limits={"queue_wait_s": 30})
    assert (await status(store, platform, runner)).split("\n")[0] == WORDS["normal"]


@pytest.mark.parametrize(("ago_s", "said"), [(200, "slow"), (300, "slow"), (301, "normal")])
async def test_loom_having_no_room_lately_is_slow(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    loom_seconds: Clock,
    ago_s: float,
    said: str,
) -> None:
    runner = make_runner()
    fake_loom.catalog_error = (503, {"code": "OVERLOADED", "message": "no room"})
    assert (await status(store, platform, runner, "m1")).startswith(WORDS["slow"])
    fake_loom.catalog_error = None
    loom_seconds.now += ago_s
    assert (await status(store, platform, runner, "m2")).split("\n")[0] == WORDS[said]


async def test_a_replica_that_is_not_ready_answers_with_the_unavailable_note(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    down = State(0.0, (Failure("loom_unreachable", ""),), (), ("handbook",))
    tid = await put(store, platform, text="status")
    await both_passes(store, make_runner(readiness=lambda: down))
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "error", "loom_unreachable")
    assert [p.payload.entry for p in platform.posts] == ["unavailable"]
    assert fake_loom.ops == []


async def test_the_answer_set_line_names_only_the_namespaces_the_catalogue_lists(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs[ASKER] = answer(
        card("Policies", namespace="policies"), card("Team wiki"), card("Other", namespace="x")
    )
    runner = make_runner(loom={"namespaces": ["finance", "policies"]}, readiness=lambda: READY)
    assert (await status(store, platform, runner)).split("\n")[1] == (
        "I answer from: handbook, policies."
    )


@pytest.mark.parametrize("failed", [True, False])
async def test_an_unread_or_empty_catalogue_gives_the_generic_line(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    failed: bool,
) -> None:
    if failed:
        fake_loom.catalog_error = (404, {"code": "UNKNOWN_OP", "message": "no"})
    assert await status(store, platform, make_runner()) == f"Answering normally.\n{GENERIC}"
