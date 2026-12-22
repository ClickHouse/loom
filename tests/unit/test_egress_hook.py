"""Every server httpx client checks the outbound host allowlist before its first byte: a
refused request reaches no other hook and no transport, and its refusal is no httpx error
that a retry layer would resend."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from server.clients import _http
from server.core import hosts
from server.core.errors import CLASS_BY_CODE, EgressRefused
from server.settings import settings
from tests.unit.no_egress import Recorder

Seen = list[tuple[str, str, str]]


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> Iterator[Seen]:
    calls: Seen = []
    monkeypatch.setattr(hosts, "_observers", [lambda h, c, m: calls.append((h, c, m))])
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", "api.example.com")
    hosts._allow_cache.clear()
    yield calls
    hosts._allow_cache.clear()


def _clients(transport: httpx.MockTransport) -> list[httpx.AsyncClient]:
    """One client of each kind a server module builds."""
    return [
        _http.new_client(transport=transport),
        hosts.egress_client(transport=transport),
        _http._build(transport=transport),
    ]


@pytest.mark.asyncio
async def test_enforce_refuses_an_unlisted_host_before_any_byte(
    seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    rec = Recorder()
    for client in _clients(rec.transport()):
        async with client:
            with pytest.raises(EgressRefused) as refused:
                await client.get("https://unlisted.example.com/v1/x")
            assert "unlisted.example.com is not on the outbound host allowlist" in str(
                refused.value
            )
            assert not isinstance(refused.value, httpx.HTTPError)
            r = await client.get("https://api.example.com/v1/x")
            assert r.status_code == 599
    assert rec.hosts == ["api.example.com"] * 3
    assert [h for h, _, _ in seen] == ["unlisted.example.com"] * 3


@pytest.mark.asyncio
async def test_report_sends_and_tells_the_observers(
    seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    rec = Recorder()
    async with _http.new_client(transport=rec.transport()) as client:
        r = await client.get("https://unlisted.example.com/")
    assert r.status_code == 599
    assert rec.hosts == ["unlisted.example.com"]
    assert seen and seen[0][0] == "unlisted.example.com" and seen[0][2] == "report"


@pytest.mark.asyncio
async def test_off_sends_without_a_check(seen: Seen, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "off")
    rec = Recorder()
    async with _http.new_client(transport=rec.transport()) as client:
        await client.get("https://unlisted.example.com/")
    assert rec.hosts == ["unlisted.example.com"] and seen == []


@pytest.mark.asyncio
async def test_the_check_runs_before_the_callers_own_hooks(
    seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model client's gateway hook adds identity headers and books a budget: a refused
    request never reaches it."""
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    reached: list[str] = []

    async def own(request: httpx.Request) -> None:
        reached.append(request.url.host)

    rec = Recorder()
    async with _http._build(transport=rec.transport(), event_hooks={"request": [own]}) as client:
        with pytest.raises(EgressRefused):
            await client.get("https://unlisted.example.com/")
        await client.get("https://api.example.com/")
    assert reached == ["api.example.com"]
    hooks = hosts.egress_hooks({"request": [own], "response": [own]})
    assert hooks == {"request": [hosts.egress_hook, own], "response": [own]}


@pytest.mark.asyncio
async def test_a_redirect_to_an_unlisted_host_is_refused(
    seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://unlisted.example.com/"})

    async with _http.new_client(
        transport=httpx.MockTransport(answer), follow_redirects=True
    ) as client:
        with pytest.raises(EgressRefused):
            await client.get("https://api.example.com/")
    assert sent == ["api.example.com"]


@pytest.mark.asyncio
async def test_a_pinned_send_is_not_checked_again(
    seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pinned send's URL holds the vetted address and its name rides in `sni_hostname`:
    `vet_host` checked the name before the address was pinned."""
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    rec = Recorder()
    async with hosts.egress_client(transport=rec.transport()) as client:
        await client.get("https://192.0.2.10/", extensions={"sni_hostname": "hooks.example.com"})
    assert rec.hosts == ["192.0.2.10"] and seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "elsewhere",
    [
        "https://other.example.com/v1/whoami",
        "http://loom.example.com/v1/whoami",
        "https://loom.example.com:8443/v1/whoami",
    ],
    ids=["host", "scheme", "port"],
)
async def test_the_own_address_client_sends_to_its_origin_alone(
    seen: Seen, monkeypatch: pytest.MonkeyPatch, elsewhere: str
) -> None:
    """The security canary's client admits `public_base_url`'s origin in place of the
    allowlist, which never lists it, and refuses any other before a byte is sent."""
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    rec = Recorder()
    async with _http.own_address_client(
        "https://loom.example.com", transport=rec.transport()
    ) as client:
        assert (await client.get("/v1/whoami")).status_code == 599
        with pytest.raises(EgressRefused):
            await client.get(elsewhere)
    assert rec.hosts == ["loom.example.com"] and seen == []


@pytest.mark.asyncio
async def test_the_own_address_client_follows_no_redirect(seen: Seen) -> None:
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://loom.example.com/next"})

    async with _http.own_address_client(
        "https://loom.example.com", transport=httpx.MockTransport(answer)
    ) as client:
        r = await client.get("/v1/whoami")
    assert r.status_code == 302 and sent == ["https://loom.example.com/v1/whoami"]


@pytest.mark.asyncio
async def test_an_expected_refusal_is_refused_and_tells_no_observer(
    seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The security canary's webhook probes: refused as anyone's, with no host left for an
    operator to list."""
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")
    assert hosts.egress_refuses("unlisted.example.com")
    assert not hosts.egress_refuses("api.example.com")
    assert seen == []  # the predicate tells no observer either
    with hosts.expected_refusals():
        assert hosts.egress_check("unlisted.example.com")
    assert seen == []
    assert hosts.egress_check("unlisted.example.com") and len(seen) == 1
    monkeypatch.setattr(settings, "outbound_hosts_mode", "report")
    assert not hosts.egress_refuses("unlisted.example.com")


def test_the_refusal_is_a_configuration_error_never_retried() -> None:
    e = EgressRefused("x is not on the outbound host allowlist")
    assert (e.code, e.status_code) == ("EGRESS_REFUSED", 503)
    assert CLASS_BY_CODE["EGRESS_REFUSED"] == ("configuration", False)
