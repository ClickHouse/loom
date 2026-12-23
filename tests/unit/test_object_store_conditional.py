"""The bucket calls the governance journal makes: a create-if-absent write that answers
False where an object is (412) or is being written (409) and passes its compliance lock,
an existence check that maps a missing key to False, a write only over the version read,
a delete of every version, or every earlier version, of an unlocked object, a listing of
every version and delete marker under a prefix, page by page, and the bucket's object lock
configuration. Every other refusal is an ObjectStoreError, never a quiet False.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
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
        self.written = 0

    def put_object(self, **kw: Any) -> dict:
        self.puts.append(kw)
        if self.fail == "put":
            raise _client_error("AccessDenied")
        if base64.b64encode(hashlib.sha256(kw["Body"]).digest()).decode() != kw["ChecksumSHA256"]:
            raise _client_error("BadDigest")
        if "ObjectLockMode" in kw and kw.get("ChecksumAlgorithm") != "SHA256":
            # S3 refuses a write with a retention unless it names its checksum's algorithm.
            raise _client_error("MissingUploadObjectWithObjectLockHeaders")
        key = kw["Key"]
        if kw.get("IfNoneMatch") == "*":
            if key in self.racing:
                raise _client_error("ConditionalRequestConflict")
            if key in self.objects:
                raise _client_error("PreconditionFailed")
        if "IfMatch" in kw:
            if key not in self.objects:
                raise _client_error("NoSuchKey")
            if kw["IfMatch"] != self._tag(key):
                raise _client_error("PreconditionFailed")
        self.objects[key] = kw["Body"]
        self.written += 1
        self.versions.setdefault(key, []).append(f"v{self.written}")
        return {}

    def _tag(self, key: str) -> str:
        return f'"{self.versions[key][-1]}"'

    def get_object(self, *, Bucket: str, Key: str) -> dict:
        if Key not in self.objects:
            raise _client_error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key]), "ETag": self._tag(Key)}

    def head_object(self, *, Bucket: str, Key: str) -> dict:
        if self.fail == "head":
            raise _client_error("InternalError")
        if Key not in self.objects:
            raise _client_error("404")
        return {}

    def list_object_versions(self, *, Bucket: str, Prefix: str, **_: Any) -> dict:
        return {
            "Versions": [
                {"Key": k, "VersionId": v, "IsLatest": v == vs[-1]}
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


def test_journal_objects_sit_beside_the_originals_root(s3: ConditionalS3) -> None:
    """Fails when the journal's objects sit under the originals' root, where every walk of
    the originals, and an org named `governance-journal`, would list them."""
    loc = object_store.journal_location("seq/00000000000000000001")
    assert (loc.bucket, loc.key) == (
        BUCKET,
        "loom/originals-governance-journal/seq/00000000000000000001",
    )
    assert not loc.key.startswith(object_store.root_prefix())
    assert object_store.scope_of(loc.key) is None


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
    # A locked write names its checksum's algorithm, or the store refuses it.
    assert sent["ChecksumAlgorithm"] == "SHA256"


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


def test_a_replace_writes_only_over_the_version_read_and_drops_the_earlier_ones(
    s3: ConditionalS3,
) -> None:
    """Fails when a rewrite lands over a version written since it was read, or leaves the
    earlier version (the value under the retired root) in the bucket."""
    key = object_store.journal_location("keys/data/2026-03")
    other = object_store.journal_location("keys/data/2026-04")
    _put(key, b"old", None)
    _put(other, b"kept", None)
    body, tag = asyncio.run(object_store.read_tagged(key)) or (b"", "")
    assert body == b"old"

    async def replace(data: bytes, tag: str) -> bool:
        async with object_store.transfer() as lease:
            return await object_store.put_if_match(key, data, tag, lease=lease)

    assert asyncio.run(replace(b"new", tag))
    assert s3.puts[-1]["IfMatch"] == tag
    assert not asyncio.run(replace(b"stale", tag))  # the version read is no longer current
    assert s3.objects[key.key] == b"new"
    asyncio.run(object_store.delete_noncurrent(key))
    assert len(s3.versions[key.key]) == 1 and s3.objects[key.key] == b"new"
    assert len(s3.versions[other.key]) == 1
    asyncio.run(object_store.delete_versions(key))
    assert asyncio.run(object_store.read_tagged(key)) is None
    assert not asyncio.run(replace(b"gone", tag))  # gone meanwhile: no write
    s3.fail = "put"
    with pytest.raises(object_store.ObjectStoreError):
        asyncio.run(replace(b"x", tag))


def test_object_lock_reads_the_configuration(s3: ConditionalS3) -> None:
    assert asyncio.run(object_store.object_lock_async(BUCKET)) == {}
    s3.lock = {"ObjectLockEnabled": "Enabled"}
    assert asyncio.run(object_store.object_lock_async(BUCKET)) == {"ObjectLockEnabled": "Enabled"}


def test_versions_under_lists_versions_and_delete_markers_page_by_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a listing of versions stops at its first page, leaves out delete markers,
    or resumes from anywhere but the markers the store named."""
    pages: list[dict[str, Any]] = [
        {
            "Versions": [{"Key": "j/seq/2", "VersionId": "a"}, {"Key": "j/seq/1"}],
            "DeleteMarkers": [{"Key": "j/seq/1"}],
            "IsTruncated": True,
            "NextKeyMarker": "j/seq/2",
            "NextVersionIdMarker": "a",
        },
        {"Versions": [{"Key": "j/seq/2", "VersionId": "b"}], "IsTruncated": False},
    ]
    sent: list[dict[str, Any]] = []

    class Paged:
        def list_object_versions(self, **kw: Any) -> dict[str, Any]:
            sent.append(kw)
            if len(sent) > len(pages):
                raise _client_error("InternalError")
            return pages[len(sent) - 1]

    monkeypatch.setattr(object_store, "_client", lambda: Paged())

    async def listed(after: str) -> list[list[tuple[str, bool]]]:
        return [page async for page in object_store.versions_under(BUCKET, "j/seq/", after=after)]

    assert asyncio.run(listed("j/seq/0")) == [
        [("j/seq/1", False), ("j/seq/1", True), ("j/seq/2", False)],
        [("j/seq/2", False)],
    ]
    assert [(kw.get("KeyMarker"), kw.get("VersionIdMarker")) for kw in sent] == [
        ("j/seq/0", None),
        ("j/seq/2", "a"),
    ]
    with pytest.raises(object_store.ObjectStoreError):
        asyncio.run(listed(""))
