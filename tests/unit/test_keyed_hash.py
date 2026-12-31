"""The keyed hashes entity records store, pinned: fixed vectors under a fixed entity hash
key, so a change to the construction, a label or a normaliser fails here before it
orphans every stored hash; no output moves with the root secret; a contact is keyed from
its person hash, so case and spacing never split a person and two orgs never share one;
match values fold case; and the contact rule's positives and negatives."""

from __future__ import annotations

import hashlib
import hmac

import pytest

from server.core import keyed_hash
from server.erasure.domain.person_hash import person_hash
from server.settings import settings

KEY = bytes(range(keyed_hash.ENTITY_KEY_BYTES))
ADA = "ada@example.com"


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(KEY)


def test_nothing_is_hashed_before_the_key_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    assert not keyed_hash.entity_key_loaded()
    with pytest.raises(keyed_hash.EntityKeyUnavailable) as unavailable:
        keyed_hash.match_key("acme", "ticket", "BILL")
    assert unavailable.value.status_code == 503
    with pytest.raises(ValueError):
        keyed_hash.set_entity_key(b"short")


@pytest.mark.usefixtures("loaded")
def test_fixed_vectors_under_a_fixed_key() -> None:
    label_key = hmac.new(KEY, keyed_hash.MATCH_LABEL, hashlib.sha256).digest()
    expected = hmac.new(label_key, b"BILL", hashlib.sha256).hexdigest()
    assert keyed_hash.entity_keyed(keyed_hash.MATCH_LABEL, "BILL") == expected
    assert expected == "4906b70ef1d4c821fa84c550dbe8e5390467b193de17f98d32491740f9031f10"
    assert keyed_hash.match_key("acme", "ticket", "BILL") == (
        "ticket:e3a2647bddecb5c2509bb8f305319fe4965bbdc8dfcabf3824028058638c6b55"
    )
    h = person_hash("acme", "email", ADA)
    assert h == "6f02303a4ca5e01a4262dac3bae69d6c5731b7eab98ccb3d1b8935ba4bf2161f"
    assert keyed_hash.person_key(h) == (
        "681f0947f8e562798440fe4b93dca9eaa8f9a5d3a64aef937a1dc27f40411960"
    )
    assert keyed_hash.contact_match_key("email", h) == f"email:{keyed_hash.person_key(h)}"


@pytest.mark.usefixtures("loaded")
def test_a_pass_using_both_entity_keys_leaves_the_loaded_one_alone() -> None:
    h = person_hash("acme", "email", ADA)
    here = keyed_hash.person_key(h)
    assert keyed_hash.person_key(h, entity_key=KEY) == here
    assert keyed_hash.person_key(h, entity_key=b"x" * keyed_hash.ENTITY_KEY_BYTES) != here
    assert keyed_hash.person_key(h) == here
    with pytest.raises(ValueError):
        keyed_hash.person_key(h, entity_key=b"short")


@pytest.mark.usefixtures("loaded")
def test_a_root_secret_rotation_moves_no_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    h = person_hash("acme", "email", ADA)
    outputs = []
    for root, previous in (("root-one", ""), ("root-two", "root-one")):
        monkeypatch.setattr(settings, "sealing_secret", root)
        monkeypatch.setattr(settings, "sealing_secret_previous", previous)
        outputs.append((keyed_hash.match_key("acme", "ticket", "BILL"), keyed_hash.person_key(h)))
    assert outputs[0] == outputs[1]


@pytest.mark.usefixtures("loaded")
def test_a_person_key_ignores_case_and_spacing_and_belongs_to_one_org() -> None:
    def key(org: str, email: str) -> str:
        return keyed_hash.person_key(person_hash(org, "email", email))

    assert key("acme", ADA) == key("acme", "  Ada@Example.COM ")
    assert key("acme", ADA) != key("beta", ADA)
    with pytest.raises(ValueError):
        keyed_hash.person_key(ADA)  # a raw email is never keyed
    with pytest.raises(ValueError):
        keyed_hash.person_key("0" * 63)


@pytest.mark.usefixtures("loaded")
def test_each_kind_of_key_has_its_own_label() -> None:
    h = person_hash("acme", "email", ADA)
    assert keyed_hash.person_key(h) != keyed_hash.entity_keyed(keyed_hash.MATCH_LABEL, h)
    # A login equal to the email's local part never hashes as the person.
    login = keyed_hash.match_key("acme", "code_login", "ada")
    assert login.removeprefix("code_login:") != keyed_hash.person_key(h)
    assert keyed_hash.contact_keys([h, h, "f" * 64]) == sorted(
        {keyed_hash.person_key(h), keyed_hash.person_key("f" * 64)}
    )


@pytest.mark.usefixtures("loaded")
def test_a_match_value_folds_case_and_spacing() -> None:
    keys = {keyed_hash.match_key("acme", "street", v) for v in ("Straße", "STRASSE", " strasse ")}
    assert len(keys) == 1
    assert keyed_hash.match_key("acme", "street", "strasse") != keyed_hash.match_key(
        "acme", "road", "strasse"
    )
    assert keyed_hash.match_key("acme", "street", "strasse") != keyed_hash.match_key(
        "beta", "street", "strasse"
    )


@pytest.mark.parametrize(
    ("text", "contact"),
    [
        (ADA, True),
        (f"<{ADA}>", True),
        (f"write to {ADA} today", True),
        ("ada@", False),
        ("@home", False),
        ("a@b", False),
        ("billing-api", False),
    ],
)
def test_the_contact_rule(text: str, contact: bool) -> None:
    assert keyed_hash.contains_contact(text) is contact
