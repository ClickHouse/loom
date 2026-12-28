"""A source's audience admission as it is stored and governed: the enrolments read back
from a native row's options and an assigned row's history options, a value that does not
read enrols no bot, a retired row and the namespace erasure keep none, an added binding
widens, and the governance journal records a binding with its accountable person only
by a digest, sealed. Pure: the columns are built and read back with no store."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

from server.core import governance_fields as gf
from server.core import governance_journal_store as journal_store
from server.core.governance_fields import classify
from server.knowledge.domain import audience_admission as admission
from server.knowledge.domain.assigned_source import with_audience_admission, with_options
from server.knowledge.domain.audience_admission import AUDIENCE_ADMISSION, Binding, Enrolment
from server.knowledge.domain.sources import MIRRORED_ACCESS, json_object, retired
from server.knowledge.store import sources as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_source_options_reads_as import _assigned, _native, _round_trip

ANN = "ann@example.com"
ENG = Binding("group:eng", "C0ENG", False, ANN)
OPS = Binding("group:ops", "", True, ANN)
DESK = (Enrolment("desk-bot", (ENG,)),)


def test_enrolments_are_stored_by_bot_each_once_with_its_bindings_in_order() -> None:
    sent = (
        Enrolment("triage-bot", (OPS,)),
        Enrolment("desk-bot", (OPS, ENG)),
        Enrolment("desk-bot", (ENG,)),
        Enrolment("idle-bot", ()),
    )
    held = admission.normalized(sent)
    assert held == (Enrolment("desk-bot", (ENG, OPS)), Enrolment("triage-bot", (OPS,)))
    stored = admission.stored(sent)
    assert stored == [
        {"bot": "desk-bot", "bindings": [ENG.stored(), OPS.stored()]},
        {"bot": "triage-bot", "bindings": [OPS.stored()]},
    ]
    assert admission.parse(stored) == held
    assert admission.parse(None) == () and admission.stored(()) == []


@pytest.mark.parametrize(
    "value",
    [
        {"bot": "desk-bot"},
        [{"bot": "", "bindings": []}],
        [{"bot": "desk-bot", "bindings": {}}],
        [{"bot": "desk-bot", "bindings": [{**ENG.stored(), "group": "eng"}]}],
        [{"bot": "desk-bot", "bindings": [{**ENG.stored(), "accountable": ""}]}],
        # A conversation and host_enforced, or neither.
        [{"bot": "desk-bot", "bindings": [{**ENG.stored(), "host_enforced": True}]}],
        [{"bot": "desk-bot", "bindings": [{**OPS.stored(), "host_enforced": False}]}],
        [{"bot": "desk-bot", "bindings": [{**ENG.stored(), "host_enforced": "yes"}]}],
    ],
)
def test_a_stored_value_that_does_not_read_enrols_no_bot(value: Any) -> None:
    """Fails when part of a malformed value is read as enrolments: a bot would read under
    an audience no admin's call bound it to as stored."""
    assert admission.parse(value) is None
    row = store._row(_native(), store._raw_columns(_native()))
    row["options_json"] = json.dumps({AUDIENCE_ADMISSION: value, "repo": "acme/docs"})
    read = store._source(row)
    assert read.audience_admission == () and read.audience_admission_unread
    held = store._source(store._row(_native(), store._raw_columns(_native())))
    assert not held.audience_admission_unread


def test_only_an_added_binding_widens() -> None:
    both = (Enrolment("desk-bot", (ENG, OPS)),)
    assert admission.widens((), DESK) and admission.widens(DESK, both)
    assert not admission.widens(both, DESK) and not admission.widens(DESK, ())
    # Another accountable person is another binding.
    other = (Enrolment("desk-bot", (dataclasses.replace(ENG, accountable="bo@example.com"),)),)
    assert admission.widens(DESK, other)


def test_a_native_row_keeps_its_enrolments_beside_its_other_options() -> None:
    src = _native(audience_admission=DESK, discover_org_wide=True)
    options = json.loads(store._raw_columns(src)["options_json"])
    assert options == {AUDIENCE_ADMISSION: admission.stored(DESK), "discover_org_wide": True}
    assert _round_trip(src).audience_admission == DESK
    assert AUDIENCE_ADMISSION not in store._raw_columns(_native())["options_json"]


def test_an_assigned_row_keeps_them_in_its_history_options() -> None:
    row = with_audience_admission(with_options(_assigned(), discover_org_wide=True), DESK)
    assert row.worker_history is not None and row.audience_admission == DESK
    stored = json_object(row.worker_history.options_json)
    assert stored == {AUDIENCE_ADMISSION: admission.stored(DESK), "discover_org_wide": True}
    assert _round_trip(row).audience_admission == DESK
    cleared = with_audience_admission(row, ())
    assert cleared.worker_history is not None
    assert cleared.worker_history.options_json == '{"discover_org_wide":true}'
    assert _round_trip(cleared).audience_admission == ()


def test_a_retired_row_keeps_no_enrolment() -> None:
    """Fails when a retired source keeps the login handles of its accountable people,
    which nothing reads once it is retired."""
    native = retired(_native(audience_admission=DESK), pending_delete=True)
    assert native.audience_admission == ()
    assert AUDIENCE_ADMISSION not in store._raw_columns(native)["options_json"]
    worker = with_audience_admission(with_options(_assigned(), discover_org_wide=True), DESK)
    worker = retired(worker, pending_delete=False)
    assert worker.audience_admission == () and worker.worker_history is not None
    assert worker.worker_history.options_json == '{"discover_org_wide":true}'


def test_the_erasure_writes_retired_an_inactive_row_that_kept_its_enrolments() -> None:
    """Fails when the namespace erasure passes over an inactive assigned row whose history
    options still hold enrolments, as a build that does not know the key retires it."""
    kept = dataclasses.replace(with_audience_admission(_assigned(), DESK), active=False)
    assert kept.worker_history is not None
    row = store._row(kept, store._history_columns(kept, kept.worker_history))
    for retire in (store.retire_mapped, store.retire_frozen):
        ch = RecordingCH().on("FROM loom.knowledge_sources FINAL", [row])
        assert asyncio.run(retire("acme", ["docs"], ch=ch)) == 1
        assert ch.statements("JSONHas(options_json, 'audience_admission')")
        (written,) = ch.inserted("loom.knowledge_sources")
        assert AUDIENCE_ADMISSION not in written["options_json"] and not written["active"]


def _source_row(enrolments: tuple[Enrolment, ...]) -> dict[str, Any]:
    options: dict[str, Any] = {"repo": "acme/docs"}
    if enrolments:
        options[AUDIENCE_ADMISSION] = admission.stored(enrolments)
    return {
        "org": "acme",
        "namespace": "docs",
        "name": "drive",
        "access": MIRRORED_ACCESS,
        "config_json": "{}",
        "options_json": json.dumps(options),
    }


def test_an_added_binding_widens_the_journal_and_names_no_person() -> None:
    """Fails when a binding, which lets a bot read per-item copies under a group audience,
    changes with no record, or when its record names the accountable person, which the
    journal outlives, or holds their digest unsealed."""
    rule = gf.GOVERNED_FIELDS[("loom.knowledge_sources", AUDIENCE_ADMISSION)]
    assert rule.json_path == ("options_json", AUDIENCE_ADMISSION)
    assert rule.since == admission.AUDIENCE_ADMISSION_MIGRATION
    table = "loom.knowledge_sources"
    both = (Enrolment("desk-bot", (ENG, OPS)),)
    widened = classify(table, _source_row(DESK), _source_row(both))
    (added,) = widened.widening[AUDIENCE_ADMISSION]["added"]
    assert not widened.restrictive
    bot, group, conversation, host, digest = added.split("|")
    assert (bot, group, conversation, host) == ("desk-bot", "group:ops", "", "host_enforced")
    assert len(digest) == 16 and ANN not in added
    # The digest is of a handle one could guess, so the journal seals the field's record.
    record = {"record_id": "r-1", "body": {"widening": widened.widening}}
    sealed = journal_store.seal_record(record, key=bytes(range(32)), period="2026-04")
    assert sealed["body"]["widening"][AUDIENCE_ADMISSION].startswith("s1:2026-04:")
    assert digest not in json.dumps(sealed)
    narrowed = classify(table, _source_row(both), _source_row(()))
    assert len(narrowed.restrictive[AUDIENCE_ADMISSION]["removed"]) == 2
    assert not narrowed.widening
    # Another accountable person is a binding removed and one added.
    other = (Enrolment("desk-bot", (dataclasses.replace(ENG, accountable="bo@example.com"),)),)
    moved = classify(table, _source_row(DESK), _source_row(other))
    assert set(moved.widening) == set(moved.restrictive) == {AUDIENCE_ADMISSION}
    # A new source records enrolments only when it is added with them.
    assert set(classify(table, None, _source_row(DESK)).widening) == {AUDIENCE_ADMISSION}
    assert AUDIENCE_ADMISSION not in classify(table, None, _source_row(())).widening


@pytest.mark.parametrize(
    ("name", "old", "new", "effect"),
    [
        ("knowledge_audience_admission_min_members", 3, 2, "widening"),
        ("knowledge_audience_admission_min_members", 2, 3, "restrictive"),
        ("knowledge_audience_admission_max_members", 50, 80, "widening"),
        ("knowledge_audience_admission_max_members", 50, 20, "restrictive"),
    ],
)
def test_the_group_bounds_are_governed(name: str, old: int, new: int, effect: str) -> None:
    """Fails when a deployment admits per-item content under more groups with no record:
    a lower least or a higher most member count."""
    effects, _ = gf.effect_of(gf.GOVERNED_SETTINGS[name], old, new)
    assert effects == {effect}
