"""`loom upgrade soak-record | check | window` (`server/cli/upgrade_check.py`): the soak span
a staging record shows, what the check refuses (the floor, a downgrade, a group with no
restorable backup from the last 24 hours, a soak shorter than its period or written on this
deployment) and the compatibility window during and after a roll."""

from __future__ import annotations

import argparse
import asyncio
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli import upgrade_check as uc
from server.core.backup_groups import GROUPS, HeadRow, RestorableSet, restorable_set
from server.core.backup_points import RESTORABLE_SQL

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
RUNNING = "26.8.66.20"
TARGET = "26.9.2.7"
HEAD = 356
ROOT = Path(__file__).resolve().parents[2]


def _seen(version: str, uptime: timedelta, replicas: int = 2) -> list[uc.ReplicaSeen]:
    return [
        uc.ReplicaSeen(replica=f"{i:012x}", version=version, uptime_s=int(uptime.total_seconds()))
        for i in range(replicas)
    ]


def _hourly(version: str, days: float, *, end: datetime = NOW) -> list[uc.SoakObservation]:
    """Hourly observations of `version` over the `days` before `end`, the replicas started
    at its first."""
    hours = int(days * 24)
    return [
        uc.SoakObservation(
            observed_at=end - timedelta(hours=h),
            replicas=_seen(version, timedelta(hours=hours - h)),
        )
        for h in range(hours, -1, -1)
    ]


def _record(observations: list[uc.SoakObservation], deployment: str = "staging-1") -> uc.SoakRecord:
    return uc.SoakRecord(deployment=deployment, observations=observations)


def _restorable(
    ages: dict[str, timedelta | None], *, heads: dict[str, int] | None = None
) -> RestorableSet:
    """The restorable set of one completed backup per group `ages` names, `None` for a
    group whose only row failed; at `HEAD` unless `heads` names another."""
    now = NOW.replace(tzinfo=None)
    rows = []
    for group, age in ages.items():
        point = now - (age or timedelta(hours=1))
        rows.append(
            HeadRow(
                table_group=group,  # type: ignore[arg-type]
                head=(heads or {}).get(group, HEAD),
                newest_completed=point if age is not None else None,
                oldest=point,
            )
        )
    return restorable_set(rows)


FRESH = dict.fromkeys(GROUPS, timedelta(minutes=30))


def _check(
    *,
    target: str = TARGET,
    soak_days: int = uc.DEFAULT_SOAK_DAYS,
    record: uc.SoakRecord | None = None,
    deployment: str = "production-1",
    running: tuple[str, ...] = (RUNNING, RUNNING),
    restorable: RestorableSet | None = None,
) -> tuple[list[str], int]:
    return uc.check_lines(
        target=target,
        soak_days=soak_days,
        record=record if record is not None else _record(_hourly(target, 8)),
        deployment=deployment,
        running=running,
        restorable=restorable if restorable is not None else _restorable(FRESH),
        now=NOW.replace(tzinfo=None),
    )


def _failed(lines: list[str]) -> list[str]:
    return [line.removeprefix("FAILED  ") for line in lines if line.startswith("FAILED")]


# -- the soak span ---------------------------------------------------------------------------


def test_a_four_day_soak_passes_a_three_day_period_and_fails_the_default() -> None:
    record = _record(_hourly(TARGET, 4))
    assert uc.soak_span(record, TARGET) == timedelta(days=4)
    lines, code = _check(record=record, soak_days=3)
    assert (lines[0], code) == ("soak period: 3 days", 0)
    assert _failed(lines) == []
    lines, code = _check(record=record)
    assert lines[0] == "soak period: 7 days" and code == 1
    assert _failed(lines) == [
        f"the soak record shows {TARGET} for 4d, less than the soak period of 7 days"
    ]


def _at(hours_ago: float, uptime: timedelta, version: str = TARGET) -> uc.SoakObservation:
    return uc.SoakObservation(
        observed_at=NOW - timedelta(hours=hours_ago), replicas=_seen(version, uptime)
    )


def test_a_gap_over_25_hours_cuts_the_span() -> None:
    older = [_at(h, timedelta(days=5)) for h in range(60, 29, -1)]
    # The newer run starts 27 hours after the older one's last observation, its replicas up
    # an hour then: it alone counts, from 4 hours ago.
    newer = [_at(3, timedelta(hours=1)), _at(2, timedelta(hours=2)), _at(0, timedelta(hours=4))]
    assert uc.soak_span(_record(older + newer), TARGET) == timedelta(hours=4)
    # 25 hours apart is one span: from the older run's start.
    joined = [*older, _at(5, timedelta(hours=1)), _at(0, timedelta(hours=6))]
    assert uc.soak_span(_record(joined), TARGET) == timedelta(hours=60) + timedelta(days=5)


def test_a_replica_on_another_release_cuts_the_span() -> None:
    before = [_at(h, timedelta(days=5)) for h in range(96, 49, -1)]
    mixed = uc.SoakObservation(
        observed_at=NOW - timedelta(hours=49),
        replicas=[*_seen(TARGET, timedelta(days=5), 1), *_seen(RUNNING, timedelta(days=9), 1)],
    )
    after = [_at(48, timedelta(minutes=30)), _at(0, timedelta(hours=48, minutes=30))]
    assert uc.soak_span(_record([*before, mixed, *after]), TARGET) == timedelta(
        hours=48, minutes=30
    )


def test_one_observation_with_a_nine_day_uptime_gives_nine_days() -> None:
    seen = uc.SoakObservation(observed_at=NOW, replicas=_seen(TARGET, timedelta(days=9)))
    assert uc.soak_span(_record([seen]), TARGET) == timedelta(days=9)


def test_the_span_starts_at_the_last_replica_to_start() -> None:
    replicas = [
        uc.ReplicaSeen(
            replica="a" * 12, version=TARGET, uptime_s=int(timedelta(days=9).total_seconds())
        ),
        uc.ReplicaSeen(
            replica="b" * 12, version=TARGET, uptime_s=int(timedelta(days=2).total_seconds())
        ),
    ]
    seen = uc.SoakObservation(observed_at=NOW, replicas=replicas)
    assert uc.soak_span(_record([seen]), TARGET) == timedelta(days=2)


def test_no_observation_of_the_target_is_no_span() -> None:
    assert uc.soak_span(_record(_hourly(RUNNING, 9)), TARGET) == timedelta(0)
    assert uc.soak_span(_record([]), TARGET) == timedelta(0)


# -- check -----------------------------------------------------------------------------------


def test_every_check_passing_names_the_compatibility_line_to_pin() -> None:
    lines, code = _check()
    assert code == 0 and _failed(lines) == []
    assert lines[0] == "soak period: 7 days"
    backups = [line for line in lines if "backup: " in line]
    assert [b.split("backup: ")[1].split(" ")[0] for b in backups] == list(GROUPS)
    # One line for each check, the record's writer among them.
    assert "ok      soak record: written by deployment staging-1, not this one" in lines
    assert all(line.startswith(("ok      ", "FAILED  ")) for line in lines[1:-1])
    assert lines[-1].startswith("during the roll, set compatibility = '26.8' in the profile")
    assert f"(`loom upgrade window --from {RUNNING}`)" in lines[-1]


def test_a_patch_upgrade_within_one_line_pins_that_line() -> None:
    patch = "26.8.70.1"
    lines, code = _check(target=patch, record=_record(_hourly(patch, 8)))
    assert code == 0, _failed(lines)
    assert "set compatibility = '26.8'" in lines[-1]


@pytest.mark.parametrize(
    ("oldest", "target", "named"),
    [
        ("26.8.66.20", "26.12.9.19", True),
        ("26.11.20.21", "27.1.1.1", True),
        ("26.8.66.20", "26.11.20.21", False),
        ("26.12.4.14", "26.12.9.19", False),
    ],
)
def test_a_roll_across_the_join_rename_names_the_list_both_releases_read(
    oldest: str, target: str, named: bool
) -> None:
    lines, code = _check(target=target, record=_record(_hourly(target, 8)), running=(oldest,))
    assert code == 0, _failed(lines)
    listed = f"set join_algorithm = '{uc.ROLL_JOIN_ALGORITHM}' in that profile"
    assert (listed in lines[-1]) is named
    # A rollback inside the pin's window mixes the releases again.
    assert ("remove it only together with compatibility" in lines[-1]) is named
    # The profile's own list is neither overwritten where it is safe nor lost.
    assert ("Keep a list the profile already sets" in lines[-1]) is named
    assert ("put it back when you remove compatibility" in lines[-1]) is named


def test_the_mixed_pair_and_the_runbook_set_the_join_list_the_check_prints() -> None:
    profile = ROOT / "dev" / "clickhouse-ci" / "mixed-pair" / "compatibility.xml"
    listed = f"<join_algorithm>{uc.ROLL_JOIN_ALGORITHM}</join_algorithm>"
    assert listed in profile.read_text()
    runbook = (ROOT / "docs" / "operations" / "upgrades.md").read_text()
    assert f"`join_algorithm` to `{uc.ROLL_JOIN_ALGORITHM}`" in runbook


def test_a_target_below_the_floor_is_refused() -> None:
    lines, code = _check(
        target="26.8.60.1", running=("26.8.50.1",), record=_record(_hourly("26.8.60.1", 8))
    )
    assert code == 1
    assert _failed(lines) == [
        "ClickHouse 26.8.60.1 is older than 26.8.66.20, the oldest release Loom runs on: "
        "upgrade ClickHouse"
    ]


def test_a_downgrade_is_refused_as_a_restore() -> None:
    lines, code = _check(
        target=RUNNING, running=(TARGET, RUNNING), record=_record(_hourly(RUNNING, 8))
    )
    assert code == 1
    assert _failed(lines) == [
        f"ClickHouse {RUNNING} is older than {TARGET}, which a replica runs: upgrades go "
        "forward only, and a downgrade is a restore (docs/operations/upgrades.md#rollback)"
    ]


def test_every_replica_on_the_target_already_runs_it() -> None:
    lines, code = _check(running=(TARGET, TARGET), restorable=_restorable({}))
    assert code == 0
    assert lines[-1] == f"ok      already running {TARGET}"


def test_a_group_whose_newest_backup_is_25_hours_old_fails() -> None:
    ages = {**FRESH, "memory": timedelta(hours=25)}
    lines, code = _check(restorable=_restorable(ages))
    point = (NOW - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert code == 1
    assert _failed(lines) == [
        f"no restorable backup of memory in the last 24 hours (restorable set at migration "
        f"head {HEAD}: {point}): run loom backup run --group memory"
    ]


def test_content_with_no_point_at_the_new_head_fails_naming_the_head() -> None:
    # A migration 2 hours ago: governance and memory have points at the new head, content
    # only at the old one, a day and an hour ago.
    now = NOW.replace(tzinfo=None)
    rows = [
        HeadRow("governance", HEAD + 1, now - timedelta(hours=1), now - timedelta(hours=1)),
        HeadRow("memory", HEAD + 1, now - timedelta(hours=1), now - timedelta(hours=1)),
        HeadRow("governance", HEAD, now - timedelta(hours=3), now - timedelta(days=9)),
        HeadRow("memory", HEAD, now - timedelta(hours=3), now - timedelta(days=9)),
        HeadRow("content", HEAD, now - timedelta(hours=25), now - timedelta(days=9)),
    ]
    lines, code = _check(restorable=restorable_set(rows))
    point = (NOW - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert code == 1
    assert _failed(lines) == [
        f"no restorable backup of content in the last 24 hours (restorable set at migration "
        f"head {HEAD}: {point}): run loom backup run --group content"
    ]


def test_content_whose_only_row_failed_fails() -> None:
    lines, code = _check(restorable=_restorable({**FRESH, "content": None}))
    assert code == 1
    assert _failed(lines) == [
        f"no restorable backup of content in the last 24 hours (restorable set at migration "
        f"head {HEAD}: none): run loom backup run --group content"
    ]


def test_every_group_with_only_failed_rows_fails_every_group() -> None:
    lines, code = _check(restorable=_restorable(dict.fromkeys(GROUPS)))
    assert code == 1
    assert [line.split(" in the last")[0] for line in _failed(lines)] == [
        f"no restorable backup of {g}" for g in GROUPS
    ]
    assert all("migration head none: none" in line for line in _failed(lines))


def test_completed_backups_at_heads_no_two_groups_share_fail_every_group() -> None:
    heads = {"governance": HEAD, "memory": HEAD + 1, "content": HEAD + 2}
    lines, code = _check(restorable=_restorable(FRESH, heads=heads))
    assert code == 1
    assert len(_failed(lines)) == 3
    assert all("migration head none: none" in line for line in _failed(lines))


def test_no_backup_at_all_fails_every_group() -> None:
    lines, code = _check(restorable=_restorable({}))
    assert code == 1 and len(_failed(lines)) == 3


def test_a_soak_record_this_deployment_wrote_is_refused() -> None:
    lines, code = _check(record=_record(_hourly(TARGET, 8), deployment="production-1"))
    assert code == 1
    assert _failed(lines) == ["the soak record is this deployment's: soak the target on staging"]


def _main(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    uc._add_upgrade_parser(parser.add_subparsers(dest="cmd"))
    return parser.parse_args(argv)


class _CH:
    """Answers the reads of the upgrade commands."""

    def __init__(self, seen: list[tuple[str, str, int]], restorable: list[dict[str, Any]]) -> None:
        self.seen = seen
        self.restorable = restorable
        self.pins: list[dict[str, Any]] = []
        self.profiles = ["default"]
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: Any = None, settings: Any = None) -> list[Any]:
        self.sent.append(sql)
        if sql == RESTORABLE_SQL:
            return self.restorable
        if "system.one" in sql:
            return [{"h": h, "v": v, "u": u} for h, v, u in self.seen]
        if "system.settings_profile_elements" in sql:
            assert params == {"profiles": self.profiles}
            return self.pins
        raise AssertionError(sql)

    async def query_one(self, sql: str, params: Any = None, settings: Any = None) -> Any:
        # The enabled profiles, inherited ones included, not only the user's own.
        assert "enabledProfiles()" in sql
        return {"p": self.profiles}


@pytest.fixture
def connected(monkeypatch: pytest.MonkeyPatch) -> list[_CH]:
    held: list[_CH] = []

    def run_connected(go: Any, **_: Any) -> Any:
        return asyncio.run(go(held[0]))

    async def deployment_id(_ch: Any) -> str:
        return "production-1"

    monkeypatch.setattr(uc, "run_connected", run_connected)
    monkeypatch.setattr(uc, "deployment_id", deployment_id)
    monkeypatch.setattr(uc, "_now", lambda: NOW)
    return held


def _restorable_rows(age: timedelta) -> list[dict[str, Any]]:
    point = NOW.replace(tzinfo=None) - age
    return [
        {"table_group": g, "head": HEAD, "completed": 1, "newest": point, "oldest": point}
        for g in GROUPS
    ]


def test_the_command_exits_0_when_every_line_is_ok(
    connected: list[_CH], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "soak.json"
    path.write_text(_record(_hourly(TARGET, 8)).model_dump_json())
    connected.append(
        _CH([("ch-1", RUNNING, 100), ("ch-2", RUNNING, 90)], _restorable_rows(timedelta(hours=2)))
    )
    args = _main(["upgrade", "check", "--target", TARGET, "--soak-record", str(path)])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("soak period: 7 days\n") and "FAILED" not in out


@pytest.mark.parametrize("target", ["26.9", "26.9.2", "26.9.2.7.1"])
def test_a_target_that_is_not_four_numbers_exits_2(
    target: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "soak.json"
    path.write_text(_record(_hourly(TARGET, 8)).model_dump_json())
    args = _main(["upgrade", "check", "--target", target, "--soak-record", str(path)])
    assert args.func(args) == 2
    assert "give its four numbers" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["{", '{"format": "loom-soak-record", "version": 1}', "[]"])
def test_a_record_that_does_not_parse_exits_2(
    connected: list[_CH], tmp_path: Path, text: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "soak.json"
    path.write_text(text)
    args = _main(["upgrade", "check", "--target", TARGET, "--soak-record", str(path)])
    assert args.func(args) == 2
    assert "not a soak record" in capsys.readouterr().err
    missing = _main(
        ["upgrade", "check", "--target", TARGET, "--soak-record", str(tmp_path / "none")]
    )
    assert missing.func(missing) == 2


def test_the_soak_period_is_a_whole_number_of_days() -> None:
    with pytest.raises(SystemExit):
        _main(["upgrade", "check", "--target", TARGET, "--soak-record", "x", "--soak-days", "0"])


def test_soak_record_appends_owner_only_with_hashed_replicas_and_prints_the_span(
    connected: list[_CH], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "soak.json"
    connected.append(
        _CH([("ch-1.example.com", TARGET, 3600), ("ch-2.example.com", TARGET, 7200)], [])
    )
    args = _main(["upgrade", "soak-record", "--record", str(path)])
    assert args.func(args) == 0
    assert args.func(args) == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    record = uc.SoakRecord.model_validate_json(path.read_text())
    assert record.deployment == "production-1" and len(record.observations) == 2
    assert "example.com" not in path.read_text()
    assert {r.replica for r in record.observations[0].replicas} == {
        uc.hashlib.sha256(h.encode()).hexdigest()[:12]
        for h in ("ch-1.example.com", "ch-2.example.com")
    }
    assert capsys.readouterr().out.splitlines()[-1] == f"soak: {TARGET} for 1h"


def test_soak_record_refuses_another_deployments_file(
    connected: list[_CH], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "soak.json"
    path.write_text(json.dumps({"deployment": "staging-2", "observations": []}))
    connected.append(_CH([("ch-1", TARGET, 60)], []))
    args = _main(["upgrade", "soak-record", "--record", str(path)])
    assert args.func(args) == 2
    assert "records deployment staging-2, not this one" in capsys.readouterr().err
    assert json.loads(path.read_text())["observations"] == []


# -- window ----------------------------------------------------------------------------------


def _replicas(*versions: tuple[str, timedelta]) -> list[uc.Seen]:
    return [
        uc.Seen(f"ch-{i + 1}", v, int(up.total_seconds())) for i, (v, up) in enumerate(versions)
    ]


def test_a_mixed_roll_without_the_pin_fails_for_each_bare_replica() -> None:
    seen = _replicas((RUNNING, timedelta(days=30)), (TARGET, timedelta(minutes=5)))
    lines, code = uc.window_lines(seen, {"ch-1": "26.8"}, NOW)
    assert code == 1
    assert lines == [
        f"FAILED  replica ch-2 runs {TARGET} without compatibility = '26.8' while {RUNNING} "
        "serves: set it before the next restart"
    ]
    lines, code = uc.window_lines(seen, {"ch-1": "26.8", "ch-2": "26.8"}, NOW)
    assert code == 0 and lines[0].startswith("ok      every replica pins compatibility = '26.8'")


def test_inside_the_window_the_pin_is_kept_until_a_day_after_the_last_start() -> None:
    seen = _replicas((TARGET, timedelta(hours=5)), (TARGET, timedelta(hours=2)))
    lines, code = uc.window_lines(seen, {"ch-1": "26.8", "ch-2": "26.8"}, NOW)
    until = (NOW - timedelta(hours=2) + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (lines, code) == (
        [
            f"ok      keep compatibility = '26.8' until {until}: a binary downgrade before then loses nothing"
        ],
        0,
    )


def test_past_the_window_the_pin_is_lifted() -> None:
    seen = _replicas((TARGET, timedelta(hours=30)), (TARGET, timedelta(hours=25)))
    lines, code = uc.window_lines(seen, {"ch-1": "26.8", "ch-2": "26.8"}, NOW)
    assert (lines, code) == (
        ["ok      lift compatibility now: after it a downgrade is a restore"],
        0,
    )
    lines, code = uc.window_lines(seen, {}, NOW)
    assert code == 0 and "no compatibility pin keeps an older line" in lines[0]


def test_a_pin_lifted_inside_the_window_fails() -> None:
    seen = _replicas((TARGET, timedelta(hours=5)), (TARGET, timedelta(hours=2)))
    lines, code = uc.window_lines(seen, {"ch-1": "26.8"}, NOW)
    assert code == 1
    assert lines == [
        "FAILED  compatibility was lifted inside the 24-hour window: a rollback is now a "
        "restore (docs/operations/upgrades.md#rollback)"
    ]


def test_a_patch_upgrade_within_one_line_keeps_the_pin_check_named() -> None:
    """`check` pins the oldest running line, which an upgrade within one line keeps: named
    with --from, the pin it asked for is kept, not taken for one lifted early."""
    patch = "26.8.70.1"
    pins = {"ch-1": "26.8", "ch-2": "26.8"}
    seen = _replicas((patch, timedelta(hours=5)), (patch, timedelta(hours=2)))
    lines, code = uc.window_lines(seen, pins, NOW, RUNNING)
    assert code == 0 and lines[0].startswith("ok      keep compatibility = '26.8' until ")
    later = _replicas((patch, timedelta(hours=30)), (patch, timedelta(hours=25)))
    lines, code = uc.window_lines(later, pins, NOW, RUNNING)
    assert (lines, code) == (
        ["ok      lift compatibility now: after it a downgrade is a restore"],
        0,
    )


def test_a_pin_at_the_running_line_keeps_no_older_line() -> None:
    """Without --from, a pin at the running line cannot tell a patch upgrade from a roll
    across lines whose pin was raised to the new one: it is never called a safe downgrade."""
    seen = _replicas((TARGET, timedelta(hours=5)), (TARGET, timedelta(hours=2)))
    lines, code = uc.window_lines(seen, {"ch-1": "26.9", "ch-2": "26.9"}, NOW)
    assert code == 0
    assert lines[0].startswith("ok      compatibility = '26.9' is the running line: it keeps a ")
    assert "none across lines: after a roll from an older line a downgrade is a restore" in lines[0]
    assert "loses nothing" not in lines[0]
    later = _replicas((TARGET, timedelta(hours=30)), (TARGET, timedelta(hours=25)))
    lines, code = uc.window_lines(later, {"ch-1": "26.9", "ch-2": "26.9"}, NOW)
    assert code == 0 and "no compatibility pin keeps an older line" in lines[0]


def test_a_pin_raised_to_the_new_line_after_a_roll_across_lines_fails() -> None:
    """Rolled from 26.8 to 26.9 two hours ago, with the pin raised to 26.9: it pins
    nothing, so parts may already use 26.9 formats and a downgrade is a restore."""
    seen = _replicas((TARGET, timedelta(hours=5)), (TARGET, timedelta(hours=2)))
    pins = {"ch-1": "26.9", "ch-2": "26.9"}
    lines, code = uc.window_lines(seen, pins, NOW, RUNNING)
    assert (lines, code) == (
        [
            "FAILED  compatibility was lifted inside the 24-hour window: a rollback is now a "
            "restore (docs/operations/upgrades.md#rollback)"
        ],
        1,
    )
    lines, code = uc.window_lines(seen, {"ch-1": "26.8", "ch-2": "26.8"}, NOW, RUNNING)
    assert code == 0 and lines[0].startswith("ok      keep compatibility = '26.8' until ")
    # A pin between the line rolled from and the running one keeps no downgrade to it.
    lines, code = uc.window_lines(seen, {"ch-1": "26.8", "ch-2": "26.8"}, NOW, "26.3.4.1")
    assert code == 1


@pytest.mark.parametrize(
    ("rolled_from", "err"),
    [("26.8", "give its four numbers"), ("26.10.1.1", "is newer than 26.9.2.7")],
)
def test_window_refuses_a_from_that_is_not_a_release_rolled_from(
    connected: list[_CH], rolled_from: str, err: str, capsys: pytest.CaptureFixture[str]
) -> None:
    connected.append(_CH([("ch-1", TARGET, 100), ("ch-2", TARGET, 90)], []))
    args = _main(["upgrade", "window", "--from", rolled_from])
    assert args.func(args) == 2
    assert err in capsys.readouterr().err


def test_the_pin_is_read_from_the_stored_profiles_the_last_one_winning(
    connected: list[_CH],
) -> None:
    ch = _CH([], [])
    ch.profiles = ["default", "loom"]
    ch.pins = [
        {"h": "ch-1", "profile_name": "default", "c": "26.3"},
        {"h": "ch-1", "profile_name": "loom", "c": "26.8"},
        {"h": "ch-2", "profile_name": "default", "c": ""},
    ]
    assert asyncio.run(uc.compatibility_pins(ch)) == {"ch-1": "26.8"}
    (sql,) = [s for s in ch.sent if "settings_profile_elements" in s]
    assert "getSetting" not in sql


def test_a_pin_in_a_profile_loom_inherits_counts(connected: list[_CH]) -> None:
    """`loom` inherits `base`, which sets the pin: the enabled profiles list the parent
    before the profile, and the profile's own row holds only the inherit."""
    ch = _CH([], [])
    ch.profiles = ["default", "base", "loom"]
    ch.pins = [
        {"h": "ch-1", "profile_name": "base", "c": "26.8"},
        {"h": "ch-2", "profile_name": "base", "c": "26.8"},
    ]
    assert asyncio.run(uc.compatibility_pins(ch)) == {"ch-1": "26.8", "ch-2": "26.8"}
