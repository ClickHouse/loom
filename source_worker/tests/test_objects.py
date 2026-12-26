"""The object reader over a scripted store: which keys a profile reads, the signed
request, the pinned address, and what each answer of the store becomes. No test sends a
request."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker.objects import (
    CHUNK_BYTES,
    ERROR_BODY_BYTES,
    ObjectReader,
    ObjectRef,
    ObjectsConfig,
    allowed,
    object_path,
    parse_object_uri,
    read_credential,
)
from loom_source_worker.sync_types import (
    ObjectMismatch,
    ObjectMissing,
    ObjectRefused,
    OriginalRow,
    ReaderError,
    SignatureRefused,
)
from object_fakes import KEY_ID, PIN, SECRET, Bucket, credential, objects_block
from pydantic import ValidationError

_AT = datetime(2026, 1, 5, 12, 30, tzinfo=UTC)


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    return credential(tmp_path / "objects.json")


def _config(key_file: Path, **keys: Any) -> ObjectsConfig:
    return ObjectsConfig.model_validate_json(json.dumps(objects_block(key_file, **keys)))


def _reader(config: ObjectsConfig, bucket: Bucket) -> ObjectReader:
    return ObjectReader(config, lambda host: bucket, bucket.resolve, lambda: _AT)


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


async def _refused(call: Any) -> str:
    with pytest.raises(ReaderError) as refused:
        await call
    return refused.value.code


@pytest.mark.parametrize(
    "uri",
    [
        "s3://team-recordings/calls/a.mp3",
        "s3://team-recordings/calls/Board Review 2024.MP3",
        "s3://a.b-c/x",
        "s3://team-recordings/calls/..x/.hidden",
        "s3://team-recordings/" + "k" * 1024,
    ],
)
def test_a_well_formed_object_uri_parses(uri: str) -> None:
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    assert parse_object_uri(uri) == ObjectRef(bucket, key)


@pytest.mark.parametrize(
    "uri",
    [
        "https://team-recordings/calls/a.mp3",
        "s3://team-recordings",
        "s3://team-recordings/",
        "s3://Team-Recordings/calls/a.mp3",
        "s3://ab/calls/a.mp3",
        "s3://team-recordings/calls/../secrets/a.mp3",
        "s3://team-recordings/calls/./a.mp3",
        "s3://team-recordings/calls//a.mp3",
        "s3://team-recordings/calls/a.mp3/",
        "s3://team-recordings/calls\\a.mp3",
        "s3://team-recordings/calls/a\x00.mp3",
        "s3://team-recordings/calls/a\x85.mp3",
        "s3://team-recordings/calls/\ud800.mp3",
        "s3://team-recordings/" + "k" * 1025,
        "s3://team-recordings/" + "é" * 513,
    ],
)
def test_a_key_a_store_might_read_elsewhere_is_refused(uri: str) -> None:
    """Fails when a key with a `.` or `..` segment, an empty segment, a backslash, a
    control character or past the byte bound parses: a store that normalizes paths would
    read outside the prefix."""
    assert parse_object_uri(uri) is None


def test_a_prefix_admits_only_the_keys_that_start_with_it(key_file: Path) -> None:
    config = _config(key_file)
    assert allowed(config, ObjectRef("team-recordings", "calls/x"))
    assert allowed(config, ObjectRef("team-recordings", "talks/y/z.mp4"))
    assert not allowed(config, ObjectRef("team-recordings", "calls"))
    assert not allowed(config, ObjectRef("team-recordings", "callsx/a"))
    assert not allowed(config, ObjectRef("other-bucket", "calls/x"))
    whole = _config(key_file, buckets=[{"bucket": "team-recordings", "prefixes": [""]}])
    assert allowed(whole, ObjectRef("team-recordings", "anything/at/all"))


def test_the_path_encodes_each_segment_but_its_unreserved_characters() -> None:
    """Fails when the canonical URI encodes a space, `+`, `%` or a non-ASCII letter
    otherwise than the store reads it, or encodes `~` or `/`."""
    ref = ObjectRef("team-recordings", "calls/a b+c~d%e/ré.mp3")
    assert object_path(ref, "path") == "/team-recordings/calls/a%20b%2Bc~d%25e/r%C3%A9.mp3"
    assert object_path(ref, "virtual") == "/calls/a%20b%2Bc~d%25e/r%C3%A9.mp3"


@pytest.mark.parametrize(
    ("keys", "words"),
    [
        ({"endpoint": "http://objects.example.com"}, "objects.endpoint"),
        ({"endpoint": "https://objects.example.com/path"}, "objects.endpoint"),
        ({"endpoint": "https://user@objects.example.com"}, "objects.endpoint"),
        ({"endpoint": "http://127.0.0.1:9000"}, "objects.endpoint"),
        ({"addressing": "virtual", "endpoint": "https://192.0.2.1"}, "host name"),
        (
            {"addressing": "virtual", "buckets": [{"bucket": "a.b-1", "prefixes": ["a/"]}]},
            "without a dot",
        ),
        ({"credential_file": "relative/objects.json"}, "absolute"),
        (
            {
                "buckets": [
                    {"bucket": "b-1", "prefixes": ["a/"]},
                    {"bucket": "b-1", "prefixes": ["c/"]},
                ]
            },
            "each bucket once",
        ),
        ({"buckets": [{"bucket": "b-1", "prefixes": ["a/../b/"]}]}, "no .. segment"),
        ({"buckets": [{"bucket": "b-1", "prefixes": ["a\\b/"]}]}, "no .. segment"),
        ({"buckets": [{"bucket": "b-1", "prefixes": ["a\nb/"]}]}, "no .. segment"),
        ({"region": ""}, "region"),
        ({"buckets": []}, "buckets"),
    ],
)
def test_a_block_outside_the_rules_is_refused_naming_no_value(
    key_file: Path, keys: dict[str, Any], words: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        _config(key_file, **keys)
    message = str(refused.value)
    assert words in message
    for value in (keys.get("endpoint"), keys.get("credential_file")):
        assert value is None or value not in message
    assert "a/../b/" not in message and "a.b-1" not in message
    assert "objects.example.com" not in message


def test_a_bucket_name_with_a_dot_is_read_by_path(key_file: Path) -> None:
    buckets = [{"bucket": "acme.recordings", "prefixes": ["calls/"]}]
    assert _config(key_file, buckets=buckets).buckets[0].bucket == "acme.recordings"


def test_a_loopback_endpoint_needs_the_private_address_switch(key_file: Path) -> None:
    config = _config(key_file, endpoint="http://127.0.0.1:9000", allow_private_address=True)
    assert config.endpoint == "http://127.0.0.1:9000"


async def test_a_read_is_one_signed_get_at_the_pinned_address(key_file: Path) -> None:
    """Fails when the endpoint's name is resolved more than once a turn, a request goes
    to the name and not the address, the certificate is not checked for the name, or the
    request is not signed for the store's region with the credential file's key."""
    store = Bucket()
    first = store.put("calls/a b.mp3", b"first bytes")
    second = store.put("talks/b.mp3", b"second")
    reader = _reader(_config(key_file), store)

    for row in (first, second):
        async with reader.open(row, deadline=_soon()) as body:
            assert b"".join([chunk async for chunk in body]) == store.objects[row.bucket, row.key]

    assert store.resolved == ["objects.example.com"]
    request = store.requests[0]
    assert request.url.host == str(PIN) and request.url.scheme == "https"
    assert request.url.raw_path == b"/team-recordings/calls/a%20b.mp3"
    assert request.extensions["sni_hostname"] == "objects.example.com"
    assert request.headers["host"] == "objects.example.com"
    assert request.headers["x-amz-date"] == "20260105T123000Z"
    assert request.headers["x-amz-content-sha256"] == "UNSIGNED-PAYLOAD"
    assert "x-amz-security-token" not in request.headers
    assert request.headers["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=" + KEY_ID + "/20260105/region-1/s3/aws4_request, "
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature="
        + request.headers["authorization"].rsplit("=", 1)[1]
    )
    assert SECRET not in str(request.headers)


async def test_virtual_addressing_names_the_bucket_in_the_host(tmp_path: Path) -> None:
    store = Bucket(virtual=True)
    row = store.put("calls/a.mp3", b"bytes")
    key_file = credential(tmp_path / "objects.json", session_token="token-acme")
    reader = _reader(_config(key_file, addressing="virtual"), store)

    async with reader.open(row, deadline=_soon()) as body:
        assert b"".join([chunk async for chunk in body]) == b"bytes"

    request = store.requests[0]
    assert store.resolved == ["team-recordings.objects.example.com"]
    assert request.headers["host"] == "team-recordings.objects.example.com"
    assert request.extensions["sni_hostname"] == "team-recordings.objects.example.com"
    assert request.url.raw_path == b"/calls/a.mp3"
    assert request.headers["x-amz-security-token"] == "token-acme"
    assert "x-amz-security-token" in request.headers["authorization"]


async def test_a_redirect_is_not_followed(key_file: Path) -> None:
    """Fails when a 302 is followed, so the signed request reaches another address."""
    store = Bucket()
    row = store.put("calls/a.mp3", b"bytes")
    store.instead[row.bucket, row.key] = httpx.Response(
        302, headers={"location": "https://elsewhere.example.com/x"}
    )

    async def read() -> None:
        async with _reader(_config(key_file), store).open(row, deadline=_soon()):
            pass

    assert await _refused(read()) == "upstream_unavailable"
    assert len(store.requests) == 1


async def test_a_private_address_is_refused_unless_allowed(key_file: Path) -> None:
    store = Bucket()
    store.address = ipaddress.IPv4Address("10.0.0.5")
    row = store.put("calls/a.mp3", b"bytes")

    async def read(config: ObjectsConfig) -> bytes:
        async with _reader(config, store).open(row, deadline=_soon()) as body:
            return b"".join([chunk async for chunk in body])

    assert await _refused(read(_config(key_file))) == "upstream_unavailable"
    assert store.requests == []
    assert await read(_config(key_file, allow_private_address=True)) == b"bytes"


async def test_a_size_other_than_the_rows_is_refused_before_a_byte_goes_on(
    key_file: Path,
) -> None:
    """Fails when an object whose length is not the row's size gives any byte."""
    store = Bucket()
    row = store.put("calls/a.mp3", b"twelve bytes")
    store.lengths[row.bucket, row.key] = "13"
    given: list[bytes] = []

    with pytest.raises(ObjectMismatch) as refused:
        async with _reader(_config(key_file), store).open(row, deadline=_soon()) as body:
            given += [chunk async for chunk in body]

    assert refused.value.what == "size" and given == [] and store.read == 0


async def test_bytes_past_the_rows_size_are_refused(key_file: Path) -> None:
    store = Bucket()
    store.chunk = 4
    row = store.put("calls/a.mp3", b"twelve bytes")
    store.objects[row.bucket, row.key] = b"twelve bytes and more"
    store.lengths[row.bucket, row.key] = "12"

    with pytest.raises(ObjectMismatch) as refused:
        async with _reader(_config(key_file), store).open(row, deadline=_soon()) as body:
            async for _ in body:
                pass

    assert refused.value.what == "size"


async def test_a_sha256_other_than_the_rows_withholds_the_last_chunk(key_file: Path) -> None:
    """Fails when the digest is compared after the last chunk went on: the upload would
    then hold every byte, and only the server's own check would be left."""
    store = Bucket()
    store.chunk = 5
    row = store.put("calls/a.mp3", b"0123456789abc")
    store.objects[row.bucket, row.key] = b"0123456789abX"
    given: list[bytes] = []

    with pytest.raises(ObjectMismatch) as refused:
        async with _reader(_config(key_file), store).open(row, deadline=_soon()) as body:
            async for chunk in body:
                given.append(chunk)

    assert refused.value.what == "sha256"
    assert given == [b"01234", b"56789"]


async def test_a_chunk_is_at_most_one_mebibyte(key_file: Path) -> None:
    store = Bucket()
    store.chunk = 3 * CHUNK_BYTES
    data = bytes(range(256)) * (2 * CHUNK_BYTES // 256 + 7)
    row = store.put("calls/big.mp4", data)

    sizes: list[int] = []
    digest = hashlib.sha256()
    async with _reader(_config(key_file), store).open(row, deadline=_soon()) as body:
        async for chunk in body:
            sizes.append(len(chunk))
            digest.update(chunk)

    assert max(sizes) == CHUNK_BYTES and sum(sizes) == len(data)
    assert digest.hexdigest() == row.content_sha256


async def test_a_body_that_ends_short_is_unavailable(key_file: Path) -> None:
    store = Bucket()
    row = store.put("calls/a.mp3", b"all twelve b")
    store.objects[row.bucket, row.key] = b"all"
    store.lengths[row.bucket, row.key] = "12"

    async def read() -> None:
        async with _reader(_config(key_file), store).open(row, deadline=_soon()) as body:
            async for _ in body:
                pass

    assert await _refused(read()) == "upstream_unavailable"


def _error(status: int, code: str) -> httpx.Response:
    """A refusal as a store sends one: its error code in an XML body."""
    body = f"<?xml version='1.0'?><Error><Code>{code}</Code><Message>no</Message></Error>"
    return httpx.Response(status, content=body.encode())


@pytest.mark.parametrize(
    ("answer", "raised"),
    [
        (httpx.Response(404), ObjectMissing),
        (_error(404, "NoSuchKey"), ObjectMissing),
        (_error(404, "NoSuchBucket"), "upstream_unavailable"),
        (httpx.Response(403), ObjectRefused),
        (httpx.Response(401), ObjectRefused),
        (httpx.Response(400), ObjectRefused),
        (httpx.Response(412), ObjectRefused),
        (_error(403, "AccessDenied"), ObjectRefused),
        (_error(400, "InvalidRequest"), ObjectRefused),
        (_error(403, "InvalidAccessKeyId"), "reconnect_required"),
        (_error(403, "SignatureDoesNotMatch"), "reconnect_required"),
        (_error(400, "ExpiredToken"), "reconnect_required"),
        (_error(400, "InvalidToken"), "reconnect_required"),
        (_error(400, "TokenRefreshRequired"), "reconnect_required"),
        (_error(400, "AuthorizationHeaderMalformed"), "reconnect_required"),
        (_error(403, "RequestTimeTooSkewed"), "reconnect_required"),
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(503, headers={"retry-after": "5"}), "rate_limited"),
        (httpx.Response(408), "upstream_unavailable"),
        (httpx.Response(503), "upstream_unavailable"),
        (httpx.Response(500), "upstream_unavailable"),
        (httpx.Response(206, headers={"content-length": "5"}), "upstream_unavailable"),
        (
            httpx.Response(200, headers={"content-encoding": "gzip", "content-length": "5"}),
            ObjectMismatch,
        ),
        (httpx.Response(200, headers={"transfer-encoding": "chunked"}), "upstream_unavailable"),
    ],
)
async def test_each_answer_of_the_store_is_its_outcome(
    key_file: Path, answer: httpx.Response, raised: type[Exception] | str
) -> None:
    """Fails when a 403 reads as a missing object, which a turn might take for a
    deletion, when an answer the store gives again for this one object, such as a 400 or
    an encoded body, ends the turn and so stops its source at that row every turn, when a
    refusal of the credential or the signature, or a bucket the store does not hold,
    which every read of the turn would get, costs the row instead of ending the turn
    before it, or when another answer reaches the turn as anything but its fixed code."""
    store = Bucket()
    row = store.put("calls/a.mp3", b"bytes")
    store.instead[row.bucket, row.key] = answer

    async def read() -> None:
        async with _reader(_config(key_file), store).open(row, deadline=_soon()):
            pass

    if isinstance(raised, str):
        assert await _refused(read()) == raised
    else:
        with pytest.raises(raised):
            await read()


async def test_a_refusal_is_read_only_to_its_bound_for_its_code(key_file: Path) -> None:
    """Fails when more than ERROR_BODY_BYTES of a refusal's body is read, or a code
    past them is taken for the store's."""
    store = Bucket()
    row = store.put("calls/a.mp3", b"bytes")
    sent: list[int] = []

    class _Long(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for piece in (b"<Error>" + b" " * ERROR_BODY_BYTES, b"<Code>ExpiredToken</Code>"):
                sent.append(len(piece))
                yield piece

    store.instead[row.bucket, row.key] = httpx.Response(403, stream=_Long())

    with pytest.raises(ObjectRefused):
        async with _reader(_config(key_file), store).open(row, deadline=_soon()):
            pass
    assert sent == [len("<Error>") + ERROR_BODY_BYTES]


async def test_a_read_past_its_deadline_is_a_timeout(key_file: Path) -> None:
    store = Bucket()
    row = store.put("calls/a.mp3", b"bytes")

    class _Slow(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await asyncio.sleep(10)
            yield b"bytes"

    store.instead[row.bucket, row.key] = httpx.Response(
        200, headers={"content-length": "5"}, stream=_Slow()
    )
    reader = _reader(_config(key_file), store)
    past = asyncio.get_running_loop().time() - 1

    async def read(deadline: float) -> None:
        async with reader.open(row, deadline=deadline) as body:
            async for _ in body:
                pass

    assert await _refused(read(past)) == "timeout"
    assert store.requests == []
    assert await _refused(read(asyncio.get_running_loop().time() + 0.05)) == "timeout"


async def test_the_credential_file_is_a_secret_read_at_each_turn(tmp_path: Path) -> None:
    """Fails when a credential file anyone may read is used, a file without a key is not
    `reconnect_required`, the refusal names the path or a value, or a replaced file is
    not read by the next turn."""
    store = Bucket()
    row = store.put("calls/a.mp3", b"bytes")
    key_file = tmp_path / "objects.json"
    config = _config(key_file)

    async def turn() -> None:
        async with _reader(config, store).open(row, deadline=_soon()) as body:
            async for _ in body:
                pass

    key_file.write_text(json.dumps({"access_key_id": KEY_ID, "secret_access_key": SECRET}))
    key_file.chmod(0o644)
    with pytest.raises(ReaderError) as refused:
        await turn()
    assert refused.value.code == "reconnect_required"
    assert str(key_file) not in str(refused.value) and SECRET not in str(refused.value)

    for document in ({"access_key_id": KEY_ID}, {**json.loads(key_file.read_text()), "x": "y"}):
        key_file.unlink()
        key_file.write_text(json.dumps(document))
        key_file.chmod(0o400)
        assert await _refused(turn()) == "reconnect_required"
    assert store.requests == []

    credential(key_file)
    await turn()
    credential(key_file, access_key_id="AKIDROTATED")
    await turn()
    signed = [request.headers["authorization"] for request in store.requests]
    assert [f"Credential={KEY_ID}/" in signed[0], "Credential=AKIDROTATED/" in signed[1]] == [
        True,
        True,
    ]


async def test_a_credential_replaced_during_the_turn_signs_a_refused_read_once_more(
    tmp_path: Path,
) -> None:
    """Fails when a session token that expires during a turn ends it `reconnect_required`
    although the file was replaced with a fresh one since the turn read it, which would
    stop the source until a person asks for a sync, when the fresh credential does not
    sign the turn's later reads, or when a refusal the file did not change for, or one
    the replaced credential gets too, is asked again."""

    class _Expiring(Bucket):
        """Refuses a request signed with a token of `expired`."""

        def __init__(self) -> None:
            super().__init__()
            self.expired = {"t-old", "t-stale"}

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.headers.get("x-amz-security-token") in self.expired:
                self.requests.append(request)
                return _error(400, "ExpiredToken")
            return await super().handle_async_request(request)

    store = _Expiring()
    row = store.put("calls/a.mp3", b"bytes")
    key_file = credential(tmp_path / "objects.json", session_token="t-old")
    reader = _reader(_config(key_file), store)

    async def read() -> bytes:
        async with reader.open(row, deadline=_soon()) as body:
            return b"".join([chunk async for chunk in body])

    def tokens() -> list[str]:
        return [request.headers["x-amz-security-token"] for request in store.requests]

    assert await _refused(read()) == "reconnect_required"
    assert tokens() == ["t-old"]

    credential(key_file, session_token="t-new")
    assert await read() == b"bytes"
    assert await read() == b"bytes"
    assert tokens() == ["t-old", "t-old", "t-new", "t-new"]

    store.expired.add("t-new")
    credential(key_file, session_token="t-stale")
    assert await _refused(read()) == "reconnect_required"
    assert tokens()[4:] == ["t-new", "t-stale"]


async def test_a_signature_refused_for_one_key_is_the_objects_once_the_secret_signed(
    tmp_path: Path,
) -> None:
    """Fails when a store that writes a key's path otherwise than the signer, and so
    refuses that key's signature alone, ends the turn `reconnect_required` after it
    served a read the credential signed, which would stop its source at that row every
    turn; when such a refusal before any served read is not left to the turn for a key a
    store may write otherwise, or is for a key every store writes as it is; or when a
    replaced credential counts as one the store served."""

    class _Encoding(Bucket):
        """Refuses the signature of each read of a key in `refused`."""

        def __init__(self) -> None:
            super().__init__()
            self.refused: set[str] = set()

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if self._named(request)[1] in self.refused:
                self.requests.append(request)
                return _error(403, "SignatureDoesNotMatch")
            return await super().handle_async_request(request)

    store = _Encoding()
    served = store.put("calls/a.mp3", b"a")
    spaced = store.put("calls/Board Review (draft).mp3", b"b")
    plain = store.put("calls/c.mp3", b"c")
    store.refused = {spaced.key, plain.key}
    key_file = credential(tmp_path / "objects.json")
    config = _config(key_file)

    async def read(reader: ObjectReader, row: OriginalRow) -> bytes:
        async with reader.open(row, deadline=_soon()) as body:
            return b"".join([chunk async for chunk in body])

    fresh = _reader(config, store)
    with pytest.raises(SignatureRefused):
        await read(fresh, spaced)
    assert await _refused(read(fresh, plain)) == "reconnect_required"

    reader = _reader(config, store)
    assert await read(reader, served) == b"a"
    for row in (spaced, plain):
        with pytest.raises(ObjectRefused) as refused:
            await read(reader, row)
        assert type(refused.value) is ObjectRefused

    credential(key_file, access_key_id="AKIDROTATED")
    store.requests.clear()
    with pytest.raises(SignatureRefused):
        await read(reader, spaced)
    signed = [request.headers["authorization"] for request in store.requests]
    assert [f"Credential={KEY_ID}/" in signed[0], "Credential=AKIDROTATED/" in signed[1]] == [
        True,
        True,
    ]


@pytest.mark.parametrize("first", ["NoSuchKey", "AccessDenied"])
async def test_a_refusal_by_the_objects_code_shows_the_credential_signs(
    key_file: Path, first: str
) -> None:
    """Fails when a missing object or a policy's refusal, which a store answers only once
    the signature checked, leaves a later `SignatureDoesNotMatch` for one key read as
    possibly a wrong secret, which ends a turn that committed a page `reconnect_required`
    in place of counting the row `object_refused`; or when a refusal of the signing
    itself is taken for such a sign."""
    store = Bucket()
    before = store.put("calls/before.mp3", b"a")
    spaced = store.put("calls/Board Review (draft).mp3", b"b")
    status = 404 if first == "NoSuchKey" else 403
    store.instead[before.bucket, before.key] = _error(status, first)
    store.instead[spaced.bucket, spaced.key] = _error(403, "SignatureDoesNotMatch")
    reader = _reader(_config(key_file), store)

    async def read(row: OriginalRow) -> None:
        async with reader.open(row, deadline=_soon()):
            pass

    with pytest.raises(ObjectMissing if first == "NoSuchKey" else ObjectRefused):
        await read(before)
    with pytest.raises(ObjectRefused) as refused:
        await read(spaced)
    assert type(refused.value) is ObjectRefused

    reader = _reader(_config(key_file), store)
    store.instead[before.bucket, before.key] = _error(400, "ExpiredToken")
    assert await _refused(read(before)) == "reconnect_required"
    with pytest.raises(SignatureRefused):
        await read(spaced)


def test_a_session_token_is_read_up_to_its_longest(tmp_path: Path) -> None:
    """Fails when a temporary credential whose keys are each as long as they may be is
    refused for its file's size, or a token past its bound is read."""
    longest = {"access_key_id": "A" * 128, "secret_access_key": "S" * 128}
    key_file = credential(tmp_path / "objects.json", **longest, session_token="T" * 4096)
    assert read_credential(key_file).token == "T" * 4096
    credential(key_file, session_token="T" * 4097)
    with pytest.raises(OSError):
        read_credential(key_file)
