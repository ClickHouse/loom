"""`principal_of`: the digest of who asks, built from the token alone, synchronously and
with no query, so a stored continuation binds the principal set that asked."""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from server.auth.context import current_auth, principal_of
from server.auth.jwt import AuthInfo
from server.core.read_envelope import principal_set_digest
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal


def _viewer(**fields: Any) -> AuthInfo:
    return principal("viewer", namespaces=("shop", "wiki"), subject="sa:viewer", **fields)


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
        {"namespaces": ("shop",)},
        {"ns_roles": (("shop", "viewer"), ("wiki", "viewer"))},
        {"read_scope": "own_user"},
        {"read_user_id": "alice"},
    ],
    ids=[
        "subject",
        "org",
        "creator",
        "impersonator",
        "agent",
        "namespaces",
        "ns_roles",
        "read_scope",
        "read_user_id",
    ],
)
def test_every_part_of_who_asks_changes_the_digest(change: dict[str, Any]) -> None:
    base: dict[str, Any] = {"namespaces": ("shop", "wiki"), "subject": "sa:viewer"}
    assert principal_of(principal("viewer", **{**base, **change})) != principal_of(
        principal("viewer", **base)
    )


def test_tokens_pinned_to_two_users_hash_apart() -> None:
    """One subject minted once per end user: fails when a page kept for one user's token
    could be served to the other's."""
    assert principal_of(_viewer(read_user_id="alice")) != principal_of(_viewer(read_user_id="bob"))


def test_a_flat_token_hashes_its_roles() -> None:
    """A token without per-namespace roles holds its flat roles on every namespace it
    names: the same namespaces at another role is another principal set."""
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
        org="acme", subject="sa:viewer", acting_party="", audience="", reach=[("shop", "viewer")]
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
