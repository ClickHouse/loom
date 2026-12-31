"""A namespace's consent to its org's embedding route (`embedding_route_opt_in`): the
migrations that add `embedding_route_host`, the host a request names as a route reads it,
its write by `namespace.register` and `collection.settings_set` only once every live
process runs the migration and only by the namespace's own admin, and the refusals for a
reserved name and for a namespace the route carries without one."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OverloadedError,
    ValidationError,
)
from server.core.governance_fields import EMBEDDING_ROUTE_HOST_MIGRATION
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import collection_settings, embedding_route_opt_in
from server.identity.app import namespace as h
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.llm import embedding_route
from server.operations.base import Role
from tests.unit.principals import acting_as, principal
from tests.unit.test_namespace_register_preserve import _existing
from tests.unit.test_namespace_user_corrections import _Fleet, _register
from tests.unit.test_namespace_user_corrections import fleet as fleet  # the fixture
from tests.unit.test_upload_mining_switch import _Past
from tests.unit.test_upload_mining_switch import settings_set as settings_set  # the fixture

HOST = "embed.acme.example"
FIELD = embedding_route_opt_in.FIELD


class _Checks:
    """`in_scope` and the namespace's gate as `admit` asks them, each answer settable."""

    def __init__(self) -> None:
        self.scoped: bool | None = False
        self.verdict: bool | None = True
        self.scope_asked: list[tuple[str, str]] = []
        self.gate_asked: list[tuple[str, str, Role]] = []
        self.dropped: list[str] = []


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> _Checks:
    seen = _Checks()

    async def in_scope(org: str, namespace: str, host: str = "") -> bool | None:
        seen.scope_asked.append((org, namespace))
        return seen.scoped

    async def verdict(gate: authz.CachedGate, namespace: str, role: Role) -> bool | None:
        seen.gate_asked.append((gate.org, namespace, role))
        return seen.verdict

    monkeypatch.setattr(embedding_route, "in_scope", in_scope)
    monkeypatch.setattr(embedding_route, "drop_scope", seen.dropped.append)
    monkeypatch.setattr(authz.CachedGate, "verdict_without_reach", verdict)
    return seen


def _patch(host: str | None) -> dict[str, Any]:
    sent = NamespaceRegisterInput(
        org="o", namespace="n", owner_email="o@x", embedding_route_host=host
    )
    return embedding_route_opt_in.patch_of(sent)


def test_the_gate_names_the_migrations_that_add_the_column() -> None:
    """A renumbered migration fails here, not silently in the rollout gate."""
    (path,) = MIGRATIONS_DIR.glob(f"{EMBEDDING_ROUTE_HOST_MIGRATION:03d}_*.sql")
    assert path.name.endswith("_namespace_embedding_route_host.sql")
    assert "ADD COLUMN IF NOT EXISTS `embedding_route_host` String DEFAULT ''" in path.read_text()
    (head,) = PG_MIGRATIONS_DIR.glob("*_namespace_embedding_route_host.sql")
    assert "ADD COLUMN IF NOT EXISTS embedding_route_host text NOT NULL DEFAULT ''" in (
        " ".join(head.read_text().split())
    )


@pytest.mark.parametrize(
    ("sent", "patch"),
    [
        (None, {}),
        ("", {FIELD: ""}),
        ("  ", {FIELD: ""}),
        (HOST, {FIELD: HOST}),
        (" Embed.ACME.example. ", {FIELD: HOST}),
        ("10.0.0.7", {FIELD: "10.0.0.7"}),
        ("bücher.example", {FIELD: "xn--bcher-kva.example"}),
    ],
)
def test_a_host_is_stored_as_a_routes_host_reads(sent: str | None, patch: dict[str, Any]) -> None:
    """Fails when a host the admin named is stored in another spelling than `Route.host`,
    so the consent never matches the route it names."""
    assert _patch(sent) == patch


@pytest.mark.parametrize(
    "sent",
    [
        "embed.acme.example:8443",
        "key@embed.acme.example",
        "embed.acme.example/v1",
        "https://embed.acme.example",
        "embed acme",
        "embed.acme.example?x",
        "embed.acme.example#x",
    ],
)
def test_anything_but_a_bare_host_is_refused(sent: str) -> None:
    with pytest.raises(ValidationError, match="send the host alone"):
        _patch(sent)


def test_a_route_and_its_consent_read_the_same_host() -> None:
    route_host = embedding_route.Route(
        org="o",
        base_url="https://Embed.ACME.example:8443/v1",
        key="k",
        key_lost=False,
        fallback=False,
        concurrency=1,
        spaces=frozenset(),
        generation=1,
        held=False,
        admitted_host="",
        admitted_private=False,
        admitted_ranges=(),
    ).host
    assert _patch("embed.acme.example") == {FIELD: route_host}


async def test_a_write_that_sets_no_consent_reads_nothing(fleet: _Fleet, checks: _Checks):
    await embedding_route_opt_in.admit("o", "n", {}, object())
    assert fleet.asked == [] and checks.scope_asked == [] and checks.gate_asked == []


async def test_a_consent_waits_for_every_live_process_to_run_the_migration(
    fleet: _Fleet, checks: _Checks
) -> None:
    """Fails when the host is written before an older build, whose registration rewrite
    drops the column, has left the fleet; a withdrawal waits too."""
    for patch in ({FIELD: HOST}, {FIELD: ""}):
        with pytest.raises(OverloadedError) as refused:
            await embedding_route_opt_in.admit("o", "n", patch, object())
        assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert fleet.asked == [EMBEDDING_ROUTE_HOST_MIGRATION] * 2
    assert checks.scope_asked == []


async def test_a_withdrawal_takes_the_ops_own_check(fleet: _Fleet, checks: _Checks) -> None:
    fleet.ready = True
    await embedding_route_opt_in.admit("o", "_org", {FIELD: ""}, object())
    assert checks.scope_asked == [] and checks.gate_asked == []


async def test_a_namespace_admin_consents(fleet: _Fleet, checks: _Checks) -> None:
    fleet.ready = True
    with acting_as(principal("admin", org="o", namespaces=["n"])):
        await embedding_route_opt_in.admit("o", "n", {FIELD: HOST}, object())
    assert checks.scope_asked == [("o", "n")]
    assert checks.gate_asked == [("o", "n", Role.ADMIN)]


@pytest.mark.parametrize(
    ("namespace", "scoped", "verdict", "refusal", "match"),
    [
        ("_org", False, True, ValidationError, "reserved name"),
        ("docs~derived", False, True, ValidationError, "reserved name"),
        ("n", True, True, ValidationError, "without consent"),
        ("n", None, True, BackendUnavailableError, "could not be read"),
        ("n", False, False, AuthInsufficientError, "org-wide reach does not"),
        ("n", False, None, BackendUnavailableError, "could not be read"),
    ],
)
async def test_a_consent_is_refused_where_it_means_nothing_or_to_anyone_else(
    fleet: _Fleet,
    checks: _Checks,
    namespace: str,
    scoped: bool | None,
    verdict: bool | None,
    refusal: type[Exception],
    match: str,
) -> None:
    """Fails when a reserved name or a namespace the route carries anyway stores a host,
    when a classification or a role that could not be read admits one, or when an org
    admin's reach consents for a namespace whose own admin did not."""
    fleet.ready = True
    checks.scoped, checks.verdict = scoped, verdict
    with acting_as(principal("org_admin", org="o", namespaces=["*"])):
        with pytest.raises(refusal, match=match):
            await embedding_route_opt_in.admit("o", namespace, {FIELD: HOST}, object())


async def test_a_namespace_the_write_restricts_or_labels_takes_a_consent(
    fleet: _Fleet, checks: _Checks
) -> None:
    """Fails when a write that restricts a standard namespace, or gives it a default label,
    and consents in the same call is refused as if the namespace stayed standard."""
    fleet.ready = True
    checks.scoped = True  # standard until this write lands
    with acting_as(principal("admin", org="o", namespaces=["n"])):
        await embedding_route_opt_in.admit("o", "n", {FIELD: HOST}, object(), kept_apart=True)
        with pytest.raises(ValidationError, match="is a standard namespace"):
            await embedding_route_opt_in.admit("o", "n", {FIELD: HOST}, object())
    assert checks.scope_asked == [("o", "n")]
    assert checks.gate_asked == [("o", "n", Role.ADMIN)]


async def test_register_judges_the_classification_it_stores(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet, checks: _Checks
) -> None:
    """Fails when `namespace.register` judges a consent by what the namespace was before
    the write rather than the classification the write stores."""

    async def admin(*_a: Any, **_k: Any) -> bool:
        return True

    async def direct_admin(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(h, "_is_admin", admin)
    monkeypatch.setattr(authz, "restricted_refusal", direct_admin)
    fleet.ready = True
    checks.scoped = True
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], classification="restricted")
    with acting_as(principal("admin", org="o", namespaces=["n"])):
        [(_, [row])] = (await _register(monkeypatch, stored, embedding_route_host=HOST)).inserts
    assert row[FIELD] == HOST and checks.scope_asked == []


async def test_a_consent_with_no_token_is_refused_where_tokens_are_required(
    fleet: _Fleet, checks: _Checks, settings_override
) -> None:
    fleet.ready = True
    with pytest.raises(AuthInsufficientError, match="needs a token"):
        await embedding_route_opt_in.admit("o", "n", {FIELD: HOST}, object())
    settings_override(auth_required=False)
    await embedding_route_opt_in.admit("o", "n", {FIELD: HOST}, object())
    assert checks.gate_asked == []


def test_a_write_drops_this_processs_scope_of_the_org(checks: _Checks) -> None:
    embedding_route_opt_in.written("o", {"mine_uploads": True})
    assert checks.dropped == []
    embedding_route_opt_in.written("o", {FIELD: ""})
    assert checks.dropped == ["o"]


@pytest.mark.parametrize(
    ("row", "stored"),
    [(None, ""), ({}, ""), ({FIELD: None}, ""), ({FIELD: HOST}, HOST)],
)
def test_a_stored_row_carries_its_consent_forward(row: Any, stored: str) -> None:
    assert embedding_route_opt_in.stored(row) == {FIELD: stored}


async def test_register_writes_the_consent_and_keeps_it_when_it_sends_none(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet, checks: _Checks
) -> None:
    """Fails when a registration that names the host leaves it out of the row, when one
    that sends no host resets the stored one, or when this process keeps routing by the
    old consent after the write."""

    async def admin(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(h, "_is_admin", admin)
    fleet.ready = True
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG])
    with acting_as(principal("admin", org="o", namespaces=["n"])):
        sent = await _register(monkeypatch, stored, embedding_route_host=" Embed.acme.example ")
        [(_, [row])] = sent.inserts
        assert row[FIELD] == HOST and checks.dropped == ["o"]
        opted = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], **{FIELD: HOST})
        [(_, [kept])] = (await _register(monkeypatch, opted, description="notes")).inserts
        assert kept[FIELD] == HOST and checks.dropped == ["o"]
        [(_, [withdrawn])] = (await _register(monkeypatch, opted, embedding_route_host="")).inserts
        assert withdrawn[FIELD] == ""


async def test_an_owner_completing_a_registration_may_not_consent(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet, checks: _Checks
) -> None:
    """Fails when the auto-registered owner, who holds no admin, consents for the
    namespace while completing its registration."""

    async def no_grant(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(authz, "_lookup_grant", no_grant)
    fleet.ready = True
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG])
    with pytest.raises(AuthInsufficientError, match="not an admin"):
        await _register(monkeypatch, stored, embedding_route_host=HOST)
    assert checks.scope_asked == []


async def test_collection_settings_write_the_consent_only_through_its_checks(
    settings_set: _Fleet, checks: _Checks
) -> None:
    """Fails when `collection.settings_set` writes a consent before the fleet runs the
    migration or without the collection admin's verdict, or reads the fleet for a call
    that sends none."""
    sent = CollectionSettingsSetInput(org="o", namespace="col-meetings", embedding_route_host=HOST)
    with acting_as(principal("admin", org="o", namespaces=["col-meetings"])):
        with pytest.raises(OverloadedError):
            await collection_settings.handle_collection_settings_set(sent)
        settings_set.ready = True
        checks.verdict = False
        with pytest.raises(AuthInsufficientError):
            await collection_settings.handle_collection_settings_set(sent)
        checks.verdict = True
        with pytest.raises(_Past):
            await collection_settings.handle_collection_settings_set(sent)
        assert checks.gate_asked[-1] == ("o", "col-meetings", Role.ADMIN)
        settings_set.asked.clear()
        other = CollectionSettingsSetInput(
            org="o", namespace="col-meetings", recall_per_item="people"
        )
        with pytest.raises(_Past):
            await collection_settings.handle_collection_settings_set(other)
        assert settings_set.asked == []
