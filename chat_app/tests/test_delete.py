"""An answer's Delete: the asker or a workspace admin removes every message of the answer
and its charts, files included, for everyone; anyone else is told no privately. Once the
turn's row aged out, only an admin may, and only the clicked message goes."""

from __future__ import annotations

import asyncio
import json
import threading
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from adapters.second import SecondPlatform
from conftest import eventually
from core.turns import both_passes, put, turn
from fake_loom import FakeLoom
from loom_chat_app import charts, inventory, metrics
from loom_chat_app.adapters.base import PlatformError, PlatformEvent, Posted, Target
from loom_chat_app.adapters.slack import blocks
from loom_chat_app.adapters.testing import MemoryPlatform, MemoryPost
from loom_chat_app.feedback import Feedback
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Store, posted_item
from test_charts import EVENT

CONFIRM = ir.Confirm(
    "Delete this answer?",
    "This deletes the answer and its charts for everyone in this conversation.",
    "Delete",
    "Cancel",
)


@pytest.fixture
def deletions(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    seen: Counter[str] = Counter()

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen[attributes["result"]] += amount

    monkeypatch.setattr(metrics, "DELETIONS", Recorder())
    return seen


async def charted(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, runner: Runner
) -> tuple[str, MemoryPost]:
    """An answer with one chart in the direct conversation: its turn and its answer post.
    What the turn itself deleted, its progress message, is forgotten."""
    fake_loom.charts = [EVENT["chart"]]
    tid = await put(store, platform)
    await both_passes(store, runner)
    [answer] = [p for p in platform.posts if p.payload.entry == "answer"]
    platform.deleted.clear()
    return tid, answer


def delete(post: MemoryPost, by: str, value: str = "") -> PlatformEvent:
    buttons = {action: v for action, _, v in post.payload.body["buttons"]}
    return PlatformEvent(
        "action",
        "testing",
        "workspace-1",
        post.posted.conversation,
        post.posted.key,
        post.target.thread_key,
        by,
        datetime.now(UTC),
        False,
        "",
        "tag-delete",
        action="delete",
        value=value or buttons["delete"],
    )


def plain(text: str) -> dict[str, object]:
    return {"type": "plain_text", "text": text, "emoji": False}


def test_the_delete_button_asks_first_on_every_platform() -> None:
    vars = {"up": "", "down": "", "delete": '{"t":"t1","r":"run-1"}'}
    doc = inventory.document("answer_actions", vars)
    assert MemoryPlatform().render(doc).body["confirms"] == {
        "delete": {
            "title": CONFIRM.title,
            "text": CONFIRM.text,
            "ok": CONFIRM.ok,
            "cancel": CONFIRM.cancel,
        }
    }
    assert SecondPlatform().render(doc).body["confirm"]["delete"]["ok"] == "Delete"
    [button] = blocks.render(doc).body["blocks"][0]["elements"]
    assert button["style"] == "danger"
    assert button["confirm"] == {
        "title": plain(CONFIRM.title),
        "text": plain(CONFIRM.text),
        "confirm": plain("Delete"),
        "deny": plain("Cancel"),
        "style": "danger",
    }


async def test_the_asker_deletes_the_answer_and_its_chart_files_included(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
) -> None:
    runner = make_runner()
    tid, answer = await charted(store, platform, fake_loom, runner)
    assert [p.payload.entry for p in platform.posts] == ["answer", "chart_image"]
    assert len(platform.files) == 1
    await Feedback(runner).handle(delete(answer, "member-1"))
    assert platform.posts == [] and platform.files == []
    assert sorted(p.kind for p in platform.deleted) == ["file", "message", "message"]
    assert (await turn(store, tid)).marks["posted"] == []
    assert deletions == {"deleted": 1}
    # Clicked again from a client that still shows it: nothing is left, nothing fails.
    await Feedback(runner).handle(delete(answer, "member-1"))
    assert deletions == {"deleted": 2}


async def test_anyone_else_is_refused_and_nothing_is_deleted(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
) -> None:
    runner = make_runner()
    _, answer = await charted(store, platform, fake_loom, runner)
    await Feedback(runner).handle(delete(answer, "member-2"))
    refused = [(p.payload.entry, p.text, p.private_to) for p in platform.posts if p.private_to]
    said = "Only the asker or a workspace admin can delete this answer."
    assert refused == [("delete_refused", said, "member-2")]
    assert platform.deleted == [] and len(platform.files) == 1
    assert deletions == {"refused": 1}


async def test_a_workspace_admin_deletes_the_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
) -> None:
    runner = make_runner()
    _, answer = await charted(store, platform, fake_loom, runner)
    platform.admins.add("admin-1")
    await Feedback(runner).handle(delete(answer, "admin-1"))
    assert platform.posts == [] and platform.files == []
    assert platform.calls.count("is_workspace_admin") == 1
    assert deletions == {"deleted": 1}


async def test_an_admin_check_that_fails_says_so_and_deletes_nothing(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
) -> None:
    runner = make_runner()
    _, answer = await charted(store, platform, fake_loom, runner)
    platform.admin_error = PlatformError("ratelimited", retryable=True)
    await Feedback(runner).handle(delete(answer, "member-2"))
    said = "I couldn't delete this answer; try again in a minute."
    assert [(p.payload.entry, p.text) for p in platform.posts if p.private_to] == [
        ("delete_failed", said)
    ]
    assert platform.deleted == [] and deletions == {"failed": 1}


@pytest.mark.parametrize("refused", ["file", "chart_image", "answer"])
async def test_a_delete_the_platform_refuses_keeps_the_buttons_for_the_next_click(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
    refused: str,
) -> None:
    runner = make_runner()
    tid, answer = await charted(store, platform, fake_loom, runner)
    [chart] = [p for p in platform.posts if p.payload.entry == "chart_image"]
    kept = {"file": platform.files[0].posted, "chart_image": chart.posted}.get(
        refused, answer.posted
    )
    real, refusals = platform.delete, [PlatformError("ratelimited", retryable=True)]

    async def refusing_once(posted: Posted) -> None:
        if posted == kept and refusals:
            raise refusals.pop()
        await real(posted)

    monkeypatch.setattr(platform, "delete", refusing_once)
    await Feedback(runner).handle(delete(answer, "member-1"))
    assert deletions == {"failed": 1}
    # The post the platform kept stays recorded, and the answer stays with its buttons.
    held = {item["key"] for item in (await turn(store, tid)).marks["posted"]}
    assert held == {answer.posted.key, kept.key}
    assert answer in platform.posts
    await Feedback(runner).handle(delete(answer, "member-1"))
    assert [p.payload.entry for p in platform.posts] == ["delete_failed"]
    assert platform.files == [] and (await turn(store, tid)).marks["posted"] == []
    assert deletions == {"failed": 1, "deleted": 1}


async def test_past_the_turn_s_retention_an_admin_deletes_only_the_clicked_message(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
) -> None:
    runner = make_runner()
    _, answer = await charted(store, platform, fake_loom, runner)
    gone = json.dumps({"t": "turn-aged-out", "r": "run-1"})
    await Feedback(runner).handle(delete(answer, "member-1", gone))
    assert platform.deleted == [] and deletions == {"refused": 1}
    platform.admins.add("admin-1")
    await Feedback(runner).handle(delete(answer, "admin-1", gone))
    assert [p.payload.entry for p in platform.posts if not p.private_to] == ["chart_image"]
    assert len(platform.files) == 1
    assert platform.deleted[-1].key == answer.posted.key
    assert platform.posts[0].target == Target("dm-1", "m1")


def answer_post(platform: MemoryPlatform) -> MemoryPost:
    [answer] = [p for p in platform.posts if p.payload.entry == "answer"]
    return answer


async def test_a_delete_while_a_chart_is_drawn_posts_no_chart(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make_runner()
    drawing, drawn = threading.Event(), threading.Event()

    def held(chart: object) -> bytes:
        drawing.set()
        drawn.wait(5)
        return b"png"

    monkeypatch.setattr(charts, "render_png", held)
    fake_loom.charts = [EVENT["chart"]]
    tid = await put(store, platform)
    answering = asyncio.create_task(both_passes(store, runner))
    await eventually(drawing.is_set)
    await Feedback(runner).handle(delete(answer_post(platform), "member-1"))
    drawn.set()
    await answering
    assert platform.posts == [] and platform.files == [] and "upload" not in platform.calls
    assert (await turn(store, tid)).marks["posted"] == []
    assert deletions == {"deleted": 1}


async def test_a_chart_posted_while_its_answer_is_deleted_is_deleted_too(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make_runner()
    upload = platform.upload

    async def deleted_meanwhile(png: bytes, *, title: str, alt: str) -> Posted:
        await Feedback(runner).handle(delete(answer_post(platform), "member-1"))
        return await upload(png, title=title, alt=alt)

    # The Delete runs while the chart uploads: it reads the record before the chart is in.
    monkeypatch.setattr(platform, "upload", deleted_meanwhile)
    fake_loom.charts = [EVENT["chart"]]
    tid = await put(store, platform)
    await both_passes(store, runner)
    # The chart uploaded and posted, then went with its answer.
    assert platform.calls.count("upload") == 1
    assert platform.posts == [] and platform.files == []
    assert (await turn(store, tid)).marks["posted"] == []
    assert deletions == {"deleted": 1}


async def test_a_chart_recorded_while_delete_runs_is_found_by_its_second_read(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    deletions: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make_runner()
    tid, answer = await charted(store, platform, fake_loom, runner)
    real = platform.delete
    late: list[Posted] = []

    async def chart_meanwhile(posted: Posted) -> None:
        # A second chart is recorded after the Delete read the record.
        if not late:
            late.append(await platform.upload(b"png", title="Late", alt="Late chart"))
            await store.add_posted(tid, posted_item("", late[0].key, "file", "chart"))
        await real(posted)

    monkeypatch.setattr(platform, "delete", chart_meanwhile)
    await Feedback(runner).handle(delete(answer, "member-1"))
    assert platform.posts == [] and platform.files == []
    assert (await turn(store, tid)).marks["posted"] == []
    assert deletions == {"deleted": 1}
