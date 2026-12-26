"""`principal_of`: the digest of who asks, built from the token alone, synchronously and
with no query, so a stored continuation binds the principal set that asked."""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from server.auth import org_host
from server.auth.answer_tokens import ANSWER_JTI_PREFIX
from server.auth.context import current_auth, principal_of
from server.auth.jwt import AuthInfo
from server.core.read_envelope import principal_set_digest
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

PERSON = "alice@example.com"
ANSWER = f"{ANSWER_JTI_PREFIX}1"


@pytest.fixture(autouse=True)
def auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment that requires tokens, where a token can name a mirror reader."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _viewer(**fields: Any) -> AuthInfo:
    return principal("viewer", namespaces=("shop", "wiki"), subject="sa:viewer", **fields)


def _person(role: str, **fields: Any) -> AuthInfo:
    return principal(role, subject=PERSON, service_account=False, **fields)


def test_one_token_and_its_reminted_copy_hash_alike() -> None:
    """A token's id and issue time are not who asks: a token minted again with the same
    claims gets the same digest."""
    first = _viewer(token_id="jti-1", issued_at=1_700_000_000)
    again = _viewer(token_id="jti-2", issued_at=1_700_000_600)
    assert principal_of(first) == principal_of(first) == principal_of(again)


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "sa:other"},
        {"org": "globex"},
        {"creator": "user@example.com"},
        {"impersonated_by": "admin@example.com"},
        {"agent_principal": "agent:helper"},
        {"act": "sa:helpdesk"},
        {"namespaces": ("shop",)},
        {"ns_roles": (("shop", "viewer"), ("wiki", "viewer"))},
        {"read_scope": "own_user"},
        {"read_user_id": "alice"},
        {"working_roles": (("shop", "writer"),)},
    ],
    ids=[
        "subject",
        "org",
        "creator",
        "impersonator",
        "agent",
        "delegating_bot",
        "namespaces",
        "ns_roles",
        "read_scope",
        "read_user_id",
        "ns_working",
    ],
)
def test_every_part_of_who_asks_changes_the_digest(change: dict[str, Any]) -> None:
    base: dict[str, Any] = {"namespaces": ("shop", "wiki"), "subject": "sa:viewer"}
    assert principal_of(principal("viewer", **{**base, **change})) != principal_of(
        principal("viewer", **base)
    )


@pytest.mark.parametrize(
    ("one", "other"),
    [
        # only the personal token reads its creator's mirrored documents
        (
            _viewer(creator=PERSON, reads_as_creator=True),
            _viewer(creator=PERSON),
        ),
        # only the personal token signed with `live_accounts` reads its creator's accounts
        (
            _viewer(creator=PERSON, reads_as_creator=True, live_accounts=True, issued_at=1),
            _viewer(creator=PERSON, reads_as_creator=True, issued_at=1),
        ),
        # a sign-in session reads mirrored documents as its subject; a root token does not
        (
            _person("viewer", session_id="sid", first_party=True),
            _person("viewer"),
        ),
        # an answer token reads no mirror unless its admission and its caller's promise do
        (_viewer(token_id=ANSWER), _viewer()),
        (
            _viewer(token_id=ANSWER, session_protection=True, answer_mirrors=True),
            _viewer(token_id=ANSWER, answer_mirrors=True),
        ),
        # only a bot's own answer reads mirrored documents through the bot's labels
        (
            _viewer(token_id=ANSWER, creator="sa:viewer", reads_as_bot=True),
            _viewer(token_id=ANSWER, creator="sa:viewer"),
        ),
        # a third-party client's session wields writer in place of platform_admin
        (
            _person("platform_admin", session_id="sid"),
            _person("platform_admin", session_id="sid", first_party=True),
        ),
        # an org admin reaches past its claim only on a token its principal uses itself
        (
            _person("org_admin", session_id="sid"),
            _person("org_admin", session_id="sid", first_party=True),
        ),
    ],
    ids=[
        "personal_token",
        "live_accounts",
        "sign_in_session",
        "answer_token",
        "answer_mirrors",
        "bot_answer",
        "unwielded_platform_admin",
        "own_reach",
    ],
)
def test_tokens_that_read_different_rows_hash_apart(one: AuthInfo, other: AuthInfo) -> None:
    """Fails when a page kept for one token could be served to the other, which reads
    rows the first may not."""
    assert principal_of(one) != principal_of(other)


def test_answer_tokens_with_one_admission_hash_alike() -> None:
    """An answer token's id is not who asks: two answers of one caller, with the same
    mirror admission, share the digest."""
    first = _viewer(token_id=ANSWER)
    again = _viewer(token_id=f"{ANSWER_JTI_PREFIX}2")
    assert principal_of(first) == principal_of(again)


def test_a_platform_admin_hashes_the_role_it_wields_on_an_org_host() -> None:
    """On an org host a platform_admin counts as org_admin of that org alone: the same
    token hashes apart there."""
    admin = _person("platform_admin")
    bound = org_host.bind("acme")
    try:
        on_host = principal_of(admin)
    finally:
        org_host.unbind(bound)
    assert on_host != principal_of(admin)


def test_tokens_pinned_to_two_users_hash_apart() -> None:
    """One subject minted once per end user: fails when a page kept for one user's token
    could be served to the other's."""
    assert principal_of(_viewer(read_user_id="alice")) != principal_of(_viewer(read_user_id="bob"))


def test_a_flat_token_hashes_its_roles() -> None:
    """A token without per-namespace roles holds the roles it wields on every namespace
    it names: the same namespaces at another role is another principal set."""
    assert principal_of(_viewer()) != principal_of(
        principal("writer", namespaces=("shop", "wiki"), subject="sa:viewer")
    )


def test_a_scoped_token_hashes_its_roles() -> None:
    """A token with per-namespace roles binds them: the same namespaces at another role
    is another principal set."""
    viewing = principal("viewer", ns_roles=(("shop", "viewer"),))
    writing = principal("viewer", ns_roles=(("shop", "writer"),))
    assert principal_of(viewing) != principal_of(writing)


def test_the_digest_is_the_token_claims() -> None:
    auth = principal(
        "viewer",
        namespaces=("shop", "wiki"),
        subject="sa:viewer",
        creator="user@example.com",
        impersonated_by="admin@example.com",
    )
    assert principal_of(auth) == principal_set_digest(
        org="acme",
        subject="sa:viewer",
        acting_party='{"creator":"user@example.com","impersonated_by":"admin@example.com"}',
        audience="",
        reach=[("wiki", ""), ("shop", "")],
        read_claims='{"roles":"viewer"}',
    )
    scoped = principal("viewer", ns_roles=(("shop", "viewer"),), subject="sa:viewer")
    assert principal_of(scoped) == principal_set_digest(
        org="acme",
        subject="sa:viewer",
        acting_party="",
        audience="",
        reach=[("shop", "viewer")],
        read_claims='{"roles":"viewer"}',
    )
    session = _person("viewer", session_id="sid", first_party=True, token_id=ANSWER)
    assert principal_of(session) == principal_set_digest(
        org="acme",
        subject=PERSON,
        acting_party="",
        audience="",
        reach=[("shop", "")],
        read_claims=(
            '{"answer_mirrors":"refused","principal_own":true,'
            f'"reader":"{PERSON}","roles":"viewer"}}'
        ),
    )
    assert principal_of(None) == principal_set_digest(
        org="", subject="", acting_party="", audience="", reach=()
    )


def test_one_party_in_two_roles_hashes_apart() -> None:
    """A delegated token's creator and a bearer acting on behalf of the same subject are
    two principal sets, though the same party acts in both."""
    party = "user@example.com"
    assert principal_of(_viewer(creator=party)) != principal_of(_viewer(impersonated_by=party))


def test_each_bound_principal_gets_its_own_digest() -> None:
    """Nothing is kept between requests: a second principal bound after the first reads
    its own digest."""
    first, second = _viewer(), principal("viewer", subject="sa:second")
    with acting_as(first):
        seen_first = principal_of(current_auth())
    with acting_as(second):
        seen_second = principal_of(current_auth())
    assert seen_first == principal_of(first) and seen_second == principal_of(second)
    assert seen_first != seen_second


def test_it_runs_no_query_and_awaits_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller that cannot await (a synchronous reach builder) calls it on every
    request, so it reads no grant and sends no statement."""
    ch = RecordingCH().install(monkeypatch)
    principal_of(_viewer())
    assert ch.calls == []
    assert not inspect.iscoroutinefunction(principal_of)


# ── who the answer reaches ────────────────────────────────────────────────


def _audience(name: str) -> Any:
    from server.auth import reach

    return reach.Reach(
        org="acme", audience=reach.Audience("group", name=name, sent=f"group:{name}")
    )


def test_one_token_under_two_audiences_gives_two_digests() -> None:
    from server.auth import reach

    auth = _viewer()
    with reach.bound(_audience("g")):
        under_g = principal_of(auth)
    with reach.bound(_audience("h")):
        under_h = principal_of(auth)
    assert len({under_g, under_h, principal_of(auth)}) == 3


def test_two_bots_and_two_consents_of_one_person_differ() -> None:
    first = _person("viewer", creator=PERSON, act="sa:one", delegation_id="d-1")
    other_bot = _person("viewer", creator=PERSON, act="sa:two", delegation_id="d-1")
    other_consent = _person("viewer", creator=PERSON, act="sa:one", delegation_id="d-2")
    assert len({principal_of(first), principal_of(other_bot), principal_of(other_consent)}) == 3


def test_an_ordinary_token_hashes_as_before_bound_or_not() -> None:
    """A token with no bot and no consent, for the caller alone, keeps the digest its pages
    and handles were stored under: no party, no audience, its claim and its roles."""
    from server.auth import reach

    auth = _viewer()
    want = "e5bf48a890ce6e24db0c41157f7ba83f"  # its digest before the audience was hashed
    assert principal_of(auth) == want
    with reach.bound(reach.Reach(org="acme")):
        assert principal_of(auth) == want
