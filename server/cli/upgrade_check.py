"""`loom upgrade soak-record | check | window`: the checks around an upgrade of a
self-hosted ClickHouse (docs/operations/upgrades.md#upgrading-clickhouse).

ClickHouse upgrades go forward only. Up to 24 hours after the last replica runs the new
release, a binary downgrade loses nothing while the profile Loom's user reads pins
`compatibility` to the older line; after that, a downgrade is a restore. So the check
refuses an upgrade without a restorable backup of every group from the last 24 hours and
without a staging soak of the target release, and the window says when the pin may go.

The soak record is the operator's file, written on staging by `soak-record` and read by
`check` on production: Loom keeps no copy and reads no other deployment. It names each
replica by a hash of its host name, never the name. On a managed service the provider
sets the version, and none of these commands applies.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import AwareDatetime, Field

from server.cli._ch import reads, run_connected
from server.cli._model_files import StrictModel, read_model
from server.core.backup_groups import GROUPS, RestorableSet, duration_text
from server.core.schema.preflight import floor_refusal, replica_rows, version_key

# A restorable backup older than this does not cover an upgrade: past the compatibility
# window a rollback is a restore of it.
UPGRADE_BACKUP_AGE: Final = timedelta(hours=24)
# How long after the last replica runs the new release its `compatibility` pin stays.
COMPATIBILITY_WINDOW: Final = timedelta(hours=24)
# Two soak observations further apart than this do not make one span: the hourly
# schedule missed a day.
MAX_GAP: Final = timedelta(hours=25)
# not a setting: the default of `--soak-days`, which an operator overrides on any run of
# `loom upgrade check`
DEFAULT_SOAK_DAYS: Final = 7
# ClickHouse 26.12 renamed the join algorithm `ie_join` to `inequality`, which older releases
# refuse. The list is the older lines' default without it, so both releases read it.
INEQUALITY_JOIN_LINE: Final = "26.12"
ROLL_JOIN_ALGORITHM: Final = "direct,parallel_hash,hash"
ROLLBACK_DOCS: Final = "docs/operations/upgrades.md#rollback"

# A release as `version()` prints it: four numbers.
RELEASE_NUMBERS: Final = 4


class ReplicaSeen(StrictModel):
    replica: str = Field(max_length=16)  # the first 12 hex of sha256(host name)
    version: str = Field(max_length=40)
    uptime_s: int = Field(ge=0)


class SoakObservation(StrictModel):
    observed_at: AwareDatetime
    replicas: list[ReplicaSeen] = Field(min_length=1, max_length=64)


class SoakRecord(StrictModel):
    format: Literal["loom-soak-record"] = "loom-soak-record"
    version: Literal[1] = 1
    deployment: str = Field(min_length=1, max_length=64)  # the id of the deployment that wrote it
    observations: list[SoakObservation] = Field(default_factory=list, max_length=100_000)


@dataclass(frozen=True)
class Seen:
    """One replica now."""

    host: str
    version: str
    uptime_s: int


def line_of(version: str) -> str:
    """The release line `compatibility` takes: `26.8` of `26.8.66.20`."""
    return ".".join(map(str, version_key(version)[:2]))


def renames_join(oldest: str, target: str) -> bool:
    """Whether a roll from `oldest` to `target` crosses `INEQUALITY_JOIN_LINE`."""
    renamed = version_key(INEQUALITY_JOIN_LINE)
    return version_key(oldest)[:2] < renamed <= version_key(target)[:2]


def soak_span(record: SoakRecord, target: str) -> timedelta:
    """The trailing run of observations where every replica runs `target` (the same four
    version numbers) and each is at most `MAX_GAP` after the one before: from the start of
    the last replica to start at its first observation, to its last observation."""
    want = version_key(target)[:4]
    run: list[SoakObservation] = []
    for seen in sorted(record.observations, key=lambda o: o.observed_at, reverse=True):
        if any(version_key(r.version)[:4] != want for r in seen.replicas):
            break
        if run and run[-1].observed_at - seen.observed_at > MAX_GAP:
            break
        run.append(seen)
    if not run:
        return timedelta(0)
    first = run[-1]
    started = first.observed_at - timedelta(seconds=min(r.uptime_s for r in first.replicas))
    return run[0].observed_at - started


def _ok(text: str) -> str:
    return f"ok      {text}"


def _failed(text: str) -> str:
    return f"FAILED  {text}"


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def check_lines(
    *,
    target: str,
    soak_days: int,
    record: SoakRecord,
    deployment: str,
    running: Sequence[str],
    restorable: RestorableSet,
    now: datetime,
) -> tuple[list[str], int]:
    """What `loom upgrade check` prints, and its exit code: 0 when every line is ok, 1
    when one failed. `running` holds every replica's release, `now` is naive UTC as
    `restorable`'s points are."""
    lines = [f"soak period: {soak_days} days"]
    failed = False

    def add(ok: bool, text: str) -> None:
        nonlocal failed
        lines.append(_ok(text) if ok else _failed(text))
        failed |= not ok

    refusal = floor_refusal(target)
    add(not refusal, refusal or f"floor: ClickHouse {target} is one Loom runs on")
    want = version_key(target)
    if all(version_key(v) == want for v in running):
        lines.append(_ok(f"already running {target}"))
        return lines, int(failed)
    newest, oldest = max(running, key=version_key), min(running, key=version_key)
    if version_key(newest) > want:
        add(
            False,
            f"ClickHouse {target} is older than {newest}, which a replica runs: upgrades go "
            f"forward only, and a downgrade is a restore ({ROLLBACK_DOCS})",
        )
    else:
        add(True, f"forward: every replica runs {target} or an older release (oldest {oldest})")
    head = "none" if restorable.head is None else str(restorable.head)
    for group in GROUPS:
        point = restorable.points.get(group) if restorable.head is not None else None
        if point is not None and now - point <= UPGRADE_BACKUP_AGE:
            add(
                True,
                f"backup: {group} restorable at migration head {head}, "
                f"{duration_text(now - point)} ago",
            )
        else:
            at = _iso(point) if point is not None else "none"
            add(
                False,
                f"no restorable backup of {group} in the last 24 hours (restorable set at "
                f"migration head {head}: {at}): run loom backup run --group {group}",
            )
    own = record.deployment == deployment
    add(
        not own,
        "the soak record is this deployment's: soak the target on staging"
        if own
        else f"soak record: written by deployment {record.deployment}, not this one",
    )
    span = soak_span(record, target)
    period = timedelta(days=soak_days)
    add(
        span >= period,
        f"soak: {target} ran on staging for {duration_text(span)}"
        if span >= period
        else f"the soak record shows {target} for {duration_text(span)}, less than the soak "
        f"period of {soak_days} days",
    )
    if not failed:
        lines.append(
            f"during the roll, set compatibility = '{line_of(oldest)}' in the profile "
            "Loom's users read; keep it until 24 hours after the last replica runs "
            f"{target} (`loom upgrade window --from {oldest}`)"
        )
        if renames_join(oldest, target):
            lines.append(
                f"during the roll, also set join_algorithm = '{ROLL_JOIN_ALGORITHM}' in that "
                "profile, and remove it only together with compatibility: before "
                f"{INEQUALITY_JOIN_LINE} a replica refuses the name a newer one sends for "
                "ie_join. Keep a list the profile already sets that names neither ie_join nor "
                "inequality; note any other one before you replace it, and put it back when "
                "you remove compatibility"
            )
    return lines, int(failed)


def window_lines(
    seen: Sequence[Seen], pins: Mapping[str, str], now: datetime, rolled_from: str = ""
) -> tuple[list[str], int]:
    """What `loom upgrade window` prints, and its exit code. `pins` holds each replica's
    `compatibility` by host, '' or absent for none; `now` is aware UTC; `rolled_from` is
    the release the replicas ran before the roll, '' when not named."""
    oldest = min(seen, key=lambda s: version_key(s.version))
    old_line = line_of(oldest.version)
    if len({line_of(s.version) for s in seen}) > 1:
        bare = [s for s in seen if line_of(pins.get(s.host, "")) != old_line]
        if not bare:
            newest = max(seen, key=lambda s: version_key(s.version))
            return [
                _ok(
                    f"every replica pins compatibility = '{old_line}' while {oldest.version} "
                    f"serves: keep it until 24 hours after the last replica runs {newest.version}"
                )
            ], 0
        return [
            _failed(
                f"replica {s.host} runs {s.version} without compatibility = '{old_line}' "
                f"while {oldest.version} serves: set it before the next restart"
            )
            for s in bare
        ], 1
    running = version_key(oldest.version)[:2]
    pinned = [version_key(pins.get(s.host, ""))[:2] for s in seen]
    # A pin keeps a downgrade to the line rolled from or an older one. A pin at the running
    # line keeps only a patch upgrade's, so without `rolled_from` it keeps no other line.
    if rolled_from:
        keeps = min(version_key(rolled_from)[:2], running)
        kept = [p for p in pinned if p and p <= keeps]
    else:
        kept = [p for p in pinned if p and p < running]
    last = now - timedelta(seconds=min(s.uptime_s for s in seen))
    until = last + COMPATIBILITY_WINDOW
    if now < until:
        if len(kept) == len(seen):
            line = ".".join(map(str, max(kept)))
            return [
                _ok(
                    f"keep compatibility = '{line}' until {_iso(until)}: a binary downgrade "
                    "before then loses nothing"
                )
            ], 0
        if not rolled_from and all(p and p <= running for p in pinned):
            return [
                _ok(
                    f"compatibility = '{old_line}' is the running line: it keeps a downgrade "
                    f"within {old_line} until {_iso(until)}, and none across lines: after a "
                    "roll from an older line a downgrade is a restore (name that release "
                    "with --from to check the roll)"
                )
            ], 0
        return [
            _failed(
                "compatibility was lifted inside the 24-hour window: a rollback is now a "
                f"restore ({ROLLBACK_DOCS})"
            )
        ], 1
    if kept:
        return [_ok("lift compatibility now: after it a downgrade is a restore")], 0
    return [
        _ok(
            "no compatibility pin keeps an older line, and the last replica started "
            f"{duration_text(now - last)} ago: a downgrade to an older line is a restore"
        )
    ], 0


# -- reads ----------------------------------------------------------------------------------


async def seen_now(ch: Any) -> list[Seen]:
    """Each replica's host name, release and seconds since it started; every replica of
    LOOM_CH_CLUSTER must answer."""
    rows = await replica_rows(ch, "hostName() AS h, version() AS v, uptime() AS u")
    return [Seen(str(r["h"]), str(r["v"]), int(r["u"] or 0)) for r in rows]


async def compatibility_pins(ch: Any) -> dict[str, str]:
    """Each replica's `compatibility` from the profiles Loom's user has on the connected
    replica, the last of them that sets it; a replica with none is absent. The profiles are
    the enabled ones, a profile's parents listed before it, so a pin in a profile Loom's
    user inherits counts and one its own profile sets wins. The stored profiles are read: a
    query sent through clusterAllReplicas carries the sender's changed settings to every
    replica, so getSetting('compatibility') would read the sender's value everywhere."""
    row = await ch.query_one("SELECT enabledProfiles() AS p")
    profiles = [str(p) for p in (row or {}).get("p") or ()]
    if not profiles:
        return {}
    rows = await replica_rows(
        ch,
        "hostName() AS h, profile_name, value AS c",
        "system.settings_profile_elements",
        "setting_name = 'compatibility' AND profile_name IN {profiles:Array(String)}",
        {"profiles": profiles},
    )
    order = {p: i for i, p in enumerate(profiles)}
    pins: dict[str, tuple[int, str]] = {}
    for r in rows:
        rank = order.get(str(r["profile_name"]), -1)
        host = str(r["h"])
        if host not in pins or rank >= pins[host][0]:
            pins[host] = (rank, str(r["c"] or ""))
    return {host: value for host, (_, value) in pins.items() if value}


async def deployment_id(ch: Any) -> str:
    """The id this deployment's ClickHouse records, '' before its first boot."""
    from server.core import pg_profile

    recorded = await pg_profile.ch_record_if_migrated(ch, warn=False)
    return str((recorded or {}).get("deployment_id") or "")


def _now() -> datetime:
    return datetime.now(UTC)


# -- commands -------------------------------------------------------------------------------


def _soak_days(value: str) -> int:
    days = int(value)
    if days < 1:
        raise argparse.ArgumentTypeError("the soak period is a whole number of days, 1 or more")
    return days


def _add_upgrade_parser(sub: Any) -> None:
    p = sub.add_parser(
        "upgrade",
        help="Check an upgrade of a self-hosted ClickHouse: record a staging soak, refuse "
        "the upgrade without a recent backup and that soak, and keep the compatibility "
        "window.",
    )
    usub = p.add_subparsers(dest="upgrade_cmd", required=True, metavar="COMMAND")
    soak = usub.add_parser(
        "soak-record",
        help="On staging, hourly: append each replica's release and uptime to the soak "
        "record FILE (owner-only, replicas named by a hash), then print the span the "
        "release every replica runs has soaked.",
    )
    soak.add_argument("--record", required=True, metavar="FILE", help="the soak record")
    soak.set_defaults(func=_cmd_soak_record)
    check = usub.add_parser(
        "check",
        help="On production, before upgrading ClickHouse: refuse a target below Loom's "
        "floor or below a running replica, without a restorable backup of every group from "
        "the last 24 hours, or without a staging soak of the target at least the soak "
        "period long. Exits 0 when every line is ok, 1 when one failed, 2 on a bad "
        "argument or record.",
    )
    check.add_argument("--target", required=True, metavar="VERSION", help="the release to run")
    check.add_argument(
        "--soak-record", required=True, metavar="FILE", help="the soak record staging wrote"
    )
    check.add_argument(
        "--soak-days",
        type=_soak_days,
        default=DEFAULT_SOAK_DAYS,
        metavar="N",
        help=f"the soak period in days (default {DEFAULT_SOAK_DAYS})",
    )
    check.set_defaults(func=_cmd_check)
    window = usub.add_parser(
        "window",
        help="During and after a roll: check that every replica pins compatibility to the "
        "oldest running line while releases are mixed, and say until when to keep the pin "
        "(24 hours after the last replica started) and when to lift it. Exits 0 when the "
        "pin is as it should be, 1 when it was lifted early or is missing, 2 on a bad "
        "argument.",
    )
    window.add_argument(
        "--from",
        dest="rolled_from",
        default="",
        metavar="VERSION",
        help="the release the replicas ran before the roll, as check printed it: without "
        "it, a pin at the running line cannot be told from a pin lifted after a roll "
        "across lines",
    )
    window.set_defaults(func=_cmd_window)


def _cmd_soak_record(args: argparse.Namespace) -> int:
    from server.cli._paths import write_private

    path = Path(args.record)
    record: SoakRecord | None = None
    if path.exists():
        try:
            record = read_model(path, SoakRecord, "soak record")
        except ValueError as e:
            print(f"loom upgrade soak-record: {path}: {e}", file=sys.stderr)
            return 2

    async def _go(ch: Any) -> int:
        nonlocal record
        here = await deployment_id(ch)
        if not here:
            print(
                "loom upgrade soak-record: this deployment records no id yet: boot it once",
                file=sys.stderr,
            )
            return 2
        if record is None:
            record = SoakRecord(deployment=here)
        elif record.deployment != here:
            print(
                f"loom upgrade soak-record: {path} records deployment {record.deployment}, "
                "not this one",
                file=sys.stderr,
            )
            return 2
        seen = await seen_now(ch)
        observation = SoakObservation(
            observed_at=_now(),
            replicas=[
                ReplicaSeen(
                    replica=hashlib.sha256(s.host.encode()).hexdigest()[:12],
                    version=s.version,
                    uptime_s=s.uptime_s,
                )
                for s in seen
            ],
        )
        record.observations.append(observation)
        write_private(path, record.model_dump_json(indent=1) + "\n")
        releases = sorted({s.version for s in seen}, key=version_key)
        if len(releases) > 1:
            print(f"soak: replicas run {', '.join(releases)}: no release has soaked")
        else:
            span = soak_span(record, releases[0])
            print(f"soak: {releases[0]} for {duration_text(span)}")
        return 0

    return run_connected(_go, org_free=reads("reads each replica's release and uptime"))


def _not_a_release(command: str, flag: str, value: str) -> bool:
    """Whether `value` is not a release as `version()` prints it, said on stderr if so."""
    if len(version_key(value)) == RELEASE_NUMBERS:
        return False
    print(
        f"loom upgrade {command}: {flag} {value} is not a ClickHouse release as version() "
        "prints it: give its four numbers, as soak-record prints them",
        file=sys.stderr,
    )
    return True


def _cmd_check(args: argparse.Namespace) -> int:
    from server.core import backup_points

    target = str(args.target)
    if _not_a_release("check", "--target", target):
        return 2
    try:
        record = read_model(Path(args.soak_record), SoakRecord, "soak record")
    except ValueError as e:
        print(f"loom upgrade check: {args.soak_record}: {e}", file=sys.stderr)
        return 2

    async def _go(ch: Any) -> int:
        lines, code = check_lines(
            target=target,
            soak_days=args.soak_days,
            record=record,
            deployment=await deployment_id(ch),
            running=[s.version for s in await seen_now(ch)],
            restorable=await backup_points.restorable(ch),
            now=_now().replace(tzinfo=None),
        )
        print(*lines, sep="\n")
        return code

    return run_connected(_go, org_free=reads("checks a ClickHouse upgrade"))


def _cmd_window(args: argparse.Namespace) -> int:
    rolled_from = str(args.rolled_from)
    if rolled_from and _not_a_release("window", "--from", rolled_from):
        return 2

    async def _go(ch: Any) -> int:
        seen = await seen_now(ch)
        oldest = min((s.version for s in seen), key=version_key)
        if rolled_from and version_key(rolled_from) > version_key(oldest):
            print(
                f"loom upgrade window: --from {rolled_from} is newer than {oldest}, which a "
                "replica runs: name the release the replicas ran before the roll",
                file=sys.stderr,
            )
            return 2
        lines, code = window_lines(seen, await compatibility_pins(ch), _now(), rolled_from)
        print(*lines, sep="\n")
        return code

    return run_connected(_go, org_free=reads("checks the compatibility window of an upgrade"))
