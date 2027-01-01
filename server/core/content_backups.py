"""What a content shard's backups are, when Loom takes one and when it deletes them
(docs/architecture/content-shards.md#backups). Pure: nothing here reaches a store.

A warehouse that no ClickHouse Cloud service backs up has its shards backed up by Loom to
`content_backup_destination`, an object store prefix: each backup of shard `s` of cell `c`
is the directory `<prefix>/<c>/<s>/<start>Z-full/` or `-incr/` there, named by its start on
the clock of the shard's writer service. A full backup is taken once a window
(`content_backup_window_days`), and between them an incremental one on the newest backup
every `content_backup_hours`, so each increment's chain runs back through the earlier ones
to its full backup. A full backup and the increments on it are deleted once the next full
one is a window old: that one's chain restores any time in the window from then on, so a
chain is kept up to two windows, 14 days by default. ClickHouse writes a backup's
`.backup` file last, so a backup without it is still running or failed.

A restore replays the batch logs from an hour before its backup started, so the logs must
reach back past the oldest backup the window needs (`window_refusal`).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

FULL: Final = "full"
INCREMENTAL: Final = "incr"
_STAMP: Final = "%Y%m%dT%H%M%S"
_NAME: Final = re.compile(r"^(\d{8}T\d{6})Z-(full|incr)$")
# A URL `S3()` takes, with nothing a statement would need to escape: an http(s) host, an
# optional port and a path of plain segments.
_URL: Final = re.compile(r"^(https?)://([A-Za-z0-9.-]+(?::\d{1,5})?)((?:/[A-Za-z0-9._~-]+)*)/?$")
# An AWS host boto3 lists and deletes at as named: `<bucket>.s3.<region>.amazonaws.com`
# names its bucket, which holds no dot (boto3 takes a dotted one to the path), and
# `s3.<region>.amazonaws.com` leaves it to the path.
_AWS: Final = re.compile(
    r"^(?:(?P<bucket>[a-z0-9][a-z0-9-]*)\.)?s3"
    r"\.(?P<region>[a-z]{2}(?:-[a-z]+)+-\d+)\.amazonaws\.com$"
)
# Any other AWS host is refused, as boto3 would reach another host or read the bucket
# wrong: one with no region (boto3 takes its environment's), `s3-<region>` (boto3 sends to
# `<bucket>.s3.<region>`), dual-stack, FIPS, transfer acceleration, the China regions.
_AWS_DOMAIN: Final = re.compile(r"(?:^|\.)amazonaws\.com(?:\.cn)?$")
# The days a batch log row is kept at least, the TTL of `loom.content_batch_logs`.
BATCH_LOG_DAYS: Final = 9  # not a setting: the table's schema holds it
# The interval of the `content_backups` worker, which sleeps this long after each pass.
_LOOK: Final = timedelta(hours=1)
# What a due backup may start late by: a look's interval, and as long again for the time the
# passes take, which their 15-minute deadline bounds. A look reports a due backup that waits
# or starts later (`late`).
_LATE: Final = 2 * _LOOK
# What a restore's replay reads past the oldest backup the window needs and its interval:
# what that backup may start late by, and the hour before its start.
_REPLAY_MARGIN: Final = _LATE + timedelta(hours=1)


@dataclass(frozen=True)
class Destination:
    """`content_backup_destination` read two ways: `url`, the prefix ClickHouse's `S3()`
    writes under, and the bucket, key prefix, endpoint and region boto3 lists and deletes
    with (`endpoint` '' where boto3 finds the bucket's own host, `region` '' off AWS)."""

    url: str
    endpoint: str
    region: str
    bucket: str
    prefix: str

    def key(self, path: str) -> str:
        """The object key of `path` under the destination."""
        return f"{self.prefix}/{path}" if self.prefix else path

    def target(self, path: str) -> str:
        """The `BACKUP … TO` target of the backup at `path`."""
        return f"S3('{self.url}/{path}/')"


def destination(url: str) -> Destination:
    """`url` as a destination; ValueError for one that is no http(s) URL of a bucket."""
    m = _URL.fullmatch(url)
    if m is None:
        raise ValueError("a content backup destination is an http(s) URL of a bucket prefix")
    scheme, host, path = m.groups()
    segments = [s for s in path.split("/") if s]
    aws = _AWS.fullmatch(host.lower())
    if aws is None and _AWS_DOMAIN.search(host.partition(":")[0].lower()):
        raise ValueError(
            "an AWS destination is https://<bucket>.s3.<region>.amazonaws.com/<prefix>, with "
            "no dot in the bucket's name, or "
            "https://s3.<region>.amazonaws.com/<bucket>/<prefix>"
        )
    # boto3 finds a bucket's own host itself, and sends to any other host as its endpoint.
    endpoint = "" if aws and aws["bucket"] else f"{scheme}://{host}"
    region = aws["region"] if aws else ""
    if aws and aws["bucket"]:
        bucket = aws["bucket"]
    elif segments:
        bucket = segments.pop(0)
    else:
        raise ValueError("a content backup destination names its bucket")
    return Destination(url.rstrip("/"), endpoint, region, bucket, "/".join(segments))


def shard_path(cell: int, shard: int) -> str:
    """The directory of a shard's backups under the destination: the cell's number keeps
    apart the backups of one shard that two cells hold."""
    return f"{cell}/{shard}"


@dataclass(frozen=True)
class Backup:
    """One backup of a shard: its directory's name, its start and whether its `.backup`
    file is written."""

    name: str
    started_at: datetime
    full: bool
    complete: bool


def backup_name(started_at: datetime, *, full: bool) -> str:
    return f"{started_at.astimezone(UTC).strftime(_STAMP)}Z-{FULL if full else INCREMENTAL}"


def parse(name: str, *, complete: bool) -> Backup | None:
    """The backup a directory `backup_name` named; None for any other name."""
    m = _NAME.fullmatch(name)
    if m is None:
        return None
    started = datetime.strptime(m[1], _STAMP).replace(tzinfo=UTC)
    return Backup(name, started, m[2] == FULL, complete)


@dataclass(frozen=True)
class Plan:
    """What a look at a shard's backups does: the backup it starts, if any, the backup that
    one is incremental on (None for a full one), and the backups it deletes."""

    take: str | None = None
    base: str | None = None
    drop: tuple[str, ...] = ()


def plan(
    backups: Sequence[Backup],
    running: Collection[str],
    now: datetime,
    *,
    every: timedelta,
    window: timedelta,
    restored: datetime | None = None,
) -> Plan:
    """The plan for a shard whose destination holds `backups`, of which `running` are
    running on its service, at `now` on that service's clock. A restore of the shard that
    ended at `restored` makes a backup due until one started after it, since no restore
    takes an earlier one."""
    done = sorted((b for b in backups if b.complete), key=lambda b: b.started_at)
    drop = [b.name for b in backups if not b.complete and b.name not in running]
    drop += _expired(done, now, window)
    kept = [b for b in done if b.name not in drop]
    recent = kept and now - kept[-1].started_at < every
    if running or (recent and (restored is None or kept[-1].started_at >= restored)):
        return Plan(drop=tuple(drop))
    fulls = [b for b in kept if b.full]
    if not fulls or now - fulls[-1].started_at >= window:
        return Plan(backup_name(now, full=True), None, tuple(drop))
    return Plan(backup_name(now, full=False), kept[-1].name, tuple(drop))


def _expired(done: Sequence[Backup], now: datetime, window: timedelta) -> list[str]:
    """The complete backups no restore in the window needs: those started before the newest
    full backup that is a window old, whose chain covers the window alone. With none, the
    increments started before the oldest full backup, whose own full backup is gone (a
    deletion that stopped after it); with no full backup, every increment."""
    fulls = [b.started_at for b in done if b.full]
    old = [t for t in fulls if now - t >= window]
    if old:
        cut = old[-1]
    elif fulls:
        cut = fulls[0]
    else:
        return [b.name for b in done]
    return [b.name for b in done if b.started_at < cut]


def schedule_refusal(
    period_hours: float, retention_hours: float, *, every: timedelta, window: timedelta
) -> str | None:
    """Why a ClickHouse Cloud service's backup configuration cannot hold a window of
    restorable backups, or None: it backs up less often than `every`, or keeps a backup
    less than its period and `window` together."""
    if period_hours * 3600 > every.total_seconds():
        return (
            f"backs up every {period_hours:g} h, less often than content_backup_hours "
            f"({every.total_seconds() / 3600:g} h)"
        )
    # Its oldest backup is up to a period younger than its retention, and a backup at or
    # before the window's start must be kept.
    needed_hours = period_hours + window.total_seconds() / 3600
    if retention_hours < needed_hours:
        return (
            f"keeps its backups {retention_hours:g} h, less than its period and "
            f"content_backup_window_days together ({needed_hours:g} h)"
        )
    return None


def window_refusal(*, every: timedelta, window: timedelta) -> str | None:
    """Why the batch logs cannot replay onto the oldest backup the window needs, or None:
    that backup started up to a window, an interval and two hours ago (a later one is
    reported, `late`), and the replay reads from an hour before it."""
    reach = window + every + _REPLAY_MARGIN
    if reach <= timedelta(days=BATCH_LOG_DAYS):
        return None
    hours = reach.total_seconds() / 3600
    return (
        f"a restore from the oldest backup the window needs replays batch logs {hours:g} h "
        f"old, and they are kept {BATCH_LOG_DAYS} days"
    )


def late(backups: Sequence[Backup], now: datetime, every: timedelta) -> bool:
    """Whether a shard's newest complete backup started more than an interval and two hours
    before `now`, so the backup due after it, waiting or starting at `now`, starts later
    than `window_refusal` counts; False with none."""
    done = [b.started_at for b in backups if b.complete]
    return bool(done) and now - max(done) > every + _LATE


def overdue(backups: Sequence[Backup], now: datetime, every: timedelta) -> bool:
    """Whether a shard's newest complete backup started more than two intervals before
    `now`, or it has none: its schedule missed a backup, or one failed or ran that long."""
    done = [b.started_at for b in backups if b.complete]
    return not done or now - max(done) > 2 * every
