"""The backups of content shards (server/core/content_backups.py,
server/knowledge/store/content_backups.py, server/knowledge/app/content_backups.py,
server/clients/clickhouse_cloud.py) without stores: the destination a URL names, the names
of backups and their start times, the schedule (a full backup a window, increments between,
each chain kept until the next full one is a window old), the listing and deletion through
a fake S3 client, the statements a look sends, a worker pass over the registry, and the
check the boot and `loom doctor` run, which ClickHouse-only never reaches.
tests/integration/test_content_backups_pg.py backs a shard up and restores it on
ClickHouse."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from server import boot
from server.cli import doctor
from server.clients import clickhouse_cloud
from server.core import content_backups as backups
from server.core import content_directory, hosts, leases, object_store, pg
from server.core.content_backups import Backup, Destination
from server.core.content_directory import Shard, Warehouse
from server.knowledge.app import content_backups as app
from server.knowledge.app import content_restore, model_switch
from server.knowledge.store import content_backups as store
from server.knowledge.store import content_restores
from server.knowledge.workers import content_backups as worker
from server.settings import settings
from server.settings.catalog import KnowledgeSettings, url_host
from server.workers import pass_context, registry
from tests.unit.lifespan_calls import lifespan_calls
from tests.unit.no_egress import no_sockets

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
EVERY = timedelta(hours=24)
WINDOW = timedelta(days=7)
DEST = backups.destination("https://bkt.s3.eu-west-1.amazonaws.com/loom/backups")


def _backup(age: timedelta, *, full: bool, complete: bool = True) -> Backup:
    started = NOW - age
    return Backup(backups.backup_name(started, full=full), started, full, complete)


def _plan(found: list[Backup], running: tuple[str, ...] = (), now: datetime = NOW) -> Any:
    return backups.plan(found, running, now, every=EVERY, window=WINDOW)


# -- the destination ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "endpoint", "region", "bucket", "prefix"),
    [
        (
            "https://bkt.s3.eu-west-1.amazonaws.com/loom/backups",
            "",
            "eu-west-1",
            "bkt",
            "loom/backups",
        ),
        ("https://bkt.s3.us-gov-west-1.amazonaws.com/", "", "us-gov-west-1", "bkt", ""),
        (
            "https://s3.us-east-2.amazonaws.com/bkt/pre/fix",
            "https://s3.us-east-2.amazonaws.com",
            "us-east-2",
            "bkt",
            "pre/fix",
        ),
        ("http://store.internal:9000/bkt/a/b/", "http://store.internal:9000", "", "bkt", "a/b"),
        ("https://store.internal/bkt", "https://store.internal", "", "bkt", ""),
    ],
)
def test_a_destination_names_its_bucket_prefix_and_endpoint(
    url: str, endpoint: str, region: str, bucket: str, prefix: str
) -> None:
    dest = backups.destination(url)
    assert (dest.endpoint, dest.region, dest.bucket, dest.prefix) == (
        endpoint,
        region,
        bucket,
        prefix,
    )
    assert dest.url == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "s3://bkt/prefix",
        "ftp://store.internal/bkt",
        "https://store.internal",
        "https://store.internal/",
        "https://store.internal/bkt?versionId=1",
        "https://store.internal/bkt/it's",
        "https://store.internal/bkt//p",
        "https://user@store.internal/bkt",
        # AWS hosts at which boto3 would reach another host, or read the bucket wrong.
        "https://bkt.s3.amazonaws.com/p",
        "https://s3.amazonaws.com/bkt/p",
        "https://bkt.s3-us-west-2.amazonaws.com/p",
        "https://s3-us-west-2.amazonaws.com/bkt/p",
        "https://my.bkt.s3.us-east-1.amazonaws.com/p",
        "https://bkt.s3.dualstack.us-east-1.amazonaws.com/p",
        "https://bkt.s3-fips.us-east-1.amazonaws.com/p",
        "https://bkt.s3-accelerate.amazonaws.com/p",
        "https://bkt.s3.cn-north-1.amazonaws.com.cn/p",
        "https://s3.dualstack.us-east-1.amazonaws.com/bkt/p",
        "https://bkt.s3.us-east-1.amazonaws.com:8443/p",
    ],
)
def test_a_destination_that_is_no_bucket_url_is_refused(url: str) -> None:
    with pytest.raises(ValueError):
        backups.destination(url)


def test_a_backups_target_and_key_sit_under_the_destination() -> None:
    path = f"{backups.shard_path(3, 17)}/20260601T120000Z-full"
    assert path == "3/17/20260601T120000Z-full"
    assert DEST.key(path) == "loom/backups/3/17/20260601T120000Z-full"
    assert DEST.target(path) == (
        "S3('https://bkt.s3.eu-west-1.amazonaws.com/loom/backups/3/17/20260601T120000Z-full/')"
    )
    bare = backups.destination("https://bkt.s3.eu-west-1.amazonaws.com")
    assert bare.key(path) == path


@pytest.fixture
def boto_clients(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Real boto3 clients with fake keys, an environment naming another region and no
    config file, built afresh for the test."""
    pytest.importorskip("boto3")
    for name in ("AWS_PROFILE", "AWS_REGION", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/aws-config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent/aws-credentials")
    object_store._client_for.cache_clear()
    hosts._allow_cache.clear()
    yield
    object_store._client_for.cache_clear()
    hosts._allow_cache.clear()


@pytest.mark.parametrize(
    "url",
    [
        "https://bkt.s3.eu-west-1.amazonaws.com/loom/backups",
        # botocore's default for us-east-1 is the global host, `bkt.s3.amazonaws.com`.
        "https://bkt.s3.us-east-1.amazonaws.com/p",
        "https://s3.us-east-2.amazonaws.com/bkt/pre",
        "http://store.internal:9000/bkt/a",
    ],
)
def test_boto3_lists_and_deletes_at_the_host_the_destination_names(
    boto_clients: None, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    """The outbound host allowlist holds the destination's own host alone, so boto3 must
    send there and nowhere else, whatever region its environment names."""
    monkeypatch.setattr(settings, "content_backup_destination", url)
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "")
    monkeypatch.setattr(settings, "outbound_hosts_implicit", True)
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    dest = backups.destination(url)
    sent: list[str] = []

    class Sent(Exception):
        pass

    def would_send(request: Any, **_: Any) -> None:  # after the guard: the send it let go
        sent.append(request.url)
        raise Sent

    client = object_store.client_at(dest.endpoint, dest.region)
    client.meta.events.register("before-send", would_send)
    with no_sockets():
        with pytest.raises(Sent):
            client.list_objects_v2(Bucket=dest.bucket, Prefix=dest.key("0/1/"))
        with pytest.raises(Sent):
            client.delete_objects(
                Bucket=dest.bucket, Delete={"Objects": [{"Key": dest.key("0/1/x")}]}
            )
    assert {url_host(u) for u in sent} == {url_host(url)}


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("content_backup_destination", "s3://bkt/prefix"),
        ("content_cloud_api_key", "key-without-secret"),
        ("content_cloud_api_key", ":secret"),
        ("content_cloud_api_url", "ftp://api.example"),
    ],
)
def test_the_settings_refuse_a_destination_key_or_api_url_they_cannot_use(
    setting: str, value: str
) -> None:
    with pytest.raises(ValueError, match=f"LOOM_{setting.upper()}"):
        KnowledgeSettings(**{setting: value})


def test_the_settings_take_a_destination_and_a_key() -> None:
    taken = KnowledgeSettings(
        content_backup_destination="https://bkt.s3.us-east-1.amazonaws.com/p",
        content_cloud_api_key="id:secret",
    )
    assert taken.content_backup_destination == "https://bkt.s3.us-east-1.amazonaws.com/p"
    assert KnowledgeSettings().content_backup_destination == ""


def test_the_settings_refuse_a_window_the_batch_logs_cannot_replay() -> None:
    """The oldest backup the window needs started up to a window, an interval and two hours
    ago (a look reports a later one), and the replay reads from an hour before it: all
    within the 9 days the batch logs are kept."""
    assert backups.window_refusal(every=EVERY, window=WINDOW) is None
    assert backups.window_refusal(every=HOUR, window=8 * DAY) is None
    assert backups.window_refusal(every=EVERY, window=8 * DAY) == (
        "a restore from the oldest backup the window needs replays batch logs 219 h old, "
        "and they are kept 9 days"
    )
    with pytest.raises(ValueError, match="LOOM_CONTENT_BACKUP_WINDOW_DAYS: a restore"):
        KnowledgeSettings(content_backup_window_days=8)
    with pytest.raises(ValueError, match="LOOM_CONTENT_BACKUP_WINDOW_DAYS: a restore"):
        KnowledgeSettings(content_backup_window_days=8, content_backup_hours=22)
    assert KnowledgeSettings(content_backup_window_days=8, content_backup_hours=21)
    with pytest.raises(ValueError):
        KnowledgeSettings(content_backup_window_days=9, content_backup_hours=1)


def test_the_batch_logs_are_kept_as_long_as_the_window_check_counts() -> None:
    """The TTL the schema gives `loom.content_batch_logs` is the one `window_refusal`
    counts with."""
    schema = (Path(__file__).parents[2] / "schemas" / "schema.sql").read_text()
    table = schema[schema.index("CREATE TABLE IF NOT EXISTS loom.content_batch_logs") :]
    ttl = re.search(r"\nTTL toDateTime\(written_at\) \+ toIntervalDay\((\d+)\)", table)
    assert ttl is not None and int(ttl[1]) == backups.BATCH_LOG_DAYS


# -- names and start times ---------------------------------------------------------------


def test_a_backup_name_resolves_to_its_start_time_and_kind() -> None:
    started = datetime(2026, 6, 1, 3, 4, 5, 678000, tzinfo=UTC)
    full = backups.backup_name(started, full=True)
    increment = backups.backup_name(started + HOUR, full=False)
    assert (full, increment) == ("20260601T030405Z-full", "20260601T040405Z-incr")
    assert backups.parse(full, complete=True) == Backup(
        full, started.replace(microsecond=0), True, True
    )
    parsed = backups.parse(increment, complete=False)
    assert parsed is not None
    assert parsed.started_at == datetime(2026, 6, 1, 4, 4, 5, tzinfo=UTC)
    assert (parsed.full, parsed.complete) == (False, False)


@pytest.mark.parametrize(
    "name", ["tmp", "20260601T030405Z-diff", "20260601T030405-full", "x20260601T030405Z-full"]
)
def test_a_directory_of_another_name_is_no_backup(name: str) -> None:
    assert backups.parse(name, complete=True) is None


# -- the schedule ------------------------------------------------------------------------


def test_a_shard_with_no_backup_takes_a_full_one() -> None:
    assert _plan([]) == backups.Plan(backups.backup_name(NOW, full=True), None, ())


def test_an_increment_is_taken_on_the_newest_backup() -> None:
    full = _backup(3 * DAY, full=True)
    older = _backup(2 * DAY, full=False)
    newest = _backup(DAY, full=False)
    assert _plan([newest, full, older]) == backups.Plan(
        backups.backup_name(NOW, full=False), newest.name, ()
    )
    assert _plan([full]) == backups.Plan(backups.backup_name(NOW, full=False), full.name, ())


def test_a_restore_that_ended_after_the_newest_backup_makes_one_due() -> None:
    full = _backup(3 * DAY, full=True)
    newest = _backup(HOUR, full=False)
    restored = NOW - 30 * timedelta(minutes=1)
    due = backups.plan([full, newest], (), NOW, every=EVERY, window=WINDOW, restored=restored)
    assert due == backups.Plan(backups.backup_name(NOW, full=False), newest.name, ())
    later = backups.plan([full, newest], (), NOW, every=EVERY, window=WINDOW, restored=NOW - DAY)
    assert later.take is None


def test_no_backup_is_taken_within_the_interval_or_while_one_runs() -> None:
    full = _backup(3 * DAY, full=True)
    assert _plan([full, _backup(EVERY - HOUR, full=False)]).take is None
    running = _backup(HOUR, full=False, complete=False)
    assert _plan([full, running], running=(running.name,)) == backups.Plan()


def test_a_full_backup_is_taken_once_the_last_is_a_window_old() -> None:
    assert _plan([_backup(WINDOW - HOUR, full=True)]).base is not None
    found = [_backup(WINDOW, full=True), _backup(DAY, full=False)]
    assert _plan(found) == backups.Plan(backups.backup_name(NOW, full=True), None, ())


def test_an_incomplete_backup_is_deleted_unless_it_runs() -> None:
    full = _backup(2 * DAY, full=True)
    failed = _backup(DAY, full=False, complete=False)
    running = _backup(HOUR, full=False, complete=False)
    planned = _plan([full, failed, running], running=(running.name,))
    assert planned == backups.Plan(drop=(failed.name,))
    # A failed backup is no base: the next increment is on the newest complete one.
    assert _plan([full, failed]) == backups.Plan(
        backups.backup_name(NOW, full=False), full.name, (failed.name,)
    )


def test_a_chain_is_deleted_once_the_next_full_backup_is_a_window_old() -> None:
    old_full = _backup(WINDOW + 6 * DAY, full=True)
    old_increments = [_backup(WINDOW + d * DAY, full=False) for d in range(1, 6)]
    full = _backup(WINDOW - HOUR, full=True)
    increments = [_backup(d * DAY, full=False) for d in range(1, 6)]
    found = [old_full, *old_increments, full, *increments]
    # The next full backup is under a window old: the old chain still restores the window's
    # first hour.
    assert _plan(found).drop == ()
    later = NOW + HOUR
    dropped = backups.plan(found, (), later, every=EVERY, window=WINDOW).drop
    assert set(dropped) == {old_full.name, *(b.name for b in old_increments)}


def test_increments_with_no_full_backup_before_them_are_deleted() -> None:
    orphans = [_backup(9 * DAY, full=False), _backup(8 * DAY, full=False)]
    full = _backup(3 * DAY, full=True)
    after = _backup(2 * DAY, full=False)
    assert set(_plan([*orphans, full, after]).drop) == {b.name for b in orphans}
    alone = [_backup(2 * DAY, full=False), _backup(DAY, full=False)]
    planned = _plan(alone)
    assert set(planned.drop) == {b.name for b in alone}
    assert planned.take == backups.backup_name(NOW, full=True) and planned.base is None


@pytest.mark.parametrize("every_hours", [1, 24, 48])
@pytest.mark.parametrize("window_days", [1, 7, 14])
def test_hourly_looks_keep_every_time_in_the_window_restorable(
    every_hours: int, window_days: int
) -> None:
    """Hourly looks over five windows, each backup complete within the hour: every kept
    increment's chain runs back to a full backup, a backup started at or before the
    window's start is kept, no older than a window, an interval and the look's hour, and no
    backup is kept past two windows and an interval."""
    every, window = timedelta(hours=every_hours), timedelta(days=window_days)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    kept: dict[str, Backup] = {}
    bases: dict[str, str | None] = {}
    now = start
    while now < start + 5 * window:
        planned = backups.plan(list(kept.values()), (), now, every=every, window=window)
        for name in planned.drop:
            del kept[name]
        if planned.take is not None:
            assert planned.take not in kept
            kept[planned.take] = Backup(planned.take, now, planned.base is None, True)
            bases[planned.take] = planned.base
        for name in kept:
            base = bases[name]
            while base is not None:
                assert base in kept, (now, name, base)
                base = bases[base]
        oldest = min(b.started_at for b in kept.values())
        if now - start >= window:
            assert oldest <= now - window
            # The backup a restore at the window's start replays from.
            needed = max(b.started_at for b in kept.values() if b.started_at <= now - window)
            assert now - needed <= window + every + HOUR
        assert now - oldest <= 2 * window + every
        now += HOUR


@pytest.mark.parametrize(
    ("listing", "late"),
    [
        ([_backup(EVERY + 2 * HOUR, full=True)], False),
        ([_backup(EVERY + 2 * HOUR + timedelta(minutes=1), full=True)], True),
        # A newer backup still running does not count, and no complete one is not late.
        (
            [
                _backup(EVERY + 3 * HOUR, full=True),
                _backup(HOUR, full=False, complete=False),
            ],
            True,
        ),
        ([_backup(3 * EVERY, full=True, complete=False)], False),
        ([], False),
    ],
)
def test_a_due_backup_is_late_past_an_interval_and_two_hours(
    listing: list[Backup], late: bool
) -> None:
    """Later than `window_refusal` counts for the backup due next."""
    assert backups.late(listing, NOW, EVERY) is late


def test_the_late_check_counts_the_workers_interval_and_deadline() -> None:
    """A backup due just after a look at its shard starts at the next one, up to the
    worker's interval and two pass deadlines later (the shard came first in one pass and
    last in the next): within what `late` and `window_refusal` count."""
    spec = registry.worker_spec("content_backups")
    assert spec.interval_seconds == backups._LOOK.total_seconds()
    assert spec.interval_seconds + 2 * spec.deadline_seconds() <= backups._LATE.total_seconds()


def test_a_cloud_schedule_holds_the_window_or_is_refused() -> None:
    def refusal(period: float, retention: float) -> str | None:
        return backups.schedule_refusal(period, retention, every=EVERY, window=WINDOW)

    assert refusal(24, 192) is None
    assert refusal(12, 336) is None
    assert refusal(48, 336) == ("backs up every 48 h, less often than content_backup_hours (24 h)")
    assert refusal(24, 191) == (
        "keeps its backups 191 h, less than its period and content_backup_window_days "
        "together (192 h)"
    )


@pytest.mark.parametrize("period_hours", [1, 12, 24])
def test_a_cloud_retention_the_check_takes_keeps_a_backup_at_the_windows_start(
    period_hours: int,
) -> None:
    """A service that backs up every period and keeps each backup for its retention holds a
    backup at or before the window's start at every hour exactly when the check takes it."""
    period = timedelta(hours=period_hours)

    def always_holds(retention: timedelta) -> bool:
        epoch = datetime(2026, 1, 1, tzinfo=UTC)
        now = epoch + retention + WINDOW
        taken = [epoch + k * period for k in range(int((now - epoch) / period) + 3)]
        # Hourly over two periods: the backups' ages repeat with the period.
        for _ in range(2 * period_hours + 1):
            kept = [t for t in taken if t <= now and now - t < retention]
            if not any(t <= now - WINDOW for t in kept):
                return False
            now += HOUR
        return True

    hours = (period + WINDOW).total_seconds() / 3600
    assert backups.schedule_refusal(period_hours, hours, every=EVERY, window=WINDOW) is None
    assert always_holds(period + WINDOW)
    assert backups.schedule_refusal(period_hours, hours - 1, every=EVERY, window=WINDOW)
    assert not always_holds(period + WINDOW - HOUR)


# -- the destination's listing and deletion ----------------------------------------------


class _Missing(Exception):
    def __init__(self) -> None:
        super().__init__("not found")
        self.response = {"Error": {"Code": "404"}}


@dataclass
class _Bucket:
    """An S3 client over a dict of keys, which lists one common prefix a page."""

    objects: dict[str, bytes]
    calls: list[tuple[str, Any]] = field(default_factory=list)
    refuse: set[str] = field(default_factory=set)
    unreadable: bool = False

    def list_objects_v2(self, **request: Any) -> dict[str, Any]:
        assert request["Bucket"] == "bkt"
        self.calls.append(("list", request.get("ContinuationToken")))
        prefix = request["Prefix"]
        under = sorted(k for k in self.objects if k.startswith(prefix))
        if "Delimiter" not in request:
            page = under[: request["MaxKeys"]]
            return {"Contents": [{"Key": k} for k in page], "IsTruncated": len(under) > len(page)}
        dirs = sorted(
            {
                prefix + k[len(prefix) :].split("/")[0] + "/"
                for k in under
                if "/" in k[len(prefix) :]
            }
        )
        at = int(request.get("ContinuationToken") or 0)
        answer: dict[str, Any] = {"CommonPrefixes": [{"Prefix": d} for d in dirs[at : at + 1]]}
        if at + 1 < len(dirs):
            answer |= {"IsTruncated": True, "NextContinuationToken": str(at + 1)}
        return answer

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.calls.append(("head", Key))
        if self.unreadable:
            raise PermissionError("denied")
        if Key not in self.objects:
            raise _Missing
        return {}

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.calls.append(("delete", Key))
        self.objects.pop(Key, None)
        return {}

    def delete_objects(self, *, Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:
        keys = [o["Key"] for o in Delete["Objects"]]
        assert Delete["Quiet"] is True
        self.calls.append(("delete", tuple(keys)))
        refused = [{"Key": k, "Code": "AccessDenied"} for k in keys if k in self.refuse]
        for k in keys:
            if k not in self.refuse:
                self.objects.pop(k)
        return {"Errors": refused} if refused else {}


def _stored(*paths: str) -> dict[str, bytes]:
    return {f"loom/backups/{p}": b"x" for p in paths}


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> _Bucket:
    found = _Bucket(
        _stored(
            "0/5/20260520T000000Z-full/.backup",
            "0/5/20260520T000000Z-full/data/heads/1.bin",
            "0/5/20260521T000000Z-incr/.backup",
            "0/5/20260522T000000Z-incr/data/heads/1.bin",
            "0/5/scratch/notes.txt",
            "0/51/20260520T000000Z-full/.backup",
            "1/5/20260520T000000Z-full/.backup",
        )
    )

    def client_at(endpoint: str, region: str) -> _Bucket:
        assert (endpoint, region) == ("", "eu-west-1")
        # Its first build imports boto3 and walks the credential chain: never on the loop.
        assert threading.current_thread() is not threading.main_thread()
        return found

    monkeypatch.setattr(store.object_store, "client_at", client_at)
    return found


async def test_the_listing_gives_the_shards_backups_alone_with_their_start(
    bucket: _Bucket,
) -> None:
    listed = await store.listed(DEST, backups.shard_path(0, 5))
    assert listed == [
        Backup("20260520T000000Z-full", datetime(2026, 5, 20, tzinfo=UTC), True, True),
        Backup("20260521T000000Z-incr", datetime(2026, 5, 21, tzinfo=UTC), False, True),
        Backup("20260522T000000Z-incr", datetime(2026, 5, 22, tzinfo=UTC), False, False),
    ]
    # One directory a page: the listing follows every continuation.
    assert [c for c in bucket.calls if c[0] == "list"] == [
        ("list", None),
        ("list", "1"),
        ("list", "2"),
        ("list", "3"),
    ]
    # Only a backup's completeness is read, never a directory of another name's.
    assert [c[1] for c in bucket.calls if c[0] == "head"] == [
        f"loom/backups/0/5/{name}/.backup"
        for name in ("20260520T000000Z-full", "20260521T000000Z-incr", "20260522T000000Z-incr")
    ]
    assert await store.listed(DEST, backups.shard_path(0, 6)) == []


async def test_a_completeness_read_that_fails_fails_the_listing(bucket: _Bucket) -> None:
    bucket.unreadable = True
    with pytest.raises(PermissionError):
        await store.listed(DEST, backups.shard_path(0, 5))


async def test_a_deletion_takes_the_backup_file_first(
    bucket: _Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(object_store, "DELETE_BATCH", 1)
    path = f"{backups.shard_path(0, 5)}/20260520T000000Z-full"
    await store.delete(DEST, path)
    prefix = f"loom/backups/{path}/"
    assert [c for c in bucket.calls if c[0] == "delete"] == [
        ("delete", prefix + ".backup"),
        ("delete", (prefix + "data/heads/1.bin",)),
    ]
    assert not any(k.startswith(prefix) for k in bucket.objects)
    # Its neighbours are untouched.
    assert "loom/backups/0/51/20260520T000000Z-full/.backup" in bucket.objects
    assert [b.name for b in await store.listed(DEST, backups.shard_path(0, 5))] == [
        "20260521T000000Z-incr",
        "20260522T000000Z-incr",
    ]


async def test_an_object_the_store_keeps_fails_the_deletion(bucket: _Bucket) -> None:
    path = f"{backups.shard_path(0, 5)}/20260522T000000Z-incr"
    bucket.refuse.add(f"loom/backups/{path}/data/heads/1.bin")
    with pytest.raises(RuntimeError, match="kept 1 object"):
        await store.delete(DEST, path)


# -- the statements on the shard ---------------------------------------------------------


@dataclass
class _ShardClient:
    names: list[str] = field(default_factory=list)
    newest: dict[str, str] | None = None
    sent: list[tuple[str, Any]] = field(default_factory=list)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return [{"name": n} for n in self.names]

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        self.sent.append((sql, params))
        return self.newest if "backup_newest" in sql else {"now": NOW.replace(tzinfo=None)}

    async def execute(self, sql: str, *, settings: Any) -> None:
        self.sent.append((sql, settings))


async def test_the_running_backups_are_named_by_their_path_under_the_destination() -> None:
    under = f"{DEST.url}/"
    c: Any = _ShardClient(
        names=[
            f"S3('{under}0/5/20260601T110000Z-incr/')",
            f"S3('{under}0/7/20260601T100000Z-full/', '[HIDDEN]', '[HIDDEN]')",
        ]
    )
    assert await store.running(c, under) == {
        "0/5/20260601T110000Z-incr",
        "0/7/20260601T100000Z-full",
    }
    sql, params = c.sent[0]
    assert "status = 'CREATING_BACKUP'" in sql and params == {"under": under}
    assert await store.now(c) == NOW


async def test_the_newest_backup_reads_its_status_and_error() -> None:
    under = f"{DEST.url}/0/5/"
    c: Any = _ShardClient(
        newest={
            "name": f"S3('{under}20260601T110000Z-full/')",
            "status": "BACKUP_FAILED",
            "error": "Code: 497. DB::Exception: ACCESS_DENIED",
        }
    )
    assert await store.newest(c, under) == store.Taken(
        "20260601T110000Z-full", "BACKUP_FAILED", "Code: 497. DB::Exception: ACCESS_DENIED"
    )
    sql, params = c.sent[0]
    # A restore from the destination names its backup the same way: its row is left out.
    assert "'BACKUP_FAILED'" in sql and "RESTOR" not in sql and params == {"under": under}
    assert "ORDER BY start_time DESC LIMIT 1" in sql
    assert await store.newest(_ShardClient(), under) is None  # type: ignore[arg-type]


async def test_a_backup_is_sent_without_a_time_limit() -> None:
    """Fails when a backup is held to the client's read deadline, which ClickHouse counts
    over the whole backup."""
    c: Any = _ShardClient()
    await store.start(c, "shard_a", "S3('u/full/')", None, "loom-x")
    assert c.sent == [
        (store.backup_sql("shard_a", "S3('u/full/')", None, "loom-x"), {"max_execution_time": 0})
    ]


def test_a_backup_statement_names_its_database_target_id_and_base() -> None:
    full = store.backup_sql("shard_a", "S3('u/full/')", None, "loom-content-0-5-full")
    assert full == (
        "/* content:backup */ BACKUP DATABASE `shard_a` TO S3('u/full/') "
        "SETTINGS id = 'loom-content-0-5-full' ASYNC"
    )
    increment = store.backup_sql("shard-a", "S3('u/incr/')", "S3('u/full/')", "loom-x")
    assert increment == (
        "/* content:backup */ BACKUP DATABASE `shard-a` TO S3('u/incr/') "
        "SETTINGS id = 'loom-x', base_backup = S3('u/full/') ASYNC"
    )


# -- a worker pass -----------------------------------------------------------------------


@dataclass
class _Look:
    """The store a pass sees: each shard's listing, the backups running on the warehouse's
    one writer service, each shard's newest backup there, the deletions and the backups
    started."""

    listings: dict[str, list[Backup]] = field(default_factory=dict)
    running: set[str] = field(default_factory=set)
    newest: dict[str, store.Taken] = field(default_factory=dict)
    started: list[tuple[str, str, str | None, str]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    leases: list[str] = field(default_factory=list)
    busy: set[str] = field(default_factory=set)
    broken: set[str] = field(default_factory=set)
    failures: list[tuple[str, str]] = field(default_factory=list)
    idle: int = 0
    restores: content_restores.Restores = field(default_factory=content_restores.Restores)


def _registry(shards: dict[int, str], warehouses: dict[str, str]) -> content_directory._Registry:
    return content_directory._Registry(
        1,
        0.0,
        {n: Shard(n, "pooled", "", w, f"shard_{n}", "active", 1 << 40) for n, w in shards.items()},
        {
            w: Warehouse(w, f"{w}-writer:9440", f"{w}-search:9440", (1, 1), cloud)
            for w, cloud in warehouses.items()
        },
    )


@pytest.fixture
def look(monkeypatch: pytest.MonkeyPatch) -> _Look:
    seen = _Look()
    shard_registry = _registry({1: "ours", 2: "cloud", 3: "ours"}, {"ours": "", "cloud": "svc-1"})

    async def registry() -> content_directory._Registry:
        return shard_registry

    async def writer_client(shard: int) -> str:
        # The shards of one warehouse share its writer service.
        return shard_registry.warehouses[shard_registry.shards[shard].warehouse].writer

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, *, ttl_s: float) -> AsyncIterator[None]:
        assert ttl_s == app.LEASE_TTL_S
        if name in seen.busy:
            raise leases.LeaseBusy(name)
        seen.leases.append(name)
        yield

    async def running(c: str, under: str) -> set[str]:
        assert (c, under) == ("ours-writer:9440", f"{DEST.url}/")
        return set(seen.running)

    async def newest(c: str, under: str) -> store.Taken | None:
        return seen.newest.get(under.removeprefix(f"{DEST.url}/").rstrip("/"))

    async def listed(dest: Destination, path: str) -> list[Backup]:
        assert dest == DEST
        if path in seen.broken:
            raise OSError("the store did not answer")
        return seen.listings.get(path, [])

    async def now(c: str) -> datetime:
        return NOW

    async def start(c: str, database: str, target: str, base: str | None, backup_id: str) -> None:
        seen.started.append((database, target, base, backup_id))
        # The service runs it from now on.
        seen.running.add(target.removeprefix(f"S3('{DEST.url}/").removesuffix("/')"))

    async def delete(dest: Destination, path: str) -> None:
        seen.deleted.append(path)

    def note_failure(e: BaseException, what: str = "") -> None:
        seen.failures.append((what, str(e)))

    def mark_idle() -> None:
        seen.idle += 1

    async def restores() -> content_restores.Restores:
        return seen.restores

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_restores, "restores", restores)
    monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
    for name, fake in (
        ("running", running),
        ("newest", newest),
        ("listed", listed),
        ("now", now),
        ("start", start),
        ("delete", delete),
    ):
        monkeypatch.setattr(store, name, fake)
    monkeypatch.setattr(pass_context, "note_failure", note_failure)
    monkeypatch.setattr(pass_context, "mark_idle", mark_idle)
    monkeypatch.setattr(settings, "content_backup_destination", DEST.url)
    monkeypatch.setattr(settings, "content_backup_hours", 24)
    monkeypatch.setattr(settings, "content_backup_window_days", 7)
    monkeypatch.setattr(settings, "content_backup_concurrency", 2)
    monkeypatch.setattr(settings, "cell_number", 0)
    return seen


async def test_a_pass_backs_up_each_shard_loom_backs_up_under_its_lease(look: _Look) -> None:
    full = _backup(DAY + HOUR, full=True)
    failed = _backup(HOUR, full=False, complete=False)
    look.listings["0/3"] = [full, failed]
    result = await app.run()
    assert result == app.Result(shards=2, started=2, deleted=1)
    # Shard 2's warehouse is backed up by its ClickHouse Cloud service.
    assert look.leases == ["content-backup:1", "content-backup:3"]
    take_full = backups.backup_name(NOW, full=True)
    take_increment = backups.backup_name(NOW, full=False)
    assert look.started == [
        ("shard_1", DEST.target(f"0/1/{take_full}"), None, f"loom-content-0-1-{take_full}"),
        (
            "shard_3",
            DEST.target(f"0/3/{take_increment}"),
            DEST.target(f"0/3/{full.name}"),
            f"loom-content-0-3-{take_increment}",
        ),
    ]
    assert look.deleted == [f"0/3/{failed.name}"]
    assert look.failures == []


async def test_a_shard_a_restore_runs_on_is_left_alone(look: _Look) -> None:
    look.restores = content_restores.Restores(skipped=frozenset({3}))
    assert await app.run() == app.Result(shards=1, started=1)
    assert look.leases == ["content-backup:1"]
    look.restores = content_restores.Restores(skipped=frozenset({1, 3}))
    assert await app.run() == app.Result()
    assert look.idle == 1


def _replaced(monkeypatch: pytest.MonkeyPatch, shards: dict[int, str]) -> None:
    """A registry of `shards` with shard 3 replaced by a whole shard's restore."""
    found = _registry(shards, {"ours": "", "cloud": "svc-1"})
    found.shards[3] = replace(found.shards[3], state=content_directory.REPLACED)

    async def registry() -> content_directory._Registry:
        return found

    monkeypatch.setattr(content_directory, "registry", registry)


async def test_a_replaced_shards_backups_go_once_the_shard_it_was_restored_into_has_one(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replaced(monkeypatch, {1: "ours", 2: "cloud", 3: "ours"})
    full, newest = _backup(3 * DAY, full=True), _backup(HOUR, full=False)
    look.listings["0/3"] = [full, newest]
    look.restores = content_restores.Restores(replaced={3: 1})
    # Shard 1, which shard 3 was restored into, starts its first backup; shard 3 takes
    # none and keeps its own until that one is complete.
    assert await app.run() == app.Result(shards=2, started=1)
    assert look.leases == ["content-backup:1", "content-backup:3"]
    assert [database for database, *_ in look.started] == ["shard_1"]
    assert look.deleted == []
    look.listings["0/1"] = [_backup(HOUR, full=True)]
    assert await app.run() == app.Result(shards=2, deleted=2)
    assert look.deleted == [f"0/3/{full.name}", f"0/3/{newest.name}"]


async def test_a_replaced_shards_backups_go_at_once_when_loom_does_not_back_up_its_successor(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replaced(monkeypatch, {1: "ours", 2: "cloud", 3: "ours"})
    full = _backup(DAY, full=True)
    look.listings["0/3"] = [full]
    # A run on the replaced shard that has not finished leaves it alone.
    look.restores = content_restores.Restores(skipped=frozenset({3}))
    await app.run()
    assert look.leases == ["content-backup:1"] and look.deleted == []
    # Restored into a shard its ClickHouse Cloud service backs up.
    look.restores = content_restores.Restores(replaced={3: 2})
    await app.run()
    assert look.deleted == [f"0/3/{full.name}"]


async def test_a_cell_reads_its_complete_backups_of_a_shard_started_since_a_time(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an org's move into this cell asks of each shard it backs up: a backup a restore
    here can start from."""
    look.listings["0/3"] = [_backup(DAY, full=True), _backup(HOUR, full=False, complete=False)]
    assert await app.backed_up_since(3, None)
    assert await app.backed_up_since(3, NOW - 2 * DAY)
    assert not await app.backed_up_since(3, NOW - DAY)
    assert not await app.backed_up_since(1, None)
    monkeypatch.setattr(settings, "content_backup_destination", "")
    assert not await app.backed_up_since(3, None)


async def test_the_backups_of_a_cell_a_shard_left_are_deleted_and_read_running(
    look: _Look,
) -> None:
    """At removal of an org from cell 5, its backups of the org's dedicated shard 3, which
    no process of cell 5 deletes again, and what the shard's service still takes into
    them."""
    full, incr = _backup(DAY, full=True), _backup(HOUR, full=False)
    look.listings["5/3"] = [full, incr]
    look.listings["0/3"] = [_backup(HOUR, full=True)]
    assert await app.forget_cell(DEST.url, 5, 3) == 2
    assert look.deleted == [f"5/3/{full.name}", f"5/3/{incr.name}"]
    assert not await app.taking("ours-writer:9440", DEST.url, 5, 3)
    look.running |= {"0/3/x", "5/30/x"}
    assert not await app.taking("ours-writer:9440", DEST.url, 5, 3)
    look.running.add(f"5/3/{incr.name}")
    assert await app.taking("ours-writer:9440", DEST.url, 5, 3)


async def test_a_pass_with_only_replaced_shards_and_no_destination_is_idle(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replaced(monkeypatch, {2: "cloud", 3: "ours"})
    monkeypatch.setattr(settings, "content_backup_destination", "")
    assert await app.run() == app.Result()
    assert look.idle == 1 and look.leases == []


async def test_a_shard_restored_since_its_newest_backup_takes_one_at_once(look: _Look) -> None:
    full = _backup(3 * DAY, full=True)
    newest = _backup(HOUR, full=False)
    look.listings["0/3"] = [full, newest]
    assert (await app.run()).started == 1
    look.restores = content_restores.Restores(ended={3: NOW - 30 * timedelta(minutes=1)})
    look.started.clear()
    # Shard 1's full backup from the first look still runs.
    assert (await app.run()).started == 1
    take = backups.backup_name(NOW, full=False)
    assert look.started[0] == (
        "shard_3",
        DEST.target(f"0/3/{take}"),
        DEST.target(f"0/3/{newest.name}"),
        f"loom-content-0-3-{take}",
    )


async def test_a_busy_or_failing_shard_leaves_the_others_backed_up(look: _Look) -> None:
    look.busy.add("content-backup:1")
    look.broken.add("0/3")
    assert await app.run() == app.Result(busy=1)
    assert look.failures == [("content shard 3", "the store did not answer")]
    look.busy.clear()
    assert (await app.run()).started == 1


async def test_a_running_backup_holds_the_next_back(look: _Look) -> None:
    running = _backup(HOUR, full=True, complete=False)
    look.listings["0/1"] = [running]
    look.running.add(f"0/1/{running.name}")
    await app.run()
    assert [s[0] for s in look.started] == ["shard_3"]
    assert look.deleted == []


async def test_a_dropped_shards_backups_go_once_no_look_holds_its_lease(look: _Look) -> None:
    """Fails when a look at the shard that holds its backup lease, and may start a backup of
    it, fails an org deletion's step, which counts a round, where a backup the service takes
    is a wait; or when a backup is deleted while the look holds the lease."""
    dropped = Shard(1, "dedicated", "acme", "ours", "shard_1", "active", 1 << 40)
    full = _backup(HOUR, full=True)
    look.listings["0/1"] = [full]
    look.busy.add("content-backup:1")
    assert await app.forget_dropped(dropped, "ours-writer:9440") is False
    assert look.deleted == []
    look.busy.clear()
    assert await app.forget_dropped(dropped, "ours-writer:9440") is True
    assert look.deleted == [f"0/1/{full.name}"]


@pytest.mark.parametrize(
    ("concurrency", "started"), [(1, ["shard_1"]), (2, ["shard_1", "shard_3"])]
)
async def test_a_service_runs_at_most_the_concurrency_of_backups(
    look: _Look, monkeypatch: pytest.MonkeyPatch, concurrency: int, started: list[str]
) -> None:
    """Shards 1 and 3 share their warehouse's writer service: a look starts a shard's backup
    only while fewer than `content_backup_concurrency` others run there, and still deletes."""
    monkeypatch.setattr(settings, "content_backup_concurrency", concurrency)
    failed = _backup(DAY, full=False, complete=False)
    look.listings["0/3"] = [failed]
    result = await app.run()
    assert [s[0] for s in look.started] == started
    assert result.waiting == 2 - len(started)
    assert look.deleted == [f"0/3/{failed.name}"]


async def test_a_backup_another_shard_runs_holds_a_shard_back_at_one(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_backup_concurrency", 1)
    look.running.add("0/9/20260601T110000Z-full")
    assert await app.run() == app.Result(shards=2, waiting=2)
    assert look.started == []


async def test_a_failed_backup_is_reported_and_taken_again(look: _Look) -> None:
    """A backup its service refused or that failed late is reported as a failed leg, with
    the service's error, and taken again; a written or running one is not reported."""
    failed = _backup(HOUR, full=True, complete=False)
    look.listings["0/1"] = [failed]
    error = "Code: 497. DB::Exception: ACCESS_DENIED"
    look.newest["0/1"] = store.Taken(failed.name, "BACKUP_FAILED", error)
    look.newest["0/3"] = store.Taken(_backup(DAY, full=True).name, store.CREATED, "")
    result = await app.run()
    assert (result.failed, result.started, result.deleted) == (1, 2, 1)
    assert look.failures == [("content shard 1", f"{failed.name} ended BACKUP_FAILED: {error}")]
    assert look.deleted == [f"0/1/{failed.name}"]
    look.failures.clear()
    look.newest["0/1"] = store.Taken(failed.name, "BACKUP_CANCELLED", "")
    assert (await app.run()).failed == 1


@pytest.mark.parametrize(
    ("listing", "overdue", "late"),
    [
        ([_backup(2 * EVERY + HOUR, full=True)], 1, 0),
        # Not overdue, and late: the backup due a day ago starts now.
        ([_backup(2 * EVERY - HOUR, full=True)], 0, 1),
        # No complete backup yet: the first one runs, or its failure is reported.
        ([_backup(3 * EVERY, full=True, complete=False)], 0, 0),
        ([], 0, 0),
    ],
)
async def test_a_shard_whose_newest_complete_backup_is_two_intervals_old_is_reported(
    look: _Look, listing: list[Backup], overdue: int, late: int
) -> None:
    look.listings["0/3"] = listing
    result = await app.run()
    assert (result.overdue, result.late) == (overdue, late)
    noted = [("content shard 3", "no complete backup started in the last 48 h")] * overdue
    noted += [("content shard 3", "the backup due over two hours ago starts only now")] * late
    assert look.failures == noted
    # It is backed up as any other shard is.
    assert [s[0] for s in look.started] == ["shard_1", "shard_3"]


@pytest.mark.parametrize("waits", [True, False])
@pytest.mark.parametrize(
    ("age", "late"), [(EVERY + 2 * HOUR, 0), (EVERY + 2 * HOUR + timedelta(minutes=1), 1)]
)
async def test_a_due_backup_that_waits_or_starts_past_two_hours_is_reported(
    look: _Look, monkeypatch: pytest.MonkeyPatch, waits: bool, age: timedelta, late: int
) -> None:
    """Shard 3's backup falls due an interval after its newest complete one. Within two
    hours after that it waits for a backup another shard runs, or starts, unreported; past
    them either is reported, as the settings' check of the batch logs counts none later."""
    if waits:
        monkeypatch.setattr(settings, "content_backup_concurrency", 1)
        look.running.add("0/9/20260601T110000Z-full")
    look.listings["0/3"] = [_backup(age, full=True)]
    result = await app.run()
    assert (result.waiting, result.late, result.overdue) == (2 * waits, late, 0)
    why = (
        "the backup due over two hours ago waits: its service runs 1 at once"
        if waits
        else "the backup due over two hours ago starts only now"
    )
    assert look.failures == [("content shard 3", why)] * late
    assert [s[0] for s in look.started] == ([] if waits else ["shard_1", "shard_3"])


async def test_a_waiting_shard_two_intervals_old_is_reported_overdue_alone(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_backup_concurrency", 1)
    look.running.add("0/9/20260601T110000Z-full")
    look.listings["0/3"] = [_backup(2 * EVERY + HOUR, full=True)]
    result = await app.run()
    assert (result.waiting, result.late, result.overdue) == (2, 0, 1)
    assert look.failures == [("content shard 3", "no complete backup started in the last 48 h")]


async def test_the_workers_pass_records_the_outcome_once(look: _Look) -> None:
    outcome = await worker.run_pass()
    assert outcome == asdict(app.Result(shards=2, started=2))


async def test_a_pass_with_no_shard_of_its_own_is_idle_and_reads_no_destination(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    clouds = _registry({2: "cloud"}, {"cloud": "svc-1"})

    async def registry() -> content_directory._Registry:
        return clouds

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(settings, "content_backup_destination", "")
    assert await app.run() == app.Result()
    assert look.idle == 1 and look.leases == []


async def test_a_pass_with_a_shard_of_its_own_and_no_destination_fails(
    look: _Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_backup_destination", "")
    with pytest.raises(RuntimeError, match="LOOM_CONTENT_BACKUP_DESTINATION is unset"):
        await app.run()
    assert look.leases == []


# -- the check at boot and in `loom doctor` ----------------------------------------------


@pytest.fixture
def checked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Postgres authority with one warehouse Loom backs up and two Cloud ones; the services
    each read asked for."""
    asked: list[str] = []
    found = _registry({}, {"ours": "", "cloud-b": "svc-b", "cloud-a": "svc-a"})

    async def registry() -> content_directory._Registry:
        return found

    async def configuration(service: str) -> clickhouse_cloud.BackupConfiguration:
        asked.append(service)
        return clickhouse_cloud.BackupConfiguration(24, 336)

    async def restores() -> content_restores.Restores:
        return content_restores.Restores(skipped=frozenset({4}))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_restores, "restores", restores)
    monkeypatch.setattr(clickhouse_cloud, "backup_configuration", configuration)
    monkeypatch.setattr(settings, "content_backup_destination", DEST.url)
    monkeypatch.setattr(settings, "content_backup_hours", 24)
    monkeypatch.setattr(settings, "content_backup_window_days", 7)
    monkeypatch.setattr(settings, "content_cloud_api_key", "id:secret")
    monkeypatch.setattr(settings, "content_cloud_organization", "org-1")
    monkeypatch.setattr(settings, "cell_number", 0)
    return asked


async def test_every_warehouse_holding_a_window_passes(checked: list[str]) -> None:
    assert await app.findings() == []
    assert checked == ["svc-a", "svc-b"]
    await app.check_at_boot()


async def test_a_warehouse_whose_shards_a_restore_replaced_is_not_checked(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _registry({7: "cloud-a", 8: "cloud-b"}, {"cloud-b": "svc-b", "cloud-a": "svc-a"})
    found.shards[7] = replace(found.shards[7], state=content_directory.REPLACED)

    async def registry() -> content_directory._Registry:
        return found

    monkeypatch.setattr(content_directory, "registry", registry)
    # Its service can be gone: its configuration is not read.
    assert await app.findings() == []
    assert checked == ["svc-b"]


async def test_a_replaced_shards_database_left_on_its_service_is_reported(
    checked: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    found = _registry(
        {6: "ours", 7: "ours", 8: "ours", 9: "cloud-a", 10: "gone"},
        {"ours": "", "gone": "", "cloud-a": "a"},
    )
    for n in (6, 7, 8, 10):
        found.shards[n] = replace(found.shards[n], state=content_directory.REPLACED)
    asked: list[int] = []

    async def registry() -> content_directory._Registry:
        return found

    async def restores() -> content_restores.Restores:
        # Shard 8's run has not ended: it drops the database itself.
        return content_restores.Restores(skipped=frozenset({8}), replaced={6: 9, 7: 9, 10: 9})

    async def leftover(lost: Shard) -> content_restore.Leftover | None:
        asked.append(lost.shard)
        if lost.shard == 7:
            raise OSError("connection refused")
        if lost.shard == 10:
            # A host that never answers, as a connect to an unroutable one takes 20 s.
            await asyncio.sleep(60)
        return content_restore.Leftover(lost, None, False, [])  # type: ignore[arg-type]

    async def short(_service: str) -> clickhouse_cloud.BackupConfiguration:
        return clickhouse_cloud.BackupConfiguration(48, 336)

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_restores, "restores", restores)
    monkeypatch.setattr(content_restore, "leftover", leftover)
    monkeypatch.setattr(clickhouse_cloud, "backup_configuration", short)
    monkeypatch.setattr(app, "_PROBE_S", 0.05)
    started = time.monotonic()
    # A service that does not answer has nothing to report, and the doctor's other findings
    # do not wait on it.
    with caplog.at_level(logging.INFO, logger=app.__name__):
        reported = await app.findings()
    assert reported == [
        (
            app.FAIL,
            "content warehouse cloud-a: its ClickHouse Cloud service backs up every 48 h, "
            "less often than content_backup_hours (24 h)",
        ),
        (
            app.WARN,
            "warehouse ours still holds database shard_6 of replaced content shard 6: "
            "`loom content restore --shard 6 --apply` drops it",
        ),
    ]
    assert time.monotonic() - started < 5
    assert asked == [6, 7, 10]
    # The log tells a timeout from a refusal.
    assert "replaced shard 7 not read: OSError('connection refused')" in caplog.text
    assert "replaced shard 10 not read: TimeoutError()" in caplog.text


async def test_a_warehouse_loom_backs_up_with_no_destination_refuses_the_boot(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_backup_destination", "")
    assert await app.findings() == [
        ("FAIL", f"content warehouses ours: {app.NO_DESTINATION}"),
    ]
    with pytest.raises(RuntimeError, match="refusing to start: content warehouses ours"):
        await app.check_at_boot()


async def test_a_destination_with_no_boto3_refuses_the_boot(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(object_store.importlib.util, "find_spec", lambda name: None)
    assert await app.findings() == [
        ("FAIL", "LOOM_CONTENT_BACKUP_DESTINATION needs boto3 (the `aws` extra)"),
    ]
    with pytest.raises(RuntimeError, match="needs boto3"):
        await app.check_at_boot()


async def test_a_destination_with_an_old_boto3_refuses_the_boot(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client's options need botocore 1.36: an older one would fail every pass."""

    def old_config(connect_s: float, read_s: float) -> Any:
        raise TypeError("Got unexpected keyword argument 'request_checksum_calculation'")

    monkeypatch.setattr(object_store.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(object_store, "_client_config", old_config)
    assert await app.findings() == [
        ("FAIL", "LOOM_CONTENT_BACKUP_DESTINATION needs boto3 1.36 or later"),
    ]
    with pytest.raises(RuntimeError, match="needs boto3 1.36 or later"):
        await app.check_at_boot()


async def test_a_cloud_warehouse_with_no_api_key_refuses_the_boot(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_cloud_api_key", "")
    [(grade, text)] = await app.findings()
    assert grade == "FAIL"
    assert text.startswith("content warehouses cloud-a, cloud-b name their ClickHouse Cloud")
    with pytest.raises(RuntimeError, match="refusing to start: content warehouses cloud-a"):
        await app.check_at_boot()
    assert checked == []


async def test_a_cloud_schedule_short_of_the_window_fails_the_doctor_and_warns_at_boot(
    checked: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A change in the Cloud console must not stop every replica at its next restart."""

    async def configuration(service: str) -> clickhouse_cloud.BackupConfiguration:
        if service == "svc-a":
            return clickhouse_cloud.BackupConfiguration(48, 336)
        return clickhouse_cloud.BackupConfiguration(24, 168)

    monkeypatch.setattr(clickhouse_cloud, "backup_configuration", configuration)
    short = [
        "content warehouse cloud-a: its ClickHouse Cloud service backs up every 48 h, "
        "less often than content_backup_hours (24 h)",
        "content warehouse cloud-b: its ClickHouse Cloud service keeps its backups 168 h, "
        "less than its period and content_backup_window_days together (192 h)",
    ]
    assert await app.findings() == [("FAIL", text) for text in short]
    with caplog.at_level(logging.WARNING, logger=app.__name__):
        await app.check_at_boot()
    assert caplog.messages == [f"content backups: {text}" for text in short]


async def test_an_unanswered_cloud_read_warns_once_and_starts(
    checked: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def configuration(service: str) -> clickhouse_cloud.BackupConfiguration:
        checked.append(service)
        raise clickhouse_cloud.CloudApiError("the ClickHouse Cloud API answered 503")

    monkeypatch.setattr(clickhouse_cloud, "backup_configuration", configuration)
    with caplog.at_level(logging.WARNING, logger=app.__name__):
        await app.check_at_boot()
    # The first read that goes unanswered stands for the rest, which are not sent.
    assert checked == ["svc-a"]
    assert caplog.messages == [
        "content backups: content warehouses cloud-a, cloud-b: backup configuration not "
        "read: the ClickHouse Cloud API answered 503"
    ]


async def test_the_doctor_fails_on_a_shard_with_no_recent_complete_backup(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shard whose backups its service refuses has none: the doctor names it, as it names
    one whose newest complete backup started more than two intervals ago."""
    shards = _registry(
        {1: "ours", 3: "ours", 4: "ours", 5: "cloud-a", 6: "ours"},
        {"ours": "", "cloud-a": "svc-a"},
    )
    listings = {
        "0/1": [_backup(EVERY, full=True)],
        "0/3": [_backup(2 * EVERY + HOUR, full=True), _backup(HOUR, full=False, complete=False)],
    }

    async def registry() -> content_directory._Registry:
        return shards

    async def listed(dest: Destination, path: str) -> list[Backup]:
        assert dest == DEST
        return listings.get(path, [])

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(store, "listed", listed)
    monkeypatch.setattr(app.datetimes, "utc_now", lambda: NOW)
    # Shard 4, which a restore runs on, is no finding.
    assert await app.findings() == [
        ("FAIL", "content shards 3, 6: no complete backup started in the last 48 h"),
    ]
    # The boot reads no listing.
    monkeypatch.setattr(store, "listed", None)
    await app.check_at_boot()


async def test_clickhouse_only_checks_no_backup_and_reads_no_backup_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoSettings:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"ClickHouse-only read {name}")

    async def no_registry() -> content_directory._Registry:
        raise AssertionError("ClickHouse-only has no content registry")

    async def no_check() -> None:
        raise AssertionError("ClickHouse-only checks no content backup")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(content_directory, "registry", no_registry)
    monkeypatch.setattr(app, "check_at_boot", no_check)
    monkeypatch.setattr(app, "settings", _NoSettings())
    await boot.start_content_plane()
    assert await app.findings() == []
    assert doctor._content_backups_checks() == []


async def test_the_boot_checks_the_backups_before_it_switches_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps: list[str] = []
    refusing = True

    async def check() -> None:
        steps.append("backups")
        if refusing:
            raise RuntimeError("refusing to start: content warehouses ours")

    async def switch() -> list[Any]:
        steps.append("switches")
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(app, "check_at_boot", check)
    monkeypatch.setattr(model_switch, "start_at_boot", switch)
    with pytest.raises(RuntimeError, match="refusing to start"):
        await boot.start_content_plane()
    assert steps == ["backups"]
    refusing = False
    await boot.start_content_plane()
    assert steps == ["backups", "backups", "switches"]


def test_the_lifespan_checks_the_backups_before_it_enrolls() -> None:
    """A refused boot leaves no participant row behind."""
    wanted = ["boot.start_postgres", "boot.start_content_plane", "register_process"]
    assert [c for c in lifespan_calls() if c in wanted] == wanted


# -- the ClickHouse Cloud API ------------------------------------------------------------


def _api(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response | Exception
) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def new_client(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(clickhouse_cloud, "new_client", new_client)
    monkeypatch.setattr(settings, "content_cloud_api_url", "https://api.example/")
    monkeypatch.setattr(settings, "content_cloud_organization", "org 1")
    monkeypatch.setattr(settings, "content_cloud_api_key", "key-id:key:secret")
    return sent


async def test_the_cloud_api_answers_a_services_backup_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {
        "status": 200,
        "result": {
            "backupPeriodInHours": 24,
            "backupRetentionPeriodInHours": 336,
            "backupStartTime": "02:00",
        },
    }
    sent = _api(monkeypatch, httpx.Response(200, json=body))
    configured = await clickhouse_cloud.backup_configuration("svc/1")
    assert configured == clickhouse_cloud.BackupConfiguration(24.0, 336.0)
    [request] = sent
    assert str(request.url) == (
        "https://api.example/v1/organizations/org%201/services/svc%2F1/backupConfiguration"
    )
    assert (
        request.headers["authorization"]
        == "Basic " + base64.b64encode(b"key-id:key:secret").decode()
    )


async def test_the_cloud_api_answers_a_services_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {
        "status": 200,
        "result": {"id": "bk-1", "status": "done", "startedAt": "2026-06-01T10:00:00Z"},
    }
    sent = _api(monkeypatch, httpx.Response(200, json=body))
    found = await clickhouse_cloud.backup("svc-1", "bk/1")
    assert found == clickhouse_cloud.Backup("bk-1", "done", datetime(2026, 6, 1, 10, tzinfo=UTC))
    [request] = sent
    assert str(request.url) == (
        "https://api.example/v1/organizations/org%201/services/svc-1/backups/bk%2F1"
    )


async def test_the_cloud_api_lists_a_services_backups(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {
        "status": 200,
        "result": [
            {"id": "bk-1", "status": "done", "startedAt": "2026-06-01T10:00:00Z"},
            {"id": "bk-2", "status": "in_progress", "startedAt": "2026-06-02T10:00:00Z"},
        ],
    }
    sent = _api(monkeypatch, httpx.Response(200, json=body))
    found = await clickhouse_cloud.backups("svc/1")
    assert found == [
        clickhouse_cloud.Backup("bk-1", "done", datetime(2026, 6, 1, 10, tzinfo=UTC)),
        clickhouse_cloud.Backup("bk-2", "in_progress", datetime(2026, 6, 2, 10, tzinfo=UTC)),
    ]
    [request] = sent
    assert str(request.url) == (
        "https://api.example/v1/organizations/org%201/services/svc%2F1/backups"
    )


@pytest.mark.parametrize(
    "result", [{}, [{"id": "bk-1", "status": "done"}]], ids=("no list", "no start")
)
async def test_a_backup_list_the_cloud_api_does_not_describe_is_a_cloud_api_error(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> None:
    """Fails when an answer that is no list of backups reads as a service with none, which
    would keep the cutover waiting for one that already completed."""
    _api(monkeypatch, httpx.Response(200, json={"result": result}))
    with pytest.raises(clickhouse_cloud.CloudApiError, match="answered no backup"):
        await clickhouse_cloud.backups("svc-1")


@pytest.mark.parametrize(
    "result",
    [{}, {"id": "bk-1", "status": "done"}, {"id": "bk-1", "status": "done", "startedAt": "x"}],
)
async def test_a_backup_the_cloud_api_does_not_describe_is_a_cloud_api_error(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, Any]
) -> None:
    _api(monkeypatch, httpx.Response(200, json={"result": result}))
    with pytest.raises(clickhouse_cloud.CloudApiError, match="answered no backup"):
        await clickhouse_cloud.backup("svc-1", "bk-1")


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (httpx.Response(401, json={"error": "unauthorized"}), "answered 401"),
        (httpx.Response(200, json={"result": {}}), "answered no backup configuration"),
        (httpx.Response(200, text="<html>"), "answered no backup configuration"),
        (httpx.ConnectError("refused"), "did not answer (ConnectError)"),
    ],
)
async def test_an_unanswered_cloud_read_is_a_cloud_api_error(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response | Exception, text: str
) -> None:
    _api(monkeypatch, answer)
    with pytest.raises(clickhouse_cloud.CloudApiError, match=re.escape(text)):
        await clickhouse_cloud.backup_configuration("svc-1")


# -- the doctor's line -------------------------------------------------------------------


def test_the_doctors_line_names_each_finding_or_passes(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []

    async def close_pool() -> None:
        closed.append(True)

    monkeypatch.setattr(pg, "close_pool", close_pool)
    assert doctor._content_backups_checks() == [
        ("content_backups", doctor.PASS, "every content warehouse holds a backup window")
    ]
    monkeypatch.setattr(settings, "content_backup_destination", "")
    assert doctor._content_backups_checks() == [
        ("content_backups", doctor.FAIL, f"content warehouses ours: {app.NO_DESTINATION}")
    ]
    assert closed == [True, True]


def test_the_doctors_line_warns_when_it_cannot_read(
    checked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def registry() -> content_directory._Registry:
        raise ValueError("invalid literal for int() with base 10: 'se'")

    async def close_pool() -> None:
        return None

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(pg, "close_pool", close_pool)
    [(name, grade, detail)] = doctor._content_backups_checks()
    assert (name, grade) == ("content_backups", doctor.WARN)
    assert detail.endswith(": ValueError") and "'se'" not in detail
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert doctor._content_backups_checks() == []
