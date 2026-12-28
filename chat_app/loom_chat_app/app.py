"""One replica: the checks only Loom can answer, then intake, the scheduler and its loops,
until SIGTERM or SIGINT."""

from __future__ import annotations

import asyncio
import secrets
import signal
import uuid
from typing import Final

from loom_chat_app import adapters, audience, config, intake, logs, metrics, store
from loom_chat_app.adapters.base import Adapter
from loom_chat_app.callback import CallbackServer
from loom_chat_app.config import ChatAppConfig, ConfigError
from loom_chat_app.feedback import Feedback
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient, LoomFailure
from loom_chat_app.readiness import Readiness, stop_within
from loom_chat_app.scheduler import Scheduler
from loom_chat_app.store.base import Store

_UNMAPPED_DETAILS: Final = {
    "audit_reads_required": (
        "Loom records each read with its person, and an unmapped person has none"
    ),
    "not_trusted_caller": (
        "Loom did not report which namespaces are open: it does not list the app's "
        "subject as a trusted caller, or it is too old to report them"
    ),
    "restricted_namespace": (
        "a namespace answers read is open neither to everyone nor to the public"
    ),
}


async def live_checks(cfg: ChatAppConfig, loom: LoomClient) -> None:
    """Refuse a config Loom says the app cannot serve safely, with `ConfigError`
    (`config.unmapped_service_problem`). A check Loom does not answer refuses as well."""
    if cfg.identity.unmapped != "service":
        return
    request_id = "chat-check-" + secrets.token_hex(8)
    try:
        caps = await loom.call("ops.capabilities", {}, request_id=request_id)
        who = await loom.whoami(on_behalf_of=None, request_id=request_id, ceiling_access=True)
    except LoomFailure as e:
        detail = f"Loom did not answer the check ({e.code})"
        raise ConfigError(
            "unmapped_service_refused", "identity.unmapped", detail, reason="unchecked"
        ) from None
    if (problem := config.unmapped_service_problem(cfg, caps, who)) is not None:
        reason, key = problem
        raise ConfigError("unmapped_service_refused", key, _UNMAPPED_DETAILS[reason], reason=reason)


async def main(cfg: ChatAppConfig) -> None:
    """Serve until a stop signal, then drain. In order:

    1. the status file is removed: one a previous process left, as after a container
       restart, must not pass the probes before this process's first pass;
    2. the checks only Loom can answer (`live_checks`), raising `ConfigError` before
       anything opens, and the adapter, which must name itself as the config does;
    3. the store opens;
    4. on the embedded store the replica waits until it holds the file's owner lock,
       reporting `embedded_store_taken` at each readiness interval;
    5. a readiness pass, then one every `readiness.check_interval_s`;
    6. with `delegation.enabled`, the consent callback on its own port; then the
       platform's event connection and the scheduler.

    The drain stops the callback, takes no new event or turn, gives the turns in flight,
    and the callback's requests, `shutdown_grace_s` to end, and returns the rest to the
    store. An error that ends intake, the end of the
    adapter's events included (`intake.IntakeEnded`), drains the same way and is then
    raised, so a crash is not taken for a stop."""
    cfg.readiness.status_file.unlink(missing_ok=True)
    provider = metrics.install(cfg.telemetry)
    loom = LoomClient(cfg)
    turns = store.for_config(cfg)
    try:
        await live_checks(cfg, loom)
        adapter = adapters.load(cfg.platform.adapter)(cfg)
        if adapter.name != cfg.platform.adapter:
            # Turn rows carry the adapter's name, and `chat-app forget` deletes by the
            # configured one: the two must agree.
            raise ConfigError(
                "unknown_adapter", "platform.adapter", "the adapter names itself otherwise"
            )
        await turns.open()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        # One directory of the workspace's people for the readiness passes and the turns.
        directory = audience.Directory(adapter, cfg.audience)
        try:
            readiness = Readiness(cfg, loom, turns, adapter, directory=directory)
            while not await turns.take_owner():
                await readiness.check_once()
                if await stop_within(stop, cfg.readiness.check_interval_s):
                    return
            await readiness.check_once()
            await _serve(cfg, turns, adapter, loom, readiness, directory, stop)
        finally:
            await directory.close()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)
    finally:
        await loom.close()
        await turns.close()
        if provider is not None:
            provider.shutdown()


async def _serve(
    cfg: ChatAppConfig,
    turns: Store,
    adapter: Adapter,
    loom: LoomClient,
    readiness: Readiness,
    directory: audience.Directory,
    stop: asyncio.Event,
) -> None:
    holder = uuid.uuid4().hex  # this process's leases
    runner = Runner(
        cfg, turns, adapter, loom, readiness.current, holder=holder, directory=directory
    )
    scheduler = Scheduler(turns, runner, cfg, holder=holder)
    automations = frozenset(cfg.identity.automations)
    callback = CallbackServer(cfg, turns, loom.bot_agent) if cfg.delegation.enabled else None
    callback_served = asyncio.create_task(callback.run()) if callback is not None else None
    checking = asyncio.create_task(readiness.run(stop))
    events = asyncio.create_task(
        intake.run(
            adapter,
            turns,
            scheduler.wake,
            automations=automations,
            edit_window_s=cfg.ui.edit_window_s,
            on_stop=runner.progress.on_stop,
            on_home=runner.home.on_event,
            on_action=Feedback(runner).on_event,
        )
    )
    scheduling = asyncio.create_task(scheduler.run())
    stopped = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({stopped, events}, return_when=asyncio.FIRST_COMPLETED)
        if events.done() and not events.cancelled() and (error := events.exception()):
            logs.error("intake_ended", error=type(error).__name__)
            raise error
    finally:
        for task in (stopped, events, checking):
            task.cancel()
        await asyncio.gather(stopped, events, checking, return_exceptions=True)
        if callback is not None:
            callback.stop()
        await scheduler.drain()
        await scheduling
        if callback_served is not None:
            await callback_served
