"""A public client's client ID metadata document (`server.auth.client_metadata`): which URL
names a client, that only an allowlisted host is ever asked, the one pinned GET and what
its answer must hold, and how long a document is kept. No refusal is kept."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import client_metadata, oauth
from server.auth.client_metadata import ClientMetadataRefused
from server.core import hosts, ttl_cache
from server.settings import settings
from tests.unit import _hosts
from tests.unit.clock_fake import ManualClock, idle_time, needs_function_loop
from tests.unit.no_egress import no_sockets

URL = "https://app.example.com/oauth/client.json"
RETURN = "https://app.example.com/callback"
PUBLIC = "93.184.216.34"


def _document(**over: Any) -> dict[str, Any]:
    return {"client_id": URL, "client_name": "Acme Notes", "redirect_uris": [RETURN], **over}


class Host:
    """The client's host: what it answers each GET, and every request it was sent."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[httpx.Request], httpx.Response] = lambda r: self.json(_document())

    @staticmethod
    def json(body: object, **headers: str) -> httpx.Response:
        return httpx.Response(200, content=json.dumps(body).encode(), headers=headers)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    """`app.example.com`, allowlisted and resolving to a public address, served by `Host`."""
    served = Host()

    def new_client(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(served.handle), **kwargs)

    monkeypatch.setattr(client_metadata, "new_client", new_client)
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "app.example.com")
    _hosts.resolves(monkeypatch, lambda name: [PUBLIC])
    client_metadata.forget()
    yield served
    client_metadata.forget()


async def _refused(url: str = URL, *, issuer: str = "") -> str:
    with pytest.raises(ClientMetadataRefused) as e:
        await client_metadata.resolve(url, issuer=issuer)
    assert e.value.status_code == 422 and e.value.code == "CLIENT_METADATA_REFUSED"
    return e.value.reason


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        (URL, None),
        (URL + "/", None),  # another client than URL: never normalized to it
        ("https://app.example.com:8443/c", None),
        ("http://app.example.com/client.json", "not_https_url"),
        ("https://app.example.com", "not_https_url"),
        ("https://app.example.com/", "not_https_url"),
        ("https://app.example.com/a/../client.json", "not_https_url"),
        ("https://app.example.com/./client.json", "not_https_url"),
        ("https://app.example.com/client.json?v=1", "not_https_url"),
        ("https://app.example.com/client.json#top", "not_https_url"),
        ("https://user@app.example.com/client.json", "not_https_url"),
        ("https://app.example.com:port/client.json", "not_https_url"),
        ("https:///client.json", "not_https_url"),
        ("https://app.example.com/client json", "not_https_url"),
        ("https://app.example.com/" + "a" * 2048, "not_https_url"),
        ("HTTPS://app.example.com/client.json", "not_https_url"),
        ("https://loom.example.com/mcp", "own_issuer"),
    ],
)
def test_a_client_id_url_is_read_as_given(url: str, reason: str | None) -> None:
    assert client_metadata.check_url(url, issuer="https://loom.example.com/mcp") == reason


def test_only_an_https_client_id_is_a_url_client() -> None:
    assert client_metadata.is_url_client(URL)
    assert not client_metadata.is_url_client("4f1c2b")
    assert not client_metadata.is_url_client("http://app.example.com/client.json")


async def test_a_host_off_the_allowlist_is_never_looked_up_or_asked(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a URL whose host the operator never listed is resolved or fetched: the
    registration would make Loom send a request wherever its admin points it."""
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "other.example.com")
    monkeypatch.setattr(settings, "outbound_hosts_mode", "off")
    looked_up: list[str] = []
    _hosts.resolves(monkeypatch, lambda name: looked_up.append(name) or [PUBLIC])
    with no_sockets():
        assert await _refused() == "host_not_allowlisted"
    assert looked_up == [] and host.requests == []


async def test_a_document_is_fetched_once_from_the_vetted_address_and_kept(host: Host) -> None:
    document = await client_metadata.resolve(URL, issuer="")
    assert document.client_name == "Acme Notes" and document.redirect_uris == (RETURN,)
    assert await client_metadata.resolve(URL, issuer="") == document
    [sent] = host.requests
    assert (sent.method, str(sent.url)) == ("GET", f"https://{PUBLIC}/oauth/client.json")
    assert sent.headers["host"] == "app.example.com"
    assert sent.extensions["sni_hostname"] == "app.example.com"
    assert sent.headers["accept-encoding"] == "identity"


async def test_a_name_that_resolves_elsewhere_later_is_still_asked_at_the_vetted_address(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the GET looks the name up again: a host that answers a public address to
    the vetting lookup and a loopback one to the next would reach this server's own
    network."""
    answers = iter([[PUBLIC], ["127.0.0.1"]])
    _hosts.resolves(monkeypatch, lambda name: next(answers))
    await client_metadata.resolve(URL, issuer="")
    [sent] = host.requests
    assert sent.url.host == PUBLIC and sent.headers["host"] == "app.example.com"


def _status(code: int, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda r: httpx.Response(code, headers=headers)


def _body(content: bytes, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda r: httpx.Response(200, content=content, headers=headers)


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (_status(302, location="https://elsewhere.example.com/c.json"), "fetch_failed"),
        (_status(404), "fetch_failed"),
        (_body(b"{" + b" " * 5119 + b"}"), "too_large"),
        (_body(b"<html>sign in</html>", **{"content-type": "text/html"}), "not_json"),
        (_body(b"[]"), "not_json"),
        (_body(json.dumps(_document()).encode(), **{"content-encoding": "gzip"}), "fetch_failed"),
        (lambda r: Host.json(_document(client_id=URL + "/")), "client_id_mismatch"),
        (lambda r: Host.json(_document(client_secret="s")), "not_public_client"),
        (
            lambda r: Host.json(_document(token_endpoint_auth_method="client_secret_basic")),
            "not_public_client",
        ),
        (
            lambda r: Host.json(_document(jwks={"keys": []}, jwks_uri="https://a.example/j")),
            "invalid_document",
        ),
        (lambda r: Host.json(_document(grant_types=["client_credentials"])), "invalid_document"),
        (lambda r: Host.json(_document(response_types=["token"])), "invalid_document"),
        (
            lambda r: Host.json(_document(redirect_uris=[f"{RETURN}/{i}" for i in range(11)])),
            "invalid_document",
        ),
        (lambda r: Host.json(_document(redirect_uris=[])), "invalid_document"),
        (
            lambda r: Host.json(_document(redirect_uris=["http://app.example.com/cb"])),
            "invalid_document",
        ),
    ],
    ids=[
        "redirect",
        "missing",
        "5121-bytes",
        "html",
        "array",
        "compressed",
        "other-client-id",
        "client-secret",
        "secret-auth",
        "jwks-and-jwks-uri",
        "no-code-grant",
        "no-code-response",
        "11-redirect-uris",
        "no-redirect-uri",
        "remote-http-redirect",
    ],
)
async def test_an_answer_that_is_no_public_clients_document_is_refused_and_not_kept(
    host: Host, answer: Callable[[httpx.Request], httpx.Response], reason: str
) -> None:
    host.answer = answer
    assert await _refused() == reason
    assert await _refused() == reason
    assert len(host.requests) == 2  # asked again: a refusal is never kept


async def test_a_document_of_exactly_the_bound_is_read(host: Host) -> None:
    raw = json.dumps(_document()).encode()
    padded = raw[:-1] + b" " * (client_metadata.MAX_DOCUMENT_BYTES - len(raw)) + b"}"
    host.answer = _body(padded)
    assert (await client_metadata.resolve(URL, issuer="")).client_id == URL


async def test_a_refusal_never_shows_what_the_document_holds(host: Host) -> None:
    host.answer = lambda r: Host.json(_document(redirect_uris=["javascript:alert(1)"]))
    with pytest.raises(ClientMetadataRefused) as e:
        await client_metadata.resolve(URL, issuer="")
    assert e.value.reason == "invalid_document" and "redirect_uris" in e.value.message
    assert "javascript" not in e.value.message


async def test_a_host_that_resolves_to_a_private_address_is_refused_unasked(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hosts.resolves(monkeypatch, lambda name: ["10.0.0.5"])
    assert await _refused() == "host_not_public"
    assert host.requests == []


async def test_a_private_host_the_operator_lists_is_asked_by_its_name(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a host in `oauth_client_metadata_private_hosts` is refused for its private
    address, or is asked at an address in place of its name: the operator listed the name."""
    monkeypatch.setattr(settings, "oauth_client_metadata_private_hosts", "app.example.com")
    _hosts.resolves(monkeypatch, lambda name: ["10.0.0.5"])
    assert (await client_metadata.resolve(URL, issuer="")).client_id == URL
    [sent] = host.requests
    assert str(sent.url) == URL and "sni_hostname" not in sent.extensions


async def test_a_private_host_off_the_allowlist_is_still_refused_unasked(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oauth_client_metadata_private_hosts", "app.example.com")
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "other.example.com")
    looked_up: list[str] = []
    _hosts.resolves(monkeypatch, lambda name: looked_up.append(name) or ["10.0.0.5"])
    assert await _refused() == "host_not_allowlisted"
    assert looked_up == [] and host.requests == []


async def test_the_issuers_own_url_is_refused_unasked(host: Host) -> None:
    assert await _refused(issuer=URL) == "own_issuer"
    assert host.requests == []


async def test_a_host_that_does_not_answer_in_time_is_refused(host: Host) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer", request=request)

    host.answer = slow
    assert await _refused() == "fetch_failed"


@pytest_asyncio.fixture(loop_scope="function")
async def idle_clock(request: pytest.FixtureRequest) -> AsyncIterator[ManualClock]:
    """Loop time moves only while every task waits, so the fetch's deadline passes at the
    setting exactly, whatever the host's load, and no test waits for it."""
    needs_function_loop(request)
    loop = asyncio.get_running_loop()
    with idle_time(loop, ManualClock(t=loop.time())) as clock:
        yield clock


@pytest.mark.asyncio(loop_scope="function")
async def test_a_whole_fetch_is_bounded_by_its_timeout(host: Host, idle_clock: ManualClock) -> None:
    """Fails when only each read is bounded: a host that trickles its answer would hold the
    authorization open for as long as it likes (here until the size bound refuses it)."""

    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            while True:
                await asyncio.sleep(0.4)
                yield b" "

    host.answer = lambda r: httpx.Response(200, stream=Trickle())
    began = idle_clock.monotonic()
    assert await _refused() == "fetch_failed"
    elapsed = idle_clock.monotonic() - began
    assert elapsed == pytest.approx(settings.oauth_client_metadata_fetch_timeout_s)


@pytest.mark.asyncio(loop_scope="function")
async def test_a_slow_name_lookup_is_bounded_by_the_fetch_timeout(
    host: Host, idle_clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lookup runs before the deadline starts: a nameserver that never
    answers would hold every registration and authorization open past the setting."""

    async def never_answers(name: str) -> list[str]:
        await asyncio.sleep(30)
        return [PUBLIC]

    monkeypatch.setattr(hosts, "_resolve_in_loop", never_answers)
    began = idle_clock.monotonic()
    assert await _refused() == "fetch_failed"
    elapsed = idle_clock.monotonic() - began
    assert elapsed == pytest.approx(settings.oauth_client_metadata_fetch_timeout_s)
    assert host.requests == []


@pytest.mark.parametrize(
    ("cache_control", "kept"),
    [
        ("max-age=10", 60),
        ("public, max-age=600", 600),
        ("max-age=999999", 3600),
        ("max-age=99999999999999999999", 3600),
        ("no-store, max-age=600", 60),
        ("no-cache", 60),
        ("", 60),
    ],
)
def test_a_document_is_kept_for_its_max_age_within_the_bounds(
    cache_control: str, kept: int
) -> None:
    assert client_metadata._lifetime(cache_control) == kept


@pytest.mark.parametrize(
    ("cache_control", "kept"),
    [
        ("max-age=120", 120),
        ("max-age=600", 300),
        ("max-age=99999999999999999999", 300),
    ],
)
def test_a_document_is_kept_at_most_the_bound_the_operator_sets(
    cache_control: str, kept: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the upper bound is a constant: a document would be kept past the
    `oauth_client_metadata_max_age_s` an operator set below the default."""
    monkeypatch.setattr(settings, "oauth_client_metadata_max_age_s", 300)
    assert client_metadata._lifetime(cache_control) == kept


async def test_a_document_is_served_kept_for_its_answers_lifetime_then_asked_again(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(client_metadata, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    host.answer = lambda r: Host.json(_document(), **{"cache-control": "max-age=10"})
    await client_metadata.resolve(URL, issuer="")
    clock.advance(59)
    await client_metadata.resolve(URL, issuer="")
    assert len(host.requests) == 1  # kept the 60 s floor, not the answer's 10
    clock.advance(2)
    await client_metadata.resolve(URL, issuer="")
    assert len(host.requests) == 2


@pytest.mark.parametrize(
    ("asked", "allowed"),
    [
        (RETURN, True),
        (RETURN + "/", False),
        ("https://app.example.com:8443/callback", False),
        ("http://127.0.0.1:53111/callback", True),
        ("http://127.0.0.1:9/callback", True),
        ("http://127.0.0.1:53111/other", False),
        ("http://localhost:53111/callback", False),
        ("http://127.0.0.1:53111/callback?x=1", False),
    ],
)
def test_a_redirect_uri_is_one_the_document_names_or_a_loopback_one_on_another_port(
    asked: str, allowed: bool
) -> None:
    document = client_metadata.ClientMetadataDocument.model_validate(
        _document(redirect_uris=[RETURN, "http://127.0.0.1/callback"])
    )
    assert client_metadata.redirect_allowed(document, asked) is allowed


def test_a_clients_name_keeps_printable_characters_cut_to_its_bound() -> None:
    document = client_metadata.ClientMetadataDocument.model_validate(
        _document(client_name="Acme\u202e\x00 Notes" + "x" * 200)
    )
    assert document.client_name.startswith("Acme Notes")
    assert len(document.client_name) == oauth.CLIENT_NAME_MAX
