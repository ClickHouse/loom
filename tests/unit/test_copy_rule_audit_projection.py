"""A copy's audit subject as a reader of the destination gets it: whole for a caller
who reads the copy's source namespace, and for every other caller, an unreadable
subject and a failed scope check included, without the source's name and, for a copy
rule run, without the counts of the source.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.auth import authz
from server.auth.fail_closed import answered_unverified
from server.code.domain.audit_names import NAMING_OPS
from server.core import label_scope, request_work
from server.core.errors import BackendUnavailableError
from server.core.label_scope import Removal
from server.erasure.domain import failure_reason
from server.erasure.domain.failure_reason import caller_audit_subject, kept_as_stored
from server.identity.app import restricted_access
from server.identity.domain.label_settings_audit import CHANGED_EVENT as LABEL_SETTINGS_EVENT
from server.memory.api.models_copy_rules import MemoryCopyRuleRunOutput
from server.memory.api.ops_copy_rules import memory_copy_rule_run
from server.memory.app import copy_rule_audit, copy_rules
from server.memory.domain.audit_naming import NAMING_EVENTS
from server.memory.domain.copy_rules import (
    RUN_EVENT,
    RUN_SUBJECT_KEPT,
    RUN_SUBJECT_WITHHELD,
    SOURCE_NAMING_EVENTS,
    scoped_run_subject,
)
from server.operations.base import Role

ORG = "acme"
APPLIED = [{"memory_key": "runbook/deploy", "target_memory_id": "m-1", "content_sha256": "ab" * 32}]
SUBJECT: dict[str, Any] = {
    "rule_id": "runbooks",
    "revision": 3,
    "conditions_sha256": "cd" * 32,
    "from_namespace": "notes",
    "dry_run": False,
    "matched": 41,
    "would_apply": 0,
    "applied": 1,
    "failed": 2,
    "noop": 5,
    "refused": 7,
    "already_copied": 26,
    "pending": 4,
    "truncated": False,
    "reasons": {"pending": 5, "sensitive": 7},
    "applied_rows": APPLIED,
}
# Stored as the audit log stores it: key order and spacing are the writer's.
STORED = json.dumps(SUBJECT)
DESTINATION_FIELDS = {
    "rule_id": "runbooks",
    "revision": 3,
    "conditions_sha256": "cd" * 32,
    "from_namespace": "",
    "dry_run": False,
    "applied": 1,
    "pending": 4,
    "applied_rows": APPLIED,
    "source_counts": "withheld",
}


def test_a_non_reader_of_the_source_keeps_destination_fields_only() -> None:
    answered = caller_audit_subject(RUN_EVENT, STORED, org=ORG, readable_names=frozenset({"other"}))
    assert json.loads(answered) == DESTINATION_FIELDS
    assert not set(RUN_SUBJECT_WITHHELD) & set(json.loads(answered))
    assert scoped_run_subject(SUBJECT) == {**DESTINATION_FIELDS, "from_namespace": "notes"}
    # A field that names who and what made a run is kept where a row holds it, and one
    # in neither list is dropped.
    later = {**SUBJECT, "trigger": "schedule", "executed_as": "copy_rule:runbooks@3", "new": 9}
    kept = scoped_run_subject(later)
    assert (kept["trigger"], kept["executed_as"]) == ("schedule", "copy_rule:runbooks@3")
    assert "new" not in kept


def test_a_reader_of_the_source_gets_the_subject_whole() -> None:
    notes = frozenset({"notes"})
    answered = caller_audit_subject(
        RUN_EVENT, STORED, org=ORG, readable_names=notes, counted_sources=notes
    )
    # Byte for byte: no key is added, sorted or spaced again.
    assert answered == STORED


def test_a_reader_of_the_source_not_served_its_counts_gets_the_destination_fields() -> None:
    """A reader of the source whose label scope leaves some of its memories out is not
    among the `counted_sources` (`copy_rule_audit.counted_sources`), and is answered
    what every other viewer of the destination is. Fails when the counts reach it."""
    notes = frozenset({"notes"})
    answered = caller_audit_subject(RUN_EVENT, STORED, org=ORG, readable_names=notes)
    assert json.loads(answered) == DESTINATION_FIELDS
    # A counted source serves no count to a caller who does not read it.
    other = caller_audit_subject(
        RUN_EVENT, STORED, org=ORG, readable_names=frozenset(), counted_sources=notes
    )
    assert json.loads(other) == DESTINATION_FIELDS
    # A save's or a copy's row names no count: the source's name follows the read alone.
    saved = json.dumps({"rule_id": "runbooks", "from_namespace": "notes"})
    assert caller_audit_subject("memory.copy_rule.set", saved, org=ORG, readable_names=notes) == (
        saved
    )


def test_the_default_withholds() -> None:
    assert json.loads(caller_audit_subject(RUN_EVENT, STORED, org=ORG)) == DESTINATION_FIELDS


@pytest.mark.parametrize("stored", ["not json", "[1, 2]", '"notes"', "", "null"])
def test_a_subject_that_is_not_an_object_is_withheld_whole(stored: str) -> None:
    for readable in (frozenset(), frozenset({"notes"})):
        answered = caller_audit_subject(RUN_EVENT, stored, org=ORG, readable_names=readable)
        assert json.loads(answered) == {"source_counts": "withheld"}
    # A source that is not a name is no source a caller reads.
    odd = json.dumps({**SUBJECT, "from_namespace": ["notes"]})
    answered = caller_audit_subject(RUN_EVENT, odd, org=ORG, readable_names=frozenset({"notes"}))
    assert "matched" not in json.loads(answered)


@pytest.mark.parametrize(
    "event", ["memory.copy_rule.set", "memory.copy_to", "memory.cross_promote"]
)
def test_a_save_or_a_copy_names_its_source_only_to_a_reader_of_it(event: str) -> None:
    """Fails when a rule save's or a copy's audit row tells a caller who does not read
    the source its name or the id of the source row, or changes any other field."""
    fields = {"rule_id": "runbooks", "from_namespace": "notes", "to_namespace": "team"}
    for row in (fields, {**fields, "from_memory_id": "m-1", "to_memory_id": "m-2"}):
        stored = json.dumps(row)
        assert (
            caller_audit_subject(event, stored, org=ORG, readable_names=frozenset({"notes"}))
            == stored
        )
        for readable in (frozenset(), frozenset({"other"})):
            answered = caller_audit_subject(event, stored, org=ORG, readable_names=readable)
            assert json.loads(answered) == {
                **row,
                "from_namespace": "",
                **({"from_memory_id": ""} if "from_memory_id" in row else {}),
            }
    # A row that names no source, or is no JSON object, is answered as stored.
    for plain in (json.dumps({"rule_id": "runbooks"}), "not json", "[]"):
        assert caller_audit_subject(event, plain, org=ORG) == plain


def test_other_events_are_untouched() -> None:
    readable = frozenset({"notes"})
    failed = json.dumps({"saga_id": "s", "error": "memory.delete: Code: 60. DB::Exception: x"})
    cut = json.loads(
        caller_audit_subject("erasure.failed", failed, org=ORG, readable_names=readable)
    )
    assert cut == {"saga_id": "s", "error": "memory.delete"}
    written = json.dumps({"memory_key": "k", "matched": 3, "from_namespace": "elsewhere"})
    assert caller_audit_subject("memory.set", written, org=ORG) == written
    assert caller_audit_subject("memory.set", "not json", org=ORG) == "not json"


def test_every_field_a_run_records_is_kept_or_withheld() -> None:
    row = {"memory_key": "k", "agent": "a", "session_id": "-", "memory_id": "m"}
    answer = MemoryCopyRuleRunOutput(
        rule_id="runbooks",
        revision=1,
        from_namespace="notes",
        conditions_sha256="ab" * 32,
        matched=1,
        would_apply=0,
        noop=0,
        refused=0,
        already_copied=0,
        truncated=False,
        rows=[{**row, "content_sha256": "ab" * 32, "status": "applied", "target_memory_id": "t"}],
        dry_run=False,
        applied=1,
    )
    rule = {
        "org": "acme",
        "namespace": "team",
        "rule_id": "runbooks",
        "revision": 1,
        "owner": "alice",
    }
    # The subject the stored row holds, which `run_audit_subject` returns as kept.
    recorded = set(copy_rules._run_subject(answer, rule, "manual", []))
    kept, withheld = set(RUN_SUBJECT_KEPT), set(RUN_SUBJECT_WITHHELD)
    assert not kept & withheld
    assert recorded <= kept | withheld, f"unclassed: {sorted(recorded - kept - withheld)}"
    assert withheld <= recorded


def test_the_event_name_is_the_ops() -> None:
    assert RUN_EVENT == memory_copy_rule_run.name


class _Checks:
    """The scope check and the restricted-access note of `readable_names`: the caller
    reads `reads` of `of_org`, a check of a namespace in `raises` fails, the grant of one
    in `unread` could not be read, and each call is kept."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        reads: set[str],
        raises: set[str],
        unread: frozenset[str] = frozenset(),
        of_org: str = "acme",
    ) -> None:
        self.asked: list[str] = []
        self.noted: list[tuple[str, str]] = []

        async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
            assert (org, role) == (of_org, Role.VIEWER)
            self.asked.append(namespace)
            if namespace in raises:
                raise BackendUnavailableError("the grant read failed")
            return None if namespace in unread else namespace in reads

        async def note(auth: Any, *, op: str, org: str, namespace: str, transport: str) -> bool:
            self.noted.append((op, namespace))
            return False

        monkeypatch.setattr(authz, "row_reach", row_reach)
        monkeypatch.setattr(restricted_access, "note_restricted_access", note)


def _run(source: Any) -> tuple[str, str]:
    return RUN_EVENT, json.dumps({**SUBJECT, "from_namespace": source})


async def test_rows_of_other_events_cost_no_scope_check(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = _Checks(monkeypatch, {"notes"}, set())
    others = [
        ("memory.set", json.dumps({"from_namespace": "notes"})),
        ("memory.copy_to", json.dumps({"to_namespace": "notes"})),
        (RUN_EVENT, "not json"),
        (RUN_EVENT, "[]"),
        _run(7),
        _run(""),
    ]
    assert await copy_rule_audit.readable_names("acme", others, op="audit.list") == frozenset()
    assert await copy_rule_audit.readable_names("acme", [], op="audit.list") == frozenset()
    assert (checks.asked, checks.noted) == ([], [])
    # A run, a save and a copy that name a source make one check for each source, and
    # a source the caller reads is noted for the op.
    saved = ("memory.copy_rule.set", json.dumps({"from_namespace": "notes"}))
    copied = ("memory.copy_to", json.dumps({"from_namespace": "kept"}))
    readable = await copy_rule_audit.readable_names(
        "acme", [*others, _run("notes"), _run("hidden"), saved, copied], op="erasure.export"
    )
    assert readable == frozenset({"notes"})
    assert checks.asked == ["hidden", "kept", "notes"]
    assert checks.noted == [("erasure.export", "notes")]


async def test_a_scope_check_that_raises_withholds_that_source(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    checks = _Checks(monkeypatch, {"down", "notes"}, {"down"})
    rows = [_run("down"), _run("notes")]
    with caplog.at_level("WARNING"):
        readable = await copy_rule_audit.readable_names("acme", rows, op="audit.list")
    assert readable == frozenset({"notes"}) and checks.asked == ["down", "notes"]
    assert "BackendUnavailableError" in caplog.text and "grant read failed" not in caplog.text
    down, notes = (
        json.loads(
            caller_audit_subject(
                event, subject, org=ORG, readable_names=readable, counted_sources=readable
            )
        )
        for event, subject in rows
    )
    assert "matched" not in down and down["source_counts"] == "withheld"
    assert notes["matched"] == 41 and "source_counts" not in notes


async def test_a_source_whose_grant_could_not_be_read_is_withheld_and_marks_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = _Checks(monkeypatch, {"notes"}, set(), frozenset({"unread"}))
    rows = [_run("notes"), _run("unread")]
    request_work.begin()
    readable = await copy_rule_audit.readable_names("acme", rows, op="audit.list")
    assert readable == frozenset({"notes"}) and checks.asked == ["notes", "unread"]
    # Only the source the caller reads is noted, and the unread grant marks the request.
    assert checks.noted == [("audit.list", "notes")]
    assert answered_unverified()


async def test_a_page_of_500_run_rows_checks_each_source_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = [f"source-{n}" for n in range(10)]
    checks = _Checks(monkeypatch, set(sources[:5]), set())
    page = [_run(sources[n % 10]) for n in range(500)]
    readable = await copy_rule_audit.readable_names("acme", page, op="audit.list")
    assert readable == frozenset(sources[:5])
    assert checks.asked == sorted(sources)
    assert len(checks.noted) == 5


# A removal that lapsed for some readers of `notes`.
_LAPSED = Removal("notes", "r9", 0, "default_label")


def _scopes(monkeypatch: pytest.MonkeyPatch) -> tuple[list[tuple[str, ...]], set[str]]:
    """A label scope loader that records the targets each scope was taken of, and leaves
    out the memories `_LAPSED` covers in each target the returned set holds."""
    taken: list[tuple[str, ...]] = []
    lapsed: set[str] = set()

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        taken.append(tuple(targets))
        unheld = {t: (_LAPSED.entry,) for t in targets if t in lapsed}
        return label_scope.LabelScope(targets=tuple(targets), unheld=unheld)

    monkeypatch.setattr(label_scope, "_loader", loader)
    return taken, lapsed


async def test_a_runs_counts_are_served_to_a_reader_of_the_source_whose_label_scope_leaves_none_of_it_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run's row counts memories of its source without naming them, some of which may
    carry a removal. Its counts are served only where the caller reads the source and its
    label scope of the source leaves no memory out, decided by the source and the same for
    every run of it. The scope of each source the caller reads is taken once, and none of a
    source it does not read. Fails when a count is served past a removal the caller's
    scope leaves out, or when the answer or what is taken follows a row."""
    taken, lapsed = _scopes(monkeypatch)
    rows = [
        _run("notes"),
        _run("notes"),
        _run("hidden"),
        ("memory.copy_to", json.dumps({"from_namespace": "kept"})),
        (RUN_EVENT, "not json"),
    ]
    readable = frozenset({"notes", "kept"})
    counted = await copy_rule_audit.counted_sources(ORG, rows, readable, op="audit.list")
    assert (counted, taken) == (frozenset({"notes"}), [("notes",)])
    lapsed.add("notes")
    counted = await copy_rule_audit.counted_sources(ORG, rows, readable, op="audit.list")
    assert counted == frozenset()
    taken.clear()
    assert await copy_rule_audit.counted_sources(ORG, rows, frozenset(), op="audit.list") == (
        frozenset()
    )
    assert taken == []


async def test_a_label_scope_that_cannot_be_read_withholds_the_counts_and_marks_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        raise BackendUnavailableError("the label state went unread")

    monkeypatch.setattr(label_scope, "_loader", loader)
    request_work.begin()
    counted = await copy_rule_audit.counted_sources(
        ORG, [_run("notes")], frozenset({"notes"}), op="audit.list"
    )
    assert counted == frozenset()
    assert answered_unverified()


@pytest.mark.parametrize(
    "unverified", [True, False], ids=["removals_unread", "removals_past_their_bound"]
)
async def test_a_label_scope_without_the_removals_withholds_the_counts(
    monkeypatch: pytest.MonkeyPatch, unverified: bool
) -> None:
    """A scope whose removals went unread, or ran past `label_removals_max`, names no
    entry in `unheld` and leaves out every memory of the source that carries one the
    caller is not shown to hold (`summary_unread`). Its source's counts are withheld.
    Fails when the check reads `unheld` alone."""

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=tuple(targets), summary_unread=True, removals_unverified=unverified
        )

    monkeypatch.setattr(label_scope, "_loader", loader)
    counted = await copy_rule_audit.counted_sources(
        ORG, [_run("notes")], frozenset({"notes"}), op="audit.list"
    )
    assert counted == frozenset()


@pytest.mark.parametrize("lapsed_for_caller", [False, True], ids=["reads_all", "leaves_out"])
async def test_audit_list_and_an_export_answer_a_runs_counts_by_the_callers_label_scope(
    monkeypatch: pytest.MonkeyPatch, lapsed_for_caller: bool
) -> None:
    """`audit.list` and `erasure.export` answer a run's row whole only to a reader of its
    source whose label scope of it leaves none of its memories out, and a source the
    caller does not read never. Fails when either reader stops passing the counted
    sources to the projection, or passes them for a source the scope leaves out of."""
    from server.erasure.app import handlers
    from server.insights.app import audit
    from server.insights.store.audit import AuditRow

    _Checks(monkeypatch, {"notes"}, set())
    _, lapsed = _scopes(monkeypatch)
    if lapsed_for_caller:
        lapsed.add("notes")
    stored = [_run("notes")[1], _run("vault")[1]]
    whole = not lapsed_for_caller
    expected = [
        json.loads(stored[0]) if whole else DESTINATION_FIELDS,
        DESTINATION_FIELDS,
    ]
    _, exported = await handlers._as_answered(
        ORG, [], [{"event_type": RUN_EVENT, "subject": s, "namespace": "team"} for s in stored]
    )
    assert [json.loads(str(r["subject"])) for r in exported] == expected
    page = [
        AuditRow(
            ts=datetime(2030, 1, 1),
            event_type=RUN_EVENT,
            org=ORG,
            namespace="team",
            actor="alice",
            subject=s,
            request_id="r",
        )
        for s in stored
    ]
    listed = await audit._answered(ORG, page)
    assert [json.loads(r.subject) for r in listed] == expected


async def test_a_copys_ledger_row_names_its_source_only_to_a_reader_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`erasure.export` answers agent_events rows with their arguments. Fails when the
    ledger row of a copy tells a caller who does not read the source its name, when a
    source in both sections is checked twice, or when another row or field changes."""
    checks = _Checks(monkeypatch, {"notes"}, set())
    copies = [
        {"operation": op, "args": {"from_namespace": source, "memory_key": "k"}}
        for op in ("memory.copy_to", "memory.cross_promote", "memory.copy_rule.set")
        for source in ("notes", "hidden")
    ]
    # A run's answer names the source in the ledger as `out_from_namespace`.
    runs = [
        {"operation": RUN_EVENT, "args": {"out_from_namespace": source, "rule_id": "r"}}
        for source in ("notes", "hidden")
    ]
    others = [
        {"operation": "memory.set", "args": {"from_namespace": "hidden"}},
        {"operation": "memory.set", "args": {"out_from_namespace": "hidden"}},
        {"operation": "memory.copy_to", "args": {"memory_key": "k"}},
        {"operation": "memory.copy_to", "args": {}},
    ]
    readable = await copy_rule_audit.readable_names(
        "acme", [_run("hidden")], op="erasure.export", ledger_rows=[*copies, *runs, *others]
    )
    assert readable == frozenset({"notes"}) and checks.asked == ["hidden", "notes"]
    answered = [copy_rule_audit.scoped_ledger_row(row, readable, ORG) for row in [*copies, *runs]]
    assert [row["args"] for row in answered] == [
        {"from_namespace": "notes", "memory_key": "k"},
        {"from_namespace": "", "memory_key": "k"},
    ] * 3 + [
        {"out_from_namespace": "notes", "rule_id": "r"},
        {"out_from_namespace": "", "rule_id": "r"},
    ]
    assert [copy_rule_audit.scoped_ledger_row(row, readable, ORG) for row in others] == others


@pytest.mark.parametrize("op", ["memory.copy_to", "memory.cross_promote", "memory.copy_rule.set"])
def test_a_copys_ledger_row_keeps_its_digest_only_beside_the_source_it_covers(op: str) -> None:
    """A ledger row holds a digest of the call's arguments (`_sha256`), which covers the
    source a copy names in `from_namespace` and no part of an answer. Fails when a row
    answered with that source blank keeps the digest, or when a row whose source the
    caller reads, a run's row, whose call names a rule, or another op's row loses it."""
    digest = "0f" * 8
    readable = frozenset({"notes"})

    def answered(operation: str, **args: str) -> dict[str, str]:
        row = {"operation": operation, "args": {**args, "_sha256": digest}}
        return copy_rule_audit.scoped_ledger_row(row, readable, ORG)["args"]

    assert answered(op, from_namespace="hidden", memory_key="k") == {
        "from_namespace": "",
        "memory_key": "k",
        "_sha256": "",
    }
    assert answered(op, from_namespace="hidden", out_from_namespace="hidden")["_sha256"] == ""
    assert answered(op, from_namespace="notes", memory_key="k")["_sha256"] == digest
    assert answered(RUN_EVENT, out_from_namespace="hidden", rule_id="r") == {
        "out_from_namespace": "",
        "rule_id": "r",
        "_sha256": digest,
    }
    assert answered("memory.set", from_namespace="hidden")["_sha256"] == digest
    # A row with no digest, as a call with nothing left to digest stores it, gains none.
    bare = {"operation": op, "args": {"from_namespace": "hidden"}}
    assert copy_rule_audit.scoped_ledger_row(bare, readable, ORG)["args"] == {"from_namespace": ""}


@pytest.mark.parametrize(
    ("stored", "answered", "kept"),
    [
        # Answered as stored: the subject itself, a JSON object or not.
        ({"user_id": "bo"}, {"user_id": "bo"}, '{"user_id": "bo"}'),
        ("a run of rule r1", "a run of rule r1", "a run of rule r1"),
        # A blank name and a withheld count keep their field names, not their values.
        (
            {"from_namespace": "vault", "rule_id": "r1", "source_counts": {"active": 3}},
            {"from_namespace": "", "rule_id": "r1", "source_counts": "withheld"},
            ['"from_namespace"', '"rule_id"', '"r1"', '"source_counts"'],
        ),
        # A list keeps the items the stored list holds; a field the answer adds is left out.
        (
            {"dropped": ["hr", "legal"], "target": {"namespace": "eng", "rows": 2}},
            {"dropped": ["hr"], "dropped_hidden": 1, "target": {"namespace": "eng", "rows": 2}},
            ['"dropped"', '"hr"', '"target"', '"namespace"', '"eng"', '"rows"', "2"],
        ),
        # No JSON object, answered otherwise: nothing is kept.
        ("a run of rule r1", {"source_counts": "withheld"}, ""),
        (["vault"], [], ""),
    ],
)
def test_an_answered_subject_keeps_as_stored_the_field_names_and_the_unchanged_values(
    stored: Any, answered: Any, kept: str | list[str]
) -> None:
    """Fails when the text a user's export matches a user id against holds a value the
    answer changed, a word the answer added or, once anything changed, text that spans two
    values."""

    def text(subject: Any) -> str:
        return subject if isinstance(subject, str) else json.dumps(subject, sort_keys=True)

    expected = kept if isinstance(kept, str) else "\n".join(kept)
    assert kept_as_stored(text(stored), text(answered)) == expected


_FAILED = "memory.delete: Code: 60. DB::Exception: Table vault.t does not exist"
# A stored subject for each shape of event whose answer `caller_audit_subject` can change,
# and the lines `kept_as_stored` keeps of it beside the answer of a caller who reads
# `desk` alone, is listed `desk` alone by `code.repos` and administers no namespace.
# `vault` stands in each subject only where that answer leaves it out.
_ANSWERED: list[tuple[tuple[str, ...], dict[str, Any], list[str]]] = [
    (
        (RUN_EVENT,),
        {"rule_id": "r1", "from_namespace": "vault", "matched": 41, "applied": 1},
        ['"applied"', "1", '"from_namespace"', '"rule_id"', '"r1"'],
    ),
    (
        ("memory.copy_rule.set", "memory.copy_to", "memory.cross_promote"),
        {"from_namespace": "vault", "from_memory_id": "m-vault", "to_memory_id": "m-2"},
        ['"from_memory_id"', '"from_namespace"', '"to_memory_id"', '"m-2"'],
    ),
    (
        (LABEL_SETTINGS_EVENT,),
        {
            "from": {"default_label": ["desk", "vault"]},
            "to": {"default_label": ["desk"]},
            "counts": {"admins_losing": ["vault-admin@example.com"], "admins_losing_total": 1},
            "preview_sha256": "ab" * 32,
        },
        [
            '"counts"',
            '"admins_losing"',
            '"admins_losing_total"',
            "1",
            '"from"',
            '"default_label"',
            '"desk"',
            '"preview_sha256"',
            '"to"',
            '"default_label"',
            '"desk"',
        ],
    ),
    (
        ("knowledge.move",),
        {"to_namespace": "vault", "source_uris": ["file:///a.md"]},
        ['"source_uris"', '"file:///a.md"', '"to_namespace"'],
    ),
    (
        ("governance.declassified",),
        {"target": "desk", "dropped": ["desk", "vault"], "preview_sha256": "ab" * 32},
        ['"dropped"', '"desk"', '"preview_sha256"', '"target"', '"desk"'],
    ),
    (
        ("namespace.restore",),
        {"snapshot_id": "s1", "source_namespace": "vault", "source_org": "elsewhere"},
        ['"snapshot_id"', '"s1"', '"source_namespace"', '"source_org"'],
    ),
    (
        ("procedure.fork",),
        {"from_namespace": "vault", "memory_key": "procedure:deploy"},
        ['"from_namespace"', '"memory_key"', '"procedure:deploy"'],
    ),
    (
        (
            "auth.sso_signin",
            "auth.password_signin",
            "auth.sso_linked",
            "auth.password_link_made",
            "auth.password_set",
            "auth.platform_admin_minted",
        ),
        {"email": "a@example.com", "namespaces": ["desk", "vault"]},
        ['"email"', '"a@example.com"', '"namespaces"', '"desk"'],
    ),
    (
        ("token.minted",),
        {
            "subject": "sa:ci",
            "namespaces": ["desk", "vault"],
            "ns_roles": {"desk": "viewer", "vault": "admin"},
        },
        ['"namespaces"', '"desk"', '"ns_roles"', '"desk"', '"viewer"', '"subject"', '"sa:ci"'],
    ),
    (
        (
            "auth.delegation_granted",
            "auth.delegation_revoked",
            "auth.delegation_admin_consent_set",
        ),
        {"bot": "helper", "ns_roles": [["desk", "viewer"], ["vault", "viewer"]]},
        ['"bot"', '"helper"', '"ns_roles"', '["desk", "viewer"]'],
    ),
    (
        ("code.repo_group.set", "code.repo_group.delete"),
        {"repo_group": "checkout", "members": ["desk", "vault"]},
        ['"members"', '"desk"', '"repo_group"', '"checkout"'],
    ),
    (
        ("code.repo.set_access",),
        {"repo": "acme/shop", "applied_to": ["desk", "vault"]},
        ['"applied_to"', '"desk"', '"repo"', '"acme/shop"'],
    ),
    (
        ("erasure.failed",),
        {"erasure_id": "e1", "error": _FAILED},
        ['"erasure_id"', '"e1"', '"error"'],
    ),
    (
        ("erasure.abandoned",),
        {"erasure_id": "e1", "last_error": _FAILED},
        ['"erasure_id"', '"e1"', '"last_error"'],
    ),
]
_ANSWERED_EVENTS = [
    (event, subject, kept) for events, subject, kept in _ANSWERED for event in events
]


@pytest.mark.parametrize(
    ("event", "subject", "kept"), _ANSWERED_EVENTS, ids=[event for event, _, _ in _ANSWERED_EVENTS]
)
def test_the_subject_an_event_is_answered_keeps_as_stored_what_the_answer_did_not_change(
    event: str, subject: dict[str, Any], kept: list[str]
) -> None:
    """A user's export looks for a user id in what `kept_as_stored` keeps of the subject
    `caller_audit_subject` answers. Fails when the answer of `event` takes a shape of which
    that text holds a name the answer left out or a word the answer put in (`withheld`,
    the count of the names left out, a hash's length), or lacks a field's name or a value
    the answer did not change."""
    stored = json.dumps(subject)
    desk = frozenset({"desk"})
    answered = caller_audit_subject(
        event, stored, org=ORG, readable_names=desk, listed_namespaces=desk
    )
    assert answered != stored
    assert kept_as_stored(stored, answered).split("\n") == kept


def test_every_event_whose_answer_can_change_its_subject_has_a_case_of_what_it_keeps() -> None:
    """Fails when `caller_audit_subject` answers the subject of another event by a rule of
    its own and no case above reads what that answer keeps as stored."""
    changed = {
        *NAMING_OPS,
        *SOURCE_NAMING_EVENTS,
        LABEL_SETTINGS_EVENT,
        *NAMING_EVENTS,
        *failure_reason._REASON_FIELDS,
    }
    assert {event for event, _, _ in _ANSWERED_EVENTS} == changed


async def test_a_procedure_forks_ledger_row_names_the_original_only_to_a_reader_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A procedure fork's ledger row is filed under the fork's namespace and keeps the
    original's in `from_namespace`, with its org in `from_org` when the call names one.
    Fails when the row tells a caller who does not read the original its namespace, when
    a namespace of another org is answered or checked in the caller's own, or when a row
    answered with a name blank keeps the digest that covers it."""
    checks = _Checks(monkeypatch, {"notes"}, set())
    digest = "0f" * 8

    def fork(source: str, **more: str) -> dict[str, Any]:
        args = {"from_namespace": source, "memory_key": "procedure:deploy", "_sha256": digest}
        return {"operation": "procedure.fork", "args": {**args, **more}}

    # The caller reads `notes` of its own org, and a rival org has a `notes` too.
    away = fork("notes", from_org="rival")
    assert (
        await copy_rule_audit.readable_names("acme", [], op="erasure.export", ledger_rows=[away])
        == frozenset()
    )
    assert checks.asked == []
    rows = [fork("notes"), fork("hidden"), fork("notes", from_org="acme"), away]
    readable = await copy_rule_audit.readable_names(
        "acme", [], op="erasure.export", ledger_rows=rows
    )
    assert readable == frozenset({"notes"}) and checks.asked == ["hidden", "notes"]
    answered = [copy_rule_audit.scoped_ledger_row(row, readable, "acme") for row in rows]
    blank = {"from_namespace": "", "memory_key": "procedure:deploy", "_sha256": ""}
    assert [row["args"] for row in answered] == [
        rows[0]["args"],
        blank,
        rows[2]["args"],
        {**blank, "from_org": ""},
    ]


# The arguments of each call that names the org of its source, beside the two orgs.
_SENT_WITH_AN_ORG = {
    "memory.copy_to": {"from_namespace": "notes", "memory_key": "k", "to_namespace": "team"},
    "memory.cross_promote": {
        "from_namespace": "notes",
        "from_memory_id": "m-1",
        "to_namespace": "team",
    },
    "procedure.fork": {
        "namespace": "team",
        "from_namespace": "notes",
        "memory_key": "procedure:deploy",
    },
}


@pytest.mark.parametrize("op", sorted(_SENT_WITH_AN_ORG))
@pytest.mark.parametrize("org", ["acme", "a" * 201, "a" * 2048])
async def test_a_ledger_row_that_names_its_own_org_is_read_as_that_org_s(
    monkeypatch: pytest.MonkeyPatch, op: str, org: str
) -> None:
    """A copy's call names its own org in `from_org`, and the ledger keeps an identifier
    up to a bound of characters, which an org's name can pass. Fails when the row such a
    call stores reads as one that names a source of another org, so that a reader of the
    source gets it blank, or when a reader who does not read the source gets its name."""
    from server.observability.event_args import project_args
    from server.operations.registry import OPERATIONS_BY_NAME

    checks = _Checks(monkeypatch, {"notes"}, set(), of_org=org)
    sent = {"org": org, "from_org": org, **_SENT_WITH_AN_ORG[op]}
    row = {"operation": op, "args": project_args(sent, OPERATIONS_BY_NAME[op].input_model)}
    assert (row["args"]["from_namespace"], bool(row["args"]["_sha256"])) == ("notes", True)
    readable = await copy_rule_audit.readable_names(org, [], op="erasure.export", ledger_rows=[row])
    assert readable == frozenset({"notes"}) and checks.asked == ["notes"]
    assert copy_rule_audit.scoped_ledger_row(row, readable, org) == row
    # The org is the reader's own, so a reader who does not read the source keeps it.
    hidden = copy_rule_audit.scoped_ledger_row(row, frozenset(), org)["args"]
    assert hidden == {**row["args"], "from_namespace": "", "_sha256": ""}
    # A row of the same call that names another org is no row of this one.
    away = {**row, "args": {**row["args"], "from_org": "rival"}}
    assert copy_rule_audit.scoped_ledger_row(away, readable, org)["args"] == {
        **row["args"],
        "from_namespace": "",
        "from_org": "",
        "_sha256": "",
    }
