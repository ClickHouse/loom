"""`person_identity.email_keys`: the person keys a speaker preview binds S10 by, drawn from
the email hashes a stored speaker scope holds."""

from __future__ import annotations

import pytest

from server.core import keyed_hash
from server.erasure.domain.person_hash import person_hash
from server.memory.domain.person_identity import email_keys


@pytest.fixture
def no_entity_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})


@pytest.fixture
def entity_hash_key(no_entity_key: None) -> None:
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


@pytest.mark.usefixtures("entity_hash_key")
def test_an_email_gives_one_key_however_it_is_spelled() -> None:
    [key] = email_keys("acme", ["Ana@Acme.com"])
    assert email_keys("acme", [" ana@acme.com ", "ANA@ACME.COM"]) == (key,)
    assert key == keyed_hash.person_key(person_hash("acme", "email", "ana@acme.com"))


@pytest.mark.usefixtures("entity_hash_key")
def test_the_keys_are_sorted_distinct_and_org_scoped() -> None:
    keys = email_keys("acme", ["ben@acme.com", "ana@acme.com", "ben@acme.com"])
    assert list(keys) == sorted(keys) and len(keys) == 2
    assert set(email_keys("other", ["ana@acme.com"])).isdisjoint(keys)


@pytest.mark.usefixtures("entity_hash_key")
def test_a_blank_email_gives_no_key() -> None:
    assert email_keys("acme", ["", "  "]) == ()
    assert email_keys("acme", ["", "ana@acme.com"]) == email_keys("acme", ["ana@acme.com"])


@pytest.mark.usefixtures("no_entity_key")
def test_no_key_is_drawn_before_the_entity_hash_key_loads() -> None:
    with pytest.raises(keyed_hash.EntityKeyUnavailable):
        email_keys("acme", ["ana@acme.com"])
