"""What the entity suggestion pass plans: a name-only mention gets at most `limit` pairs,
records that share a name without a key pair once, holders of a key that are one identity
pair never while a reused or crowded key pairs its holders, same origin first; a pair both
its records plan is one pair naming the keys of both; nothing chains; the open set of a
mention keeps its best; the cap drops the excess."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

import pytest

from server.knowledge.domain.discussion import normalize_name
from server.memory.domain.entity_blocking import name_keys
from server.memory.domain.entity_kinds import (
    VERIFIED_HOLDERS_MAX,
    EntityRecord,
    EntitySpec,
    pair_ends,
    record_name_keys,
    verified_join,
)
from server.memory.domain.entity_score import name_score
from server.memory.domain.entity_suggest import (
    PairRow,
    keep_open,
    merged,
    name_query_keys,
    over_cap,
    plan_mention,
    plan_record,
)

T0 = datetime(2026, 5, 1)
SPEC = EntitySpec(key_pattern="[a-z][a-z0-9-]{1,62}", suggest_min_score=0.6)
EMAIL = "email:4f0c"
PHONE = "phone:9a1b"


def _record(
    key: str,
    *names: str,
    origin: str = "catalog:people/list",
    match: Sequence[str] = (),
    person: Sequence[str] = (),
) -> EntityRecord:
    return EntityRecord(
        namespace="eng",
        kind="service",
        key=key,
        origin=origin,
        partition="",
        names=names or (key,),
        name_keys=(),
        aliases=(),
        match_keys=tuple(match),
        attributes={},
        state="live",
        retired_at=None,
        first_seen=T0,
        last_seen=T0,
        version=1,
        person_keys=tuple(person),
    )


def _holders(origins: Sequence[str]) -> list[EntityRecord]:
    return [
        _record(f"holder-{i}", f"Holder {i}", origin=o, match=[EMAIL])
        for i, o in enumerate(origins)
    ]


def test_a_name_only_mention_gets_at_most_limit_pairs() -> None:
    pool = [_record(f"billing-{c}", "Billing API") for c in "abcdef"]
    pairs = plan_mention("entity:service/billing api", "service", SPEC, pool, limit=4)
    assert len(pairs) == 4
    assert all(p.pair_kind == "mention_record" for p in pairs)
    assert all(p.mention == "entity:service/billing api" for p in pairs)
    assert [p.other(p.mention) for p in pairs] == [f"entity:service/billing-{c}" for c in "abcd"]


def test_name_twins_with_no_shared_key_pair_once() -> None:
    a, b = _record("billing", "Billing API"), _record("billing-v2", "billing-api")
    pairs = plan_record(a, "service", SPEC, [a, b], {}, limit=4)
    assert [(p.ends, p.pair_kind, p.shared_keys) for p in pairs] == [
        (pair_ends(a.address, b.address), "record_record", ())
    ]


def test_holders_of_one_identity_never_pair() -> None:
    for origins in (["stream:chat", "stream:code-host"], ["stream:chat", "stream:a", "stream:b"]):
        holders = _holders(origins)
        assert verified_join(holders)
        assert plan_record(holders[0], "service", SPEC, [], {EMAIL: holders}, limit=4) == []


def test_a_reused_key_pairs_its_holders_naming_the_key() -> None:
    holders = _holders(["stream:chat", "stream:chat"])
    [pair] = plan_record(holders[0], "service", SPEC, [], {EMAIL: holders}, limit=4)
    assert pair.shared_keys == ("email",)
    assert pair.ends == pair_ends(holders[0].address, holders[1].address)


def test_holders_of_the_records_own_origin_come_first() -> None:
    me, *others = _holders(["stream:chat", "stream:code-host", "stream:chat"])
    got = plan_record(me, "service", SPEC, [], {EMAIL: [me, *others]}, limit=1)
    assert [p.other(me.address) for p in got] == ["entity:service/holder-2"]


def test_a_crowded_key_pairs_at_most_limit_holders() -> None:
    holders = _holders([f"stream:s{i}" for i in range(VERIFIED_HOLDERS_MAX + 1)])
    assert not verified_join(holders)
    got = plan_record(holders[0], "service", SPEC, [], {EMAIL: holders}, limit=4)
    assert len(got) == 4


def test_a_different_between_two_holders_is_no_identity() -> None:
    holders = _holders(["stream:a", "stream:b", "stream:c"])
    assert verified_join(holders)
    apart = {pair_ends(holders[0].address, holders[2].address)}
    assert not verified_join(holders, apart)


def test_a_pair_both_its_records_plan_names_the_keys_of_both_once() -> None:
    """Each record keeps the holders it ranks first of a key, so the two records of a
    pair can each plan it with other keys: merged, the pair names every one, once."""
    me = _record("a1", match=[EMAIL, PHONE], person=["pk-1"])
    other = _record("c3", match=[EMAIL, PHONE], person=["pk-2"])
    third = _record("b2", match=[PHONE])
    holders = {EMAIL: [me, other], PHONE: [me, third, other]}
    planned = [
        p for r in (me, third, other) for p in plan_record(r, "service", SPEC, [], holders, limit=1)
    ]
    assert [p.shared_keys for p in planned if p.ends == pair_ends(me.address, other.address)] == [
        ("email",),
        ("email", "phone"),
    ]
    assert [(p.ends, p.shared_keys, p.person_keys) for p in merged(planned)] == [
        (pair_ends(me.address, third.address), ("phone",), ("pk-1",)),
        (pair_ends(me.address, other.address), ("email", "phone"), ("pk-1", "pk-2")),
    ]


def test_suggestions_never_chain() -> None:
    a = _record("a", "billing gateway")
    b = _record("b", "billing gateway api")
    c = _record("c", "gateway api")
    pool = [a, b, c]
    planned = {p.ends for r in pool for p in plan_record(r, "service", SPEC, pool, {}, limit=4)}
    assert planned == {pair_ends(a.address, b.address), pair_ends(b.address, c.address)}


def test_a_pair_names_the_person_keys_of_its_records() -> None:
    a = _record("ada", "Ada Lovelace", person=["pk-1"])
    b = _record("ada-l", "Lovelace, Ada", person=["pk-2"])
    [pair] = plan_record(a, "service", SPEC, [a, b], {}, limit=4)
    assert pair.person_keys == ("pk-1", "pk-2")


def _open(mention: str, record: str, score: float) -> PairRow:
    left, right = pair_ends(mention, record)
    return PairRow(
        namespace="eng",
        kind="service",
        left=left,
        right=right,
        decision_id="",
        pair_kind="mention_record",
        state="open",
        name_score=score,
        shared_keys=(),
        co_mentions=0,
        person_keys=(),
        keep="",
        reason="",
        opened_at=T0,
        decided_at=None,
        revoked_at=None,
        version=1,
    )


def test_the_open_set_of_a_mention_keeps_its_best() -> None:
    mention = "entity:service/billing api"
    weak = _open(mention, "entity:service/billing-z", 0.7)
    strong = _open(mention, "entity:service/billing-y", 0.9)
    pool = [_record("billing-a", "Billing API")]
    planned = plan_mention(mention, "service", SPEC, pool, limit=2)
    write, drop = keep_open([weak, strong], planned, limit=2)
    assert write == planned and drop == [weak]
    write, drop = keep_open([weak, strong], planned, limit=3)
    assert write == planned and drop == []


def test_the_cap_names_the_excess() -> None:
    assert over_cap(10_050, 10_000) == 50
    assert over_cap(9_000, 10_000) == 0


@pytest.mark.parametrize(
    ("stored", "mention"),
    [
        ("Ada Lovelace", "Lovelace, Ada"),
        ("Ada Lovelace", "Lovelace,Ada"),
        ("Lovelace,Ada", "Ada Lovelace"),
        ("ada.lovelace", "Lovelace;Ada"),
    ],
)
def test_a_name_reads_the_keys_a_reordered_name_is_filed_under(stored: str, mention: str) -> None:
    """The blocking read splits words as the scorer does, every punctuation mark
    splitting, so a pair the scorer rates 1.0 always enters the pool."""
    filed = set(record_name_keys(normalize_name(stored)))
    assert filed & set(name_query_keys([mention]))
    assert name_score([stored], [mention]) == 1.0


def test_a_record_files_its_name_under_its_blocking_keys_and_its_words() -> None:
    blocking = [f"{k.kind}:{k.key}" for k in name_keys("lovelace,ada")]
    assert record_name_keys("lovelace,ada") == [*blocking, "t:lovelace", "t:ada"]
    assert record_name_keys("ada") == [f"{k.kind}:{k.key}" for k in name_keys("ada")]
