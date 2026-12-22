"""The governance journal's bucket store on an S3-compatible store (`LOOM_TEST_S3_ENDPOINT`,
skipped without it), each test on a bucket of its own created with object lock, signing
with in-memory audit keys:

- each `seq/` object and each `id/` and `control/` marker is written create-if-absent under
  a compliance-mode retention, and the month data keys under `keys/` under none; a second
  create-if-absent write of an object is refused, its first version cannot be deleted
  before its retention ends, and a version written over it without the condition, or a
  delete marker over it or over the first object, fails verification as overwritten while
  the locked one stays;
- a writer killed between its object and its markers leaves them to the next writer's
  repair, and its record is in the journal once;
- two writers racing on one bucket keep one gap-free chain with each record once;
- 3,000 records append in objects of 64 notes at no less than RATE_FLOOR a second, and the
  case prints the rate and the conditional write's latency;
- `loom doctor`'s setup lines pass on such a bucket and fail on one without object lock or
  versioning.

A compliance-mode version cannot be deleted before its retention ends, so each bucket keeps
its locked objects, for one day, until the store is discarded."""

from __future__ import annotations

import asyncio
import os
import statistics
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import governance_journal_store as journal_store
from server.core import object_store
from server.core.governance_journal_store import BucketStore, Pending, verify_range
from server.settings import settings
from server.workers import governance_journal_drainer as drainer
from server.workers import governance_journal_health as health
from tests.fixtures.governance import AuditKeyRing, genesis_pending, journal_env, outbox_row

pytestmark = pytest.mark.asyncio

PREFIX = "it/originals"
T0 = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
# Records a second the bucket store keeps ahead of: three times a peak of a few removals a
# second.
RATE_FLOOR = 10.0


@dataclass
class Bucket:
    client: Any
    name: str
    ring: AuditKeyRing

    def key(self, journal_key: str) -> str:
        return object_store.journal_location(journal_key).key

    def retention(self, journal_key: str) -> tuple[str, datetime] | None:
        """The object's lock mode and retain-until time, None when it has none."""
        head = self.client.head_object(Bucket=self.name, Key=self.key(journal_key))
        if "ObjectLockMode" not in head:
            return None
        return str(head["ObjectLockMode"]), head["ObjectLockRetainUntilDate"]


def _use(monkeypatch: pytest.MonkeyPatch, endpoint: str, name: str) -> None:
    for field, value in {
        "document_object_store": "s3",
        "document_s3_bucket": name,
        "document_s3_endpoint_url": endpoint,
        "document_s3_region": "us-east-1",
        "document_s3_prefix": PREFIX,
        "governance_journal_store": "",
        "governance_journal_object_lock_days": 1,
    }.items():
        monkeypatch.setattr(settings, field, value)
    object_store._client_for.cache_clear()


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[Bucket]:
    endpoint = os.environ.get("LOOM_TEST_S3_ENDPOINT") or pytest.skip("needs LOOM_TEST_S3_ENDPOINT")
    import boto3

    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_DEFAULT_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(name, value)
    client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
    name = f"loom-it-journal-{uuid.uuid4().hex[:12]}"
    client.create_bucket(Bucket=name, ObjectLockEnabledForBucket=True)
    _use(monkeypatch, endpoint, name)
    ring = journal_env(monkeypatch)
    yield Bucket(client, name, ring)
    object_store._client_for.cache_clear()
    journal_store._reset_for_tests()


def _rows(n: int, *, start: datetime = T0) -> list[Pending]:
    return [Pending.from_row(outbox_row(start + timedelta(milliseconds=i))) for i in range(n)]


async def _record_ids(st: BucketStore) -> list[str]:
    return [r.record_id async for r in st.read()]


async def test_records_and_markers_are_written_once_under_compliance_lock(bucket: Bucket) -> None:
    """Fails when a record object or a marker is written without a compliance retention, a
    data key with one, when the store takes a second create-if-absent write, or when the
    locked first version of a record object can be deleted or replaced unnoticed."""
    from botocore.exceptions import ClientError

    st = BucketStore()
    await st.ping()  # the store refuses a second create-if-absent write of the probe
    await st.append([genesis_pending(bucket.ring)])
    rows = _rows(3)
    done = await st.append(rows)
    assert [p.record_id for p in done.items] == [p.record_id for p in rows]

    floor = datetime.now(UTC) + timedelta(hours=23)
    for key in (
        f"seq/{1:020d}",
        f"seq/{2:020d}",
        f"id/{rows[0].record_id}",
        f"control/{1:020d}-{1:020d}",
    ):
        retention = bucket.retention(key)
        assert retention is not None, key
        assert retention[0] == "COMPLIANCE" and retention[1] > floor, (key, retention)
    month = datetime.now(UTC).strftime("%Y-%m")
    assert bucket.retention(f"keys/data/{month}") is None

    first = object_store.journal_location(f"seq/{1:020d}")
    async with object_store.transfer() as lease:
        assert not await object_store.put_if_absent(
            first, b"forged", retain_until=None, lease=lease
        )
    version = bucket.client.head_object(Bucket=bucket.name, Key=first.key)["VersionId"]
    with pytest.raises(ClientError) as refused:
        bucket.client.delete_object(Bucket=bucket.name, Key=first.key, VersionId=version)
    assert refused.value.response["Error"]["Code"] == "AccessDenied"
    assert (await verify_range(BucketStore(read_only=True))).ok

    # A writer that skips the condition makes a newer version, and a delete without a
    # version id a delete marker: verification refuses either, and the locked version
    # they hide is still there to restore.
    second = object_store.journal_location(f"seq/{2:020d}")
    held = bucket.client.get_object(Bucket=bucket.name, Key=second.key)["Body"].read()
    bucket.client.put_object(
        Bucket=bucket.name, Key=second.key, Body=held.replace(b'"team"', b'"tean"', 1)
    )
    broken = await verify_range(BucketStore(read_only=True))
    assert (broken.ok, broken.broken_seq, broken.reason) == (False, 2, "overwritten")
    bucket.client.delete_object(Bucket=bucket.name, Key=second.key)
    broken = await verify_range(BucketStore(read_only=True))
    assert (broken.ok, broken.broken_seq, broken.reason) == (False, 2, "overwritten")
    versions = bucket.client.list_object_versions(Bucket=bucket.name, Prefix=second.key)
    assert len(versions["Versions"]) == 2 and len(versions["DeleteMarkers"]) == 1
    # One over the first object hides every record from the head probe: the journal reads
    # as empty, which verification refuses as well.
    bucket.client.delete_object(Bucket=bucket.name, Key=first.key)
    broken = await verify_range(BucketStore(read_only=True))
    assert (broken.ok, broken.broken_seq, broken.reason) == (False, 1, "overwritten")


async def test_a_writer_killed_between_its_object_and_markers_is_repaired_by_the_next(
    bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the next writer neither finds the record nor writes its marker: the record
    would be appended a second time."""
    first = BucketStore()
    await first.append([genesis_pending(bucket.ring)])
    (row,) = _rows(1)
    mark = BucketStore._mark

    async def killed(self: BucketStore, n: int, records: Any) -> int:
        raise RuntimeError("killed after its object")

    monkeypatch.setattr(BucketStore, "_mark", killed)
    with pytest.raises(RuntimeError, match="killed"):
        await first.append([row])
    monkeypatch.setattr(BucketStore, "_mark", mark)

    following = BucketStore()
    assert await following.holds([row.record_id]) == set()
    assert await following.repair() == 1
    assert await following.holds([row.record_id]) == {row.record_id}
    again = await following.append([row])
    assert again.items == () and again.head is not None and again.head.seq == 2
    assert (await _record_ids(following)).count(row.record_id) == 1
    assert (await verify_range(following)).ok


async def test_two_writers_racing_on_one_bucket_keep_one_chain(bucket: Bucket) -> None:
    """Fails when two writers both take an object number, or one drops the other's records:
    the store's refusal of the second create-if-absent write is the only arbiter."""
    one, two = BucketStore(), BucketStore()
    await one.append([genesis_pending(bucket.ring)])
    mine, theirs = _rows(70), _rows(70, start=T0 + timedelta(minutes=1))
    a, b = await asyncio.gather(one.append(mine), two.append(theirs))
    assert {p.record_id for p in a.items} == {p.record_id for p in mine}
    assert {p.record_id for p in b.items} == {p.record_id for p in theirs}
    ids = await _record_ids(BucketStore(read_only=True))
    assert len(ids) == len(set(ids)) == 141
    assert (await verify_range(BucketStore(read_only=True))).ok


async def test_the_store_appends_three_thousand_records_above_the_rate_floor(
    bucket: Bucket, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the bucket store appends below RATE_FLOOR records a second, the drain it
    keeps ahead of; prints the rate and the latency of the record objects' writes."""
    st = BucketStore()
    await st.append([genesis_pending(bucket.ring)])
    took: list[float] = []
    put = object_store.put_if_absent

    async def timed(loc: object_store.Location, data: bytes, **kw: Any) -> bool:
        started = time.perf_counter()
        try:
            return await put(loc, data, **kw)
        finally:
            if "/seq/" in loc.key:
                took.append(time.perf_counter() - started)

    monkeypatch.setattr(object_store, "put_if_absent", timed)
    rows = _rows(3_000)
    started = time.perf_counter()
    for i in range(0, len(rows), drainer.APPEND_BATCH):
        batch = rows[i : i + drainer.APPEND_BATCH]
        assert await st.holds([p.record_id for p in batch]) == set()
        await st.append(batch)
    rate = len(rows) / (time.perf_counter() - started)
    median, p95 = statistics.median(took), statistics.quantiles(took, n=20)[-1]
    with capsys.disabled():
        print(
            f"\ngovernance journal bucket: {rate:.0f} records/s; record object write "
            f"median {median * 1000:.0f} ms, p95 {p95 * 1000:.0f} ms over {len(took)} writes"
        )
    head = await st.head()
    assert head is not None and head.seq == 3_001
    # Each append call fills its own objects: none was refused and written again.
    per_call = -(-drainer.APPEND_BATCH // journal_store.NOTES_PER_OBJECT)
    assert head.object == 1 + len(rows) // drainer.APPEND_BATCH * per_call == 1 + len(took)
    assert rate >= RATE_FLOOR, rate
    assert (await verify_range(BucketStore(read_only=True))).ok


async def test_doctors_setup_lines_pass_on_a_locked_bucket_and_fail_on_a_plain_one(
    bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a setup read does not run against the store's API, passes a bucket with
    no object lock or no versioning, or fails the bucket the journal needs."""
    bucket.client.put_bucket_lifecycle_configuration(
        Bucket=bucket.name,
        LifecycleConfiguration={
            "Rules": [
                {
                    "ID": "noncurrent",
                    "Status": "Enabled",
                    "Filter": {"Prefix": f"{PREFIX}/"},
                    "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
                }
            ]
        },
    )
    lines = await health.store_setup("bucket")
    assert {grade for grade, _ in lines} == {"PASS"}, lines

    plain = f"loom-it-plain-{uuid.uuid4().hex[:12]}"
    bucket.client.create_bucket(Bucket=plain)
    monkeypatch.setattr(settings, "document_s3_bucket", plain)
    journal_store._reset_for_tests()
    try:
        graded = {text: grade for grade, text in await health.store_setup("bucket")}
    finally:
        left = bucket.client.list_objects_v2(Bucket=plain).get("Contents", [])
        for found in left:
            bucket.client.delete_object(Bucket=plain, Key=found["Key"])
        bucket.client.delete_bucket(Bucket=plain)
    assert graded[f"object lock is not enabled on the bucket; see {health.STORE_DOCS}"] == "FAIL"
    assert graded[f"versioning is not enabled on the bucket; see {health.STORE_DOCS}"] == "FAIL"
