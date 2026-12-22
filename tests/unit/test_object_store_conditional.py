"""The bucket calls the governance journal makes: a create-if-absent write that answers
False where an object is (412) or is being written (409) and passes its compliance lock,
an existence check that maps a missing key to False, a delete of every version of an
unlocked object, and the bucket's object lock configuration. Every other refusal is an
ObjectStoreError, never a quiet False.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import object_store

BUCKET = "acme-originals"


def _client_error(code: str) -> Exception:
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code}}, "S3")


class ConditionalS3:
    """The conditional and versioned calls, over one dict of current objects and a list
    of versions per key."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.versions: dict[str, list[str]] = {}
        self.puts: list[dict[str, Any]] = []
        self.racing: set[str] = set()  # keys another request is writing
        self.fail: str = ""
        self.lock: dict[str, Any] | None = None

    def put_object(self, **kw: Any) -> dict:
        self.puts.append(kw)
        if self.fail == "put":
            raise _client_error("AccessDenied")
        if base64.b64encode(hashlib.sha256(kw["Body"]).digest()).decode() != kw["ChecksumSHA256"]:
            raise _client_error("BadDigest")
        key = kw["Key"]
        if kw.get("IfNoneMatch") == "*":
            if key in self.racing:
                raise _client_error("ConditionalRequestConflict")
            if key in self.objects:
                raise _client_error("PreconditionFailed")
        self.objects[key] = kw["Body"]
        self.versions.setdefault(key, []).append(f"v{len(self.versions.get(key, []))}")
        return {}

    def head_object(self, *, Bucket: str, Key: str) -> dict:
        if self.fail == "head":
            raise _client_error("InternalError")
        if Key not in self.objects:
            raise _client_error("404")
        return {}

    def list_object_versions(self, *, Bucket: str, Prefix: str, **_: Any) -> dict:
        return {
            "Versions": [
                {"Key": k, "VersionId": v}
                for k, vs in self.versions.items()
                if k.startswith(Prefix)
                for v in vs
            ],
            "IsTruncated": False,
        }

    def delete_objects(self, *, Bucket: str, Delete: dict) -> dict:
        for o in Delete["Objects"]:
            self.versions[o["Key"]].remove(o["VersionId"])
            if not self.versions[o["Key"]]:
                self.objects.pop(o["Key"], None)
        return {}

    def get_object_lock_configuration(self, *, Bucket: str) -> dict:
        if self.lock is None:
            raise _client_error("ObjectLockConfigurationNotFoundError")
        return {"ObjectLockConfiguration": self.lock}


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch, settings_override: Any) -> ConditionalS3:
    fake = ConditionalS3()
    monkeypatch.setattr(object_store, "_client", lambda: fake)
    settings_override(
        document_object_store="s3", document_s3_bucket=BUCKET, document_s3_prefix="loom/originals"
    )
    return fake


def _put(loc: object_store.Location, data: bytes, retain_until: datetime | None) -> bool:
    async def go() -> bool:
        async with object_store.transfer() as lease:
            return await object_store.put_if_absent(
                loc, data, retain_until=retain_until, lease=lease
            )

    return asyncio.run(go())


def test_journal_objects_sit_under_the_originals_root(s3: ConditionalS3) -> None:
    loc = object_store.journal_location("seq/00000000000000000001")
    assert (loc.bucket, loc.key) == (
        BUCKET,
        "loom/originals/governance-journal/seq/00000000000000000001",
    )


def test_create_if_absent_writes_once_under_its_lock(s3: ConditionalS3) -> None:
    loc = object_store.journal_location("seq/00000000000000000001")
    until = datetime(2027, 1, 1, tzinfo=UTC)
    assert _put(loc, b"first", until) is True
    assert _put(loc, b"second", until) is False
    assert s3.objects[loc.key] == b"first"
    sent = s3.puts[0]
    assert sent["IfNoneMatch"] == "*"
    assert sent["ObjectLockMode"] == "COMPLIANCE"
    assert sent["ObjectLockRetainUntilDate"] == until


def test_an_unlocked_write_sends_no_lock(s3: ConditionalS3) -> None:
    assert _put(object_store.journal_location("probe/a"), b"", None) is True
    assert "ObjectLockMode" not in s3.puts[0]
    assert "ObjectLockRetainUntilDate" not in s3.puts[0]


def test_a_write_racing_another_answers_false(s3: ConditionalS3) -> None:
    loc = object_store.journal_location("seq/00000000000000000065")
    s3.racing.add(loc.key)
    assert _put(loc, b"x", datetime.now(UTC) + timedelta(days=1)) is False


def test_any_other_refusal_raises(s3: ConditionalS3) -> None:
    s3.fail = "put"
    with pytest.raises(object_store.ObjectStoreError):
        _put(object_store.journal_location("seq/00000000000000000001"), b"x", None)


def test_exists_maps_a_missing_key_and_raises_on_a_failure(s3: ConditionalS3) -> None:
    loc = object_store.journal_location("id/0b6f7f9e-3c2a-4a41-9d63-8f1d2c3b4a5e")
    assert asyncio.run(object_store.exists(loc)) is False
    _put(loc, b"1", None)
    assert asyncio.run(object_store.exists(loc)) is True
    s3.fail = "head"
    with pytest.raises(object_store.ObjectStoreError):
        asyncio.run(object_store.exists(loc))


def test_delete_versions_removes_every_version(s3: ConditionalS3) -> None:
    probe = object_store.journal_location("probe/a")
    other = object_store.journal_location("probe/ab")
    _put(probe, b"", None)
    _put(other, b"", None)
    asyncio.run(object_store.delete_versions(probe))
    assert probe.key not in s3.objects
    assert other.key in s3.objects
    asyncio.run(object_store.delete_versions(probe))  # nothing left: no call fails


def test_object_lock_reads_the_configuration(s3: ConditionalS3) -> None:
    assert object_store.object_lock(BUCKET) == {}
    s3.lock = {"ObjectLockEnabled": "Enabled"}
    assert object_store.object_lock(BUCKET) == {"ObjectLockEnabled": "Enabled"}
