"""The scheduled probes of failing document sources (`scheduled_probes`): which sources a
pass probes, how each probe's outcome is recorded in the source's sync state, the release
of a source whose upstream API was turned off, and the bounds of one pass."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.clients import _vendor, upstream_draw
from server.core import gcra, leases, org_registry, upstream_budget
from server.core.ch import current_query_tag
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import scheduled_probes, source_probes, source_state_notices
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_probe_state import record_of
from server.knowledge.store import sources as store
from server.settings import settings
from server.settings.catalog import source_probe_timeout_cap_s
from server.workers import pass_context, registry
from tests.unit.test_knowledge_source_sync import ORG, _detail, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_upstream_disabled import _skipped, _turned_off, _upstream_back
from tests.unit.upstream_budget_fake import FakeBudgets

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
REAL_PROBE = source_probes.probe
STAMP = "2026-03-01T12:00:00+00:00"
OFF = {"reason": "accessnotconfigured", "action": domain.DISABLED_ACTION, "at": STAMP}


@dataclasses.dataclass
class _Probes:
    """The kind's probe: each call's draw scope and config, and what it does (passes by
    default)."""

    world: _World
    scopes: list[upstream_draw.DrawScope] = dataclasses.field(default_factory=list)
    configs: list[Any] = dataclasses.field(default_factory=list)
    limits: list[float | None] = dataclasses.field(default_factory=list)
    private: list[bool] = dataclasses.field(default_factory=list)
    tags: list[str] = dataclasses.field(default_factory=list)
    answer: Callable[[], Awaitable[None]] | None = None
    found: source_probes.Probe = dataclasses.field(
        default_factory=lambda: source_probes.Probe(documents=1)
    )
    now: datetime = NOW

    async def probe(
        self,
        kind: str,
        config: Any,
        credential: Any,
        *,
        items: Any,
        private: bool = False,
        limit_s: Any = None,
    ) -> source_probes.Probe:
        scope = upstream_draw.current()
        assert scope is not None, "a probe draws inside its source's scope"
        self.scopes.append(scope)
        self.configs.append(config)
        self.limits.append(limit_s)
        self.private.append(private)
        self.tags.append(current_query_tag())
        if self.answer is not None:
            await self.answer()
        return self.found

    def probed(self) -> list[str]:
        """The sources probed, by name, in the order their probes started."""
        return [s.credential_id.removeprefix("source:id-") for s in self.scopes]


@pytest.fixture
def probes(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Probes:
    fake = _Probes(world)
    world.sources.clear()
    monkeypatch.setattr(source_probes, "probe", fake.probe)
    monkeypatch.setattr(scheduled_probes, "utc_now", lambda: fake.now)
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 300)

    async def probe_states(
        sources: dict[tuple[str, str, str], str], statuses: Any
    ) -> dict[tuple[str, str, str], dict[str, Any]]:
        out = {}
        for key in sources:
            state = world.states.get(key[2])
            detail = json.loads(state["detail"]) if state else {}
            if detail.get("status") in statuses:
                members = ("status", "blocked", "probe", "slack_config")
                out[key] = {m: detail.get(m) for m in members}
        return out

    monkeypatch.setattr(store, "read_probe_states", probe_states)
    return fake


def _add(world: _World, name: str, detail: dict[str, Any], **source: Any) -> None:
    world.sources.append(_source(name, **source))
    world.states[name] = {"state_value": "", "detail": json.dumps(detail)}


def _failed(**changes: Any) -> dict[str, Any]:
    return {"status": "failed", "error": "http_500", "last_synced_at": STAMP} | changes


def _record(age_s: float, failures: int = 1, status: str = "failed") -> dict[str, Any]:
    at = (NOW - timedelta(seconds=age_s)).isoformat()
    return {"status": status, "at": at, "failures": failures, "reason": "unreachable"}


def _run() -> scheduled_probes.ProbePass:
    return asyncio.run(scheduled_probes.run_once())


def _pass(cursor: str = "") -> str:
    """One supervised pass that resumes from `cursor`: the cursor it leaves."""

    async def one() -> str:
        pass_context.begin(scheduled_probes.WORKER, resume_cursor=cursor)
        try:
            await scheduled_probes.run_once()
            return pass_context.current_cursor()
        finally:
            pass_context.clear()

    return asyncio.run(one())


def _read_from(cursor: str) -> datetime:
    return datetime.fromisoformat(json.loads(cursor)["read_from"])


def _reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many sources each read of the candidates' states asked for, from now on."""
    reads: list[int] = []
    real = store.read_probe_states

    async def counted(sources: Any, statuses: Any) -> Any:
        reads.append(len(sources))
        return await real(sources, statuses)

    monkeypatch.setattr(store, "read_probe_states", counted)
    return reads


def _writes(world: _World, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Each sync state write, from now on."""
    written: list[dict[str, Any]] = []
    real = world.write_state

    async def counted(*args: Any, **kw: Any) -> None:
        written.append(kw["detail"])
        await real(*args, **kw)

    monkeypatch.setattr(store, "write_state", counted)
    return written


def test_only_a_due_failing_source_whose_credential_loom_holds_is_probed(
    world: _World, probes: _Probes
) -> None:
    """Fails when a pass probes a source that is healthy, rate limited, waiting for a
    person, held by governance, in an inactive namespace, read with someone else's
    credential (connected, crawl, assigned, mirrored), or probed less than an interval
    ago; or skips a failed or disabled one."""
    _add(world, "failing", _failed())
    _add(world, "off", {"status": "upstream_disabled", "error": "off", "disabled": OFF})
    _add(world, "healthy", {"status": "ok"})
    _add(world, "limited", {"status": "rate_limited"})
    _add(world, "refused", {"status": "credential_invalid"})
    _add(world, "held", _failed(blocked=["retention_unreadable"]))
    _add(world, "gone", _failed(), namespace="gone-ns")
    world.inactive.add((ORG, "gone-ns"))
    _add(world, "connected", _failed(), credential_mode="connected", owner_subject="ann")
    _add(world, "crawl", _failed(), credential_mode="crawl")
    _add(world, "assigned", _failed(), credential_mode="worker", worker_subject="bot")
    _add(world, "mirrored", _failed(), access=domain.MIRRORED_ACCESS)
    _add(world, "recent", _failed(probe=_record(60)))
    result = _run()
    assert sorted(probes.probed()) == ["failing", "off"]
    assert (result.planned, result.probed, result.failed, result.skipped) == (2, 2, 0, 0)


def test_an_org_that_takes_no_work_is_skipped_and_a_shut_gate_probes_nothing(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add(world, "failing", _failed())
    answers: list[list[str] | None] = [[ORG], None]

    async def refused() -> list[str] | None:
        return answers.pop(0)

    monkeypatch.setattr(org_registry, "work_refused", refused)
    assert _run().planned == 0
    assert _run().planned == 0
    assert probes.probed() == [] and "probe" not in _detail(world, "failing")


def test_the_due_rule_reads_the_interval_on_each_pass(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the schedule is read once, so lowering it waits for a restart."""
    _add(world, "failing", _failed(probe=_record(70)))
    _run()
    assert probes.probed() == []
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 60)
    _run()
    assert probes.probed() == ["failing"]


def test_a_source_whose_turn_holds_its_lease_is_left_alone(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add(world, "failing", _failed())
    before = dict(world.states)
    _busy_turn(monkeypatch)
    result = _run()
    assert probes.probed() == [] and world.states == before
    assert (result.planned, result.probed) == (1, 0)


def _busy_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every turn lease is held by the source's own turn."""

    @contextlib.asynccontextmanager
    async def busy(name: str, **kw: Any) -> AsyncIterator[Any]:
        raise leases.LeaseBusy(name)
        yield

    monkeypatch.setattr(leases, "cluster_lease", busy)


def test_a_lease_refusal_inside_the_probe_is_an_error_not_a_busy_turn(
    world: _World, probes: _Probes
) -> None:
    """Fails when a LeaseBusy the probe or its write raises reads as the source's turn
    holding the lease, so the error is neither reported nor counted."""
    _add(world, "failing", _failed())

    async def refused() -> None:
        raise leases.LeaseBusy("another lease")

    probes.answer = refused
    result = _run()
    assert result.errors == [f"{ORG}/id-failing: LeaseBusy"]
    assert "probe" not in _detail(world, "failing")


def test_a_probe_past_its_bound_records_timeout(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the scheduled bound is not the probe's, or a timeout does not count as a
    failure in a row."""
    _add(world, "failing", _failed(probe=_record(400, failures=1)))

    async def slow(items: Any, config: Any, credential: Any) -> source_probes.Probe:
        await asyncio.sleep(1.0)
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", REAL_PROBE)
    monkeypatch.setitem(source_probes.PROBES, "gdrive", slow)
    monkeypatch.setattr(settings, "source_probe_timeout_s", 0.05)
    result = _run()
    recorded = _detail(world, "failing")["probe"]
    assert (recorded["status"], recorded["failures"], recorded["reason"]) == (
        "timeout",
        2,
        "timeout",
    )
    assert result.failed == 1


def test_an_empty_credential_fails_closed_without_a_probe(world: _World, probes: _Probes) -> None:
    """Fails when a credential that no longer opens is probed as no authentication."""
    _add(world, "failing", _failed(), credential_enc="not-a-sealed-value")
    _run()
    recorded = _detail(world, "failing")["probe"]
    assert (recorded["status"], recorded["reason"], recorded["failures"]) == (
        "failed",
        "credential_invalid",
        1,
    )
    assert probes.probed() == []


def _key(name: str) -> BudgetKey:
    return BudgetKey(ORG, f"source:id-{name}", "gdrive", "default")


async def _raises_unavailable() -> None:
    raise upstream_budget.Unavailable("the store did not answer", operation="acquire")


@pytest.mark.parametrize("how", ["raised", "swallowed", "refused"])
def test_a_probe_that_sent_nothing_is_skipped_and_keeps_the_count(
    world: _World,
    probes: _Probes,
    upstream_budgets: FakeBudgets,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """Fails when a budget store that did not answer, raised or swallowed by a per-item
    handler, or a budget refusal the client words as unreachable, counts as an upstream
    failure or reads ok; or when a skip after a skip leaves the earlier one's time, so
    every pass probes the source again."""
    _add(world, "failing", _failed(probe=_record(400, failures=2)))

    async def draws() -> None:
        if how == "raised":
            await _raises_unavailable()
        try:
            await upstream_draw.draw()
        except upstream_budget.Unavailable:
            if how == "refused":
                raise
        except upstream_draw.BudgetDenied:
            # As a client words its rate limit and the probe its error.
            raise source_probes.SourceUnreachable("the source limited the requests") from None

    if how == "refused":
        upstream_budgets.rows[_key("failing")] = dataclasses.replace(
            gcra.EMPTY, paused_until=upstream_budgets.now + 120
        )
    else:
        upstream_budgets.down = True
    probes.answer = draws
    result = _run()
    recorded = _detail(world, "failing")["probe"]
    reason = "rate_limited" if how == "refused" else "budget_unavailable"
    assert (recorded["status"], recorded["reason"], recorded["failures"]) == (
        "skipped",
        reason,
        2,
    )
    assert result.skipped == 1 and result.failed == 0
    written = _writes(world, monkeypatch)
    probes.now = NOW + timedelta(seconds=400)
    _run()
    [again] = [w["probe"] for w in written]
    assert (again["status"], again["at"], again["failures"]) == (
        "skipped",
        probes.now.isoformat(),
        2,
    )
    probes.now = NOW + timedelta(seconds=460)
    _run()
    assert len(probes.probed()) == 2 and len(written) == 1


def test_the_probe_draws_on_its_source_s_own_budget(world: _World, probes: _Probes) -> None:
    """Fails when a scheduled probe draws outside the sync class, under another principal,
    on an empty connection's key, or without the scheduled bound."""
    _add(world, "failing", _failed())
    _run()
    [scope] = probes.scopes
    assert (scope.org, scope.cls, scope.principal, scope.upstream) == (
        ORG,
        "sync",
        "probe",
        "gdrive",
    )
    assert scope.credential_id == "source:id-failing"
    assert probes.limits == [settings.source_probe_timeout_s]
    assert probes.private == [False]
    assert probes.tags == [f"worker.{scheduled_probes.WORKER}"]


def test_a_source_of_private_channels_is_probed_as_one(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a scheduled probe of a source that reads private channels checks them as
    public ones, as the check of that source does not."""
    monkeypatch.setattr(domain, "private_slack", lambda src: src.name == "private")
    _add(world, "private", _failed())
    _run()
    assert probes.private == [True]


def test_a_slack_probe_checks_the_config_copy_the_candidate_read_answered(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a Slack source's scheduled probe reads its whole sync state before its
    write, a second read of that state, rather than taking the config copy the candidate
    read answered, which stands for the members the source's row lost."""
    copy = {"backfill_days": 7, "team_id": "T0001"}
    world.sources.append(dataclasses.replace(_source("chat", config={}), kind="slack"))
    world.states["chat"] = {"state_value": "", "detail": json.dumps(_failed(slack_config=copy))}
    reads: list[str] = []
    real = store.read_states

    async def counted(org: str, ns: str, names: dict[str, str], **kw: Any) -> Any:
        reads.extend(names)
        return await real(org, ns, names, **kw)

    monkeypatch.setattr(store, "read_states", counted)
    assert _run().probed == 1
    assert probes.configs == [copy]
    # The write's read under the sources lease, and no other.
    assert reads == ["chat"]
    assert _detail(world, "chat")["probe"]["status"] == "ok"


def test_a_passing_probe_releases_a_disabled_source_in_one_write(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a passing probe of a source whose upstream API was turned off leaves the
    disabled words, records no plain sync request, takes more than one write, or leaves
    the next pass skipping the source."""
    world.sources.append(_source())
    _turned_off(world)
    assert _skipped(world)
    written = _writes(world, monkeypatch)
    result = _run()
    assert result.probed == 1 and len(written) == 1
    released = _detail(world)
    assert (released["status"], released["error"]) == ("", "")
    assert "disabled" not in released
    assert released["probe"] == {"status": "ok", "at": STAMP, "failures": 0, "reason": ""}
    assert released["requested_at"] and released["full"] is False
    _upstream_back(world)
    assert not _skipped(world)
    assert _detail(world)["status"] == "ok"


def test_a_passing_probe_s_release_sends_the_source_s_recovery(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the turn that meets the API turned off, or the passing probe that
    releases the source, sends no state notice or more than one."""
    notices: list[tuple[str, str]] = []

    async def announce(changes: Any, **_: Any) -> bool:
        notices.extend((c["previous_state"], c["source_state"]) for _, c in changes)
        return True

    monkeypatch.setattr(source_state_notices.webhooks, "announce", announce)
    world.sources.append(_source())
    _turned_off(world)
    assert notices == [("ok", "upstream_disabled")]
    assert _run().probed == 1
    assert notices == [("ok", "upstream_disabled"), ("upstream_disabled", "ok")]
    assert _detail(world)["notified"]["state"] == "ok"


def test_a_passing_probe_keeps_the_request_already_waiting(world: _World, probes: _Probes) -> None:
    """Fails when a release narrows or restamps a waiting full request with its retry
    classes, rather than clearing only an empty turn's hold."""
    waiting = {
        "requested_at": "2026-03-01T10:00:00.000001+00:00",
        "full": True,
        "retry_classes": ["dependency"],
        "request_idle_at": "2026-03-01T10:01:00+00:00",
    }
    _add(world, "off", {"status": "upstream_disabled", "error": "off", "disabled": OFF} | waiting)
    _run()
    released = _detail(world, "off")
    assert released["status"] == "" and "disabled" not in released
    assert (released["requested_at"], released["full"], released["retry_classes"]) == (
        waiting["requested_at"],
        True,
        ["dependency"],
    )
    assert released["request_idle_at"] == ""


def test_a_passing_probe_of_a_failed_source_records_itself_alone(
    world: _World, probes: _Probes
) -> None:
    # Its failure's notice was sent, so the probe's write has no notice to record either.
    sent = {"state": "failed", "at": STAMP, "sent": {}}
    before = _failed(probe=_record(400, failures=4), notified=sent)
    _add(world, "failing", before)
    _run()
    ok = {"status": "ok", "at": STAMP, "failures": 0, "reason": ""}
    assert _detail(world, "failing") == before | {"probe": ok}


@pytest.mark.parametrize("raised", [True, False])
def test_a_probe_that_meets_the_api_still_off_says_so(
    world: _World, probes: _Probes, raised: bool
) -> None:
    """Fails when an upstream that answers its API is still off, through the probe's error
    or an item's own handler, reads as a refused credential or a pass, or releases the
    source."""
    off = {"status": "upstream_disabled", "error": "off", "disabled": OFF}
    _add(world, "off", off)

    async def still_off() -> None:
        _vendor.note_disabled("accessnotconfigured")
        if raised:
            raise source_probes.CredentialRefused("forbidden")

    probes.answer = still_off
    _run()
    recorded = _detail(world, "off")
    assert recorded["probe"] == {
        "status": "failed",
        "at": STAMP,
        "failures": 1,
        "reason": "upstream_disabled",
    }
    assert {k: recorded[k] for k in off} == off


@pytest.mark.parametrize(
    ("error", "status", "reason"),
    [
        (source_probes.CredentialRefused("refused"), "failed", "credential_refused"),
        # A read the source's options need, lost since: refused for that source.
        (source_probes.PermissionMissing("lacks a read"), "failed", "credential_refused"),
        (source_probes.SourceUnreachable("down"), "failed", "unreachable"),
    ],
)
def test_an_upstream_failure_counts_one_more(
    world: _World, probes: _Probes, error: Exception, status: str, reason: str
) -> None:
    _add(world, "failing", _failed(probe=_record(400, failures=2)))

    async def fails() -> None:
        raise error

    probes.answer = fails
    result = _run()
    recorded = _detail(world, "failing")["probe"]
    assert (recorded["status"], recorded["reason"], recorded["failures"]) == (status, reason, 3)
    assert result.failed == 1


@pytest.mark.parametrize(
    ("error", "status", "reason"),
    [
        (source_probes.SourceTimedOut("slow"), "timeout", "timeout"),
        (source_probes.CredentialRefused("refused"), "failed", "credential_refused"),
        (source_probes.SourceUnreachable("limited"), "skipped", "rate_limited"),
    ],
)
def test_a_throttle_explains_only_a_failure_nothing_else_does(
    world: _World, probes: _Probes, error: Exception, status: str, reason: str
) -> None:
    """Fails when the pause an upstream's throttle left on the probe's scope turns a
    timeout or a refused credential into a skip, or counts an unexplained failure after
    the throttle as the upstream's."""
    _add(world, "failing", _failed(probe=_record(400, failures=2)))

    async def throttled() -> None:
        scope = upstream_draw.current()
        assert scope is not None
        scope.note_pause(NOW + timedelta(seconds=30))
        raise error

    probes.answer = throttled
    _run()
    recorded = _detail(world, "failing")["probe"]
    assert (recorded["status"], recorded["reason"]) == (status, reason)


def test_a_store_that_does_not_know_a_person_the_source_reads_fails_the_probe(
    world: _World, probes: _Probes
) -> None:
    """Fails when a probe that found a person the store does not know reads ok and
    releases a disabled source, which a check of the same source answers unreachable."""
    off = {"status": "upstream_disabled", "error": "off", "disabled": OFF}
    _add(world, "off", off)
    probes.found = source_probes.Probe(documents=1, unknown_user=0)
    result = _run()
    recorded = _detail(world, "off")
    assert recorded["probe"] == {
        "status": "failed",
        "at": STAMP,
        "failures": 1,
        "reason": "unknown_user",
    }
    assert {k: recorded[k] for k in off} == off
    assert result.failed == 1
    shown = record_of(recorded["probe"])
    assert shown is not None and shown.reason == "unknown_user"


@pytest.mark.parametrize(
    ("found", "reason"),
    [
        (
            source_probes.Probe(documents=1, users_scope="user:read:list_users:admin"),
            "credential_refused",
        ),
        (source_probes.Probe(documents=1, over_bound=10), "unreachable"),
    ],
)
def test_an_account_its_credential_cannot_list_or_over_the_bound_fails_the_probe(
    world: _World, probes: _Probes, found: source_probes.Probe, reason: str
) -> None:
    """Fails when a probe of an account source whose credential cannot list its users, or
    whose account grew past the user bound, reads ok while a check answers it unreachable
    and every turn ends on it."""
    _add(world, "failing", _failed())
    probes.found = found
    result = _run()
    recorded = _detail(world, "failing")["probe"]
    assert (recorded["status"], recorded["reason"], recorded["failures"]) == ("failed", reason, 1)
    assert result.failed == 1


def test_two_passes_that_overlap_record_one_probe_of_the_interval(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass that read a source as due records its probe over the record an
    overlapping pass wrote since, so one interval counts two failures."""
    _add(world, "failing", _failed(probe=_record(400, failures=2)))
    other = _record(0, failures=3)

    async def other_pass_recorded() -> None:
        state = world.states["failing"]
        state["detail"] = json.dumps(json.loads(state["detail"]) | {"probe": other})
        raise source_probes.SourceUnreachable("down")

    probes.answer = other_pass_recorded
    written = _writes(world, monkeypatch)
    _run()
    assert _detail(world, "failing")["probe"] == other and written == []


def test_a_failure_after_a_turn_that_ended_ok_counts_from_one(
    world: _World, probes: _Probes
) -> None:
    """Fails when a probe adds to the failures in a row of a run that a turn ending ok
    closed, since a turn that ends ok keeps the probe record."""
    recovered = (NOW - timedelta(seconds=600)).isoformat()
    _add(world, "failing", _failed(probe=_record(4000, failures=2), last_ok_at=recovered))

    async def fails() -> None:
        raise source_probes.SourceUnreachable("down")

    probes.answer = fails
    _run()
    assert _detail(world, "failing")["probe"]["failures"] == 1


def test_a_pass_reads_the_candidates_only_once_a_source_can_be_due(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pass reads the sources' states while none can be due yet, or waits
    past the oldest candidate's record or, with none, past an interval after the last
    read; or when the wait does not follow the live interval."""
    reads = _reads(monkeypatch)
    _add(world, "healthy", {"status": "ok"})
    cursor = _pass()
    assert reads == [1] and _read_from(cursor) == NOW
    # A source that fails meanwhile is found by the next read an interval on.
    _add(world, "failing", _failed())
    probes.now = NOW + timedelta(seconds=269)
    cursor = _pass(cursor)
    assert reads == [1] and probes.probed() == []
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 60)
    cursor = _pass(cursor)
    assert reads == [1, 2] and probes.probed() == ["failing"]
    assert _read_from(cursor) == probes.now
    # The next read waits for the oldest record among the candidates, one not yet due
    # included.
    monkeypatch.setattr(settings, "source_probe_interval_seconds", 300)
    _add(world, "recent", _failed(probe=_record(-400)))
    probes.now = NOW + timedelta(seconds=538)
    cursor = _pass(cursor)
    assert len(reads) == 2
    probes.now = NOW + timedelta(seconds=539)
    cursor = _pass(cursor)
    assert len(reads) == 3 and probes.probed() == ["failing", "failing"]
    assert _read_from(cursor) == NOW + timedelta(seconds=400)


def test_a_record_dated_ahead_of_the_clock_holds_no_read_back(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record dated ahead of this replica's clock, the only candidate, sets
    the next read past the pass's end, so a source that fails meanwhile waits that skew."""
    reads = _reads(monkeypatch)
    _add(world, "ahead", _failed(probe=_record(-1000)))
    cursor = _pass()
    assert reads == [1] and probes.probed() == [] and _read_from(cursor) == NOW
    _add(world, "failing", _failed())
    probes.now = NOW + timedelta(seconds=270)
    cursor = _pass(cursor)
    assert reads == [1, 2] and probes.probed() == ["failing"]
    assert _read_from(cursor) == probes.now


def test_a_source_a_pass_did_not_probe_has_the_next_pass_read_again(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a due source a pass left, past its last start, waits for an interval
    rather than the next pass."""
    reads = _reads(monkeypatch)
    _add(world, "failing", _failed())
    monkeypatch.setattr(scheduled_probes, "PROBE_STARTS_S", 0.0)
    cursor = _pass()
    assert probes.probed() == [] and reads == [1]
    monkeypatch.setattr(scheduled_probes, "PROBE_STARTS_S", 45.0)
    probes.now = NOW + timedelta(seconds=60)
    _pass(cursor)
    assert probes.probed() == ["failing"] and reads == [1, 1]


@pytest.mark.parametrize("met", ["error", "busy"])
def test_a_probe_that_met_an_error_or_a_running_turn_waits_an_interval(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch, met: str
) -> None:
    """Fails when a source whose probe met an error of Loom's own, or its turn holding the
    lease, keeps the cursor due, so every pass a minute apart reads the candidates and
    calls the upstream again."""
    reads = _reads(monkeypatch)
    _add(world, "failing", _failed())
    if met == "error":

        async def bug() -> None:
            raise KeyError("a bug")

        probes.answer = bug
    else:
        _busy_turn(monkeypatch)
    cursor = _pass()
    called = len(probes.scopes)
    assert reads == [1] and _read_from(cursor) == NOW
    probes.now = NOW + timedelta(seconds=60)
    cursor = _pass(cursor)
    assert reads == [1] and len(probes.scopes) == called
    probes.now = NOW + timedelta(seconds=270)
    _pass(cursor)
    assert reads == [1, 1]


def test_a_turn_that_ended_the_failure_during_the_probe_wins(
    world: _World, probes: _Probes
) -> None:
    """Fails when the probe's write lands over a state a turn moved out of failing since
    the pass read it."""
    _add(world, "off", {"status": "upstream_disabled", "error": "off", "disabled": OFF})
    healthy = {"status": "ok", "last_synced_at": STAMP}

    async def turn_ends() -> None:
        world.states["off"] = {"state_value": "", "detail": json.dumps(healthy)}

    probes.answer = turn_ends
    _run()
    assert _detail(world, "off") == healthy


def test_a_pass_probes_its_bound_oldest_record_first_and_few_at_once(
    world: _World, probes: _Probes
) -> None:
    """Fails when a pass probes past `PROBES_PER_PASS`, lets a newer record go before an
    older one or a never-probed source, or runs more than `PROBES_AT_ONCE` at a time."""
    for i in range(250):
        probe = None if i < 20 else _record(400 + i)
        _add(world, f"s{i:03d}", _failed(probe=probe) if probe else _failed())
    running = most = 0

    async def counted() -> None:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1

    probes.answer = counted
    result = _run()
    oldest = [f"s{i:03d}" for i in range(20)] + [f"s{i:03d}" for i in range(249, 69, -1)]
    assert sorted(probes.probed()) == sorted(oldest)
    assert (result.planned, result.probed, result.left) == (250, 200, 50)
    assert 1 < most <= scheduled_probes.PROBES_AT_ONCE


def test_no_probe_starts_past_the_pass_s_last_start(
    world: _World, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add(world, "a", _failed())
    _add(world, "b", _failed())
    monkeypatch.setattr(scheduled_probes, "PROBE_STARTS_S", 0.0)
    result = _run()
    assert probes.probed() == [] and (result.planned, result.left) == (2, 2)


def test_an_error_of_loom_s_own_is_reported_and_recorded_as_nothing(
    world: _World, probes: _Probes
) -> None:
    """Fails when one probe's bug stops the others, or is recorded as the upstream's
    failure."""
    _add(world, "a", _failed())
    _add(world, "b", _failed())
    before = _detail(world, "a")

    async def bug() -> None:
        scope = upstream_draw.current()
        if scope is not None and scope.credential_id == "source:id-a":
            raise KeyError("a bug")

    probes.answer = bug
    result = _run()
    assert result.errors == [f"{ORG}/id-a: KeyError"]
    assert _detail(world, "a") == before
    assert _detail(world, "b")["probe"]["status"] == "ok"


@pytest.mark.parametrize("timeout", [120.0, float(source_probe_timeout_cap_s())])
def test_a_probe_started_at_the_last_start_ends_within_the_pass_deadline(
    monkeypatch: pytest.MonkeyPatch, timeout: float
) -> None:
    """Fails when the pass deadline leaves a probe started at the last start less than the
    probe timeout, whatever value a runtime update gives it."""
    monkeypatch.setattr(settings, "source_probe_timeout_s", timeout)
    deadline = registry.pass_deadline_seconds(scheduled_probes.WORKER)
    assert deadline >= scheduled_probes.PROBE_STARTS_S + timeout
