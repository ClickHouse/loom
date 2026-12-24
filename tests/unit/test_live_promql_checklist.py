"""A PromQL registration's checklist, items 1 to 8 with `golden` last: the host and TLS,
the credential against buildinfo, a query, the tenant header, the matchers and the caps,
each item named by what it judged. The add derives the mode from `auth`, keeps the
stored options on a re-add that leaves them out, asks for the credential again on one
that moves where it goes, takes port 443 by default, and shows the options to a
namespace admin alone."""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import httpx
import pydantic
import pytest

from server.auth import authz
from server.core.caller_regex import compile_caller_regex
from server.core.errors import LoomServerError
from server.live.api.models_sources import (
    LiveSourceAddInput,
    LiveSourceListInput,
    Matcher,
    PromqlOptions,
)
from server.live.app import broker, checklist, engines, registrations
from server.live.app import sources as handlers
from server.live.app.engines import promql as engine
from server.live.domain import checks, promql
from server.live.domain.model import Leg, LegContext, Limits, Operation, SourceRow, Spec
from tests.fixtures.live.promql_api import FakePromql, series
from tests.unit.test_live_sources import PUBLIC, Store
from tests.unit.test_live_sources import store as store  # the fixture

OPTIONS = PromqlOptions(
    tenant_header="X-Scope-OrgID",
    tenant_value="acme-tenant",
    enforced_matchers=[Matcher(label="tenant", value="a")],
)


def _candidate(**changes: Any) -> checklist.Candidate:
    fields: dict[str, Any] = {
        "org": "acme",
        "engine": "promql",
        "credential_mode": "service",
        "engine_json": OPTIONS.model_dump_json(),
        "host": "metrics.example.com",
        "port": 443,
        "secure": True,
        "database": "",
        "login": "",
        "replica_hosts": (),
        "objects": (),
        "cluster_reads": False,
        "limits": Limits(),
    }
    return checklist.Candidate(**(fields | changes))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakePromql]:
    held = FakePromql(series(2, tenant="a"))

    async def vet(org: str, host: str) -> tuple[str, tuple[str, ...]]:
        return "", ("203.0.113.11",)

    monkeypatch.setattr(registrations, "vet", vet)
    monkeypatch.setattr(
        engine, "new_client", lambda _: httpx.AsyncClient(transport=held.transport())
    )
    yield held


def _by_code(results: list[checks.CheckResult]) -> dict[str, checks.CheckResult]:
    return {r.code: r for r in results}


async def test_each_item_has_its_number_sentence_and_subject(fake: FakePromql) -> None:
    results, version, objects = await engine.check(_candidate(), "tok", principal="p")
    assert (version, objects) == ("2.53.0", "[]")
    assert [(r.item, r.code, r.ok) for r in results] == [
        (1, "host", True),
        (2, "tls", True),
        (3, "promql_login", True),
        (4, "promql_query_api", True),
        (5, "promql_tenant_header", True),
        (6, "promql_matchers", True),
        (7, "promql_caps", True),
    ]
    found = _by_code(results)
    assert found["promql_login"].subject == "2.53.0"
    assert found["promql_tenant_header"].subject == "X-Scope-OrgID"
    assert found["promql_matchers"].subject == 'tenant="a"'
    assert found["promql_caps"].subject == (
        "range 7d, step at least 15s, 11000 points per series, 500 series"
    )
    assert checks.PROMQL_CHECK_ITEMS["golden"].number == 8
    items = checks.items_of(results)
    assert items[5]["sentence"] == "Every enforced matcher is valid"
    assert items[6]["sentence"] == "The range, step, point and series caps are in range"
    [buildinfo, query] = fake.requests
    assert buildinfo.path == "/api/v1/status/buildinfo"
    assert buildinfo.headers["authorization"] == "Bearer tok"
    assert buildinfo.headers["x-scope-orgid"] == "acme-tenant"
    assert query.form["query"] == "vector(1)"


async def test_a_refused_credential_fails_item_three(fake: FakePromql) -> None:
    fake.buildinfo_status = 401
    results, _, _ = await engine.check(_candidate(), "wrong", principal="p")
    login = _by_code(results)["promql_login"]
    assert (login.ok, login.detail) == (False, checks.PROMQL_REFUSED)
    assert "promql_query_api" not in _by_code(results)
    assert [r.code for r in results][-3:] == [
        "promql_tenant_header",
        "promql_matchers",
        "promql_caps",
    ]


@pytest.mark.parametrize("data", [[1], "2.53.0", 7])
async def test_a_buildinfo_without_an_object_fails_item_three(
    fake: FakePromql, data: object
) -> None:
    fake.buildinfo_data = data
    results, version, _ = await engine.check(_candidate(), "tok", principal="p")
    login = _by_code(results)["promql_login"]
    assert (login.ok, login.detail, version) == (False, checks.PROMQL_NO_BUILD, "")
    assert [r.path for r in fake.requests] == ["/api/v1/status/buildinfo"]


async def test_basic_auth_without_a_login_fails_before_any_request(fake: FakePromql) -> None:
    basic = PromqlOptions(auth="basic").model_dump_json()
    results, _, _ = await engine.check(_candidate(engine_json=basic), "pw", principal="p")
    assert _by_code(results)["promql_login"].ok is False
    assert fake.requests == []


async def test_plain_http_to_a_public_host_fails_tls(fake: FakePromql) -> None:
    results, _, _ = await engine.check(_candidate(secure=False), "tok", principal="p")
    assert _by_code(results)["tls"].ok is False
    assert fake.requests == []


@pytest.mark.parametrize(
    "limits",
    [
        Limits(min_step_s=60, max_range_s=30),
        Limits(min_step_s=0.5),
        # A cap of 1 refuses every range call that spans a step.
        Limits(max_points_per_series=1),
        Limits(max_points_per_series=1_000_001),
    ],
)
async def test_caps_out_of_range_fail_item_seven(fake: FakePromql, limits: Limits) -> None:
    results, _, _ = await engine.check(_candidate(limits=limits), "tok", principal="p")
    assert _by_code(results)["promql_caps"].ok is False


def test_the_points_cap_bounds_are_served() -> None:
    for cap in (2, 1_000_000):
        [*_, caps] = engine.static_items(PromqlOptions(), Limits(max_points_per_series=cap))
        assert (caps.code, caps.ok) == ("promql_caps", True)


def test_the_caps_item_names_a_cap_in_seconds_without_an_exponent() -> None:
    [*_, caps] = engine.static_items(PromqlOptions(), Limits(max_range_s=1_209_601))
    assert caps.subject.startswith("range 1209601s, step at least 15s, ")
    [*_, fine] = engine.static_items(PromqlOptions(), Limits(min_step_s=0.5))
    assert ", step at least 0.5s, " in fine.subject


@pytest.mark.parametrize("header", ["Authorization", "host", "Cookie", "traceparent", "Accept"])
def test_a_reserved_tenant_header_is_refused(header: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        PromqlOptions(tenant_header=header, tenant_value="x")


@pytest.mark.parametrize("value", ["acme\r\nX-Other: 1", "acme\n", " acme", "acme ", "äcme"])
def test_a_tenant_value_is_printable_ascii(value: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        PromqlOptions(tenant_header="X-Scope-OrgID", tenant_value=value)
    assert PromqlOptions(tenant_header="X-Scope-OrgID", tenant_value="acme a-1").tenant_value


def test_a_tenant_header_needs_a_value_and_a_matcher_a_valid_label() -> None:
    with pytest.raises(pydantic.ValidationError):
        PromqlOptions(tenant_header="X-Scope-OrgID")
    with pytest.raises(pydantic.ValidationError):
        Matcher(label="__name__", value="up")
    with pytest.raises(pydantic.ValidationError):
        Matcher(label="env", op="=~", value="(unclosed")


def test_a_matcher_whose_pattern_passes_the_memory_bound_is_refused_with_the_bound() -> None:
    """The refusal names the bound and the remedy. Only a regular expression is compiled:
    under `=` the same text is a plain value."""
    over = r"\pL{400}"
    refusal = (
        "the value of env: compiles past RE2's memory bound of 1 MiB; shorten the pattern "
        "or a counted repeat in it"
    )
    for op in ("=~", "!~"):
        with pytest.raises(pydantic.ValidationError, match=re.escape(refusal)):
            PromqlOptions.model_validate(
                {"enforced_matchers": [{"label": "env", "op": op, "value": over}]}
            )
    assert Matcher(label="env", value=over).value == over


@pytest.mark.parametrize(
    "pattern",
    [
        "api|web|worker-.*",
        ".{0,200}",
        "(?i)prod.*",
        "|".join(f"checkout-service-eu-{i:04d}" for i in range(41)),
    ],
)
def test_a_matcher_of_ordinary_shape_is_accepted(pattern: str) -> None:
    matchers = [{"label": "service", "op": op, "value": pattern} for op in ("=~", "!~")]
    stored = PromqlOptions.model_validate({"enforced_matchers": matchers})
    assert [m.value for m in stored.enforced_matchers] == [pattern, pattern]


# ---- the add, through the PromQL adapter


def _add(**fields: Any) -> LiveSourceAddInput:
    return LiveSourceAddInput(
        **{"org": "acme", "namespace": "team", "name": "metrics", "engine": "promql"} | fields
    )


def _first(**fields: Any) -> LiveSourceAddInput:
    options = {"enforced_matchers": [{"label": "tenant", "value": "a"}]}
    return _add(**{"host": "metrics.example.com", "promql": options, "credential": "tok"} | fields)


def _compiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every pattern a matcher compiles from here on, in order."""
    compiled: list[str] = []

    def counted(text: str, **flags: Any) -> Any:
        compiled.append(text)
        return compile_caller_regex(text, **flags)

    monkeypatch.setattr(promql, "compile_caller_regex", counted)
    return compiled


@pytest.mark.usefixtures("fake")
async def test_the_mode_follows_auth(store: Store) -> None:
    await handlers.handle_add(_first(promql={"auth": "none"}, credential=None))
    assert store.rows[-1]["credential_mode"] == "none"
    assert store.rows[-1]["credential_enc"] == ""
    await handlers.handle_add(_first(name="tokened"))
    assert store.rows[-1]["credential_mode"] == "service"
    assert store.rows[-1]["credential_enc"] != ""
    with pytest.raises(LoomServerError) as e:
        await handlers.handle_add(
            _first(name="other", promql={"auth": "none"}, credential_mode="service")
        )
    assert "does not match" in e.value.message


@pytest.mark.usefixtures("fake")
async def test_a_first_add_takes_port_443_and_refuses_table_fields(store: Store) -> None:
    await handlers.handle_add(_first())
    assert store.rows[-1]["port"] == 443
    for refused in ({"objects": ["db.t"]}, {"database": "db"}, {"cluster_reads": True}):
        with pytest.raises(LoomServerError) as e:
            await handlers.handle_add(_first(name="other", **refused))
        assert "is not an option of a promql source" in e.value.message


@pytest.mark.usefixtures("fake")
async def test_a_readd_of_limits_alone_keeps_the_options_byte_for_byte(store: Store) -> None:
    await handlers.handle_add(_first())
    stored = store.rows[-1]["engine_json"]
    await handlers.handle_add(_add(limits={"max_series": 50}))
    assert store.rows[-1]["engine_json"] == stored
    assert json.loads(store.rows[-1]["limits_json"])["max_series"] == 50


async def test_a_plain_source_sends_only_while_its_host_resolves_to_loopback(
    fake: FakePromql, store: Store, monkeypatch: pytest.MonkeyPatch, draw_scope: Any
) -> None:
    """A source added with `secure: false` on a name that resolves to loopback sends its
    requests there. Once the name resolves to another vetted address, a call, the golden
    check and a re-check each refuse, and none sends a request."""
    monkeypatch.setattr(engine, "_CLIENTS", engine._Clients())
    store.addresses["metrics.example.com"] = "127.0.0.1"
    await handlers.handle_add(_first(secure=False, port=9090))
    row = registrations.engine_row(SourceRow.of(store.rows[-1]))
    op = Operation(
        id="current",
        kind="query",
        title="Current",
        description="The current value.",
        body={"promql": "up", "query": "instant"},
        columns=promql.VECTOR,
    )
    leg = Leg(
        id="p0",
        registration=row.registration(),
        kind="op",
        runner=engine.run,
        operation=op,
        params={},
        named=True,
    )

    async def call() -> Any:
        now = time.monotonic()
        ctx = LegContext(
            org="acme",
            request_id="req-1",
            index=0,
            deadline=now + 30,
            request_deadline=now + 31,
            principal="p-alice",
            traceparent="",
            nonce="0a1b2c3d",
        )
        with broker.result_lease():
            return await engine.run(leg, ctx)

    assert (await call()).state == "searched"
    # The add's two requests, then the call's.
    sent = [str(r.url) for r in fake.sent]
    assert len(sent) == 3 and all(u.startswith("http://127.0.0.1:9090/") for u in sent)
    store.addresses["metrics.example.com"] = PUBLIC
    registrations._PINS.clear()  # as after the 5 s a pin is kept
    refused = await call()
    assert (refused.state, refused.reason) == ("unavailable", "registration_refused")
    assert refused.stats is not None and refused.stats.upstream_calls == 0
    spec = Spec(digest="d1", namespace="team", source_name="metrics", operations={op.id: op})
    golden = await engine.check_spec(row, spec, deadline=time.monotonic() + 5, principal="p")
    assert (golden.code, golden.ok, golden.item) == ("tls", False, 2)
    rechecked = await handlers.recheck("acme", "team", "metrics", notify=False)
    assert rechecked is not None and rechecked["check_state"] == "refused"
    assert [c["code"] for c in json.loads(rechecked["check_items"]) if not c["ok"]] == ["tls"]
    assert [str(r.url) for r in fake.sent] == sent


TENANTED = {
    "tenant_header": "X-Scope-OrgID",
    "tenant_value": "acme-tenant",
    "enforced_matchers": [{"label": "tenant", "value": "a"}],
}


def test_the_target_holds_the_path_the_auth_and_the_tenant_but_not_the_matchers() -> None:
    target = engines.ENGINES["promql"].target_of
    stored = PromqlOptions.model_validate(TENANTED)
    for change in ({"path_prefix": "/other"}, {"auth": "basic"}, {"tenant_value": "other"}):
        moved = stored.model_copy(update=change)
        assert target(moved.model_dump_json()) != target(stored.model_dump_json())
    narrowed = stored.model_copy(update={"enforced_matchers": []})
    assert target(narrowed.model_dump_json()) == target(stored.model_dump_json())


@pytest.mark.usefixtures("fake")
@pytest.mark.parametrize(
    "change",
    [{"tenant_value": "other-tenant"}, {"tenant_header": "X-Tenant"}, {"path_prefix": "/other"}],
)
async def test_a_readd_that_moves_the_credential_sends_it_again(
    store: Store, change: dict[str, str]
) -> None:
    """The path, the auth and the tenant decide where the credential goes, as the host and
    the login do: a re-add that changes one without it is refused before any request,
    and one with it drops the golden item and leaves the approved spec waiting. A change
    of matchers alone keeps both."""
    await handlers.handle_add(_first(promql=TENANTED))
    approved = [
        *checks.results_of(store.rows[-1]["check_items"], engine="promql"),
        checks.result("golden", True, engine="promql"),
    ]
    store.rows[-1] |= {
        "active_spec": "d1",
        "check_state": "ready",
        "check_items": json.dumps(checks.items_of(approved)),
    }
    narrowed = {**TENANTED, "enforced_matchers": []}
    moved = narrowed | change
    with pytest.raises(LoomServerError) as e:
        await handlers.handle_add(_add(promql=moved))
    assert e.value.extra["reason"] == handlers.CREDENTIAL_REQUIRED
    await handlers.handle_add(_add(promql=narrowed))
    kept = store.rows[-1]
    assert "golden" in kept["check_items"] and kept["pending_spec"] == ""
    await handlers.handle_add(_add(promql=moved, credential="tok2"))
    new = store.rows[-1]
    assert json.loads(new["engine_json"]) == PromqlOptions.model_validate(moved).model_dump()
    assert "golden" not in new["check_items"] and new["pending_spec"] == "d1"


@pytest.mark.usefixtures("fake")
async def test_the_options_reach_an_admin_row_alone(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    await handlers.handle_add(_first())
    listed = LiveSourceListInput(org="acme", namespace="team")
    [admin] = (await handlers.handle_list(listed)).sources
    assert admin.promql is not None
    assert admin.promql.model_dump_json() == store.rows[-1]["engine_json"]
    codes = {c.code: c.subject for c in admin.checks or []}
    assert codes["promql_matchers"] == 'tenant="a"'
    assert codes["promql_caps"].startswith("range 7d")

    async def viewer(org: str, ns: str, role: Any = None) -> bool | None:
        return False

    monkeypatch.setattr(authz, "row_reach", viewer)
    [row] = (await handlers.handle_list(listed)).sources
    assert row.promql is None


@pytest.mark.usefixtures("fake")
async def test_a_stored_rows_options_are_validated_once_for_every_read_of_them(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validating a row's options compiles each `=~` matcher. Once the add stored them, an
    admin's list and a re-add that leaves the options out read the validated ones."""
    pattern = f"a|tenant-{uuid.uuid4().hex}"
    options = {"enforced_matchers": [{"label": "tenant", "op": "=~", "value": pattern}]}
    await handlers.handle_add(_first(promql=options))
    compiled = _compiles(monkeypatch)
    listed = LiveSourceListInput(org="acme", namespace="team")
    for _ in range(2):
        [admin] = (await handlers.handle_list(listed)).sources
        assert admin.promql is not None
        assert admin.promql.model_dump_json() == store.rows[-1]["engine_json"]
    kept = await handlers.handle_add(_add())
    assert kept.promql is not None and kept.promql.enforced_matchers[0].value == pattern
    assert compiled == []


@pytest.mark.usefixtures("fake")
@pytest.mark.parametrize("readd", [False, True])
async def test_an_add_compiles_a_sent_matcher_for_its_body_and_for_the_text_it_stores(
    store: Store, monkeypatch: pytest.MonkeyPatch, readd: bool
) -> None:
    """The merge takes the options the body's validation made, as they are. So when the
    checklist starts, a first add and a re-add that send a `=~` matcher have compiled it
    twice: for the body, and for the options text the add would store."""
    if readd:
        await handlers.handle_add(_first())
    compiled = _compiles(monkeypatch)
    at_the_checklist: list[list[str]] = []
    adapter = engines.ENGINES["promql"]

    async def checklist_run(*args: Any, **kwargs: Any) -> Any:
        at_the_checklist.append(list(compiled))
        return await adapter.checklist(*args, **kwargs)

    monkeypatch.setitem(engines.ENGINES, "promql", replace(adapter, checklist=checklist_run))
    pattern = f"a|tenant-{uuid.uuid4().hex}"
    options = {"enforced_matchers": [{"label": "tenant", "op": "=~", "value": pattern}]}
    body = _add(promql=options) if readd else _first(promql=options)
    assert compiled == [pattern]
    added = await handlers.handle_add(body)
    assert at_the_checklist == [[pattern, pattern]]
    assert added.promql is not None and added.promql.enforced_matchers[0].value == pattern
