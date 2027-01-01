"""The person erasure's entity step and its census.

The step deletes the mention links, then the alias rows from both tables, each predicate's
keys read from the table whose sort key serves it and deleted there last, then the pair
rows, then the user's principal off the pairs left, and the records last, once no row they
anchor is left. An alias or pair row goes by an address only in the namespace where it is
the person's, and the rows of someone else's decision the plan keeps stay, with its pair's
suggestion row. Every list binds at most a thousand values, as parameters, and no statement
ORs two columns. A count leaves out what an earlier statement of its round matched on its
table, so it counts a row once, while a delete leaves out nothing. Under a reach, every
statement binds it.

The user census counts the records and pairs by the person keys of the user's verified
emails, which a user-scope census cannot leave out, and those keys are the ones a record
holding the same email stores and a speaker scope keys. A user saga pins them at its start,
in its ledger row and its Postgres ledger row, so its census, a resume and a replay after a
ClickHouse restore still key them once the directory unties the emails."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime
from typing import Any

import pytest

from server.core import keyed_hash
from server.core.errors import BackendUnavailableError, LoomServerError
from server.core.leases import LeaseUnavailable
from server.erasure.app import saga_steps
from server.erasure.domain import receipts
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import census
from server.erasure.store import steps_entities as steps
from server.erasure.store.predicates import ENTITY_PAIR_PERSON, ENTITY_PERSON, NS_EQ
from server.knowledge.domain.item_links import (
    ALIAS_OWNERS_TABLE,
    ALIAS_TABLE,
    ENDS_TABLE,
    LINK_TABLE,
)
from server.knowledge.domain.link_checks import TABLE as CHECKS_TABLE
from server.memory.app import entity_key
from server.memory.app import entity_person_erasure as plans
from server.memory.domain import entity_kinds as ek
from server.memory.domain.person_identity import email_keys
from tests.unit import speaker_world as sw
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
ADA = "entity:employee/ada"
REACH = " AND namespace IN {reach:Array(String)}"


@pytest.fixture(autouse=True)
def entity_hash_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


class Deletes:
    """The deletes the step's statements send, in order, each as (table, where, params);
    an alias delete as the tables it deletes from, in order, and the table it reads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sent: list[tuple[Any, str, dict[str, Any]]] = []

        async def delete_scoped(table: str, **kw: Any) -> int:
            self.sent.append((table, kw["scope_where"], kw["params"]))
            return 1

        async def delete_whole_keys(
            ch: Any,
            tables: Any,
            key: Any,
            where: str,
            params: dict[str, Any],
            *,
            kept: Any,
            read: Any,
        ) -> int:
            assert kept == ("", {})  # an entity or decision owner is no document a hold keeps
            self.sent.append(((*tables, f"read {''.join(read)}"), where, params))
            return 2

        monkeypatch.setattr(steps, "delete_scoped", delete_scoped)
        monkeypatch.setattr(steps, "delete_whole_keys", delete_whole_keys)


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> Deletes:
    return Deletes(monkeypatch)


def _dependents(**over: Any) -> steps.Dependents:
    return steps.Dependents(
        **{
            "address_keys": [7, 3],
            "owners": [("eng", ADA), ("eng", "decision:d1")],
            "keyed": [("eng", 7), ("eng", 3)],
            "ends": [("eng", ADA), ("eng", "entity:employee/ada-l")],
            "kept_rows": [],
            "contact_keys": ["k1"],
            "reach": None,
        }
        | over
    )


async def test_the_dependents_go_mentions_then_aliases_then_pairs(deletes: Deletes) -> None:
    got = await steps.delete_entity_dependents(ORG, _dependents(), ch=RecordingCH())  # type: ignore[arg-type]
    assert [t for t, _, _ in deletes.sent] == [
        ENDS_TABLE,
        ENDS_TABLE,
        LINK_TABLE,
        CHECKS_TABLE,  # after its links: the check pass's erasure fence reads them gone
        # by owner, read on the owner-keyed copy's sort key, which goes last
        (ALIAS_TABLE, ALIAS_OWNERS_TABLE, f"read {ALIAS_OWNERS_TABLE}"),
        # by alias key, read on loom.address_aliases' sort key, which goes last
        (ALIAS_OWNERS_TABLE, ALIAS_TABLE, f"read {ALIAS_TABLE}"),
        steps.PAIRS_TABLE,
        steps.PAIRS_TABLE,
        steps.PAIRS_TABLE,
    ]
    keys = "{address_keys:Array(UInt64)}"
    # each column on its own; a delete leaves out nothing, since what an earlier one
    # deleted is gone
    assert [w for _, w, _ in deletes.sent[:4]] == [
        f"relation = 'mentions' AND end_key IN {keys}",
        f"relation = 'mentions' AND other_key IN {keys}",
        f"relation = 'mentions' AND to_key IN {keys}",
        # a check row is keyed as its link is
        f"relation = 'mentions' AND to_key IN {keys}",
    ]
    assert all(p == {"address_keys": [3, 7]} for _, _, p in deletes.sent[:4])
    # an alias row owned by a planned owner, or keyed by a planned address in its namespace
    owned = "(namespace, owner_uri) IN {owners:Array(Tuple(String, String))}"
    keyed = "(namespace, alias_key) IN {keyed:Array(Tuple(String, UInt64))}"
    entity = "startsWith(canonical_address, 'entity:') AND "
    assert [w for _, w, _ in deletes.sent[4:6]] == [f"{entity}{owned}", f"{entity}{keyed}"]
    # the keyed delete reaches a row a planned owner owns, whose owner-keyed copy the delete
    # by owner could not read
    assert deletes.sent[5][2] == {"keyed": [("eng", 3), ("eng", 7)], "org": ORG}
    # a pair row naming a planned address in its namespace at either end, or holding a
    # person key
    left = "(namespace, left_address) IN {ends:Array(Tuple(String, String))}"
    right = "(namespace, right_address) IN {ends:Array(Tuple(String, String))}"
    assert [w for _, w, _ in deletes.sent[6:]] == [
        left,
        right,
        "hasAny(person_keys, {contact_keys:Array(String)})",
    ]
    assert deletes.sent[-1][2] == {"contact_keys": ["k1"]}
    assert got == {
        ENDS_TABLE: 2,
        LINK_TABLE: 1,
        CHECKS_TABLE: 1,
        ALIAS_TABLE: 4,
        steps.PAIRS_TABLE: 3,
    }


async def test_every_list_binds_at_most_a_thousand_values(deletes: Deletes) -> None:
    keys = list(range(1, 2_501))
    ends = [("eng", f"entity:employee/p{i:05}") for i in range(1_500)]
    await steps.delete_entity_dependents(
        ORG,
        _dependents(address_keys=keys, keyed=[("eng", k) for k in keys], ends=ends, owners=[]),
        ch=RecordingCH(),  # type: ignore[arg-type]
    )
    bound = [v for _, _, p in deletes.sent for v in p.values() if isinstance(v, list)]
    assert all(len(b) <= steps.DELETE_BATCH for b in bound)
    tables = [t if isinstance(t, str) else t[-1] for t, _, _ in deletes.sent]
    read = f"read {ALIAS_TABLE}"
    assert [tables.count(t) for t in (ENDS_TABLE, LINK_TABLE, CHECKS_TABLE, read)] == [6, 3, 3, 3]
    for table in (LINK_TABLE, CHECKS_TABLE):
        assert (
            sorted(k for t, _, p in deletes.sent if t == table for k in p["address_keys"]) == keys
        )
    # each batch's checks go right after its links
    assert [t for t in tables if t in (LINK_TABLE, CHECKS_TABLE)] == [
        LINK_TABLE,
        CHECKS_TABLE,
    ] * 3
    # the pair rows' rounds: each end of the ends' two batches, the person keys in the
    # first round alone
    pairs = [p for t, _, p in deletes.sent if t == steps.PAIRS_TABLE]
    assert [sorted(p) for p in pairs] == [["ends"], ["ends"], ["contact_keys"]] + [["ends"]] * 2
    assert sorted({e for p in pairs for e in p.get("ends", ())}) == ends


async def test_under_a_reach_every_statement_binds_it_and_with_none_none_does(
    deletes: Deletes,
) -> None:
    for reach in (["eng"], None):
        deletes.sent.clear()
        await steps.delete_entity_dependents(ORG, _dependents(reach=reach), ch=RecordingCH())  # type: ignore[arg-type]
        await steps.delete_entity_records_of(
            ORG,
            [("eng", "employee", "ada")],
            [],
            ["k1"],
            "ada",
            reach,
            ch=RecordingCH(),  # type: ignore[arg-type]
        )
        assert len(deletes.sent) == 12
        for _, where, params in deletes.sent:
            assert where.endswith(REACH) == (reach is not None)
            assert params.get("reach") == reach


async def test_no_value_is_written_into_a_statement(deletes: Deletes) -> None:
    await steps.delete_entity_dependents(ORG, _dependents(reach=["eng"]), ch=RecordingCH())  # type: ignore[arg-type]
    await steps.delete_entity_records_of(
        ORG,
        [("eng", "employee", "ada")],
        [],
        ["k1"],
        "ada",
        ["eng"],
        ch=RecordingCH(),  # type: ignore[arg-type]
    )
    for _, where, _ in deletes.sent:
        for value in ("ada", "k1", "decision:d1", "eng", "7"):
            assert value not in where.replace("{", " ").replace("}", " ").split(), where
        assert "entity:employee" not in where


async def test_the_records_go_joined_then_own_by_key_then_by_the_person(deletes: Deletes) -> None:
    own, joined = [("eng", "employee", "ada")], [("eng", "employee", "ada-chat")]
    n = await steps.delete_entity_records_of(
        ORG, own, joined, ["k1"], "ada", None, ch=RecordingCH()
    )  # type: ignore[arg-type]
    assert n == 4
    assert [p.get("refs") for _, _, p in deletes.sent] == [joined, own, None, None]
    # each record column on its own, through its index
    assert [w for _, w, _ in deletes.sent[2:]] == [
        "hasAny(person_keys, {contact_keys:Array(String)})",
        "user_id = {uid:String}",
    ]
    deletes.sent.clear()
    # a speaker erasure has no user id; with neither a key nor a user nothing is found
    await steps.delete_entity_records_of(ORG, own, [], ["k1"], None, None, ch=RecordingCH())  # type: ignore[arg-type]
    assert not any("user_id" in w for _, w, _ in deletes.sent)
    deletes.sent.clear()
    await steps.delete_entity_records_of(ORG, [], [], [], None, None, ch=RecordingCH())  # type: ignore[arg-type]
    assert deletes.sent == []


async def test_the_rows_left_count_each_alias_row_in_the_table_its_statement_reads() -> None:
    def left(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"n": int(" FROM loom.address_alias" in sql)}]

    ch = RecordingCH().on("SELECT count() AS n", left)
    got = await steps.entity_dependents_left(ORG, _dependents(), ch=ch)  # type: ignore[arg-type]
    assert got == {
        LINK_TABLE: 0,
        ENDS_TABLE: 0,
        CHECKS_TABLE: 0,
        ALIAS_TABLE: 1,  # the keyed rows
        ALIAS_OWNERS_TABLE: 1,  # the owned rows
        steps.PAIRS_TABLE: 0,
    }
    counted = [t for c in ch.calls for t in steps.DEPENDENT_TABLES if f"FROM {t} " in c.sql]
    # a count per statement, on the table it reads: two of the end rows, one of the
    # links and one of their checks, one of each alias table and three of the pairs
    assert counted == [
        ENDS_TABLE,
        ENDS_TABLE,
        LINK_TABLE,
        CHECKS_TABLE,
        ALIAS_OWNERS_TABLE,
        ALIAS_TABLE,
        *[steps.PAIRS_TABLE] * 3,
    ]
    owned, keyed = (c for c in ch.calls if " FROM loom.address_alias" in c.sql)
    assert "(namespace, owner_uri) IN" in owned.sql and "alias_key" not in owned.sql
    # each alias table counts its own rows: no owner leaves a keyed row out
    assert keyed.sql.endswith("(namespace, alias_key) IN {keyed:Array(Tuple(String, UInt64))}")
    # on one table, a count leaves out what an earlier statement of its round matched
    keys = "{address_keys:Array(UInt64)}"
    by_left = "(namespace, left_address) IN {ends:Array(Tuple(String, String))}"
    by_right = "(namespace, right_address) IN {ends:Array(Tuple(String, String))}"
    by_keys = "hasAny(person_keys, {contact_keys:Array(String)})"
    assert [c.sql.split(" WHERE org = {org:String} AND ")[1] for c in ch.calls[:2]] == [
        f"relation = 'mentions' AND end_key IN {keys}",
        f"relation = 'mentions' AND other_key IN {keys} AND NOT (end_key IN {keys})",
    ]
    assert [c.sql.split(" WHERE org = {org:String} AND ")[1] for c in ch.calls[6:]] == [
        by_left,
        f"{by_right} AND NOT ({by_left})",
        f"{by_keys} AND NOT ({by_left}) AND NOT ({by_right})",
    ]
    assert ch.calls[-1].params["ends"] == [("eng", ADA), ("eng", "entity:employee/ada-l")]


async def test_the_pair_rows_of_a_kept_decision_stay(deletes: Deletes) -> None:
    """Someone else's decisions the plan keeps, with their pair's suggestion row: the pair
    deletes and counts by address leave those rows out by key, bound as one list in every
    batch; the person keys still reach them. With none kept, no statement names the list."""
    kept = (
        "AND (namespace, left_address, right_address, decision_id)"
        " NOT IN {kept_rows:Array(Tuple(String, String, String, String))}"
    )
    pair = ("eng", ADA, "entity:employee/al")
    rows = [(*pair, "m2"), (*pair, ""), (*pair, "m1")]
    ends = [("eng", f"entity:employee/p{i:05}") for i in range(1_500)]
    await steps.delete_entity_dependents(
        ORG,
        _dependents(ends=ends, kept_rows=rows),
        ch=RecordingCH(),  # type: ignore[arg-type]
    )
    pairs = [(w, p) for t, w, p in deletes.sent if t == steps.PAIRS_TABLE]
    by_address = [(w, p) for w, p in pairs if "contact_keys" not in p]
    assert len(by_address) == 4
    assert all(w.endswith(kept) and p["kept_rows"] == sorted(rows) for w, p in by_address)
    assert [w for w, p in pairs if "contact_keys" in p] == [
        "hasAny(person_keys, {contact_keys:Array(String)})"
    ]
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}])
    await steps.entity_dependents_left(ORG, _dependents(kept_rows=rows), ch=ch)  # type: ignore[arg-type]
    counted = [c for c in ch.calls if "FROM loom.entity_pairs " in c.sql]
    # each by-address count, and the leaving out of what one counted
    assert [c.sql.count(kept) for c in counted] == [1, 2, 2]
    deletes.sent.clear()
    await steps.delete_entity_dependents(ORG, _dependents(), ch=RecordingCH())  # type: ignore[arg-type]
    assert not any("kept_rows" in w or "kept_rows" in p for _, w, p in deletes.sent)


async def test_the_records_bind_at_most_a_thousand_person_keys_a_statement(
    deletes: Deletes,
) -> None:
    keys = [f"k{i:04}" for i in range(2_500)]
    await steps.delete_entity_records_of(ORG, [], [], keys, "ada", None, ch=RecordingCH())  # type: ignore[arg-type]
    bound = [p["contact_keys"] for _, _, p in deletes.sent if "contact_keys" in p]
    assert [len(b) for b in bound] == [1_000, 1_000, 500]
    assert sorted(k for b in bound for k in b) == keys
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}])
    await steps.entity_records_left(ORG, [], [], keys, None, None, ch=ch)  # type: ignore[arg-type]
    assert [len(c.params["contact_keys"]) for c in ch.calls] == [1_000, 1_000, 500]


async def test_the_records_left_are_counted_once_over_every_predicate() -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 2}])
    own, joined = [("eng", "employee", "ada")], [("eng", "employee", "ada-chat")]
    n = await steps.entity_records_left(ORG, own, joined, ["k1"], "ada", ["eng"], ch=ch)  # type: ignore[arg-type]
    refs = "(namespace, kind, key) IN {refs:Array(Tuple(String, String, String))}"
    keys = "hasAny(person_keys, {contact_keys:Array(String)})"
    assert n == 6
    assert [c.sql.split(" AND ", 1)[1] for c in ch.calls] == [
        f"({refs}){REACH}",
        f"({keys} AND NOT ({refs})){REACH}",
        f"(user_id = {{uid:String}} AND NOT ({refs}) AND NOT ({keys})){REACH}",
    ]
    assert all(c.params["refs"] == sorted(own + joined) for c in ch.calls)


class Step:
    """`erase_entity_person` over stand-ins for its plan, deletes and counts, in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.left: dict[str, int] = {}
        self.plan = plans.PersonPlan(
            own=(("eng", "employee", "ada"),),
            ends=frozenset({("eng", ADA)}),
            end_keys=(("eng", 7),),
            address_keys=(7,),
            alias_owners=(("eng", ADA),),
            kept_rows=(("eng", ADA, "entity:employee/al", "m1"),),
        )
        self.reach: list[Any] = []

        async def plan(org: str, keys: Any, *, user_id: Any, namespaces: Any) -> Any:
            self.calls.append("plan")
            self.reach.append(namespaces)
            return self.plan

        async def dependents(org: str, rows: steps.Dependents) -> dict[str, int]:
            self.calls.append("dependents")
            self.reach.append(rows.reach)
            assert rows.address_keys == (7,) and rows.owners == (("eng", ADA),)
            assert (rows.keyed, rows.ends) == ((("eng", 7),), [("eng", ADA)])
            assert rows.kept_rows == (("eng", ADA, "entity:employee/al", "m1"),)
            return dict.fromkeys((ENDS_TABLE, LINK_TABLE, ALIAS_TABLE, steps.PAIRS_TABLE), 1)

        async def scrub(org: str, spellings: Any) -> int:
            self.calls.append("scrub")
            return 1

        async def left(org: str, rows: steps.Dependents) -> dict[str, int]:
            self.calls.append("left")
            return dict(self.left)

        async def records(org: str, own: Any, joined: Any, keys: Any, uid: Any, reach: Any) -> int:
            self.calls.append("records")
            self.reach.append(reach)
            return 2

        monkeypatch.setattr(plans, "plan", plan)
        monkeypatch.setattr(steps, "delete_entity_dependents", dependents)
        monkeypatch.setattr(saga_steps.ledger_steps, "scrub_entity_pairs_by_user", scrub)
        monkeypatch.setattr(steps, "entity_dependents_left", left)
        monkeypatch.setattr(steps, "delete_entity_records_of", records)


async def test_the_step_deletes_the_records_last(monkeypatch: pytest.MonkeyPatch) -> None:
    step = Step(monkeypatch)
    n = await saga_steps.erase_entity_person(ORG, ["k1"], user_id="ada", spellings=["ada"])
    assert step.calls == ["plan", "dependents", "scrub", "left", "records"]
    assert n == 7 and step.reach == [None, None, None]
    step.calls.clear()
    step.reach.clear()
    await saga_steps.erase_entity_person(ORG, ["k1"], user_id=None, namespaces=["eng"])
    assert step.calls == ["plan", "dependents", "left", "records"]  # no principal to scrub
    assert step.reach == [["eng"], ["eng"], ["eng"]]


async def test_a_row_left_after_its_delete_keeps_the_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = Step(monkeypatch)
    step.left = {ALIAS_TABLE: 0, ALIAS_OWNERS_TABLE: 1}
    with pytest.raises(BackendUnavailableError) as kept:
        await saga_steps.erase_entity_person(ORG, ["k1"], user_id="ada")
    assert str(kept.value).endswith(str({ALIAS_OWNERS_TABLE: 1}))
    assert "records" not in step.calls


# ---- the census ----


def test_the_census_counts_the_records_and_pairs_by_the_persons_keys() -> None:
    rows = {s.table: s for s in census._CENSUS}
    records, pairs = rows["loom.entity_records"], rows["loom.entity_pairs"]
    assert records.user_pred == ENTITY_PERSON and pairs.user_pred == ENTITY_PAIR_PERSON
    assert records.counted("user_id") == (
        ek.PERSON_KEYS_SQL,
        f"{ek.USER_RECORD_SQL} AND NOT ({ek.PERSON_KEYS_SQL})",
    )
    assert records.counted("namespace") == (NS_EQ,)
    assert pairs.counted("user_id") == (ENTITY_PAIR_PERSON,)
    assert {records.user_step, pairs.user_step} == {"entity.erase_person"}
    assert {s.speaker_step for t, s in rows.items() if t in steps.DEPENDENT_TABLES} == {
        "speaker.entities"
    }


def test_a_row_the_scope_does_not_count_has_no_branch_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row's user branches are counted where its predicate is not, such as a
    row filled only under the Postgres authority while that authority is off."""
    records = next(s for s in census._CENSUS if s.table == "loom.entity_records")
    held = dataclasses.replace(records, pg_only=True)
    monkeypatch.setattr(census.pg, "enabled", lambda: False)
    assert held.predicate("user_id") is None
    assert held.counted("user_id") == ()


async def test_a_user_census_binds_the_contact_keys_and_cannot_leave_them_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_copies(*a: Any, **kw: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(census, "copy_residue", no_copies)
    ch = RecordingCH(strict=False)
    ch.on("FROM loom.entity_records", [{"n": 2}], times=1).on(
        "FROM loom.entity_records", [{"n": 3}]
    )
    with pytest.raises(TypeError, match="contact keys"):
        await census.table_residue(ORG, "user_id", "ada", ch=ch, spellings=["ada"])  # type: ignore[arg-type]
    out = await census.table_residue(
        ORG,
        "user_id",
        "ada",
        ch=ch,  # type: ignore[arg-type]
        spellings=["ada"],
        contact_keys=["k1"],
    )
    assert out["loom.entity_records"] == 5
    keys, user = ch.statements("FROM loom.entity_records")
    # each column through its own index: no statement ORs the two
    assert keys.sql.endswith(f"AND {ek.PERSON_KEYS_SQL}") and ek.USER_RECORD_SQL not in keys.sql
    assert user.sql.endswith(f"AND {ek.USER_RECORD_SQL} AND NOT ({ek.PERSON_KEYS_SQL})")
    assert all(
        s.params["contact_keys"] == ["k1"] and s.params["uid"] == "ada" for s in (keys, user)
    )


# ---- the keys ----


class Directory:
    """One account's directory: `verified` are its verified emails, and `CLAIMED` an email
    it stores unverified. No other account holds a spelling of it."""

    CLAIMED = "ana@old.example.com"

    def __init__(self, monkeypatch: pytest.MonkeyPatch, verified: list[str]) -> None:
        from server.auth import alias_rows, aliases

        self.ensured = 0
        self.unloaded = False
        self.verified = verified
        # An address the account only claims: a revocation reaches it, no user step does.
        self.claimed = [self.CLAIMED]
        # The addresses of the user's own verified aliases.
        self.aliased: list[str] = []
        # The ledger rows of the user's erasures left waiting for a reconcile, and each
        # read of them a pin made.
        self.waiting: list[dict[str, Any]] = []
        self.ledger_reads: list[tuple[Any, ...]] = []

        async def waiting(org: str, scope_type: str, scope_value: str, *, until: Any) -> Any:
            self.ledger_reads.append((org, scope_type, scope_value, until))
            return [dict(row) for row in self.waiting]

        async def verified_spellings(org: str, subject: str, **kw: Any) -> list[str]:
            return [subject, *self.verified]

        async def spellings(org: str, subject: str, **kw: Any) -> list[str]:
            return [subject, *self.verified, *self.claimed]

        async def verified_tie(org: str, subject: str, **kw: Any) -> tuple[list[str], bool]:
            return [subject, *self.verified], True

        async def addresses_of(org: str, names: Any, ch: Any) -> list[str]:
            return sorted(set(names) & {"ana", *(a.lower() for a in self.verified)})

        async def verified_pairs(org: str, persons: Any, ch: Any) -> list[tuple[str, str]]:
            return [(person, a) for person in sorted(persons) for a in self.aliased]

        async def admitted(org: str, pairs: Any, ch: Any, **kw: Any) -> dict[Any, str]:
            return {pair: pair[0] for pair in pairs}

        async def holders(org: str, names: list[str], ch: Any) -> dict[str, set[str]]:
            # One account holds the id and each verified email; none holds the claimed one.
            return {name: {"ana"} for name in names if name != self.CLAIMED}

        async def ensure() -> None:
            self.ensured += 1
            if self.unloaded:
                raise keyed_hash.EntityKeyUnavailable("not loaded")

        monkeypatch.setattr(aliases, "verified_spellings", verified_spellings)
        monkeypatch.setattr(aliases, "spellings", spellings)
        monkeypatch.setattr(aliases, "verified_tie", verified_tie)
        monkeypatch.setattr(alias_rows, "addresses_of", addresses_of)
        monkeypatch.setattr(alias_rows, "verified_pairs", verified_pairs)
        monkeypatch.setattr(alias_rows, "admitted", admitted)
        monkeypatch.setattr(saga_steps, "_default_client", lambda: None)
        monkeypatch.setattr(saga_steps.alias_rows, "holders_of", holders)
        monkeypatch.setattr(saga_steps.erasure_ledger, "waiting", waiting)
        monkeypatch.setattr(entity_key, "ensure", ensure)


async def test_the_keys_are_the_verified_emails_and_match_a_record_and_a_speaker_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Directory(monkeypatch, ["Ana@Acme.com"])
    keys = await saga_steps.verified_contact_keys(sw.ORG, "ana")
    assert keys == keyed_hash.contact_keys([person_hash(sw.ORG, "email", "ana@acme.com")])
    # The user's spellings hold no email the account only claims, and no key is drawn from it.
    assert Directory.CLAIMED not in await saga_steps.folded_spellings(sw.ORG, "ana")
    assert await saga_steps.census_contact_keys(sw.ORG, "user_id", "ana") == keys
    assert await saga_steps.census_contact_keys(sw.ORG, "namespace", "eng") == []
    spec = ek.EntitySpec(
        key_pattern="[a-z]+",
        match_keys=[{"name": "email", "contact": True}],  # type: ignore[list-item]
        person=True,
    )
    record = ek.record_input(
        sw.ORG, "employee", spec, key="ana", match_values={"email": [" ANA@acme.com "]}
    )
    assert list(record.person_keys) == keys
    run = sw.run_of(sw.stored(sw.request(emails=["ana@ACME.com"])))
    assert keyed_hash.contact_keys(run.scope.emails) == keys


async def test_a_root_rotation_keeps_the_keys_a_record_written_before_it_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entity hash key is sealed under the sealing root, never derived from it: after
    the root is replaced, the key's row resealed with the old root as the previous one,
    and the previous one unset, the person keys a user erasure binds and the match key of
    a verified login are those a record written before the rotation holds, so the erasure
    still finds the record and a mention of the login still reaches it."""
    from server.auth import aliases
    from server.cli import secrets as cli_secrets
    from server.core import sealed_columns, sealed_keys
    from server.core.secrets_at_rest import seal
    from server.settings import settings

    monkeypatch.setattr(settings, "sealing_secret", "old-root")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    table = {"sealed": seal(entity_key.KEY.purpose, "cd" * 32)}

    async def stored(key: Any, **_: Any) -> str:
        return table["sealed"]

    async def verified_spellings(org: str, subject: str, **_: Any) -> list[str]:
        return [subject, "ana@acme.com"]

    monkeypatch.setattr(sealed_keys, "stored", stored)
    monkeypatch.setattr(aliases, "verified_spellings", verified_spellings)
    # The user's spellings keep the verified email: no other account holds it.
    monkeypatch.setattr(saga_steps, "folded_spellings", verified_spellings)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    spec = ek.EntitySpec(
        key_pattern="[a-z]+",
        match_keys=[{"name": "email", "contact": True}, {"name": "login"}],  # type: ignore[list-item]
        person=True,
    )
    values = {"email": ["ana@acme.com"], "login": ["ana-l"]}
    await entity_key.ensure()
    before = ek.record_input(ORG, "employee", spec, key="ana", match_values=values)
    monkeypatch.setattr(settings, "sealing_secret", "new-root")
    monkeypatch.setattr(settings, "sealing_secret_previous", "old-root")
    [(path, purpose)] = [
        (c.path, c.purpose) for c in sealed_columns.STORED if c.table == entity_key.KEY.table
    ]
    resealed, opens = cli_secrets._resealed_value(table["sealed"], path, purpose)
    assert opens and resealed is not None
    table["sealed"] = resealed
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    monkeypatch.setattr(keyed_hash, "_label_keys", {})  # a process started after it
    assert await saga_steps.verified_contact_keys(ORG, "ana") == list(before.person_keys)
    after = ek.record_input(ORG, "employee", spec, key="ana", match_values=values)
    assert after.match_keys == before.match_keys
    assert after.lookup_aliases == before.lookup_aliases


async def test_a_speaker_scopes_keys_are_the_person_keys_of_its_clear_emails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the entity step keys a stored scope otherwise than a preview keys the
    clear emails it was built from, or keys it while the entity hash key is not loaded."""
    directory = Directory(monkeypatch, [])
    run = sw.run_of(sw.stored(sw.request(emails=["ana@ACME.com", "dee@example.com"])))
    keys = await saga_steps.scope_entity_keys(run.scope.emails)
    assert tuple(keys) == email_keys(sw.ORG, ["dee@example.com", "Ana@acme.com"])
    assert directory.ensured == 1
    directory.unloaded = True
    with pytest.raises(keyed_hash.EntityKeyUnavailable):
        await saga_steps.scope_entity_keys(run.scope.emails)


async def test_a_user_with_no_verified_email_needs_no_entity_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = Directory(monkeypatch, [])
    directory.unloaded = True
    assert await saga_steps.verified_contact_keys(ORG, "ana") == []
    assert directory.ensured == 0
    Directory(monkeypatch, ["ana@acme.com"]).unloaded = True
    with pytest.raises(keyed_hash.EntityKeyUnavailable):
        await saga_steps.verified_contact_keys(ORG, "ana")


async def test_the_user_step_erases_by_verified_keys_and_scrubs_every_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def verified(org: str, user_id: str) -> list[str]:
        return ["k1"]

    async def folded(org: str, user_id: str) -> list[str]:
        return ["ana", "ana@acme.com", "ana@old.example.com"]

    async def erase(org: str, keys: Any, **kw: Any) -> int:
        seen.update(kw, keys=keys)
        return 4

    monkeypatch.setattr(saga_steps, "verified_contact_keys", verified)
    monkeypatch.setattr(saga_steps, "folded_spellings", folded)
    monkeypatch.setattr(saga_steps, "erase_entity_person", erase)
    assert await saga_steps._step_erase_entity_person_by_user(ORG, "ana") == 4
    assert seen == {
        "keys": ["k1"],
        "user_id": "ana",
        "spellings": ["ana", "ana@acme.com", "ana@old.example.com"],
    }


async def test_a_user_saga_pins_its_keys_so_its_census_counts_a_record_left_after_the_retire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user's verified email ties them to their entity records until
    `personal.retire` unties it in the directory, after the entity step. The saga pins the
    email's person hash in its ledger row at its start, so `verify.residue` still counts a
    record left behind and fails the saga; a resume and `loom erasure-re-verify` count
    under the same pin, while a row with none finds no key once the tie is gone."""
    from server.cli import hygiene
    from server.core import namespace_write_marks
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import backends as erasure_backends
    from server.erasure.app import saga

    directory = Directory(monkeypatch, ["ana@acme.com"])
    pinned = [person_hash(ORG, "email", "ana@acme.com")]
    keys = keyed_hash.contact_keys(pinned)
    erased: list[Any] = []
    counted: list[Any] = []
    rows: list[dict[str, Any]] = []

    async def erase(org: str, contact_keys: Any, **kw: Any) -> int:
        erased.append(contact_keys)
        return 0  # a record of the person is left, as a write that raced the step leaves it

    async def retire(org: str, user_id: str) -> int:
        directory.verified = []
        return 1

    async def residue(org: str, scope_type: str, value: Any, **kw: Any) -> dict[str, int]:
        counted.append(kw["contact_keys"])
        return {"loom.entity_records": int(bool(kw["contact_keys"]))}

    async def folded(org: str, user_id: str) -> list[str]:
        return [user_id, *directory.verified]  # the verified email, until the retire

    async def checkpoint(**kw: Any) -> None:
        rows.append(dict(kw["row"]))

    async def nothing(*a: Any, **kw: Any) -> Any:
        return 0

    async def unheld(org: str, scope_type: str, scope: Any, run: Any, **kw: Any) -> int:
        return int(await run())

    steps = (
        ("entity.erase_person", saga_steps._step_erase_entity_person_by_user),
        ("personal.retire", retire),
        (saga_steps.DOCUMENT_PEOPLE_STEP, nothing),
    )
    monkeypatch.setattr(saga, "USER_STEPS", steps)
    monkeypatch.setattr(saga, "beside_holds", unheld)  # no legal hold to read
    monkeypatch.setattr(saga_steps, "erase_entity_person", erase)
    monkeypatch.setattr(saga_steps, "folded_spellings", folded)
    monkeypatch.setattr(census, "residue_census", residue)
    # Every replica has applied the saga's deletes before its census.
    monkeypatch.setattr(saga_steps, "every_replica_done", nothing)
    monkeypatch.setattr(saga, "checkpoint", checkpoint)
    monkeypatch.setattr(saga, "record_held_waits", nothing)
    monkeypatch.setattr(saga.audit, "emit", nothing)
    monkeypatch.setattr(namespace_write_marks, "bump", nothing)
    monkeypatch.setattr(erasure_backends, "all_backends", lambda: [])

    async def run(row: dict[str, Any], done: set[str]) -> str:
        inp = ErasureRequestInput(org=ORG, scope_type="user_id", scope_value="ana", requester="t")
        out = await saga.run_saga(
            input=inp,
            row=row,  # type: ignore[arg-type]
            erasure_id="e1",
            requested_at=saga.datetime(2026, 3, 4, 5, 6, 7),
            previously_completed=done,
        )
        return out.status

    requested = {"requested_at": saga.datetime(2026, 3, 4, 5, 6, 7)}
    row = {"id": "e1", "org": ORG, "actor": "human:t", "detail": "", **requested}
    assert await run(row, set()) == "failed"
    assert erased == [keys] and counted == [keys]
    assert receipts.pinned_person_hashes(rows[-1]) == pinned
    assert await run(dict(rows[-1]), {"entity.erase_person", "personal.retire"}) == "failed"
    assert counted[-1] == keys
    spelled = sorted(person_hash(ORG, "form", s) for s in ("ana", "ana@acme.com"))
    assert receipts.pinned_spelling_hashes(rows[-1]) == spelled
    ledger = {**rows[-1], "scope_type": "user_id"}
    assert await hygiene._census_values_or_none(ledger, "user_id", "ana") == (["ana"], keys)
    assert receipts.pinned_person_hashes(ledger) == pinned  # the count wrote nothing
    unpinned = {**ledger, "detail": ""}
    assert await hygiene._census_values_or_none(unpinned, "user_id", "ana") == (["ana"], [])
    # A row an older build began, resumed past its retire: the directory no longer ties the
    # user's other spellings, so the run pins none.
    await run({"id": "e1", "org": ORG, "actor": "human:t", "detail": ""}, {"personal.retire"})
    assert receipts.pinned_spelling_hashes(rows[-1]) is None


async def test_the_saga_pins_once_and_records_the_pin_in_its_postgres_ledger_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The saga pins before its first step: a later run keeps the row's pin without
    reading the directory, and each run records the person hashes in the Postgres ledger
    row, which keeps the first. Beside them it pins the `form` hashes of the user's
    spellings, folded as `folded_spellings` reads them, the address the account only claims
    not among them, of the addresses the alias steps take as the user's, and of the
    spellings that name the user in another caller's entry, their verified alias among
    them, and no spelling in clear: its steps still read the spellings from the directory. A
    read of the keys inside `pinning_in` writes nothing to the row."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    directory = Directory(monkeypatch, ["Ana@Acme.com"])
    directory.aliased = ["a@alias.example.com"]
    recorded: list[tuple[str, list[str]]] = []

    async def pin(org: str, erasure_id: str, hashes: Any) -> None:
        recorded.append((erasure_id, list(hashes)))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "pin_person_hashes", pin)
    pinned = [person_hash(ORG, "email", "ana@acme.com")]
    spelled = sorted(person_hash(ORG, "form", s) for s in ("ana", "ana@acme.com"))
    naming = sorted([*spelled, person_hash(ORG, "form", "a@alias.example.com")])
    row: dict[str, Any] = {"id": "e1", "detail": "", "requested_at": datetime(2026, 3, 4)}
    await saga_steps.pin_person_hashes(ORG, "ana", row)  # type: ignore[arg-type]
    # `personal.retire` untied the email, the claimed address left the account, and the
    # alias steps deleted the alias.
    directory.verified, directory.claimed, directory.aliased = [], [], []
    await saga_steps.pin_person_hashes(ORG, "ana", row)  # type: ignore[arg-type]
    assert receipts.pinned_person_hashes(row) == pinned
    assert receipts.pinned_spelling_hashes(row) == spelled
    assert receipts.pinned_address_hashes(row) == spelled
    assert receipts.pinned_naming_hashes(row) == naming
    assert "@" not in row["detail"]
    assert recorded == [("e1", pinned)] * 2
    with saga_steps.pinning_in(row):
        assert await saga_steps.verified_contact_keys(ORG, "ana") == keyed_hash.contact_keys(pinned)
        assert await saga_steps.folded_spellings(ORG, "ana") == ["ana"]  # the directory's
    assert await saga_steps.spelling_pins(ORG, "ana") == ([person_hash(ORG, "form", "ana")],) * 3
    unpinned = {"id": "e2", "detail": ""}
    with saga_steps.pinning_in(unpinned):
        assert await saga_steps.verified_contact_keys(ORG, "ana") == []
    assert unpinned["detail"] == ""


@pytest.mark.parametrize("untied", sorted(saga_steps.UNTYING_STEPS))
async def test_a_run_after_a_step_that_untied_the_spellings_pins_none(
    monkeypatch: pytest.MonkeyPatch, untied: str
) -> None:
    """A row an older build began pins nothing: this build's run pins the spellings only
    while the saga has completed no step that unties them in the directory, which then
    ties the user to their user id alone, or that deletes the user's aliases, so a pin
    would lack exactly the spellings the saga's first steps keyed. Such a row reads as an
    older build's saga's. Its person hashes are pinned as before, and a run past earlier
    steps alone pins the spellings."""
    directory = Directory(monkeypatch, [])  # untied
    requested = datetime(2026, 3, 4)
    row: dict[str, Any] = {"id": "e1", "detail": "", "requested_at": requested}
    await saga_steps.pin_person_hashes(ORG, "ana", row, {"memory.tombstone", untied})  # type: ignore[arg-type]
    assert receipts.pinned_person_hashes(row) == []
    assert receipts.pinned_spelling_hashes(row) is receipts.pinned_address_hashes(row) is None
    assert receipts.pinned_naming_hashes(row) is None
    directory.verified = ["ana@acme.com"]  # before the retire, still tied
    early: dict[str, Any] = {"id": "e2", "detail": "", "requested_at": requested}
    await saga_steps.pin_person_hashes(ORG, "ana", early, {"memory.tombstone"})  # type: ignore[arg-type]
    spelled = sorted(person_hash(ORG, "form", s) for s in ("ana", "ana@acme.com"))
    assert receipts.pinned_spelling_hashes(early) == spelled
    assert receipts.pinned_naming_hashes(early) == spelled


async def test_a_user_erasure_pins_the_hashes_a_waiting_erasure_of_the_user_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure of the user left waiting for a reconcile pinned the hashes of emails
    the directory ties to the user no longer. A later erasure of the user pins the
    directory's hashes, then each of the waiting rows' it does not hold yet, in the rows'
    order, in its row and in its Postgres ledger row; it reads the waiting rows of that
    user requested no later than it. A row that already pins reads no ledger."""
    from server.core import pg
    from server.erasure.store import pg_ledger

    directory = Directory(monkeypatch, [])
    recorded: list[list[str]] = []

    async def verified(org: str, user_id: str) -> list[str]:
        return ["h1"]

    async def pin(org: str, erasure_id: str, hashes: Any) -> None:
        recorded.append(list(hashes))

    monkeypatch.setattr(saga_steps, "verified_person_hashes", verified)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_ledger, "pin_person_hashes", pin)
    directory.waiting = [
        {"id": "w1", "detail": receipts.pin_detail(["h2", "h1"])},
        {"id": "w2", "detail": ""},  # pins none
        {"id": "w3", "detail": receipts.pin_detail(["h3", "h2"])},
    ]
    requested = datetime(2026, 3, 4, 5, 6, 7)
    row: dict[str, Any] = {"id": "e1", "detail": "", "requested_at": requested}
    await saga_steps.pin_person_hashes(ORG, "ana", row)  # type: ignore[arg-type]
    assert receipts.pinned_person_hashes(row) == ["h1", "h2", "h3"]
    assert recorded == [["h1", "h2", "h3"]]
    assert directory.ledger_reads == [(ORG, "user_id", "ana", requested)]
    directory.waiting = [{"id": "w4", "detail": receipts.pin_detail(["h4"])}]
    await saga_steps.pin_person_hashes(ORG, "ana", row)  # type: ignore[arg-type]
    assert receipts.pinned_person_hashes(row) == ["h1", "h2", "h3"]
    assert recorded == [["h1", "h2", "h3"]] * 2 and len(directory.ledger_reads) == 1


def test_a_pin_keeps_the_other_keys_of_the_ledger_detail() -> None:
    """A run's record of the copies it reached shares the ledger row's `detail` with the
    pin: a saga that an earlier build's run left with such a record keeps it when pinned."""
    detail = receipts.with_reach("", [], datetime(2026, 1, 2))
    pinned = receipts.pin_detail(["h1"], detail)
    assert json.loads(pinned) == {**json.loads(detail), receipts.PINNED_PERSON_HASHES: ["h1"]}
    assert receipts.pinned_person_hashes({"detail": pinned}) == ["h1"]
    # written as every other writer of the row's `detail` writes it, which reads it back
    assert receipts.with_reach(pinned, [], datetime(2026, 1, 2)) == pinned
    assert receipts.pin_detail(None, detail) == detail
    assert receipts.pin_detail(None) == ""
    # The spellings', addresses' and naming hashes beside the person hashes, each keeping
    # the others.
    beside = {"spelling_hashes": ["s1", "s2"], "address_hashes": ["s2"], "naming_hashes": ["s3"]}
    both = receipts.pin_detail(None, pinned, **beside)
    assert receipts.pinned_person_hashes({"detail": both}) == ["h1"]
    assert receipts.pinned_spelling_hashes({"detail": both}) == ["s1", "s2"]
    assert receipts.pinned_address_hashes({"detail": both}) == ["s2"]
    assert receipts.pinned_naming_hashes({"detail": both}) == ["s3"]
    assert receipts.pinned_spelling_hashes({"detail": pinned}) is None
    # a `detail` that is no JSON object is kept as it is, by the pin as by the record
    for kept in ("[1]", "not json"):
        assert receipts.pin_detail(["h1"], kept, spelling_hashes=["s1"]) == kept
        assert receipts.pinned_person_hashes({"detail": kept}) is None
        assert receipts.pinned_spelling_hashes({"detail": kept}) is None
        assert receipts.with_reach(kept, [], datetime(2026, 1, 2)) == kept


async def test_a_replay_after_a_clickhouse_restore_keys_the_hashes_the_saga_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user id is a handle, so only the user's verified email finds their entity
    records, and `pg_personal.retire` has untied that email in the directory. A ClickHouse
    restore brought a record of theirs back: the replay of the completed erasure keys the
    hash its saga pinned in the Postgres ledger row, so the entity step finds the record
    again, and a requeued erasure's checkpoint carries the pin to the resumed saga. With
    no pin the directory alone is read, and it no longer ties the email."""
    from server.core import namespace_write_marks
    from server.erasure.app import replay
    from server.erasure.store import ledger

    Directory(monkeypatch, [])
    pinned = [person_hash(ORG, "email", "ana@acme.com")]
    erased: list[list[str]] = []
    checkpoints: list[dict[str, Any]] = []

    async def erase(org: str, contact_keys: Any, **kw: Any) -> int:
        erased.append(list(contact_keys))
        return 1

    async def folded(org: str, user_id: str) -> list[str]:
        return [user_id]

    async def checkpoint(**kw: Any) -> None:
        checkpoints.append(dict(kw["row"]))

    async def none(*a: Any, **kw: Any) -> None:
        return None

    step = ("entity.erase_person", saga_steps._step_erase_entity_person_by_user)
    monkeypatch.setattr(saga_steps, "USER_STEPS", (step,))
    monkeypatch.setattr(saga_steps, "erase_entity_person", erase)
    monkeypatch.setattr(saga_steps, "folded_spellings", folded)
    monkeypatch.setattr(ledger, "trusted_row", none)
    monkeypatch.setattr(ledger, "mirror_mark", none)
    monkeypatch.setattr(replay, "checkpoint", checkpoint)
    monkeypatch.setattr(replay, "every_replica_done", none)  # every replica caught up
    monkeypatch.setattr(replay.audit, "emit", none)
    monkeypatch.setattr(namespace_write_marks, "bump", none)
    entry = {
        "org": ORG,
        "id": "00000000-0000-0000-0000-000000000001",
        "scope_type": "user_id",
        "scope_value": "ana",
        "requested_at": datetime(2026, 1, 1),
        "completed_at": datetime(2026, 1, 2),
        "pg_steps": [],
        "person_hashes": pinned,  # as `pg_ledger.completed_since` reads the row
    }
    point = datetime(2026, 1, 1, 12)
    assert await replay.replay(entry, "clickhouse", point) == "completed"
    assert erased == [keyed_hash.contact_keys(pinned)]
    assert receipts.pinned_person_hashes(checkpoints[-1]) == pinned
    await replay.requeue({**entry, "completed_at": None}, "clickhouse", point)
    assert receipts.pinned_person_hashes(checkpoints[-1]) == pinned
    await replay.replay({**entry, "person_hashes": None}, "clickhouse", point)
    assert erased[-1] == []


@pytest.mark.parametrize(
    "error",
    [
        keyed_hash.EntityKeyUnavailable("the entity hash key is not loaded"),
        LeaseUnavailable("the lease store did not answer"),
        LoomServerError("the person's entity records exceed 10000; nothing was erased"),
    ],
    ids=["key", "lease", "plan bound"],
)
async def test_re_verify_reports_a_speaker_saga_whose_census_fails_and_goes_on(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    """A speaker saga's census keys its scope's emails under the entity hash key and
    plans the person's entity rows again: while the key or its lease cannot be had, or the
    plan passes a bound, `loom erasure-re-verify` reports that saga, counts nothing for it,
    exits 1, and still counts the sagas after it."""
    import argparse
    from types import SimpleNamespace

    from server.cli import hygiene
    from server.erasure.app import speaker_saga
    from server.erasure.store import health as erasure_health
    from server.erasure.store import ledger as erasure_ledger

    rows = [
        {
            "id": erasure_id,
            "org": ORG,
            "scope_type": "speaker",
            "scope_value": "{}",
            "attempts": 1,
            "requested_at": datetime(2026, 3, 4, 5, 6, 7),
            "failure_reason": "x",
        }
        for erasure_id in ("e1", "e2")
    ]
    counted: list[str] = []

    async def failed(**kw: Any) -> list[dict[str, Any]]:
        return rows

    async def start_run(org: str, erasure_id: str, *a: Any, **kw: Any) -> Any:
        return SimpleNamespace(id=erasure_id)

    async def residue(run: Any) -> dict[str, int]:
        counted.append(run.id)
        if run.id == "e1":
            raise error
        return {}

    async def integrity(**kw: Any) -> dict[str, int]:
        return {"orphan_entity_vectors": 0, "orphan_graph_namespaces": 0}

    monkeypatch.setattr(erasure_ledger, "list_failed_requests", failed)
    monkeypatch.setattr(speaker_saga, "start_run", start_run)
    monkeypatch.setattr(speaker_saga, "speaker_residue", residue)
    monkeypatch.setattr(erasure_health, "integrity_counts", integrity)
    args = argparse.Namespace(
        org=ORG,
        id=None,
        resume=False,
        skip_external=False,
        orphan_graph=False,
        erase=False,
        batch=200,
        show=20,
        requester="t",
        purge=False,
        completed_since=None,
    )
    assert await hygiene._re_verify_run(object(), args) == 1
    assert counted == ["e1", "e2"]
    assert "e1 acme/speaker: census failed" in capsys.readouterr().out
