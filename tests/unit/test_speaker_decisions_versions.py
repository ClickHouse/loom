"""A person erasure judges a decision version by version: what its current version, its
earlier versions and its pending proposals say of the person, and whether its owner or
decision maker holds their keys, decides whether it is purged, kept with its earlier
versions scrubbed, or kept with the person unlinked. Pure, no store.

A defect these fail on: a decision purged because an earlier version quotes the person, a
decision named only as owner left linked, a kept decision's quoting proposal kept, a quote
tagged to another version counted for this one, a scrub that redacts a memory version a
version kept as written still holds, a kept record that loses its names or keeps the
person's keys, one whose ref the rewrite removes no key from and writes in another text,
a record rewrite that fails on a ref holding no key or nested deeper than the parser
reads, and a ref that names `keys` twice left as stored.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime

from server.memory.app import speaker_decisions as sd
from server.memory.domain import decision_verdicts as dv
from server.memory.domain.decision_people import People, PersonRef
from server.memory.domain.decision_schema import REF_FIELDS
from server.memory.domain.decision_versions import EdgeRead, VersionRead
from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote

WHEN = datetime(2026, 12, 1, 9, 0)
DUE = date(2026, 12, 4)
NEEDLES = frozenset({("ana", "ruiz")})
KEYS = ("pk-ana",)


def _version(
    version_id: str,
    *,
    current: bool = False,
    proposal: bool = False,
    outcome: str = "ship on friday",
    owner: PersonRef | None = None,
    edges: tuple[EdgeRead, ...] = (),
    memory_versions: tuple[int, ...] = (),
) -> VersionRead:
    return VersionRead(
        version_id=version_id,
        said_at=WHEN,
        ingested_at=WHEN,
        status="pending" if proposal else "active" if current else "superseded",
        current=current,
        texts={"outcome": outcome},
        people=People(owner=owner),
        edges=edges,
        memory_versions=memory_versions,
        proposal=proposal,
    )


def _judged(versions: list[VersionRead], quoted: set[str], *, held: bool = False) -> dv.Judged:
    return dv.judged_versions(versions, quoted, held=held, person_keys=KEYS, needles=NEEDLES)


def test_a_decision_whose_current_version_quotes_the_person_is_quoting() -> None:
    versions = [_version("r1"), _version("r2", current=True)]
    assert _judged(versions, {"r2"}).judgement == "quoting"


def test_a_decision_only_an_earlier_version_quotes_stays_with_that_version_scrubbed() -> None:
    versions = [_version("r1", memory_versions=(2, 3)), _version("r2", current=True)]
    judged = _judged(versions, {"r1"})
    assert judged.judgement == "scrub_only"
    assert dict(judged.scrub) == {"r1": (2, 3)}
    assert (judged.proposals, judged.clear, judged.by_field) == ((), False, False)


def test_an_earlier_version_restating_the_current_text_leaves_its_memory_versions() -> None:
    # A memory version goes to every record stating its text: r1 and r2 say the same, so
    # both hold 3 and 4 (the live head). The scrub empties r1's record, never the versions
    # the current one still holds.
    versions = [
        _version("r1", memory_versions=(2, 3, 4)),
        _version("r2", current=True, memory_versions=(3, 4)),
    ]
    judged = _judged(versions, {"r1"})
    assert judged.judgement == "scrub_only"
    assert dict(judged.scrub) == {"r1": (2,)}


def test_an_earlier_version_restating_a_kept_earlier_text_leaves_its_memory_versions() -> None:
    # r2 restates r1's text through another source, so it quotes no one and is kept as
    # written: the memory versions both hold stay, whatever the current version says.
    versions = [
        _version("r1", memory_versions=(2, 3)),
        _version("r2", memory_versions=(3,)),
        _version("r3", current=True, outcome="ship next week", memory_versions=(4,)),
    ]
    judged = _judged(versions, {"r1"})
    assert judged.judgement == "scrub_only"
    assert dict(judged.scrub) == {"r1": (2,)}
    # Two scrubbed versions sharing a memory version both lose it.
    both = _judged(versions, {"r1", "r2"})
    assert dict(both.scrub) == {"r1": (2, 3), "r2": (3,)}


def test_a_decision_naming_the_person_is_naming_and_still_scrubs_a_quoting_version() -> None:
    versions = [
        _version("r1", memory_versions=(1,)),
        _version("r2", current=True, outcome="Ana Ruiz will ship on friday"),
    ]
    judged = _judged(versions, {"r1"})
    assert judged.judgement == "naming"
    assert dict(judged.scrub) == {"r1": (1,)}


def test_an_owner_holding_the_persons_keys_names_them_and_is_cleared() -> None:
    owner = PersonRef("A. R.", keys=KEYS)
    versions = [_version("r1", current=True, owner=owner)]
    assert _judged(versions, set()).judgement == "naming"
    # A stored record the version reader does not serve holds the keys: still naming.
    held = _judged([_version("r2", current=True)], set(), held=True)
    assert (held.judgement, held.by_field, held.clear) == ("naming", True, True)
    # Another person's keys link no one.
    other = _version("r3", current=True, owner=PersonRef("Ben Ode", keys=("pk-ben",)))
    assert _judged([other], set()).judgement == ""


def test_a_pending_proposal_that_quotes_or_links_the_person_is_deleted() -> None:
    versions = [
        _version("r1", current=True),
        _version("p1", proposal=True),
        _version("p2", proposal=True, owner=PersonRef("A. R.", keys=KEYS)),
        _version("p3", proposal=True),
    ]
    judged = _judged(versions, {"p1"})
    assert judged.judgement == "naming"
    assert judged.proposals == ("p1", "p2")
    assert judged.by_field and not judged.clear
    assert dict(judged.scrub) == {}


def test_a_judgement_holds_its_quoting_ids_and_says_whether_the_erasure_deletes_it() -> None:
    versions = [_version("r1"), _version("r2", current=True), _version("p1", proposal=True)]
    kept = _judged(versions, {"r1", "p1"})
    assert (kept.judgement, kept.quoted, kept.versioned) == (
        "scrub_only",
        frozenset({"r1", "p1"}),
        True,
    )
    assert not kept.purged(include_naming=True)
    assert _judged(versions, {"r2"}).purged(include_naming=False)
    naming = _judged([_version("r3", current=True, outcome="Ana Ruiz ships it")], set())
    assert (naming.purged(include_naming=False), naming.purged(include_naming=True)) == (
        False,
        True,
    )
    # No record version: the caller judges the decision on its row's record.
    assert not _judged([], set(), held=True).versioned


def test_a_decision_nothing_quotes_or_names_is_untouched() -> None:
    assert _judged([_version("r1"), _version("r2", current=True)], set()).judgement == ""


def _edge(*quotes: Quote, uri: str = "zoom://acme/m") -> EdgeRead:
    return EdgeRead(
        doc_namespace="eng",
        source_uri=uri,
        origin="extracted",
        state="active",
        scope="",
        stance="",
        said_at=WHEN,
        speaker="",
        speaker_keys=(),
        quotes=quotes,
        record_ids=(),
    )


def _quote(text: str, record_id: str = "") -> Quote:
    return Quote(text, None, "", None, None, None, "", record_id=record_id)


def test_a_versions_texts_hold_its_own_quotes_due_text_and_peoples_names_only() -> None:
    edge = _edge(_quote("mine", "r1"), _quote("untagged"), _quote("another", "r2"))
    v = _version("r1", owner=PersonRef("Ana Ruiz"), edges=(edge,))
    assert dv.version_texts(v) == ["ship on friday", "Ana Ruiz", "mine", "untagged"]
    due = replace(v, people=replace(v.people, due=DUE, due_text="after the review"))
    assert dv.version_texts(due) == [
        "ship on friday",
        "after the review",
        "Ana Ruiz",
        "mine",
        "untagged",
    ]


def test_a_due_text_naming_the_person_makes_the_decision_a_naming_one() -> None:
    """A scrub empties a version's due text with its other texts (`SCRUBBED_FIELDS`), so
    the judgement reads it too."""
    earlier = _version("r1", outcome="ship")
    earlier = replace(earlier, people=People(due=DUE, due_text="once Ana Ruiz signs off"))
    assert _judged([earlier, _version("r2", current=True)], set()).judgement == "naming"


def test_a_kept_record_loses_the_persons_keys_and_its_scrubbed_texts_only() -> None:
    record = {
        "outcome": "ship on friday",
        "scenario": "the launch",
        "owner": "Ana Ruiz",
        "owner_ref": json.dumps({"name": "Ana Ruiz", "keys": ["pk-ana", "pk-other"]}),
        "decision_maker_ref": json.dumps({"name": "Ben Ode", "keys": ["pk-ben"]}),
        "status": "superseded",
    }
    cleared = dv.kept_record(record, scrub=False, person_keys=KEYS)
    assert json.loads(str(cleared["owner_ref"]))["keys"] == ["pk-other"]
    assert json.loads(str(cleared["decision_maker_ref"]))["keys"] == ["pk-ben"]
    assert (cleared["outcome"], cleared["owner"], cleared["status"]) == (
        "ship on friday",
        "Ana Ruiz",
        "superseded",
    )
    assert "scrubbed" not in cleared
    scrubbed = dv.kept_record(record, scrub=True, person_keys=())
    assert (scrubbed["outcome"], scrubbed["scenario"], scrubbed["scrubbed"]) == ("", "", True)
    assert scrubbed["owner"] == "Ana Ruiz"
    assert json.loads(str(scrubbed["owner_ref"]))["keys"] == ["pk-ana", "pk-other"]


def test_a_kept_record_keeps_a_ref_with_no_keys_list_as_stored() -> None:
    """No reader finds a key in a ref that is no object or has no `keys` list, so the
    rewrite leaves it, while a ref with a `keys` list loses the person's keys, also one
    the people read takes for a name alone (no `name`), since the stored people-field
    match still finds them there."""
    for raw in ("{not json", '["pk-ana"]', json.dumps({"name": "Ana Ruiz", "keys": "pk-ana"})):
        assert dv.kept_record({"owner_ref": raw}, scrub=False, person_keys=KEYS) == {
            "owner_ref": raw
        }
    nameless = dv.kept_record(
        {"owner_ref": json.dumps({"keys": ["pk-ana"]})}, scrub=False, person_keys=KEYS
    )
    assert json.loads(str(nameless["owner_ref"])) == {"keys": []}


def test_a_kept_record_keeps_a_ref_that_holds_none_of_the_persons_keys_as_stored() -> None:
    """A ref the rewrite removes no key from keeps the text its writer stored, here with
    a space after each separator and `name` before `keys`; a ref that loses a key is
    written as `decision_people.to_record` writes one. Fails when the rewrite writes
    every ref that has a `keys` list again, which changes the text of one it left."""
    theirs = json.dumps({"name": "Ana Ruiz", "keys": ["pk-ana", "pk-other"]})
    other = json.dumps({"name": "Ben Ode", "keys": ["pk-ben"]})
    cleared = '{"keys":["pk-other"],"name":"Ana Ruiz"}'
    for mine, left in (REF_FIELDS, REF_FIELDS[::-1]):
        kept = dv.kept_record({mine: theirs, left: other}, scrub=False, person_keys=KEYS)
        assert kept == {mine: cleared, left: other}
    scrubbed = dv.kept_record({"owner_ref": theirs}, scrub=True, person_keys=())
    assert scrubbed == {"owner_ref": theirs, "scrubbed": True}


def test_a_kept_record_reads_only_the_text_entries_of_a_refs_keys() -> None:
    """An entry of a ref's `keys` that is no text is nobody's key: the rewrite leaves it
    in the list beside the keys it keeps, and a ref that holds only such entries stays as
    stored. Fails when the rewrite compares an entry of another kind with the person's
    keys."""
    others: list[object] = [["pk-ana"], {"pk-ana": 1}, 7, None]
    mixed = json.dumps({"name": "Ana Ruiz", "keys": ["pk-ana", *others, "pk-other"]})
    cleared = dv.kept_record({"owner_ref": mixed}, scrub=False, person_keys=KEYS)
    assert json.loads(str(cleared["owner_ref"])) == {
        "name": "Ana Ruiz",
        "keys": [*others, "pk-other"],
    }
    alone = json.dumps({"name": "Ana Ruiz", "keys": others})
    assert dv.kept_record({"owner_ref": alone}, scrub=False, person_keys=KEYS) == {
        "owner_ref": alone
    }


def test_a_kept_record_writes_a_ref_that_names_keys_twice_with_one_keys_member() -> None:
    """A ref's text names `keys` twice: the stored people-field match reads the first
    member and the rewrite the last. The rewrite writes such a ref as `to_record` writes
    one, its last member without the person's keys, whatever the two hold, so the text
    written names `keys` once. A nested object that names `keys` twice is not the ref's
    own member, and that ref stays as stored. Fails when a ref that names `keys` twice
    stays as stored, or when a ref is written again for a nested member."""
    twice = '{{"keys":{},"name":"Ana Ruiz","keys":{}}}'
    for first, last, written in (
        ('["pk-ana"]', "[]", []),
        ("[]", '["pk-ana","pk-other"]', ["pk-other"]),
        ('["pk-ana"]', "null", None),
        ('["pk-other"]', '["pk-other"]', ["pk-other"]),
    ):
        ref = twice.format(first, last)
        one = json.dumps({"keys": written, "name": "Ana Ruiz"}, separators=(",", ":"))
        assert dv.kept_record({"owner_ref": ref}, scrub=False, person_keys=KEYS) == {
            "owner_ref": one
        }, ref
    nested = '{"keys":["pk-other"],"name":"Ana Ruiz","more":{"keys":1,"keys":2}}'
    assert dv.kept_record({"owner_ref": nested}, scrub=False, person_keys=KEYS) == {
        "owner_ref": nested
    }


def test_a_kept_record_leaves_a_ref_nested_deeper_than_the_parser_reads_as_stored() -> None:
    """A ref whose text nests ten thousand arrays is one the parser gives up on: it is no
    object the rewrite reads, and stays as stored. Fails when the rewrite raises on it,
    which fails the erasure's rewrite of the record at every run."""
    deep = '{"keys":' + "[" * 10_000 + "]" * 10_000 + "}"
    assert dv.kept_record({"owner_ref": deep}, scrub=False, person_keys=KEYS) == {"owner_ref": deep}


def test_only_the_extractors_decisions_are_purged_whole() -> None:
    assert sd.purgeable(("eng", EXTRACTOR_AGENT, "-", "-", "k"))
    assert not sd.purgeable(("eng", "planner", "-", "-", "k"))
