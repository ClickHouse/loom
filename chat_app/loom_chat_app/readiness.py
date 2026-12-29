"""Whether this replica answers questions now, from named checks run every
`readiness.check_interval_s`.

A pass reads three answers once and shares them: the app's own `/v1/whoami`, asked for
its ceiling's access and, under `delegation.enabled`, its bot's registration; a
`/v1/whoami` acting for `identity.canary_subject`, which shows whether Loom trusts the
app and how it acts for a person; and `ops.capabilities`. Then
every check runs at once, each bounded at `CHECK_TIMEOUT_S`. A check that raises, runs
out of time or reads an answer that could not be read fails under its own name with the
detail `unread`, so a check never passes unread, and the log tells a failed read from a
failed check.

While any check fails, or the last pass is older than two intervals, every question
gets the unavailable note and none reaches Loom (`Runner._checks`); events are still
stored and acknowledged, and their turns are refused. Each pass sets the readiness
gauges and writes the state to `readiness.status_file`, which the probes read without
importing the app. A change of state is logged as `readiness_changed`, which also names
what each failure points at: a namespace, a field or a reason.

A warning never fails readiness: a token file's token that ends soon, a public workspace
audience, a conversation `audience.map` lists that is public, and a group an audience
names that full members of the workspace are outside, or whose latest count failed. The
last two also send the owner one alert each (`alerts`). Consented delegation the config
turns on while Loom's answer says the bot cannot use it, and a session protection
capsule that could not be made, warn too. The pass also keeps whether a direct-message
answer may read as its asker (`State.delegation`), which each turn reads until the next
pass. Beside the passes, `run` keeps
each of `audience_jobs` going in the background, each its own task so a slow one never
delays another: one replica per `audience.group_check_s` reads the map's conversations
(`audience.MapCheck`), and one counts each group (`audience.GroupCheck`), and each
stores what it found. Each pass reads what is stored, so every replica warns and alerts
from the same facts, and `Runner` resolves audiences with the counts. `alert_owner`,
which `run` also starts in the background, sends the alerts of the causes the last pass
read, so a slow post never delays a pass. Each pass also starts the read of the
workspace's directory once it is due (`audience.Directory.refresh`), so the first turns
find it read.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, get_args

from loom_chat_app import alerts, audience, config, logs, metrics
from loom_chat_app.adapters.base import Adapter
from loom_chat_app.audience import GroupState
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.delegation import DelegationState, delegation_state
from loom_chat_app.loom_client import LoomClient, LoomFailure
from loom_chat_app.store.base import Store, StoreUnavailable

CheckName = Literal[
    "platform_disconnected",
    "loom_not_ready",
    "store_unreachable",
    "token_invalid",
    "token_not_viewer",
    "namespace_unreachable",
    "not_trusted_caller",
    "acting_for_not_strict",
    "required_grant_unsatisfiable",
    "ceiling_not_answer_set",
    "token_expiring",
    "missing_scope",
    "contract_too_old",
    "embedded_store_taken",
    "unmapped_service_refused",
    "readiness_stale",
]
CHECKS: Final[tuple[CheckName, ...]] = get_args(CheckName)
WarningName = Literal[
    "token_expires_in_days",
    "audience_workspace_public",
    "audience_map_public",
    "audience_group_incomplete",
    "delegation_unregistered",
    "session_protection_unavailable",
]
WARNINGS: Final[tuple[WarningName, ...]] = get_args(WarningName)

CHECK_TIMEOUT_S: Final = 5.0
# How long the event connection may be down, as the adapter counts it, before the
# replica stops answering.
DISCONNECTED_GRACE_S: Final = 10.0
# The `assistant.ask` request fields the app sends; `namespaces` too when the config
# names more namespaces.
ASK_FIELDS: Final = ("turn_key", "audience")
# `ops.capabilities` lists the ops named after its cursor, so this one starts the page
# at `assistant.ask`, and the reply budget cuts the page after the few ops that fit
# beside the reply's other fields: room for `assistant.ask`, not the whole registry.
_ASK_CURSOR: Final = "assistant.as"
_CAPABILITIES_REPLY_CHARS: Final = 16_000
_DAY_S: Final = 86_400
# The detail of a check whose answer could not be read: Loom or the platform failed,
# or the check ran out of time.
UNREAD: Final = "unread"


@dataclass(frozen=True)
class Failure:
    check: CheckName
    # A scope, a namespace, a field, a reason or `UNREAD`; never a token or an email.
    detail: str = ""

    @property
    def name(self) -> str:
        """The check, with the scope for `missing_scope`: one name per scope to grant."""
        scoped = self.check == "missing_scope" and self.detail not in ("", UNREAD)
        return self.described if scoped else self.check

    @property
    def described(self) -> str:
        """The check with its detail, for `readiness_changed`: what to fix."""
        return f"{self.check}:{self.detail}" if self.detail else self.check


@dataclass(frozen=True)
class ReadinessWarning:
    """Something to fix; the replica still answers."""

    name: WarningName
    # The days left, a conversation id, a group and its count outside (`unchecked` when
    # its latest count failed), why delegation is not ready, or the session protection
    # directory; never a person.
    detail: str = ""


@dataclass(frozen=True)
class State:
    checked_at: float  # the pass's time.time()
    failures: tuple[Failure, ...]  # in `CHECKS` order
    warnings: tuple[ReadinessWarning, ...]
    answer_set: tuple[str, ...]  # the home namespace, then `loom.namespaces`
    # The last count of each group an audience names; one missing or unchecked counts as
    # incomplete.
    groups: Mapping[str, GroupState] = field(default_factory=dict)
    # How long the turn that has waited longest for a slot has waited; 0 when the store
    # was not read.
    slot_wait_s: float = 0.0
    # Whether a direct-message answer may read as its asker, and why not.
    delegation: DelegationState = DelegationState()

    @property
    def ready(self) -> bool:
        return not self.failures


@dataclass(frozen=True)
class _Read:
    """A shared answer of one pass, or why it could not be read."""

    answer: Mapping[str, Any] | BaseException

    def get(self) -> Mapping[str, Any]:
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


@dataclass(frozen=True)
class _Pass:
    now: float
    request_id: str
    own: _Read  # the app's whoami, with its ceiling's access
    canary: _Read  # the whoami acting for the canary
    capabilities: _Read


Check = Callable[[_Pass], Awaitable[Sequence[str]]]
Job = Callable[[], Awaitable[None]]


def _failing(failed: bool, detail: str = "") -> tuple[str, ...]:
    """A check's result: one failure with `detail`, or none."""
    return (detail,) if failed else ()


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _ceiling(who: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """`ceiling_access` by namespace."""
    listed = who.get("ceiling_access")
    return {
        str(entry.get("namespace")): entry
        for entry in (listed if isinstance(listed, list) else [])
        if isinstance(entry, Mapping)
    }


def _exp(who: Mapping[str, Any]) -> float | None:
    exp = who.get("exp")
    return float(exp) if isinstance(exp, int | float) and not isinstance(exp, bool) else None


def _trusted(p: _Pass) -> bool:
    """Whether Loom acts for the canary on the app's word. Loom answers the whoami fields
    of acting for a person and of the ceiling's access only to a caller it trusts, so the
    checks that read them pass until it does: an untrusted app fails
    `not_trusted_caller` alone."""
    subject = p.own.get().get("subject")
    return bool(subject) and p.canary.get().get("impersonated_by") == subject


def _warned(group: GroupState) -> bool:
    """Whether readiness warns of a group: full members are outside it, or its latest
    count failed. One never counted is warned of only once a count failed, so a replica
    that has read nothing yet agrees with the others."""
    return bool(group.failed) or (group.checked and group.outside > 0)


def _outside(group: GroupState) -> str:
    """A group's count outside, as a warning names it."""
    if group.failed:
        return "unchecked"
    return f"{audience.OUTSIDE_CAP}+" if group.capped else str(group.outside)


def _request_id() -> str:
    return "ready-" + secrets.token_hex(6)


async def _logged(name: str, job: Job) -> None:
    try:
        await job()
    except Exception as e:  # noqa: BLE001 — a failed background job runs again after the next readiness pass
        logs.warning("background_job_failed", kind=name, error=type(e).__name__)


async def stop_within(stop: asyncio.Event, seconds: float) -> bool:
    """Wait up to `seconds` for `stop`; whether it is set."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)
    return stop.is_set()


class Readiness:
    def __init__(
        self,
        cfg: ChatAppConfig,
        loom: LoomClient,
        store: Store,
        adapter: Adapter,
        *,
        clock: Callable[[], float] = time.time,
        directory: audience.Directory | None = None,
    ) -> None:
        self._cfg = cfg
        self._loom = loom
        self._store = store
        self._adapter = adapter
        self._clock = clock
        self._interval_s = cfg.readiness.check_interval_s
        self._answer_set = cfg.loom.answer_set
        self._ask_fields = (*ASK_FIELDS, "namespaces") if cfg.loom.namespaces else ASK_FIELDS
        self._state: State | None = None
        self._warned_on = ""  # the UTC day the warnings were last logged
        self._status_failed = False
        self._directory = directory or audience.Directory(adapter, cfg.audience)
        holder = secrets.token_hex(8)  # this replica, in the audience checks' leases
        self._map = audience.MapCheck(cfg.audience, store, adapter, holder=holder, clock=clock)
        self._groups = audience.GroupCheck(
            cfg.audience, store, self._directory, loom, holder=holder, clock=clock
        )
        # The map's public conversations and each group's count the last pass read, for
        # the owner's alerts; None when it read none.
        self._alerts: tuple[list[str], dict[str, GroupState]] | None = None
        self._running: dict[str, asyncio.Task[None]] = {}  # each background job's last run
        self._checks: dict[CheckName, Check] = {
            "platform_disconnected": self._platform_disconnected,
            "loom_not_ready": self._loom_not_ready,
            "store_unreachable": self._store_unreachable,
            "token_invalid": self._token_invalid,
            "token_not_viewer": self._token_not_viewer,
            "namespace_unreachable": self._namespace_unreachable,
            "not_trusted_caller": self._not_trusted_caller,
            "acting_for_not_strict": self._acting_for_not_strict,
            "required_grant_unsatisfiable": self._required_grant_unsatisfiable,
            "ceiling_not_answer_set": self._ceiling_not_answer_set,
            "token_expiring": self._token_expiring,
            "missing_scope": self._missing_scope,
            "contract_too_old": self._contract_too_old,
            "embedded_store_taken": self._embedded_store_taken,
            "unmapped_service_refused": self._unmapped_service_refused,
        }

    def current(self) -> State:
        """The last pass's state, failing `readiness_stale` once it is older than two
        intervals, or before the first pass."""
        state = self._state or State(0.0, (), (), self._answer_set)
        if self._clock() - state.checked_at > 2 * self._interval_s:
            return replace(state, failures=(*state.failures, Failure("readiness_stale")))
        return state

    async def run(self, stop: asyncio.Event) -> None:
        """A pass every interval until `stop` is set. At the start and after each pass,
        each audience job and the owner's alerts start in the background, each unless its
        last run still runs."""
        try:
            while True:
                for name, job in {**self.audience_jobs(), "owner_alerts": self.alert_owner}.items():
                    task = self._running.get(name)
                    if task is None or task.done():
                        self._running[name] = asyncio.create_task(_logged(name, job))
                if await stop_within(stop, self._interval_s):
                    return
                try:
                    await self.check_once()
                except Exception as e:  # noqa: BLE001 — the loop must outlive one failed pass; the state goes stale
                    logs.error("readiness_error", error=type(e).__name__)
        finally:
            running = list(self._running.values())
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    def audience_jobs(self) -> dict[str, Job]:
        """The map's read, when the map lists any conversation, and each group's count,
        by name, each where this replica takes the period's lease: apart, so a long map
        read never delays a count."""
        jobs: dict[str, Job] = {"audience_map": self._map.run} if self._cfg.audience.map else {}
        for group in self._cfg.audience.groups():
            jobs[f"group_count:{group}"] = functools.partial(self._count, group)
        return jobs

    async def _count(self, group: str) -> None:
        await self._groups.run(group, request_id=_request_id())

    async def check_once(self) -> State:
        now = self._clock()
        request_id = _request_id()
        self._directory.refresh()
        reads = await asyncio.gather(
            asyncio.wait_for(
                self._loom.whoami(
                    on_behalf_of=None,
                    request_id=request_id,
                    ceiling_access=True,
                    # The bot's registration, read only when the config may use it.
                    delegation=self._cfg.delegation.enabled,
                ),
                CHECK_TIMEOUT_S,
            ),
            asyncio.wait_for(
                self._loom.whoami(
                    on_behalf_of=self._cfg.identity.canary_subject, request_id=request_id
                ),
                CHECK_TIMEOUT_S,
            ),
            asyncio.wait_for(
                self._loom.call(
                    "ops.capabilities",
                    {"cursor": _ASK_CURSOR, "reply_chars": _CAPABILITIES_REPLY_CHARS},
                    request_id=request_id,
                ),
                CHECK_TIMEOUT_S,
            ),
            return_exceptions=True,
        )
        own, canary, capabilities = (_Read(read) for read in reads)
        p = _Pass(now, request_id, own, canary, capabilities)
        found = await asyncio.gather(*(self._run(n, check, p) for n, check in self._checks.items()))
        failures = tuple(f for failed in found for f in failed)
        # A second replica waiting for the embedded file writes nothing to it.
        owned = not any(f.check == "embedded_store_taken" for f in failures)
        self._alerts = await self._audience_read() if owned else None
        public, groups = self._alerts or ([], {})
        who = p.own.answer if isinstance(p.own.answer, Mapping) else None
        delegation = delegation_state(self._cfg.delegation, who)
        warnings = (
            *self._token_warnings(p),
            *self._audience_warnings(public, groups),
            *self._setup_warnings(delegation),
        )
        wait = await self._slot_wait() if owned else 0.0
        state = State(now, failures, warnings, self._answer_set, groups, wait, delegation)
        self._report(state, p)
        return state

    async def _slot_wait(self) -> float:
        """The longest wait for a slot, which the status command reads; 0 when the store
        cannot be read, as the store check then fails the pass."""
        try:
            return await self._store.slot_wait()
        except StoreUnavailable:
            return 0.0

    async def _audience_read(self) -> tuple[list[str], dict[str, GroupState]] | None:
        """The map's conversations found public and each group's count, as stored; None
        when the store cannot be read, which leaves every group unchecked."""
        try:
            return await self._map.public(), await self._groups.states()
        except StoreUnavailable as e:
            logs.warning("audience_state_unread", error=str(e))
            return None

    async def alert_owner(self) -> None:
        """An owner alert for each cause the last pass read: a public conversation the map
        lists, a group with full members outside it and a group whose latest count
        failed; and the claims of the causes that cleared dropped, of the keys this
        replica's config names. Nothing when that pass read no stored fact, as on a
        second replica waiting for the embedded file."""
        if self._alerts is None:
            return
        public, groups = self._alerts
        for conversation in public:
            vars = {"conversation": conversation}
            await alerts.owner_alert(
                self._store, self._adapter, self._cfg, "audience_map_public", conversation, vars
            )
        mapped = self._cfg.audience.map
        await alerts.settle(self._store, "audience_map_public", raised=mapped, active=public)
        counted = {g: s for g, s in groups.items() if s.checked and s.outside}
        for group, state in counted.items():
            vars = {"count": state.count, "group": group}
            await alerts.owner_alert(
                self._store, self._adapter, self._cfg, "audience_group_incomplete", group, vars
            )
        # Only a count that finds no one outside clears it: a group unchecked now may
        # still have someone outside.
        unknown = [g for g, s in groups.items() if not s.checked]
        await alerts.settle(
            self._store, "audience_group_incomplete", raised=groups, active=[*counted, *unknown]
        )
        failed = {g: s for g, s in groups.items() if s.failed}
        for group, state in failed.items():
            vars = {"group": group, "reason": state.failed}
            await alerts.owner_alert(
                self._store, self._adapter, self._cfg, "audience_group_unchecked", group, vars
            )
        await alerts.settle(self._store, "audience_group_unchecked", raised=groups, active=failed)

    def _audience_warnings(
        self, public: Sequence[str], groups: Mapping[str, GroupState]
    ) -> list[ReadinessWarning]:
        found = []
        if self._cfg.audience.workspace == "public":
            found.append(ReadinessWarning("audience_workspace_public"))
        found += [ReadinessWarning("audience_map_public", c) for c in public]
        found += [
            ReadinessWarning("audience_group_incomplete", f"{group}={_outside(counted)}")
            for group, counted in groups.items()
            if _warned(counted)
        ]
        return found

    def _setup_warnings(self, delegation: DelegationState) -> list[ReadinessWarning]:
        """Consented delegation the config turns on while Loom's answer says the bot
        cannot use it, with why: direct messages read acting for their askers. And a
        capsule that could not be made, with its directory: answers go out undeclared, so
        none cites an item read under a person's own token or admitted for an audience."""
        found = []
        if self._cfg.delegation.enabled and not delegation.ready:
            found.append(ReadinessWarning("delegation_unregistered", delegation.detail))
        if not self._loom.capsule_ready:
            directory = str(self._cfg.loom.session_protection_dir)
            found.append(ReadinessWarning("session_protection_unavailable", directory))
        return found

    async def _run(self, name: CheckName, check: Check, p: _Pass) -> list[Failure]:
        try:
            details = await asyncio.wait_for(check(p), CHECK_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — a check that cannot be read fails, never passes
            return [Failure(name, UNREAD)]
        return [Failure(name, detail) for detail in details]

    def _report(self, state: State, p: _Pass) -> None:
        """The gauges, a log line on a change of state, the token warning and the
        status file."""
        metrics.READY.set(int(state.ready))
        failing = {f.check for f in state.failures}
        for name in CHECKS:
            metrics.NOT_READY.set(int(name in failing), {"check": name})
        for failure in state.failures:
            metrics.READINESS_FAILURES.add(1, {"check": failure.check})
        exp = _exp(p.own.answer) if isinstance(p.own.answer, Mapping) else None
        if exp is not None:
            metrics.TOKEN_DAYS_LEFT.set((exp - p.now) / _DAY_S)
        warned = {w.name for w in state.warnings}
        for warning_name in WARNINGS:
            active = int(warning_name in warned)
            metrics.READINESS_WARNINGS.set(active, {"warning": warning_name})
        # Each group's count as the turns use it: 1 while it is unchecked.
        for group, counted in state.groups.items():
            metrics.AUDIENCE_GROUP_OUTSIDE.set(counted.outside, {"group": group})
        described = [f.described for f in state.failures]
        previous = self._state
        if previous is None or [f.described for f in previous.failures] != described:
            log = logs.info if state.ready else logs.warning
            log(
                "readiness_changed",
                ready=state.ready,
                failures=described,
                warnings=[w.name for w in state.warnings],
            )
        today = datetime.fromtimestamp(p.now, UTC).date().isoformat()
        changed = previous is None or previous.warnings != state.warnings
        if state.warnings and (self._warned_on != today or changed):  # once a UTC day
            for warning in state.warnings:
                if warning.name == "token_expires_in_days":
                    logs.warning(warning.name, days=int(warning.detail))
                else:
                    logs.warning(warning.name, detail=warning.detail)
            self._warned_on = today
        self._state = state
        self._write_status(state)

    def _write_status(self, state: State) -> None:
        path = self._cfg.readiness.status_file
        body = {
            "ready": state.ready,
            "checked_at": state.checked_at,
            "interval_s": self._interval_s,
            "failures": [f.name for f in state.failures],
        }
        written = path.with_name(path.name + ".tmp")
        try:
            written.write_text(json.dumps(body), encoding="utf-8")
            os.replace(written, path)
        except OSError as e:
            if not self._status_failed:  # once until it is written again
                logs.warning("status_file_unwritable", error=type(e).__name__)
            self._status_failed = True
            return
        self._status_failed = False

    def _token_warnings(self, p: _Pass) -> tuple[ReadinessWarning, ...]:
        """A token file's token that ends within `token_warn_days`: another process
        renews it, and may have stopped. A bot's key renews its token every hour."""
        if self._cfg.loom.token_file is None or not isinstance(p.own.answer, Mapping):
            return ()
        exp = _exp(p.own.answer)
        if exp is None or exp - p.now > self._cfg.readiness.token_warn_days * _DAY_S:
            return ()
        days = str(max(int((exp - p.now) // _DAY_S), 0))
        return (ReadinessWarning("token_expires_in_days", days),)

    def _restricted(self, own: Mapping[str, Any]) -> list[str]:
        """The answer-set namespaces that are not open to everyone or to the public, or
        whose access Loom did not report."""
        ceiling = _ceiling(own)
        return [ns for ns in self._answer_set if ceiling.get(ns, {}).get("open") is not True]

    async def _platform_disconnected(self, p: _Pass) -> Sequence[str]:
        return _failing(self._adapter.down_for() > DISCONNECTED_GRACE_S)

    async def _loom_not_ready(self, p: _Pass) -> Sequence[str]:
        return _failing(await self._loom.health_ready(request_id=p.request_id) != 200)

    async def _store_unreachable(self, p: _Pass) -> Sequence[str]:
        await self._store.ping()
        return ()

    async def _token_invalid(self, p: _Pass) -> Sequence[str]:
        # A refused token reads 401, or `authenticated: false`: an answer, not a failed read.
        refused = isinstance(p.own.answer, LoomFailure) and p.own.answer.status == 401
        return _failing(refused or p.own.get().get("authenticated") is not True)

    async def _token_not_viewer(self, p: _Pass) -> Sequence[str]:
        # A bot's roles are per namespace (`ns_roles`); a flat token's in `wielded_roles`.
        own = p.own.get()
        roles = _strings(own.get("wielded_roles"))
        ns_roles = own.get("ns_roles")
        if isinstance(ns_roles, Mapping):
            roles += [r for r in ns_roles.values() if isinstance(r, str)]
        return _failing(any(role != "viewer" for role in roles))

    async def _namespace_unreachable(self, p: _Pass) -> Sequence[str]:
        held = set(_strings(p.own.get().get("namespaces")))
        return [ns for ns in self._answer_set if ns not in held][:1]

    async def _not_trusted_caller(self, p: _Pass) -> Sequence[str]:
        return _failing(not _trusted(p))

    async def _acting_for_not_strict(self, p: _Pass) -> Sequence[str]:
        # Attribution reads what the app reads: fine only where everyone may read.
        if not _trusted(p) or p.canary.get().get("acting_for_mode") == "strict":
            return ()
        return _failing(bool(self._restricted(p.own.get())))

    async def _required_grant_unsatisfiable(self, p: _Pass) -> Sequence[str]:
        if not self._cfg.identity.required_grant or not _trusted(p):
            return ()
        ceiling = _ceiling(p.own.get())
        granted = (ceiling.get(ns, {}).get("granted") is True for ns in self._answer_set)
        return _failing(not any(granted))

    async def _ceiling_not_answer_set(self, p: _Pass) -> Sequence[str]:
        # Loom confirms a person's own grant on any namespace of the app's ceiling, so
        # under `required_grant` the ceiling must hold no namespace answers do not read.
        if not self._cfg.identity.required_grant:
            return ()
        return sorted(set(_strings(p.own.get().get("namespaces"))) - set(self._answer_set))[:1]

    async def _token_expiring(self, p: _Pass) -> Sequence[str]:
        exp = _exp(p.own.get())
        return _failing(exp is not None and exp - p.now < self._cfg.readiness.token_min_left_s)

    async def _missing_scope(self, p: _Pass) -> Sequence[str]:
        return sorted(self._adapter.scopes_used() - await self._adapter.granted_scopes())

    async def _contract_too_old(self, p: _Pass) -> Sequence[str]:
        """The first field the app sends or reads that this Loom does not serve."""
        ops = p.capabilities.get().get("ops")
        ask = next(
            (
                op
                for op in (ops if isinstance(ops, list) else [])
                if isinstance(op, Mapping) and op.get("name") == "assistant.ask"
            ),
            {},
        )
        served = set(_strings(ask.get("request_fields")))
        gaps = [name for name in self._ask_fields if name not in served]
        if _trusted(p):
            own, canary = p.own.get(), p.canary.get()
            if "acting_for_mode" not in canary:
                gaps.append("acting_for_mode")
            if "ceiling_access" not in own:
                gaps.append("ceiling_access")
            if self._cfg.identity.required_grant and "holds_own_grant" not in canary:
                gaps.append("holds_own_grant")
        return gaps[:1]

    async def _embedded_store_taken(self, p: _Pass) -> Sequence[str]:
        return _failing(not await self._store.take_owner())

    async def _unmapped_service_refused(self, p: _Pass) -> Sequence[str]:
        if self._cfg.identity.unmapped != "service" or not _trusted(p):
            return ()
        problem = config.unmapped_service_problem(self._cfg, p.capabilities.get(), p.own.get())
        return () if problem is None else (problem[0],)
