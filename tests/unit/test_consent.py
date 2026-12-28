"""A person's consent to a bot reading as them (`server.auth.consent`): the signed link and
code, which no bearer check takes, who may approve a link, what the page offers, and the
consent store's rows, journal records and audit rows, in their order."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import pydantic
import pytest

from server.auth import (
    aliases,
    authz,
    consent,
    fail_closed,
    grant_claims,
    machines,
    reader_identity,
    revocation,
    tenancy,
)
from server.auth.jwt import AuthInfo, TokenError, sign_artifact, verify_token
from server.auth.reader_identity import ReaderIdentity
from server.core import ch, governance_journal
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    GovernanceOutboxUnavailable,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.api.models_delegation import DelegationConsentLinkInput, DelegationGrantInput
from server.operations.base import Role
from server.settings import settings
from tests.unit.claims_fake import MemoryClaims
from tests.unit.oauth_store_fake import MemoryOAuthStore
from tests.unit.principals import acting_as, principal
from tests.unit.schema_ddl import column_names

RETURN = "https://helpdesk.example.com/loom/callback"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def _now() -> datetime:
    return datetime.now(UTC)


def _iat() -> int:
    """A sign-in made just now, in unix seconds."""
    return int(_now().timestamp())


def _link(now: datetime | None = None, *, hint: str = "ada@example.com") -> str:
    state, _ = consent.link(
        "acme",
        "helpdesk",
        hint=hint,
        return_url=RETURN,
        client_state="s-1",
        code_challenge=CHALLENGE,
        now=now or _now(),
    )
    return state


async def _grant(
    org: str,
    bot: str,
    person: str,
    *,
    roles: list[tuple[str, str]],
    days: int,
    audiences: Sequence[str] = (),
) -> consent.Consent:
    """What an approval writes: the consent under the pair's claim, then its audit row."""
    seen = consent.Seen()
    await consent.record(org, bot, person, roles=roles, days=days, seen=seen, audiences=audiences)
    assert seen.landed and seen.consent is not None
    await consent.announce(seen.consent, renewed=seen.renewed)
    return seen.consent


def _key(c: consent.Consent) -> consent.ConsentKey:
    return consent.ConsentKey(c.bot, c.person, c.consent_id)


def _lists_its_namespaces_where_readers_scope_them(event: str, row: dict[str, Any]) -> None:
    """The audit row of a consent on `support` is filed under `-` and lists that
    namespace in the field its readers scope: one whose read of the org shows none of
    them is told their count."""
    assert (row["namespace"], row["subject"]["ns_roles"]) == ("-", [["support", "viewer"]])
    answered = json.loads(caller_audit_subject(event, json.dumps(row["subject"]), org=row["org"]))
    assert (answered["ns_roles"], answered["ns_roles_hidden"]) == ([], 1)


def _bot(**kw: Any) -> dict[str, Any]:
    return {
        "name": "helpdesk",
        "org": "acme",
        "ns_roles": [("support", "writer"), ("secret", "viewer"), ("faq", "viewer")],
        "delegation": "consented",
        "redirect_uris": [RETURN],
        **kw,
    }


class Store:
    """`loom.delegation_consents` read as FINAL reads it, and every step in its order:
    the writes, the journal records, the revocations and the audit rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.log: list[tuple[str, Any]] = []
        self.sent: list[tuple[str, dict[str, Any] | None, str]] = []
        self.fail_reads = False
        # Each read answers what the table held when it was sent, after letting another
        # task run, as a read races a write on another replica.
        self.slow_reads = False

    def _final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[str, ...], dict[str, Any]] = {}
        for r in self.rows:
            key = (r["org"], r["bot_id"], r["person_id"], r["consent_id"])
            if key not in newest or r["version"] > newest[key]["version"]:
                newest[key] = r
        return list(newest.values())

    async def query_all(
        self, sql: str, params: Any = None, *, settings: Any = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.sent.append((sql, settings, ch.current_query_tag()))
        if self.fail_reads:
            raise RuntimeError("ClickHouse away")
        answer = self._answer(params or {})
        if self.slow_reads:
            await asyncio.sleep(0)
        return answer

    def _answer(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        rows = [r for r in self._final() if r["org"] == p["org"]]
        if "cid" in p:  # by the whole key
            key = (p["bot"], p["person"], p["cid"])
            return [r for r in rows if (r["bot_id"], r["person_id"], r["consent_id"]) == key][:1]
        now = datetime.now(UTC).replace(tzinfo=None)
        if "person" not in p:  # a bot's unended consents
            until = now - timedelta(seconds=consent.TOKEN_TTL_MAX_S)
            unended = [
                r
                for r in rows
                if r["bot_id"] == p["bot"] and not r["revoked"] and r["expires_at"] > until
            ]
            return unended[: p.get("limit")]
        rows = [
            r
            for r in rows
            if (r["bot_id"], r["person_id"]) == (p["bot"], p["person"])
            and not r["revoked"]
            and r["expires_at"] > now
        ]
        return sorted(rows, key=lambda r: r["granted_at"], reverse=True)[:1]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        return {"v": max([r["version"] for r in self.rows] or [0]) + 1}

    async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any, **_k: Any) -> None:
        assert table == consent.TABLE
        self.rows += rows
        self.log.append(("write", rows[0]))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()

    async def record(changes: Any, *, pg_conn: Any = None) -> list[str]:
        changes = [changes] if isinstance(changes, governance_journal.Change) else changes
        s.log += [(c.effect, c) for c in changes]
        return [c.record_id for c in changes]

    async def emit(event: str, **kw: Any) -> str:
        s.log.append((event, kw))
        return ""

    async def revoke(token_id: str, **kw: Any) -> dict[str, Any]:
        s.log.append(("revocation", (token_id, kw)))
        return {}

    monkeypatch.setattr(ch, "get_client", lambda: s)
    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(consent.audit, "emit", emit)
    monkeypatch.setattr(consent.revocation, "revoke", revoke)
    return s


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)


@pytest.fixture(autouse=True)
def revoked(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The people revoked outright (`outright`) and the cutoffs of others (`cutoffs`, unix
    seconds), as the store reads them."""
    seen: dict[str, Any] = {"outright": set(), "cutoffs": {}}

    async def revoked_outright(subject: str) -> bool:
        return subject in seen["outright"]

    async def subjects_revoked(subjects: list[str], *, issued_at: int, org: str = "") -> bool:
        return any(issued_at < seen["cutoffs"].get(s, 0) for s in subjects)

    monkeypatch.setattr(revocation, "revoked_outright", revoked_outright)
    monkeypatch.setattr(revocation, "subjects_revoked", subjects_revoked)
    return seen


@pytest.fixture(autouse=True)
def _live_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every namespace a bot names is active."""

    async def live_roles(m: Any) -> list[tuple[str, str]]:
        return list(m["ns_roles"])

    monkeypatch.setattr(machines, "live_roles", live_roles)


# -- the link and the code ------------------------------------------------------------------


def test_a_link_reads_back_what_it_signs() -> None:
    now = _now()
    state, expires_at = consent.link(
        "acme",
        "helpdesk",
        hint="ada@example.com",
        return_url=RETURN,
        client_state="s-1",
        code_challenge=CHALLENGE,
        now=now,
    )
    link = consent.read_link(state, now=now)
    assert (link.org, link.bot, link.hint) == ("acme", "helpdesk", "ada@example.com")
    assert (link.return_url, link.client_state, link.code_challenge) == (RETURN, "s-1", CHALLENGE)
    assert link.expires_at == expires_at
    assert expires_at == datetime.fromtimestamp(
        int(now.timestamp()) + settings.auth_delegation_link_ttl_s, UTC
    )
    assert len(link.nonce) == 32 and consent.read_link(_link(), now=now).nonce != link.nonce


def test_a_link_past_its_expiry_records_nothing() -> None:
    old = _now() - timedelta(seconds=settings.auth_delegation_link_ttl_s + 120)
    with pytest.raises(consent.LinkExpired):
        consent.read_link(_link(old), now=_now())
    # A link read just past its expiry, within the signature's leeway, is expired too.
    fresh = _link()
    later = _now() + timedelta(seconds=settings.auth_delegation_link_ttl_s + 1)
    with pytest.raises(consent.LinkExpired):
        consent.read_link(fresh, now=later)


def _code() -> str:
    state = consent.read_link(_link(), now=_now())
    c = consent.Consent(
        org="acme",
        bot="helpdesk",
        person="ada",
        consent_id="c" * 32,
        roles=(("support", "viewer"),),
        granted_at=_now(),
        expires_at=_now() + timedelta(days=1),
        revoked=False,
    )
    return consent._code(c, state, _now())


@pytest.mark.parametrize("forged", ["signature", "audience", "code", "bearer", "junk"])
def test_a_state_not_signed_here_as_a_link_is_invalid(forged: str) -> None:
    state = _link()
    head, body, sig = state.split(".")
    other_aud = f"{settings.jwt_audience}#delegation-other"
    states = {
        "signature": f"{head}.{body}.{sig[::-1]}",
        "audience": sign_artifact({"sub": "sa:helpdesk"}, audience=other_aud, ttl_s=60),
        "code": _code(),
        "bearer": "eyJhbGciOiJIUzI1NiJ9.e30.x",
        "junk": "not a link",
    }
    with pytest.raises(consent.LinkInvalid):
        consent.read_link(states[forged], now=_now())


def test_no_bearer_check_takes_a_link_or_a_code() -> None:
    for artifact in (_link(), _code()):
        with pytest.raises(TokenError):
            verify_token(artifact)
    with pytest.raises(ValueError):
        sign_artifact({}, audience=settings.jwt_audience, ttl_s=60)


def test_the_redirect_keeps_the_return_urls_query_and_adds_the_bots_state() -> None:
    link = consent.read_link(_link(), now=_now())
    assert consent.redirect(link, {"code": "x"}) == f"{RETURN}?code=x&state=s-1"
    with_query = consent.LinkState(**{**link.__dict__, "return_url": f"{RETURN}?a=1"})
    assert consent.redirect(with_query, {"error": "access_denied"}) == (
        f"{RETURN}?a=1&error=access_denied&state=s-1"
    )


def test_the_page_url_is_the_issuers_unless_the_org_has_a_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oauth_issuer", "https://loom.example.com/")
    monkeypatch.setattr(settings, "org_host_suffix", "")
    origin = consent.page_origin("acme")
    assert consent.page_url(origin, "a.b c") == (
        "https://loom.example.com/oauth/delegate?state=a.b+c"
    )
    monkeypatch.setattr(settings, "oauth_issuer", "")
    monkeypatch.setattr(settings, "public_base_url", "https://public.example.com/")
    assert consent.page_origin("acme") == "https://public.example.com"
    # No address of its own: no origin, rather than a path no person can open.
    monkeypatch.setattr(settings, "public_base_url", "")
    assert consent.page_origin("acme") == ""
    # An org host this server serves: the link opens there, in the public URL's scheme,
    # so a sign-in through the org's own identity provider starts on its host.
    monkeypatch.setattr(settings, "public_base_url", "https://public.example.com/")
    monkeypatch.setattr(settings, "org_host_suffix", "orgs.example.com")
    monkeypatch.setattr(settings, "cell", "")
    assert consent.page_origin("acme") == "https://acme.orgs.example.com"
    assert consent.page_url(consent.page_origin("acme"), "s").startswith(
        "https://acme.orgs.example.com/oauth/delegate?"
    )


# -- who approves ---------------------------------------------------------------------------


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """ada's verified emails, and her alias's address that names her."""
    seen: dict[str, Any] = {"fail": False}

    async def resolve(org: str, subject: str, **_: Any) -> ReaderIdentity | None:
        if seen["fail"]:
            raise RuntimeError("directory away")
        emails = frozenset({"ada@example.com"}) if subject == "ada" else frozenset()
        return ReaderIdentity(subject=subject, emails=emails, domains=frozenset())

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return {"ada.alias@example.com": "ada"}.get(subject.lower(), subject)

    monkeypatch.setattr(reader_identity, "resolve_reader", resolve)
    monkeypatch.setattr(aliases, "canonical_subject", canonical)
    return seen


async def test_the_hint_names_the_person_by_email_alias_or_login(
    directory: dict[str, Any],
) -> None:
    assert await consent.hint_matches("acme", "ada", hint="ADA@example.com")
    assert await consent.hint_matches("acme", "x", hint="b@x.example", verified_email="B@x.example")
    assert await consent.hint_matches("acme", "ada", hint="ada.alias@example.com")
    assert await consent.hint_matches("acme", "ada", hint="ada")
    assert not await consent.hint_matches("acme", "ada", hint="bob@example.com")
    assert not await consent.hint_matches("acme", "ada", hint="  ")
    directory["fail"] = True
    with pytest.raises(consent.ConsentUnavailable):
        await consent.hint_matches("acme", "ada", hint="bob@example.com")


async def test_only_the_person_of_the_links_org_opens_it(
    directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    link = consent.read_link(_link(), now=_now())
    m = await consent.opened_by(
        link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), now=_now()
    )
    assert m["name"] == "helpdesk"
    with pytest.raises(consent.WrongAccount):
        await consent.opened_by(
            link, person="bob", org="acme", verified_email="", signed_in_at=_iat(), now=_now()
        )
    with pytest.raises(consent.WrongAccount):
        await consent.opened_by(
            link, person="ada", org="other", verified_email="", signed_in_at=_iat(), now=_now()
        )
    later = link.expires_at + timedelta(seconds=1)
    with pytest.raises(consent.LinkExpired):
        await consent.opened_by(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), now=later
        )
    monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    with pytest.raises(consent.DelegationDisabled):
        await consent.opened_by(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), now=_now()
        )


@pytest.mark.parametrize(
    "row", [None, _bot(delegation=""), _bot(org="other")], ids=["gone", "unflagged", "moved"]
)
async def test_a_bot_that_does_not_read_as_people_opens_nothing(
    row: dict[str, Any] | None, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=row))
    link = consent.read_link(_link(), now=_now())
    with pytest.raises(consent.BotNotConsented):
        await consent.opened_by(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), now=_now()
        )


async def test_a_link_whose_return_url_the_bot_dropped_is_refused_and_left_unspent(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a replace that drops a redirect URI leaves the links naming it out
    approving, so the code and the bot's state go to a URI the bot no longer registers."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    moved = _bot(redirect_uris=["https://helpdesk.example.com/elsewhere"])
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=moved))
    shown = AsyncMock(return_value=[("support", "viewer")])
    link = consent.read_link(_link(), now=_now())
    with pytest.raises(consent.BotNotConsented, match="return URL"):
        await consent.approve(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
        )
    assert store.rows == [] and not shown.await_count
    # The link was not spent: once the bot registers the URI again, it approves.
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    await consent.approve(
        link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
    )
    assert len(store.rows) == 1


# -- what the page offers -------------------------------------------------------------------


# ada's own grants: none on `secret`, which an org admin's reach would show her.
_OWN = {"support": "viewer", "faq": "admin"}


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """The gate's answer for a token: an org admin's reach admits every namespace, any
    other token only what ada's own grants reach."""
    seen = {"unreadable": False}

    async def admits(
        self: authz.CachedGate, auth: AuthInfo, ns: str, role: Role, **_: bool
    ) -> bool:
        if seen["unreadable"]:
            fail_closed.note_unreadable()
            return False
        if auth.has_role(Role.ORG_ADMIN):
            return True
        held = _OWN.get(ns)
        return held is not None and Role[held.upper()] >= role

    monkeypatch.setattr(authz.CachedGate, "_verdict", admits)
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock())
    return seen


@pytest.mark.parametrize("role", ["writer", "org_admin"])
async def test_the_offer_is_what_the_person_reads_themself_at_the_lower_role(
    role: str, gate: dict[str, bool]
) -> None:
    """Fails when the page offers a namespace the bot reaches and the person cannot read
    through their own grants (`secret`), as the org-wide view offered it to an org admin,
    or a role above the person's own (`support` at writer)."""
    ada = principal(role, subject="ada", service_account=False)
    assert await consent.offered(_bot(), ada) == [("support", "viewer"), ("faq", "viewer")]
    wider = _bot(ns_roles=[("support", "admin"), ("secret", "admin"), ("faq", "admin")])
    assert await consent.offered(wider, ada) == [("support", "viewer"), ("faq", "admin")]
    read_only = await consent.offered(_bot(ns_roles=[("faq", "admin")], read_only=True), ada)
    assert read_only == [("faq", "viewer")]


async def test_an_offer_whose_reads_fail_is_unavailable(
    gate: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a grant read that failed leaves a namespace out of the page silently."""
    ada = principal("writer", subject="ada", service_account=False)
    gate["unreadable"] = True
    with pytest.raises(consent.ConsentUnavailable):
        await consent.offered(_bot(), ada)
    gate["unreadable"] = False
    monkeypatch.setattr(machines, "live_roles", AsyncMock(side_effect=RuntimeError("away")))
    with pytest.raises(consent.ConsentUnavailable):
        await consent.offered(_bot(), ada)


# -- the store ------------------------------------------------------------------------------


async def test_every_version_is_a_whole_row(store: Store) -> None:
    """A consent's row carries every column of the table, so FINAL never serves a column's
    default over what an earlier version held."""
    await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    assert sorted(store.rows[0]) == sorted(column_names("delegation_consents"))


async def test_a_grant_writes_its_row_then_its_widening_record_then_its_audit_row(
    store: Store,
) -> None:
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    assert [step for step, _ in store.log] == ["write", "widening", "auth.delegation_granted"]
    row = store.log[0][1]
    assert (row["bot_id"], row["person_id"]) == ("helpdesk", "ada")
    assert row["ns_roles"] == [("support", "viewer")] and row["revoked"] == 0
    record = store.log[1][1]
    assert record.kind == "delegation_consents" and record.org == "acme"
    audited = store.log[2][1]["subject"]
    assert audited["consent_id"] == c.consent_id and audited["renewed"] is False
    assert audited["audiences"] == []
    assert c.expires_at - c.granted_at == timedelta(days=90)
    _lists_its_namespaces_where_readers_scope_them("auth.delegation_granted", store.log[2][1])


async def test_a_grant_bound_to_audiences_audits_them(store: Store) -> None:
    bound = ["everyone", "group:eng"]
    await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90, audiences=bound)
    assert store.log[-1][0] == "auth.delegation_granted"
    assert store.log[-1][1]["subject"]["audiences"] == bound


async def test_a_second_grant_keeps_the_consent_id_at_a_higher_version(store: Store) -> None:
    first = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    second = await _grant("acme", "helpdesk", "ada", roles=[("faq", "viewer")], days=90)
    assert second.consent_id == first.consent_id
    v1, v2 = (r["version"] for r in store.rows)
    assert v2 > v1
    assert store.log[-1][1]["subject"]["renewed"] is True
    # The renewal drops a namespace: it restricts before its write, and widens after.
    effects = [step for step, _ in store.log[3:]]
    assert effects == ["restrictive", "write", "widening", "auth.delegation_granted"]


async def test_a_grant_whose_widening_record_fails_keeps_its_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(changes: Any, *, pg_conn: Any = None) -> list[str]:
        raise GovernanceOutboxUnavailable()

    monkeypatch.setattr(governance_journal, "record", refuse)
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    assert [r["consent_id"] for r in store.rows] == [c.consent_id]


async def test_a_revoke_ends_the_tokens_then_records_then_writes_its_tombstone(
    store: Store,
) -> None:
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    del store.log[:]
    await consent.revoke("acme", _key(c), by="admin", reason="test")
    steps = [step for step, _ in store.log]
    assert steps == ["revocation", "restrictive", "write", "auth.delegation_revoked"]
    _lists_its_namespaces_where_readers_scope_them("auth.delegation_revoked", store.log[3][1])
    token_id, kw = store.log[0][1]
    assert token_id == c.consent_id
    assert kw["expires_at"] == c.expires_at + timedelta(seconds=consent.TOKEN_TTL_MAX_S)
    tombstone = store.log[2][1]
    assert (tombstone["revoked"], tombstone["revoked_by"], tombstone["person_id"]) == (
        1,
        "admin",
        "ada",
    )
    del store.log[:]
    await consent.revoke("acme", _key(c), by="admin", reason="again")
    assert store.log == []


async def test_a_revoke_whose_record_fails_leaves_the_revocation_and_no_tombstone(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)

    async def refuse(changes: Any, *, pg_conn: Any = None) -> list[str]:
        raise GovernanceOutboxUnavailable()

    monkeypatch.setattr(governance_journal, "record", refuse)
    del store.log[:]
    with pytest.raises(GovernanceOutboxUnavailable):
        await consent.revoke("acme", _key(c), by="admin", reason="test")
    assert [step for step, _ in store.log] == ["revocation"]
    assert len(store.rows) == 1


async def test_two_approvals_at_once_write_versions_of_one_consent(store: Store) -> None:
    """Fails when two approvals of one person for one bot each read no live consent and
    each start one: `live` answers only the newer, so the other stays live, unrenewed and
    unrevoked, until it expires."""
    store.slow_reads = True
    first, second = await asyncio.gather(
        *(
            _grant("acme", "helpdesk", "ada", roles=[(ns, "viewer")], days=90)
            for ns in ("support", "faq")
        )
    )
    assert first.consent_id == second.consent_id
    assert {r["consent_id"] for r in store.rows} == {first.consent_id}


async def test_a_renewal_beside_a_revoke_never_writes_the_consent_live_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a renewal that read the live consent writes its version after a revoke's
    tombstone: the consent would be live again under an id whose revocation lapses."""
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    read = store.query_all
    revoking: list[asyncio.Task[None]] = []

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        answer = await read(sql, params, **kw)
        if not revoking and "person" in (params or {}):  # the renewal's read
            revoke = consent.revoke("acme", _key(c), by="admin", reason="test")
            revoking.append(asyncio.create_task(revoke))
            await asyncio.wait(revoking, timeout=0.1)  # it lands here unless it waits its turn
        return answer

    monkeypatch.setattr(store, "query_all", query_all)
    await _grant("acme", "helpdesk", "ada", roles=[("faq", "viewer")], days=90)
    await revoking[0]
    newest = await consent._by_key("acme", _key(c))
    assert newest is not None and newest.revoked and newest.namespaces == ("faq",)


async def test_one_persons_consents_to_a_bot_are_revoked_one_after_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two consents of one person to one bot are revoked at once: each revoke
    holds the pair's claim, so the second waits out the first, and a slow first leaves
    it refused. A person holds two once they approve again within `TOKEN_TTL_MAX_S` of an
    expiry."""
    running: dict[tuple[str, str], int] = {}
    overlapped: list[tuple[str, str]] = []
    done: list[str] = []

    async def revoke(org: str, key: consent.ConsentKey, *, by: str, reason: str) -> None:
        pair = (key.bot, key.person)
        running[pair] = running.get(pair, 0) + 1
        if running[pair] > 1:
            overlapped.append(pair)
        await asyncio.sleep(0.01)
        running[pair] -= 1
        done.append(key.consent_id)

    monkeypatch.setattr(consent, "revoke", revoke)
    keys = [
        consent.ConsentKey("helpdesk", "ada", "expired"),
        consent.ConsentKey("helpdesk", "ada", "renewed"),
        consent.ConsentKey("helpdesk", "bob", "bobs"),
    ]
    await consent.revoke_each("acme", keys, by="ops", reason="bot disabled")
    assert overlapped == [] and sorted(done) == ["bobs", "expired", "renewed"]
    assert done.index("expired") < done.index("renewed")


def _failing_revoke(fails: set[str], started: list[str]) -> Callable[..., Awaitable[None]]:
    """A revoke that records each consent it starts and fails for those in `fails`."""

    async def revoke(org: str, key: consent.ConsentKey, *, by: str, reason: str) -> None:
        started.append(key.consent_id)
        if key.consent_id in fails:
            raise consent.ConsentUnavailable(f"{key.consent_id} not revoked", retryable=True)

    return revoke


async def test_a_failed_revoke_starts_none_of_that_persons_later_consents_to_the_bot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a person's later consent to a bot is revoked once an earlier one of
    theirs failed, or when that failure stops another person's: the pair's revokes go in
    turn, and a rerun revokes the rest."""
    started: list[str] = []
    monkeypatch.setattr(consent, "revoke", _failing_revoke({"expired"}, started))
    keys = [
        consent.ConsentKey("helpdesk", "ada", "expired"),
        consent.ConsentKey("helpdesk", "bob", "bobs"),
        consent.ConsentKey("helpdesk", "ada", "renewed"),
    ]
    with pytest.raises(consent.ConsentUnavailable, match="expired"):
        await consent.revoke_each("acme", keys, by="ops", reason="bot disabled")
    assert sorted(started) == ["bobs", "expired"]


async def test_the_failure_raised_is_the_first_failed_pairs_in_the_order_of_their_first_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the failure raised is other than that of the first pair that failed,
    the pairs taken in the order of their first key: for [A1, B1, A2] whose B1 and A2
    fail, A2's, though B1 comes first among the keys."""
    started: list[str] = []
    monkeypatch.setattr(consent, "revoke", _failing_revoke({"bobs", "renewed"}, started))
    keys = [
        consent.ConsentKey("helpdesk", "ada", "expired"),
        consent.ConsentKey("helpdesk", "bob", "bobs"),
        consent.ConsentKey("helpdesk", "ada", "renewed"),
    ]
    with pytest.raises(consent.ConsentUnavailable, match="renewed"):
        await consent.revoke_each("acme", keys, by="ops", reason="bot disabled")
    assert sorted(started) == ["bobs", "expired", "renewed"]


async def test_a_failed_revoke_lets_the_others_end_with_their_audit_rows(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one revoke's failure cancels the others: one cancelled with its
    tombstone in flight lands it without its audit row, which no rerun writes, since the
    rerun finds the consent revoked."""
    ada = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    bob = await _grant("acme", "helpdesk", "bob", roles=[("support", "viewer")], days=90)
    insert = store.insert

    async def slow_insert(table: str, rows: list[dict[str, Any]], *a: Any, **k: Any) -> None:
        await asyncio.sleep(0.2)  # ada's tombstone, in flight when bob's revoke fails
        await insert(table, rows, *a, **k)

    async def revoke_tokens(token_id: str, **kw: Any) -> dict[str, Any]:
        if token_id == bob.consent_id:
            raise RuntimeError("the revocation list is away")
        return {}

    monkeypatch.setattr(store, "insert", slow_insert)
    monkeypatch.setattr(consent.revocation, "revoke", revoke_tokens)
    del store.log[:]
    with pytest.raises(consent.ConsentUnavailable):
        await consent.revoke_each("acme", [_key(ada), _key(bob)], by="ops", reason="test")
    audited = [kw["subject"] for step, kw in store.log if step == "auth.delegation_revoked"]
    assert [a["consent_id"] for a in audited] == [ada.consent_id]
    ended = await consent._by_key("acme", _key(ada))
    assert ended is not None and ended.revoked


async def test_revokes_that_fail_raise_the_first_once_all_ended_and_log_their_count(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when two failing revokes raise other than the first one's failure in the order
    of the keys, raise before both ended, or log no count of them."""
    ada = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    bob = await _grant("acme", "helpdesk", "bob", roles=[("support", "viewer")], days=90)
    ended: list[str] = []

    async def revoke_tokens(token_id: str, **kw: Any) -> dict[str, Any]:
        if token_id == ada.consent_id:
            await asyncio.sleep(0.1)  # ada's fails after bob's
        ended.append(token_id)
        raise RuntimeError(f"the revocation list is away for {token_id}")

    monkeypatch.setattr(consent.revocation, "revoke", revoke_tokens)
    with caplog.at_level(logging.WARNING, logger=consent.log.name):
        with pytest.raises(consent.ConsentUnavailable) as raised:
            await consent.revoke_each("acme", [_key(ada), _key(bob)], by="ops", reason="test")
    assert ada.consent_id in str(raised.value.__cause__)
    assert ended == [bob.consent_id, ada.consent_id]
    assert "2 revokes failed; the first is raised" in caplog.text
    assert not any(r["revoked"] for r in store.rows)


async def test_a_bot_s_consents_are_revoked_while_a_token_minted_under_one_may_live(
    store: Store,
) -> None:
    """Fails when ending a bot's consents skips one that expired a moment ago, whose tokens
    may outlive it by `TOKEN_TTL_MAX_S`, or touches another bot's."""
    people = ("ada", "bob", "cy", "dee")
    given = {
        p: await _grant("acme", "helpdesk", p, roles=[("support", "viewer")], days=90)
        for p in people
    }
    other = await _grant("acme", "triage", "ada", roles=[("support", "viewer")], days=90)
    now = datetime.now(UTC).replace(tzinfo=None)
    for person, ago in (("cy", timedelta(minutes=1)), ("dee", timedelta(hours=1))):
        next(r for r in store.rows if r["person_id"] == person)["expires_at"] = now - ago
    assert sorted(await consent.unended("acme", "helpdesk")) == sorted(
        _key(given[p]) for p in ("ada", "bob", "cy")
    )
    # Whether there is one reads one, not every id.
    assert len(await consent.unended("acme", "helpdesk", limit=1)) == 1
    assert store.sent[-1][0].rstrip().endswith("LIMIT {limit:UInt32}")
    del store.log[:]
    await consent.revoke_bot("acme", "helpdesk", by="ops", reason="bot disabled")
    revoked = {kw[0] for step, kw in store.log if step == "revocation"}
    assert revoked == {given[p].consent_id for p in ("ada", "bob", "cy")}
    assert await consent.unended("acme", "helpdesk") == []
    assert await consent.unended("acme", "triage") == [_key(other)]


async def test_a_consent_read_by_its_key_answers_revoked_and_expired_ones(
    store: Store,
) -> None:
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=1)
    await consent.revoke("acme", _key(c), by="admin", reason="test")
    found = await consent._by_key("acme", _key(c))
    assert found is not None and found.revoked and found.bot == "helpdesk"
    assert await consent.live("acme", "helpdesk", "ada") is None
    store.rows[-1]["expires_at"] = datetime(2020, 1, 1)
    store.rows[-1]["revoked"] = 0
    expired = await consent._by_key("acme", _key(c))
    assert expired is not None and not expired.revoked
    assert await consent._by_key("other", _key(c)) is None
    assert await consent._by_key("acme", _key(c)._replace(person="bob")) is None


async def test_every_read_is_a_tagged_decision_statement(
    store: Store,
) -> None:
    await consent.live("acme", "helpdesk", "ada")
    await consent._by_key("acme", consent.ConsentKey("helpdesk", "ada", "c" * 32))
    await consent.unended("acme", "helpdesk")
    tags = [tag for _, _, tag in store.sent]
    assert tags == [
        "delegation.consent_live",
        "delegation.consent_by_key",
        "delegation.consents_of_bot",
    ]
    for sql, sent, _ in store.sent:
        assert sent == ch.decision_settings() and "FINAL" in sql
        # Each reads a prefix of the sort key (org, bot_id, person_id, consent_id).
        assert "org = {org:String} AND bot_id = {bot:String}" in sql
    assert "person_id = {person:String}" in store.sent[1][0]
    assert "consent_id = {cid:String}" in store.sent[1][0]
    # A person's consent by default; a group consent's id only when the caller asks for it.
    assert "kind = 'person'" in store.sent[0][0]
    assert "kind IN {kinds:Array(String)}" in store.sent[1][0]


async def test_a_read_that_fails_is_unavailable(store: Store) -> None:
    store.fail_reads = True
    with pytest.raises(consent.ConsentUnavailable) as raised:
        await consent.live("acme", "helpdesk", "ada")
    assert isinstance(raised.value, BackendUnavailableError)


# -- the approval ---------------------------------------------------------------------------


async def test_an_approval_checks_once_then_spends_the_link_once_and_answers_a_code(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    bot = AsyncMock(return_value=_bot())
    monkeypatch.setattr(machines, "get", bot)
    asked: list[str] = []

    async def shown(m: machines.Machine) -> list[tuple[str, str]]:
        asked.append(m["name"])
        return [("support", "viewer")]

    link = consent.read_link(_link(), now=_now())
    c, url = await consent.approve(
        link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
    )
    assert c.namespaces == ("support",) and url.startswith(f"{RETURN}?code=")
    assert url.endswith("&state=s-1")
    # The bot is read by the checks, and again under its claim, and what was shown is
    # asked for the bot the checks read.
    assert asked == ["helpdesk"] and bot.await_count == 2
    with pytest.raises(consent.LinkSpent):
        await consent.approve(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
        )
    assert len(store.rows) == 1
    # Another person is refused before anything is shown or the link spent.
    fresh = consent.read_link(_link(), now=_now())
    asked.clear()
    with pytest.raises(consent.WrongAccount):
        await consent.approve(
            fresh, person="bob", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
        )
    assert asked == [] and len(store.rows) == 1
    await consent.approve(
        fresh, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
    )
    assert len(store.rows) == 2


@pytest.mark.parametrize(
    "changed",
    [None, _bot(delegation=""), _bot(org="other")],
    ids=["disabled", "delegation-cleared", "moved"],
)
async def test_an_approval_reads_the_bot_again_under_its_claim(
    changed: dict[str, Any] | None,
    store: Store,
    directory: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an approval records a consent for a bot a disable, a replace that cleared
    its delegation or a move changed after the page was shown: the consent would apply to
    a delegation turned on later, which the person never saw."""
    from contextlib import asynccontextmanager

    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    rows = [_bot()]
    monkeypatch.setattr(machines, "get", AsyncMock(side_effect=lambda *_a, **_k: rows[-1]))
    claimed: list[str] = []

    @asynccontextmanager
    async def bot_change(name: str) -> Any:
        claimed.append(name)
        try:
            yield
        finally:
            claimed.append("released")

    monkeypatch.setattr(consent, "bot_change", bot_change)

    async def shown(m: machines.Machine) -> list[tuple[str, str]]:
        rows.append(changed)  # the save or disable lands while the page is open
        return [("support", "viewer")]

    link = consent.read_link(_link(), now=_now())
    with pytest.raises(consent.BotNotConsented):
        await consent.approve(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
        )
    assert claimed == ["helpdesk", "released"] and store.rows == []
    # Nothing was spent: once the bot reads as people again, the link approves.
    rows.append(_bot())
    c, _ = await consent.approve(
        link,
        person="ada",
        org="acme",
        verified_email="",
        signed_in_at=_iat(),
        shown=AsyncMock(return_value=[("faq", "viewer")]),
    )
    assert c.namespaces == ("faq",)


async def test_an_approval_spends_nothing_while_no_code_can_be_signed(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval spends the link and records the consent before it knows a
    code can be signed: the person would be told nothing was recorded, and the link they
    would retry with is spent."""
    from server.auth import keyring, oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    link = consent.read_link(_link(), now=_now())
    signing_key = keyring.signing_key
    stale = BackendUnavailableError("the signing keyring is stale; retry shortly")
    monkeypatch.setattr(keyring, "signing_key", Mock(side_effect=stale))
    shown = AsyncMock(return_value=[("support", "viewer")])
    approval = {"person": "ada", "org": "acme", "verified_email": "", "shown": shown}
    with pytest.raises(BackendUnavailableError) as raised:
        await consent.approve(link, signed_in_at=_iat(), **approval)
    assert not isinstance(raised.value, consent.BotNotTold) and store.rows == []
    monkeypatch.setattr(keyring, "signing_key", signing_key)
    _, url = await consent.approve(link, signed_in_at=_iat(), **approval)
    assert url.startswith(f"{RETURN}?code=")


async def test_an_approval_whose_code_is_not_signed_says_it_was_recorded(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a code that cannot be signed once the consent is recorded answers as a
    store failure: the person would read "not recorded" for a consent in force."""
    from server.auth import keyring, oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    signing_key = keyring.signing_key
    calls: list[int] = []

    def once_then_stale() -> Any:
        calls.append(1)
        if len(calls) > 1:  # the keyring went stale between the check and the code
            raise BackendUnavailableError("the signing keyring is stale; retry shortly")
        return signing_key()

    link = consent.read_link(_link(), now=_now())
    monkeypatch.setattr(keyring, "signing_key", once_then_stale)
    shown = AsyncMock(return_value=[("support", "viewer")])
    approval = {"person": "ada", "org": "acme", "verified_email": "", "shown": shown}
    with pytest.raises(consent.BotNotTold) as raised:
        await consent.approve(link, signed_in_at=_iat(), **approval)
    detail = raised.value.to_detail()
    assert raised.value.status_code == 503 and "was recorded" in str(raised.value)
    assert detail["reason"] == "bot_not_told" and detail["retryable"] is False
    # A resend cannot pass, so no retry hint beside `retryable: false`.
    assert "retry_after_s" not in detail and raised.value.headers() is None
    assert len(store.rows) == 1
    monkeypatch.setattr(keyring, "signing_key", signing_key)
    with pytest.raises(consent.LinkSpent):  # the link is spent: the bot sends a new one
        await consent.approve(link, signed_in_at=_iat(), **approval)


async def test_a_deny_reads_the_bot_and_spends_the_link_under_its_claim(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when Deny reads the bot outside its claim: a replace that drops the link's
    return URL between the read and the spend would still get the person's answer."""
    from contextlib import asynccontextmanager

    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    events: list[str] = []
    use_once = oauth.store.use_once

    async def spend(key: str, until: int) -> bool:
        events.append("spend")
        return await use_once(key, until)

    @asynccontextmanager
    async def bot_change(name: str) -> Any:
        events.append(f"claim {name}")
        try:
            yield
        finally:
            events.append("released")

    monkeypatch.setattr(oauth.store, "use_once", spend)
    monkeypatch.setattr(consent, "bot_change", bot_change)
    url = await consent.deny(consent.read_link(_link(), now=_now()))
    assert "error=access_denied" in url
    assert events == ["claim helpdesk", "spend", "released"] and store.rows == []


async def test_an_approval_not_recorded_after_its_link_is_spent_is_not_retryable(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a consent that cannot be recorded once the link is spent answers a
    retryable 503: the resend it invites can only find the link spent."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    link = consent.read_link(_link(), now=_now())
    shown = AsyncMock(return_value=[("support", "viewer")])
    approval = {"person": "ada", "org": "acme", "verified_email": "", "shown": shown}
    store.fail_reads = True  # the consent's own read, past the spend
    with pytest.raises(consent.LinkSpentUnrecorded) as raised:
        await consent.approve(link, signed_in_at=_iat(), **approval)
    detail = raised.value.to_detail()
    assert raised.value.status_code == 503 and "new link" in str(raised.value)
    assert detail["reason"] == "not_recorded" and detail["retryable"] is False
    assert detail["outcome_unknown"] is False  # no write was sent
    assert "retry_after_s" not in detail and raised.value.headers() is None
    assert store.rows == []
    store.fail_reads = False
    with pytest.raises(consent.LinkSpent):
        await consent.approve(link, signed_in_at=_iat(), **approval)


def _bound_link(*audiences: str) -> consent.LinkState:
    state, _ = consent.link(
        "acme",
        "helpdesk",
        hint="ada@example.com",
        return_url=RETURN,
        client_state="s-1",
        code_challenge=CHALLENGE,
        now=_now(),
        audiences=audiences,
    )
    return consent.read_link(state, now=_now())


async def test_an_approval_bound_to_an_audience_ends_the_persons_group_tokens_first(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person's approval of a consent bound to an audience leaves the bot's
    group-consent tokens for them standing: each would read as them, unbound, until it
    expires. The revocation names the opt-out id of the subject a person assertion's
    exchange issues for, the directory's canonical one, outlives every token issued
    before the consent lands, counted from a time taken under the bot's claim, and lands
    before the link is spent. A consent bound to none revokes nothing."""
    from server.auth import oauth

    start, later = datetime.now(UTC), timedelta(0)
    monkeypatch.setattr(consent, "_now", lambda: start + later)
    claim = grant_claims.bot_change

    @contextlib.asynccontextmanager
    async def bot_change(name: str) -> AsyncIterator[None]:
        nonlocal later
        async with claim(name):
            later = timedelta(seconds=30)  # the page's reads and the claim's wait
            yield

    monkeypatch.setattr(consent, "bot_change", bot_change)

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    use_once = oauth.store.use_once

    async def spend(key: str, until: int) -> bool:
        store.log.append(("spend", key))
        return await use_once(key, until)

    monkeypatch.setattr(oauth.store, "use_once", spend)
    monkeypatch.setattr(settings, "jwt_leeway_seconds", 0)
    approval = {
        "org": "acme",
        "verified_email": "ada@example.com",
        "signed_in_at": _iat(),
        "shown": AsyncMock(return_value=[("support", "viewer")]),
    }
    await consent.approve(_bound_link("group:eng"), person="ada.alias@example.com", **approval)
    assert [step for step, _ in store.log][:3] == ["revocation", "spend", "write"]
    token_id, kw = store.log[0][1]
    assert token_id == consent.opt_out_id("acme", "helpdesk", "ada")
    assert (kw["reason"], kw["revoked_by"]) == ("delegation_bound", "ada")
    # Past every token's lifetime and the leeway at its cap, whatever this replica's is,
    # issued before the consent lands on a replica whose clock runs ahead.
    lifetime = consent.TOKEN_TTL_MAX_S + oauth.setting_cap("jwt_leeway_seconds")
    lands = grant_claims.TTL_S + revocation.CLOCK_SKEW_S
    assert kw["expires_at"] == start + later + timedelta(seconds=lifetime + lands)
    del store.log[:]
    await consent.approve(_bound_link(), person="ada", **approval)
    assert "revocation" not in [step for step, _ in store.log]


@pytest.mark.parametrize("unread", ["directory", "revocation"])
async def test_an_approval_whose_group_tokens_cannot_be_ended_spends_nothing(
    unread: str, store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval bound to an audience spends the link once the person's
    canonical subject could not be read or their group tokens could not be revoked: the
    person would be told to ask the bot for a new link, or the consent would land while
    those tokens still read as them unbound."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    away = AsyncMock(side_effect=RuntimeError(f"the {unread} is away"))
    target = (aliases, "canonical_subject") if unread == "directory" else (revocation, "revoke")
    held = getattr(*target)
    monkeypatch.setattr(*target, away)
    link = _bound_link("group:eng")
    approval = {
        "person": "ada",
        "org": "acme",
        "verified_email": "ada@example.com",
        "shown": AsyncMock(return_value=[("support", "viewer")]),
    }
    with pytest.raises(consent.ConsentUnavailable) as raised:
        await consent.approve(link, signed_in_at=_iat(), **approval)
    assert type(raised.value) is consent.ConsentUnavailable
    assert raised.value.to_detail()["retryable"] is True
    assert store.rows == [] and "revocation" not in [step for step, _ in store.log]
    monkeypatch.setattr(*target, held)
    _, url = await consent.approve(link, signed_in_at=_iat(), **approval)
    assert url.startswith(f"{RETURN}?code=") and len(store.rows) == 1


async def test_an_approval_that_does_not_land_still_ends_the_persons_group_tokens(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins the cost of revoking before the spend. An approval bound to an audience whose
    spend answers 503, and which the person does not send again, records no consent and
    leaves the link unspent, but its revocation stands: the exchange refuses the person
    while a replica's list holds it (`exchange_for_member`), and a group token a replica
    issued before its list carried the id answers 401 `revoked` on each request once it
    does."""
    from server.auth import claims, oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    use_once = oauth.store.use_once
    monkeypatch.setattr(oauth.store, "use_once", AsyncMock(side_effect=claims.Busy("away")))
    link = _bound_link("group:eng")
    approval = {
        "person": "ada",
        "org": "acme",
        "verified_email": "ada@example.com",
        "signed_in_at": _iat(),
        "shown": AsyncMock(return_value=[("support", "viewer")]),
    }
    with pytest.raises(consent.ConsentUnavailable):
        await consent.approve(link, **approval)
    [(token_id, _)] = [kw for step, kw in store.log if step == "revocation"]
    assert token_id == consent.opt_out_id("acme", "helpdesk", "ada") and store.rows == []
    # The group consent still covers ada, whose own consent never landed: a replica whose
    # revocation list does not carry the id yet issues her a group token, and each replica
    # refuses it once its own list does.
    group = consent.Consent(
        org="acme",
        bot="helpdesk",
        person="",
        consent_id="9" * 32,
        kind=consent.ADMIN_GROUP,
        group="eng",
        roles=(("support", "viewer"),),
        granted_at=_now(),
        expires_at=_now() + timedelta(days=1),
        revoked=False,
        granted_by="lead@example.com",
    )
    issued = await consent._mint(_bot(), group, {"support": "viewer"}, _iat(), member="ada")
    assert verify_token(issued["access_token"]).delegation_group == "eng"
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({token_id}))
    with pytest.raises(TokenError) as refused:
        verify_token(issued["access_token"])
    assert refused.value.reason == "revoked"
    # The link was not spent: sent again, the approval lands.
    monkeypatch.setattr(oauth.store, "use_once", use_once)
    _, url = await consent.approve(link, **approval)
    assert url.startswith(f"{RETURN}?code=") and len(store.rows) == 1


def _two_claims(monkeypatch: pytest.MonkeyPatch) -> MemoryClaims:
    """The bot's claim and the consent's, in memory, for a test that reads what is held."""
    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    return claims


_HELD = {'bot:"helpdesk"', 'consent:["acme", "helpdesk", "ada"]'}


def _slow_insert(
    store: Store, claims: MemoryClaims, *, fails: bool = False
) -> tuple[Callable[..., Awaitable[None]], list[set[str]]]:
    """An insert that answers 0.5 s after it is sent, past a 0.1 s bound, and the claims
    held as it answers. With `fails`, it answers with an error and writes nothing."""
    insert, held = store.insert, []

    async def slow(table: str, rows: list[dict[str, Any]], *a: Any, **k: Any) -> None:
        await asyncio.sleep(0.5)
        held.append(set(claims.held))
        if fails:
            raise RuntimeError("ClickHouse away")
        await insert(table, rows, *a, **k)

    return slow, held


async def test_an_approval_cut_off_once_its_consent_landed_sends_the_code(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a consent write cut off by the bot's claim lets the claims go before it
    lands (a disable that took the bot's claim then would read no consent to revoke, and
    the consent would land live under the disabled bot), lands without its widening record
    or its audit row, or answers the person as though it may not have been recorded."""
    from server.auth import oauth

    claims = _two_claims(monkeypatch)
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    monkeypatch.setattr(grant_claims, "CHANGE_S", 0.1)
    slow, held_while_landing = _slow_insert(store, claims)
    monkeypatch.setattr(store, "insert", slow)
    journal, held_while_recording = governance_journal.record, []

    async def record(changes: Any, *, pg_conn: Any = None) -> list[str]:
        held_while_recording.append(set(claims.held))
        return await journal(changes, pg_conn=pg_conn)

    monkeypatch.setattr(governance_journal, "record", record)
    link = consent.read_link(_link(), now=_now())
    shown = AsyncMock(return_value=[("support", "viewer")])
    approval = {"person": "ada", "org": "acme", "verified_email": "", "shown": shown}
    c, url = await consent.approve(link, signed_in_at=_iat(), **approval)
    assert "code=" in url and [r["consent_id"] for r in store.rows] == [c.consent_id]
    steps = [step for step, _ in store.log]
    assert steps == ["write", "widening", "auth.delegation_granted"]
    # The write and its widening record ran to their end under both claims, which were
    # let go only after both.
    assert held_while_landing == [_HELD] and held_while_recording == [_HELD]
    assert claims.held == set()
    with pytest.raises(consent.LinkSpent):
        await consent.approve(link, signed_in_at=_iat(), **approval)


async def test_an_approval_cut_off_whose_consent_write_fails_is_not_retryable(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the bot's claim, cut off at its time bound while the consent is written,
    answers its retryable 503 past the approval's handler: the link is spent by then, so
    the resend it invites can only find the link spent."""
    from server.auth import oauth

    claims = _two_claims(monkeypatch)
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    monkeypatch.setattr(grant_claims, "CHANGE_S", 0.1)
    slow, held_while_failing = _slow_insert(store, claims, fails=True)
    monkeypatch.setattr(store, "insert", slow)
    link = consent.read_link(_link(), now=_now())
    shown = AsyncMock(return_value=[("support", "viewer")])
    approval = {"person": "ada", "org": "acme", "verified_email": "", "shown": shown}
    with pytest.raises(consent.LinkSpentUnrecorded) as raised:
        await consent.approve(link, signed_in_at=_iat(), **approval)
    detail = raised.value.to_detail()
    assert detail["reason"] == "not_recorded" and detail["retryable"] is False
    assert detail["outcome_unknown"] is True
    assert "retry_after_s" not in detail and raised.value.headers() is None
    assert "may not have recorded" in str(raised.value)
    assert held_while_failing == [_HELD] and claims.held == set() and store.rows == []
    assert "auth.delegation_granted" not in [step for step, _ in store.log]
    with pytest.raises(consent.LinkSpent):
        await consent.approve(link, signed_in_at=_iat(), **approval)


async def test_a_revoke_cut_off_once_its_tombstone_landed_is_done_and_audited(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a tombstone cut off by the consent's claim lands without its audit row,
    or the revoke answers as though it failed."""
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    claims = _two_claims(monkeypatch)
    monkeypatch.setattr(grant_claims, "CHANGE_S", 0.1)
    slow, held_while_landing = _slow_insert(store, claims)
    monkeypatch.setattr(store, "insert", slow)
    del store.log[:]
    await consent.revoke("acme", _key(c), by="admin", reason="test")
    steps = [step for step, _ in store.log]
    assert steps == ["revocation", "restrictive", "write", "auth.delegation_revoked"]
    assert held_while_landing == [{'consent:["acme", "helpdesk", "ada"]'}]
    assert store.rows[-1]["revoked"] == 1 and claims.held == set()


def _insert_in_flight(store: Store) -> tuple[Callable[..., Awaitable[None]], asyncio.Event]:
    """An insert that sets the event once it is sent and answers 0.2 s later."""
    insert, sent = store.insert, asyncio.Event()

    async def slow(table: str, rows: list[dict[str, Any]], *a: Any, **k: Any) -> None:
        sent.set()
        await asyncio.sleep(0.2)
        await insert(table, rows, *a, **k)

    return slow, sent


async def test_a_revoke_cancelled_with_its_tombstone_in_flight_writes_its_audit_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revoke cancelled while its tombstone is written lands the tombstone
    without its audit row, which no rerun writes, since the rerun finds the consent
    revoked."""
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    slow, sent = _insert_in_flight(store)
    monkeypatch.setattr(store, "insert", slow)
    del store.log[:]
    revoking = asyncio.create_task(consent.revoke("acme", _key(c), by="admin", reason="test"))
    await sent.wait()
    revoking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await revoking
    steps = [step for step, _ in store.log]
    assert steps == ["revocation", "restrictive", "write", "auth.delegation_revoked"]
    audited = store.log[-1][1]
    assert audited["actor"] == "admin" and audited["subject"]["consent_id"] == c.consent_id
    assert store.rows[-1]["revoked"] == 1
    await consent.revoke("acme", _key(c), by="admin", reason="test")
    assert [step for step, _ in store.log].count("auth.delegation_revoked") == 1


async def test_an_approval_cancelled_with_its_consent_in_flight_writes_its_audit_row(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval cancelled while its consent is written lands the consent
    live with no audit row of its grant."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    slow, sent = _insert_in_flight(store)
    monkeypatch.setattr(store, "insert", slow)
    link = consent.read_link(_link(), now=_now())
    shown = AsyncMock(return_value=[("support", "viewer")])
    approval = {"person": "ada", "org": "acme", "verified_email": "", "shown": shown}
    approving = asyncio.create_task(consent.approve(link, signed_in_at=_iat(), **approval))
    await sent.wait()
    approving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await approving
    steps = [step for step, _ in store.log]
    assert steps == ["write", "widening", "auth.delegation_granted"]
    granted = store.log[-1][1]
    assert granted["actor"] == "ada"
    assert granted["subject"]["consent_id"] == store.rows[0]["consent_id"]
    assert await consent.live("acme", "helpdesk", "ada") is not None


async def test_a_consent_write_past_the_claims_end_leaves_them_to_expire(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a consent write still running at the claims' end lets them go: the
    write may yet commit, so no disable or revoke may read before it lands or stops, and
    the claims are left to expire by their TTL."""
    from server.auth import oauth

    claims = _two_claims(monkeypatch)
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    monkeypatch.setattr(grant_claims, "CHANGE_S", 0.1)
    # The claims end 0.3 s after they are taken: their TTL less two statements' bound.
    monkeypatch.setattr(grant_claims, "TTL_S", 2 * grant_claims._STATEMENT_S + 0.3)

    async def unanswered(*_a: Any, **_k: Any) -> None:
        await asyncio.Event().wait()  # sent, and never answered

    monkeypatch.setattr(store, "insert", unanswered)
    link = consent.read_link(_link(), now=_now())
    shown = AsyncMock(return_value=[("support", "viewer")])
    with pytest.raises(consent.LinkSpentUnrecorded) as raised:
        await consent.approve(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
        )
    assert raised.value.to_detail()["outcome_unknown"] is True
    assert claims.held == _HELD  # a claim told to expire stays held; a released one is gone


async def test_an_approval_sends_the_code_however_long_its_audit_row_takes(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the audit row is written under the bot's claim: a slow one would run
    the claim past its time bound and refuse an approval already recorded."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    monkeypatch.setattr(grant_claims, "CHANGE_S", 0.1)
    emit = consent.audit.emit

    async def slow_emit(event: str, **kw: Any) -> str:
        await asyncio.sleep(0.3)
        return await emit(event, **kw)

    monkeypatch.setattr(consent.audit, "emit", slow_emit)
    link = consent.read_link(_link(), now=_now())
    shown = AsyncMock(return_value=[("support", "viewer")])
    c, url = await consent.approve(
        link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
    )
    assert "code=" in url and len(store.rows) == 1
    assert [e for e, _ in store.log if e == "auth.delegation_granted"] == [
        "auth.delegation_granted"
    ]


async def test_an_approval_records_only_what_the_bot_still_holds(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval records a namespace a replace took from the bot since the
    page showed it."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    rows = [_bot()]
    monkeypatch.setattr(machines, "get", AsyncMock(side_effect=lambda *_a, **_k: rows[-1]))
    narrowed = _bot(ns_roles=[("support", "writer")])

    async def shown(m: machines.Machine) -> list[tuple[str, str]]:
        rows.append(narrowed)
        return [("support", "writer"), ("faq", "viewer")]

    link = consent.read_link(_link(), now=_now())
    c, _ = await consent.approve(
        link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
    )
    assert c.namespaces == ("support",)
    # None left: nothing is recorded and the link is left unspent.
    rows.append(_bot(ns_roles=[("other", "viewer")]))
    fresh = consent.read_link(_link(), now=_now())
    with pytest.raises(consent.NothingOffered):
        await consent.approve(
            fresh,
            person="ada",
            org="acme",
            verified_email="",
            signed_in_at=_iat(),
            shown=AsyncMock(return_value=[("faq", "viewer")]),
        )
    assert len(store.rows) == 1
    rows.append(_bot())
    await consent.approve(
        fresh,
        person="ada",
        org="acme",
        verified_email="",
        signed_in_at=_iat(),
        shown=AsyncMock(return_value=[("faq", "viewer")]),
    )
    assert len(store.rows) == 2


async def test_an_approval_records_each_namespace_at_the_role_shown(
    store: Store, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a consent keeps the namespaces alone: the record would not say which
    role the person approved on each, and a later replace of the bot could not be told
    apart from what the page showed."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    shown = AsyncMock(return_value=[("support", "writer"), ("faq", "viewer")])
    link = consent.read_link(_link(), now=_now())
    c, _ = await consent.approve(
        link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), shown=shown
    )
    assert c.roles == (("support", "writer"), ("faq", "viewer"))
    assert store.rows[0]["ns_roles"] == [("support", "writer"), ("faq", "viewer")]
    found = await consent.live("acme", "helpdesk", "ada")
    assert found is not None and found.roles == c.roles


@pytest.mark.parametrize("how", ["outright", "cutoff"])
async def test_a_revoked_person_opens_no_link(
    how: str,
    revoked: dict[str, Any],
    directory: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a person revoked outright, or whose sign-in predates a cutoff of theirs,
    approves a bot: their sign-in no longer stands for them."""
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    link = consent.read_link(_link(), now=_now())
    signed_in = _iat() - 60
    if how == "outright":
        revoked["outright"].add("ada")
    else:
        revoked["cutoffs"]["ada"] = signed_in + 1
    with pytest.raises(consent.SignInRevoked):
        await consent.opened_by(
            link,
            person="ada",
            org="acme",
            verified_email="",
            signed_in_at=signed_in,
            now=_now(),
        )
    if how == "cutoff":  # a sign-in after the cutoff stands
        m = await consent.opened_by(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), now=_now()
        )
        assert m["name"] == "helpdesk"


@pytest.mark.parametrize("state", ["unloaded", "stale"])
async def test_a_revocation_list_not_read_opens_no_link(
    state: str, directory: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a process that has not read the revocation list, or read it too long
    ago, lets a person approve: a revoked person would pass."""
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    if state == "unloaded":
        monkeypatch.setattr(revocation, "_loaded", False)
    else:
        stale = settings.jwt_revocation_max_stale_seconds + 1
        monkeypatch.setattr(revocation, "snapshot_age_seconds", lambda: stale)
    link = consent.read_link(_link(), now=_now())
    with pytest.raises(consent.ConsentUnavailable):
        await consent.opened_by(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat(), now=_now()
        )


# -- the link's length and the bot's op -----------------------------------------------------


def test_a_link_longer_than_a_sign_in_carries_is_refused() -> None:
    with pytest.raises(consent.LinkTooLong):
        consent.link(
            "acme",
            "helpdesk",
            hint="ada@example.com",
            return_url=f"{RETURN}?{'a' * 1500}",
            client_state="s" * 512,
            code_challenge=CHALLENGE,
            now=_now(),
        )
    # delegation.grant takes every state a link carries, and none longer.
    assert DelegationGrantInput(state="x" * consent.STATE_MAX).state
    with pytest.raises(pydantic.ValidationError):
        DelegationGrantInput(state="x" * (consent.STATE_MAX + 1))


async def test_consent_link_names_the_fields_of_a_link_too_long_and_refuses_another_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.app import delegation

    long_url = f"{RETURN}?{'a' * 1500}"
    registered = AsyncMock(return_value=_bot(redirect_uris=[long_url]))
    monkeypatch.setattr(consent, "consented_bot", registered)
    monkeypatch.setattr(machines, "require_fleet", AsyncMock())
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    asked = DelegationConsentLinkInput(
        platform_user_hint="ada@example.com",
        return_url=long_url,
        client_state="s" * 512,
        code_challenge=CHALLENGE,
    )
    with acting_as(principal(subject="sa:helpdesk")):
        with pytest.raises(ValidationError) as raised:
            await delegation.handle_consent_link(asked)
        assert raised.value.extra == {"field": "return_url", "reason": "link_too_long"}
        assert raised.value.message.startswith(
            "return_url, client_state, platform_user_hint, audiences:"
        )
        with pytest.raises(AuthInsufficientError, match="in its own org"):
            await delegation.handle_consent_link(asked.model_copy(update={"org": "other"}))


@pytest.mark.parametrize(
    ("subject", "fields"),
    [
        ("sa:helpdesk", {"creator": "sa:helpdesk"}),
        ("sa:helpdesk", {"parents": ("tok-1",)}),
        ("sa:helpdesk", {"impersonated_by": "sa:router"}),
        ("sa:helpdesk:triage", {}),
    ],
    ids=["minted-child-creator", "minted-child-parents", "acting-for", "trust-agent"],
)
async def test_consent_link_answers_the_bots_own_root_token_alone(
    subject: str, fields: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a token minted from the bot's, an agent of a workload trust, or a call
    acting for someone gets a consent link: each would ask people to consent to a bot
    that is not the caller."""
    from server.identity.app import delegation

    signed = Mock(wraps=consent.link)
    monkeypatch.setattr(consent, "link", signed)
    bot = AsyncMock(return_value=_bot())
    monkeypatch.setattr(consent, "consented_bot", bot)
    monkeypatch.setattr(machines, "require_fleet", AsyncMock())
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    asked = DelegationConsentLinkInput(
        platform_user_hint="ada@example.com", return_url=RETURN, code_challenge=CHALLENGE
    )
    with acting_as(principal(subject=subject, **fields)):
        with pytest.raises(AuthInsufficientError) as raised:
            await delegation.handle_consent_link(asked)
    assert raised.value.status_code == 403 and "with its own token" in raised.value.message
    assert not signed.called
    bot.assert_not_awaited()
    with acting_as(principal(subject="sa:helpdesk")):  # the bot's own token gets one
        assert (await delegation.handle_consent_link(asked)).url
    assert signed.call_count == 1


async def test_consent_link_signs_no_link_until_every_replica_runs_the_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `delegation.consent_link` issues a link while a replica of the previous
    build serves: that replica answers the page 404 and fails the sign-in's callback."""
    from server.identity.app import delegation

    asked_at: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked_at.append(migration)
        return False

    signed = Mock(wraps=consent.link)
    monkeypatch.setattr(consent, "link", signed)
    monkeypatch.setattr(consent, "consented_bot", AsyncMock(return_value=_bot()))
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    asked = DelegationConsentLinkInput(
        platform_user_hint="ada@example.com", return_url=RETURN, code_challenge=CHALLENGE
    )
    with acting_as(principal(subject="sa:helpdesk")):
        with pytest.raises(OverloadedError) as raised:
            await delegation.handle_consent_link(asked)
    assert raised.value.extra["reason"] == "rollout_incomplete"
    assert asked_at == [consent.DELEGATION_CONSENTS_MIGRATION] and not signed.called


async def test_delegation_grant_records_nothing_until_every_replica_runs_the_migration(
    store: Store,
    directory: dict[str, Any],
    gate: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `delegation.grant` records a consent while a replica of the previous
    build serves, which neither counts nor erases the table's rows."""
    from server.auth import oauth
    from server.identity.app import delegation

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    monkeypatch.setattr(machines, "fleet_at", AsyncMock(return_value=False))
    monkeypatch.setattr(settings, "auth_required", True)
    state = _link()
    ada = principal(
        "writer",
        subject="ada",
        org="acme",
        service_account=False,
        first_party=True,
        session_id="s-1",
        issued_at=_iat(),
    )
    with acting_as(ada):
        with pytest.raises(OverloadedError) as raised:
            await delegation.handle_grant(DelegationGrantInput(state=state))
    assert raised.value.extra["reason"] == "rollout_incomplete" and store.rows == []
    # Nothing was spent: once every replica runs the migration, the same link approves.
    monkeypatch.setattr(machines, "fleet_at", AsyncMock(return_value=True))
    with acting_as(ada):
        answer = await delegation.handle_grant(DelegationGrantInput(state=state))
    assert answer.ns_roles and len(store.rows) == 1


async def test_delegation_grant_refuses_a_person_of_another_org(
    store: Store,
    directory: dict[str, Any],
    gate: dict[str, bool],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `delegation.grant` lets a person signed in to another org approve a link.
    Its input names no org for the transport to check, so the handler is the org boundary.
    The caller has the subject the link's hint names and an org admin's role in their own
    org: only the org differs."""
    from server.auth import oauth
    from server.identity.app import delegation

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    monkeypatch.setattr(machines, "fleet_at", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "auth_required", True)
    state = _link()

    def ada(org: str) -> AuthInfo:
        return principal(
            "org_admin",
            subject="ada",
            org=org,
            service_account=False,
            first_party=True,
            session_id="s-1",
            issued_at=_iat(),
        )

    with acting_as(ada("rival")):
        with pytest.raises(AuthInsufficientError) as raised:
            await delegation.handle_grant(DelegationGrantInput(state=state))
    assert raised.value.status_code == 403
    assert raised.value.message == "this approval link was made for another account"
    assert store.rows == []
    # Nothing was spent: the person of the link's org approves the same link.
    with acting_as(ada("acme")):
        answer = await delegation.handle_grant(DelegationGrantInput(state=state))
    assert answer.ns_roles and len(store.rows) == 1


async def test_delegation_grant_answers_the_roles_the_consent_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `delegation.grant` answers the namespaces alone: the person would never
    see the role on each that the consent records."""
    from server.identity.app import delegation

    approved = consent.Consent(
        org="acme",
        bot="helpdesk",
        person="ada",
        consent_id="c" * 32,
        roles=(("support", "writer"), ("faq", "viewer")),
        granted_at=_now(),
        expires_at=_now() + timedelta(days=1),
        revoked=False,
    )
    approve = AsyncMock(return_value=(approved, f"{RETURN}?code=x"))
    monkeypatch.setattr(consent, "approve", approve)
    monkeypatch.setattr(machines, "require_fleet", AsyncMock())
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(settings, "auth_required", True)
    signed_in_at = _iat()
    ada = principal(
        "writer",
        subject="ada",
        org="acme",
        service_account=False,
        first_party=True,
        session_id="s-1",
        issued_at=signed_in_at,
    )
    with acting_as(ada):
        answer = await delegation.handle_grant(DelegationGrantInput(state=_link()))
    assert answer.ns_roles == [("support", "writer"), ("faq", "viewer")]
    assert approve.await_args.kwargs["signed_in_at"] == signed_in_at


async def test_consent_link_on_a_server_with_no_address_of_its_own_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a server that names neither `public_base_url` nor `oauth_issuer` answers
    a path as the link: the bot hands it to a person on another platform, where a path
    opens nothing."""
    from server.identity.app import delegation

    bot = AsyncMock(return_value=_bot())
    monkeypatch.setattr(consent, "consented_bot", bot)
    for name in ("public_base_url", "oauth_issuer", "org_host_suffix"):
        monkeypatch.setattr(settings, name, "")
    asked = DelegationConsentLinkInput(
        platform_user_hint="ada@example.com", return_url=RETURN, code_challenge=CHALLENGE
    )
    with acting_as(principal(subject="sa:helpdesk")):
        with pytest.raises(PreconditionFailedError) as raised:
            await delegation.handle_consent_link(asked)
    assert raised.value.extra["reason"] == "no_public_address"
    assert "LOOM_PUBLIC_BASE_URL" in raised.value.message
    bot.assert_not_awaited()


# -- renewal ----------------------------------------------------------------------------------


@pytest.fixture
def issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment names an address of its own, so a renewal link opens there."""
    monkeypatch.setattr(settings, "oauth_issuer", "https://loom.example.com/")
    monkeypatch.setattr(settings, "org_host_suffix", "")


def _renewal_state(c: consent.Consent, *, now: datetime | None = None) -> str:
    from urllib.parse import parse_qs, urlsplit

    url = consent.renewal_link(c.org, c.bot, c.person, c.consent_id, now=now or _now())
    return parse_qs(urlsplit(url).query)["state"][0]


@pytest.fixture
async def renewing(
    store: Store, directory: dict[str, Any], issuer: None, monkeypatch: pytest.MonkeyPatch
) -> consent.Consent:
    """A live consent of ada's to helpdesk, its bot consented and the link store fresh."""
    from server.auth import oauth

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(machines, "get", AsyncMock(return_value=_bot()))
    return await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=5)


def test_a_renewal_link_names_the_consent_and_carries_no_challenge(
    issuer: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = consent.Consent(
        org="acme",
        bot="helpdesk",
        person="ada",
        consent_id="c" * 32,
        roles=(("support", "viewer"),),
        granted_at=_now(),
        expires_at=_now() + timedelta(days=3),
        revoked=False,
    )
    link = consent.read_link(_renewal_state(c), now=_now())
    assert (link.renew_of, link.hint, link.code_challenge, link.return_url) == (
        "c" * 32,
        "ada",
        "",
        "",
    )
    # Signed for an audience of its own: no consent-link reader takes it as a link.
    state = _renewal_state(c)
    later = _now() + timedelta(seconds=settings.auth_delegation_link_ttl_s + 1)
    with pytest.raises(consent.LinkExpired) as expired:
        consent.read_link(state, now=later)
    assert expired.value.renewal
    with pytest.raises(consent.LinkExpired) as plain:
        consent.read_link(_link(), now=later)
    assert not plain.value.renewal
    # No address of its own: no link, rather than a path no person can open.
    monkeypatch.setattr(settings, "oauth_issuer", "")
    monkeypatch.setattr(settings, "public_base_url", "")
    assert consent.renewal_link(c.org, c.bot, c.person, c.consent_id, now=_now()) == ""


def test_a_consent_link_needs_a_challenge_and_a_return_url() -> None:
    for missing in ({"code_challenge": ""}, {"return_url": ""}):
        args: dict[str, Any] = {
            "hint": "ada@example.com",
            "return_url": RETURN,
            "client_state": "",
            "code_challenge": CHALLENGE,
            "now": _now(),
            **missing,
        }
        with pytest.raises(ValueError):
            consent.link("acme", "helpdesk", **args)


async def test_a_renewal_extends_the_same_consent_once_and_sends_no_code(
    store: Store, renewing: consent.Consent
) -> None:
    link = consent.read_link(_renewal_state(renewing), now=_now())
    del store.log[:]
    renewed = await consent.approve_renewal(
        link, person="ada", org="acme", verified_email="", signed_in_at=_iat()
    )
    assert renewed.consent_id == renewing.consent_id
    assert renewed.roles == renewing.roles and renewed.granted_at == renewing.granted_at
    days = (renewed.expires_at - _now()).total_seconds() / 86400
    assert settings.auth_delegation_max_days - 1 < days <= settings.auth_delegation_max_days
    steps = [step for step, _ in store.log]
    assert steps == ["write", "widening", "auth.delegation_granted"]
    assert store.log[-1][1]["subject"]["renewed"] is True
    with pytest.raises(consent.LinkSpent):
        await consent.approve_renewal(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat()
        )
    assert len(store.rows) == 2
    # The consent page's approval never takes a renewal link.
    with pytest.raises(consent.LinkInvalid):
        await consent.approve(
            link,
            person="ada",
            org="acme",
            verified_email="",
            signed_in_at=_iat(),
            shown=AsyncMock(return_value=[]),
        )


async def test_a_renewal_of_a_consent_that_ended_or_by_another_person_writes_nothing(
    store: Store, renewing: consent.Consent
) -> None:
    link = consent.read_link(_renewal_state(renewing), now=_now())
    with pytest.raises(consent.WrongAccount):
        await consent.approve_renewal(
            link, person="bob", org="acme", verified_email="", signed_in_at=_iat()
        )
    await consent.revoke("acme", _key(renewing), by="ada", reason="test")
    written = len(store.rows)
    with pytest.raises(consent.ConsentEnded):
        await consent.approve_renewal(
            link, person="ada", org="acme", verified_email="", signed_in_at=_iat()
        )
    store.rows[-1]["revoked"] = 0
    store.rows[-1]["expires_at"] = datetime(2020, 1, 1)
    fresh = consent.read_link(_renewal_state(renewing), now=_now())
    with pytest.raises(consent.ConsentEnded):
        await consent.approve_renewal(
            fresh, person="ada", org="acme", verified_email="", signed_in_at=_iat()
        )
    assert len(store.rows) == written


async def test_a_renewal_link_beside_a_revoke_never_extends_the_tombstone(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an extension that read the live consent writes its version after a
    revoke's tombstone: the consent would be live again under an id whose revocation
    lapses."""
    c = await _grant("acme", "helpdesk", "ada", roles=[("support", "viewer")], days=90)
    read = store.query_all
    revoking: list[asyncio.Task[bool]] = []

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        answer = await read(sql, params, **kw)
        if not revoking and "cid" in (params or {}):  # the renewal's read
            revoke = consent.revoke("acme", _key(c), by="admin", reason="test")
            revoking.append(asyncio.create_task(revoke))
            await asyncio.wait(revoking, timeout=0.1)  # it lands here unless it waits its turn
        return answer

    monkeypatch.setattr(store, "query_all", query_all)
    await consent.extend("acme", _key(c), days=90, seen=consent.Seen())
    assert await revoking[0]
    newest = await consent._by_key("acme", _key(c))
    assert newest is not None and newest.revoked


@pytest.mark.parametrize(
    ("notice", "max_days", "left_days", "due"),
    [
        (7, 90, 8, False),
        (7, 90, 7, True),
        (7, 90, 0.5, True),
        (0, 90, 1, False),
        # A notice at or past the consent's life is cut to half of it: a consent just
        # approved or renewed is not due.
        (7, 7, 7, False),
        (7, 7, 3.5, True),
        (7, 1, 1, False),
        (7, 1, 0.5, True),
    ],
)
def test_a_consent_is_due_for_renewal_within_the_notice(
    notice: int, max_days: int, left_days: float, due: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_delegation_renew_notice_days", notice)
    monkeypatch.setattr(settings, "auth_delegation_max_days", max_days)
    now = _now()
    assert consent.renewal_due(now + timedelta(days=left_days), now) is due
