"""A consented bot at /oauth/token (`server.auth.consent.redeem_code`, `.exchange`,
`.exchange_for_member`): the code a person's approval sent it, its refresh grant, and a
person assertion for a member of a group an org admin consented for each give a
short-lived token that reads as the person within the bot's roles, and nothing else does.
A person the group consent does not cover gets one refusal whoever they are, and each
person assertion is spent once."""

from __future__ import annotations

import base64
import hashlib
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient

from server.auth import (
    aliases,
    attempts,
    authz,
    consent,
    fail_closed,
    login,
    machines,
    namespace_labels,
    oauth,
    revocation,
    scim,
    working,
)
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthUnavailable, TokenError, verify_token
from server.core import ch, instances
from server.core.errors import BackendTimeoutError, BackendUnavailableError, OverloadedError
from server.observability import metrics
from server.settings import settings
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app

ENDPOINT = "http://testserver/oauth/token"
RETURN = "https://helpdesk.example.com/loom/callback"
VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode()[:-1]
CID = "c" * 32
_BY_KEY = consent._by_key  # the fixture stands in for it
_BINDING_CONSENT = consent.binding_consent  # the members fixture stands in for it


def _decode(token: str) -> dict[str, Any]:
    return pyjwt.decode(token, options={"verify_signature": False})


class Bed:
    """The bot, the consent, the reads the exchange makes, and what it counted."""

    def __init__(self, key: bytes, public_keys: str) -> None:
        self.key = key
        self.bot: dict[str, Any] = {
            "name": "helpdesk",
            "org": "acme",
            "ns_roles": [("support", "writer"), ("faq", "viewer"), ("ops", "writer")],
            "public_keys": public_keys,
            "delegation": "consented",
            "redirect_uris": [RETURN],
        }
        self.fleet = True
        self.revoked: set[str] = set()
        self.inactive: set[str] = set()
        self.unreadable_accounts = False
        self.unprovisioned = False
        self.ceiling = {"support": "writer", "faq": "viewer", "ops": "writer"}
        self.labels: dict[str, namespace_labels.NamespaceLabelFacts] = {}
        self.label_reads: list[str] = []
        self.restricted: set[str] = set()
        self.restricted_unread = False
        self.consent_reads = 0
        self.outcomes: list[str] = []
        self.audit: list[tuple[str, dict[str, Any]]] = []
        now = datetime.now(UTC)
        self.consent = consent.Consent(
            org="acme",
            bot="helpdesk",
            person="ada",
            consent_id=CID,
            roles=(("support", "writer"), ("faq", "viewer"), ("secret", "writer")),
            granted_at=now,
            expires_at=now + timedelta(days=30),
            revoked=False,
        )

    def code(self, *, bot: str = "helpdesk", org: str = "acme") -> str:
        state, _ = consent.link(
            org,
            bot,
            hint="ada@example.com",
            return_url=RETURN,
            client_state="s-1",
            code_challenge=CHALLENGE,
            now=datetime.now(UTC),
        )
        link = consent.read_link(state, now=datetime.now(UTC))
        held = replace(self.consent, bot=bot, org=org)
        return consent._code(held, link, datetime.now(UTC))


@pytest.fixture
def bed(monkeypatch: pytest.MonkeyPatch, auth_attempts: Any) -> Bed:
    private, public = machines.generate_key()
    b = Bed(private, machines.public_jwks(public))

    async def get(name: str) -> dict[str, Any] | None:
        return b.bot if name == b.bot["name"] else None

    async def live_roles(m: machines.Machine) -> list[tuple[str, str]]:
        return list(b.ceiling.items())

    async def fleet_at_cached(migration: int) -> bool:
        return b.fleet or migration != consent.DELEGATION_MIGRATION

    async def by_key(org: str, key: consent.ConsentKey) -> consent.Consent | None:
        b.consent_reads += 1
        c = b.consent
        held = (c.org, c.bot, c.person, c.consent_id)
        return c if held == (org, *key) else None

    async def subjects_revoked(subjects: list[str], *, issued_at: int, org: str) -> bool:
        return bool(b.revoked & set(subjects))

    async def account_active(org: str, person: str) -> bool:
        if b.unreadable_accounts:
            fail_closed.note_unreadable()
            return False
        return person not in b.inactive

    async def refuses_subject(subject: str, **_: Any) -> bool:
        return b.unprovisioned

    async def emit(event: str, **kw: Any) -> str:
        b.audit.append((event, kw))
        return ""

    async def label_settings(
        org: str, names: Any
    ) -> dict[str, namespace_labels.NamespaceLabelFacts]:
        names = list(names)
        b.label_reads += names
        return {n: b.labels.get(n, namespace_labels.NamespaceLabelFacts()) for n in names}

    async def may_be_restricted(org: str, namespace: str) -> bool:
        if b.restricted_unread:  # as the gate's own: noted, and read as restricted
            fail_closed.note_unreadable()
            return True
        return namespace in b.restricted

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(settings, "oauth_issuer", "http://testserver")
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(machines, "live_roles", live_roles)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(consent, "_by_key", by_key)
    monkeypatch.setattr(consent, "creator_account_active", account_active)
    monkeypatch.setattr(consent.audit, "emit", emit)
    monkeypatch.setattr(namespace_labels, "settings_of", label_settings)
    monkeypatch.setattr(authz, "may_be_restricted", may_be_restricted)
    monkeypatch.setattr(revocation, "subjects_revoked", subjects_revoked)
    monkeypatch.setattr(scim, "refuses_subject", refuses_subject)
    monkeypatch.setattr(metrics, "record_delegation", lambda *, outcome: b.outcomes.append(outcome))
    return b


def _assertion(key: bytes, *, bot: str = "helpdesk") -> str:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    now = int(time.time())
    claims = {"iss": bot, "sub": bot, "aud": ENDPOINT, "iat": now, "exp": now + 60}
    claims["jti"] = uuid.uuid4().hex
    return pyjwt.encode(claims, load_pem_private_key(key, password=None), algorithm="ES256")


def _redeem(bed: Bed, code: str, **over: str) -> Any:
    form = {
        "grant_type": "authorization_code",
        "client_id": "helpdesk",
        "code": code,
        "redirect_uri": RETURN,
        "code_verifier": VERIFIER,
        "client_assertion_type": machines.ASSERTION_TYPE,
        "client_assertion": _assertion(bed.key),
        **over,
    }
    return TestClient(oauth_app()).post("/oauth/token", data=form)


def _exchange(bed: Bed, grant: str, **over: str) -> Any:
    form = {
        "grant_type": machines.TOKEN_EXCHANGE,
        "client_id": "helpdesk",
        "subject_token": grant,
        "subject_token_type": machines.REFRESH_TOKEN_TYPE,
        "actor_token": _assertion(bed.key),
        "actor_token_type": machines.JWT_TOKEN_TYPE,
        **over,
    }
    return TestClient(oauth_app()).post("/oauth/token", data=form)


def _grant(bed: Bed, **over: Any) -> str:
    held = replace(bed.consent, **over)
    return consent.refresh_grant(held, now=datetime.now(UTC))


def _refused(r: Any, error: str = "invalid_grant", status: int = 400) -> str:
    assert (r.status_code, r.json()["error"]) == (status, error), r.text
    assert "access_token" not in r.json()
    return str(r.json().get("error_description", ""))


# -- the token -------------------------------------------------------------------------------


def test_a_redeemed_code_answers_a_token_that_reads_as_the_person_and_a_refresh_grant(
    bed: Bed,
) -> None:
    r = _redeem(bed, bed.code())
    assert r.status_code == 200, r.text
    body = r.json()
    claims = _decode(body["access_token"])
    assert (claims["sub"], claims["creator"], claims["reads_as_creator"]) == ("ada", "ada", True)
    assert claims["act"] == {"sub": "sa:helpdesk"}  # RFC 8693's actor object
    assert claims["delegation_id"] == CID and claims["parents"] == [CID]
    assert claims["parent_subjects"] == ["sa:helpdesk"]
    assert claims["parent_iats"] == [claims["iat"]] and claims["ceiling_bound"] is True
    # The consent's roles within the bot's live roles: `secret` is not the bot's.
    assert claims["ns_roles"] == {"support": "writer", "faq": "viewer"}
    assert claims["exp"] - claims["iat"] == settings.auth_delegation_token_ttl_s == 300
    assert body["token_type"] == "Bearer" and 0 < body["expires_in"] <= 300
    grant = _decode(body["refresh_token"])
    assert (grant["sub"], grant["act"], grant["org"], grant["cid"]) == (
        "ada",
        "sa:helpdesk",
        "acme",
        CID,
    )
    assert bed.outcomes == ["issued"]
    [(event, row)] = bed.audit
    assert (event, row["actor"], row["org"]) == ("auth.delegation_token", "sa:helpdesk", "acme")
    assert row["subject"] == {"jti": claims["jti"], "consent_id": CID, "ttl_s": 300}
    auth = verify_token(body["access_token"])
    assert (auth.subject, auth.act, auth.delegation_id) == ("ada", "sa:helpdesk", CID)
    assert auth.impersonated_by == "" and auth.reads_as_creator


def test_the_refresh_grant_exchanges_for_a_token_each_time_with_a_fresh_key_proof(
    bed: Bed,
) -> None:
    grant = _redeem(bed, bed.code()).json()["refresh_token"]
    for _ in range(2):
        r = _exchange(bed, grant)
        assert r.status_code == 200, r.text
        assert r.json()["issued_token_type"] == machines.ACCESS_TOKEN_TYPE
        claims = _decode(r.json()["access_token"])
        assert (claims["sub"], claims["act"]) == ("ada", {"sub": "sa:helpdesk"})
    assert bed.consent_reads == 3 and bed.outcomes == ["issued"] * 3


def test_a_delegation_exchange_takes_its_check_slot_under_the_org_of_its_bot(
    bed: Bed, auth_attempts: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check slot of a delegation exchange counts under another key than
    the org of the bot its key proved."""
    held_at: list[dict[str, int]] = []
    count = auth_attempts.query_all

    async def counted(sql: str, params: Any = None) -> list[dict[str, Any]]:
        held_at.append(dict(attempts._slots().held))
        return await count(sql, params)

    monkeypatch.setattr(auth_attempts, "query_all", counted)
    r = _exchange(bed, _grant(bed))
    assert r.status_code == 200, r.text
    assert held_at and all(held == {"acme": 1} for held in held_at), held_at


def test_a_token_never_outlives_the_consent(bed: Bed) -> None:
    ends = datetime.now(UTC) + timedelta(seconds=100)
    bed.consent = replace(bed.consent, expires_at=ends)
    claims = _decode(_exchange(bed, _grant(bed)).json()["access_token"])
    assert claims["exp"] == int(ends.timestamp())
    assert claims["exp"] - claims["iat"] < settings.auth_delegation_token_ttl_s


def test_the_longest_token_lifetime_is_the_revocation_margin() -> None:
    """A revoked consent's revocation entry, and the wait before a rollback, last
    `consent.TOKEN_TTL_MAX_S` past the consent: the setting's maximum must equal it, or a
    token could outlive both."""
    from annotated_types import Le

    from server.settings.catalog import AuthSettings

    field = AuthSettings.model_fields["auth_delegation_token_ttl_s"]
    assert [m.le for m in field.metadata if isinstance(m, Le)] == [consent.TOKEN_TTL_MAX_S]


def test_a_read_only_bot_reads_as_a_viewer_everywhere(bed: Bed) -> None:
    """The token carries the bot's roles and its `read_only` flag, which `verify_token`
    serves at viewer, as it does the bot's own tokens."""
    bed.bot["read_only"] = True
    token = _exchange(bed, _grant(bed)).json()["access_token"]
    assert _decode(token)["bot_flags"] == {"read_only": True}
    assert dict(verify_token(token).ns_roles) == {"support": "viewer", "faq": "viewer"}


def test_a_role_the_bot_lost_since_the_consent_is_not_in_the_token(bed: Bed) -> None:
    bed.ceiling = {"faq": "viewer"}
    claims = _decode(_exchange(bed, _grant(bed)).json()["access_token"])
    assert claims["ns_roles"] == {"faq": "viewer"}


def test_a_token_holds_no_role_above_the_one_the_consent_records(bed: Bed) -> None:
    """The person approved viewer on `support`, where the bot is writer, and the bot was
    raised to writer on `faq` since: the token reads both at viewer."""
    bed.consent = replace(bed.consent, roles=(("support", "viewer"), ("faq", "viewer")))
    bed.ceiling = {"support": "writer", "faq": "writer"}
    claims = _decode(_exchange(bed, _grant(bed)).json()["access_token"])
    assert claims["ns_roles"] == {"support": "viewer", "faq": "viewer"}
    bed.ceiling = {"ops": "writer"}
    assert "bot's roles" in _refused(_exchange(bed, _grant(bed)))


def test_a_working_namespace_of_the_bot_is_in_its_own_claim_beside_the_consent(bed: Bed) -> None:
    # `ops` is not in the consent, but it works for the bot and carries a default label.
    bed.labels["ops"] = namespace_labels.NamespaceLabelFacts(
        default_label=("faq",), working_for=("helpdesk",)
    )
    claims = _decode(_exchange(bed, _grant(bed)).json()["access_token"])
    # The consent's entries alone are `ns_roles`; only the working rule reads `ns_working`.
    assert claims["ns_roles"] == {"support": "writer", "faq": "viewer"}
    assert claims["ns_working"] == {"ops": "writer"}
    # One read of the label settings for every role of the bot.
    assert sorted(bed.label_reads) == ["faq", "ops", "support"]
    bed.bot["read_only"] = True
    auth = verify_token(_exchange(bed, _grant(bed)).json()["access_token"])
    assert dict(auth.ns_roles) == {"support": "viewer", "faq": "viewer"}
    assert dict(auth.working_roles) == {"ops": "viewer"}


def test_a_working_namespace_the_consent_records_lower_takes_the_bots_role(bed: Bed) -> None:
    """A person who reads the working namespace at viewer approves it at viewer; the bot
    still writes there at its own role in their runs."""
    bed.consent = replace(bed.consent, roles=(("support", "writer"), ("ops", "viewer")))
    bed.labels["ops"] = namespace_labels.NamespaceLabelFacts(
        default_label=("support",), working_for=("helpdesk",)
    )
    claims = _decode(_exchange(bed, _grant(bed)).json()["access_token"])
    assert claims["ns_roles"] == {"support": "writer", "ops": "viewer"}
    assert claims["ns_working"] == {"ops": "writer"}


def test_the_bot_admin_role_on_its_working_namespace_is_capped_at_writer(bed: Bed) -> None:
    bed.ceiling = {"support": "writer", "ops": "admin"}
    bed.labels["ops"] = namespace_labels.NamespaceLabelFacts(
        default_label=("support",), working_for=("helpdesk",)
    )
    claims = _decode(_exchange(bed, _grant(bed)).json()["access_token"])
    assert claims["ns_roles"] == {"support": "writer"}
    assert claims["ns_working"] == {"ops": "writer"}


@pytest.mark.parametrize(
    "facts, restricted",
    [
        # Another bot's working namespace.
        (namespace_labels.NamespaceLabelFacts(default_label=("faq",), working_for=("x",)), False),
        # No default label: not a working namespace.
        (namespace_labels.NamespaceLabelFacts(working_for=("helpdesk",)), False),
        # A restricted namespace never is.
        (
            namespace_labels.NamespaceLabelFacts(default_label=("faq",), working_for=("helpdesk",)),
            True,
        ),
    ],
)
def test_a_namespace_that_is_not_the_bots_working_namespace_stays_out_of_the_token(
    bed: Bed, facts: namespace_labels.NamespaceLabelFacts, restricted: bool
) -> None:
    bed.labels["ops"] = facts
    if restricted:
        bed.restricted.add("ops")
    claims = _decode(_exchange(bed, _grant(bed)).json()["access_token"])
    assert claims["ns_roles"] == {"support": "writer", "faq": "viewer"}
    assert "ns_working" not in claims


def test_unreadable_label_state_refuses_the_exchange_as_unavailable(
    bed: Bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(org: str, names: Any) -> Any:
        raise namespace_labels.LabelStateUnavailable("label state unread")

    monkeypatch.setattr(namespace_labels, "settings_of", unreadable)
    r = _exchange(bed, _grant(bed))
    assert r.status_code == 503, r.text
    assert "access_token" not in r.json()


class _UnreadRegistry:
    async def is_repository(
        self, org: str, namespace: str, *, self_service_off_too: bool = False
    ) -> bool:
        raise ClassificationUnavailable("the repository registry could not be read")


@pytest.mark.parametrize("unread", ["the repository registry", "the restricted set"])
def test_an_unread_classification_refuses_the_exchange_with_a_retry(
    bed: Bed, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """A working namespace it cannot classify is never left out of a token in silence: the
    token would read it as missing until it expires."""
    bed.labels["ops"] = namespace_labels.NamespaceLabelFacts(
        default_label=("faq",), working_for=("helpdesk",)
    )
    if unread == "the restricted set":
        bed.restricted_unread = True
    else:
        monkeypatch.setattr(working, "directory", _UnreadRegistry)
    r = _exchange(bed, _grant(bed))
    assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable"), r.text
    assert "access_token" not in r.json()
    assert bed.outcomes == ["unavailable"] and bed.audit == []


def test_a_code_and_a_refresh_grant_are_never_bearers(bed: Bed) -> None:
    for artifact in (bed.code(), _grant(bed)):
        with pytest.raises(TokenError):
            verify_token(artifact)


# -- refusals --------------------------------------------------------------------------------


def test_a_spent_code_is_refused(bed: Bed) -> None:
    code = bed.code()
    assert _redeem(bed, code).status_code == 200
    assert "used already" in _refused(_redeem(bed, code))
    assert bed.outcomes == ["issued", "refused"]


def test_a_spent_code_stays_spent_while_it_still_verifies(
    bed: Bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code verifies `jwt_leeway_seconds` past its expiry, and a roll may raise the leeway
    on another replica, so its spent mark is kept past the setting's cap whatever this
    process's leeway is: the bot cannot redeem it twice."""
    monkeypatch.setattr(settings, "jwt_leeway_seconds", 30)
    kept: dict[str, int] = {}
    use_once = oauth.store.use_once

    async def spent(key: str, expires_at: int) -> bool:
        kept[key] = expires_at
        return await use_once(key, expires_at)

    monkeypatch.setattr(oauth.store, "use_once", spent)
    code = bed.code()
    assert _redeem(bed, code).status_code == 200
    [until] = [v for k, v in kept.items() if k.startswith("delegation-code:")]
    assert until > _decode(code)["exp"] + oauth.setting_cap("jwt_leeway_seconds")


@pytest.mark.parametrize(
    "over",
    [
        {"code_verifier": "w" * 43},
        {"code_verifier": "é" * 43},
        {"redirect_uri": "https://helpdesk.example.com/other"},
    ],
)
def test_a_code_with_another_verifier_or_redirect_uri_is_refused_and_stays_unspent(
    bed: Bed, over: dict[str, str]
) -> None:
    code = bed.code()
    assert "code_verifier" in _refused(_redeem(bed, code, **over))
    assert _redeem(bed, code).status_code == 200


def test_another_bots_code_and_a_forged_one_are_refused(bed: Bed) -> None:
    assert "another bot" in _refused(_redeem(bed, bed.code(bot="other")))
    assert "another bot" in _refused(_redeem(bed, bed.code(org="other")))
    assert "not a delegation code" in _refused(_redeem(bed, _grant(bed)))
    assert bed.consent_reads == 0


@pytest.mark.parametrize(
    "change",
    [
        {"revoked": True},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
        {"person": "bob"},  # another person's consent reads as a missing one
        {"bot": "other"},
    ],
)
def test_an_exchange_under_a_consent_that_no_longer_holds_needs_consent_again(
    bed: Bed, change: dict[str, Any]
) -> None:
    grant = _grant(bed)
    bed.consent = replace(bed.consent, **change)
    r = _exchange(bed, grant)
    assert "not live" in _refused(r)
    assert r.json()["reason"] == "delegation_required" and "consent_link" not in r.json()
    assert bed.outcomes == ["refused"]


def test_an_expired_consent_is_refused_by_its_row_while_the_grant_still_opens(
    bed: Bed,
) -> None:
    """The refresh grant outlives the consent by `auth_delegation_max_days`, so a renewal
    never strands it: the consent row decides, never the grant's own expiry."""
    grant = _grant(bed)
    claims = _decode(grant)
    max_days = settings.auth_delegation_max_days * 86400
    assert claims["exp"] == int(bed.consent.expires_at.timestamp()) + max_days
    bed.consent = replace(bed.consent, expires_at=datetime.now(UTC) - timedelta(days=1))
    r = _exchange(bed, grant)
    assert "not live" in _refused(r) and r.json()["reason"] == "delegation_required"
    assert bed.consent_reads == 1


@pytest.mark.parametrize(
    ("state", "said"),
    [
        ("bot revoked", "revoked"),
        ("person revoked", "revoked"),
        ("person inactive", "not active"),
        ("person unprovisioned", "provisioned"),
    ],
)
def test_a_bot_or_person_that_ended_gets_no_token(bed: Bed, state: str, said: str) -> None:
    if state == "bot revoked":
        bed.revoked.add("sa:helpdesk")
    elif state == "person revoked":
        bed.revoked.add("ada")
    elif state == "person inactive":
        bed.inactive.add("ada")
    else:
        bed.unprovisioned = True
    assert said in _refused(_exchange(bed, _grant(bed)))
    assert bed.outcomes == ["inactive"] and bed.audit == []


def test_a_bot_that_no_longer_reads_as_people_is_an_unauthorized_client(bed: Bed) -> None:
    grant = _grant(bed)
    bed.bot["delegation"] = ""
    _refused(_exchange(bed, grant), "unauthorized_client")
    _refused(_redeem(bed, bed.code()), "unauthorized_client")
    assert bed.consent_reads == 0


def test_delegation_turned_off_refuses_both_grants_before_the_key_proof(
    bed: Bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    assertion = _assertion(bed.key)
    _refused(_exchange(bed, _grant(bed), actor_token=assertion), "unauthorized_client")
    _refused(_redeem(bed, bed.code()), "unauthorized_client")
    # Counted nowhere: no key was proved, so anyone could feed the alert.
    assert bed.outcomes == [] and bed.consent_reads == 0
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    # The assertion was never spent.
    assert _exchange(bed, _grant(bed), actor_token=assertion).status_code == 200


def test_until_every_replica_checks_them_both_grants_answer_503_with_a_retry(bed: Bed) -> None:
    bed.fleet = False
    assertion = _assertion(bed.key)
    for r in (
        _exchange(bed, _grant(bed), actor_token=assertion),
        _redeem(bed, bed.code(), client_assertion=assertion),
    ):
        assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable")
        assert r.headers["Retry-After"] == "30"
    assert bed.consent_reads == 0 and bed.outcomes == []
    bed.fleet = True
    assert _exchange(bed, _grant(bed), actor_token=assertion).status_code == 200


def test_a_refresh_grant_is_only_its_own_bots_and_orgs(bed: Bed) -> None:
    other = consent.refresh_grant(replace(bed.consent, bot="other"), now=datetime.now(UTC))
    assert "another bot" in _refused(_exchange(bed, other))
    assert "another org" in _refused(_exchange(bed, _grant(bed, org="globex")))
    assert "not a delegation refresh" in _refused(_exchange(bed, bed.code()))
    assert bed.consent_reads == 0


@pytest.mark.parametrize(
    "over",
    [
        {"subject_token_type": "urn:ietf:params:oauth:token-type:access_token"},
        {"actor_token_type": "urn:ietf:params:oauth:token-type:access_token"},
        {"subject_token": ""},
    ],
)
def test_an_exchange_without_its_token_types_is_an_invalid_request(
    bed: Bed, over: dict[str, str]
) -> None:
    _refused(_exchange(bed, _grant(bed), **over), "invalid_request")


def test_a_key_proof_of_another_bot_or_spent_once_is_an_invalid_client(bed: Bed) -> None:
    other, _ = machines.generate_key()
    _refused(_exchange(bed, _grant(bed), actor_token=_assertion(other)), "invalid_client", 401)
    assertion = _assertion(bed.key)
    assert _exchange(bed, _grant(bed), actor_token=assertion).status_code == 200
    _refused(_exchange(bed, _grant(bed), actor_token=assertion), "invalid_client", 401)


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("ClickHouse away"),
        BackendTimeoutError("past its deadline", statement_class="read", timeout_s=30),
        OverloadedError("every pooled connection busy"),
    ],
    ids=["failed", "timed_out", "shed"],
)
def test_a_consent_that_cannot_be_read_answers_503_and_no_token(
    bed: Bed, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """A read that fails, runs past its deadline or is shed answers the OAuth 503 an OAuth
    client retries on, on both grants, and counts `unavailable`."""

    class Away:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            raise failure

    stand_in, code = consent._by_key, bed.code()
    monkeypatch.setattr(consent, "_by_key", _BY_KEY)
    monkeypatch.setattr(ch, "get_client", Away)
    for r in (_exchange(bed, _grant(bed)), _redeem(bed, code)):
        assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable")
        assert "access_token" not in r.json()
    assert bed.outcomes == ["unavailable"] * 2 and bed.audit == []
    # The code is spent only once the consent was read, so the redemption is sent again.
    monkeypatch.setattr(consent, "_by_key", stand_in)
    assert _redeem(bed, code).status_code == 200


def test_an_unread_keyring_answers_503_and_counts_unavailable(
    bed: Bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant, code = _grant(bed), bed.code()

    def unread(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AuthUnavailable("the signing keyring is not loaded yet; retry shortly")

    monkeypatch.setattr(consent, "open_artifact", unread)
    for r in (_exchange(bed, grant), _redeem(bed, code)):
        assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable")
    assert bed.outcomes == ["unavailable"] * 2 and bed.consent_reads == 0


def test_an_unreadable_account_answers_503_and_counts_unavailable(bed: Bed) -> None:
    bed.unreadable_accounts = True
    r = _exchange(bed, _grant(bed))
    assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable")
    assert bed.outcomes == ["unavailable"] and bed.audit == []


# -- the consent's end, renewal and a link to consent again ----------------------------------


def _with_link(**over: str) -> dict[str, str]:
    return {
        "consent_code_challenge": CHALLENGE,
        "consent_return_url": RETURN,
        "consent_client_state": "s-9",
        **over,
    }


def _state(url: str) -> consent.LinkState:
    from urllib.parse import parse_qs, urlsplit

    return consent.read_link(parse_qs(urlsplit(url).query)["state"][0], now=datetime.now(UTC))


def test_an_exchange_says_when_the_consent_ends_and_offers_no_renewal_before_the_notice(
    bed: Bed,
) -> None:
    from server.core.datetimes import iso_utc_ms

    body = _exchange(bed, _grant(bed), **_with_link()).json()
    assert body["consent_expires_at"] == iso_utc_ms(bed.consent.expires_at)
    assert "renewal_link" not in body and "refresh_token" not in body
    claims = _decode(body["access_token"])
    assert claims["consent_exp"] == int(bed.consent.expires_at.timestamp())


def test_within_the_notice_the_exchange_answers_a_renewal_link_of_the_consent(bed: Bed) -> None:
    bed.consent = replace(bed.consent, expires_at=datetime.now(UTC) + timedelta(days=3))
    body = _exchange(bed, _grant(bed), **_with_link()).json()
    link = _state(body["renewal_link"])
    assert (link.renew_of, link.hint, link.bot, link.code_challenge) == (CID, "ada", "helpdesk", "")
    assert (link.return_url, link.client_state) == (RETURN, "s-9")
    # A bot that sends no link fields gets a renewal link that returns nowhere.
    bare = _state(_exchange(bed, _grant(bed)).json()["renewal_link"])
    assert (bare.renew_of, bare.return_url) == (CID, "")
    assert bed.outcomes == ["issued", "issued"]


def test_a_renewal_link_too_long_for_a_sign_in_is_left_out_of_the_issued_token(
    bed: Bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the exchange refuses after it minted and recorded the token: the bot
    would never receive it, and every exchange in the notice would fail until the consent
    lapsed. The answer leaves the link out, as whoami does, and still says when it ends."""
    bed.consent = replace(bed.consent, expires_at=datetime.now(UTC) + timedelta(days=3))
    monkeypatch.setattr(consent, "STATE_MAX", 64)
    r = _exchange(bed, _grant(bed), **_with_link())
    assert r.status_code == 200, r.text[:300]
    assert "renewal_link" not in r.json() and r.json()["consent_expires_at"]
    assert bed.outcomes == ["issued"]


def test_a_grant_signed_before_a_renewal_is_re_signed_for_the_later_end(bed: Bed) -> None:
    grant = _grant(bed)
    bed.consent = replace(bed.consent, expires_at=bed.consent.expires_at + timedelta(days=60))
    fresh = _exchange(bed, grant).json()["refresh_token"]
    ends = int(bed.consent.expires_at.timestamp()) + settings.auth_delegation_max_days * 86400
    assert _decode(fresh)["exp"] == ends
    assert _decode(fresh)["cid"] == CID
    assert "refresh_token" not in _exchange(bed, fresh).json()


def test_a_refusal_carries_a_fresh_consent_link_when_the_bot_sent_what_one_needs(
    bed: Bed,
) -> None:
    grant = _grant(bed)
    bed.consent = replace(bed.consent, revoked=True)
    r = _exchange(bed, grant, **_with_link())
    assert "show them consent_link" in _refused(r)
    link = _state(r.json()["consent_link"])
    assert (link.hint, link.bot, link.renew_of) == ("ada", "helpdesk", "")
    assert (link.code_challenge, link.return_url, link.client_state) == (CHALLENGE, RETURN, "s-9")
    assert r.json()["reason"] == "delegation_required" and bed.outcomes == ["refused"]


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"consent_code_challenge": "too-short"}, "consent_code_challenge"),
        ({"consent_return_url": "https://elsewhere.example.com/cb"}, "consent_return_url"),
        ({"consent_client_state": "s" * (consent.CLIENT_STATE_MAX + 1)}, "consent_client_state"),
    ],
)
def test_link_fields_the_bot_cannot_use_are_an_invalid_request_and_mint_nothing(
    bed: Bed, over: dict[str, str], field: str
) -> None:
    r = _exchange(bed, _grant(bed), **_with_link(**over))
    assert _refused(r, "invalid_request").startswith(field)
    assert not [e for e, _ in bed.audit if e == "auth.delegation_token"]


@pytest.mark.parametrize(
    ("state", "field"), [("s-9", "consent_client_state"), ("", "consent_return_url")]
)
def test_a_consent_link_too_long_for_a_sign_in_names_what_the_bot_sent(
    bed: Bed, monkeypatch: pytest.MonkeyPatch, state: str, field: str
) -> None:
    grant = _grant(bed)
    bed.consent = replace(bed.consent, revoked=True)
    monkeypatch.setattr(consent, "STATE_MAX", 64)
    r = _exchange(bed, grant, **_with_link(consent_client_state=state))
    assert _refused(r, "invalid_request").startswith(field)


def test_a_grant_past_its_own_expiry_needs_consent_again_and_a_forged_one_names_no_person(
    bed: Bed,
) -> None:
    from server.auth.jwt import sign_artifact

    claims = {"sub": "ada", "act": "sa:helpdesk", "org": "acme", "cid": CID}
    lapsed = sign_artifact(
        claims,
        audience=consent._audience("refresh"),
        ttl_s=60,
        issued_at=int(time.time()) - 3600,
    )
    r = _exchange(bed, lapsed, **_with_link())
    _refused(r)
    assert r.json()["reason"] == "delegation_required" and "consent_link" in r.json()
    head, body, _ = lapsed.split(".")
    forged = _exchange(bed, f"{head}.{body}.AAAA", **_with_link())
    _refused(forged)
    assert "reason" not in forged.json() and "consent_link" not in forged.json()


def test_a_refusals_extra_fields_sit_beside_the_oauth_error_and_never_replace_it() -> None:
    import json

    for taken in ("error", "error_description"):
        with pytest.raises(ValueError):
            oauth.OAuthError("invalid_grant", extra={taken: "x"})
    exc = oauth.OAuthError("invalid_grant", description="ask again", extra={"reason": "r"})
    body = json.loads(bytes(oauth.oauth_error_response(None, exc).body))  # type: ignore[arg-type]
    assert body == {"error": "invalid_grant", "reason": "r", "error_description": "ask again"}


# -- a consent's audiences -------------------------------------------------------------------

BOTH = ("everyone", "group:eng")


def test_a_consent_of_one_audience_binds_every_token_to_it(bed: Bed) -> None:
    bed.consent = replace(bed.consent, audiences=("group:eng",))
    body = _exchange(bed, _grant(bed)).json()
    assert body["aud_principal"] == "group:eng"
    assert _decode(body["access_token"])["aud_principal"] == "group:eng"
    assert verify_token(body["access_token"]).aud_principal == "group:eng"
    assert bed.outcomes == ["issued", "bound"]
    [(_, row)] = bed.audit
    assert row["subject"]["aud_principal"] == "group:eng"


def test_a_consent_with_no_audience_binds_nothing_and_refuses_a_binding(bed: Bed) -> None:
    body = _exchange(bed, _grant(bed)).json()
    assert "aud_principal" not in body and "aud_principal" not in _decode(body["access_token"])
    r = _exchange(bed, _grant(bed), aud_principal="group:eng")
    assert "on each request" in _refused(r, "invalid_target")
    assert r.json()["reason"] == "audience_not_permitted"
    assert bed.outcomes == ["issued", "audience_not_permitted"]


@pytest.mark.parametrize("asked", ["group:eng", " Group:ENG "])
def test_a_consent_of_several_binds_the_one_the_bot_names_in_any_spelling(
    bed: Bed, asked: str
) -> None:
    bed.consent = replace(bed.consent, audiences=BOTH)
    r = _exchange(bed, _grant(bed), aud_principal=asked)
    assert r.status_code == 200, r.text
    assert _decode(r.json()["access_token"])["aud_principal"] == "group:eng"


def test_a_consent_of_several_needs_the_bot_to_name_one(bed: Bed) -> None:
    bed.consent = replace(bed.consent, audiences=BOTH)
    r = _exchange(bed, _grant(bed))
    assert "send aud_principal" in _refused(r, "invalid_request")
    assert r.json()["reason"] == "audience_ambiguous"
    assert bed.outcomes == ["audience_ambiguous"] and bed.audit == []


@pytest.mark.parametrize("asked", ["public", "user:ada", "group:", "group:other"])
def test_an_audience_the_person_did_not_consent_to_is_an_invalid_target(
    bed: Bed, asked: str
) -> None:
    bed.consent = replace(bed.consent, audiences=BOTH)
    r = _exchange(bed, _grant(bed), aud_principal=asked)
    assert "did not consent" in _refused(r, "invalid_target")
    assert r.json()["reason"] == "audience_not_permitted"
    assert bed.outcomes == ["audience_not_permitted"] and bed.audit == []


def test_a_code_redeemed_with_a_binding_the_consent_refuses_stays_unspent(bed: Bed) -> None:
    bed.consent = replace(bed.consent, audiences=BOTH)
    code = bed.code()
    assert _redeem(bed, code).json()["reason"] == "audience_ambiguous"
    assert _redeem(bed, code, aud_principal="public").json()["reason"] == "audience_not_permitted"
    r = _redeem(bed, code, aud_principal="everyone")
    assert r.status_code == 200, r.text
    assert _decode(r.json()["access_token"])["aud_principal"] == "everyone"
    assert "used already" in _refused(_redeem(bed, code, aud_principal="everyone"))


def test_until_every_replica_binds_them_a_bound_token_answers_503_and_spends_nothing(
    bed: Bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = {"binds": False}

    async def fleet_at_cached(migration: int) -> bool:
        return fleet["binds"] or migration != consent.CONSENT_AUDIENCES_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    bed.consent = replace(bed.consent, audiences=("group:eng",))
    code = bed.code()
    for r in (_exchange(bed, _grant(bed)), _redeem(bed, code)):
        assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable"), r.text
        assert r.headers["Retry-After"] == "30"
    assert bed.audit == [] and bed.outcomes == []  # a rollout is no refusal
    bed.consent = replace(bed.consent, audiences=())  # a consent with no audience never waits
    assert _exchange(bed, _grant(bed)).status_code == 200
    bed.consent = replace(bed.consent, audiences=("group:eng",))
    fleet["binds"] = True
    assert _redeem(bed, code).status_code == 200


def test_a_refusal_asks_again_for_the_audiences_the_lapsed_consent_bound(bed: Bed) -> None:
    grant = _grant(bed)
    bed.consent = replace(bed.consent, audiences=BOTH, revoked=True)
    r = _exchange(bed, grant, **_with_link())
    assert r.json()["reason"] == "delegation_required"
    assert _state(r.json()["consent_link"]).audiences == BOTH


def test_a_refusal_whose_audiences_alone_make_the_link_too_long_asks_for_the_bots_own_link(
    bed: Bed, monkeypatch: pytest.MonkeyPatch
) -> None:
    grant = _grant(bed)
    bed.consent = replace(bed.consent, audiences=BOTH, revoked=True)
    fits, _ = consent.link(
        "acme",
        "helpdesk",
        hint="ada",
        return_url=RETURN,
        client_state="s-9",
        code_challenge=CHALLENGE,
        now=datetime.now(UTC),
    )
    monkeypatch.setattr(consent, "STATE_MAX", len(fits) + 8)
    r = _exchange(bed, grant, **_with_link())
    said = _refused(r)
    assert r.json()["reason"] == "delegation_required" and "consent_link" not in r.json()
    assert "the audiences it bound make a consent link" in said
    assert "ask delegation.consent_link for a link" in said


def test_a_renewal_link_keeps_the_consent_and_asks_no_audience_again(bed: Bed) -> None:
    ends = datetime.now(UTC) + timedelta(days=3)
    bed.consent = replace(bed.consent, audiences=("group:eng",), expires_at=ends)
    link = _state(_exchange(bed, _grant(bed), **_with_link()).json()["renewal_link"])
    assert (link.renew_of, link.audiences) == (CID, ())


# -- a member of a group an org admin consented for ----------------------------------------


GROUP_CID = "9" * 32


class Members:
    """The directory, the groups and the opt-outs the exchange reads for a person."""

    def __init__(self, bed: Bed) -> None:
        now = datetime.now(UTC)
        self.gate = True
        self.addresses = {"ada@example.com": "ada", "bob@example.com": "bob"}
        self.members = {"ada"}
        self.opted: set[str] = set()
        self.groups_fail = False
        self.asked: list[tuple[str, list[str], str]] = []
        # The addresses the directory was asked for, in order.
        self.resolved: list[str] = []
        # Each person's own live consent to the bot that binds audiences, by person.
        self.bound: dict[str, consent.Consent] = {}
        self.consent = consent.Consent(
            org="acme",
            bot="helpdesk",
            person="",
            consent_id=GROUP_CID,
            kind=consent.ADMIN_GROUP,
            group="support-team",
            roles=(("support", "writer"), ("faq", "viewer"), ("secret", "writer")),
            granted_at=now,
            expires_at=now + timedelta(days=30),
            revoked=False,
            granted_by="lead@example.com",
        )


@pytest.fixture
def members(bed: Bed, monkeypatch: pytest.MonkeyPatch) -> Members:
    w = Members(bed)

    async def fleet_at_cached(migration: int) -> bool:
        if migration == consent.ADMIN_CONSENT_MIGRATION:
            return w.gate
        return bed.fleet or migration != consent.DELEGATION_MIGRATION

    async def resolve(email: str, *, org: str) -> list[str]:
        assert org == "acme"
        w.resolved.append(email)
        return [w.addresses[email]] if email in w.addresses else []

    async def binding_consent(org: str, bot: str, spellings: list[str]) -> consent.Consent | None:
        assert (org, bot) == ("acme", "helpdesk")
        return next((w.bound[p] for p in spellings if p in w.bound), None)

    async def canonical(org: str, subject: str) -> str:
        return subject

    async def aliases_of(org: str, person: str) -> list[str]:
        return [person, f"user:{person}"]

    async def covering(
        org: str, subject: str, spellings: list[str], *, bot: str = ""
    ) -> dict[str, consent.Coverage]:
        w.asked.append((subject, list(spellings), bot))
        if w.groups_fail:
            raise BackendUnavailableError("the person's groups cannot be read; retry")
        if subject not in w.members:
            return {}
        out = subject in w.opted
        return {
            "helpdesk": consent.Coverage(
                consent=None if out else w.consent, opted_out=out, covering=(w.consent,)
            )
        }

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(login, "resolve_identity_for_email", resolve)
    monkeypatch.setattr(aliases, "canonical_subject", canonical)
    monkeypatch.setattr(aliases, "aliases_of", aliases_of)
    monkeypatch.setattr(consent, "covering", covering)
    monkeypatch.setattr(consent, "binding_consent", binding_consent)
    return w


def _person(key: bytes, email: str = "ada@example.com", **over: Any) -> str:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    now = int(time.time())
    claims = {
        "iss": "helpdesk",
        "sub": email,
        "aud": ENDPOINT,
        "iat": now,
        "exp": now + 60,
        "jti": uuid.uuid4().hex,
        **over,
    }
    typ = claims.pop("typ", machines.PERSON_ASSERTION_TYP)
    return pyjwt.encode(
        claims, load_pem_private_key(key, password=None), algorithm="ES256", headers={"typ": typ}
    )


def _member_exchange(bed: Bed, person: str, *, actor: str = "", **over: str) -> Any:
    form = {
        "grant_type": machines.TOKEN_EXCHANGE,
        "client_id": "helpdesk",
        "subject_token": person,
        "subject_token_type": machines.JWT_TOKEN_TYPE,
        "actor_token": actor or _assertion(bed.key),
        "actor_token_type": machines.JWT_TOKEN_TYPE,
        **over,
    }
    return TestClient(oauth_app()).post("/oauth/token", data=form)


def test_a_member_of_a_consented_group_gets_a_token_that_reads_as_them(
    bed: Bed, members: Members
) -> None:
    r = _member_exchange(bed, _person(bed.key, "Ada@Example.com"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["issued_token_type"] == machines.ACCESS_TOKEN_TYPE
    assert "refresh_token" not in body and "renewal_link" not in body
    claims = _decode(body["access_token"])
    assert (claims["sub"], claims["creator"], claims["act"]) == (
        "ada",
        "ada",
        {"sub": "sa:helpdesk"},
    )
    assert (claims["delegation_id"], claims["delegation_group"]) == (GROUP_CID, "support-team")
    # The opt-out id a member's opt-out revokes, beside the group consent's own.
    assert claims["parents"] == [GROUP_CID, consent.opt_out_id("acme", "helpdesk", "ada")]
    assert claims["ns_roles"] == {"support": "writer", "faq": "viewer"}
    assert members.asked == [("ada", ["ada", "user:ada"], "helpdesk")]
    assert bed.outcomes == ["member_issued"]
    [(event, kw)] = bed.audit
    assert event == "auth.delegation_token"
    assert (kw["subject"]["kind"], kw["subject"]["group"]) == ("admin_group", "support-team")


def test_the_token_never_outlives_the_group_consent(bed: Bed, members: Members) -> None:
    ends = datetime.now(UTC) + timedelta(seconds=90)
    members.consent = replace(members.consent, expires_at=ends)
    claims = _decode(_member_exchange(bed, _person(bed.key)).json()["access_token"])
    assert claims["exp"] <= int(ends.timestamp())


def test_an_unknown_address_a_non_member_and_an_opted_out_member_get_one_refusal(
    bed: Bed, members: Members
) -> None:
    members.opted.add("ada")
    answers = [
        _member_exchange(bed, _person(bed.key, "nobody@example.com")),
        _member_exchange(bed, _person(bed.key, "bob@example.com")),
        _member_exchange(bed, _person(bed.key, "ada@example.com")),
    ]
    assert {(a.status_code, a.json()["error"]) for a in answers} == {(400, "invalid_grant")}
    assert len({a.text for a in answers}) == 1, [a.text for a in answers]
    assert answers[0].json()["reason"] == "delegation_required"
    assert "consent_link" not in answers[0].json()
    assert bed.outcomes == ["person_unknown", "not_member", "opted_out"]
    assert bed.audit == []


def test_a_refusal_carries_a_consent_link_for_the_address_when_the_bot_sent_what_one_needs(
    bed: Bed, members: Members
) -> None:
    from urllib.parse import parse_qs, urlsplit

    r = _member_exchange(bed, _person(bed.key, "bob@example.com"), **_with_link())
    assert r.json()["reason"] == "delegation_required", r.text
    state = parse_qs(urlsplit(r.json()["consent_link"]).query)["state"][0]
    link = consent.read_link(state, now=datetime.now(UTC))
    assert (link.hint, link.bot, link.org) == ("bob@example.com", "helpdesk", "acme")


def test_a_person_whose_account_is_not_active_gets_the_same_refusal(
    bed: Bed, members: Members
) -> None:
    bed.inactive.add("ada")
    r = _member_exchange(bed, _person(bed.key))
    unknown = _member_exchange(bed, _person(bed.key, "nobody@example.com"))
    assert r.text == unknown.text and r.json()["reason"] == "delegation_required"


def test_each_person_assertion_is_spent_once(bed: Bed, members: Members) -> None:
    person = _person(bed.key)
    assert _member_exchange(bed, person).status_code == 200
    again = _member_exchange(bed, person)
    assert (again.status_code, again.json()["error"]) == (400, "invalid_grant")
    assert "used already" in again.json()["error_description"]


def test_until_every_replica_checks_group_tokens_the_exchange_spends_nothing(
    bed: Bed, members: Members
) -> None:
    members.gate = False
    person, actor = _person(bed.key), _assertion(bed.key)
    r = _member_exchange(bed, person, actor=actor)
    assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable")
    assert r.headers["Retry-After"] == "30"
    assert members.asked == [] and bed.audit == []
    # Neither assertion was spent: the bot sends both again once the fleet is ready.
    members.gate = True
    assert _member_exchange(bed, person, actor=actor).status_code == 200


def test_a_group_consent_binds_no_audience_and_refuses_one_alike_for_every_person(
    bed: Bed, members: Members
) -> None:
    person = _person(bed.key)
    answers = [
        _member_exchange(bed, person, aud_principal="group:eng"),
        _member_exchange(bed, _person(bed.key, "nobody@example.com"), aud_principal="public"),
    ]
    for a in answers:
        assert "a group consent binds no audience" in _refused(a, "invalid_target")
        assert a.json()["reason"] == "audience_not_permitted"
    assert len({a.text for a in answers}) == 1, [a.text for a in answers]
    # Before the person is looked up: no address was resolved, no group read.
    assert members.resolved == [] and members.asked == [] and bed.audit == []
    assert bed.outcomes == ["audience_not_permitted"] * 2
    # Refused before it was spent: sent again without one, it reads as the member, unbound.
    r = _member_exchange(bed, person)
    assert r.status_code == 200, r.text
    assert "aud_principal" not in r.json()
    assert "aud_principal" not in _decode(r.json()["access_token"])


def test_a_person_whose_own_consent_binds_audiences_is_never_read_for_through_a_group(
    bed: Bed, members: Members
) -> None:
    """Fails when a bot without `aud_principal` gets a group consent's token, unbound, for a
    person who consented to it only for one audience: every read would answer for them
    alone. The refusal comes before their groups are read, so a member and a non-member
    whose consents bind get one answer."""
    for name in ("ada", "bob"):
        members.bound[f"user:{name}"] = replace(
            bed.consent, person=name, consent_id=name * 8, audiences=("group:eng",)
        )
    answers = [
        _member_exchange(bed, _person(bed.key, "ada@example.com")),
        _member_exchange(bed, _person(bed.key, "bob@example.com")),
    ]
    for a in answers:
        _refused(a)
        assert a.json()["reason"] == "delegation_required"
    assert len({a.text for a in answers}) == 1, [a.text for a in answers]
    assert members.asked == [] and bed.audit == []
    assert bed.outcomes == ["audience_not_permitted"] * 2
    # The link it carries asks the person again for the audiences their consent binds.
    r = _member_exchange(bed, _person(bed.key), **_with_link())
    link = _state(r.json()["consent_link"])
    assert (link.hint, link.audiences) == ("ada@example.com", ("group:eng",))
    # A member whose own consent binds none still reads through the group consent.
    members.bound.clear()
    assert _member_exchange(bed, _person(bed.key)).status_code == 200


def test_a_bound_person_and_a_person_no_group_consent_covers_get_byte_identical_answers(
    bed: Bed, members: Members
) -> None:
    """Fails when the refusal of a member whose own consent binds audiences differs from
    the one a person outside every group gets: the bot would learn who its group consent
    covers from people who consented to it themselves. Only the metric tells them apart."""
    members.bound["user:ada"] = replace(bed.consent, audiences=("group:eng",))
    bound = _member_exchange(bed, _person(bed.key, "ada@example.com"))
    uncovered = _member_exchange(bed, _person(bed.key, "bob@example.com"))
    assert (bound.status_code, bound.json()["reason"]) == (400, "delegation_required")
    assert (bound.status_code, bound.content) == (uncovered.status_code, uncovered.content)
    assert bound.headers.items() == uncovered.headers.items()
    assert bed.outcomes == ["audience_not_permitted", "not_member"]
    assert members.asked == [("bob", ["bob", "user:bob"], "helpdesk")] and bed.audit == []


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("ClickHouse away"),
        BackendTimeoutError("past its deadline", statement_class="read", timeout_s=30),
        OverloadedError("every pooled connection busy"),
    ],
    ids=["failed", "timed_out", "shed"],
)
def test_a_binding_consent_that_cannot_be_read_answers_503_before_the_groups_are_read(
    bed: Bed, members: Members, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Fails when a person-assertion exchange whose read of the person's own binding
    consent fails goes on to read their groups or issues a group token: a consent it
    could not see may bind audiences that token would read past."""

    class Away:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            raise failure

    monkeypatch.setattr(consent, "binding_consent", _BINDING_CONSENT)
    monkeypatch.setattr(ch, "get_client", Away)
    r = _member_exchange(bed, _person(bed.key))
    assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable"), r.text
    assert "access_token" not in r.json()
    assert members.resolved == ["ada@example.com"] and members.asked == []
    assert bed.outcomes == ["unavailable"] and bed.audit == []


def test_a_member_whose_group_consent_tokens_are_revoked_gets_the_one_refusal(
    bed: Bed, members: Members, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the exchange mints a group-consent token the revocation list refuses on
    every request: for some 21 minutes after a person approves a consent that binds
    audiences, their opt-out id is revoked (`consent.approve`), even once that consent is
    revoked. The answer is the one a person no group consent covers gets, counted
    `inactive` once their coverage is read: `not_member` or `opted_out` before it, and
    `audience_not_permitted` while that consent binds audiences."""
    revoked = {consent.opt_out_id("acme", "helpdesk", p) for p in ("ada", "bob")}
    monkeypatch.setattr(revocation, "is_revoked", lambda key, **_: key in revoked)
    emails = ("ada@example.com", "bob@example.com")
    refused, uncovered = (_member_exchange(bed, _person(bed.key, e)) for e in emails)
    assert (refused.status_code, refused.json()["reason"]) == (400, "delegation_required")
    assert "access_token" not in refused.json()
    assert refused.content == uncovered.content
    assert bed.outcomes == ["inactive", "not_member"] and bed.audit == []
    members.opted.add("ada")
    opted = _member_exchange(bed, _person(bed.key))
    members.opted.clear()
    # While the consent that bound audiences is live, its own refusal comes first.
    members.bound["user:ada"] = replace(bed.consent, audiences=("group:eng",))
    bound = _member_exchange(bed, _person(bed.key))
    assert opted.content == bound.content == uncovered.content
    assert bed.outcomes[-2:] == ["opted_out", "audience_not_permitted"]


@pytest.mark.parametrize(
    "over",
    [
        {"typ": "JWT"},
        {"sub": "ada"},
        {"sub": "ada@@example.com"},
        {"sub": "@example.com"},
        {"sub": " ada@example.com"},
        {"sub": "a" * 320 + "@example.com"},
        {"iss": "other"},
        {"aud": "https://elsewhere.example.com/oauth/token"},
        {"exp": int(time.time()) + 3600},
    ],
)
def test_a_person_assertion_the_bot_did_not_make_for_this_endpoint_is_refused(
    bed: Bed, members: Members, over: dict[str, Any]
) -> None:
    r = _member_exchange(bed, _person(bed.key, **over))
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant"), r.text
    assert "reason" not in r.json()
    assert members.asked == [] and bed.outcomes == ["refused"]


def test_a_client_assertion_is_no_person_assertion(bed: Bed, members: Members) -> None:
    r = _member_exchange(bed, _assertion(bed.key))
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
    assert "loom-person+jwt" in r.json()["error_description"]


def test_a_person_assertion_signed_by_another_key_is_refused(bed: Bed, members: Members) -> None:
    other, _ = machines.generate_key()
    r = _member_exchange(bed, _person(other))
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
    assert members.asked == []


def test_groups_that_cannot_be_read_answer_unavailable_not_a_refusal(
    bed: Bed, members: Members
) -> None:
    members.groups_fail = True
    r = _member_exchange(bed, _person(bed.key))
    assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable")
    assert bed.audit == []
