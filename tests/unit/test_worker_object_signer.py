"""The source worker signs its reads of a manifest's objects with an object store's
Signature Version 4 itself, as it holds no store client. Each signed request here is
compared with the one botocore signs from the same credential, time and path.

The worker package is not installed beside the server's unit tests: it is imported from
its directory, and botocore is the server's development dependency."""

from __future__ import annotations

import importlib
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Literal

import botocore.auth
import pytest
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.utils import percent_encode

_WORKER = Path(__file__).resolve().parents[2] / "source_worker"
_ALPHABET = "abcXYZ019-_.~ +%=&?#!'()*,;:@$é中ü"


_Addressing = Literal["path", "virtual"]


@pytest.fixture
def objects(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(_WORKER))
    return importlib.import_module("loom_source_worker.objects")


def _cases() -> list[tuple[str, _Addressing, str, bool, datetime]]:
    """Fifty requests: keys of spaces, `+`, `~`, reserved and non-ASCII characters, with
    and without a session token, path and virtual addressing, at times across a year."""
    draw = random.Random(4096)
    cases: list[tuple[str, _Addressing, str, bool, datetime]] = []
    for n in range(50):
        segments = [
            "".join(draw.choice(_ALPHABET) for _ in range(draw.randint(1, 12)))
            for _ in range(draw.randint(1, 4))
        ]
        key = "/".join(segments)
        at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=draw.randrange(366 * 86_400))
        addressing: _Addressing = "virtual" if n % 2 else "path"
        cases.append((key, addressing, f"region-{n % 3}", n % 3 == 0, at))
    return cases


@pytest.mark.parametrize(("key", "addressing", "region", "with_token", "at"), _cases())
def test_the_worker_signs_a_get_as_botocore_does(
    key: str,
    addressing: _Addressing,
    region: str,
    with_token: bool,
    at: datetime,
    monkeypatch: pytest.MonkeyPatch,
    objects: ModuleType,
) -> None:
    ref = objects.ObjectRef("team-recordings", key)
    path = objects.object_path(ref, addressing)
    host = (
        "team-recordings.objects.example.com"
        if addressing == "virtual"
        else "objects.example.com:9443"
    )
    token = "token+acme/session==" if with_token else ""
    ours = objects.sign_get(
        host=host,
        path=path,
        region=region,
        key_id="AKIDEXAMPLEACME",
        secret="acme/secret+key",
        token=token,
        now=at,
    )

    request = AWSRequest(method="GET", url=f"https://{host}{path}")
    request.context["client_config"] = Config(s3={"payload_signing_enabled": False})
    monkeypatch.setattr(botocore.auth, "get_current_datetime", lambda: at)
    signer = S3SigV4Auth(
        Credentials("AKIDEXAMPLEACME", "acme/secret+key", token or None), "s3", region
    )
    signer.add_auth(request)

    assert ours["authorization"] == request.headers["Authorization"]
    assert ours["x-amz-date"] == request.headers["X-Amz-Date"]
    assert ours["x-amz-content-sha256"] == request.headers["X-Amz-Content-SHA256"]
    assert ours.get("x-amz-security-token") == request.headers.get("X-Amz-Security-Token")


def test_the_path_is_the_one_botocore_writes_for_the_key(objects: ModuleType) -> None:
    """Fails when the worker's path encodes a key otherwise than an object store's own
    client writes it, so a key with a space, `+` or a non-ASCII letter is signed for
    another object."""
    for key, *_ in _cases():
        path = objects.object_path(objects.ObjectRef("b-1", key), "path")
        assert path == "/b-1/" + percent_encode(key, safe="/~")
