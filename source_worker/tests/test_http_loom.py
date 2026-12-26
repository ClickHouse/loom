"""`HttpLoom`, against a scripted HTTP server: what each answer of `POST /v1/{op}`
becomes for the engine, and where the service account's token goes."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import (
    BATCH_TIMEOUT_S,
    REQUEST_TIMEOUT_S,
    ClaimLost,
    HttpLoom,
    LoomError,
    LoomOps,
    OpsUnavailable,
    RateLimited,
    ToolCallerLoom,
    claim_upload_name,
)
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, run_turn
from loom_source_worker.sync_types import ToolResult
from turn_fakes import Loom, Pages, over_http, refusal

ORIGIN = "https://loom.example"
_CLAIM = "/v1/knowledge.source.worker.claim"
_NONE = {"status": "none", "retry_after_s": 15}


def _secret(path: Path, text: str) -> Path:
    """`text` as a secret file: replaced, not rewritten, as a mounted secret rotates."""
    fresh = path.with_suffix(".next")
    fresh.write_text(text)
    fresh.chmod(0o400)
    fresh.replace(path)
    return path


class _Server:
    """Answers each request with the next of `answers`, and keeps what it was sent."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answers.pop(0)


def _loom(server: _Server, token: Callable[[], str], waits: list[float] | None = None) -> HttpLoom:
    async def sleep(seconds: float) -> None:
        if waits is not None:
            waits.append(seconds)

    return HttpLoom(
        origin=ORIGIN, org="acme", token=token, transport=httpx.MockTransport(server), sleep=sleep
    )


async def test_the_token_is_read_per_call_and_sent_only_to_the_loom_origin(tmp_path: Path) -> None:
    """Fails when a rotated token file is not picked up, when a redirect is followed, so
    the token or a request's body reaches another address, or when the process's proxy
    settings are read."""
    moved = httpx.Response(307, headers={"Location": "https://elsewhere.example" + _CLAIM})
    server = _Server(httpx.Response(200, json=_NONE), moved)
    file = _secret(tmp_path / "token", "first-token\n")
    loom = _loom(server, partial(read_token, file))

    assert await loom.claim(["pages"], ["d" * 64]) == _NONE
    _secret(file, "second-token\n")
    with pytest.raises(LoomError, match="^UNREADABLE$"):
        await loom.claim(["pages"], ["d" * 64])

    sent = [(str(request.url), request.headers["Authorization"]) for request in server.requests]
    assert sent == [
        (ORIGIN + _CLAIM, "Bearer first-token"),
        (ORIGIN + _CLAIM, "Bearer second-token"),
    ]
    assert loom._client.trust_env is False
    await loom.aclose()


async def test_an_unreadable_token_file_sends_no_request(tmp_path: Path) -> None:
    """Fails when a call goes out without the token, or the failure names the path."""
    server = _Server()
    loom = _loom(server, partial(read_token, tmp_path / "absent-token"))

    with pytest.raises(LoomError) as failed:
        await loom.claim(["pages"], ["d" * 64])

    assert failed.value.code == "UNAVAILABLE" and "absent-token" not in str(failed.value)
    assert server.requests == []


async def test_each_refusal_is_the_engines_error_for_it() -> None:
    """Fails when a server without the op, a lost claim, a refused input or an answer
    that is not the op's reaches the engine as another error, or carries server text."""
    cases: list[tuple[httpx.Response, type[LoomError], str]] = [
        (httpx.Response(404, json={"detail": "Not Found"}), OpsUnavailable, "UNKNOWN_OP"),
        (refusal(409, "CLAIM_LOST"), ClaimLost, "CLAIM_LOST"),
        (refusal(409, "SOURCE_ADDRESS_TAKEN"), LoomError, "SOURCE_ADDRESS_TAKEN"),
        # The transport's own check of a body names no code.
        (
            httpx.Response(422, json={"detail": [{"msg": "too long"}]}),
            LoomError,
            "VALIDATION_FAILED",
        ),
        (httpx.Response(502, text="<html>secret page</html>"), LoomError, "UNREADABLE"),
        (httpx.Response(200, json=["not", "an", "object"]), LoomError, "UNREADABLE"),
    ]
    for answer, kind, code in cases:
        loom = _loom(_Server(answer), lambda: "token")
        with pytest.raises(LoomError) as failed:
            await loom.put({"namespace": "team", "name": "wiki", "claim": "w1.1.x"})
        assert type(failed.value) is kind and str(failed.value) == code


async def test_a_429_is_waited_out_by_its_hint_once() -> None:
    """Fails when a rate limit is not waited out by the answer's hint or its
    `Retry-After`, is waited out twice, or a wait over the bound is sat out."""
    limited = refusal(429, "RATE_LIMITED", retry_after_s=7)
    header = httpx.Response(429, headers={"Retry-After": "3"}, text="slow down")
    waits: list[float] = []
    server = _Server(
        limited, httpx.Response(200, json=_NONE), header, httpx.Response(200, json=_NONE)
    )
    loom = _loom(server, lambda: "token", waits)

    assert await loom.claim(["pages"], ["d" * 64]) == _NONE
    assert await loom.claim(["pages"], ["d" * 64]) == _NONE
    assert waits == [7, 3]

    twice = _loom(_Server(limited, limited), lambda: "token", waits)
    with pytest.raises(RateLimited):
        await twice.claim(["pages"], ["d" * 64])
    long = _loom(_Server(refusal(429, "RATE_LIMITED", retry_after_s=600)), lambda: "token", waits)
    with pytest.raises(RateLimited):
        await long.claim(["pages"], ["d" * 64])
    assert waits == [7, 3, 7]


async def test_a_bounded_put_waits_only_within_its_bound() -> None:
    """Fails when a put bounded by `timeout_s` sends its second request with more than the
    first and the wait left of the bound, or sits out a wait that leaves it no time: a put
    that names an upload would outlast the turn's claim."""
    deferred = refusal(503, "MODEL_CALL_DEFERRED", retry_after_s=7)
    waits: list[float] = []
    server = _Server(deferred, httpx.Response(200, json={"status": "stored"}))

    put = _loom(server, lambda: "token", waits).put({"namespace": "team"}, timeout_s=50)
    assert await put == {"status": "stored"}
    first, second = (request.extensions["timeout"]["read"] for request in server.requests)
    assert waits == [7] and first == 50 and 42 < second <= 43

    short = _Server(deferred)
    with pytest.raises(RateLimited):
        await _loom(short, lambda: "token", waits).put({"namespace": "team"}, timeout_s=5)
    assert waits == [7] and len(short.requests) == 1


async def test_a_bounded_put_ends_by_its_bound_while_its_request_waits() -> None:
    """Fails when a put bounded by `timeout_s` outlasts it while its request waits, as for
    the answer to a put whose file the server extracts first: httpx bounds each wait of a
    request alone, and the turn plans that put to end by the bound."""

    async def stall(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        return httpx.Response(200, json={"status": "stored"})

    loom = HttpLoom(
        origin=ORIGIN, org="acme", token=lambda: "token", transport=httpx.MockTransport(stall)
    )
    async with asyncio.timeout(5):
        with pytest.raises(LoomError) as failed:
            await loom.put({"namespace": "team"}, timeout_s=0.05)
    assert str(failed.value) == "UNAVAILABLE"


async def test_a_connection_that_fails_is_unavailable() -> None:
    """Fails when a transport error escapes as itself, with the address in its text."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused to loom.example", request=request)

    loom = HttpLoom(
        origin=ORIGIN, org="acme", token=lambda: "token", transport=httpx.MockTransport(refuse)
    )
    with pytest.raises(LoomError) as failed:
        await loom.commit({"namespace": "team", "name": "wiki", "claim": "w1.1.x", "seq": 1})
    assert str(failed.value) == "UNAVAILABLE"


@pytest.mark.parametrize(
    "too_large",
    [
        refusal(413, "PAYLOAD_TOO_LARGE", limit_bytes=4_000),
        # A limiter in front of the server answers in its own words.
        httpx.Response(413, text="<html>Request Entity Too Large</html>"),
    ],
)
async def test_a_document_over_the_servers_request_cap_is_counted_and_the_turn_goes_on(
    too_large: httpx.Response,
) -> None:
    """Fails when a put refused for its size ends the turn with an error, is not
    counted `too_large` for its one document, or stops the documents after it."""
    long = "".join(hashlib.sha256(str(n).encode()).hexdigest() for n in range(100))
    documents = {"a": "text a", "b": long, "c": "text c"}
    profile = parse_profile(json.dumps({"reader": "pages", "documents": documents}).encode())
    backend = ServiceBackend([profile], {"pages": Pages})
    served = Loom(digest=profile.digest)

    def cap(op: str, request: httpx.Request) -> httpx.Response | None:
        return too_large if len(request.content) > 4_000 else None

    loom = HttpLoom(
        origin=ORIGIN, org="acme", token=lambda: "token", transport=over_http(served, cap)
    )
    report = await run_turn(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(),
        now=asyncio.get_running_loop().time,
    )
    await loom.aclose()

    assert [put["document_id"] for put in served.sent("put")] == ["a", "c"]
    assert (report.counts["listed"], report.counts["uploaded"]) == (3, 2)
    assert (report.counts["too_large"], report.counts["failed"]) == (1, 0)
    assert (report.outcome, report.error, report.listing) == ("done", "", "complete")
    assert served.sent("commit")[-1]["counts"]["too_large"] == 1


_TURN = {"namespace": "team", "name": "wiki", "claim": "w1.1.x"}
_BATCH = {**_TURN, "entries": []}
_ANSWERED = {"results": []}


async def test_only_a_batch_carries_an_idempotency_key() -> None:
    """Fails when a batch is sent without its key in the `Idempotency-Key` header, or
    another op with one, or when a batch is not given as long as its op takes to answer
    (a batch cut short would be sent again while its first call still runs)."""
    server = _Server(
        httpx.Response(200, json=_ANSWERED),
        httpx.Response(200, json={"status": "stored"}),
        httpx.Response(200, json=_NONE),
    )
    loom = _loom(server, lambda: "token")

    assert await loom.put_batch(_BATCH, key="k:1") == _ANSWERED
    await loom.put(_TURN)
    await loom.claim(["pages"], ["d" * 64])

    keys = [request.headers.get("Idempotency-Key") for request in server.requests]
    assert keys == ["k:1", None, None]
    reads = [request.extensions["timeout"]["read"] for request in server.requests]
    assert reads == [BATCH_TIMEOUT_S, REQUEST_TIMEOUT_S, REQUEST_TIMEOUT_S]


async def test_a_batch_whose_key_still_runs_is_asked_again_until_its_op_could_end() -> None:
    """Fails when a 503 that says the key's first call still runs is sent again under
    another key, is asked again faster than doubling waits (each ask spends a write of
    the namespace's rate), gives up before that call has had as long as its op takes,
    or is waited out for ever."""
    running = httpx.Response(
        503,
        headers={"Retry-After": "1"},
        json={"detail": {"code": "IDEMPOTENT_IN_PROGRESS", "message": "no", "in_progress": True}},
    )
    waits: list[float] = []
    server = _Server(running, running, running, httpx.Response(200, json=_ANSWERED))

    assert await _loom(server, lambda: "token", waits).put_batch(_BATCH, key="k:1") == _ANSWERED
    assert waits == [1, 1, 2]
    assert [request.headers["Idempotency-Key"] for request in server.requests] == ["k:1"] * 4

    waits.clear()
    with pytest.raises(RateLimited):
        await _loom(_Server(*[running] * 11), lambda: "token", waits).put_batch(_BATCH, key="k:2")
    assert waits == [1, 1, 2, 4, 8, 16, 32, 64, 52, 1]
    assert sum(waits[:-1]) == BATCH_TIMEOUT_S


@pytest.mark.parametrize("failures", [1, 2])
async def test_a_batch_whose_connection_failed_is_sent_again_with_its_key_once(
    failures: int,
) -> None:
    """Fails when a keyed call whose connection failed, so its answer may be lost and
    not its write, is not sent again with the same key after a second, is sent a third
    time, or when a call without a key is sent again."""
    sent: list[str | None] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("Idempotency-Key"))
        if len(sent) <= failures:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200, json=_ANSWERED)

    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    loom = HttpLoom(
        origin=ORIGIN,
        org="acme",
        token=lambda: "token",
        transport=httpx.MockTransport(flaky),
        sleep=sleep,
    )
    if failures == 1:
        assert await loom.put_batch(_BATCH, key="k:1") == _ANSWERED
    else:
        with pytest.raises(LoomError, match="^UNAVAILABLE$"):
            await loom.put_batch(_BATCH, key="k:1")
    assert sent == ["k:1", "k:1"] and waits == [1.0]

    del sent[:]
    with pytest.raises(LoomError, match="^UNAVAILABLE$"):
        await loom.put(_TURN)
    assert sent == [None]


async def _chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


def _uploaded(**extra: object) -> httpx.Response:
    return httpx.Response(201, json={"upload_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12, **extra})


async def _upload(loom: LoomOps, filename: str = "Board Review 2024.MP3") -> dict[str, Any]:
    return await loom.upload(
        namespace="team",
        source="recordings",
        claim="w1.1.secret-claim",
        filename=filename,
        content_type="audio/mpeg",
        sha256="a" * 64,
        size=11,
        chunks=_chunks(b"hello ", b"world"),
    )


async def test_an_upload_carries_its_claim_in_a_header_and_its_format_alone_in_the_query() -> None:
    """Fails when the claim, a bearer secret for the turn, or the file's own name reaches
    the request line, which an access log may record, or the body is not the chunks
    with the size declared."""
    bodies: list[bytes] = []

    async def serve(request: httpx.Request) -> httpx.Response:
        bodies.append(await request.aread())
        server.requests.append(request)
        return _uploaded()

    server = _Server()
    loom = HttpLoom(
        origin=ORIGIN, org="acme", token=lambda: "token", transport=httpx.MockTransport(serve)
    )

    answer = await _upload(loom)
    await _upload(loom, "notes")

    assert answer["upload_id"].startswith("00000000-")
    first, second = server.requests
    assert first.url.path == "/v1/knowledge.upload"
    assert dict(first.url.params) == {
        "org": "acme",
        "namespace": "team",
        "filename": "original.mp3",
        "content_type": "audio/mpeg",
        "sha256": "a" * 64,
        "source": "recordings",
    }
    assert second.url.params["filename"] == "original"
    assert "secret-claim" not in str(first.url) and "Board" not in str(first.url)
    assert first.headers["X-Loom-Source-Claim"] == "w1.1.secret-claim"
    assert first.headers["Authorization"] == "Bearer token"
    assert first.headers["Content-Length"] == "11"
    assert "Transfer-Encoding" not in first.headers
    assert first.headers["Content-Type"] == "application/octet-stream"
    assert bodies == [b"hello world", b"hello world"]


@pytest.mark.parametrize(
    ("name", "sent"),
    [
        ("Board Review 2024.MP3", "original.mp3"),
        ("deck.final.PDF", "original.pdf"),
        ("call.transcript.json", "original.transcript.json"),
        ("notes", "original"),
        ("archive.", "original"),
        ("clip.mp4?x", "original"),
        ("name." + "x" * 17, "original"),
        ("name.é", "original"),
    ],
)
def test_a_claim_uploads_name_keeps_only_its_format(name: str, sent: str) -> None:
    assert claim_upload_name(name) == sent


@pytest.mark.parametrize(
    ("answer", "kind", "code"),
    [
        (refusal(409, "CLAIM_LOST"), ClaimLost, "CLAIM_LOST"),
        (refusal(413, "PAYLOAD_TOO_LARGE"), LoomError, "PAYLOAD_TOO_LARGE"),
        (httpx.Response(413, text="<html>too large</html>"), LoomError, "PAYLOAD_TOO_LARGE"),
        (refusal(422, "CHECKSUM_MISMATCH"), LoomError, "CHECKSUM_MISMATCH"),
        (refusal(503, "OVERLOADED", retry_after_s=30), LoomError, "OVERLOADED"),
        (refusal(429, "RATE_LIMITED", retry_after_s=2), RateLimited, "RATE_LIMITED"),
        (httpx.Response(429, headers={"Retry-After": "1"}), RateLimited, "RATE_LIMITED"),
        (
            httpx.Response(307, headers={"Location": "https://elsewhere.example/v1/x"}),
            LoomError,
            "UNREADABLE",
        ),
        (httpx.Response(200, json={"upload_id": "x"}), LoomError, "UNREADABLE"),
    ],
)
async def test_an_upload_refused_is_its_code_and_is_never_sent_again(
    answer: httpx.Response, kind: type[LoomError], code: str
) -> None:
    """Fails when a refused upload is sent again, as a body read from a stream cannot be,
    a wait is sat out, a redirect is followed, or the refusal reaches the engine as
    another error."""
    server = _Server(answer, _uploaded())
    waits: list[float] = []
    loom = _loom(server, lambda: "token", waits)

    with pytest.raises(LoomError) as failed:
        await _upload(loom)

    assert type(failed.value) is kind and failed.value.code == code
    assert len(server.requests) == 1 and waits == []


async def test_what_the_chunks_raise_ends_the_upload_as_itself() -> None:
    """Fails when a body the reader stopped, as for an object not as its row says,
    reaches the engine as a failure of the server."""

    class _Mismatch(Exception):
        pass

    async def stopped() -> AsyncIterator[bytes]:
        yield b"hello "
        raise _Mismatch

    async def serve(request: httpx.Request) -> httpx.Response:
        await request.aread()
        return _uploaded()

    loom = HttpLoom(
        origin=ORIGIN, org="acme", token=lambda: "token", transport=httpx.MockTransport(serve)
    )
    with pytest.raises(_Mismatch):
        await loom.upload(
            namespace="team",
            source="recordings",
            claim="w1.1.x",
            filename="a.mp3",
            content_type="audio/mpeg",
            sha256="a" * 64,
            size=11,
            chunks=stopped(),
        )


async def test_a_tool_channel_carries_no_upload() -> None:
    async def call_tool(request: dict[str, Any]) -> ToolResult:
        raise AssertionError("no op is sent")

    with pytest.raises(OpsUnavailable, match="^NO_UPLOAD$"):
        await _upload(ToolCallerLoom(call_tool, org="acme"))
