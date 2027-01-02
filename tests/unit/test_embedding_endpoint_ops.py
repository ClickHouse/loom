"""`org.set_embedding_endpoint`, `org.embedding_endpoint` and the platform admin's
`/v1/admin/embedding_endpoint.set`: an org admin on its own token sets a route that a
verification passed and reads it back without its key; a platform admin admits a host, holds
or clears a route and never sets a URL."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.auth import grant_claims
from server.clients.embedding_route import RouteFailure
from server.core import embedding_routes, secrets_at_rest
from server.core.errors import (
    AuthInsufficientError,
    GatewayRequiredError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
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
        # Why a space fails its full batch of long canaries alone.
        self.batch_why: dict[str, str] = {}
        self.asked: list[tuple[str, str]] = []
        # The spaces checked with a full batch of long canaries.
        self.full: list[str] = []
        # A busy call's failure, raised for every space while set.
        self.busy: RouteFailure | None = None
        # What happens once while the next check runs, such as a platform admin's change.
        self.meanwhile: Callable[[], Awaitable[Any]] | None = None

    async def __call__(
        self, route: Any, embedder: Any, space: str, *, documents: bool, full: bool = True
    ) -> str:
        self.asked.append((route.base_url, space))
        if (meanwhile := self.meanwhile) is not None:
            self.meanwhile = None
            await meanwhile()
        if self.busy is not None:
            raise self.busy
        if full:
            self.full.append(space)
        return self.why.get(space, "") or (self.batch_why.get(space, "") if full else "")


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

    async def spaces(role: str) -> list[embedding_route_verify.Space]:
        return [
            embedding_route_verify.Space(SPACE, "fake-8", embedder, required=True),
            embedding_route_verify.Space("space-b", "next-8", embedder, required=False),
        ]

    monkeypatch.setattr(embedding_route_verify, "verify", fake)
    monkeypatch.setattr(embedding_route_verify, "spaces_to_verify", spaces)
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


def _read(org: str = "acme", role: str = "served") -> Any:
    return asyncio.run(
        handler.handle_org_embedding_endpoint(OrgEmbeddingEndpointInput(org=org, role=role))
    )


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


def test_a_save_whose_verification_is_busy_answers_503_and_stores_nothing(
    table, verify, org_admin
) -> None:
    """Fails when a wait the endpoint asked for, or a call this process had no room to
    send, refuses the save as an endpoint that failed verification (422)."""
    verify.busy = RouteFailure("asked to wait (HTTP 429)", busy=True, retry_after_s=4.2)
    with pytest.raises(OverloadedError) as refused:
        _set()
    assert refused.value.extra == {"reason": "embedding_route_busy", "retry_after_s": 5}
    assert "asked to wait (HTTP 429)" in refused.value.message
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


def test_the_read_names_the_model_and_width_the_endpoint_must_answer(
    table, org_admin, settings_override, monkeypatch
) -> None:
    """Fails when an org admin, before the first save, cannot learn the model name its
    server must answer as and the width of its vectors, or when a deployment no route can
    stand in for names one."""
    from server.embedding import embedder
    from server.settings import settings

    monkeypatch.setattr(embedder, "get_embedder", lambda: FakeNGramEmbedder(dim=8))
    monkeypatch.setattr(embedder, "served_refusal", lambda: None)
    out = _read()
    assert (out.state, out.model, out.dims) == ("none", "fake-ngram-8", 8)
    missing = embedder.EmbedderKeyMissing("text-embedding-3-large", "openai", "no key")
    monkeypatch.setattr(embedder, "served_refusal", lambda: missing)
    out = _read()
    assert (out.model, out.dims) == ("", 0)
    monkeypatch.setattr(embedder, "served_refusal", lambda: None)
    settings_override(embedding_model="bedrock:amazon.titan-embed-text-v2:0")
    out = _read()
    assert (out.model, out.dims) == ("", 0)
    settings_override(embedding_model="text-embedding-3-large")
    monkeypatch.setattr(type(settings), "gateway_required", lambda self: True)
    out = _read()
    assert (out.model, out.dims) == ("", 0)


def test_the_content_route_names_its_model_and_never_fails_on_refused_settings(
    table, org_admin, settings_override, monkeypatch
) -> None:
    """Fails when the content route's read does not name the content endpoint's model, or
    when a content model the boot allows without content namespaces (an empty one under
    the compatible provider) fails its read or a clear of it, or a set of it answers
    anything but a refusal that names the setting."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    settings_override(
        content_embedding_provider="compatible",
        content_embedding_model="bge-m3",
        content_embedding_base_url="https://content.example/v1",
        content_embedding_max_input_tokens=8192,
    )
    out = _read(role="content")
    assert (out.state, out.model, out.dims) == ("none", "bge-m3", 1024)
    settings_override(content_embedding_model="")
    out = _read(role="content")
    assert (out.state, out.model, out.dims) == ("none", "", 0)
    out = _set(role="content", base_url="", api_key=None)
    assert (out.state, out.model) == ("none", "")
    assert table.rows["acme", "content"]["base_url"] == ""
    table.rows["acme", "content"]["base_url"] = URL
    out = _read(role="content")
    assert (out.state, out.model, out.dims) == ("not_verified", "", 0)
    with pytest.raises(ValidationError, match="LOOM_CONTENT_EMBEDDING_MODEL") as refused:
        _set(role="content", api_key=None)
    assert refused.value.extra["reason"] == "embedding_route_refused"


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


def test_a_route_saved_before_the_bound_was_lowered_reads_and_tests_at_the_bound(
    table, verify, org_admin, settings_override
) -> None:
    settings_override(embedding_route_max_concurrency=16)
    _set(concurrency=16)
    settings_override(embedding_route_max_concurrency=8)
    out = _read()
    assert out.concurrency == 8
    # A Test sends back the concurrency it read, which the save takes.
    again = _set(concurrency=out.concurrency, api_key=None)
    assert again.concurrency == table.rows["acme", "served"]["concurrency"] == 8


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


def test_a_platform_clear_while_a_save_verifies_refuses_the_save_and_stays(
    table, verify, org_admin
) -> None:
    """Fails when the save, as a panel's Test sends it (no key: the stored one is kept),
    writes over a clear that landed while it verified the endpoint, and the cleared key
    comes back."""
    _set()
    verify.meanwhile = lambda: handler.admin_set(
        EmbeddingEndpointAdminInput(org="acme", action="clear"), "platform:ops"
    )
    with pytest.raises(PreconditionFailedError) as refused:
        _set(api_key=None)
    assert refused.value.extra["reason"] == "embedding_route_changed"
    row = table.rows["acme", "served"]
    assert (row["base_url"], row["key_enc"], row["generation"]) == ("", "", 2)


def test_a_platform_hold_while_a_save_verifies_stays_on_the_saved_route(
    table, verify, org_admin
) -> None:
    """A hold moves no generation, so the save goes through. Fails when the save writes
    the route as it read it before verifying, which releases the hold."""
    _set()
    verify.meanwhile = lambda: handler.admin_set(
        EmbeddingEndpointAdminInput(org="acme", action="hold"), "platform:ops"
    )
    assert _set(api_key=None, expected_generation=1).state == "held"
    assert table.rows["acme", "served"]["held"] == 1


def test_a_save_of_a_route_changed_since_its_caller_read_it_is_refused_unverified(
    table, verify, org_admin
) -> None:
    """Fails when a save carries the generation its caller read and still overwrites a
    platform admin's clear made since, or sends the endpoint its canaries first."""
    read = _set().generation
    assert _read().generation == read == 1
    _admin(action="clear")
    verify.asked.clear()
    for body in ({"api_key": None}, {"base_url": "", "api_key": None}):
        with pytest.raises(PreconditionFailedError):
            _set(expected_generation=read, **body)
    assert verify.asked == []
    row = table.rows["acme", "served"]
    assert (row["base_url"], row["key_enc"], row["generation"]) == ("", "", 2)
    assert _set(expected_generation=2).generation == 3  # read again, the save goes through


def test_only_an_org_admins_set_or_clear_moves_who_changed_the_route_and_when(
    table, verify, org_admin
) -> None:
    """Fails when a call's failure or a platform admin's change moves the time the panel
    shows beside the org admin who last changed the route (a recheck's:
    test_embedding_route_recheck)."""
    from server.llm.embedding_route import _keep_error, route_of_row

    saved = _set()
    assert (saved.updated_by, saved.updated_at) == (
        "alice",
        table.rows["acme", "served"]["updated_at"],
    )
    asyncio.run(_keep_error(route_of_row(table.rows["acme", "served"]), "answered HTTP 500"))
    _admin(action="hold")
    _admin(action="admit", host="embed.acme.example")
    shown = _read()
    assert shown.last_error == "answered HTTP 500" and shown.state == "held"
    assert (shown.updated_by, shown.updated_at) == (saved.updated_by, saved.updated_at)
    cleared = _admin(action="clear")
    assert cleared.state == "none"
    assert (_read().updated_by, _read().updated_at) == (saved.updated_by, saved.updated_at)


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


def _routed(**kw: Any) -> embedding_route.Route:
    values: dict[str, Any] = {
        "org": "acme",
        "base_url": URL,
        "key": "k",
        "key_lost": False,
        "fallback": False,
        "concurrency": 4,
        "spaces": frozenset({SPACE}),
        "generation": 1,
        "held": False,
        "admitted_host": "",
        "admitted_private": False,
        "admitted_ranges": (),
    }
    return embedding_route.Route(**{**values, **kw})


@pytest.fixture
def target() -> Any:
    embedding_route.note_target("")
    yield embedding_route.note_target
    embedding_route.note_target("")


def test_health_names_failing_routes_and_the_orgs_a_queued_rebuild_waits_on(
    monkeypatch: pytest.MonkeyPatch, target: Any
) -> None:
    """Fails when Health misses a route that failed its check for the space it must serve,
    or names an org the rebuild does not wait on: one whose route serves the target or
    whose fallback sends its rows to the deployment."""
    from server.embedding import embedder as embedder_mod
    from tests.unit.switch_state import routes_read_now

    monkeypatch.setattr(embedder_mod, "served_space", lambda: SPACE)
    both = frozenset({SPACE, "space-t"})
    routes_read_now(
        {
            "failing": _routed(org="acme", spaces=frozenset(), error_stored=True),
            "ready": _routed(org="beta", spaces=both),
            "falls back": _routed(org="gamma", fallback=True),
            "held": _routed(org="delta", spaces=both, held=True),
            "content": _routed(org="eps", role="content", spaces=frozenset(), error_stored=True),
            "passed again": _routed(org="zeta", error_stored=True),
        }
    )
    assert handler.health_rows() == (("acme (served)", "eps (content)"), ())
    target("space-t")
    assert handler.health_rows()[1] == ("acme", "delta", "zeta")


@pytest.mark.parametrize("named", [False, True])
def test_the_route_problems_name_orgs_only_where_health_may(named: bool) -> None:
    from server.observability.problems import (
        NOT_DEPLOYMENT_FAULTS,
        HealthState,
        _embedding_route_problems,
    )

    # a platform admin reads the orgs and their count; anyone else neither, as a count of
    # routes or of orgs waiting is a count of orgs
    state = HealthState(
        env={},
        embedding_routes_failing=("acme (served)",),
        embedding_route_rebuild_waits_on=("acme", "delta"),
        embedding_route_names=named,
        counts_shown=named,
    )
    failing, waiting = _embedding_route_problems(state)
    assert (failing.code, waiting.code) == (
        "embedding_route_failing",
        "embedding_route_rebuild_waiting",
    )
    assert ("acme (served)" in failing.message) is named
    assert ("delta" in waiting.message) is named
    if named:
        assert failing.message.startswith("1 org embedding route(s) failed verification")
        assert "waits on 2 org(s) whose" in waiting.message
    else:
        assert failing.message.startswith("One or more org embedding routes failed verification")
        assert "waits on one or more orgs whose" in waiting.message
        assert not any(c.isdigit() for c in failing.message + waiting.message)
    assert {failing.code, waiting.code} <= NOT_DEPLOYMENT_FAULTS


def test_a_content_route_is_refused_where_content_embeds_with_the_deployments_embedder(
    table, verify, org_admin, settings_override, monkeypatch
) -> None:
    """Fails when an org sets a content route that nothing would call: without the Postgres
    authority, or with content on the deployment's embedder, the served route stands in."""
    from server.core import pg

    with pytest.raises(ValidationError, match="CONTENT_EMBEDDING_PROVIDER=compatible") as refused:
        _set(role="content")
    assert refused.value.extra["reason"] == "embedding_route_refused"
    monkeypatch.setattr(pg, "enabled", lambda: True)
    settings_override(content_embedding_provider="")
    with pytest.raises(ValidationError, match="CONTENT_EMBEDDING_PROVIDER=compatible"):
        _set(role="content")
    settings_override(
        content_embedding_provider="compatible",
        content_embedding_model="content-m",
        content_embedding_base_url="https://content.example/v1",
        content_embedding_max_input_tokens=0,
    )
    with pytest.raises(ValidationError, match="CONTENT_EMBEDDING_MAX_INPUT_TOKENS"):
        _set(role="content")
    assert table.rows == {}


def test_a_content_route_is_verified_for_the_content_model_and_the_previous_ones_queries(
    monkeypatch: pytest.MonkeyPatch, settings_override
) -> None:
    """Fails when a content route is checked for the deployment's model instead of the
    content endpoint's, or for the documents of a previous model whose endpoint embeds
    queries alone, or must serve that previous model to be saved; or when one is checked
    with no content endpoint configured, against the served model's prefix."""
    from server.core import pg
    from server.embedding import content

    with pytest.raises(ValueError, match="no content embedding endpoint"):
        asyncio.run(embedding_route_verify.spaces_to_verify("content"))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    settings_override(
        content_embedding_provider="compatible",
        content_embedding_model="content-m",
        content_embedding_base_url="https://content.example/v1",
        content_embedding_previous_model="content-old",
        content_embedding_previous_base_url="https://old.example/v1",
        content_embedding_max_input_tokens=512,
    )
    current, previous = asyncio.run(embedding_route_verify.spaces_to_verify("content"))
    assert current.space == content.content_space("content-m", "https://content.example/v1")
    assert (current.label, current.required, current.documents) == ("content-m", True, True)
    assert previous.space == content.content_space("content-old", "https://old.example/v1")
    assert (previous.label, previous.required, previous.documents) == ("content-old", False, False)
    assert current.embedder.route_role == previous.embedder.route_role == "content"
    assert current.space != previous.space
