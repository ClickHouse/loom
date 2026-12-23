"""One replica: the checks only Loom can answer, then intake, the scheduler and its loops,
until SIGTERM or SIGINT."""

from __future__ import annotations

import asyncio
import secrets
import signal
import uuid
from collections.abc import Mapping

from loom_chat_app import adapters, intake, logs, store
from loom_chat_app.config import ChatAppConfig, ConfigError
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomClient, LoomFailure
from loom_chat_app.scheduler import Scheduler


async def live_checks(cfg: ChatAppConfig, loom: LoomClient) -> None:
    """Refuse a config Loom says the app cannot serve safely, with `ConfigError`.

    Under `identity.unmapped: service` the app answers a person Loom cannot name as the
    app itself. That is refused while Loom must record each read with its person
    (`audit_reads_required` other than `off`, or absent), and while a namespace answers
    read is open neither to everyone nor to the public, or is missing from `/v1/whoami`'s
    `ceiling_access`: its reads would reach a person no grant admits. A check Loom does
    not answer refuses as well, and so does a whoami without `ceiling_access`, which
    Loom sends only to a trusted caller."""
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
    if caps.get("audit_reads_required") != "off":
        raise ConfigError(
            "unmapped_service_refused",
            "identity.unmapped",
            "Loom records each read with its person, and an unmapped person has none",
            reason="audit_reads_required",
        )
    reported = who.get("ceiling_access")
    if not isinstance(reported, list):
        raise ConfigError(
            "unmapped_service_refused",
            "identity.unmapped",
            "Loom did not report which namespaces are open: it does not list the app's "
            "subject as a trusted caller, or it is too old to report them",
            reason="not_trusted_caller",
        )
    open_ = {
        entry.get("namespace")
        for entry in reported
        if isinstance(entry, Mapping) and entry.get("open") is True
    }
    # The refusal names the key that holds a namespace not open, never the namespace.
    if cfg.loom.namespace not in open_:
        key = "loom.namespace"
    elif not open_.issuperset(cfg.loom.namespaces):
        key = "loom.namespaces"
    else:
        return
    raise ConfigError(
        "unmapped_service_refused",
        key,
        "a namespace answers read is open neither to everyone nor to the public",
        reason="restricted_namespace",
    )


async def main(cfg: ChatAppConfig) -> None:
    """Refuse a config Loom says the app cannot serve (`live_checks`, raising
    `ConfigError`) before any event connection opens, then open the store; either
    failure closes the Loom client. Then serve until a stop signal, and drain: no new
    event or turn is taken, the turns in flight get `shutdown_grace_s` to end, and the
    rest go back to the store. An error that ends intake, the end of the adapter's events
    included (`intake.IntakeEnded`), drains the same way and is then raised, so a crash
    is not taken for a stop."""
    loom = LoomClient(cfg.loom)
    try:
        await live_checks(cfg, loom)
        adapter = adapters.load(cfg.platform.adapter)(cfg)
        if adapter.name != cfg.platform.adapter:
            # Turn rows carry the adapter's name, and `chat-app forget` deletes by the
            # configured one: the two must agree.
            raise ConfigError(
                "unknown_adapter", "platform.adapter", "the adapter names itself otherwise"
            )
        turns = store.for_config(cfg)
        await turns.open()
    except BaseException:
        await loom.close()
        raise
    holder = uuid.uuid4().hex  # this process's leases
    runner = Runner(cfg, turns, adapter, loom, holder=holder)
    scheduler = Scheduler(turns, runner, cfg, holder=holder)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    automations = frozenset(cfg.identity.automations)
    events = asyncio.create_task(
        intake.run(adapter, turns, scheduler.wake, automations=automations)
    )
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
