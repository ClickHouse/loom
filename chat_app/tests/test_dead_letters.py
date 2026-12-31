"""A turn that fails its maximum attempts becomes dead and the dead-turns gauge reads it
within one gauge interval; `chat-app replay` answers it and the gauge returns to 0."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from conftest import Backend, eventually
from core.turns import QUESTION, put, turn
from fake_loom import FakeLoom
from loom_chat_app import cli, metrics, scheduler
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.lifecycle import Runner
from loom_chat_app.scheduler import Scheduler
from loom_chat_app.store.base import Store

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


async def test_a_dead_turn_is_counted_until_it_is_replayed(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    make_config: Callable[..., ChatAppConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dead: list[int] = []

    class DeadTurns:
        def set(self, value: int, attributes: dict[str, str] | None = None) -> None:
            dead.append(value)

    monkeypatch.setattr(metrics, "DEAD_TURNS", DeadTurns())
    monkeypatch.setattr(scheduler, "_GAUGES_EVERY_S", 0.05)
    fake_loom.errors[QUESTION] = (503, {"code": "BACKEND_UNAVAILABLE", "retryable": True})
    runner = make_runner(max_attempts=1)
    loops = Scheduler(store, runner, make_config(max_attempts=1), holder=runner.holder)
    running = asyncio.create_task(loops.run())
    try:
        tid = await put(store, platform)
        loops.wake()

        async def is_dead() -> bool:
            return (await turn(store, tid)).state == "dead"

        await eventually(is_dead)
        await eventually(lambda: dead[-1:] == [1], 1)
        fake_loom.errors.clear()
        config = tmp_path / "replay.yaml"
        config.write_text(
            yaml.safe_dump(
                {
                    "loom": {
                        "url": fake_loom.url,
                        "org": "acme",
                        "namespace": "handbook",
                        "token_file": str(tmp_path / "token"),
                    },
                    "platform": {"adapter": "testing"},
                    "store": {"embedded_file": str(backend.path)},
                    "identity": {"email_domains": ["example.com"]},
                }
            )
        )
        replayed = await asyncio.to_thread(cli.main, ["--config", str(config), "replay", tid])
        assert replayed == 0
        loops.wake()

        async def answered() -> bool:
            return (await turn(store, tid)).state == "posted"

        await eventually(answered)
        await eventually(lambda: dead[-1:] == [0], 1)
    finally:
        await loops.drain()
        await running
