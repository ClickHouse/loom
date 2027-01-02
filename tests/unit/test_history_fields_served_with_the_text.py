"""`memory.history` serves a version's attested hash, lock reason, set-aside note and
the labels a write set from its text, each taken from the version's text or written about
it, only with that text. A version it lists without its text (a redacted one, one at or
below a version an expiry anonymized, one whose text matches a deletion, one whose value
the read found no row of) carries none of them; who attested it and when, and the lock's
mode and end, stay. `verified_sha256` is served where it names the text the version
serves, which is where `memory.get` reads the version, as the head, as `human` or
`process`, whoever wrote the hash: a revision carries its attestation forward, so it can
store the hash of an earlier text."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.core.hashing import served_content_sha256, sha256_value
from server.memory.app import verify
from server.memory.app.curation import history_row
from server.memory.app.get_output import row_output
from server.memory.app.past_time import HistoryGuard
from server.memory.domain.sensitivity import sensitivity_tags
from server.memory.domain.trust import CONFIRMED_STATES
from server.memory.store.history import HistoryVersion
from server.memory.store.rows import MemoryRow

TEXT = "Deploys run on Tuesday."
REVISED = "Deploys run on Thursday."
NOTE = "set-aside-note:waiting on the vendor's answer"
OTHERS = ["deploy", "set-aside:priority", "set-aside-on:2026-01-05"]
# The labels a write sets from the text.
LABELS = ["sensitivity:medium", "attribute:health"]
TAGS = [*OTHERS, NOTE, *LABELS]
VERIFIER = "human:reviewer"
ATTESTED_AT = datetime(2026, 1, 3)
LOCK_REASON = "Tuesday's deploy is under audit"
LOCK_UNTIL = datetime(2026, 6, 1)
# The key of `_version`, under the name it is held under.
KEY = ("n", ("bot", "-", "-", "k"))
SERVES_ALL = HistoryGuard("k", frozenset(), {}, frozenset())


def _version(text: str = json.dumps(TEXT), column: str = "{}", **over: Any) -> HistoryVersion:
    """A version as the history reads it, locked, whose attestation names `TEXT`."""
    return HistoryVersion.from_row(
        {
            "memory_id": "m",
            "version": 7,
            "value": text,
            "value_json": column,
            "confidence": 1.0,
            "source_trace": "",
            "source_class": "",
            "namespace": "n",
            "agent": "bot",
            "user_id": "-",
            "session_id": "-",
            "created_at": datetime(2026, 1, 1),
            "tags": TAGS,
            "verified_by": VERIFIER,
            "verified_at": ATTESTED_AT,
            "verified_sha256": sha256_value(TEXT),
            "lock_mode": "no_delete",
            "lock_reason": LOCK_REASON,
            "lock_until": LOCK_UNTIL,
            **over,
        }
    )


# Each way the history lists a version without its text: the fields of the version, and
# the guard it is read under.
WITHOUT_TEXT: dict[str, tuple[dict[str, Any], HistoryGuard]] = {
    "redacted": (
        {"value": json.dumps("[REDACTED]"), "redacted_at": datetime(2026, 2, 1)},
        SERVES_ALL,
    ),
    "under an anonymized version": (
        {},
        HistoryGuard("k", frozenset(), {KEY: (9, datetime(2026, 2, 1))}, frozenset()),
    ),
    "refused": ({}, HistoryGuard("k", frozenset(), {}, frozenset({("m", 7)}))),
    "no value read": ({"value": "", "value_json": ""}, SERVES_ALL),
}


@pytest.mark.parametrize("way", WITHOUT_TEXT)
def test_a_version_listed_without_its_text_serves_nothing_written_about_it(way: str) -> None:
    """Fails when a version the history lists without its text serves the hash its
    attestation names, its lock reason, its set-aside note or a label set from its text,
    or drops who attested it and when, the lock's mode and end, or another tag."""
    over, guard = WITHOUT_TEXT[way]
    row = history_row(_version(**over), guard, set())
    assert (row.verified_sha256, row.lock_reason, row.tags) == ("", "", OTHERS)
    assert (row.verified_by, row.verified_at) == (VERIFIER, ATTESTED_AT)
    assert (row.lock_mode, row.lock_until) == ("no_delete", LOCK_UNTIL)


def test_a_version_without_its_text_of_a_high_key_serves_no_people_tag_either() -> None:
    """Fails when a version listed without its text of a key with a `high` version
    keeps its people tags once its note and labels are dropped, or keeps one of those."""
    guard = HistoryGuard("k", frozenset(), {}, frozenset({("m", 7)}), high=frozenset({KEY}))
    row = history_row(_version(tags=[*TAGS, "decision:owner:ka"]), guard, set())
    assert row.tags == OTHERS


@pytest.mark.parametrize(
    "label", ["Sensitivity:Medium", " sensitivity:medium", "\tSENSITIVITY:MEDIUM "]
)
def test_a_label_as_a_caller_spelled_it_is_dropped_as_the_one_a_write_sets(label: str) -> None:
    """Fails when a version listed without its text keeps a label tag the caller sent in
    another case or with whitespace around it: a write sets no label tag beside one that
    differs from it in those alone, so that tag is the row's label. Fails too when it keeps
    a tag that holds a label's prefix past its start, which a trim would keep."""
    over, guard = WITHOUT_TEXT["redacted"]
    spelled = [*OTHERS, label, " Attribute:Health", "team-attribute:eu"]
    assert sensitivity_tags("medium", spelled) == []
    assert history_row(_version(tags=spelled, **over), guard, set()).tags == OTHERS


def test_a_version_served_with_its_text_serves_what_is_written_about_it() -> None:
    """Fails when a version served with its text loses the hash its attestation names,
    its lock reason, its set-aside note or a label."""
    row = history_row(_version(), SERVES_ALL, set())
    assert row.value == TEXT
    assert row.verified_sha256 == sha256_value(TEXT) == row.content_sha256
    assert (row.lock_reason, row.tags) == (LOCK_REASON, TAGS)


def test_a_revision_of_an_attested_text_serves_no_attested_hash() -> None:
    """Fails when a revision, which carries the attestation of the text it replaced,
    serves the hash of that text, or drops who attested and when."""
    revised = history_row(_version(json.dumps(REVISED), version=8), SERVES_ALL, set())
    assert revised.value == REVISED
    assert revised.verified_sha256 == ""
    assert (revised.verified_by, revised.verified_at) == (VERIFIER, ATTESTED_AT)
    # Its text is served, so what is written about that text is.
    assert (revised.lock_reason, revised.tags) == (LOCK_REASON, TAGS)


def test_a_version_nobody_attested_serves_no_attested_hash() -> None:
    """Fails when a version that names no verifier serves a hash as attested."""
    row = history_row(_version(verified_by="", verified_at=None), SERVES_ALL, set())
    assert row.verified_sha256 == ""


# (the stored text, the JSON column beside it, the value a ClickHouse head serves)
SHAPES: dict[str, tuple[str, str, Any]] = {
    "a string": (json.dumps(TEXT), "{}", TEXT),
    "an object": (
        '{"window": "Tue and Thu"}',
        '{"window":"Tue and Thu"}',
        {"window": "Tue and Thu"},
    ),
    "a null member": (
        '{"window": "Tue and Thu", "owner": null}',
        '{"window":"Tue and Thu"}',
        {"window": "Tue and Thu"},
    ),
    "an empty object": ('{"meta": {}, "a": 1}', '{"a":1}', {"a": 1}),
    "a whole float": ('{"score": 1.0}', '{"score":1}', {"score": 1}),
    "a dotted key": ('{"a.b": "x"}', '{"a":{"b":"x"}}', {"a": {"b": "x"}}),
}
# The shapes whose stored text hashes as the value a ClickHouse head serves.
SERVED_AS_WRITTEN = {"a string", "an object"}


def _head(served: Any, sha: str) -> MemoryRow:
    """The head `memory.get` reads for a version that serves `served`, attested on `sha`."""
    return MemoryRow(
        org="o",
        namespace="n",
        agent="bot",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        pinned=False,
        expires_at=None,
        value=served,
        confidence=1,
        version=7,
        created_at=datetime(2026, 1, 1),
        memory_id="00000000-0000-4000-8000-000000000001",
        verified_by=VERIFIER,
        verified_at=ATTESTED_AT,
        verified_sha256=sha,
    )


def _read_as_head(served: Any, sha: str) -> str:
    """The `verification` `memory.get` answers for the version as the head."""
    head = _head(served, sha)
    return row_output(
        head,
        sha=served_content_sha256(head.value),
        canonical_key=None,
        duplicate_of="",
        superseded_by="",
    ).verification


def _listed(shape: str, sha: str) -> str:
    """The `verified_sha256` the history serves for the shape's version, attested on `sha`."""
    text, column, _ = SHAPES[shape]
    return history_row(
        _version(text, column, verified_sha256=sha), SERVES_ALL, set()
    ).verified_sha256


@pytest.mark.parametrize("shape", SHAPES)
def test_an_attestation_of_the_served_value_keeps_its_hash(shape: str) -> None:
    """Fails when the history reads a `memory.verify` attestation of the value a version
    serves as one of another text: the stored text of an object can differ from the
    value a ClickHouse head serves, and `memory.verify` hashes the served value."""
    served = SHAPES[shape][2]
    sha = verify.current_content_sha256(_head(served, ""))
    assert _read_as_head(served, sha) == "human"
    assert _listed(shape, sha) == sha


@pytest.mark.parametrize("shape", SHAPES)
def test_a_hash_of_the_stored_text_is_served_where_the_head_reads_it_attested(shape: str) -> None:
    """Fails when the history and `memory.get` disagree on an attestation that stores the
    row's content hash, as a person's own edit of a verified text and an accepted
    proposal write it. It is the hash of the value as written: where a ClickHouse head
    serves an object otherwise than it was written, `memory.get` reads the attestation
    as `stale` and the history serves no hash."""
    text, _, served = SHAPES[shape]
    sha = sha256_value(json.loads(text))
    attested = _read_as_head(served, sha) in CONFIRMED_STATES
    assert attested is (shape in SERVED_AS_WRITTEN)
    assert _listed(shape, sha) == (sha if attested else "")


@pytest.mark.parametrize("shape", sorted(set(SHAPES) - SERVED_AS_WRITTEN))
def test_under_postgres_a_hash_of_the_stored_text_is_served(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the history under Postgres, where a head serves its stored text, reads
    an attestation of that text as one of another."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    written = json.loads(SHAPES[shape][0])
    sha = sha256_value(written)
    assert _read_as_head(written, sha) == "human"
    assert _listed(shape, sha) == sha
