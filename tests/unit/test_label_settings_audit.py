"""A label settings change's audit row as a reader of its namespace gets it: the label
namespaces the reader reads named, in stored order, and the others counted in
`default_label_hidden`, as the settings read answers them; every other field as stored.

These tests fail when the row names a label namespace its reader does not read, when a
reader of every name gets the row other than as stored, or when an audit reader
(`audit.list`, `erasure.export`, the compliance pack's audit section, a snapshot's audit
tail) answers the row without asking which of its names the caller reads.

The row's counts name the admins who lose the namespace. An admin of the row's namespace
is named them, any other reader is told how many they are, and a snapshot's audit tail
names them to nobody. These tests fail when a reader who does not administer the
namespace is named one, when a reader whose admin check failed or could not be verified
is named one, or when a reader makes the admin check for a row that names none.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import authz
from server.auth.fail_closed import answered_unverified
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import request_work
from server.core.errors import BackendUnavailableError
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.api.models_labels import LabelPreview, LabelSettingsOut
from server.identity.app import label_settings, restricted_access
from server.identity.domain.label_settings_audit import names_an_admin
from server.insights.store.audit import AuditRow
from server.memory.app import copy_rule_audit
from server.operations.base import Role

ORG, NS = "acme", "team"
EVENT = label_settings.CHANGED_EVENT
COUNTS = {"grant_holders": 3, "persons_losing": 1, "caller_keeps": True}
SUBJECT: dict[str, Any] = {
    "from": {"default_label": ["legal", "finance"], "working_for": []},
    "to": {"default_label": ["finance", "board", "legal"], "working_for": ["x"]},
    "counts": COUNTS,
    "preview_sha256": "ab" * 32,
}
# Stored as the audit log stores it: key order and spacing are the writer's.
STORED = json.dumps(SUBJECT)
NAMES = {"legal", "finance", "board"}
# The value that confirmed the change, as a row with a name left out carries it.
WITHHELD_VALUE = {"chars": 64}
# The row for a caller who reads `legal` alone.
SCOPED = {
    **SUBJECT,
    "from": {"default_label": ["legal"], "default_label_hidden": 1, "working_for": []},
    "to": {"default_label": ["legal"], "default_label_hidden": 2, "working_for": ["x"]},
    "preview_sha256": WITHHELD_VALUE,
}


# A change whose dry run named two admins who lose the namespace, of three who do.
ADMINS = ["bo@example.com", "zed@example.com"]
NAMING_COUNTS = {**COUNTS, "admins_losing": ADMINS, "admins_losing_total": 3}
NAMING = json.dumps({**SUBJECT, "counts": NAMING_COUNTS})
# Its counts for a reader who does not administer the namespace.
COUNTED = {**NAMING_COUNTS, "admins_losing": []}


def _read(readable: set[str], stored: str = STORED) -> Any:
    answered = caller_audit_subject(EVENT, stored, org=ORG, readable_names=frozenset(readable))
    return json.loads(answered)


def test_a_reader_of_every_label_namespace_gets_the_row_as_stored() -> None:
    # Byte for byte: no key is added, sorted or spaced again.
    assert caller_audit_subject(EVENT, STORED, org=ORG, readable_names=frozenset(NAMES)) == STORED
    more = frozenset({*NAMES, "other"})
    assert caller_audit_subject(EVENT, STORED, org=ORG, readable_names=more) == STORED


def test_a_label_namespace_the_reader_does_not_read_is_counted_never_named() -> None:
    assert _read({"legal"}) == SCOPED
    # Each list keeps its stored order.
    assert _read({"legal", "board"})["to"] == {
        "default_label": ["board", "legal"],
        "default_label_hidden": 1,
        "working_for": ["x"],
    }
    # A list whose names the reader all reads says so beside the one that leaves a name out.
    got = _read({"legal", "finance"})
    assert got["from"] == {
        "default_label": ["legal", "finance"],
        "default_label_hidden": 0,
        "working_for": [],
    }
    assert (got["to"]["default_label"], got["to"]["default_label_hidden"]) == (
        ["finance", "legal"],
        1,
    )
    # The count is the field the settings read counts them in.
    assert "default_label_hidden" in LabelSettingsOut.model_fields


def test_a_reader_of_no_label_namespace_and_the_default_get_the_counts_alone() -> None:
    answers = (
        caller_audit_subject(EVENT, STORED, org=ORG),
        caller_audit_subject(EVENT, STORED, org=ORG, readable_names=frozenset({"other"})),
        # The names `code.repos` lists to a caller are not names it reads.
        caller_audit_subject(EVENT, STORED, org=ORG, listed_namespaces=frozenset(NAMES)),
    )
    for answered in answers:
        assert json.loads(answered) == {
            **SUBJECT,
            "from": {"default_label": [], "default_label_hidden": 2, "working_for": []},
            "to": {"default_label": [], "default_label_hidden": 3, "working_for": ["x"]},
            "preview_sha256": WITHHELD_VALUE,
        }
        assert not any(name in answered for name in NAMES)


def test_the_confirming_value_is_whole_only_beside_every_name() -> None:
    """The value covers each name of the label, so a row with a name left out carries
    its length alone, the form an op's audit subject keeps such a field in."""
    from server.observability import audit

    assert audit.names_a_hash("preview_sha256")
    assert audit.hashes_as_lengths({"preview_sha256": "ab" * 32}) == {
        "preview_sha256": WITHHELD_VALUE
    }
    assert _read(NAMES)["preview_sha256"] == "ab" * 32
    assert _read({"legal", "finance"})["preview_sha256"] == WITHHELD_VALUE
    # No value to withhold stays as stored, and a value that is not text keeps no length.
    change = {"from": {"default_label": []}, "to": {"default_label": ["board"]}}
    for stored, answered in (("", ""), (None, None), (["ab"], {"chars": 0})):
        got = _read(set(), json.dumps({**change, "preview_sha256": stored}))
        assert got["preview_sha256"] == answered
    assert "preview_sha256" not in _read(set(), json.dumps(change))


@pytest.mark.parametrize(
    "change",
    [
        {"from": {"working_for": []}, "to": {"working_for": ["x"]}},
        {"from": {"declassify_role": "admin"}, "to": {"declassify_role": "group:legal"}},
        {"from": {"default_label": []}, "to": {"default_label": []}},
        {"counts": {}, "preview_sha256": ""},
    ],
)
def test_a_change_that_names_no_label_namespace_is_answered_as_stored(
    change: dict[str, Any],
) -> None:
    stored = json.dumps({"counts": COUNTS, **change})
    assert caller_audit_subject(EVENT, stored, org=ORG) == stored


@pytest.mark.parametrize("stored", ["not json", "[1, 2]", '"legal"', "", "null"])
def test_a_subject_that_is_not_an_object_is_withheld_whole(stored: str) -> None:
    for readable in (frozenset(), frozenset(NAMES)):
        assert caller_audit_subject(EVENT, stored, org=ORG, readable_names=readable) == "{}"


@pytest.mark.parametrize("side", ['["legal"]', '"legal"', "null", "7"])
def test_a_subject_whose_side_is_not_an_object_is_withheld_whole(side: str) -> None:
    for stored in (
        f'{{"from": {side}, "to": {{"default_label": ["legal"]}}}}',
        f'{{"from": {{"default_label": ["legal"]}}, "to": {side}}}',
    ):
        assert caller_audit_subject(EVENT, stored, org=ORG, readable_names=frozenset(NAMES)) == "{}"


def test_a_label_of_another_shape_names_only_what_the_reader_reads() -> None:
    """A label that is not a list is read as its one entry, and an entry that is not a
    name is left out and counted."""
    odd = json.dumps(
        {
            "from": {"default_label": "legal"},
            "to": {"default_label": ["legal", 7, ["board"], None, {"finance": 1}]},
        }
    )
    assert _read({"legal"}, odd) == {
        "from": {"default_label": ["legal"], "default_label_hidden": 0},
        "to": {"default_label": ["legal"], "default_label_hidden": 4},
    }
    assert _read(set(), odd)["from"] == {"default_label": [], "default_label_hidden": 1}
    nested = json.dumps({"from": {"default_label": {"legal": 1}}, "to": {}})
    assert _read({"legal"}, nested)["from"] == {"default_label": [], "default_label_hidden": 1}


def test_another_event_naming_the_same_fields_is_answered_as_stored() -> None:
    assert caller_audit_subject("memory.set", STORED, org=ORG) == STORED
    assert caller_audit_subject("memory.set", "not json", org=ORG) == "not json"


async def test_the_row_the_writer_stores_is_the_row_a_reader_is_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the change's writer stores the default label in a field or a shape the
    readers do not scope."""
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **row: Any) -> str:
        assert (row["org"], row["namespace"], row["actor"]) == (ORG, NS, "user:root")
        emitted.append((event_type, row["subject"]))
        return ""

    async def journalled(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(label_settings.audit, "emit", emit)
    monkeypatch.setattr(label_settings.governance_journal, "governed_write", journalled)
    change = label_settings.Plan(
        NamespaceLabelFacts(default_label=("legal",)),
        NamespaceLabelFacts(default_label=("legal", "board"), label_person_writes=True),
        frozenset({"default_label", "label_person_writes"}),
        {"grant_holders": 1},
        "h",
    )
    await label_settings.apply(ORG, NS, change, "p", actor="user:root")
    [(event, subject)] = emitted
    assert event == EVENT
    stored = json.dumps(subject)
    assert caller_audit_subject(event, stored, org=ORG, readable_names=frozenset(NAMES)) == stored
    assert _read({"legal"}, stored) == {
        "from": {
            "default_label": ["legal"],
            "default_label_hidden": 0,
            "label_person_writes": False,
        },
        "to": {"default_label": ["legal"], "default_label_hidden": 1, "label_person_writes": True},
        "counts": {"grant_holders": 1},
        "preview_sha256": {"chars": 1},
    }


def test_the_admins_who_lose_the_namespace_are_named_only_to_its_admin() -> None:
    """Fails when a reader who does not administer the row's namespace is named an admin
    the change's dry run named, when that reader is not told how many they are, or when
    an admin of the namespace gets the row other than as stored."""
    every = frozenset(NAMES)
    # Byte for byte, to an admin who reads every name of the label.
    as_admin = caller_audit_subject(EVENT, NAMING, org=ORG, readable_names=every, names_admins=True)
    assert as_admin == NAMING
    # The default withholds, and the value that confirmed the change covers no count.
    answered = caller_audit_subject(EVENT, NAMING, org=ORG, readable_names=every)
    assert json.loads(answered) == {**SUBJECT, "counts": COUNTED}
    assert not any(admin in answered for admin in ADMINS)
    # Each cut is its own: an admin who reads one name, and a member who reads one.
    legal = frozenset({"legal"})
    named = caller_audit_subject(EVENT, NAMING, org=ORG, readable_names=legal, names_admins=True)
    assert json.loads(named) == {**SCOPED, "counts": NAMING_COUNTS}
    assert _read({"legal"}, NAMING) == {**SCOPED, "counts": COUNTED}
    # The fields are the dry run's, which names at most as many.
    assert {"admins_losing", "admins_losing_total"} <= set(LabelPreview.model_fields)


@pytest.mark.parametrize(
    ("counts", "names"),
    [
        ({"admins_losing": [], "admins_losing_total": 0}, False),
        ({"grant_holders": 3}, False),
        ({"admins_losing": ADMINS, "admins_losing_total": 2}, True),
        # A value of another shape is withheld as a name is.
        ({"admins_losing": "bo@example.com"}, True),
    ],
)
def test_a_change_that_names_no_admin_is_answered_as_stored(
    counts: dict[str, Any], names: bool
) -> None:
    stored = json.dumps(
        {"from": {"working_for": []}, "to": {"working_for": ["x"]}} | {"counts": counts}
    )
    assert names_an_admin(EVENT, stored) is names
    assert not names_an_admin("memory.set", stored)
    answered = caller_audit_subject(EVENT, stored, org=ORG)
    assert (answered == stored) is not names
    assert json.loads(answered)["counts"] == ({**counts, "admins_losing": []} if names else counts)
    assert caller_audit_subject(EVENT, stored, org=ORG, names_admins=True) == stored


def test_a_subject_with_no_counts_names_no_admin() -> None:
    for stored in ("not json", "[1]", '{"counts": ["bo@example.com"]}', '{"counts": null}', "{}"):
        assert not names_an_admin(EVENT, stored)


@pytest.fixture
def noted() -> list[tuple[str, str, str]]:
    """The restricted-access note of each check that passed: its op, the namespace and
    the tag that says what named it."""
    return []


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch, noted: list[tuple[str, str, str]]) -> list[str]:
    """A caller who reads `legal` alone: the namespaces whose viewer check ran."""
    checked: list[str] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        assert (org, role) == (ORG, Role.VIEWER)
        checked.append(namespace)
        return namespace == "legal"

    async def note(auth: Any, *, op: str, namespace: str, transport: str, **_: Any) -> bool:
        noted.append((op, namespace, transport))
        return False

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    return checked


async def test_a_row_that_names_no_label_namespace_costs_no_check(asked: list[str]) -> None:
    others = [
        ("memory.set", STORED),
        (EVENT, "not json"),
        (EVENT, json.dumps({"from": "legal", "to": {"default_label": ["legal"]}})),
        (EVENT, json.dumps({"from": {"working_for": []}, "to": {"working_for": ["x"]}})),
        (EVENT, json.dumps({"from": {"default_label": []}, "to": {"default_label": [7]}})),
    ]
    assert await copy_rule_audit.readable_names(ORG, others, op="audit.list") == frozenset()
    assert asked == []
    # A change and a copy that name the same namespace make one check of it.
    copied = ("memory.copy_to", json.dumps({"from_namespace": "legal"}))
    readable = await copy_rule_audit.readable_names(
        ORG, [*others, (EVENT, STORED), copied, (EVENT, STORED)], op="erasure.export"
    )
    assert readable == frozenset({"legal"}) and sorted(asked) == ["board", "finance", "legal"]


async def test_audit_list_names_only_the_label_namespaces_the_caller_reads(
    asked: list[str],
) -> None:
    from server.insights.app import audit as handler

    now = datetime(2030, 1, 1, tzinfo=UTC)
    page = [
        AuditRow(
            ts=now,
            event_type=EVENT,
            org=ORG,
            namespace=NS,
            actor="user:root",
            subject=STORED,
            request_id=f"r{n}",
        )
        for n in range(2)
    ]
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject) for r in rows] == [SCOPED, SCOPED]
    # One check for each distinct name of the page.
    assert sorted(asked) == ["board", "finance", "legal"]


async def test_erasure_export_names_only_the_label_namespaces_the_caller_reads(
    asked: list[str],
) -> None:
    from server.erasure.app import handlers

    rows: list[dict[str, object]] = [{"event_type": EVENT, "namespace": NS, "subject": STORED}]
    ledger, audited = await handlers._as_the_caller_reads(ORG, [], rows)
    assert ledger == [] and [json.loads(str(r["subject"])) for r in audited] == [SCOPED]
    assert sorted(asked) == ["board", "finance", "legal"]


async def test_the_snapshot_tail_names_only_the_label_namespaces_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], noted: list[tuple[str, str, str]]
) -> None:
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    now = datetime(2030, 1, 1, tzinfo=UTC)

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            row = {"ts": now, "org": ORG, "namespace": NS, "request_id": "r1"}
            return [{**row, "event_type": EVENT, "actor": "user:root", "subject": STORED}]

        async def query_one(self, sql: str, params: Any = None) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    out = await ns_handlers.handle_namespace_snapshot(
        NamespaceSnapshotInput(org=ORG, namespace=NS, include_audit_tail_n=5)
    )
    assert [json.loads(a.subject_json) for a in out.audit_tail] == [SCOPED]
    assert sorted(asked) == ["board", "finance", "legal"]
    # A restricted namespace the caller reads is recorded as one the op named, the tag
    # `audit.list` and `erasure.export` record it with: an audit row named it here.
    assert noted == [("namespace.snapshot", "legal", "op")]


@pytest.fixture
def roles(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Role]]:
    """A caller who reads every namespace asked about and administers `team` alone: each
    check made, as its namespace and role."""
    checked: list[tuple[str, Role]] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        assert org == ORG and role in (Role.VIEWER, Role.ADMIN)
        checked.append((namespace, role))
        return role == Role.VIEWER or namespace == NS

    async def note(auth: Any, **_: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    return checked


def _admin_checks(roles: list[tuple[str, Role]]) -> list[str]:
    return sorted(namespace for namespace, role in roles if role == Role.ADMIN)


async def test_audit_list_names_the_admins_only_in_a_namespace_the_caller_administers(
    roles: list[tuple[str, Role]],
) -> None:
    """Fails when `audit.list` names the admins of a label settings change to a caller
    who does not administer the row's namespace, checks a namespace twice, or checks one
    whose rows name no admin. A row answered without the names answers no `row_hash`,
    which covers the stored subject."""
    from server.insights.app import audit as handler

    now = datetime(2030, 1, 1, tzinfo=UTC)

    def row(namespace: str, subject: str, n: int) -> AuditRow:
        return AuditRow(
            ts=now,
            event_type=EVENT,
            org=ORG,
            namespace=namespace,
            actor="user:root",
            subject=subject,
            request_id=f"r{n}",
            row_hash="ab" * 32,
        )

    page = [
        row(NS, NAMING, 0),
        row("other", NAMING, 1),
        row("other", NAMING, 2),
        row("third", STORED, 3),
    ]
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject)["counts"] for r in rows] == [
        NAMING_COUNTS,
        COUNTED,
        COUNTED,
        COUNTS,
    ]
    assert [r.row_hash for r in rows] == ["ab" * 32, "", "", "ab" * 32]
    assert rows[0].subject == NAMING and rows[3].subject == STORED
    assert _admin_checks(roles) == ["other", NS]


async def test_erasure_export_names_the_admins_only_in_a_namespace_the_caller_administers(
    roles: list[tuple[str, Role]],
) -> None:
    from server.erasure.app import handlers

    rows: list[dict[str, object]] = [
        {"event_type": EVENT, "namespace": NS, "subject": NAMING},
        {"event_type": EVENT, "namespace": "other", "subject": NAMING},
        {"event_type": EVENT, "namespace": "third", "subject": STORED},
        {"event_type": "memory.set", "namespace": "fourth", "subject": NAMING},
    ]
    _, audited = await handlers._as_the_caller_reads(ORG, [], rows)
    assert [str(r["subject"]) for r in audited[::2]] == [NAMING, STORED]
    assert json.loads(str(audited[1]["subject"])) == {**SUBJECT, "counts": COUNTED}
    # Another event's subject is no label settings change, whatever it holds.
    assert audited[3]["subject"] == NAMING
    assert _admin_checks(roles) == ["other", NS]


async def test_the_snapshot_tail_names_no_admin_to_any_caller(
    monkeypatch: pytest.MonkeyPatch, roles: list[tuple[str, Role]]
) -> None:
    """Fails when a snapshot's audit tail names an admin a label settings change names:
    the tail leaves the server in a file, so it counts them for every caller, the
    namespace's admin included, and makes no admin check."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    now = datetime(2030, 1, 1, tzinfo=UTC)

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            row = {"ts": now, "org": ORG, "namespace": NS, "request_id": "r1"}
            return [{**row, "event_type": EVENT, "actor": "user:root", "subject": NAMING}]

        async def query_one(self, sql: str, params: Any = None) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    out = await ns_handlers.handle_namespace_snapshot(
        NamespaceSnapshotInput(org=ORG, namespace=NS, include_audit_tail_n=5)
    )
    assert [json.loads(a.subject_json) for a in out.audit_tail] == [{**SUBJECT, "counts": COUNTED}]
    assert _admin_checks(roles) == []


async def _pack_lines(monkeypatch: pytest.MonkeyPatch, stored: list[AuditRow]) -> list[Any]:
    """The lines the compliance pack's audit section writes for a window that holds
    `stored`: `audit.list`'s org-wide pages, each row cut to the section's allowlist."""
    from server.insights.app import audit as audit_app
    from server.insights.app import compliance_sections as sections

    async def org_wide_scope(org: str) -> tuple[str, dict[str, Any]]:
        assert org == ORG
        return "", {}

    async def list_page(org: str, **_: Any) -> list[AuditRow]:
        return stored

    monkeypatch.setattr(sections, "org_wide_scope", org_wide_scope)
    monkeypatch.setattr(audit_app.audit_repo, "list_page", list_page)
    window = sections.Window(datetime(2030, 1, 1, tzinfo=UTC), datetime(2030, 1, 2, tzinfo=UTC))
    return [line async for page in sections.READERS["audit"].pages(ORG, window) for line in page]


def _stored_row(namespace: str, subject: str, n: int) -> AuditRow:
    return AuditRow(
        ts=datetime(2030, 1, 1, 12, tzinfo=UTC),
        event_type=EVENT,
        org=ORG,
        namespace=namespace,
        actor="user:root",
        subject=subject,
        request_id=f"r{n}",
        row_hash="ab" * 32,
    )


async def test_the_compliance_pack_names_only_the_label_namespaces_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    """Fails when the compliance pack's audit section writes a label settings change
    with a label namespace its caller does not read, or without asking which of the
    row's names the caller reads."""
    lines = await _pack_lines(monkeypatch, [_stored_row(NS, STORED, 0)])
    assert [json.loads(line["subject"]) for line in lines] == [SCOPED]
    assert sorted(asked) == ["board", "finance", "legal"]


async def test_the_compliance_pack_names_the_admins_only_in_a_namespace_the_caller_administers(
    monkeypatch: pytest.MonkeyPatch, roles: list[tuple[str, Role]]
) -> None:
    """Fails when the compliance pack's audit section names the admins of a label
    settings change to a caller who does not administer the row's namespace, writes
    the row of a namespace the caller administers other than as stored, or writes a
    `row_hash`, which covers the stored subject."""
    stored = [_stored_row(NS, NAMING, 0), _stored_row("other", NAMING, 1)]
    lines = await _pack_lines(monkeypatch, stored)
    assert [json.loads(line["subject"])["counts"] for line in lines] == [NAMING_COUNTS, COUNTED]
    assert lines[0]["subject"] == NAMING
    assert not any(admin in lines[1]["subject"] for admin in ADMINS)
    assert all("row_hash" not in line for line in lines)
    assert _admin_checks(roles) == ["other", NS]


async def test_an_admin_check_that_fails_withholds_the_admins_and_marks_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a failed check of the caller's admin role fails the answer, or names
    the admins: the namespace is left out, the request is marked as answered without the
    check, and the log names the error's class alone."""

    async def row_in_scope(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        assert (org, role) == (ORG, Role.ADMIN)
        if namespace == "down":
            raise BackendUnavailableError("grant read failed for down")
        return namespace == NS

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    request_work.begin()
    with caplog.at_level("WARNING"):
        held = await restricted_access.administered_namespaces(ORG, ["down", NS, "other", NS, ""])
    assert held == frozenset({NS})
    assert answered_unverified()
    assert "BackendUnavailableError" in caplog.text and "grant read failed" not in caplog.text


@pytest.mark.parametrize("reader", ["audit.list", "erasure.export"])
async def test_an_admin_verdict_that_cannot_be_verified_withholds_the_admins(
    monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Fails when `audit.list` or `erasure.export` names the admins of a label settings
    change to a caller whose admin role on the row's namespace could not be verified
    (`authz.row_reach` answers None), when `audit.list` answers the `row_hash` of that
    row, or when the request is not marked as answered without the check."""
    unverified: list[str] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        assert org == ORG and role in (Role.VIEWER, Role.ADMIN)
        if role == Role.VIEWER:
            return True
        unverified.append(namespace)
        return None

    async def note(auth: Any, **_: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    request_work.begin()
    assert not answered_unverified()
    if reader == "audit.list":
        from server.insights.app import audit as handler

        stored = AuditRow(
            ts=datetime(2030, 1, 1, tzinfo=UTC),
            event_type=EVENT,
            org=ORG,
            namespace=NS,
            actor="user:root",
            subject=NAMING,
            request_id="r0",
            row_hash="ab" * 32,
        )
        [row] = await handler._caller_rows(ORG, [stored])
        assert row.row_hash == ""
        subject = row.subject
    else:
        from server.erasure.app import handlers

        rows: list[dict[str, object]] = [{"event_type": EVENT, "namespace": NS, "subject": NAMING}]
        _, [audited] = await handlers._as_the_caller_reads(ORG, [], rows)
        subject = str(audited["subject"])
    assert json.loads(subject) == {**SUBJECT, "counts": COUNTED}
    assert not any(admin in subject for admin in ADMINS)
    assert unverified == [NS] and answered_unverified()
