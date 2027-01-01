"""Mirror readiness: per-item paths serve only while the mirrored sources switch is on and
every prerequisite holds, evaluated where the switch is read, one evaluation at a time, and
kept for a short TTL, so a replica turns green soon after the fleet mark with no restart."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from server.core import settings_overrides
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.refusals import REFUSALS_BY_REASON
from server.insights.app import settings_changes
from server.knowledge.app import mirror_readiness
from server.knowledge.app.mirror_readiness import State
from server.operations import per_item_sinks


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def runs() -> dict[str, int]:
    """How many times each prerequisite of `held` was checked."""
    return dict.fromkeys(mirror_readiness.REQUIRED, 0)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch, runs: dict[str, int]) -> dict[str, bool | None]:
    """Each required prerequisite answers what the test sets here; all hold to start."""
    answers: dict[str, bool | None] = dict.fromkeys(mirror_readiness.REQUIRED, True)

    def check(name: str) -> mirror_readiness.Check:
        async def _check() -> bool | None:
            runs[name] += 1
            await asyncio.sleep(0)  # a caller that arrives meanwhile finds it running
            return answers[name]

        return _check

    registered = {
        name: mirror_readiness.Prerequisite(name, f"{name} holds", check(name))
        for name in mirror_readiness.REQUIRED
    }
    monkeypatch.setattr(mirror_readiness, "_registered", registered)
    return answers


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(mirror_readiness, "time", SimpleNamespace(monotonic=c.monotonic))
    return c


@pytest.fixture(autouse=True)
def _none_kept() -> Iterator[None]:
    """Unlike the rest of the suite, each test here starts with no answer kept and no
    evaluation in flight."""
    mirror_readiness._kept, mirror_readiness._evaluating = (0.0, False), None
    yield
    mirror_readiness._evaluating = None


@pytest.fixture
def stored_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A settings change reads no stored override, so it reaches the field's own check."""

    async def refresh(*, ch: object = None) -> dict[str, object]:
        return {}

    monkeypatch.setattr(settings_overrides, "refresh", refresh)


@pytest.fixture
def switch_on(settings_override) -> None:
    settings_override(knowledge_mirrored_sources_enabled=True)


@pytest.mark.usefixtures("switch_on")
async def test_fleet_mark_turning_true_turns_serving_green_in_the_same_process(
    held: dict[str, bool | None], clock: _Clock
) -> None:
    held["fleet_mark"] = False
    assert await mirror_readiness.serving() is False
    held["fleet_mark"] = True
    # Within the TTL the kept answer stands.
    clock.now += mirror_readiness.MIRROR_READINESS_TTL_S - 1
    assert await mirror_readiness.serving() is False
    clock.now += 2
    assert await mirror_readiness.serving() is True
    assert mirror_readiness.serving_now() is True


@pytest.mark.usefixtures("switch_on")
async def test_the_next_evaluation_starts_before_the_kept_answer_expires(
    held: dict[str, bool | None], runs: dict[str, int], clock: _Clock
) -> None:
    """A call within a check's bound of the expiry reads the kept answer and starts the
    next evaluation, which a later call finds done: no call waits while traffic flows."""
    held["fleet_mark"] = False
    assert await mirror_readiness.serving() is False
    held["fleet_mark"] = True
    clock.now += mirror_readiness.MIRROR_READINESS_TTL_S - 1
    assert await mirror_readiness.serving() is False
    running = mirror_readiness._evaluating
    assert running is not None
    await running
    assert await mirror_readiness.serving() is True
    assert runs["fleet_mark"] == 2


@pytest.mark.usefixtures("switch_on")
async def test_concurrent_callers_share_one_evaluation(
    held: dict[str, bool | None], runs: dict[str, int], clock: _Clock
) -> None:
    answers = await asyncio.gather(*(mirror_readiness.serving() for _ in range(20)))
    assert answers == [True] * 20
    assert set(runs.values()) == {1}
    clock.now += mirror_readiness.MIRROR_READINESS_TTL_S
    await asyncio.gather(*(mirror_readiness.serving() for _ in range(20)))
    assert set(runs.values()) == {2}


@pytest.mark.usefixtures("switch_on")
async def test_a_cancelled_caller_leaves_the_evaluation_to_the_others(
    held: dict[str, bool | None], runs: dict[str, int], clock: _Clock
) -> None:
    first = asyncio.ensure_future(mirror_readiness.serving())
    await asyncio.sleep(0)
    first.cancel()
    assert await mirror_readiness.serving() is True
    assert set(runs.values()) == {1}


@pytest.mark.usefixtures("switch_on")
async def test_a_check_that_raises_reads_unknown_and_serves_nothing(
    held: dict[str, bool | None], clock: _Clock
) -> None:
    async def boom() -> bool:
        raise RuntimeError("unreadable")

    mirror_readiness.register("fleet_mark", "every replica runs this release", boom)
    readiness = await mirror_readiness.state()
    assert readiness.state is State.UNKNOWN
    assert readiness.not_green == ("fleet_mark",)
    assert await mirror_readiness.serving() is False


@pytest.mark.usefixtures("switch_on")
async def test_a_check_past_its_timeout_reads_unknown(
    held: dict[str, bool | None], settings_override
) -> None:
    settings_override(readiness_check_timeout_s=0.01)

    async def slow() -> bool:
        await asyncio.sleep(5)
        return True

    mirror_readiness.register("census_complete", "every op is counted", slow)
    readiness = await mirror_readiness.state()
    assert readiness.state is State.UNKNOWN
    assert readiness.not_green == ("census_complete",)


async def test_unknown_wins_over_red(held: dict[str, bool | None]) -> None:
    held["sinks_checked"] = False
    held["fleet_mark"] = None
    readiness = await mirror_readiness.state()
    assert readiness.state is State.UNKNOWN
    assert set(readiness.not_green) == {"sinks_checked", "fleet_mark"}


async def test_a_required_prerequisite_nobody_registered_reads_red(
    held: dict[str, bool | None],
) -> None:
    del mirror_readiness._registered["write_attribution"]
    readiness = await mirror_readiness.state()
    assert readiness.state is State.RED
    assert readiness.not_green == ("write_attribution",)


async def test_a_registered_prerequisite_outside_the_required_ones_counts(
    held: dict[str, bool | None],
) -> None:
    async def no() -> bool:
        return False

    mirror_readiness.register("extra_check", "an added prerequisite", no)
    readiness = await mirror_readiness.state()
    assert readiness.state is State.RED
    assert readiness.prerequisites[-1].name == "extra_check"


@pytest.mark.usefixtures("switch_on")
async def test_a_refresh_is_kept_as_the_answer_serving_gives(
    held: dict[str, bool | None], clock: _Clock
) -> None:
    """Fails when a check that evaluates readiness itself leaves the kept answer as it
    was, so a reader later in the same call reads the opposite of what the check found."""
    held["fleet_mark"] = False
    assert await mirror_readiness.serving() is False
    held["fleet_mark"] = True
    assert (await mirror_readiness.refresh()).state is State.GREEN
    assert mirror_readiness.serving_now() is True
    # Kept for the TTL from the refresh, as an answer `serving()` evaluated.
    held["fleet_mark"] = False
    clock.now += mirror_readiness.MIRROR_READINESS_TTL_S - 1
    assert await mirror_readiness.serving() is True


@pytest.mark.usefixtures("switch_on")
async def test_serving_now_is_false_before_the_first_evaluation(
    held: dict[str, bool | None], clock: _Clock
) -> None:
    assert mirror_readiness.serving_now() is False
    assert await mirror_readiness.serving() is True
    assert mirror_readiness.serving_now() is True


async def test_the_switch_off_serves_nothing_and_evaluates_nothing(
    held: dict[str, bool | None], clock: _Clock, settings_override
) -> None:
    settings_override(knowledge_mirrored_sources_enabled=False)
    assert await mirror_readiness.serving() is False
    assert mirror_readiness._kept == (0.0, False)
    assert mirror_readiness.why_off() == "knowledge_mirrored_sources_enabled is off"


@pytest.mark.usefixtures("switch_on")
async def test_why_off_names_readiness_while_the_switch_is_on() -> None:
    assert "mirror readiness is not green" in mirror_readiness.why_off()


async def test_describe_names_what_is_not_green_and_the_restart_step(
    held: dict[str, bool | None], settings_override
) -> None:
    settings_override(knowledge_mirrored_sources_enabled=False)
    held["fleet_mark"] = False
    held["census_complete"] = None
    line = mirror_readiness.describe(await mirror_readiness.state())
    assert line.startswith("unknown: census_complete unread, fleet_mark not green")
    # With the switch off the previous release serves no mirrored source either.
    assert mirror_readiness.ROLLING_WINDOW not in line
    assert "per-item paths stay off" in line
    assert line.endswith(
        "LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED is off, and " + mirror_readiness.RESTART_LINE
    )


@pytest.mark.usefixtures("switch_on")
@pytest.mark.parametrize(("fleet", "rolling"), [(False, True), (None, False)])
async def test_describe_names_the_rolling_window_only_while_the_fleet_mark_is_red(
    held: dict[str, bool | None], fleet: bool | None, rolling: bool
) -> None:
    """A fleet that could not be read shows no roll."""
    held["fleet_mark"] = fleet
    line = mirror_readiness.describe(await mirror_readiness.state())
    assert (mirror_readiness.ROLLING_WINDOW in line) is rolling


@pytest.mark.usefixtures("switch_on")
async def test_describe_green_with_the_switch_on(held: dict[str, bool | None]) -> None:
    line = mirror_readiness.describe(await mirror_readiness.state())
    assert line == (
        "green: every prerequisite holds; LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED is on"
    )


async def test_describe_green_with_the_switch_off_names_the_step_alone(
    held: dict[str, bool | None], settings_override
) -> None:
    """Readiness already holds, so the line waits for nothing."""
    settings_override(knowledge_mirrored_sources_enabled=False)
    line = mirror_readiness.describe(await mirror_readiness.state())
    assert line == (
        "green: every prerequisite holds; LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED is off: "
        "set LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED and restart"
    )


async def test_a_switch_write_while_red_is_refused_naming_what_is_not_green(
    held: dict[str, bool | None],
) -> None:
    held["fleet_mark"] = False
    held["sessions_checked"] = False
    with pytest.raises(PreconditionFailedError) as caught:
        await settings_changes.change(
            mirror_readiness.SWITCH,
            True,
            actor="cli:ops",
            ch=object(),  # type: ignore[arg-type]
        )
    e = caught.value
    assert e.status_code == 409
    assert e.extra["reason"] == "mirror_readiness_red"
    assert e.extra["setting"] == "knowledge_mirrored_sources_enabled"
    assert e.extra["red"] == ["sessions_checked", "fleet_mark"]
    assert "sessions_checked, fleet_mark" in e.message
    assert e.message.endswith(mirror_readiness.RESTART_LINE)
    assert REFUSALS_BY_REASON["mirror_readiness_red"].status == 409


@pytest.mark.usefixtures("stored_nothing")
async def test_a_switch_write_while_green_meets_the_restart_refusal(
    held: dict[str, bool | None],
) -> None:
    with pytest.raises(ValidationError, match="read once at startup") as caught:
        await settings_changes.change(
            mirror_readiness.SWITCH,
            True,
            actor="cli:ops",
            ch=object(),  # type: ignore[arg-type]
        )
    assert caught.value.status_code == 422


@pytest.mark.usefixtures("stored_nothing")
@pytest.mark.parametrize(
    ("value", "clear"), [(False, False), ("false", False), (None, True), ("maybe", False)]
)
async def test_a_switch_write_that_does_not_turn_it_on_waits_for_no_readiness(
    held: dict[str, bool | None], value: object, clear: bool
) -> None:
    """Turning the switch off, clearing it or sending what it does not take never waits for
    readiness: the write meets the settings' own refusals, red or not."""
    held["fleet_mark"] = False
    with pytest.raises(ValidationError, match="read once at startup|has no override"):
        await settings_changes.change(
            mirror_readiness.SWITCH,
            value,
            clear=clear,
            actor="cli:ops",
            ch=object(),  # type: ignore[arg-type]
        )


async def test_a_switch_write_as_text_is_refused_while_red(
    held: dict[str, bool | None],
) -> None:
    """The CLI sends the environment's text, which turns the switch on as `true` does."""
    held["fleet_mark"] = False
    with pytest.raises(PreconditionFailedError):
        await mirror_readiness.refuse_switch_write("true", clear=False)


async def test_the_built_in_checks_of_this_build() -> None:
    assert await mirror_readiness._census_complete() is True
    assert await mirror_readiness._sinks_checked() is True
    assert await mirror_readiness._sessions_checked() is True
    assert set(mirror_readiness.REQUIRED) <= set(mirror_readiness._registered)


def test_a_census_naming_a_store_this_build_lacks_reads_red() -> None:
    gone = per_item_sinks.Store("gone", "kept nothing", "server.llm.cache:CachedLLMClient._gone")
    assert mirror_readiness.present(per_item_sinks.SINKS) is True
    assert mirror_readiness.present((*per_item_sinks.SINKS, gone)) is False
    missing = per_item_sinks.Store("gone", "kept nothing", "server.no_such_module:f")
    assert mirror_readiness.present((missing,)) is False


async def test_a_session_op_that_is_not_session_content_reads_red(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client keeps no session rule for an op it may send without protection, so the
    rule would keep nothing of that op's turns from a conversation's other readers."""
    ops = {**per_item_sinks.SESSION_OPS, "knowledge.upsert": "a document"}
    monkeypatch.setattr(per_item_sinks, "SESSION_OPS", ops)
    assert await mirror_readiness._sessions_checked() is False
    monkeypatch.setattr(per_item_sinks, "SESSION_OPS", {"no.such_op": "nothing"})
    assert await mirror_readiness._sessions_checked() is False


@pytest.mark.parametrize(("fleet", "expected"), [(True, True), (False, False), (None, None)])
async def test_the_fleet_mark_reads_the_per_item_migration_and_an_unread_fleet_as_unknown(
    monkeypatch: pytest.MonkeyPatch, fleet: bool | None, expected: bool | None
) -> None:
    from server.core import instances
    from server.core.label_scope import PER_ITEM_MIGRATION

    asked: list[int] = []

    async def fleet_state_cached(migration: int) -> bool | None:
        asked.append(migration)
        return fleet

    monkeypatch.setattr(instances, "fleet_state_cached", fleet_state_cached)
    assert await mirror_readiness._fleet_mark() is expected
    assert asked == [PER_ITEM_MIGRATION]
    result = await mirror_readiness._run("fleet_mark")
    assert result.state is {True: State.GREEN, False: State.RED, None: State.UNKNOWN}[fleet]


@pytest.mark.parametrize("ready", [True, False])
async def test_write_attribution_reads_whether_every_replica_attributes_per_item_writes(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    from server.memory.app import labels

    async def per_item_ready() -> bool:
        return ready

    monkeypatch.setattr(labels, "per_item_ready", per_item_ready)
    assert await mirror_readiness._write_attribution() is ready
    result = await mirror_readiness._run("write_attribution")
    assert result.state is (State.GREEN if ready else State.RED)


async def test_write_attribution_that_cannot_read_reads_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import labels

    async def per_item_ready() -> bool:
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(labels, "per_item_ready", per_item_ready)
    assert (await mirror_readiness._run("write_attribution")).state is State.UNKNOWN


@pytest.mark.parametrize(("switch", "level"), [(True, logging.WARNING), (False, logging.INFO)])
async def test_startup_logs_readiness_and_decides_nothing(
    held: dict[str, bool | None],
    settings_override,
    caplog: pytest.LogCaptureFixture,
    switch: bool,
    level: int,
) -> None:
    from server import boot

    settings_override(knowledge_mirrored_sources_enabled=switch)
    held["fleet_mark"] = False
    with caplog.at_level(logging.INFO, logger="server.boot"):
        await boot.log_mirror_readiness()
    (record,) = [r for r in caplog.records if r.getMessage().startswith("mirror readiness")]
    assert record.levelno == level
    assert "fleet_mark not green" in record.getMessage()
    assert mirror_readiness._kept == (0.0, False)
