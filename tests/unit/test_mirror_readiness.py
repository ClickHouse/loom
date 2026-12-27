"""Mirror readiness: per-item paths serve only while the mirrored sources switch is on and
every prerequisite holds, evaluated where the switch is read and kept for a short TTL, so a
replica turns green within it of the fleet mark with no restart."""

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


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool | None]:
    """Each required prerequisite answers what the test sets here; all hold to start."""
    answers: dict[str, bool | None] = dict.fromkeys(mirror_readiness.REQUIRED, True)

    def check(name: str) -> mirror_readiness.Check:
        async def _check() -> bool | None:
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
    """Unlike the rest of the suite, each test here starts with no answer kept."""
    mirror_readiness._kept = (0.0, False)
    yield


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
    assert mirror_readiness.ROLLING_WINDOW in line
    assert "per-item paths stay off" in line
    assert line.endswith(
        "LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED is off: " + mirror_readiness.RESTART_LINE
    )


@pytest.mark.usefixtures("switch_on")
async def test_describe_green_with_the_switch_on(held: dict[str, bool | None]) -> None:
    line = mirror_readiness.describe(await mirror_readiness.state())
    assert line == (
        "green: every prerequisite holds; LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED is on"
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


async def test_a_switch_write_while_green_meets_the_restart_refusal(
    held: dict[str, bool | None],
) -> None:
    await mirror_readiness.refuse_switch_write()
    with pytest.raises(ValidationError, match="read once at startup"):
        settings_overrides.check_field(mirror_readiness.SWITCH, True)


async def test_the_built_in_checks_of_this_build() -> None:
    assert await mirror_readiness._census_complete() is True
    assert await mirror_readiness._sinks_checked() is True
    assert await mirror_readiness._sessions_checked() is True
    assert set(mirror_readiness.REQUIRED) <= set(mirror_readiness._registered)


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
