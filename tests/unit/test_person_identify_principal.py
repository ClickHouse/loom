"""`person_identity.identify_principal`: an account is keyed by every verified spelling and
verified alias the directory ties to it, a subject no account holds verified by none, a
deactivated account only when asked, and an unread directory or key raises.
`identify_principals` keys a list in one read, each subject's own key among its keys."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import aliases
from server.core import keyed_hash
from server.memory.app import entity_key, person_identity
from server.memory.domain.person_identity import PersonIdentity, email_keys

ORG = "acme"
# The directory: an active account whose handle is an email, with a verified email and a
# verified alias, and a deactivated one with a verified email.
ACTIVE = ("ana@example.com", "ana.lima@example.com", "al@example.org")
GONE = ("bo@example.com", "bo.ode@example.com")


@pytest.fixture
def entity_hash_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    async def verified_tie(
        org: str, subject: str, *, include_inactive: bool = False, **_: Any
    ) -> tuple[list[str], bool]:
        asked.append({"org": org, "subject": subject, "include_inactive": include_inactive})
        accounts = [ACTIVE, GONE] if include_inactive else [ACTIVE]
        for spellings in accounts:
            if subject.lower() in spellings:
                return [subject, *(s for s in spellings if s != subject.lower())], True
        return [subject], False

    monkeypatch.setattr(aliases, "verified_tie", verified_tie)
    return asked


def _keys(*emails: str) -> tuple[str, ...]:
    return email_keys(ORG, emails)


@pytest.mark.usefixtures("entity_hash_key")
async def test_an_accounts_spellings_and_alias_give_every_key(
    directory: list[dict[str, Any]],
) -> None:
    for subject in ACTIVE:
        found = await person_identity.identify_principal(ORG, subject)
        assert found == PersonIdentity(_keys(*ACTIVE))
    assert {a["include_inactive"] for a in directory} == {False}


@pytest.mark.usefixtures("entity_hash_key")
async def test_one_verified_email_is_one_key(monkeypatch: pytest.MonkeyPatch) -> None:
    async def verified_tie(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
        return [subject, "ana@example.com"], True  # a handle that is no email

    monkeypatch.setattr(aliases, "verified_tie", verified_tie)
    found = await person_identity.identify_principal(ORG, "ana")
    assert found == PersonIdentity(_keys("ana@example.com"))


@pytest.mark.usefixtures("entity_hash_key", "directory")
async def test_a_subject_no_account_holds_verified_gives_no_key() -> None:
    assert await person_identity.identify_principal(ORG, "eve@example.com") == PersonIdentity()


@pytest.mark.usefixtures("entity_hash_key")
async def test_a_deactivated_account_is_keyed_only_when_asked(
    directory: list[dict[str, Any]],
) -> None:
    assert await person_identity.identify_principal(ORG, "bo@example.com") == PersonIdentity()
    found = await person_identity.identify_principal(ORG, "bo@example.com", include_inactive=True)
    assert found == PersonIdentity(_keys(*GONE))
    assert [a["include_inactive"] for a in directory] == [False, True]


@pytest.mark.usefixtures("entity_hash_key")
async def test_an_unread_directory_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("directory down")

    monkeypatch.setattr(aliases, "verified_tie", down)
    with pytest.raises(RuntimeError, match="directory down"):
        await person_identity.identify_principal(ORG, "ana@example.com")


@pytest.mark.usefixtures("directory")
async def test_an_unloaded_entity_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable() -> None:
        raise keyed_hash.EntityKeyUnavailable("drawing", retry_after_s=5)

    monkeypatch.setattr(entity_key, "ensure", unavailable)
    with pytest.raises(keyed_hash.EntityKeyUnavailable):
        await person_identity.identify_principal(ORG, "ana@example.com")


@pytest.fixture
def ties(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The directory as `aliases.verified_ties` reads it: an account's spelling ties the
    account's spellings, the alias's person's included, and the alias ties its person's
    account spellings alone."""
    asked: list[dict[str, Any]] = []

    async def verified_ties(
        org: str, subjects: Any, *, include_inactive: bool = False, **_: Any
    ) -> dict[str, list[str]]:
        asked.append({"subjects": list(subjects), "include_inactive": include_inactive})
        accounts = [(ACTIVE[:2], ACTIVE[2:]), *([(GONE, ())] if include_inactive else [])]
        out: dict[str, list[str]] = {}
        for subject in subjects:
            for account, alias in accounts:
                if subject.lower() in account:
                    out[subject] = [subject, *(s for s in account if s != subject.lower())]
                elif subject.lower() in alias:
                    out[subject] = list(account)
        return out

    monkeypatch.setattr(aliases, "verified_ties", verified_ties)
    return asked


@pytest.mark.usefixtures("entity_hash_key")
async def test_a_list_is_keyed_in_one_read_each_subject_by_its_own_key_too(
    ties: list[dict[str, Any]],
) -> None:
    """Fails when the list takes more than one read, when a verified alias is keyed
    without its own key, which `identify_principal` gives it, when a deactivated account
    is keyed unasked, or when a subject no account holds is keyed or left out."""
    subjects = [*ACTIVE, "bo@example.com", "eve@example.com"]
    account = PersonIdentity(_keys(*ACTIVE[:2]))
    assert await person_identity.identify_principals(ORG, subjects) == {
        "ana@example.com": account,
        "ana.lima@example.com": account,
        "al@example.org": PersonIdentity(_keys(*ACTIVE)),
        "bo@example.com": PersonIdentity(),
        "eve@example.com": PersonIdentity(),
    }
    found = await person_identity.identify_principals(ORG, subjects, include_inactive=True)
    assert found["bo@example.com"] == PersonIdentity(_keys(*GONE))
    assert ties == [
        {"subjects": subjects, "include_inactive": False},
        {"subjects": subjects, "include_inactive": True},
    ]


@pytest.mark.usefixtures("entity_hash_key")
async def test_a_list_whose_directory_is_unread_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("directory down")

    monkeypatch.setattr(aliases, "verified_ties", down)
    with pytest.raises(RuntimeError, match="directory down"):
        await person_identity.identify_principals(ORG, ["ana@example.com"])
