"""What the entity suggestion pass plans: a name-only mention gets at most `limit` pairs,
past those a decision or a drop holds; records that share a name without a key pair once,
holders of a key that are one identity pair never while a reused or crowded key pairs its
holders, same origin first; a pair names the same keys whichever of its records plans it,
and is kept once; nothing chains; the open set of a mention keeps its best, ranks an open
pair its new plan leaves out past the planned ones unless the pool came back full, and
drops an open pair its new evidence ranks out; the cap drops the excess."""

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
    PairEvidence,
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


def test_a_mention_plans_past_its_shut_pairs() -> None:
    """A record whose pair with the mention a decision or a drop holds takes none of the
    mention's places: the next best are planned in its stead."""
    mention = "entity:service/billing api"
    pool = [_record(f"billing-{c}", "Billing API") for c in "abcdef"]
    closed = {r.address for r in pool[:2]}
    pairs = plan_mention(mention, "service", SPEC, pool, limit=4, closed=closed)
    assert [p.other(p.mention) for p in pairs] == [f"entity:service/billing-{c}" for c in "cdef"]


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


def test_a_pair_names_the_same_keys_whichever_record_plans_it() -> None:
    """Each record keeps the holders it ranks first of a key, but a pair names every key
    both its records hold whose holders are not one identity: the two records plan it
    alike, so a pass where only one of them changed states what both would, and the
    pair is kept once."""
    me = _record("a1", match=[EMAIL, PHONE], person=["pk-1"])
    other = _record("c3", match=[EMAIL, PHONE], person=["pk-2"])
    third = _record("b2", match=[PHONE])
    holders = {EMAIL: [me, other], PHONE: [me, third, other]}
    by_side = {
        r.key: plan_record(r, "service", SPEC, [], holders, limit=1) for r in (me, third, other)
    }
    pair = pair_ends(me.address, other.address)
    [mine] = [p for p in by_side["a1"] if p.ends == pair]
    assert [p for p in by_side["c3"] if p.ends == pair] == [mine]
    planned = [p for plans in by_side.values() for p in plans]
    assert [(p.ends, p.shared_keys, p.person_keys) for p in merged(planned)] == [
        (pair_ends(me.address, third.address), ("phone",), ("pk-1",)),
        (pair, ("email", "phone"), ("pk-1", "pk-2")),
    ]


def test_a_pair_leaves_out_a_key_its_records_hold_as_one_identity() -> None:
    me = _record("a1", origin="stream:chat", match=[EMAIL, PHONE])
    other = _record("c3", origin="stream:code-host", match=[EMAIL, PHONE])
    reused = _record("b2", origin="stream:chat", match=[PHONE])
    holders = {EMAIL: [me, other], PHONE: [me, reused, other]}
    assert verified_join(holders[EMAIL]) and not verified_join(holders[PHONE])
    for side, end in ((me, other), (other, me)):
        [pair] = [
            p
            for p in plan_record(side, "service", SPEC, [], holders, limit=4)
            if p.other(side.address) == end.address
        ]
        assert pair.shared_keys == ("phone",)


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


def _planned(mention: str, record: str, score: float) -> PairEvidence:
    ends = pair_ends(mention, record)
    return PairEvidence("service", *ends, "mention_record", score, mention=mention)


def test_an_open_pair_its_plan_leaves_out_ranks_past_the_planned() -> None:
    """An open pair a mention's new plan leaves out, its record renamed or retired since,
    ranks past every planned pair whatever its stored score: it is dropped and the
    planned pairs keep their places."""
    mention = "entity:service/billing api"
    stale = _open(mention, "entity:service/x", 0.95)
    held = _open(mention, "entity:service/p", 0.8)
    q, p = _planned(mention, "entity:service/q", 0.85), _planned(mention, "entity:service/p", 0.8)
    write, drop = keep_open([stale, held], [q, p], limit=2)
    assert write == [q, p] and drop == [stale]
    write, drop = keep_open([stale, held], [q, p], limit=3)
    assert write == [q, p] and drop == []


def test_an_open_pair_planned_again_past_the_set_is_dropped() -> None:
    """Past a full pool, an open pair the plan leaves out keeps its stored score, its
    record perhaps past the pool; a pair planned again ranks by its new evidence and,
    past the mention's open set, its open row is dropped, so the mention never holds more
    than `limit` open."""
    mention = "entity:service/billing api"
    unread = _open(mention, "entity:service/x", 0.95)
    held = _open(mention, "entity:service/p", 0.8)
    q, p = _planned(mention, "entity:service/q", 0.85), _planned(mention, "entity:service/p", 0.8)
    write, drop = keep_open([unread, held], [q, p], limit=2, full_pools={mention})
    assert write == [q] and drop == [held]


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
