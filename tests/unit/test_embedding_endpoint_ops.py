"""`org.set_embedding_endpoint`, `org.embedding_endpoint` and the platform admin's
`/v1/admin/embedding_endpoint.set`: an org admin on its own token sets a route that a
verification passed and reads it back without its key; a platform admin admits a host, holds
or clears a route and never sets a URL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.auth import grant_claims
from server.core import embedding_routes, secrets_at_rest
from server.core.errors import AuthInsufficientError, GatewayRequiredError, ValidationError
from server.embedding.fake import FakeNGramEmbedder
from server.identity.api.models_embedding_endpoint import (
    EmbeddingEndpointAdminInput,
    OrgEmbeddingEndpointInput,
    OrgSetEmbeddingEndpointInput,
)
from server.identity.app import embedding_endpoint as handler
from server.identity.app import embedding_route_verify
from server.llm import embedding_route

SPACE = "space-a"
URL = "https://embed.acme.example/v1"


class _Table:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    async def get(self, org: str, role: str) -> dict[str, Any] | None:
        found = self.rows.get((org, role))
        return dict(found) if found is not None else None

    async def write(self, row: dict[str, Any]) -> None:
        self.rows[row["org"], row["role"]] = dict(row)

    async def all_rows(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows.values()]


class _Verify:
    def __init__(self) -> None:
        self.why: dict[str, str] = {}
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, route: Any, embedder: Any, space: str) -> str:
        self.asked.append((route.base_url, space))
        return self.why.get(space, "")


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    found = _Table()

    @asynccontextmanager
    async def held(*_: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(embedding_routes, "get", found.get)
    monkeypatch.setattr(embedding_routes, "write", found.write)
    monkeypatch.setattr(embedding_routes, "all_rows", found.all_rows)
    monkeypatch.setattr(grant_claims, "embedding_route_change", held)
    monkeypatch.setattr(grant_claims, "embedding_route_admissions", held)
    monkeypatch.setattr(embedding_route, "note_change", lambda: None)
    return found


@pytest.fixture
def verify(monkeypatch: pytest.MonkeyPatch) -> _Verify:
    fake = _Verify()
    embedder = FakeNGramEmbedder(dim=8, space=SPACE)

    async def spaces() -> list[tuple[str, str, Any]]:
        return [(SPACE, "fake-8", embedder), ("space-b", "next-8", embedder)]

    monkeypatch.setattr(embedding_route_verify, "verify", fake)
    monkeypatch.setattr(handler, "_spaces_to_verify", spaces)
    return fake


@pytest.fixture
def org_admin(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    from server.auth import authz

    state = {"reach": True}
    monkeypatch.setattr("server.auth.context.current_auth", lambda: object())
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: state["reach"])
    monkeypatch.setattr(handler, "caller", lambda org: "alice")
    return state


def _set(**body: Any) -> Any:
    values = {"org": "acme", "base_url": URL, "api_key": "org-key", **body}
    return asyncio.run(
        handler.handle_org_set_embedding_endpoint(OrgSetEmbeddingEndpointInput(**values))
    )


def _read(org: str = "acme") -> Any:
    return asyncio.run(handler.handle_org_embedding_endpoint(OrgEmbeddingEndpointInput(org=org)))


def _admin(**body: Any) -> Any:
    values = {"org": "acme", **body}
    return asyncio.run(handler.admin_set(EmbeddingEndpointAdminInput(**values), "platform:ops"))


def test_a_verified_route_is_stored_with_its_key_sealed_and_read_without_it(
    table, verify, org_admin
) -> None:
    out = _set(fallback_to_deployment=True, concurrency=6)
    row = table.rows["acme", "served"]
    assert row["base_url"] == URL and row["key_enc"] != "org-key"
    assert secrets_at_rest.unseal(embedding_routes.KEY_PURPOSE, row["key_enc"]) == "org-key"
    assert (row["fallback"], row["concurrency"], row["generation"]) == (1, 6, 1)
    assert [s.model for s in out.spaces] == ["fake-8", "next-8"]
    assert out.has_key and "org-key" not in out.model_dump_json()
    assert out.note == embedding_route.EMBEDDING_ONLY
    assert _read().model_dump() == out.model_dump()
    assert verify.asked == [(URL, SPACE), (URL, "space-b")]


def test_a_route_that_fails_verification_for_the_current_space_is_refused_unstored(
    table, verify, org_admin
) -> None:
    verify.why[SPACE] = "the endpoint answered HTTP 401"
    with pytest.raises(ValidationError) as refused:
        _set()
    assert refused.value.extra["reason"] == "embedding_route_unverified"
    assert "answered HTTP 401" in refused.value.message
    assert table.rows == {}


def test_a_queued_target_the_endpoint_does_not_serve_is_left_unverified(
    table, verify, org_admin
) -> None:
    verify.why["space-b"] = "its vectors differ from the deployment's"
    out = _set()
    assert [s.model for s in out.spaces] == ["fake-8"]


def test_the_generation_moves_only_when_the_url_key_or_spaces_do(table, verify, org_admin):
    _set()
    _set(api_key=None, fallback_to_deployment=True)  # same URL: the stored key is kept
    row = table.rows["acme", "served"]
    assert row["generation"] == 1 and row["fallback"] == 1
    assert secrets_at_rest.unseal(embedding_routes.KEY_PURPOSE, row["key_enc"]) == "org-key"
    _set(base_url="https://other.acme.example/v1", api_key=None)
    row = table.rows["acme", "served"]
    assert row["generation"] == 2 and row["key_enc"] == ""  # no key follows to a new host


def test_an_empty_url_clears_the_route_and_its_key(table, verify, org_admin) -> None:
    _set()
    out = _set(base_url="", api_key=None)
    row = table.rows["acme", "served"]
    assert (row["base_url"], row["key_enc"], row["spaces"]) == ("", "", "[]")
    assert out.state == "none" and not out.has_key


def test_only_an_org_admin_on_its_own_token_sets_or_reads_the_route(table, verify, org_admin):
    org_admin["reach"] = False
    with pytest.raises(AuthInsufficientError):
        _set()
    with pytest.raises(AuthInsufficientError):
        _read()
    assert table.rows == {}


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("http://embed.acme.example/v1", "must be https"),
        ("https://user:pw@embed.acme.example/v1", "user name or password"),
        ("https://embed.acme.example/v1?key=x", "query or a fragment"),
    ],
)
def test_a_url_the_route_may_not_take_is_refused(table, verify, org_admin, url, why) -> None:
    with pytest.raises(ValidationError, match=why):
        _set(base_url=url)
    assert verify.asked == []


def test_a_concurrency_past_the_deployments_bound_is_refused(
    table, verify, org_admin, settings_override
) -> None:
    settings_override(embedding_route_max_concurrency=8)
    with pytest.raises(ValidationError, match="at most 8"):
        _set(concurrency=9)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"embedding_model": "bedrock:amazon.titan-embed-text-v2:0"}, "bedrock"),
        ({"embedding_model": "gemini-embedding-001"}, "gemini"),
    ],
)
def test_a_deployment_whose_embedder_a_route_cannot_speak_for_refuses_the_set(
    table, verify, org_admin, settings_override, change, why
) -> None:
    settings_override(**change)
    with pytest.raises(ValidationError, match=why) as refused:
        _set()
    assert refused.value.extra["reason"] == "embedding_route_refused"


def test_a_compatible_deployment_with_no_input_limit_refuses_the_set(
    table, verify, org_admin, settings_override, monkeypatch
) -> None:
    from server.embedding import embedder

    monkeypatch.setattr(embedder, "provider_for", lambda model: "compatible")
    settings_override(embedding_max_input_tokens=0)
    with pytest.raises(ValidationError, match="LOOM_EMBEDDING_MAX_INPUT_TOKENS"):
        _set()


def test_a_required_gateway_refuses_the_set(table, verify, org_admin, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(type(settings), "gateway_required", lambda self: True)
    monkeypatch.setattr(type(settings), "gateway_required_by", lambda self: "the deployment")
    with pytest.raises(GatewayRequiredError):
        _set()


def test_a_platform_admin_admits_a_private_host_with_its_ranges_alone(table, org_admin):
    out = _admin(action="admit", host="gpu.acme.internal", private=True, ranges=["10.1.0.0/16"])
    row = table.rows["acme", "served"]
    assert (row["admitted_host"], row["admitted_private"]) == ("gpu.acme.internal", 1)
    assert row["admitted_ranges"] == ["10.1.0.0/16"] and row["platform_by"] == "platform:ops"
    assert row["base_url"] == "" and out.state == "none"


@pytest.mark.parametrize(
    ("body", "why"),
    [
        ({"private": True, "ranges": []}, "names its address ranges"),
        ({"private": False, "ranges": ["10.0.0.0/8"]}, "only a private host"),
        ({"private": True, "ranges": ["8.8.8.0/24"]}, "not inside an RFC 1918"),
        ({"private": True, "ranges": ["127.0.0.1/32"]}, "loopback"),
        ({"private": True, "ranges": ["::1/128"]}, "loopback"),
        ({"private": True, "ranges": ["169.254.0.0/16"]}, "not inside an RFC 1918"),
    ],
)
def test_an_admission_outside_the_private_ranges_is_refused(table, org_admin, body, why):
    with pytest.raises(ValidationError, match=why):
        _admin(action="admit", host="gpu.acme.internal", **body)


def test_an_admission_overlapping_another_orgs_range_is_refused(table, org_admin) -> None:
    _admin(
        org="beta", action="admit", host="gpu.beta.internal", private=True, ranges=["10.1.0.0/16"]
    )
    with pytest.raises(ValidationError, match="another org"):
        _admin(action="admit", host="gpu.acme.internal", private=True, ranges=["10.1.2.0/24"])


def test_a_loopback_admission_needs_the_development_setting(table, org_admin, settings_override):
    settings_override(embedding_route_allow_loopback_http=True)
    _admin(action="admit", host="127.0.0.1", private=True, ranges=["127.0.0.1/32", "::1/128"])
    assert table.rows["acme", "served"]["admitted_ranges"] == ["127.0.0.1/32", "::1/128"]


def test_a_platform_admin_holds_releases_and_clears_a_route(table, verify, org_admin) -> None:
    _set()
    assert _admin(action="hold").state == "held"
    assert table.rows["acme", "served"]["held"] == 1
    assert _admin(action="release").state != "held"
    out = _admin(action="clear")
    row = table.rows["acme", "served"]
    assert (row["base_url"], row["key_enc"], row["generation"]) == ("", "", 2)
    assert out.state == "none"


def test_the_audit_row_names_the_host_and_never_the_key() -> None:
    body = OrgSetEmbeddingEndpointInput(org="acme", base_url=URL + "/path", api_key="org-key")
    subject = handler.set_audit_subject(body, None)
    assert subject == {
        "role": "served",
        "host": "embed.acme.example",
        "fallback_to_deployment": False,
        "concurrency": 4,
        "key_sent": True,
    }
    assert "org-key" not in str(subject)


def test_a_clear_goes_through_whatever_the_deployment_now_is(
    table, verify, org_admin, settings_override, monkeypatch
) -> None:
    from server.settings import settings

    _set()
    settings_override(embedding_model="bedrock:amazon.titan-embed-text-v2:0")
    monkeypatch.setattr(type(settings), "gateway_required", lambda self: True)
    out = _set(base_url="", api_key=None)
    row = table.rows["acme", "served"]
    assert (row["base_url"], row["key_enc"], row["generation"]) == ("", "", 2)
    assert out.state == "none"


def test_a_route_that_failed_a_call_since_its_save_reads_failing(
    table, verify, org_admin, monkeypatch
) -> None:
    monkeypatch.setattr("server.embedding.embedder.served_space", lambda: SPACE)
    assert _set().state == "verified"
    table.rows["acme", "served"]["last_error"] = "the endpoint answered HTTP 500"
    assert _read().state == "failing"
    assert _set(api_key=None).state == "verified"  # a save clears the last error


def test_a_platform_admin_reads_the_host_admission_and_state_alone(table, verify, org_admin):
    _set(base_url=URL + "/tenant-path")
    table.rows["acme", "served"]["last_error"] = "the endpoint answered HTTP 500"
    out = _admin(action="hold")
    assert out.model_dump() == {
        "org": "acme",
        "role": "served",
        "host": "embed.acme.example",
        "state": "held",
        "admitted_host": "",
        "admitted_private": False,
        "admitted_ranges": [],
    }


def test_plain_http_is_taken_only_for_a_host_admitted_within_loopback(
    table, verify, org_admin, settings_override
) -> None:
    settings_override(embedding_route_allow_loopback_http=True)
    _admin(action="admit", host="127.0.0.1", private=True, ranges=["127.0.0.1/32"])
    _set(base_url="http://127.0.0.1:9999/v1")
    _admin(action="admit", host="gpu.acme.internal", private=True, ranges=["10.1.0.0/16"])
    with pytest.raises(ValidationError, match="must be https"):
        _set(base_url="http://gpu.acme.internal/v1")
