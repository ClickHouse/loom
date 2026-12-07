"""Deployment privacy state; an absent row needs a fresh ordered Keeper proof."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from time import monotonic
from typing import Any

from server.core.ch import CHClient, get_client, query_tag
from server.core.ch_errors import error_code, is_shared_memory_limit, is_too_many_queries
from server.core.ch_names import database, qualify
from server.core.errors import OverloadedError
from server.core.leases import LOCK_INSERT, LOCK_RELEASE, key_exists
from server.core.logging_config import request_id_var

log = logging.getLogger(__name__)

_LATCH = (
    "SELECT toString(serverUUID()) AS server_id, count() AS enabled "
    "FROM loom.knowledge_mirror_latch WHERE id = 0 LIMIT 1"
)
_SET = (
    "INSERT INTO loom.knowledge_mirror_latch (id, set_at) "
    "SETTINGS keeper_map_strict_mode = 1, async_insert = 0 "
    "SELECT throwIf(toString(serverUUID()) != {backend:String}, "
    "'Session protection writer changed'), now64(3)"
)
_ENGINES = (
    "SELECT toString(serverUUID()) AS server_id, groupArray((name, engine_full)) AS engines "
    "FROM system.tables WHERE database = {database:String} "
    "AND name IN ('knowledge_mirror_latch', '_migration_lock') LIMIT 1"
)
_KEEPER = (
    "SELECT toString(serverUUID()) AS server_id, "
    "groupArray((client_id, is_expired, isNotNull(index))) AS clients "
    "FROM system.zookeeper_connection WHERE name = 'default' LIMIT 1"
)
_BARRIER = LOCK_INSERT.replace("{commit:String}", "toString(serverUUID())")
_NONCE = (
    "SELECT toString(serverUUID()) AS server_id, "
    "groupArray((holder, renewed_at + toIntervalSecond(ttl_s) > now64(3), build_commit)) "
    "AS holders FROM loom._migration_lock WHERE name = {name:String} LIMIT 1"
)


_PROOF_SECONDS_BOUNDS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0)


class LatchUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Session protection state could not be confirmed")


class LatchUnreadable(LatchUnavailable):
    """The proof ran past its deadline, or the store was too busy to run one of its
    statements (no pool slot; ClickHouse short of shared memory or at its limit of
    queries). It ended without a decision, and a later proof may reach one."""


def _refusal(error: Exception) -> LatchUnavailable:
    # Out of time, or with a statement the store was too busy to run, the proof says
    # nothing about the latch. Too busy is the client's `OverloadedError` (no pool slot)
    # or ClickHouse's own answer: short of shared memory, or at its limit of queries. The
    # client maps only the first of those to `OverloadedError`, and not inside a
    # coordination session, so both are also read from the driver's error: a busy store
    # gets the same answer in or out of a session.
    if (
        isinstance(error, TimeoutError | OverloadedError)
        or is_shared_memory_limit(error)
        or is_too_many_queries(error)
    ):
        return LatchUnreadable()
    # Every other failure refuses as a set latch does. A query's own memory limit is that
    # statement's refusal. Keeper lost, a read-only table and an insert of unknown status
    # concern the latch's own store and may need an operator. A connection failure or a
    # lost coordination session leaves unknown what the store answered.
    return LatchUnavailable()


def _outcome(refusal: LatchUnavailable) -> str:
    return "unreadable" if isinstance(refusal, LatchUnreadable) else "unavailable"


class _ProofProgress:
    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.started: float | None = None
        self.changed: float | None = None
        self.completed: dict[str, int] = {}
        # Seconds per histogram stage. A proof begins by waiting for its session's slot.
        self.seconds: dict[str, float] = {}
        self.timed = "gate_wait"
        self.split: float | None = None
        self.enter(stage, self.timed)

    def enter(self, stage: str, timed: str = "statements") -> None:
        """What follows is `stage` in a refusal's log line and `timed` in the histogram;
        entering the stage it is in changes only what the time counts as."""
        try:
            now = monotonic()
            if self.started is None or self.split is None:
                self.started = self.changed = now
            else:
                spent = self.seconds.get(self.timed, 0.0) + max(0.0, now - self.split)
                self.seconds[self.timed] = spent
                if stage != self.stage:
                    self.completed[self.stage] = max(0, round((now - self.started) * 1000))
                    self.changed = now
            self.split = now
        except Exception:  # noqa: BLE001 — timing must not change the privacy decision
            pass
        self.stage, self.timed = stage, timed

    def session(self, prefix: str = "") -> Callable[[str], None]:
        """The report a coordination session makes as each part of its entry begins.
        With a `prefix` each part is a stage of its own; without one the stage keeps
        its name."""

        def entering(part: str) -> None:
            timed = "gate_wait" if part == "gate" else "channel_open"
            self.enter(prefix + part if prefix else self.stage, timed)

        return entering


_PROOF_SECONDS: Any = None
_RECORD_FAILED = False


def _record(proof: str, outcome: str, progress: _ProofProgress) -> None:
    """One `loom.knowledge.session_proof.duration` observation for each stage the proof
    reached, made after its decision and outside its deadline. Never raises."""
    global _PROOF_SECONDS, _RECORD_FAILED
    try:
        progress.enter(progress.stage, progress.timed)
        if _PROOF_SECONDS is None:
            from opentelemetry import metrics as _metrics

            _PROOF_SECONDS = _metrics.get_meter("loom.knowledge").create_histogram(
                name="loom.knowledge.session_proof.duration",
                description="Time one session-protection proof spent in each stage "
                "(gate_wait|channel_open|statements), by outcome "
                "(absent|set|unreadable|unavailable) and proof (enabled|ensure)",
                unit="s",
                # The default boundaries are sized for milliseconds: every proof inside
                # its 5-second deadline would fall into the first bucket.
                explicit_bucket_boundaries_advisory=_PROOF_SECONDS_BOUNDS,
            )
        for stage, seconds in progress.seconds.items():
            _PROOF_SECONDS.record(
                seconds, attributes={"stage": stage, "outcome": outcome, "proof": proof}
            )
    except Exception as error:  # noqa: BLE001 — a metric must not change an admission
        if not _RECORD_FAILED:
            _RECORD_FAILED = True
            with contextlib.suppress(Exception):
                log.warning(
                    "Session protection proof timing was not recorded: %s", type(error).__name__
                )


def _log_unavailable(
    progress: _ProofProgress, error: Exception, deadline: asyncio.Timeout | None
) -> None:
    # Exception bodies can contain session content or credentials.
    try:
        now = monotonic()
        elapsed = (
            max(0, round((now - progress.started) * 1000)) if progress.started is not None else 0
        )
        current = (
            max(0, round((now - progress.changed) * 1000)) if progress.changed is not None else 0
        )
        log.warning(
            "Session protection proof refused: request_id=%s stage=%s exception=%s code=%s "
            "elapsed_ms=%s stage_elapsed_ms=%s expired=%s completed_ms=%s",
            request_id_var.get() or "unavailable",
            progress.stage,
            type(error).__name__,
            error_code(error),
            elapsed,
            current,
            deadline is not None and deadline.expired(),
            dict(progress.completed),
        )
    except Exception:  # noqa: BLE001 — logging must not replace the privacy refusal
        pass


async def _one(
    ch: CHClient,
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    backend: uuid.UUID | None = None,
) -> tuple[uuid.UUID, dict[str, Any]]:
    row = await ch.query_one(sql, params)
    if row is None:
        raise LatchUnavailable()
    actual = uuid.UUID(str(row["server_id"]))
    if not actual.int or (backend is not None and actual != backend):
        raise LatchUnavailable()
    return actual, row


async def _engines(ch: CHClient) -> uuid.UUID:
    backend, row = await _one(ch, _ENGINES, {"database": database()})
    expected = {
        "knowledge_mirror_latch": qualify(
            "KeeperMap('/loom/knowledge_mirror_latch') PRIMARY KEY id"
        ),
        "_migration_lock": qualify("KeeperMap('/loom/migration_lock') PRIMARY KEY name"),
    }
    if len(row["engines"]) != 2 or dict(row["engines"]) != expected:
        raise LatchUnavailable()
    return backend


async def _latched(ch: CHClient, backend: uuid.UUID) -> bool:
    _, row = await _one(ch, _LATCH, backend=backend)
    if type(row["enabled"]) is not int or row["enabled"] not in (0, 1):
        raise LatchUnavailable()
    return bool(row["enabled"])


async def _keeper(ch: CHClient, backend: uuid.UUID) -> int:
    _, row = await _one(ch, _KEEPER, backend=backend)
    if len(row["clients"]) != 1:
        raise LatchUnavailable()
    client_id, expired, connected = row["clients"][0]
    if type(client_id) is not int or not client_id or expired != 0 or connected != 1:
        raise LatchUnavailable()
    return client_id


async def _confirm(ch: CHClient, backend: uuid.UUID, params: dict[str, Any]) -> None:
    _, row = await _one(ch, _NONCE, params, backend=backend)
    if row["holders"] != [(params["me"], 1, str(backend))]:
        raise LatchUnavailable()


async def enabled(*, ch: CHClient | None = None) -> bool:
    """Never cache an absence; only a confirmed synchronous write orders that read."""
    ch = ch or get_client()
    progress = _ProofProgress("enabled.gate")
    try:
        latched = await _enabled(ch, progress)
    except LatchUnavailable as refusal:
        _record("enabled", _outcome(refusal), progress)
        raise
    _record("enabled", "set" if latched else "absent", progress)
    return latched


async def _enabled(ch: CHClient, progress: _ProofProgress) -> bool:
    params = {
        "name": "knowledge_mirror_admission:" + uuid.uuid4().hex,
        "me": uuid.uuid4().hex,
        "ttl": 30,
    }
    sent = False
    entering = progress.session("enabled.")
    deadline: asyncio.Timeout | None = None
    with query_tag("knowledge.mirror.latch"):
        try:
            # not a setting: the privacy proof must end within its fixed security deadline.
            async with asyncio.timeout(5) as deadline, ch.coordination_session(stage=entering):
                progress.enter("enabled.engines")
                backend = await _engines(ch)
                progress.enter("enabled.latch")
                if await _latched(ch, backend):
                    progress.enter("enabled.close")
                    return True
                progress.enter("enabled.keeper_before")
                before = await _keeper(ch, backend)
                # The writer attests itself; a replayed bootstrap may exist on two backends.
                sent = True
                progress.enter("enabled.barrier")
                await ch.execute(_BARRIER, params)
                progress.enter("enabled.ordered_latch")
                latched = await _latched(ch, backend)
                progress.enter("enabled.keeper_after_barrier")
                if await _keeper(ch, backend) != before:
                    raise LatchUnavailable()
                progress.enter("enabled.nonce_confirm")
                await _confirm(ch, backend, params)
                progress.enter("enabled.nonce_release")
                await ch.execute(LOCK_RELEASE, params)
                progress.enter("enabled.nonce_verify")
                _, row = await _one(ch, _NONCE, params, backend=backend)
                if row["holders"]:
                    raise LatchUnavailable()
                progress.enter("enabled.keeper_after_clear")
                if await _keeper(ch, backend) != before:
                    raise LatchUnavailable()
                sent = False
                progress.enter("enabled.close")
                return latched
        except Exception as error:  # noqa: BLE001 — uncertain privacy state refuses without public backend diagnostics
            _log_unavailable(progress, error, deadline)
            raise _refusal(error) from None
        finally:
            if sent:
                try:
                    # A failed proof never admits; only its own expiring nonce is disposable.
                    # not a setting: refused requests spend at most one second on own-key cleanup.
                    async with asyncio.timeout(1):
                        await ch.execute(LOCK_RELEASE, params)
                except Exception:  # noqa: BLE001 — the refused attempt leaves only its expiring own key
                    pass


async def ensure(*, ch: CHClient | None = None) -> None:
    """Set the real positive state; a racing identical insert is confirmed afresh."""
    ch = ch or get_client()
    progress = _ProofProgress("ensure.coordination_before")
    try:
        await _ensure(ch, progress)
    except LatchUnavailable as refusal:
        _record("ensure", _outcome(refusal), progress)
        raise
    _record("ensure", "set", progress)


async def _ensure(ch: CHClient, progress: _ProofProgress) -> None:
    deadline: asyncio.Timeout | None = None
    with query_tag("knowledge.mirror.latch_set"):
        try:
            # not a setting: positive confirmation shares the fixed privacy-proof deadline.
            async with asyncio.timeout(5) as deadline:
                async with ch.coordination_session(stage=progress.session()):
                    progress.enter("ensure.engines_before")
                    backend = await _engines(ch)
                    progress.enter("ensure.close_before")
                progress.enter("ensure.set")
                try:
                    await ch.execute(_SET, {"backend": str(backend)})
                except Exception as error:
                    if not key_exists(error):
                        raise
                progress.enter("ensure.coordination_after")
                async with ch.coordination_session(stage=progress.session()):
                    progress.enter("ensure.engines_after")
                    backend = await _engines(ch)
                    progress.enter("ensure.latch_after")
                    if not await _latched(ch, backend):
                        raise LatchUnavailable()
                    progress.enter("ensure.close_after")
        except Exception as error:  # noqa: BLE001 — uncertain privacy state refuses without public backend diagnostics
            _log_unavailable(progress, error, deadline)
            raise _refusal(error) from None
