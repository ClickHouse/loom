"""A person erasure judges a decision version by version: what its current version, its
earlier versions and its pending proposals say of the person, and whether its owner or
decision maker holds their keys, decides whether it is purged, kept with its earlier
versions scrubbed, or kept with the person unlinked. Pure, no store.

A defect these fail on: a decision purged because an earlier version quotes the person, a
decision named only as owner left linked, a kept decision's quoting proposal kept, a quote
tagged to another version counted for this one, and a kept record that loses its names or
keeps the person's keys.
"""

from __future__ import annotations

import json
from datetime import datetime

from server.memory.app import speaker_decisions as sd
from server.memory.app.decision_versions_read import EdgeRead, VersionRead
from server.memory.domain.decision_people import People, PersonRef
from server.memory.domain.lineage import Quote

WHEN = datetime(2026, 12, 1, 9, 0)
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


def _judged(versions: list[VersionRead], quoted: set[str], *, held: bool = False) -> sd.Judged:
    return sd.judged_versions(versions, quoted, held=held, person_keys=KEYS, needles=NEEDLES)


def test_a_decision_whose_current_version_quotes_the_person_is_quoting() -> None:
    versions = [_version("r1"), _version("r2", current=True)]
    assert _judged(versions, {"r2"}).judgement == "quoting"


def test_a_decision_only_an_earlier_version_quotes_stays_with_that_version_scrubbed() -> None:
    versions = [_version("r1", memory_versions=(2, 3)), _version("r2", current=True)]
    judged = _judged(versions, {"r1"})
    assert judged.judgement == "scrub_only"
    assert dict(judged.scrub) == {"r1": (2, 3)}
    assert (judged.proposals, judged.clear, judged.by_field) == ((), False, False)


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


def test_a_versions_texts_hold_its_own_quotes_and_its_peoples_names_only() -> None:
    edge = _edge(_quote("mine", "r1"), _quote("untagged"), _quote("another", "r2"))
    v = _version("r1", owner=PersonRef("Ana Ruiz"), edges=(edge,))
    assert sd.version_texts(v) == ["ship on friday", "Ana Ruiz", "mine", "untagged"]


def test_a_kept_record_loses_the_persons_keys_and_its_scrubbed_texts_only() -> None:
    record = {
        "outcome": "ship on friday",
        "scenario": "the launch",
        "owner": "Ana Ruiz",
        "owner_ref": json.dumps({"name": "Ana Ruiz", "keys": ["pk-ana", "pk-other"]}),
        "decision_maker_ref": json.dumps({"name": "Ben Ode", "keys": ["pk-ben"]}),
        "status": "superseded",
    }
    cleared = sd.kept_record(record, scrub=False, person_keys=KEYS)
    assert json.loads(str(cleared["owner_ref"]))["keys"] == ["pk-other"]
    assert json.loads(str(cleared["decision_maker_ref"]))["keys"] == ["pk-ben"]
    assert (cleared["outcome"], cleared["owner"], cleared["status"]) == (
        "ship on friday",
        "Ana Ruiz",
        "superseded",
    )
    assert "scrubbed" not in cleared
    scrubbed = sd.kept_record(record, scrub=True, person_keys=())
    assert (scrubbed["outcome"], scrubbed["scenario"], scrubbed["scrubbed"]) == ("", "", True)
    assert scrubbed["owner"] == "Ana Ruiz"
    assert json.loads(str(scrubbed["owner_ref"]))["keys"] == ["pk-ana", "pk-other"]


def test_only_the_extractors_decisions_are_purged_whole() -> None:
    assert sd.purgeable(("eng", sd.EXTRACTOR_AGENT, "-", "-", "k"))
    assert not sd.purgeable(("eng", "planner", "-", "-", "k"))
