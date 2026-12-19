"""The doctor's `document_bucket_lifecycle` line: an erased or removed original leaves a
versioned document bucket only when a lifecycle rule expires its noncurrent versions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from server.cli import doctor
from server.core import object_store

PREFIX = "loom/"


def _rule(days: Any = 1, *, status: str = "Enabled", **scope: Any) -> dict[str, Any]:
    return {"Status": status, "NoncurrentVersionExpiration": {"NoncurrentDays": days}, **scope}


@pytest.mark.parametrize(
    ("rules", "days"),
    [
        ([_rule(Filter={})], 1),
        ([_rule(3, Filter={"Prefix": "lo"}), _rule(2, Prefix="")], 2),
        ([_rule(5, Filter={"And": {"Prefix": "loom/"}})], 5),
        ([_rule(Filter={"Prefix": "other/"})], None),
        ([_rule(Filter={"Tag": {"Key": "k", "Value": "v"}})], None),
        ([_rule(Filter={"And": {"Prefix": "loom/", "Tags": []}})], None),
        ([_rule(status="Disabled", Filter={})], None),
        ([_rule(0, Filter={})], None),
        ([_rule(True, Filter={})], None),
        (
            [
                {
                    "Status": "Enabled",
                    "Filter": {},
                    "NoncurrentVersionExpiration": {
                        "NoncurrentDays": 1,
                        "NewerNoncurrentVersions": 3,
                    },
                }
            ],
            None,
        ),
        ([{"Status": "Enabled", "Filter": {}, "Expiration": {"Days": 1}}], None),
    ],
)
def test_a_rule_covers_the_prefix_only_when_it_expires_every_noncurrent_version_there(
    rules: list[dict[str, Any]], days: int | None
) -> None:
    assert object_store.covering_days({"Rules": rules}, PREFIX) == days


def _refused(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "no"}}, "Get")


class _Bucket:
    def __init__(self, versioning: Any, lifecycle: Any = None) -> None:
        self.versioning, self.lifecycle = versioning, lifecycle

    def get_bucket_versioning(self, Bucket: str) -> dict[str, str]:
        if isinstance(self.versioning, Exception):
            raise self.versioning
        return {"Status": self.versioning} if self.versioning else {}

    def get_bucket_lifecycle_configuration(self, Bucket: str) -> Any:
        if isinstance(self.lifecycle, Exception):
            raise self.lifecycle
        return self.lifecycle


@pytest.mark.parametrize(
    ("bucket", "grade", "words"),
    [
        (_Bucket(""), "PASS", "not versioned"),
        (_Bucket("Enabled", {"Rules": [_rule(1, Filter={})]}), "PASS", "after 1 day"),
        (_Bucket("Suspended", _refused("NoSuchLifecycleConfiguration")), "FAIL", "NoncurrentDays"),
        (_Bucket("Enabled", {"Rules": [_rule(Filter={"Prefix": "x/"})]}), "FAIL", "no noncurrent"),
        (_Bucket(_refused("AccessDenied")), "WARN", "grant s3:GetBucketVersioning"),
        (
            _Bucket("Enabled", _refused("AccessDenied")),
            "WARN",
            "grant s3:GetLifecycleConfiguration",
        ),
        (_Bucket(_refused("NoSuchBucket")), "WARN", "unreadable (NoSuchBucket)"),
        (_Bucket("Enabled", EndpointConnectionError(endpoint_url="x")), "WARN", "(EndpointConn"),
    ],
)
def test_the_doctor_grades_the_bucket_and_never_names_it(
    monkeypatch: pytest.MonkeyPatch, bucket: _Bucket, grade: str, words: str
) -> None:
    monkeypatch.setattr(object_store, "_client", lambda: bucket)
    monkeypatch.setattr(object_store, "root_prefix", lambda: PREFIX)
    settings = SimpleNamespace(document_s3_bucket="acme-originals")
    name, got, detail = doctor._doctor_bucket_lifecycle_check(settings)
    assert (name, got) == ("document_bucket_lifecycle", getattr(doctor, grade))
    assert words in detail and "acme-originals" not in detail
    # A permission is named only for a read the store denied.
    assert ("grant" in detail) == ("AccessDenied" in detail)


def test_no_document_bucket_passes() -> None:
    settings = SimpleNamespace(document_s3_bucket="")
    assert doctor._doctor_bucket_lifecycle_check(settings)[1] == doctor.PASS
