"""Run the document worker as a service: claim the sources assigned to a service
account, up to `turn_concurrency` turns at once, until the process is told to stop.

The process listens to nothing and keeps no state: its settings, its profiles and its
token are files an operator mounts, and a turn that stops anywhere is resumed by the
next claim from the checkpoint the server holds. A person reads a source's status in
Loom; the process logs one line a turn. `loom-source-sync qualify` proves a profile's
capability words and exits (`conformance.cli`), `loom-source-sync spec-check` checks
a read mapping, a service profile or both offline (`spec_check`), and
`loom-source-sync table-check` checks that a table profile's table and user meet the
table contract (`table_check`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import httpx
from pydantic import Field

from . import spec_check, table_check
from ._startup import StartupError, Strict, read_file, read_token, tls_roots
from ._syntax import ProfileRefused, canonical, https_origin, loads_once, visible_ascii
from .conformance import cli as conformance_cli
from .field_profile import FieldsSpec
from .loom_client import DOCUMENT_TURNS, HttpLoom, LoomOps
from .service_backend import Profile, ServiceBackend, load_profiles, reader_classes
from .sync import Resting, SyncLimits, run_turn
from .sync_binding import SyncBackend

# The variable that names the settings file.
CONFIG_VARIABLE = "LOOM_SOURCE_SYNC_CONFIG"
_CONFIG_BYTES = 64 * 1024
# A wait is this fraction longer at most, so workers started together spread out.
JITTER = 0.1
_SERVE_HELP = (
    f"Claim the sources assigned to a service account and sync them, up to turn_concurrency "
    f"turns at once, until told to stop. The settings file is the one {CONFIG_VARIABLE} names."
)
_CHECK_HELP = (
    "print each approved profile's digest and file name, with how many paths its field "
    "profile keeps and redacts, then exit"
)


class _Settings(Strict):
    """The settings file. Every path is absolute."""

    # Where Loom is served: `https://host[:port]`.
    loom_origin: str
    # The PEM roots that verify Loom, for a deployment with its own CA.
    loom_ca_file: str | None = None
    # The service account's token: a file of mode 0400 or 0440, read before each call.
    loom_token_file: str
    org: str
    # The directory of the approved profiles, one a `*.json` file.
    profiles_dir: str
    # The longest wait between two claims, in seconds.
    poll_seconds: Annotated[int, Field(ge=15, le=3600)] = 60
    # The uploads one turn sends at most.
    documents_per_turn: Annotated[int, Field(ge=1, le=10_000)] = 500
    # The uploads one batch carries at most, to a server that takes batches.
    batch_entries: Annotated[int, Field(ge=1, le=500)] = 500
    # The turns this process runs at once, each claiming its own source.
    turn_concurrency: Annotated[int, Field(ge=1, le=16)] = 1
    # How long one upstream call of a mapped reader waits at most, in seconds: the
    # connection, the answer's headers and every piece of its body.
    call_timeout_seconds: Annotated[int, Field(ge=1, le=120)] = 30


class _Stopped(Exception):
    """The process was told to stop: no further op is sent."""


class _UntilStopped:
    """`LoomOps` that sends nothing once `stop` is set. A request that was sent is
    awaited to its answer, so a stop never cuts a write in two; the client's wait for a
    rate limit ends with the stop (`_sit_out`)."""

    def __init__(self, loom: LoomOps, stop: asyncio.Event) -> None:
        self._loom, self._stop = loom, stop

    @property
    def org(self) -> str:
        return self._loom.org

    def _go(self) -> LoomOps:
        if self._stop.is_set():
            raise _Stopped
        return self._loom

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]:
        return await self._go().claim(readers, digests, kinds)

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._go().stored(arguments)

    async def put(
        self, arguments: dict[str, Any], *, timeout_s: float | None = None
    ) -> dict[str, Any]:
        return await self._go().put(arguments, timeout_s=timeout_s)

    async def put_identities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._go().put_identities(arguments)

    async def put_batch(self, arguments: dict[str, Any], *, key: str) -> dict[str, Any]:
        return await self._go().put_batch(arguments, key=key)

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._go().commit(arguments)

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._go().renew(arguments)

    async def upload(
        self,
        *,
        namespace: str,
        source: str,
        claim: str,
        filename: str,
        content_type: str,
        sha256: str,
        size: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        # An upload the process is ended inside ends short: the server stores none of it.
        return await self._go().upload(
            namespace=namespace,
            source=source,
            claim=claim,
            filename=filename,
            content_type=content_type,
            sha256=sha256,
            size=size,
            chunks=chunks,
        )


def parse_settings(raw: bytes) -> _Settings:
    """The settings `raw` holds. An unknown or repeated key, a Loom origin that is not
    https and a path that is not absolute are refused."""
    try:
        document = loads_once(raw.decode("utf-8"))
        settings = _Settings.model_validate_json(json.dumps(document, allow_nan=False))
        paths = (settings.loom_token_file, settings.profiles_dir, settings.loom_ca_file or "/")
        if (
            not https_origin(settings.loom_origin)
            or not visible_ascii(settings.org, 255)
            or not all(Path(path).is_absolute() for path in paths)
        ):
            raise ValueError("invalid Loom origin, org or path")
        return settings
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise StartupError("invalid sync settings") from None


def _backend(settings: _Settings, stop: asyncio.Event) -> tuple[dict[str, Profile], ServiceBackend]:
    """The profiles of the settings' directory and their backend, whose mapped readers'
    waits for their pace end when `stop` is set. A file that is no profile, and a
    profile its reader does not admit, stop the process; one that breaks its table
    contract names its file, the rule's keys and the rule's code."""
    try:
        profiles = load_profiles(Path(settings.profiles_dir))
        classes = reader_classes(
            call_timeout_s=settings.call_timeout_seconds, sleep=partial(_sit_out, stop)
        )
        return profiles, ServiceBackend(profiles.values(), classes)
    except ProfileRefused as refused:
        if refused.code is None:
            raise StartupError("invalid reader profile") from None
        raise StartupError(f"invalid reader profile {refused} ({refused.code})") from None
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        raise StartupError("invalid reader profile") from None


async def serve(
    loom: LoomOps,
    backend: SyncBackend,
    *,
    readers: list[str],
    digests: list[str],
    limits: SyncLimits,
    poll_seconds: int,
    stop: asyncio.Event,
    turn_concurrency: int = 1,
    jitter: Callable[[], float] = random.random,
    wait: Callable[[asyncio.Event, float], Awaitable[None]] | None = None,
    clock: Callable[[], float] | None = None,
) -> None:
    """Run `turn_concurrency` lanes of turns until `stop` is set, each lane one turn at
    a time. Each claim is for a source of its own: the server's turn lease holds a
    source to one claim. After a turn that ended, the lane's next claim follows at
    once; when nothing is due, or the server paced the turn, the lane waits what the
    answer asked, `poll_seconds` at most; after anything else it waits `poll_seconds`.
    A profile whose reader's own pace ended a turn that a turn claimed sooner could not
    go on from (`sync.TurnReport.paced_until`) is left out of every lane's claims until
    that pace lets its next request start (`sync.Resting`), so the other profiles'
    sources are claimed meanwhile; when nothing else is due, the lane waits for the
    first profile left out to be back. `jitter` answers a number from 0 to 1, drawn for
    each wait so that lanes spread out, `wait` waits for `stop` for some seconds, and
    `clock` reads the running loop's time, which a reader's deadline and pace are read
    on."""
    wait = wait or _wait
    clock = clock or asyncio.get_running_loop().time
    guarded = _UntilStopped(loom, stop)
    resting = Resting()

    async def lane() -> None:
        while not stop.is_set():
            pause = float(poll_seconds)
            claimable = resting.claimable(digests, clock())
            idle = True  # no source of a claimable profile is due
            # A claim names at least one profile digest: without one nothing is sent.
            if claimable:
                try:
                    report = await run_turn(
                        guarded,
                        backend,
                        readers=readers,
                        digests=claimable,
                        limits=limits,
                        now=clock,
                        sleep=partial(_sit_out, stop),
                    )
                except _Stopped:
                    return
                resting.note(report)
                if report.outcome == "done" and not report.retry_after_s:
                    continue
                if report.outcome in ("none", "done") and report.retry_after_s > 0:
                    pause = min(pause, float(report.retry_after_s))
                idle = report.outcome == "none"
            back = resting.first_back()
            if idle and back is not None:
                pause = min(pause, max(back - clock(), 0.0))
            await wait(stop, pause * (1 + JITTER * jitter()))

    async with asyncio.TaskGroup() as lanes:
        for _ in range(turn_concurrency):
            lanes.create_task(lane())


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass


async def _sit_out(stop: asyncio.Event, seconds: float) -> None:
    """Wait the seconds an op's answer or a reader's pace asked for. A stop ends the
    wait and the op or request, which is not sent again."""
    await _wait(stop, seconds)
    if stop.is_set():
        raise _Stopped


def stop_on_signals(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """Set `stop` when the process gets SIGTERM or SIGINT."""
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stop.set)


def _loom(
    settings: _Settings, stop: asyncio.Event, transport: httpx.AsyncBaseTransport | None = None
) -> HttpLoom:
    """The client of the settings' Loom, whose wait for a rate limit ends when `stop`
    is set. A token file that cannot be read now, and a CA file that is no PEM bundle,
    stop the process."""
    token = partial(read_token, Path(settings.loom_token_file))
    try:
        token()
    except OSError:
        raise StartupError("invalid Loom token file") from None
    tls = None
    if settings.loom_ca_file is not None:
        try:
            tls = tls_roots(Path(settings.loom_ca_file))
        except (OSError, ValueError):
            raise StartupError("invalid Loom CA file") from None
    return HttpLoom(
        origin=settings.loom_origin,
        org=settings.org,
        token=token,
        tls=tls,
        transport=transport,
        sleep=partial(_sit_out, stop),
    )


async def _run(
    settings: _Settings, loom: HttpLoom, backend: ServiceBackend, stop: asyncio.Event
) -> None:
    stop_on_signals(asyncio.get_running_loop(), stop)
    try:
        await serve(
            loom,
            backend,
            readers=backend.readers,
            digests=backend.digests,
            limits=SyncLimits(
                documents_per_turn=settings.documents_per_turn,
                batch_entries=settings.batch_entries,
            ),
            poll_seconds=settings.poll_seconds,
            stop=stop,
            turn_concurrency=settings.turn_concurrency,
        )
    finally:
        await loom.aclose()
        await backend.aclose()


def _fields_line(profile: Profile) -> str:
    """How many paths a profile's field profile keeps and redacts, '' for none. The
    field profile is read here as a reader reads it, since the backend builds no reader
    of a profile whose reader does not run here; StartupError for one it refuses."""
    fields = profile.config.get("fields")
    if fields is None:
        return ""
    try:
        spec = FieldsSpec.model_validate_json(canonical(fields))
    except ValueError:
        raise StartupError("invalid reader profile") from None
    return f"  fields keep={len(spec.keep)} redact={len(spec.redact)}"


def parser() -> argparse.ArgumentParser:
    """The entry point's arguments: none to serve, `--check`, or a subcommand."""
    entry = argparse.ArgumentParser(prog="loom-source-sync", description=_SERVE_HELP)
    entry.add_argument("--check", action="store_true", help=_CHECK_HELP)
    commands = entry.add_subparsers(dest="command", metavar="command")
    conformance_cli.add_parser(commands)
    spec_check.add_parser(commands)
    table_check.add_parser(commands)
    return entry


def main() -> None:
    # Only the package's own lines are logged: an HTTP client's can carry a document's
    # address.
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger(__package__).setLevel(logging.INFO)
    os.environ.pop("SSLKEYLOGFILE", None)
    os.umask(0o077)
    # A usage error exits 2 with the parser's usage, which names every subcommand.
    args = parser().parse_args()
    try:
        if args.command:
            # A subcommand reads no settings file and calls no Loom op.
            raise SystemExit(args.run(args))
        try:
            raw = read_file(Path(os.environ[CONFIG_VARIABLE]), _CONFIG_BYTES)
        except (KeyError, OSError):
            raise StartupError(f"{CONFIG_VARIABLE} names no settings file") from None
        settings = parse_settings(raw)
        stop = asyncio.Event()
        profiles, backend = _backend(settings, stop)
        if args.check:
            # What an administrator approves: each profile's digest, by its file.
            # Every line is built first, so a profile refused here prints none.
            lines = [f"{p.digest}  {name}{_fields_line(p)}" for name, p in profiles.items()]
            for line in lines:
                print(line)
            return
        asyncio.run(_run(settings, _loom(settings, stop), backend, stop))
    except StartupError as error:
        raise SystemExit(f"loom-source-sync: {error}") from None
    except Exception:  # noqa: BLE001 — a dependency's error can carry a path or a request
        raise SystemExit("loom-source-sync: the worker stopped on an error") from None


if __name__ == "__main__":
    main()
