"""Which embedding calls an org's route carries (`server.llm.embedding_route`): stored text
of the org's standard namespaces goes to a route verified for the embedder's space, a
search's query that names no reads goes to the deployment, a mixed or unnamed call with the
fallback off is held, and an unread copy holds stored text alone."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from server.auth import directory as directory_mod
from server.auth import grant_claims, namespace_labels
from server.core import embedding_routes
from server.core.errors import EmbeddingRouteHeld
from server.llm import customer, embedding_route, endpoint_posture
from server.llm.embedding_route import ROLE, Route
from server.observability import genai
from tests.unit.switch_state import routes_read_now, routes_unread

SPACE = "space-a"
REPO = "repo-ns"
RESTRICTED = "secret-ns"
LABELLED = "labelled-ns"


class _Directory:
    def __init__(self) -> None:
        self.repository_reads = 0
        self.asked: list[list[str]] = []
        self.fail = False
        # namespace -> the host its admin opted it in for
        self.opted_in: dict[str, str] = {}

    async def restricted_set(self, org: str) -> frozenset[str]:
        if self.fail:
            raise RuntimeError("directory down")
        return frozenset({RESTRICTED})

    async def repositories_of(self, orgs: list[str]) -> dict[str, frozenset[str]]:
        self.repository_reads += 1
        self.asked.append(list(orgs))
        return {org: frozenset({REPO}) for org in orgs}


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Directory]:
    fake = _Directory()

    async def labelled(org: str) -> frozenset[str]:
        return frozenset({LABELLED})

    async def opted_in_of(orgs: list[str]) -> dict[str, dict[str, str]]:
        return {org: dict(fake.opted_in) for org in orgs}

    monkeypatch.setattr(namespace_labels, "labelled_names", labelled)
    monkeypatch.setattr(directory_mod, "_directory", fake)
    monkeypatch.setattr(embedding_routes, "opted_in_of", opted_in_of)
    monkeypatch.setattr(embedding_route, "_registry", embedding_route._Registry())
    embedding_route._breakers.clear()
    yield fake
    embedding_route._breakers.clear()


def _route(**kw: Any) -> Route:
    values: dict[str, Any] = {
        "org": "acme",
        "base_url": "https://embed.acme.example/v1",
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
    return Route(**{**values, **kw})


def _request(org: str = "acme") -> None:
    genai.set_identity(org=org, namespace="docs", operation="memory.set")


@pytest.fixture(autouse=True)
def _no_identity() -> Iterator[None]:
    genai._identity.set(None)
    yield
    genai._identity.set(None)


def _choose(*, query: bool, space: str = SPACE) -> Route | None:
    choice = asyncio.run(embedding_route.choose(space, query=query))
    return choice.route if choice is not None else None


def test_stored_text_of_a_standard_namespace_goes_to_the_verified_route(directory) -> None:
    route = _route()
    routes_read_now({"acme": route})
    _request()
    with embedding_route.storing("acme", "docs"):
        assert _choose(query=False) == route
        assert _choose(query=True) == route  # an embed() whose vector is stored


def test_a_search_query_goes_to_the_deployment_and_is_never_held(directory) -> None:
    routes_read_now({"acme": _route(held=True)})
    _request()
    assert _choose(query=True) is None
    routes_unread()
    assert _choose(query=True) is None  # an unread copy holds no query either


def test_an_unread_copy_holds_stored_text(directory) -> None:
    routes_unread()
    _request("other")
    with embedding_route.storing("other", "docs"), pytest.raises(customer.SwitchUnread):
        _choose(query=False)


def test_an_org_without_a_route_and_a_call_naming_no_org_go_to_the_deployment(directory):
    routes_read_now({"acme": _route()})
    _request("beta")
    with embedding_route.storing("beta", "docs"):
        assert _choose(query=False) is None
    genai._identity.set(None)
    assert _choose(query=False) is None


@pytest.mark.parametrize(
    "stored_in",
    [RESTRICTED, LABELLED, REPO, "docs~derived", "acl-0123456789abcdef01234567", "_org"],
)
def test_a_namespace_outside_the_scope_goes_to_the_deployment_whatever_the_fallback(
    directory, stored_in: str
) -> None:
    routes_read_now({"acme": _route(fallback=False)})
    _request()
    with embedding_route.storing("acme", stored_in):
        assert _choose(query=False) is None


def test_a_row_stored_in_a_shadow_is_the_shadows_text_whatever_its_label_names(directory):
    routes_read_now({"acme": _route()})
    _request()
    with embedding_route.storing("acme", "docs~derived", ["docs#1:public"]):
        assert _choose(query=False) is None


def test_a_mixed_call_is_held_with_the_fallback_off_and_sent_to_the_deployment_with_it_on(
    directory,
) -> None:
    routes_read_now({"acme": _route(fallback=False)})
    _request()
    with embedding_route.storing("acme", "docs", [f"{RESTRICTED}#1:public"]):
        with pytest.raises(EmbeddingRouteHeld) as held:
            _choose(query=False)
        assert "outside its scope" in held.value.message
        routes_read_now({"acme": _route(fallback=True)})
        assert _choose(query=False) is None


def test_a_requests_undeclared_document_call_is_unnamed(directory) -> None:
    routes_read_now({"acme": _route(fallback=False)})
    _request()
    with pytest.raises(EmbeddingRouteHeld) as held:
        _choose(query=False)
    assert "names no namespace" in held.value.message


def test_carried_text_names_the_scope_of_a_call_that_declares_no_stored_text(directory):
    routes_read_now({"acme": _route(fallback=False)})
    _request()
    with endpoint_posture.carrying([("acme", REPO)]):
        assert _choose(query=False) is None
    with endpoint_posture.carrying([("acme", "docs")]):
        assert _choose(query=False) is not None


def test_a_job_call_is_judged_by_its_attribution_namespace(directory) -> None:
    routes_read_now({"acme": _route()})
    with customer.for_org("acme", namespace="docs"):
        assert _choose(query=False) is not None
    with customer.for_org("acme", namespace=RESTRICTED):
        assert _choose(query=False) is None
    with customer.for_org("acme"), pytest.raises(EmbeddingRouteHeld):
        _choose(query=False)  # a job naming no namespace is unnamed


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"held": True}, "held by a platform admin"),
        ({"key_lost": True}, "sealing root"),
        ({"spaces": frozenset({"other"})}, "not verified"),
    ],
)
def test_a_route_that_does_not_serve_holds_stored_text_with_the_fallback_off(
    directory, change: dict[str, Any], why: str
) -> None:
    routes_read_now({"acme": _route(**change)})
    _request()
    with embedding_route.storing("acme", "docs"):
        with pytest.raises(EmbeddingRouteHeld) as held:
            _choose(query=False)
        assert why in held.value.message
        assert held.value.extra["retry_after_s"] == int(embedding_route.HOLD_S)
        routes_read_now({"acme": _route(fallback=True, **change)})
        assert _choose(query=False) is None


def test_an_embedder_no_route_serves_holds_stored_text_with_the_fallback_off(directory):
    routes_read_now({"acme": _route()})
    _request()
    with embedding_route.storing("acme", "docs"), pytest.raises(EmbeddingRouteHeld):
        _choose(query=False, space="")


def test_the_deployments_own_and_a_verifications_calls_are_never_judged(directory) -> None:
    route = _route()
    routes_read_now({"acme": route})
    _request()
    with embedding_route.storing("acme", "docs"), embedding_route.deployment_own():
        assert _choose(query=False) is None
    other = _route(base_url="https://new.acme.example/v1", spaces=frozenset())
    with embedding_route.verifying(other):
        assert _choose(query=False) == other
        assert embedding_route.is_verifying()


def test_an_unreadable_classification_is_unnamed(directory) -> None:
    routes_read_now({"acme": _route(fallback=False)})
    _request()
    directory.fail = True
    assert asyncio.run(embedding_route.in_scope("acme", "docs")) is None
    with embedding_route.storing("acme", "docs"), pytest.raises(EmbeddingRouteHeld):
        _choose(query=False)


def test_the_repositories_are_read_once_a_refresh_for_every_call(directory) -> None:
    async def many(org: str) -> None:
        for _ in range(200):
            assert await embedding_route.in_scope(org, "docs") is True
            assert await embedding_route.in_scope(org, REPO) is False

    asyncio.run(many("acme"))
    assert directory.asked == [["acme"]]
    embedding_route.drop_scope("acme")  # a repository registered in this process
    asyncio.run(many("acme"))
    asyncio.run(many("beta"))  # an org new to the copy: one read covers every org asked
    asyncio.run(many("acme"))
    assert directory.asked == [["acme"], ["acme"], ["acme", "beta"]]


def test_a_read_drops_the_orgs_not_asked_for_within_the_refresh(
    directory, settings_override
) -> None:
    settings_override(embedding_route_scope_refresh_s=60)
    asyncio.run(embedding_route.in_scope("acme", "docs"))
    embedding_route._registry.asked["acme"] -= 120  # asked two refreshes ago
    asyncio.run(embedding_route.in_scope("beta", "docs"))
    assert directory.asked == [["acme"], ["beta"]]


def test_a_failed_read_keeps_the_copy_until_it_is_too_old(directory, settings_override) -> None:
    settings_override(jwt_revocation_max_stale_seconds=300)
    assert asyncio.run(embedding_route.in_scope("acme", REPO)) is False
    held = embedding_route._registry
    held.next_read = 0.0  # the refresh is due

    async def down(orgs: list[str]) -> dict[str, frozenset[str]]:
        raise RuntimeError("registry down")

    directory.repositories_of = down  # type: ignore[method-assign]
    assert asyncio.run(embedding_route.in_scope("acme", REPO)) is False
    assert held.read_at is not None
    held.read_at -= 301
    assert asyncio.run(embedding_route.in_scope("acme", REPO)) is None


def test_a_read_begun_before_a_registration_keeps_the_new_repository_off_the_route(
    directory,
) -> None:
    """Fails when a registry read already running when a repository is registered in this
    process replaces the copy, so the new repository's text goes to the route until the
    next refresh."""
    new = "new-repo"
    registered = False
    began, release = asyncio.Event(), asyncio.Event()

    async def repositories_of(orgs: list[str]) -> dict[str, frozenset[str]]:
        names = frozenset({REPO, new} if registered else {REPO})
        began.set()
        await release.wait()
        return dict.fromkeys(orgs, names)

    directory.repositories_of = repositories_of  # type: ignore[method-assign]

    async def run() -> None:
        nonlocal registered
        call = asyncio.ensure_future(embedding_route.in_scope("acme", new))
        await began.wait()
        registered = True
        embedding_route.drop_scope("acme")
        release.set()
        assert await call is False
        assert await embedding_route.in_scope("acme", new) is False

    asyncio.run(run())


def test_an_org_missing_from_the_copy_is_read_once_a_refresh_while_the_registry_is_down(
    directory, settings_override
) -> None:
    """Fails when each call for an org the copy lacks waits on registry reads of its own
    while the registry cannot be read."""
    settings_override(embedding_route_scope_refresh_s=60)
    reads = 0

    async def down(orgs: list[str]) -> dict[str, frozenset[str]]:
        nonlocal reads
        reads += 1
        raise RuntimeError("registry down")

    directory.repositories_of = down  # type: ignore[method-assign]
    for _ in range(3):
        assert asyncio.run(embedding_route.in_scope("acme", "docs")) is None
    assert reads == 1
    embedding_route._registry.next_read -= 61  # a refresh later
    assert asyncio.run(embedding_route.in_scope("acme", "docs")) is None
    assert reads == 2
    embedding_route.drop_scope("acme")  # an opt-in written here: read at the next call
    assert asyncio.run(embedding_route.in_scope("acme", "docs")) is None
    assert reads == 3


def test_the_breaker_opens_after_failures_in_a_row_and_lets_one_call_through_after(
    directory, settings_override
) -> None:
    settings_override(embedding_route_breaker_failures=2, embedding_route_breaker_open_s=30)
    route = _route()
    routes_read_now({"acme": route})
    _request()
    embedding_route._breaker(route).logged_at = float("inf")  # no last-error write
    embedding_route.failed(route, "answered HTTP 500")
    assert embedding_route.open_for(route) == 0
    embedding_route.failed(route, "answered HTTP 500")
    assert 29 < embedding_route.open_for(route) <= 30
    with embedding_route.storing("acme", "docs"):
        with pytest.raises(EmbeddingRouteHeld) as held:
            _choose(query=False)
        assert held.value.extra["retry_after_s"] == 30
        embedding_route._breaker(route).open_until = 1.0  # its time passed
        assert _choose(query=False) == route  # one call tries the route
        with pytest.raises(EmbeddingRouteHeld):
            _choose(query=False)  # the next waits on that one
        embedding_route.answered(route)
        assert _choose(query=False) == route


def test_an_answer_clears_the_last_error_this_process_kept(directory, monkeypatch) -> None:
    kept: list[str] = []

    async def keep(route: Route, why: str) -> None:
        kept.append(why)

    monkeypatch.setattr(embedding_route, "_keep_error", keep)
    route = _route()

    async def calls() -> None:
        embedding_route.answered(route)  # no error kept: nothing to clear
        embedding_route.failed(route, "answered HTTP 500")
        embedding_route.answered(route)
        embedding_route.answered(route)
        await asyncio.sleep(0.01)

    asyncio.run(calls())
    assert kept == ["answered HTTP 500", ""]


def test_an_answer_clears_an_error_another_process_stored_at_most_once_a_minute(
    directory, monkeypatch
) -> None:
    kept: list[str] = []

    async def keep(route: Route, why: str) -> None:
        kept.append(why)

    monkeypatch.setattr(embedding_route, "_keep_error", keep)
    # The copy shows an error this process did not store: another process's, or its own
    # from before a restart.
    route = _route(error_stored=True)

    async def calls() -> None:
        for _ in range(5):
            embedding_route.answered(route)
        await asyncio.sleep(0.01)

    asyncio.run(calls())
    assert kept == [""]
    embedding_route._breaker(route).cleared_at -= 60  # a minute passed, the copy unchanged
    asyncio.run(calls())
    assert kept == ["", ""]


def test_a_last_error_is_kept_under_the_callers_tenant_and_quota_keys(
    directory, monkeypatch
) -> None:
    """The error, and its clearing, are stored in tasks with none of the call's context but
    its keys: they count in the pools' tenant reserve under the caller's org and against
    its quota. Fails when they count under `-`: the notes of every org's route would then
    share the slots the tenant reserve leaves one key."""
    from server.core import tenant_pool
    from server.core.ch import quota_key_var, set_quota_key

    kept: list[tuple[str, str, str]] = []

    async def keep(route: Route, why: str) -> None:
        kept.append((why, tenant_pool.current_key(), quota_key_var.get()))

    monkeypatch.setattr(embedding_route, "_keep_error", keep)
    route = _route()

    async def calls() -> None:
        tenant_pool.set_key("acme")
        set_quota_key("acme:alice")
        embedding_route.failed(route, "answered HTTP 500")
        embedding_route.answered(route)
        await asyncio.sleep(0.01)

    asyncio.run(calls())
    assert kept == [("answered HTTP 500", "acme", "acme:alice"), ("", "acme", "acme:alice")]


def test_the_copy_says_whether_a_last_error_is_stored() -> None:
    row = {
        **embedding_routes.empty("acme", ROLE),
        "base_url": "https://embed.acme.example/v1",
        "concurrency": 4,
        "generation": 1,
    }
    assert embedding_route.route_of_row(row).error_stored is False
    failing = {**row, "last_error": "answered HTTP 500"}
    assert embedding_route.route_of_row(failing).error_stored is True


def test_a_last_error_is_written_only_when_it_changes_the_row(monkeypatch) -> None:
    row = {
        **embedding_routes.empty("acme", ROLE),
        "base_url": "https://embed.acme.example/v1",
        "generation": 1,
        "last_error": "answered HTTP 500",
    }
    written: list[str] = []

    async def get(org: str, role: str) -> dict[str, Any]:
        return dict(row)

    async def write(new: dict[str, Any]) -> None:
        written.append(new["last_error"])
        row.update(new)

    @contextlib.asynccontextmanager
    async def change(org: str) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(embedding_routes, "get", get)
    monkeypatch.setattr(embedding_routes, "write", write)
    monkeypatch.setattr(grant_claims, "embedding_route_change", change)
    route = _route()
    asyncio.run(embedding_route._keep_error(route, "answered HTTP 500"))  # already stored
    asyncio.run(embedding_route._keep_error(route, ""))
    asyncio.run(embedding_route._keep_error(route, ""))  # another process cleared it first
    assert written == [""]


def test_a_new_generation_starts_with_a_closed_breaker(directory) -> None:
    route = _route()
    embedding_route._breaker(route).open_until = float("inf")
    assert embedding_route.open_for(route) > 0
    assert embedding_route.open_for(_route(generation=2)) == 0


def test_writes_embed_before_answering_for_an_org_whose_fallback_is_off() -> None:
    routes_read_now({"acme": _route(fallback=False), "beta": _route(org="beta", fallback=True)})
    assert asyncio.run(embedding_route.holds_writes("acme")) is True
    assert asyncio.run(embedding_route.holds_writes("beta")) is False
    assert asyncio.run(embedding_route.holds_writes("gamma")) is False
    routes_unread()
    assert asyncio.run(embedding_route.holds_writes("gamma")) is True


def test_the_routed_orgs_are_none_while_the_routes_are_unread() -> None:
    routes_read_now({"acme": _route()})
    assert asyncio.run(embedding_route.routed_orgs()) == frozenset({"acme"})
    routes_unread()
    assert asyncio.run(embedding_route.routed_orgs()) is None


def test_the_cache_model_is_the_routes_own_and_moves_with_its_generation() -> None:
    route = _route()
    model = route.cache_model(SPACE)
    assert model.startswith("route:")
    assert model != _route(generation=2).cache_model(SPACE)
    assert model != _route(org="beta").cache_model(SPACE)
    assert model != route.cache_model("space-b")
    assert model == _route(base_url="HTTPS://EMBED.acme.example/v1/").cache_model(SPACE)


def test_noting_lists_the_routes_that_answered() -> None:
    route = _route()
    with embedding_route.noting() as answered:
        embedding_route.answered(route)
    assert answered == [route]
    embedding_route.answered(route)  # outside a block: nothing kept
    assert answered == [route]


def _query(reads: embedding_route.Reads) -> Route | None:
    with embedding_route.reading(reads):
        return _choose(query=True)


def test_a_search_query_is_routed_only_when_every_namespace_it_reads_is_the_routes(
    directory,
) -> None:
    """Fails when a query whose vector reads a namespace outside the route's scope, or that
    names no namespaces, goes to the route, or when any search's query is held."""
    route = _route()
    routes_read_now({"acme": route})
    reads = embedding_route.Reads.of
    assert _query(reads("acme", ["docs", "notes"])) == route
    for outside in [RESTRICTED, LABELLED, REPO, "col-meetings", "docs~derived", "_org"]:
        assert _query(reads("acme", ["docs", outside])) is None
    assert _query(embedding_route.Reads.unnamed("acme")) is None
    assert _query(reads("beta", ["docs"])) is None  # an org without a route
    for change in [{"held": True}, {"spaces": frozenset({"other"})}, {"key_lost": True}]:
        routes_read_now({"acme": _route(fallback=False, **change)})
        assert _query(reads("acme", ["docs"])) is None
    routes_unread()
    assert _query(reads("acme", ["docs"])) is None


def test_stored_text_inside_a_search_is_judged_as_stored_text(directory) -> None:
    """Fails when an embed that declares stored text inside a search is judged by the
    search's reads, so a write it makes on the way escapes its hold."""
    routes_read_now({"acme": _route(held=True)})
    reads = embedding_route.Reads.of("acme", [RESTRICTED])
    with embedding_route.reading(reads), embedding_route.storing("acme", "docs"):
        with pytest.raises(EmbeddingRouteHeld):
            _choose(query=True)


@pytest.mark.parametrize("namespace", [RESTRICTED, LABELLED, REPO, "col-meetings"])
def test_a_namespace_its_admin_opted_in_is_the_routes_at_that_host_alone(
    directory, namespace: str
) -> None:
    """Fails when an opted-in namespace's text goes to a route at another host than the one
    its admin consented to, or stays off the route at that host."""
    route = _route()
    routes_read_now({"acme": route})
    _request()
    reads = embedding_route.Reads.of("acme", [namespace, "docs"])
    assert _query(reads) is None
    with embedding_route.storing("acme", namespace):
        assert _choose(query=False) is None
        directory.opted_in = {namespace: "embed.acme.example"}
        embedding_route.drop_scope("acme")
        assert _choose(query=False) == route
    assert _query(reads) == route
    assert asyncio.run(embedding_route.lane_of("acme", namespace)) == route
    moved = _route(base_url="https://compute.acme.example/v1", generation=2)
    routes_read_now({"acme": moved})
    with embedding_route.storing("acme", namespace):
        assert _choose(query=False) is None
    assert asyncio.run(embedding_route.lane_of("acme", namespace)) is None


def test_a_reserved_name_never_opts_in(directory) -> None:
    directory.opted_in = {"_org": "embed.acme.example", "docs~derived": "embed.acme.example"}
    routes_read_now({"acme": _route()})
    for name in directory.opted_in:
        assert asyncio.run(embedding_route.in_scope("acme", name, "embed.acme.example")) is False


def test_a_jobs_lane_is_the_route_for_its_scope_and_the_deployments_otherwise(
    directory,
) -> None:
    """Fails when a job's group outside the route's scope, or any group while the routes
    are unread, is given the route's lane."""
    route = _route()
    routes_read_now({"acme": route})
    assert asyncio.run(embedding_route.lane_of("acme", "docs")) == route
    assert asyncio.run(embedding_route.lane_of("acme", RESTRICTED)) is None
    assert asyncio.run(embedding_route.lane_of("beta", "docs")) is None
    assert asyncio.run(embedding_route.lane_of("acme", "docs", "content")) is None
    routes_unread()
    assert asyncio.run(embedding_route.lane_of("acme", "docs")) is None


def test_a_probe_left_unanswered_opens_the_breaker_at_once(directory, settings_override):
    settings_override(embedding_route_breaker_failures=5, embedding_route_breaker_open_s=30)
    route = _route()
    routes_read_now({"acme": route})
    _request()
    embedding_route._breaker(route).logged_at = float("inf")  # no last-error write
    embedding_route.went_down(route, "left a probe unanswered")
    assert 29 < embedding_route.open_for(route) <= 30
    with embedding_route.storing("acme", "docs"), pytest.raises(EmbeddingRouteHeld):
        _choose(query=False)
