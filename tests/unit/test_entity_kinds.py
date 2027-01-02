"""Entity kinds and the records of a kind, pure: the spec checks, a stored spec read back,
the record a write stores (no contact in clear, only declared attributes, match values
as keyed hashes with lookup aliases), a record fitting only the spec and kind it was
built for and only in the form and bounds `record_input` builds, the digest that decides
whether a record changed, the tie rule and the leads it keeps when it picks none, and the
refusal of an entity address where only names are decided."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import keyed_hash
from server.erasure.domain.person_hash import person_hash
from server.memory.domain import entity_kinds as ek
from server.memory.domain.entity_kinds import EntityRecord, EntitySpec, RecordRefused

SERVICE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,62}",
    names=["title"],
    match_keys=[{"name": "repo_url"}, {"name": "ticket"}],  # type: ignore[list-item]
    context=["team"],
    identity_attributes=["tier"],
    tie_rule={"context": "team", "window_s": 600},  # type: ignore[arg-type]
)
PERSON = EntitySpec(
    key_pattern=".+",
    match_keys=[{"name": "email", "contact": True}],  # type: ignore[list-item]
    person=True,
)


@pytest.fixture(autouse=True)
def entity_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def _reasons(spec: dict[str, Any]) -> list[tuple[str, str]]:
    return [(r.field, r.reason) for r in ek.validate_spec(EntitySpec(**spec))]


def test_a_valid_spec_has_no_refusal() -> None:
    assert ek.validate_spec(SERVICE) == []
    assert ek.validate_spec(PERSON) == []


@pytest.mark.parametrize(
    ("spec", "refusal"),
    [
        ({"key_pattern": "a(?=b)"}, ("entity.key_pattern", "key_pattern_invalid")),
        ({"key_pattern": ".+", "names": ["Title"]}, ("entity.names[0]", "field_name_invalid")),
        (
            {"key_pattern": ".+", "names": ["title"], "context": ["title"]},
            ("entity.context[0]", "duplicate_name"),
        ),
        (
            {
                "key_pattern": ".+",
                "person": True,
                "match_keys": [{"name": "email", "contact": True}],
                "identity_attributes": ["email"],
            },
            ("entity.match_keys[0]", "contact_attribute"),
        ),
        (
            {"key_pattern": ".+", "match_keys": [{"name": "email", "contact": True}]},
            ("entity.match_keys[0]", "contact_needs_person_kind"),
        ),
        (
            {"key_pattern": ".+", "tie_rule": {"context": "team"}},
            ("entity.tie_rule.context", "tie_context_undeclared"),
        ),
        ({"key_pattern": ".+", "person": True}, ("entity.person", "person_needs_contact_key")),
    ],
)
def test_each_spec_refusal_names_its_field(spec: dict[str, Any], refusal: tuple[str, str]) -> None:
    assert refusal in _reasons(spec)


def test_a_key_pattern_refusal_quotes_the_engine_reason() -> None:
    (refusal,) = ek.validate_spec(EntitySpec(key_pattern="(?<=x)y"))
    assert refusal.message.startswith("key_pattern is not a valid RE2 pattern")


def test_a_stored_spec_reads_back_and_ignores_a_later_field() -> None:
    raw = json.loads(SERVICE.model_dump_json())
    assert ek.stored_spec(json.dumps(raw)) == SERVICE
    assert ek.stored_spec(json.dumps(raw | {"added_later": [1]})) == SERVICE
    # A field a later build adds inside a match key or the tie rule is ignored too.
    nested = raw | {
        "match_keys": [m | {"verified_by": "sso"} for m in raw["match_keys"]],
        "tie_rule": raw["tie_rule"] | {"prefer": "newest"},
    }
    assert ek.stored_spec(json.dumps(nested)) == SERVICE
    assert ek.stored_spec(json.dumps(raw | {"match_keys": ["ticket"]})) is None
    assert ek.stored_spec("") is None
    assert ek.stored_spec("[1]") is None
    assert ek.stored_spec("{not json") is None
    assert ek.stored_spec(json.dumps({"key_pattern": 7})) is None


def test_a_record_keeps_declared_values_and_hashes_its_match_values() -> None:
    r = ek.record_input(
        "acme",
        "service",
        SERVICE,
        key=" billing ",
        names=["Billing", "Billing", "ops@example.com"],
        aliases=["entity:service/payments"],
        match_values={"repo_url": ["https://git.example.com/acme/billing"], "ticket": ["BILL\t7"]},
        attributes={"team": "payments", "tier": "1"},
        partition="eu",
    )
    assert r.key == "billing"
    assert r.names == ("Billing",)
    assert r.aliases == ("entity:service/payments",)
    assert r.attributes == (("team", "payments"), ("tier", "1"))
    assert r.dropped == {"contact": 1, "address_invalid": 1}
    assert sorted(r.match_keys) == sorted(
        [
            keyed_hash.match_key("acme", "repo_url", "https://git.example.com/acme/billing"),
            keyed_hash.match_key("acme", "ticket", "BILL\t7"),
        ]
    )
    # A value an address can hold becomes the lookup alias of its address; a tab cannot.
    assert r.lookup_aliases == ("entity:service/https://git.example.com/acme/billing",)
    assert "BILL" not in "".join(r.match_keys) and "example" not in "".join(r.match_keys)
    assert r.name_keys and r.person_keys == ()


def test_a_name_whose_folded_form_holds_a_contact_is_dropped() -> None:
    """A full-width `＠` folds to `@` in the form name keys are cut from."""
    r = ek.record_input("acme", "service", SERVICE, key="billing", names=["ada＠example．com"])
    assert (r.names, r.name_keys, r.dropped) == ((), (), {"contact": 1})


def test_a_match_value_hashes_alike_whatever_its_case() -> None:
    a = keyed_hash.match_key("acme", "ticket", " BILL ")
    assert a == keyed_hash.match_key("acme", "ticket", "bill")
    assert a != keyed_hash.match_key("other", "ticket", "bill")
    assert a.startswith("ticket:") and len(a) == len("ticket:") + 64


def test_a_contact_value_is_kept_only_as_its_person_key() -> None:
    r = ek.record_input(
        "acme", "person", PERSON, key="ada", match_values={"email": ["Ada@Example.com"]}
    )
    h = person_hash("acme", "email", "Ada@Example.com")
    assert r.keep_out_hashes == (h,)
    assert r.person_keys == (keyed_hash.person_key(h),)
    assert r.match_keys == (keyed_hash.contact_match_key("email", h),)
    assert r.lookup_aliases == ()
    assert "example.com" not in json.dumps([r.match_keys, r.person_keys, r.attributes])


def test_a_record_fits_the_spec_and_kind_it_was_built_for_only() -> None:
    service = ek.record_input(
        "acme",
        "service",
        SERVICE,
        key="billing",
        aliases=["entity:service/payments"],
        match_values={"ticket": ["BILL"]},
        attributes={"team": "payments", "tier": "1"},
    )
    person = ek.record_input(
        "acme", "person", PERSON, key="ada", match_values={"email": ["ada@example.com"]}
    )
    assert ek.fits_spec("service", SERVICE, service) and ek.fits_spec("person", PERSON, person)
    assert not ek.fits_spec("host", SERVICE, service)
    assert not ek.fits_spec("service", SERVICE.model_copy(update={"context": []}), service)
    no_contact = [ek.MatchKeySpec(name="email")]
    assert not ek.fits_spec("person", PERSON.model_copy(update={"match_keys": no_contact}), person)


TICKET_KEY = "ticket:" + "a" * 64
EMAIL_KEY = "email:" + "b" * 64


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"key": "ada@example.com"}, id="contact-key"),
        pytest.param({"names": ("ada@example.com",)}, id="contact-name"),
        pytest.param({"name_keys": ("w:ada@example.com",)}, id="contact-name-key"),
        pytest.param({"aliases": ("mailto:ada@example.com",)}, id="contact-alias"),
        pytest.param({"lookup_aliases": ("entity:service/ada@example.com",)}, id="contact-lookup"),
        pytest.param({"attributes": (("tier", "ada@example.com"),)}, id="contact-attribute"),
        pytest.param({"partition": "ada@example.com"}, id="contact-partition"),
        pytest.param({"match_keys": ("ticket:ada@example.com",)}, id="match-value-in-clear"),
        pytest.param({"match_keys": ("ticket:BILL",)}, id="match-key-not-hashed"),
        pytest.param({"match_keys": ("a" * 64,)}, id="match-key-without-name"),
        pytest.param({"person_keys": ("ada@example.com",)}, id="person-key-not-hashed"),
        pytest.param({"person_keys": ("c" * 64,)}, id="person-key-of-no-contact-match-key"),
        pytest.param({"key": " billing"}, id="key-not-trimmed"),
        pytest.param({"key": "/x"}, id="key-no-address-holds"),
        pytest.param({"key": "bill\x00ing"}, id="key-control-character"),
        pytest.param({"key": "b" * (ek.KEY_CHARS_MAX + 1)}, id="key-too-long"),
        pytest.param({"aliases": ("entity:service/ payments",)}, id="alias-not-canonical"),
        pytest.param({"lookup_aliases": ("entity:service/ BILL",)}, id="lookup-not-canonical"),
        pytest.param({"names": ("Billing",) * (ek.NAMES_MAX + 1)}, id="too-many-names"),
        pytest.param({"names": ("b" * (ek.NAME_CHARS_MAX + 1),)}, id="name-too-long"),
        pytest.param(
            {"aliases": tuple(f"entity:service/a-{i}" for i in range(ek.ALIASES_MAX + 1))},
            id="too-many-aliases",
        ),
        pytest.param(
            {
                "lookup_aliases": tuple(
                    f"entity:service/t-{i}" for i in range(2 * ek.MATCH_VALUES_MAX + 1)
                )
            },
            id="too-many-lookup-aliases",
        ),
        pytest.param(
            {
                "match_keys": (
                    EMAIL_KEY,
                    *(f"ticket:{i:064x}" for i in range(ek.MATCH_VALUES_MAX + 1)),
                )
            },
            id="too-many-values-of-one-match-key",
        ),
        pytest.param(
            {"attributes": (("tier", "1" * (ek.ATTRIBUTE_CHARS_MAX + 1)),)},
            id="attribute-too-long",
        ),
        pytest.param({"partition": "p" * (ek.PARTITION_CHARS_MAX + 1)}, id="partition-too-long"),
    ],
)
def test_a_record_not_in_the_form_record_input_builds_fits_no_spec(fields: dict[str, Any]) -> None:
    """A writer takes a record whatever built it, so the spec check holds the contact
    rule itself: no value in clear holds a contact, and every match and person key is a
    keyed hash. It holds `record_input`'s bounds too, and takes a key only in the form its
    address holds, so the record is stored under the key its address and aliases name."""
    spec = EntitySpec(
        key_pattern=".+",
        match_keys=[{"name": "ticket"}, {"name": "email", "contact": True}],  # type: ignore[list-item]
        identity_attributes=["tier"],
        person=True,
    )
    record = ek.RecordInput(
        key="billing",
        aliases=("entity:service/payments",),
        lookup_aliases=("entity:service/BILL",),
        match_keys=(TICKET_KEY, EMAIL_KEY),
        person_keys=("b" * 64,),
        attributes=(("tier", "1"),),
    )
    assert ek.fits_spec("service", spec, record)
    assert not ek.fits_spec("service", spec, dataclasses.replace(record, **fields))


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ({"key": ""}, ("key_invalid", "key")),
        ({"key": "Billing"}, ("key_invalid", "key")),
        ({"key": "ops@example.com"}, ("contact_in_clear", "key")),
        ({"partition": "x" * 129}, ("limit", "partition")),
        ({"partition": "ops@example.com"}, ("contact_in_clear", "partition")),
        ({"attributes": {"owner": "x"}}, ("attribute_undeclared", "attributes.owner")),
        ({"attributes": {"tier": "ops@example.com"}}, ("contact_in_clear", "attributes.tier")),
        ({"match_values": {"sku": ["1"]}}, ("match_key_undeclared", "match_values.sku")),
        ({"names": ["n"] * 17}, ("limit", "names")),
        ({"aliases": ["entity:host/a"]}, ("alias_invalid", "aliases")),
    ],
)
def test_a_record_outside_the_spec_is_refused(
    fields: dict[str, Any], refusal: tuple[str, str]
) -> None:
    with pytest.raises(RecordRefused) as refused:
        ek.record_input("acme", "service", SERVICE, **({"key": "billing"} | fields))
    assert (refused.value.reason, refused.value.field) == refusal


def test_the_digest_moves_with_identity_content_only() -> None:
    def record(**fields: Any) -> ek.RecordInput:
        return ek.record_input("acme", "service", SERVICE, key="billing", **fields)

    base = ek.digest(record(names=["Billing"]))
    assert base == ek.digest(record(names=["Billing", "ops@example.com"]))
    assert base != ek.digest(record(names=["Billing v2"]))
    assert base != ek.digest(record(names=["Billing"], attributes={"tier": "2"}))
    # A value changed only in case keeps its match key but not its lookup alias.
    one = record(match_values={"ticket": ["BILL"]})
    two = record(match_values={"ticket": ["bill"]})
    assert one.match_keys == two.match_keys and ek.digest(one) != ek.digest(two)
    assert len(base) == 16
    # Multi-valued columns in another order (a catalogue's unordered read) move nothing.
    values = ["BILL", "PAY", "https://git.example.com/acme/billing"]
    aliases = ["entity:service/payments", "entity:service/ledger"]
    first = record(aliases=aliases, match_values={"ticket": values}, attributes={"tier": "1"})
    again = record(
        aliases=aliases[::-1], match_values={"ticket": values[::-1]}, attributes={"tier": "1"}
    )
    assert first == again and ek.digest(first) == ek.digest(again)


def _record(key: str, *, team: str = "", seen: int = 0) -> EntityRecord:
    t = datetime(2026, 5, 1) + timedelta(seconds=seen)
    return EntityRecord(
        namespace="eng",
        kind="service",
        key=key,
        origin="catalog:repos/list",
        partition="",
        names=(),
        name_keys=(),
        aliases=(),
        match_keys=(),
        attributes={"team": team} if team else {},
        state="live",
        retired_at=None,
        first_seen=t,
        last_seen=t,
        version=1,
    )


def test_a_tie_is_broken_by_context_then_by_recency() -> None:
    a, b = _record("a", team="payments", seen=0), _record("b", team="search", seen=10)
    assert ek.tie_break([a, b], SERVICE, {"team": "search"}).chosen == b
    assert ek.tie_break([a, b], SERVICE, {"team": "search"}).rule == "context:team"
    old, new = _record("a", seen=0), _record("b", seen=601)
    assert ek.tie_break([old, new], SERVICE, {}).chosen == new
    close = _record("c", seen=600)
    assert ek.tie_break([old, close], SERVICE, {}).chosen is None


def _tie(
    records: list[EntityRecord], context: dict[str, str], spec: EntitySpec = SERVICE
) -> tuple[str | None, str | None, list[str]]:
    """The key a tie rule picks, its rule and the keys it keeps as leads."""
    got = ek.tie_break(records, spec, context)
    return (
        got.chosen.key if got.chosen else None,
        got.rule,
        sorted(r.key for r in got.leads),
    )


def test_a_two_way_tie_no_rule_settles_keeps_both_leads_and_names_no_rule() -> None:
    a, b = _record("a", team="search", seen=0), _record("b", team="search", seen=100)
    assert _tie([a, b], {"team": "search"}) == (None, None, ["a", "b"])
    assert _tie([a, b], {"team": "payments"}) == (None, None, ["a", "b"])
    assert _tie([a, b], {}) == (None, None, ["a", "b"])
    c = _record("c", team="payments", seen=0)
    assert _tie([c, b], {"team": "search"}) == ("b", "context:team", [])
    assert _tie([a, _record("d", seen=601)], {}) == ("d", "recency:600", [])


def test_one_context_match_among_three_is_still_the_pick() -> None:
    tied = [
        _record("a", team="payments", seen=0),
        _record("b", team="search", seen=10),
        _record("c", team="infra", seen=5_000),
    ]
    assert _tie(tied, {"team": "search"}) == ("b", "context:team", [])


def test_two_context_matches_among_three_are_the_leads() -> None:
    tied = [
        _record("a", team="payments", seen=5_000),
        _record("b", team="search", seen=0),
        _record("c", team="search", seen=300),
    ]
    assert _tie(tied, {"team": "search"}) == (None, "context:team", ["b", "c"])


def test_the_window_drops_the_records_far_older_than_the_newest() -> None:
    tied = [
        _record("a", seen=0),
        _record("b", seen=100),
        _record("c", seen=2_000),
        _record("d", seen=2_600),
    ]
    assert _tie(tied, {}) == (None, "recency:600", ["c", "d"])
    # No context match: the window narrows every tied record.
    assert _tie(tied, {"team": "search"}) == (None, "recency:600", ["c", "d"])


def test_an_item_without_a_context_value_is_narrowed_by_the_window_alone() -> None:
    tied = [
        _record("a", team="search", seen=0),
        _record("b", team="search", seen=1_000),
        _record("c", team="payments", seen=1_200),
    ]
    assert _tie(tied, {}) == (None, "recency:600", ["b", "c"])
    # With the value, the context keeps a and b, and b is newer than a by more than
    # the window.
    assert _tie(tied, {"team": "search"}) == ("b", "recency:600", [])


def test_context_then_window_narrow_the_leads_and_both_are_named() -> None:
    tied = [
        _record("a", team="payments", seen=3_000),
        _record("b", team="search", seen=0),
        _record("c", team="search", seen=1_500),
        _record("d", team="search", seen=1_800),
    ]
    assert _tie(tied, {"team": "search"}) == (None, "context:team,recency:600", ["c", "d"])


def test_a_rule_without_a_window_narrows_by_no_recency() -> None:
    spec = SERVICE.model_copy(update={"tie_rule": ek.TieRule(context="team")})
    tied = [_record("a", seen=0), _record("b", seen=10_000), _record("c", seen=20_000)]
    assert _tie(tied, {}, spec) == (None, None, ["a", "b", "c"])


def test_an_address_round_trips_and_a_foreign_one_is_none() -> None:
    assert ek.address_of("service", "billing") == "entity:service/billing"
    ref = ek.parse_address("entity:service/billing")
    assert ref is not None and (ref.kind, ref.key) == ("service", "billing")
    assert ek.parse_address("https://example.com/x") is None
    assert ek.parse_address("entity:/billing") is None


@pytest.mark.parametrize(
    ("value", "address"),
    [
        ("entity:service/billing", True),
        (" ENTITY:service/x", True),
        ("billing service", False),
        ("", False),
        (None, False),
    ],
)
def test_an_entity_address_in_a_name_field_is_told_apart(value: str | None, address: bool) -> None:
    assert ek.names_entity_address(value) is address
