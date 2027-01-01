"""A decision's people fields: how a read serves them from a stored record, which ref texts
it takes a person from, the record keys they are stored as, and the people tags of the
decision's memory row."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from server.memory.domain import decision_people as dp
from server.memory.domain.decision_people import People, PersonRef
from server.memory.domain.decision_schema import SCHEMA_FIELDS, SCHEMA_NAME
from server.memory.store import record_rewrites
from tests.unit.clickhouse_local import CLICKHOUSE, SentCH

WRITER = "planner"


def test_each_people_field_and_its_basis_is_a_record_key() -> None:
    names = {f["name"] for f in SCHEMA_FIELDS}
    assert {n for f in dp.PEOPLE_FIELDS for n in (f, f"{f}_basis")} <= names


def test_the_extractor_as_decision_maker_reads_as_no_one() -> None:
    record = {"decision_maker": dp.MINING_PROCESS, "decision_maker_basis": "stated"}
    people = dp.read_people(record, writer_agent=dp.MINING_PROCESS)
    assert (people.decision_maker, people.decision_maker_basis) == (None, None)


def test_only_the_extractor_as_maker_is_emptied_with_its_basis_and_ref() -> None:
    held = {
        "outcome": "Weekly releases",
        "decision_maker": dp.MINING_PROCESS,
        "decision_maker_basis": "self",
        "decision_maker_ref": '{"name":"loom-decisions"}',
    }
    assert dp.without_extractor(held) == {
        "outcome": "Weekly releases",
        "decision_maker": "",
        "decision_maker_basis": None,
        "decision_maker_ref": None,
    }
    # A record an older build wrote holds no basis or ref key, and gains none.
    older = {"outcome": "Weekly releases", "decision_maker": f" {dp.MINING_PROCESS} "}
    assert dp.without_extractor(older) == {"outcome": "Weekly releases", "decision_maker": ""}
    for maker in ("planner", "", "Dana Reyes", None):
        assert dp.without_extractor({"decision_maker": maker}) is None
    assert dp.without_extractor({"outcome": "Weekly releases"}) is None


@pytest.mark.parametrize(
    ("text", "ref", "emptied"),
    [
        (dp.MINING_PROCESS, '{"name":"Dana Reyes"}', False),
        ("Dana Reyes", json.dumps({"name": dp.MINING_PROCESS}), True),
        (dp.MINING_PROCESS, "not json", True),
    ],
    ids=["ref-names-a-person", "ref-names-the-extractor", "unreadable-ref"],
)
def test_the_maker_is_emptied_by_the_name_read_people_serves(
    text: str, ref: str, emptied: bool
) -> None:
    """Fails when the record reads and the decision reads disagree on a maker whose stored
    name and ref differ: the ref's name wins in both, else the stored name."""
    record = {"decision_maker": text, "decision_maker_ref": ref}
    served = dp.read_people(record, writer_agent=WRITER).decision_maker
    assert (served is None) is emptied
    assert (dp.without_extractor(record) is not None) is emptied


def test_a_record_read_serves_the_extractor_as_maker_empty_as_the_backfill_stores_it() -> None:
    """Fails when a record read serves a decision that names the extractor as its maker
    otherwise than the maker backfill stores it, or touches any other record."""
    record = {"outcome": "Weekly releases", "decision_maker": dp.MINING_PROCESS}
    states = {"outcome": "value", "decision_maker": "value", "decision_maker_basis": "unknown"}
    served, field_states = dp.served_record(SCHEMA_NAME, record, states)
    assert served == dp.without_extractor(record)
    assert field_states == {
        "outcome": "value",
        "decision_maker": "absent",
        "decision_maker_basis": "unknown",
    }
    assert record["decision_maker"] == dp.MINING_PROCESS  # the stored record is not changed
    assert dp.served_record("incident", record, states) == (record, states)
    named = {"decision_maker": "Dana Reyes"}
    assert dp.served_record(SCHEMA_NAME, named, {"decision_maker": "value"}) == (
        named,
        {"decision_maker": "value"},
    )


def _conflict(
    field: str, prior: object, incoming: object, *, fold: str = "1", schema: str = SCHEMA_NAME
) -> SimpleNamespace:
    return SimpleNamespace(
        schema_name=schema,
        field_name=field,
        prior_value=prior,
        incoming_value=incoming,
        prior_record_id=f"prior-{fold}",
        incoming_record_id=f"incoming-{fold}",
    )


def test_a_conflict_read_leaves_out_the_maker_rows_of_a_fold_naming_the_extractor() -> None:
    """Fails when a conflict read serves the extractor as a decision's maker, or the basis
    or ref beside it, on either side of a fold, or leaves out any other row: as served, the
    extractor's record holds no maker, and an empty field disagrees with nothing."""
    extractor, dana, sam = (json.dumps({"name": n}) for n in (dp.MINING_PROCESS, "Dana", "Sam"))
    mined = [
        _conflict("decision_maker", dp.MINING_PROCESS, "Dana"),
        _conflict("decision_maker_basis", "self", "stated"),
        _conflict("decision_maker_ref", extractor, dana),
        _conflict("outcome", "Monthly releases", "Weekly releases"),
    ]
    by_ref = [  # the stored names agree; the prior ref names the extractor
        _conflict("decision_maker_basis", "self", "stated", fold="2"),
        _conflict("decision_maker_ref", extractor, dana, fold="2"),
    ]
    sent = [_conflict("decision_maker", "Dana", dp.MINING_PROCESS, fold="3")]
    people = [
        _conflict("decision_maker", "Dana", "Sam", fold="4"),
        _conflict("decision_maker_basis", "asserted", "stated", fold="4"),
    ]
    ref_wins = [  # the prior ref names a person, which the reads serve over the name
        _conflict("decision_maker", dp.MINING_PROCESS, "Sam", fold="5"),
        _conflict("decision_maker_ref", dana, sam, fold="5"),
    ]
    other = [_conflict("decision_maker", dp.MINING_PROCESS, "Dana", fold="6", schema="incident")]
    served = dp.served_conflicts([*mined, *by_ref, *sent, *people, *ref_wins, *other])
    assert served == [mined[3], *people, *ref_wins, *other]


def test_the_writing_agent_with_no_stored_basis_reads_self() -> None:
    people = dp.read_people({"decision_maker": WRITER}, writer_agent=WRITER)
    assert people.decision_maker == PersonRef(WRITER)
    assert people.decision_maker_basis == "self"
    # Another writer's name with no basis stays without one.
    other = dp.read_people({"decision_maker": "Ana"}, writer_agent=WRITER)
    assert (other.decision_maker, other.decision_maker_basis) == (PersonRef("Ana"), None)


def test_a_stored_basis_is_served_as_stored() -> None:
    record = {
        "decision_maker": WRITER,
        "decision_maker_basis": "reviewed",
        "owner": "Ana",
        "owner_basis": "asserted",
        "due": "2031-04-02",
        "due_basis": "stated",
        "due_text": "early April",
    }
    people = dp.read_people(record, writer_agent=WRITER)
    assert people == People(
        decision_maker=PersonRef(WRITER),
        decision_maker_basis="reviewed",
        owner=PersonRef("Ana"),
        owner_basis="asserted",
        due=date(2031, 4, 2),
        due_basis="stated",
        due_text="early April",
    )


@pytest.mark.parametrize("basis", ["", "guessed", "Stated", None, 3])
def test_a_basis_outside_the_set_reads_as_none(basis: object) -> None:
    people = dp.read_people({"owner": "Ana", "owner_basis": basis}, writer_agent=WRITER)
    assert people.owner_basis is None


@pytest.mark.parametrize(
    "ref",
    ["{not json", "[]", '"Ana"', '{"keys": ["k1"]}', '{"name": "  "}', "null", ""],
)
def test_an_unreadable_ref_reads_as_the_name_with_no_keys(ref: str) -> None:
    people = dp.read_people({"owner": "Ana", "owner_ref": ref}, writer_agent=WRITER)
    assert people.owner == PersonRef("Ana")


def test_a_ref_is_read_from_its_json_string() -> None:
    ref = json.dumps({"name": "Platform team", "keys": ["k1", ""], "group": "group:platform"})
    people = dp.read_people({"owner": "Platform team", "owner_ref": ref}, writer_agent=WRITER)
    assert people.owner == PersonRef("Platform team", ("k1",), "group:platform")


# The name a record stores beside each ref text of `_REFS`, which no ref there names.
_STORED = "Ana R."
_UNREADABLE = PersonRef(_STORED)
_ANA = PersonRef("Ana Ruiz", ("pk-ana",))
_TEAM = PersonRef("Ana Ruiz", ("pk-ana", "pk-ana-2"), "entity:team/platform")
# A backslash, for an escape a ref text holds as its writer typed it.
_B = "\\"


def _with(member: str) -> str:
    """A ref that names Ana Ruiz and holds her key, with the member text `member` too."""
    return '{"keys":["pk-ana"],"name":"Ana Ruiz",' + member + "}"


def _nested(depth: int) -> str:
    """`_with` a member whose value nests `depth` lists."""
    return _with('"n":' + "[" * depth + "]" * depth)


# A ref text by its form, with the person the people read serves of a record that stores
# it beside the name `_STORED`: the ref's name, keys and group of a text of the form the
# read and the stored people-field match cannot read apart, else the stored name alone.
_REFS: dict[str, tuple[str, PersonRef]] = {
    "to-record": (dp.to_record(People(owner=_TEAM))["owner_ref"], _TEAM),
    "to-record-no-keys": (
        dp.to_record(People(owner=PersonRef("Ana Ruiz")))["owner_ref"],
        PersonRef("Ana Ruiz"),
    ),
    "hand-written": (
        ' { "name" : "Jos\u00e9 Ruiz",\n\t"keys" : [ "pk-ana" ],\r\n "group" : "" }\n',
        PersonRef("Jos\u00e9 Ruiz", ("pk-ana",)),
    ),
    "surrogate-pair-escape": (
        '{"keys":["pk-ana"],"name":"Ana ' + _B + "ud83d" + _B + 'ude00"}',
        PersonRef("Ana \U0001f600", ("pk-ana",)),
    ),
    "escaped-member-name": ('{"' + _B + 'u006beys":["pk-ana"],"name":"Ana Ruiz"}', _ANA),
    "escaped-key": ('{"keys":["' + _B + 'u0070k-ana"],"name":"Ana Ruiz"}', _ANA),
    "empty-key-entry": ('{"keys":["pk-ana",""],"name":"Ana Ruiz"}', _ANA),
    "another-text-member": (_with('"note":"on call"'), _ANA),
    "keys-a-text": ('{"keys":"pk-ana","name":"Ana Ruiz"}', PersonRef("Ana Ruiz")),
    "names-no-one": ('{"keys":["pk-ana"]}', _UNREADABLE),
    "keys-twice-key-last": ('{"keys":[],"name":"Ana Ruiz","keys":["pk-ana"]}', _UNREADABLE),
    "keys-twice-key-first": ('{"keys":["pk-ana"],"name":"Ana Ruiz","keys":[]}', _UNREADABLE),
    "keys-twice-one-escaped": (
        '{"keys":[],"name":"Ana Ruiz","' + _B + 'u006beys":["pk-ana"]}',
        _UNREADABLE,
    ),
    "name-twice": (_with('"name":"Bo Chen"'), _UNREADABLE),
    "nan": (_with('"n":NaN'), _UNREADABLE),
    "infinity": (_with('"n":Infinity'), _UNREADABLE),
    "negative-infinity": (_with('"n":-Infinity'), _UNREADABLE),
    "number-out-of-range": (_with('"n":1e999'), _UNREADABLE),
    "lone-surrogate-in-name": ('{"keys":["pk-ana"],"name":"' + _B + 'ud800"}', _UNREADABLE),
    "lone-surrogate-in-key": ('{"keys":["pk-ana' + _B + 'ud800"],"name":"Ana Ruiz"}', _UNREADABLE),
    "lone-surrogate-in-member-name": (_with('"' + _B + 'ud800":"x"'), _UNREADABLE),
    "raw-lone-surrogate-in-name": ('{"keys":["pk-ana"],"name":"\ud800"}', _UNREADABLE),
    "nested-900": (_nested(900), _UNREADABLE),
    "nested-1500": (_nested(1_500), _UNREADABLE),
    "nested-100000": (_nested(100_000), _UNREADABLE),
    "thirty-digit-integer": (_with('"n":123456789012345678901234567890'), _UNREADABLE),
    "number-member": (_with('"n":1'), _UNREADABLE),
    "true-member": (_with('"n":true'), _UNREADABLE),
    "null-member": (_with('"group":null'), _UNREADABLE),
    "object-member": (_with('"n":{"a":"b"}'), _UNREADABLE),
    "keys-null": ('{"keys":null,"name":"Ana Ruiz"}', _UNREADABLE),
    "keys-an-object": ('{"keys":{"a":"pk-ana"},"name":"Ana Ruiz"}', _UNREADABLE),
    "keys-entries-no-text": (
        '{"keys":["pk-ana",1,null,true,["x"],{"a":1}],"name":"Ana Ruiz"}',
        _UNREADABLE,
    ),
    "byte-order-mark": ("\ufeff" + _with('"group":""'), _UNREADABLE),
    "trailing-text": (_with('"group":""') + " x", _UNREADABLE),
    "two-documents": (_with('"group":""') + '{"keys":[]}', _UNREADABLE),
    "raw-control-character": ('{"keys":["pk-ana"],"name":"Ana\x01Ruiz"}', _UNREADABLE),
    "leading-no-break-space": ("\xa0" + _with('"group":""'), _UNREADABLE),
    "trailing-form-feed": (_with('"group":""') + "\x0c", _UNREADABLE),
    "a-list": ('["pk-ana"]', _UNREADABLE),
    "a-text": ('"Ana Ruiz"', _UNREADABLE),
    "empty-text": ("", _UNREADABLE),
}
# The forms whose keys the stored match reads exactly as the people read serves them:
# those `to_record` writes, and the valid ref written by hand, with the spaces JSON
# allows inside it and around it.
_SAME = ("to-record", "to-record-no-keys", "hand-written")


@pytest.mark.parametrize("form", list(_REFS))
def test_the_people_read_serves_a_ref_only_of_a_text_the_stored_match_reads_alike(
    form: str,
) -> None:
    """Each ref text of `_REFS`, stored as an owner's and as a decision maker's beside
    the name `_STORED`: the read serves the ref's name, its non-empty keys and its group
    of a text of the form the two readers cannot read apart, and the stored name with
    no key and no group of any other text. Fails when the read serves a name,
    a key or a group of a text `_REFS` lists as unreadable, when it raises on one, and
    when it reads the stored name of a form `to_record` writes or of a valid ref written
    by hand."""
    text, served = _REFS[form]
    for name in ("owner", "decision_maker"):
        people = dp.read_people({name: _STORED, f"{name}_ref": text}, writer_agent=WRITER)
        assert getattr(people, name) == served


def test_a_ref_nested_deeper_than_the_parser_reads_is_the_stored_name_alone() -> None:
    """A ref whose text nests 100,000 lists, which Python's JSON parser refuses with a
    `RecursionError`: the people read serves the stored name of its owner and of its
    decision maker with no key, the record's maker is not the extractor, and the owner
    is a name alone already. Fails when one of the three raises or serves a key of the
    text, and when the parser reads a text nested that deep: the case then needs a
    deeper one."""
    text = _REFS["nested-100000"][0]
    with pytest.raises(RecursionError):
        json.loads(text)
    record = {
        "owner": _STORED,
        "owner_ref": text,
        "decision_maker": _STORED,
        "decision_maker_ref": text,
    }
    people = dp.read_people(record, writer_agent=WRITER)
    assert (people.owner, people.decision_maker) == (_UNREADABLE, _UNREADABLE)
    assert dp.without_extractor(record) is None
    assert dp.owner_name_only(record) == record


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_people_read_serves_no_key_the_stored_match_does_not_read() -> None:
    """Each ref text of `_REFS` as the owner ref of a record's text, as a record write
    stores one, read by both readers. The keys the people read serves are among those
    the stored match's expression, `JSONExtract(<ref>, 'keys', 'Array(String)')` of the
    record's `owner_ref`, answers on the binary, and are those keys, in their order, for
    the forms `to_record` writes and the valid ref written by hand. Fails when either
    reader changes what it reads of one of the texts, so that the people read serves a
    key the binary does not read there or the two read other keys of a form `to_record`
    writes, and when the stored match is built on another expression than this one."""
    texts = [json.dumps({"owner": _STORED, "owner_ref": text}) for text, _ in _REFS.values()]
    ref = "JSONExtractString(unhex(tupleElement(x, 2)), 'owner_ref')"
    read = f"JSONExtract({ref}, 'keys', 'Array(String)')"
    assert record_rewrites.ref_holds(ref) == f"hasAny({read}, {{person_keys:Array(String)}})"
    # Each record text inline, as hex: a parameter is one argument, which the deepest
    # text does not fit.
    rows = ", ".join(f"({i}, '{text.encode('ascii').hex()}')" for i, text in enumerate(texts))
    found = await SentCH().query_all(
        f"SELECT tupleElement(x, 1) AS i, {read} AS keys"
        f" FROM (SELECT arrayJoin([{rows}]) AS x) ORDER BY i",
        settings={"max_query_size": len(rows) + 10_000},
    )
    assert [r["i"] for r in found] == list(range(len(texts)))
    apart = {}
    for form, text, row in zip(_REFS, texts, found, strict=True):
        owner = dp.read_people(json.loads(text), writer_agent=WRITER).owner
        assert owner is not None
        served, stored = list(owner.keys), list(row["keys"])
        if not set(served) <= set(stored) or (form in _SAME and served != stored):
            apart[form] = (served, stored)
    assert apart == {}


def test_an_unreadable_due_date_reads_as_none_with_its_basis_and_words() -> None:
    record = {"due": "next week", "due_basis": "stated", "due_text": "next week"}
    people = dp.read_people(record, writer_agent=WRITER)
    assert (people.due, people.due_basis, people.due_text) == (None, None, "")


def test_to_record_round_trips_through_json_strings() -> None:
    people = People(
        decision_maker=PersonRef("Ana", ("k1", "k2")),
        decision_maker_basis="reviewed",
        owner=PersonRef("Platform team", (), "group:platform"),
        owner_basis="field",
        due=date(2031, 4, 2),
        due_basis="stated",
        due_text="by April 2",
    )
    record = dp.to_record(people)
    assert record["owner_ref"] == '{"group":"group:platform","keys":[],"name":"Platform team"}'
    assert all(isinstance(v, str) for v in record.values())
    stored = json.loads(json.dumps(record))
    assert dp.read_people(stored, writer_agent=WRITER) == people


def test_to_record_writes_none_for_every_unset_field() -> None:
    record = dp.to_record(People())
    assert set(record) == {
        "decision_maker",
        "decision_maker_ref",
        "decision_maker_basis",
        "owner",
        "owner_ref",
        "owner_basis",
        "due",
        "due_basis",
        "due_text",
    }
    assert set(record.values()) == {None}


def test_people_tags_name_each_key_once_owner_first() -> None:
    people = People(
        decision_maker=PersonRef("Ana", ("k1", "k2")),
        owner=PersonRef("Ana", ("k2", "k1", "k2")),
    )
    assert dp.people_tags(people) == [
        "decision:owner:k2",
        "decision:owner:k1",
        "decision:maker:k1",
        "decision:maker:k2",
    ]
    assert dp.people_tags(People(owner=PersonRef("Ana"))) == []


def test_key_tags_name_each_key_once_in_each_field_asked() -> None:
    assert dp.key_tags(["k1", "k2", "k1"]) == [
        "decision:owner:k1",
        "decision:owner:k2",
        "decision:maker:k1",
        "decision:maker:k2",
    ]
    assert dp.key_tags(["k1"], ("decision:maker:",)) == ["decision:maker:k1"]


@pytest.mark.parametrize(
    ("field", "sent", "person", "supported", "writer", "basis"),
    [
        # A decision maker left out, or equal to the writer, is the writer itself.
        ("decision_maker", False, False, False, False, "self"),
        ("decision_maker", False, True, True, False, "self"),
        ("decision_maker", True, True, True, True, "self"),
        ("decision_maker", True, True, False, False, "reviewed"),
        ("decision_maker", True, False, True, False, "stated"),
        ("decision_maker", True, False, False, False, "asserted"),
        # An owner is never self, and one not sent has no basis.
        ("owner", True, False, False, True, "asserted"),
        ("owner", True, True, False, False, "reviewed"),
        ("owner", True, False, True, False, "stated"),
        ("owner", False, True, True, True, None),
        ("due", True, False, True, False, "stated"),
        ("due", False, False, False, False, None),
    ],
)
def test_record_basis(
    field: str, sent: bool, person: bool, supported: bool, writer: bool, basis: str | None
) -> None:
    got = dp.record_basis(
        field=field,
        sent=sent,
        person_session=person,
        supported=supported,
        maker_is_writer=writer,
    )
    assert got == basis


@pytest.mark.parametrize(
    ("text", "value", "names"),
    [
        ("Ana Ruiz: I'll own the rollout", "Ana Ruiz", True),
        ("ana ruiz will own the rollout", "Ana Ruiz", True),
        ("Ana will own the rollout", "Ana Ruiz", False),
        ("Ruiz, Ana owns it", "ana.ruiz@example.com", True),
        ("Bob owns it", "ana@example.com", False),
        ("Anabel owns it", "Ana", False),
        ("anything", "", False),
    ],
)
def test_names_person_needs_every_word_of_the_name(text: str, value: str, names: bool) -> None:
    assert dp.names_person(text, value) is names


@pytest.mark.parametrize(
    ("text", "states"),
    [
        ("We ship on 2031-04-02.", True),
        ("Done by April 2", True),
        ("Done by Apr 2nd, 2031", True),
        ("Done by 2 April 2031", True),
        ("by the 2nd of April", True),
        ("Done by April 2, 2030", False),
        ("Done by April 3", False),
        ("Done by March 2", False),
        ("Done next Friday", False),
    ],
)
def test_states_date_reads_iso_and_month_name_forms(text: str, states: bool) -> None:
    assert dp.states_date(text, date(2031, 4, 2)) is states


@pytest.mark.parametrize(
    ("text", "value", "labels", "more"),
    [
        ("Ana Ruiz owns the rollout", "Ana Ruiz", (), True),
        ("Ana Ruiz", "Ana Ruiz", (), False),
        ("Ana Ruiz: Ana Ruiz", "Ana Ruiz", ("Ana Ruiz",), False),
        ("Bob Lee: Ana Ruiz", "Ana Ruiz", ("Bob Lee", "Ana Ruiz"), False),
        ("Bob Lee: Ana Ruiz will", "Ana Ruiz", ("Bob Lee",), True),
        ("ana@example.com", "ana@example.com", (), False),
        ("the 2nd of April, 2031", date(2031, 4, 2), (), False),
        ("2031-04-02", date(2031, 4, 2), (), False),
        ("Bob Lee: April 2nd", date(2031, 4, 2), ("Bob Lee",), False),
        ("it is done by April 2", date(2031, 4, 2), (), True),
    ],
)
def test_says_more_needs_a_word_beyond_the_value_and_the_speakers(
    text: str, value: str | date, labels: tuple[str, ...], more: bool
) -> None:
    """Fails when a quote of the bare name or date, with a speaker's label or without,
    counts as words that state it."""
    assert dp.says_more(text, value, labels) is more
