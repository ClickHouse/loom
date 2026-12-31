"""The transport of an org's embedding route (`server.clients.embedding_route`): an
address vetted and pinned, the org's key the only credential, the deployment's model and
dimensions sent under the connect setting and the call's timeout, and anything but the
vectors asked for a failure in Loom's own words."""

from __future__ import annotations

import asyncio
import gzip
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from server.clients import embedding_route as transport
from server.clients.embedding_route import Call, RouteFailure
from server.core import tenant_pool
from server.core.hosts import Admission
from server.settings import settings

DIM = 4


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    transport._vetted.clear()
    transport._clients.clear()
    transport._gates.clear()
    transport._buffers.clear()
    yield
    transport._vetted.clear()
    transport._clients.clear()
    transport._gates.clear()
    transport._buffers.clear()


class _Endpoint:
    """The org's endpoint: answers each request with `answer(request)`."""

    def __init__(self, answer: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.answer = answer or self.vectors

    def vectors(self, request: httpx.Request, model: str = "embed-model") -> httpx.Response:
        sent = json.loads(request.content)
        data = [
            {"index": i, "embedding": [1.0 + i, 0.5, 0.25, 0.125]}
            for i in range(len(sent["input"]))
        ]
        return httpx.Response(
            200, json={"data": data, "model": model, "usage": {"total_tokens": 7}}
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)


def _install(
    monkeypatch: pytest.MonkeyPatch, endpoint: _Endpoint, addresses: list[str] | None = None
) -> list[dict[str, Any]]:
    built: list[dict[str, Any]] = []

    async def resolve(host: str) -> list[str]:
        return addresses or ["93.184.216.34"]

    def client(**kw: Any) -> httpx.AsyncClient:
        built.append(kw)
        kw.pop("verify", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handle), **kw)

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", resolve)
    monkeypatch.setattr(transport.hosts, "egress_client", client)
    return built


def _call(**kw: Any) -> Call:
    values: dict[str, Any] = {
        "org": "acme",
        "base_url": "https://embed.acme.example/v1",
        "key": "org-key",
        "concurrency": 2,
        "admitted": Admission(),
        "model": "embed-model",
        "dimensions": None,
        "dim": DIM,
        "timeout_s": 5.0,
    }
    return Call(**{**values, **kw})


def _post(call: Call, texts: list[str]) -> tuple[list[list[float]], int]:
    return asyncio.run(transport.post(call, texts))


def _pin_runs_out(address: str) -> None:
    """The served route's pin of `address`, vetted with no admission, past its time."""
    transport._vetted[("acme", "served", "embed.acme.example")] = (address, 0.0, Admission())


def test_route_inputs_keep_a_reply_under_three_mebibytes_and_at_most_256() -> None:
    assert transport.route_inputs(3072) == 32
    assert transport.route_inputs(1536) == 64
    assert transport.route_inputs(1024) == 96
    assert transport.route_inputs(768) == 128
    assert transport.route_inputs(384) == 256
    assert transport.reply_cap(32, 3072) == 32 * 3072 * 32 + 64 * 1024


def test_a_call_goes_to_the_pinned_address_with_the_orgs_key_alone(monkeypatch) -> None:
    endpoint = _Endpoint()
    built = _install(monkeypatch, endpoint)
    vectors, tokens = _post(_call(dimensions=DIM), ["a", "b"])
    assert vectors == [[1.0, 0.5, 0.25, 0.125], [2.0, 0.5, 0.25, 0.125]]
    assert tokens == 7
    [request] = endpoint.requests
    assert str(request.url) == "https://93.184.216.34/v1/embeddings"
    assert request.headers["host"] == "embed.acme.example"
    assert request.extensions["sni_hostname"] == "embed.acme.example"
    assert request.headers["authorization"] == "Bearer org-key"
    assert request.headers["accept-encoding"] == "identity"
    sent_headers = {k.lower() for k in request.headers}
    assert not sent_headers & {"x-loom-customer", "x-api-key", "openai-organization"}
    assert json.loads(request.content) == {
        "model": "embed-model",
        "input": ["a", "b"],
        "encoding_format": "float",
        "dimensions": DIM,
    }
    assert built[0]["follow_redirects"] is False
    # Room for any route's bound, whatever this one's: its gate keeps it to 2.
    assert built[0]["limits"].max_connections == settings.embedding_route_max_concurrency


def test_a_route_with_no_key_sends_no_authorization(monkeypatch) -> None:
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint)
    _post(_call(key=""), ["a"])
    assert "authorization" not in endpoint.requests[0].headers


def _failure(monkeypatch, answer, *, call: Call | None = None, texts=("a",)) -> RouteFailure:
    _install(monkeypatch, _Endpoint(answer))
    with pytest.raises(RouteFailure) as failed:
        _post(call or _call(), list(texts))
    return failed.value


def test_a_redirect_is_refused_and_not_followed(monkeypatch) -> None:
    answer = lambda r: httpx.Response(302, headers={"location": "https://elsewhere/"})  # noqa: E731
    assert "redirect" in _failure(monkeypatch, answer).why


def test_a_compressed_answer_is_refused(monkeypatch) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        body = gzip.compress(json.dumps({"data": [], "model": "embed-model"}).encode())
        return httpx.Response(200, content=body, headers={"content-encoding": "gzip"})

    assert "compressed" in _failure(monkeypatch, answer).why


def test_an_answer_over_the_cap_fails(monkeypatch) -> None:
    big = b"[" + b"1," * (transport.reply_cap(1, DIM)) + b"1]"
    assert "more than" in _failure(monkeypatch, lambda r: httpx.Response(200, content=big)).why


def test_a_busy_answer_asks_for_a_wait_and_is_no_failure_of_the_endpoint(monkeypatch) -> None:
    answer = lambda r: httpx.Response(429, headers={"retry-after": "12"})  # noqa: E731
    failed = _failure(monkeypatch, answer)
    assert failed.busy and failed.retry_after_s == 12
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    failed = _failure(monkeypatch, lambda r: httpx.Response(503, headers={"retry-after": when}))
    assert failed.busy and failed.retry_after_s is not None and 25 < failed.retry_after_s <= 30
    past = format_datetime(datetime.now(UTC) - timedelta(hours=1), usegmt=True)
    failed = _failure(monkeypatch, lambda r: httpx.Response(429, headers={"retry-after": past}))
    assert failed.busy and failed.retry_after_s == 1
    failed = _failure(monkeypatch, lambda r: httpx.Response(503, headers={"retry-after": "900"}))
    assert failed.busy and failed.retry_after_s == 60
    failed = _failure(monkeypatch, lambda r: httpx.Response(503))
    assert not failed.busy and failed.why == "answered HTTP 503"


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"data": [], "model": "embed-model"}, "another number of vectors"),
        (
            {"data": [{"index": 0, "embedding": [1.0, 2.0, 3.0, 4.0]}], "model": "rogue"},
            "another model than embed-model",
        ),
        (
            {"data": [{"index": 0, "embedding": [1.0, 2.0]}], "model": "embed-model"},
            "2 dimensions where 4",
        ),
        (
            {"data": [{"index": 3, "embedding": [1.0, 2.0, 3.0, 4.0]}], "model": "embed-model"},
            "indices",
        ),
        (
            {"data": [{"index": 0, "embedding": [0.0, 0.0, 0.0, 0.0]}], "model": "embed-model"},
            "zero or non-finite",
        ),
    ],
)
def test_anything_but_the_vectors_asked_for_fails_in_looms_words(
    monkeypatch, body: dict[str, Any], why: str
) -> None:
    failed = _failure(monkeypatch, lambda r: httpx.Response(200, json=body))
    assert why in failed.why
    assert "rogue" not in failed.why  # never the endpoint's own text


def test_plain_http_is_refused_unless_a_loopback_admission_allows_it(monkeypatch) -> None:
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint)
    with pytest.raises(RouteFailure, match="not https"):
        _post(_call(base_url="http://embed.acme.example/v1"), ["a"])  # a public host
    with pytest.raises(RouteFailure, match="not https"):
        _post(_call(base_url="ftp://embed.acme.example/v1"), ["a"])
    _install(monkeypatch, endpoint, ["127.0.0.1"])
    with pytest.raises(RouteFailure, match="private or local address"):
        _post(_call(base_url="http://127.0.0.1:9999/v1"), ["a"])
    admitted = Admission("127.0.0.1", True, ("127.0.0.1/32",))
    with pytest.raises(RouteFailure, match="loopback"):
        _post(_call(base_url="http://127.0.0.1:9999/v1", admitted=admitted), ["a"])
    assert endpoint.requests == []
    admitted = Admission("127.0.0.1", True, ("127.0.0.1/32",), loopback=True)
    vectors, _ = _post(_call(base_url="http://127.0.0.1:9999/v1", admitted=admitted), ["a"])
    assert len(vectors) == 1
    assert str(endpoint.requests[0].url) == "http://127.0.0.1:9999/v1/embeddings"


def test_plain_http_to_an_admitted_private_host_off_loopback_is_refused(monkeypatch) -> None:
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, ["10.1.2.3"])
    admitted = Admission("embed.acme.example", True, ("10.1.0.0/16",), loopback=True)
    with pytest.raises(RouteFailure, match="not https"):
        _post(_call(base_url="http://embed.acme.example/v1", admitted=admitted), ["a"])
    assert endpoint.requests == []


def test_an_ipv6_literal_host_is_bracketed_in_the_url_and_the_host_header(monkeypatch) -> None:
    address = "2606:2800:220:1:248:1893:25c8:1946"
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, [address])
    _post(_call(base_url=f"https://[{address}]:8443/v1"), ["a"])
    [request] = endpoint.requests
    assert str(request.url) == f"https://[{address}]:8443/v1/embeddings"
    assert request.headers["host"] == f"[{address}]:8443"


@pytest.mark.parametrize(
    ("addresses", "admitted", "why"),
    [
        (["10.1.2.3"], Admission(), "private or local address"),
        (["169.254.169.254"], Admission(), "private or local address"),
        (
            ["169.254.169.254"],
            Admission("embed.acme.example", True, ("169.254.0.0/16",)),
            "link-local or metadata",
        ),
        (["127.0.0.1"], Admission("embed.acme.example", True, ("127.0.0.0/8",)), "loopback"),
        (["10.9.9.9"], Admission("embed.acme.example", True, ("10.1.0.0/16",)), "outside"),
        (["93.184.216.34", "10.1.2.3"], Admission(), "private or local address"),
    ],
)
def test_an_address_the_org_may_not_reach_is_refused(
    monkeypatch, addresses: list[str], admitted: Admission, why: str
) -> None:
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, addresses)
    with pytest.raises(RouteFailure, match=why):
        _post(_call(admitted=admitted), ["a"])
    assert endpoint.requests == []


def test_a_private_host_admitted_for_the_org_is_reached_inside_its_ranges(monkeypatch) -> None:
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, ["10.1.2.3"])
    admitted = Admission("embed.acme.example", True, ("10.1.0.0/16",))
    _post(_call(admitted=admitted), ["a"])
    assert str(endpoint.requests[0].url) == "https://10.1.2.3/v1/embeddings"
    # Another org naming the same host has no admission for it.
    with pytest.raises(RouteFailure, match="private or local"):
        _post(_call(org="beta"), ["a"])


def test_a_route_is_not_sent_to_an_address_pinned_under_another_routes_admission(
    monkeypatch,
) -> None:
    """Fails when an org's two routes share one pin: the content route, with no admission
    of its own, would reach the private address while its served route keeps it pinned."""
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, ["10.1.2.3"])
    admitted = Admission("embed.acme.example", True, ("10.1.0.0/16",))
    _post(_call(admitted=admitted), ["a"])
    with pytest.raises(RouteFailure, match="private or local"):
        _post(_call(role="content"), ["a"])
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        (Admission(), "private or local"),
        (Admission("embed.acme.example", True, ("10.1.5.0/24",)), "outside"),
    ],
    ids=["revoked", "narrowed"],
)
def test_a_changed_admission_is_vetted_again_before_the_pins_time_passes(
    monkeypatch, changed: Admission, why: str
) -> None:
    """Fails when a pin outlives the admission it was vetted against: a platform admin's
    revoked or narrowed admission would leave the route sending to the private address
    until the pin's time ran out."""
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, ["10.1.2.3"])
    _post(_call(admitted=Admission("embed.acme.example", True, ("10.1.0.0/16",))), ["a"])
    with pytest.raises(RouteFailure, match=why):
        _post(_call(admitted=changed), ["a"])
    assert len(endpoint.requests) == 1


def test_the_pinned_address_holds_until_its_time_passes(monkeypatch) -> None:
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, ["93.184.216.34"])
    _post(_call(), ["a"])

    async def moved(host: str) -> list[str]:
        return ["93.184.216.35"]

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", moved)
    _post(_call(), ["a"])
    assert endpoint.requests[1].url.host == "93.184.216.34"
    _pin_runs_out("93.184.216.34")
    _post(_call(), ["a"])
    assert endpoint.requests[2].url.host == "93.184.216.35"


def test_a_host_keeps_its_pinned_address_while_it_still_resolves_to_it(monkeypatch) -> None:
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint, ["93.184.216.34", "93.184.216.35"])
    _post(_call(), ["a"])

    async def reordered(host: str) -> list[str]:
        return ["93.184.216.35", "93.184.216.34"]  # round-robin DNS: a new order

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", reordered)
    _pin_runs_out("93.184.216.34")
    _post(_call(), ["a"])
    assert [r.url.host for r in endpoint.requests] == ["93.184.216.34", "93.184.216.34"]
    assert [key[3] for key in transport._clients] == ["93.184.216.34"]  # the one client


class _Gated(httpx.AsyncBaseTransport):
    """Holds each request until `go` is set. A request it still holds when it is closed
    fails, as a closed client's pool cuts off the requests on its connections."""

    def __init__(self, go: asyncio.Event) -> None:
        self.go = go
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await self.go.wait()
        if self.closed:
            raise httpx.ReadError("closed under the request")
        return _Endpoint().vectors(request)

    async def aclose(self) -> None:
        self.closed = True


def test_a_replaced_client_is_closed_only_once_its_calls_end(monkeypatch) -> None:
    go = asyncio.Event()
    made: list[_Gated] = []
    address = ["93.184.216.34"]

    async def resolve(host: str) -> list[str]:
        return address

    def client(**kw: Any) -> httpx.AsyncClient:
        made.append(_Gated(go))
        return httpx.AsyncClient(transport=made[-1])

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", resolve)
    monkeypatch.setattr(transport.hosts, "egress_client", client)

    async def calls() -> None:
        first = asyncio.create_task(transport.post(_call(), ["a"]))
        await asyncio.sleep(0.01)
        # The host moved: a new client; the first call stays on its own.
        address[0] = "93.184.216.35"
        transport._vetted.clear()
        second = asyncio.create_task(transport.post(_call(), ["a"]))
        await asyncio.sleep(0.01)
        assert len(made) == 2 and not made[0].closed
        go.set()
        await asyncio.gather(first, second)
        await asyncio.sleep(0.01)

    asyncio.run(calls())
    assert made[0].closed and not made[1].closed
    assert [key[3] for key in transport._clients] == ["93.184.216.35"]


def test_calls_of_a_route_before_and_after_a_concurrency_change_share_one_client(
    monkeypatch,
) -> None:
    built = _install(monkeypatch, _Endpoint())

    async def sending(concurrency: int) -> None:
        for _ in range(20):
            await transport.post(_call(concurrency=concurrency), ["a"])
            await asyncio.sleep(0)

    async def both() -> None:
        # A long send that started before the change, beside the calls after it.
        await asyncio.gather(sending(2), sending(3))

    asyncio.run(both())
    assert len(built) == 1
    assert len(transport._clients) == 1


@pytest.mark.parametrize(
    ("concurrency", "max_concurrency"),
    # The second: a route saved before the setting was lowered runs at the setting, the
    # connections its client has.
    [(2, 32), (4, 2)],
)
def test_a_process_sends_a_route_at_most_its_concurrency_at_once(
    monkeypatch, concurrency: int, max_concurrency: int
) -> None:
    monkeypatch.setattr(settings, "embedding_route_max_concurrency", max_concurrency)
    now = 0
    most = 0

    class _Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal now, most
            now += 1
            most = max(most, now)
            await asyncio.sleep(0.01)
            now -= 1
            return _Endpoint().vectors(request)

    async def resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", resolve)
    monkeypatch.setattr(
        transport.hosts,
        "egress_client",
        lambda **kw: httpx.AsyncClient(transport=_Slow(), follow_redirects=False),
    )

    async def many() -> None:
        calls = (transport.post(_call(concurrency=concurrency), ["a"]) for _ in range(8))
        await asyncio.gather(*calls)

    asyncio.run(many())
    assert most == 2


def test_calls_before_and_after_a_change_run_at_most_the_larger_concurrency(
    monkeypatch,
) -> None:
    now = 0
    most = 0

    class _Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal now, most
            now += 1
            most = max(most, now)
            await asyncio.sleep(0.01)
            now -= 1
            return _Endpoint().vectors(request)

    async def resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", resolve)
    monkeypatch.setattr(
        transport.hosts, "egress_client", lambda **kw: httpx.AsyncClient(transport=_Slow())
    )

    async def many() -> None:
        old = [transport.post(_call(concurrency=2), ["a"]) for _ in range(8)]
        new = [transport.post(_call(concurrency=3), ["a"]) for _ in range(8)]
        await asyncio.gather(*old, *new)

    asyncio.run(many())
    assert most == 3
    [gate] = transport._gates.values()
    assert gate.busy == 0 and not gate.turn.locked()


@pytest.mark.parametrize(
    ("sends", "concurrency", "later"),
    # The last: the route's concurrency was lowered while the send ran.
    [(1, 1, 1), (2, 2, 2), (1, 4, 1)],
)
def test_a_call_is_let_in_before_the_long_sends_of_its_route_end(
    monkeypatch, sends: int, concurrency: int, later: int
) -> None:
    class _Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.005)
            return _Endpoint().vectors(request)

    async def resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", resolve)
    monkeypatch.setattr(
        transport.hosts, "egress_client", lambda **kw: httpx.AsyncClient(transport=_Slow())
    )
    batches = 30
    done: list[str] = []

    async def send(sending: asyncio.Event) -> None:
        # As routed.send does: one batch after another, nothing between them that waits.
        for _ in range(batches):
            await transport.post(_call(concurrency=concurrency), ["a"])
            done.append("batch")
            if len(done) >= sends:
                sending.set()

    async def run() -> int:
        await transport.post(_call(concurrency=concurrency), ["a"])  # the address pinned
        sending = asyncio.Event()
        running = [asyncio.create_task(send(sending)) for _ in range(sends)]
        await sending.wait()
        came = len(done)
        await transport.post(_call(concurrency=later), ["a"])
        waited = len(done) - came
        await asyncio.gather(*running)
        return waited

    waited = asyncio.run(run())
    # The batches in flight when it came, not the rest of the sends.
    assert waited <= 2 * sends
    assert len(done) == sends * batches


def test_a_call_cancelled_while_it_waits_passes_its_turn_on() -> None:
    order: list[str] = []

    async def run() -> None:
        gate = transport._Gate()

        async def call(name: str, hold: asyncio.Event) -> None:
            async with gate.slot(1):
                order.append(name)
                await hold.wait()

        go = asyncio.Event()
        first = asyncio.create_task(call("first", go))
        await asyncio.sleep(0.01)
        waiting = asyncio.create_task(call("cancelled", go))
        last = asyncio.create_task(call("last", go))
        await asyncio.sleep(0.01)
        waiting.cancel()
        await asyncio.sleep(0.01)
        go.set()
        await asyncio.wait_for(asyncio.gather(first, last), 1)
        assert gate.busy == 0 and not gate.turn.locked()

    asyncio.run(run())
    assert order == ["first", "last"]


def test_a_verification_takes_no_gate_and_no_pooled_client(monkeypatch) -> None:
    built = _install(monkeypatch, _Endpoint())
    _post(_call(pooled=False), ["a"])
    assert len(built) == 1  # its own, closed after the call
    assert not transport._clients and not transport._gates

    async def while_the_route_is_busy() -> None:
        async with transport._gate("acme", "served").slot(1):
            unpooled = _call(pooled=False, concurrency=1)
            await asyncio.wait_for(transport.post(unpooled, ["a"]), 1)

    asyncio.run(while_the_route_is_busy())


@pytest.mark.parametrize("pooled", [True, False])
def test_a_request_takes_the_connect_setting_to_connect_and_the_calls_timeout_for_the_rest(
    monkeypatch, pooled: bool
) -> None:
    """A route's call and a verification's alike: `embedding_route_connect_timeout_s` to
    reach the endpoint, the call's own timeout to write, to read and to wait for a
    connection."""
    endpoint = _Endpoint()
    _install(monkeypatch, endpoint)
    monkeypatch.setattr(settings, "embedding_route_connect_timeout_s", 0.75)
    _post(_call(timeout_s=7.0, pooled=pooled), ["a"])
    [request] = endpoint.requests
    assert request.extensions["timeout"] == {
        "connect": 0.75,
        "read": 7.0,
        "write": 7.0,
        "pool": 7.0,
    }


def test_a_process_holds_as_many_reply_buffers_as_its_setting_fits(monkeypatch) -> None:
    monkeypatch.setattr(settings, "embedding_route_reply_buffer_mb", 256)
    assert transport.calls_at_once() == 83
    monkeypatch.setattr(settings, "embedding_route_reply_buffer_mb", 1)
    assert transport.calls_at_once() == 1


def _slow(monkeypatch: pytest.MonkeyPatch, pause_s: float) -> Callable[[], int]:
    """Installs an endpoint that answers after `pause_s`; returns the most calls it saw at
    once."""
    now = 0
    most = 0

    class _Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal now, most
            now += 1
            most = max(most, now)
            await asyncio.sleep(pause_s)
            now -= 1
            return _Endpoint().vectors(request)

    async def resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", resolve)
    monkeypatch.setattr(
        transport.hosts,
        "egress_client",
        lambda **kw: httpx.AsyncClient(transport=_Slow(), follow_redirects=False),
    )
    return lambda: most


def test_an_orgs_content_route_is_bound_apart_from_its_served_route(monkeypatch) -> None:
    """Fails when the calls of an org's two routes share one bound or one client in a
    process: its content route would wait on the served route's calls, or the two would
    let in more calls than the client has connections."""
    most = _slow(monkeypatch, 0.01)

    async def both() -> None:
        await asyncio.gather(
            *(
                transport.post(_call(concurrency=1, role=role), ["a"])
                for role in ["served", "content"] * 3
            )
        )

    asyncio.run(both())
    assert most() == 2
    assert sorted(key[1] for key in transport._clients) == ["content", "served"]


def test_every_route_shares_the_process_reply_buffers(monkeypatch) -> None:
    monkeypatch.setattr(settings, "embedding_route_reply_buffer_mb", 7)
    most = _slow(monkeypatch, 0.01)

    async def many() -> None:
        await asyncio.gather(
            *(transport.post(_call(org=org, concurrency=4), ["a"]) for org in ["a", "b"] * 4)
        )

    asyncio.run(many())
    assert transport.calls_at_once() == 2
    assert most() == 2


def test_a_quiet_org_can_use_the_last_reply_buffer_under_the_reserve(monkeypatch) -> None:
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    monkeypatch.setattr(settings, "tenant_pool_reserve", 0.25)
    monkeypatch.setattr(settings, "embedding_route_reply_buffer_mb", 7)

    async def two() -> None:
        deadline = asyncio.get_running_loop().time() + 5
        buffers = transport._buffer()
        async with transport._started(_call(org="a"), deadline):
            assert buffers.full("a")
            assert not buffers.full("b")
            async with transport._started(_call(org="b"), deadline):
                assert buffers.held == {"a": 1, "b": 1}
        assert buffers.in_use == 0

    asyncio.run(two())


def test_a_call_that_finds_no_free_buffer_in_time_is_busy(monkeypatch) -> None:
    monkeypatch.setattr(settings, "embedding_route_reply_buffer_mb", 1)
    _slow(monkeypatch, 0.2)

    async def two() -> list[Any]:
        return await asyncio.gather(
            transport.post(_call(org="a", timeout_s=1.0), ["a"]),
            transport.post(_call(org="b", timeout_s=0.05), ["a"]),
            return_exceptions=True,
        )

    first, second = asyncio.run(two())
    assert first[1] == 7
    assert isinstance(second, RouteFailure)
    assert second.busy
    assert "no free call" in str(second)


def test_no_answer_within_the_timeout_fails(monkeypatch) -> None:
    class _Silent(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(5)
            raise AssertionError("not reached")

    async def resolve(host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(transport.hosts, "_resolve_in_loop", resolve)
    monkeypatch.setattr(
        transport.hosts, "egress_client", lambda **kw: httpx.AsyncClient(transport=_Silent())
    )
    with pytest.raises(RouteFailure, match="no answer within 0.05 s") as failed:
        _post(_call(timeout_s=0.05), ["a"])
    assert failed.value.timed_out and not failed.value.busy


def test_a_call_that_waited_most_of_its_timeout_to_start_is_busy_when_it_runs_out(
    monkeypatch,
) -> None:
    """Fails when the time a call waited for a slot in this process is charged to the
    route: a call that starts with little of its timeout left and runs out is the route's
    failure, which counts toward its breaker."""
    _slow(monkeypatch, 0.15)

    async def two() -> list[Any]:
        first = asyncio.ensure_future(transport.post(_call(concurrency=1, timeout_s=1.0), ["a"]))
        await asyncio.sleep(0.01)  # the first holds the route's one slot
        second = transport.post(_call(concurrency=1, timeout_s=0.2), ["a"])
        return await asyncio.gather(first, second, return_exceptions=True)

    first, second = asyncio.run(two())
    assert first[1] == 7
    assert isinstance(second, RouteFailure)
    assert second.busy and not second.timed_out
