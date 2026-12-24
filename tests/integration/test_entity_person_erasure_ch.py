"""A person's entity rows erased on the real schema, in this process: records written by
the record writer, the one a verified key joins to them, the lookup aliases they own in
both alias tables and the mention links naming them all go, and a stranger's stay; under
a reach the namespaces outside keep theirs; and the speaker census counts none after.

A user erasure's step leaves the user census nothing to count on any table, keeps the
decision the user made as an admin on other records in force under `<erased>`, and
reaches no one through an address the account only claims. A rerun after a cut records
delete finishes the erasure. A speaker erasure a namespace admin confirms erases in its
scope alone, and its step's count and census are byte-equal whether or not the person
has rows elsewhere; an
org-wide confirmation of the same scope erases them everywhere, a namespace that holds
only the person's records included. A record of a person a keep-out entry names is not
written again.

A defect these fail on: a bind the server refuses (the address keys, the owner and end
tuples), an alias row left in one table, a mention link's end row left, a record deleted
before what it anchors, a reach that erases outside it, a census predicate the step's
rows do not match, and a keep-out entry the record writer does not read.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

import pytest

from server.auth import machines
from server.core import keyed_hash
from server.core.ch import get_client
from server.erasure.app import saga_steps, speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import census, speaker_suppressions
from server.erasure.store import steps_entities as steps
from server.knowledge.app import item_links_write
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    AliasReason,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.item_links import alias_row, link_row
from server.memory.app import entity_records
from server.memory.domain.entity_kinds import (
    EntitySpec,
    MatchKeySpec,
    address_of,
    pair_ends,
    record_input,
)
from server.memory.domain.entity_suggest import PairEvidence
from server.memory.domain.provenance import cli_actor
from server.memory.store import entity_pairs as pairs_store
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

KIND = "employee"
EMPLOYEE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,40}",
    names=["name"],
    match_keys=[MatchKeySpec(name="email", contact=True), MatchKeySpec(name="handle")],
    person=True,
)
ACTOR = cli_actor("entity-import")
DOC = "kb://notes.md"
AT = datetime(2026, 12, 1, 12, 0)
ADA = "ada@example.com"
# The tables the entity step deletes from and counts.
ENTITY_TABLES = (*steps.DEPENDENT_TABLES, steps.RECORDS_TABLE)
WHERE = "WHERE org = {org:String}"


@pytest.fixture
def writable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet's and the link writers' gates open (their own tests check them) and a
    test entity hash key, so no case draws the deployment's."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def _register(ch_client: Any, org: str, *namespaces: str) -> None:
    ch_client.insert(
        "loom.namespace_ontology",
        [
            [org, ns, "entity_type", KIND, "accepted", EMPLOYEE.model_dump_json()]
            for ns in namespaces
        ],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


async def _put(
    org: str, ns: str, origin: str, key: str, *, aliases: tuple[str, ...] = (), **values: list[str]
) -> None:
    record = record_input(org, KIND, EMPLOYEE, key=key, aliases=aliases, match_values=values)
    out = await entity_records.put_records(
        org, ns, KIND, origin, [record], actor=ACTOR, source_class="external"
    )
    assert out.written == 1, out


async def _mention(org: str, ns: str, *keys: str) -> None:
    rows = [
        link_row(
            ItemRef(org, ns, DOC, 1),
            LinkAssertion(
                "mentions", DOC, address_of(KIND, k), Basis.STATED, Authority.LEAD, STATED_ASSERTER
            ),
            Writer(actor="human:ana", source_class="derived", user_id="ana"),
            asserted_at=AT,
            version=1,
        )
        for k in keys
    ]
    await get_client().insert("loom.item_links", rows)


def _decision(
    org: str,
    ns: str,
    a: str,
    b: str,
    decision_id: str,
    *,
    state: str = "same",
    pair_kind: str = "record_record",
    keep: str = "",
    actor: str = "human:bo",
    reason: str = "",
    person_keys: list[str] | None = None,
) -> dict[str, Any]:
    left, right = pair_ends(address_of(KIND, a), address_of(KIND, b))
    return pairs_store.decision_row(
        org,
        ns,
        kind=KIND,
        left=left,
        right=right,
        decision_id=decision_id,
        pair_kind=pair_kind,
        decision=state,
        keep=address_of(KIND, keep) if keep else left,
        reason=reason,
        actor=actor,
        source_class="direct",
        person_keys=person_keys or [],
        decided_at=AT,
        version=1,
    )


def _suggestion(org: str, ns: str, mention: str, key: str, keys: list[str]) -> dict[str, Any]:
    left, right = pair_ends(address_of(KIND, mention), address_of(KIND, key))
    return pairs_store.pair_row(
        org,
        ns,
        PairEvidence(KIND, left, right, "mention_record", 0.9, person_keys=tuple(keys)),
        co_mentions=1,
        opened_at=AT,
        version=1,
        actor="process:entity-suggest",
        source_class="derived",
    )


async def _decision_alias(org: str, ns: str, decision_id: str, mention: str, key: str) -> None:
    """The alias a `same` on a mention and a record writes: the mention names the record."""
    row = alias_row(
        ItemRef(org, ns, f"decision:{decision_id}", 1),
        Writer(actor="human:bo", source_class="direct"),
        alias_address=address_of(KIND, mention),
        canonical_address=address_of(KIND, key),
        reason=AliasReason.LOOKUP_FORM,
        asserted_at=AT,
        version=1,
    )
    await get_client().insert("loom.address_aliases", [row])


def _left(ch_client: Any, org: str, sql: str) -> list[Any]:
    return sorted(r[0] for r in ch_client.query(sql, parameters={"org": org}).result_rows)


def _rows(ch_client: Any, org: str, sql: str) -> list[tuple[Any, ...]]:
    return sorted(tuple(r) for r in ch_client.query(sql, parameters={"org": org}).result_rows)


def _keys(org: str, email: str) -> list[str]:
    return keyed_hash.contact_keys([person_hash(org, "email", email)])


def _speaker_run(
    org: str, namespaces: list[str], reach: scopes.DecisionReach
) -> speaker_saga.SpeakerRun:
    """A confirmed speaker erasure of ADA over `namespaces`: an org admin's (`org`) or a
    namespace admin's (`scope`)."""
    request = {
        "namespaces": namespaces,
        "identifiers": {"emails": [ADA], "speaker_names": []},
        "selection": {},
        "titles": {},
        "retitle_later": False,
        "include_naming_decisions": False,
    }
    stored = scopes.hash_speaker_scope(
        org,
        scopes.parse_speaker_scope(json.dumps(request)),
        preview_sha256="",
        narrowed={},
        decisions_reach=reach,
    )
    scope = scopes.parse_speaker_scope(stored)
    return speaker_saga.SpeakerRun(
        org=org,
        erasure_id=str(uuid.uuid4()),
        scope=scope,
        person=sm.HashedPerson.of_scope(org, scope),
        detail={},
        requested_at=AT,
        actor="human:ops",
        reference="T-1",
        namespaces=scope.namespaces,
    )


@pytest.mark.usefixtures("writable")
async def test_a_persons_entity_rows_go_and_a_strangers_stay(ch_client: Any) -> None:
    org = unique_org("entity-person")
    _register(ch_client, org, "eng")
    async with _in_process.stores():
        await _put(org, "eng", "catalog:hr/list", "ada", email=[ADA], handle=["ada-l"])
        await _put(org, "eng", "stream:chat", "ada-chat", handle=["ada-l"])
        await _put(
            org, "eng", "catalog:hr/list", "bea", email=["bea@example.com"], handle=["bea-b"]
        )
        await _mention(org, "pub", "ada", "ada-l", "ada-chat", "bea", "bea-b")
        keys = _keys(org, "Ada@Example.com")
        assert await saga_steps.erase_entity_person(org, keys, user_id=None) > 0
        residue = await saga_steps.entity_person_residue(org, keys, None)
    assert not any(residue.values()), residue
    assert _left(ch_client, org, f"SELECT DISTINCT key FROM loom.entity_records {WHERE}") == ["bea"]
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        owners = _left(ch_client, org, f"SELECT DISTINCT owner_uri FROM {table} {WHERE}")
        assert owners == [address_of(KIND, "bea")], table
    bea = sorted(address_of(KIND, k) for k in ("bea", "bea-b"))
    links = _left(ch_client, org, f"SELECT DISTINCT to_address FROM loom.item_links {WHERE}")
    assert links == bea
    ends = _left(
        ch_client,
        org,
        f"SELECT DISTINCT end_address FROM loom.item_link_ends {WHERE} AND direction = 'in'",
    )
    assert ends == bea


@pytest.mark.usefixtures("writable")
async def test_under_a_reach_the_namespaces_outside_keep_their_rows(ch_client: Any) -> None:
    org = unique_org("entity-person-reach")
    _register(ch_client, org, "eng", "ops")
    async with _in_process.stores():
        for ns in ("eng", "ops"):
            await _put(org, ns, "catalog:hr/list", "ada", email=[ADA])
            await _mention(org, ns, "ada")
        await saga_steps.erase_entity_person(org, _keys(org, ADA), user_id=None, namespaces=["eng"])
    assert _left(ch_client, org, f"SELECT DISTINCT namespace FROM loom.entity_records {WHERE}") == [
        "ops"
    ]
    assert _left(ch_client, org, f"SELECT DISTINCT namespace FROM loom.item_links {WHERE}") == [
        "ops"
    ]


@pytest.mark.usefixtures("writable")
async def test_a_users_erasure_leaves_the_census_nothing_and_their_admin_decision_in_force(
    ch_client: Any,
) -> None:
    """The user's records from two origins sharing their email, a third joined by a
    verified handle, a `same` decision tying a mention to them with its alias, a
    suggestion naming them, and mention links in two namespaces to the record key, the
    handle, a declared alias and the decided mention all go; the user census then counts
    nothing on any table. A `different` the user decided as an admin between two other
    records stays in force with the user scrubbed, and a second person's rows stay."""
    org = unique_org("entity-person-user")
    _register(ch_client, org, "eng")
    keys = _keys(org, ADA)
    lovelace = (address_of(KIND, "ada-lovelace"),)
    async with _in_process.stores():
        await _put(
            org, "eng", "catalog:hr/list", "ada", aliases=lovelace, email=[ADA], handle=["ada-l"]
        )
        await _put(org, "eng", "stream:mail", "ada-mail", email=[ADA])
        await _put(org, "eng", "stream:code", "ada-code", handle=["ada-l"])
        await _put(
            org, "eng", "catalog:hr/list", "bea", email=["bea@example.com"], handle=["bea-b"]
        )
        await pairs_store.insert(
            [
                _decision(
                    org,
                    "eng",
                    "a-lovelace",
                    "ada",
                    "m1",
                    pair_kind="mention_record",
                    keep="ada",
                    person_keys=keys,
                ),
                _suggestion(org, "eng", "al", "ada", keys),
                _decision(
                    org,
                    "eng",
                    "cy",
                    "dee",
                    "d9",
                    state="different",
                    actor=f"human:{ADA}",
                    reason="two people",
                ),
            ]
        )
        await _decision_alias(org, "eng", "m1", "a-lovelace", "ada")
        for ns in ("eng", "pub"):
            await _mention(org, ns, "ada", "ada-l", "ada-lovelace", "a-lovelace", "bea", "bea-b")
        assert await saga_steps._step_erase_entity_person_by_user(org, ADA) > 0
        spellings = await saga_steps.census_spellings(org, "user_id", ADA)
        contact_keys = await saga_steps.census_contact_keys(org, "user_id", ADA)
        assert contact_keys == keys
        residue = await census.table_residue(
            org, "user_id", ADA, spellings=spellings, contact_keys=contact_keys
        )
    assert not any(residue.values()), {t: n for t, n in residue.items() if n}
    assert _left(ch_client, org, f"SELECT DISTINCT key FROM loom.entity_records {WHERE}") == ["bea"]
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        owners = _left(ch_client, org, f"SELECT DISTINCT owner_uri FROM {table} {WHERE}")
        assert owners == [address_of(KIND, "bea")], table
    bea = sorted(address_of(KIND, k) for k in ("bea", "bea-b"))
    for table, column in (
        ("loom.item_links", "to_address"),
        ("loom.item_link_ends", "end_address"),
    ):
        named = _left(
            ch_client,
            org,
            f"SELECT DISTINCT {column} FROM {table} {WHERE} AND startsWith({column}, 'entity:')",
        )
        assert named == bea, table
    decided = _rows(
        ch_client,
        org,
        "SELECT decision_id, toString(state), actor, reason, revoked_at IS NULL "
        f"FROM loom.entity_pairs FINAL {WHERE}",
    )
    assert decided == [("d9", "different", "<erased>", "", 1)]


@pytest.mark.usefixtures("writable")
async def test_an_address_the_account_only_claims_reaches_no_ones_entity_rows(
    ch_client: Any,
) -> None:
    """The directory ties the user to another person's email without verifying it: the
    erasure leaves that person's records, suggestions and mention links, and the census of
    the entity tables still counts nothing of the user."""
    org = unique_org("entity-person-tie")
    _register(ch_client, org, "eng")
    cy = _keys(org, "cy@example.com")
    ch_client.insert(
        "loom.namespaces",
        [[org, f"personal-{uuid.uuid4().hex[:8]}", ADA, "cy@example.com", "x"]],
        column_names=["org", "namespace", "owner_email", "contact_email", "password_hash"],
    )
    async with _in_process.stores():
        await _put(org, "eng", "catalog:hr/list", "ada", email=[ADA])
        await _put(org, "eng", "catalog:hr/list", "cy", email=["cy@example.com"])
        await pairs_store.insert([_suggestion(org, "eng", "c-y", "cy", cy)])
        await _mention(org, "eng", "ada", "cy")
        assert "cy@example.com" in await saga_steps.folded_spellings(org, ADA)
        await saga_steps._step_erase_entity_person_by_user(org, ADA)
        residue = await census.table_residue(
            org,
            "user_id",
            ADA,
            spellings=await saga_steps.census_spellings(org, "user_id", ADA),
            contact_keys=await saga_steps.census_contact_keys(org, "user_id", ADA),
        )
    assert {t: residue[t] for t in ENTITY_TABLES} == dict.fromkeys(ENTITY_TABLES, 0)
    assert _left(ch_client, org, f"SELECT DISTINCT key FROM loom.entity_records {WHERE}") == ["cy"]
    assert _left(ch_client, org, f"SELECT count() FROM loom.entity_pairs {WHERE}") == [1]
    links = _left(ch_client, org, f"SELECT DISTINCT to_address FROM loom.item_links {WHERE}")
    assert links == [address_of(KIND, "cy")]


@pytest.mark.usefixtures("writable")
async def test_a_rerun_after_a_cut_records_delete_finishes_the_erasure(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The records delete stops after the joined record went and before the person's own:
    the rerun plans again from the own record and leaves nothing."""
    org = unique_org("entity-person-cut")
    _register(ch_client, org, "eng")
    real = steps.delete_scoped
    sent: list[str] = []

    async def cut(table: str, **kw: Any) -> int:
        if table == steps.RECORDS_TABLE:
            sent.append(table)
            if len(sent) == 2:
                raise ConnectionError("the server went away")
        return await real(table, **kw)

    keys = _keys(org, ADA)
    async with _in_process.stores():
        await _put(org, "eng", "catalog:hr/list", "ada", email=[ADA], handle=["ada-l"])
        await _put(org, "eng", "stream:chat", "ada-chat", handle=["ada-l"])
        await _mention(org, "eng", "ada", "ada-chat")
        monkeypatch.setattr(steps, "delete_scoped", cut)
        with pytest.raises(ConnectionError):
            await saga_steps.erase_entity_person(org, keys, user_id=None)
        assert _left(ch_client, org, f"SELECT DISTINCT key FROM loom.entity_records {WHERE}") == [
            "ada"
        ]
        assert await saga_steps.erase_entity_person(org, keys, user_id=None) > 0
        residue = await saga_steps.entity_person_residue(org, keys, None)
    assert not any(residue.values()), residue
    assert _left(ch_client, org, f"SELECT count() FROM loom.entity_records {WHERE}") == [0]


@pytest.mark.usefixtures("writable")
async def test_a_speaker_erasure_erases_in_its_confirmations_reach(ch_client: Any) -> None:
    """The person has records and mentions in `eng` and `ops`, and a record in `hr`, a
    namespace with no document, that `eng` mentions by its key and its handle. A namespace
    admin's confirmation over `eng` erases `eng`'s rows alone, and what its receipt records
    of the run, the step's count and the census, is byte-equal to one for a person with no
    rows outside `eng`; an org-wide confirmation of the same scope then erases the rest,
    `hr`'s record, its aliases and `eng`'s links to it included."""
    orgs = {"elsewhere": unique_org("entity-speaker"), "eng only": unique_org("entity-speaker")}
    receipts: dict[str, str] = {}
    async with _in_process.stores():
        for layout, org in orgs.items():
            _register(ch_client, org, "eng", "ops", "hr")
            await _put(org, "eng", "catalog:hr/list", "ada", email=[ADA])
            await _mention(org, "eng", "ada")
            if layout == "elsewhere":
                await _put(org, "ops", "catalog:hr/list", "ada", email=[ADA])
                await _mention(org, "ops", "ada")
                await _put(org, "hr", "catalog:hr/list", "ada-hr", email=[ADA], handle=["ada-h"])
                await _mention(org, "eng", "ada-hr", "ada-h")
            run = _speaker_run(org, ["eng"], "scope")
            entities = await speaker_saga.step_entities(run)
            residue = await speaker_saga.speaker_residue(run)
            assert entities > 0 and not any(residue.values()), (layout, residue)
            receipts[layout] = json.dumps(
                {"speaker.entities": entities, "verify.residue": residue}, sort_keys=True
            )
        org = orgs["elsewhere"]
        assert _rows(ch_client, org, f"SELECT namespace, key FROM loom.entity_records {WHERE}") == [
            ("hr", "ada-hr"),
            ("ops", "ada"),
        ]
        assert _rows(
            ch_client, org, f"SELECT namespace, to_address FROM loom.item_links {WHERE}"
        ) == [
            ("eng", address_of(KIND, "ada-h")),
            ("eng", address_of(KIND, "ada-hr")),
            ("ops", address_of(KIND, "ada")),
        ]
        run = _speaker_run(org, ["eng"], "org")
        assert speaker_saga.entity_reach(run.scope) is None
        assert await speaker_saga.step_entities(run) > 0
        residue = await saga_steps.entity_person_residue(
            org, keyed_hash.contact_keys(run.scope.emails), None
        )
    assert receipts["elsewhere"] == receipts["eng only"]
    assert not any(residue.values()), residue
    for table in ("loom.entity_records", "loom.item_links", "loom.address_aliases"):
        assert _left(ch_client, org, f"SELECT count() FROM {table} {WHERE}") == [0], table


@pytest.mark.usefixtures("writable")
async def test_a_person_a_keep_out_entry_names_is_not_written_again(ch_client: Any) -> None:
    """After a speaker erasure the namespace's keep-out entry names the person's email
    hash: a catalogue that still returns the person writes no record for them."""
    org = unique_org("entity-person-keep-out")
    _register(ch_client, org, "eng")
    async with _in_process.stores():
        await speaker_suppressions.insert_entry(
            org,
            "eng",
            entry_id=str(uuid.uuid4()),
            erasure_id=str(uuid.uuid4()),
            reference="T-1",
            emails=[person_hash(org, "email", ADA)],
            slack_ids=[],
            names=[],
            title_tokens=[],
            retitled=[],
            kept_titles=[],
            selected={},
            decision_reach=["eng"],
            include_naming_decisions=False,
            retitle_later=False,
            counts={"emails": 1},
        )
        out = await entity_records.put_records(
            org,
            "eng",
            KIND,
            "catalog:hr/list",
            [
                record_input(
                    org, KIND, EMPLOYEE, key="ada", match_values={"email": [" ADA@example.com"]}
                ),
                record_input(
                    org, KIND, EMPLOYEE, key="bea", match_values={"email": ["bea@example.com"]}
                ),
            ],
            actor=ACTOR,
            source_class="external",
        )
    assert (out.written, out.refused) == (1, {"person_excluded": 1})
    assert _left(ch_client, org, f"SELECT key FROM loom.entity_records {WHERE}") == ["bea"]
