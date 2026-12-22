"""One replica: intake, the scheduler and its loops, until SIGTERM or SIGINT."""

from __future__ import annotations

import asyncio
import signal
import uuid

from loom_chat_app import adapters, intake, logs, store
from loom_chat_app.admission import Admission
from loom_chat_app.config import ChatAppConfig, ConfigError
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.scheduler import Scheduler


async def main(cfg: ChatAppConfig) -> None:
    """Serve until a stop signal, then drain: no new event or turn is taken, the turns in
    flight get `shutdown_grace_s` to end, and the rest go back to the store. An error that
    ends intake, the end of the adapter's events included (`intake.IntakeEnded`), drains
    the same way and is then raised, so a crash is not taken for a stop."""
    holder = uuid.uuid4().hex  # this process's leases
    adapter = adapters.load(cfg.platform.adapter)(cfg)
    if adapter.name != cfg.platform.adapter:
        # Turn rows carry the adapter's name, and `chat-app forget` deletes by the
        # configured one: the two must agree.
        raise ConfigError(
            "unknown_adapter", "platform.adapter", "the adapter names itself otherwise"
        )
    turns = store.for_config(cfg)
    await turns.open()
    loom = LoomClient(cfg.loom)
    runner = Runner(cfg, turns, adapter, loom, Admission(), holder=holder)
    scheduler = Scheduler(turns, runner, cfg, holder=holder)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    events = asyncio.create_task(intake.run(adapter, turns, scheduler.wake))
    scheduling = asyncio.create_task(scheduler.run())
    stopped = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({stopped, events}, return_when=asyncio.FIRST_COMPLETED)
        if events.done() and not events.cancelled() and (error := events.exception()):
            logs.error("intake_ended", error=type(error).__name__)
            raise error
    finally:
        for task in (stopped, events):
            task.cancel()
        await asyncio.gather(stopped, events, return_exceptions=True)
        await scheduler.drain()
        await scheduling
        await loom.close()
        await turns.close()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)
