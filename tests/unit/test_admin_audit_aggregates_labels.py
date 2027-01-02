"""The admin aggregates over the audit log count only the rows their caller would be served,
on clickhouse-local against the real table.

`/v1/admin/audit.summary` counts an event type's rows, and `admin.users` and an evidence
pack's grants file (`admin_users.last_active_by_subject`) answer each account's last
activity, only from the audit rows whose labels the caller's label scope admits, as
`audit.list` serves them (`audit_label.served_labels`). A row that names a labelled row the
caller may not read, or the read of a per-item decision, is not counted, does not move a
first or last time and gives no evidence of a person; the reads of per-item decisions make
one label list. A label state that cannot be read, and rows that carry more label lists
than one read judges, withhold the aggregate: the summary answers 503 or 422,
`admin.users` answers no last activity or active count and says so in `degraded`, and the
pack marks each grant's last activity withheld."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import context, fail_closed
from server.auth.context import set_current_auth
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import audit_label, label_scope, request_work
from server.core.errors import (
    BackendUnavailableError,
    ScopeTooLargeError,
    register_exception_handler,
)
from server.core.label_scope import LabelScope
from server.insights.app import admin_routes
from server.insights.app.admin_models import AuditSummaryInput
from server.insights.store import admin as admin_repo
from server.observability import degradations
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, TARGET, SHADOW = "acme", "c", "c~derived"
READ_SET, OTHER_SET = 7, 8


def _label(set_id: int) -> dict[str, Any]:
    return {
        "namespace": SHADOW,
        "input_namespaces": ["r1#0"],
        "label_set_id": set_id,
        "reach_removed": [],
    }


READ = {"k": "plan", audit_label.FIELD: [_label(READ_SET)]}
HIDDEN = {"k": "secret", audit_label.FIELD: [_label(OTHER_SET)]}
# The reads of per-item decisions, each entry naming its own item: `served_labels` serves
# them to no reader, and a statement that reads the distinct labels makes them one list.
PER_ITEM = {
    "memory_key": "decision:plan~0123456789abcdef",
    audit_label.FIELD: [audit_label.item_entry(TARGET, "acl-mirror", "a" * 64)],
}
PER_ITEM_OTHER = {
    "memory_key": "decision:plan~fedcba9876543210",
    audit_label.FIELD: [audit_label.item_entry(TARGET, "acl-mirror", "b" * 64)],
}
# Scopes of the target: one that reads the set `READ` carries, one that reads both sets.
READS_ONE = LabelScope(targets=(TARGET,), shadows={SHADOW: (READ_SET,)})
READS_BOTH = LabelScope(targets=(TARGET,), shadows={SHADOW: (READ_SET, OTHER_SET)})


def _row(
    ts: str,
    event: str,
    actor: str = "a",
    subject: dict[str, Any] | None = None,
    org: str = ORG,
    namespace: str = TARGET,
) -> str:
    body = json.dumps(subject or {"k": "plain"})
    return (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id)"
        f" VALUES ({ts}, '{event}', '{org}', '{namespace}', '{actor}', '{body}', 'r')"
    )


def _ago(minutes: int) -> str:
    return f"now64(3) - INTERVAL {minutes} MINUTE"


def _scope(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None) -> None:
    """Install a loader that answers `scope` for every target, or (None) fails as a label
    state that cannot be read."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if scope is None:
            raise LabelStateUnavailable()
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


# ---- audit.summary ----------------------------------------------------------------


# The newest `memory.set` row is hidden from a reader of `READ_SET` alone, and so is the one
# `memory.get` row; the per-item reads are hidden from every reader. Four label lists, the
# per-item reads' one, two of them served to a reader of `READ_SET` alone.
_SUMMARY_ROWS = (
    _row(_ago(30), "memory.set"),
    _row(_ago(20), "memory.set", subject=READ),
    _row(_ago(1), "memory.set", subject=HIDDEN),
    _row(_ago(3), "memory.get", subject=HIDDEN),
    _row(_ago(2), "memory.sensitive_read", subject=PER_ITEM),
    _row(_ago(4), "memory.sensitive_read", subject=PER_ITEM_OTHER),
)


@pytest.fixture
def summary_ch(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("audit_log"), *_SUMMARY_ROWS)


@pytest.fixture
def summary(monkeypatch: pytest.MonkeyPatch, summary_ch: KeptCH) -> TestClient:
    """The admin router with auth off over the audit rows of `_SUMMARY_ROWS`."""
    from server import settings as settings_mod

    monkeypatch.setattr(settings_mod.settings, "auth_required", False)
    monkeypatch.setattr(admin_repo, "_default_client", lambda: summary_ch)
    app = FastAPI()
    app.include_router(admin_routes.admin_router)
    register_exception_handler(app)
    return TestClient(app)


def _summary(client: TestClient, **body: Any) -> dict[str, Any]:
    answer = client.post("/v1/admin/audit.summary", json={"since_seconds": 3600, **body})
    assert answer.status_code == 200, answer.text
    return dict(answer.json())


def test_the_summary_counts_only_the_rows_the_caller_is_served(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row whose label the caller's scope does not admit, or the read of a
    per-item decision, is counted or moves an event type's last time."""
    _scope(monkeypatch, READS_ONE)
    out = _summary(summary)
    assert [(r["event_type"], r["count"]) for r in out["rows"]] == [("memory.set", 2)]
    assert out["total"] == 2
    # The hidden row, a minute old, is the newest; the served one is twenty minutes old.
    newest = datetime.fromisoformat(out["rows"][0]["last_ts"])
    first = datetime.fromisoformat(out["rows"][0]["first_ts"])
    assert (newest - first).total_seconds() == pytest.approx(600, abs=5)
    # Named by its namespace too.
    assert _summary(summary, namespace=TARGET, org=ORG)["total"] == 2


def test_a_caller_served_the_labelled_rows_counts_them(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows a wider scope admits are counted; the read of a per-item decision, which no
    count can judge by its decision, is counted for no caller."""
    _scope(monkeypatch, READS_BOTH)
    out = _summary(summary)
    assert {r["event_type"]: r["count"] for r in out["rows"]} == {"memory.set": 3, "memory.get": 1}
    assert out["total"] == 4


def test_the_summary_answers_503_when_the_label_state_cannot_be_read(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope(monkeypatch, None)
    answer = summary.post("/v1/admin/audit.summary", json={"since_seconds": 3600})
    assert answer.status_code == 503, answer.text
    assert "rows" not in answer.json()


def test_rows_past_the_bound_of_their_label_lists_refuse_the_summary(
    summary: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the bound is passed is the number of pairs of an org and a label list the
    rows carry, served or not, whatever labels the caller is served: four here, two of them
    served. Past it nothing is counted, and the message names only what the call can still
    narrow."""
    _scope(monkeypatch, READS_ONE)
    monkeypatch.setattr(admin_repo, "SUMMARY_LABEL_LISTS_MAX", 3)
    answer = summary.post("/v1/admin/audit.summary", json={"since_seconds": 3600})
    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert (detail["code"], detail["field"], detail["ceiling"]) == (
        ScopeTooLargeError.code,
        "since_seconds",
        3,
    )
    assert detail["message"].endswith("Send a shorter since_seconds, or an org, or a namespace.")
    named = summary.post(
        "/v1/admin/audit.summary", json={"since_seconds": 3600, "org": ORG, "namespace": TARGET}
    )
    assert named.json()["detail"]["message"].endswith("Send a shorter since_seconds.")
    # Both reads of per-item decisions are one list: four in all.
    monkeypatch.setattr(admin_repo, "SUMMARY_LABEL_LISTS_MAX", 4)
    assert _summary(summary)["total"] == 2


# Rows of one document filed in TARGET, which carry no label, beside a plain row.
_DOCUMENT_ROWS = (
    _row(_ago(5), "memory.set"),
    _row(_ago(6), "knowledge.document.removed", subject={"address_hmac": "0" * 16}),
    _row(_ago(7), "knowledge.document.purged", subject={"address_hmac": "0" * 16}),
)


@pytest.mark.parametrize(
    ("unheld", "counted"),
    [
        ({}, {"memory.set": 1, "knowledge.document.removed": 1, "knowledge.document.purged": 1}),
        ({TARGET: ("e-1",)}, {"memory.set": 1}),
    ],
    ids=["whole", "cut"],
)
def test_the_summary_counts_the_rows_of_one_document_where_the_scope_leaves_no_row_out(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unheld: dict[str, tuple[str, ...]],
    counted: dict[str, int],
) -> None:
    """A row of one document names a copy the caller's labels may hide and carries no
    label, so `audit.list` serves it only to a caller whose scope of its namespace leaves no
    row out. Fails when the summary counts such a row for a caller whose scope leaves a row
    of the namespace out, or counts none for one whose scope leaves none out."""
    from server import settings as settings_mod

    rows = KeptCH(tmp_path, ddl("audit_log"), *_DOCUMENT_ROWS)
    monkeypatch.setattr(settings_mod.settings, "auth_required", False)
    monkeypatch.setattr(admin_repo, "_default_client", lambda: rows)
    _scope(monkeypatch, LabelScope(targets=(TARGET,), unheld=unheld))
    app = FastAPI()
    app.include_router(admin_routes.admin_router)
    register_exception_handler(app)
    out = _summary(TestClient(app))
    assert {r["event_type"]: r["count"] for r in out["rows"]} == counted
    assert out["total"] == sum(counted.values())


async def test_the_keys_served_note_the_scope_of_a_namespace_they_serve_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform grant admits the caller on each namespace, which a real scope notes each
    time a read takes it, unless it is taken unnoted (`label_scope.unnoted_scope`,
    `namespace_labels._note_taken`). `served_keys` judges the namespace of rows of one
    document by the scope alone, taken unnoted, and takes again the scopes of those it
    serves. Fails when the scope of a namespace whose rows are not counted leaves a
    `namespace.platform_access` row, or the scope of one whose rows are counted leaves none."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        access = frozenset((org, target) for target in targets or ())
        if label_scope.noting():
            for pair in sorted(access):
                request_work.note_platform_access(*pair)
        unheld = {t: ("e-1",) for t in targets or () if t == "cut"}
        return LabelScope(targets=targets, unheld=unheld, platform_access=access)

    monkeypatch.setattr(label_scope, "_loader", load)
    whole, cut = audit_label.DOCUMENT_KEY + "whole", audit_label.DOCUMENT_KEY + "cut"
    request_work.begin()
    try:
        shown = await audit_label.served_keys(ORG, ["", whole, cut])
        noted = request_work.take_platform_access()
    finally:
        request_work._current.set(None)
    assert (shown, noted) == ({"", whole}, [(ORG, "whole")])


async def test_the_reads_of_per_item_decisions_fold_into_one_list(summary_ch: KeptCH) -> None:
    """Fails when the reads of two items' decisions carry a list each: their labels differ
    by the item alone, which no reader is served."""
    lists = await admin_repo.audit_label_lists(3600, ch=summary_ch)
    assert len(lists) == 4
    assert [r["labels"] for r in lists].count("null") == 1


async def test_the_summary_judges_the_rows_as_the_calling_principal(
    summary_ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the route judges the rows with no principal bound: the label scope loader
    reads the caller from the request's context, and here admits the labelled rows to the
    calling admin alone."""
    ops = AuthInfo(
        subject="ops",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        caller = context.current_auth()
        if caller is None or caller.subject != "ops":
            raise LabelStateUnavailable()
        return READS_BOTH

    async def admitted(info: Any, orgs: Any) -> list[str]:
        return sorted(set(orgs))

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(admin_routes, "admitted_orgs", admitted)
    monkeypatch.setattr(admin_repo, "_default_client", lambda: summary_ch)
    set_current_auth(None)
    try:
        out = await admin_routes.admin_audit_summary(AuditSummaryInput(since_seconds=3600), ops)
    finally:
        set_current_auth(None)
    assert {r.event_type: r.count for r in out.rows} == {"memory.set": 3, "memory.get": 1}


async def test_a_platform_admin_summarises_another_org_under_that_orgs_label_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lists of an org the call names are judged in the caller's own org, or
    when another org's rows are counted: only the named org's label state is loaded, and
    its rows are counted by what the caller is served there."""
    other = "globex"
    rows = (
        _row(_ago(5), "memory.set", org=other),
        _row(_ago(6), "memory.set", subject=READ, org=other),
        _row(_ago(7), "memory.get", subject=HIDDEN, org=other),
    )
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("code_repos"), *_SUMMARY_ROWS, *rows)
    ops = AuthInfo(
        subject="ops",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    loaded: set[tuple[str, str]] = set()

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        caller = context.current_auth()
        loaded.add((org, caller.subject if caller else ""))
        if org != other or caller is None or caller.subject != "ops":
            raise LabelStateUnavailable()
        return READS_ONE

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(admin_routes, "admit_org", AsyncMock())
    monkeypatch.setattr(admin_repo, "_default_client", lambda: ch)
    try:
        out = await admin_routes.admin_audit_summary(
            AuditSummaryInput(since_seconds=3600, org=other), ops
        )
    finally:
        set_current_auth(None)
    assert [(r.event_type, r.count) for r in out.rows] == [("memory.set", 2)]
    assert loaded == {(other, "ops")}


# What an org-wide `audit.list` leaves out beside the labels: in `acme` the namespace
# `LABELLED` carries a default label the caller does not hold and `SHUT` is a collection it
# cannot read, while it reads `OPEN`; in `OTHER` it is hidden nothing. An erasure row under
# `-` counts only where it names nothing hidden, and one whose names are kept only as a hash
# only in an org where nothing is. Each case counts one event type.
OTHER, LABELLED, OPEN, SHUT = "globex", "d", "col-open", "col-shut"
_SPEAKER_PREVIEW = "erasure.speaker_preview"
_NAMESPACE_REQUEST = {"scope_type": "namespace", "scope_value": "0f" * 32}
_HIDING_ROWS = (
    _row(_ago(5), "memory.set"),
    _row(_ago(6), "memory.set", namespace=LABELLED),
    _row(_ago(5), "memory.get", namespace=OPEN),
    _row(_ago(6), "memory.get", namespace=SHUT),
    _row(_ago(5), _SPEAKER_PREVIEW, subject={"namespaces": [TARGET]}, namespace="-"),
    _row(_ago(6), _SPEAKER_PREVIEW, subject={"namespaces": [LABELLED]}, namespace="-"),
    _row(_ago(7), _SPEAKER_PREVIEW, subject={"namespaces": [SHUT]}, namespace="-"),
    _row(_ago(5), "erasure.request", subject=_NAMESPACE_REQUEST, namespace="-"),
    _row(_ago(6), "erasure.request", subject=_NAMESPACE_REQUEST, org=OTHER, namespace="-"),
    # The same label list in both orgs, served in `acme` alone.
    _row(_ago(5), "memory.update", subject=READ),
    _row(_ago(6), "memory.update", subject=READ, org=OTHER),
)


@pytest.fixture
def hiding_ch(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("audit_log"), ddl("code_repos"), *_HIDING_ROWS)


async def _hiding_summary(
    ch: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    unread_labels: Exception | None = None,
    unread_collections: Exception | None = None,
    repositories: dict[str, list[str]] | None = None,
    admitted: list[str] | Exception = (),  # type: ignore[assignment]
    **body: Any,
) -> dict[str, int]:
    """Each event type's count a platform admin's summary of `_HIDING_ROWS` answers, naming
    no org unless `body` does: a reader of `READ_SET` in `acme`, its token's own org, and
    of no label set in `OTHER`. In `acme` it is hidden the repositories `repositories`
    names (none by default); in `OTHER`, where its platform grants alone admit it to a
    repository, it is admitted to those `admitted` names (or that is raised).
    `unread_labels` and `unread_collections` are raised where the default labels or the
    collections the caller reads are read."""
    from server.auth import namespace_labels, sharing

    ops = AuthInfo(
        subject="ops",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        caller = context.current_auth()
        assert caller is not None and caller.subject == "ops"
        return READS_ONE if org == ORG else LabelScope(targets=(TARGET,), shadows={})

    async def labelled(auth: Any, org: str, among: Any = None) -> list[str]:
        if unread_labels is not None:
            raise unread_labels
        return [LABELLED] if org == ORG else []

    async def readable(auth: Any, org: str) -> list[str]:
        if unread_collections is not None:
            raise unread_collections
        return [OPEN] if org == ORG else []

    async def repositories_hidden(auth: Any, org: str) -> list[str]:
        assert org == ORG
        return (repositories or {}).get(org, [])

    async def repositories_admitted(auth: Any, org: str) -> list[str] | None:
        if org == ORG:
            return None
        if isinstance(admitted, Exception):
            raise admitted
        return list(admitted)

    async def admitted_orgs(info: Any, orgs: Any) -> list[str]:
        return sorted(set(orgs))

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(namespace_labels, "hidden_names", labelled)
    monkeypatch.setattr(sharing, "readable", readable)
    monkeypatch.setattr(context, "repositories_hidden", repositories_hidden)
    monkeypatch.setattr(context, "repositories_admitted", repositories_admitted)
    monkeypatch.setattr(admin_routes, "admitted_orgs", admitted_orgs)
    monkeypatch.setattr(admin_routes, "admit_org", AsyncMock())
    monkeypatch.setattr(admin_repo, "_default_client", lambda: ch)
    try:
        out = await admin_routes.admin_audit_summary(
            AuditSummaryInput(since_seconds=3600, **body), ops
        )
    finally:
        set_current_auth(None)
    return {r.event_type: r.count for r in out.rows}


async def test_the_summary_counts_no_row_of_a_namespace_whose_default_label_is_not_held(
    hiding_ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows of a namespace whose default label the caller does not hold are
    counted, whether the call names it or not."""
    assert (await _hiding_summary(hiding_ch, monkeypatch))["memory.set"] == 1
    assert await _hiding_summary(hiding_ch, monkeypatch, org=ORG, namespace=LABELLED) == {}


async def test_the_summary_counts_no_row_of_a_collection_the_caller_cannot_read(
    hiding_ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows of a collection the caller cannot read are counted."""
    assert (await _hiding_summary(hiding_ch, monkeypatch))["memory.get"] == 1
    assert await _hiding_summary(hiding_ch, monkeypatch, org=ORG, namespace=SHUT) == {}


async def test_the_summary_counts_no_erasure_row_that_names_what_it_leaves_out(
    hiding_ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an erasure row under `-` that names a namespace the caller may not read,
    or whose names are kept only as a hash in an org where a name is hidden from it, is
    counted, as `audit.list` lists neither (`erasure_rows_shown`)."""
    counted = await _hiding_summary(hiding_ch, monkeypatch)
    assert (counted[_SPEAKER_PREVIEW], counted["erasure.request"]) == (1, 1)


@pytest.mark.parametrize("unread", ["unread_labels", "unread_collections"])
async def test_a_signed_in_summary_answers_503_where_what_it_leaves_out_is_unread(
    hiding_ch: KeptCH, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when a signed-in summary counts although the default labels or the collections
    the caller reads could not be read: it would count the unlabelled rows of the
    namespaces it must leave out, which `served_labels` serves without a label scope."""
    failure = (
        LabelStateUnavailable()
        if unread == "unread_labels"
        else BackendUnavailableError("the collection grants cannot be read")
    )
    sent: list[str] = []

    class Sent:
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            sent.append(sql)
            return list(await hiding_ch.query_all(sql, params, **kw))

    with pytest.raises(BackendUnavailableError) as raised:
        await _hiding_summary(Sent(), monkeypatch, **{unread: failure})
    assert raised.value is failure
    assert raised.value.status_code == 503
    # The window's orgs alone: no label list is read, no row counted.
    assert len(sent) == 1
    assert "SELECT DISTINCT org FROM" in sent[0]


def _erasure_rows() -> list[str]:
    """An erasure row under `-` of each kind `erasure_rows_shown` decides, in `acme` and
    `OTHER` alike, each with its own actor: a saga's rows by the names of its
    `erasure.started` row, speaker scopes by namespaces and collections, a list export's
    record, a user's request and a namespace request, whose names are kept as a hash."""

    def names(*listed: str) -> str:
        return json.dumps({"namespaces": list(listed)})

    kinds: list[tuple[str, str, dict[str, Any]]] = []
    for i, listed in enumerate(([LABELLED], [TARGET], [SHUT], [OPEN])):
        for scope_type in ("namespace_list", "speaker"):
            saga = {"scope_type": scope_type, "scope_value": names(*listed)}
            kinds += [
                (f"saga-{i}-{scope_type}", "erasure.started", saga),
                (f"saga-{i}-{scope_type}", "erasure.completed", {"k": "done"}),
                (f"exported-{i}-{scope_type}", "erasure.exported", saga),
            ]
        kinds += [
            (f"request-{i}", "erasure.request", {"scope_type": "speaker", "scope": names(*listed)}),
            (f"preview-{i}", _SPEAKER_PREVIEW, {"namespaces": listed}),
        ]
    kinds += [
        ("user", "erasure.request", {"scope_type": "user_id", "scope_value": "u1"}),
        ("hashed", "erasure.request", _NAMESPACE_REQUEST),
        ("dash", "erasure.exported", {"scope_type": "namespace", "scope_value": "-"}),
    ]
    rows = []
    for org in (ORG, OTHER):
        for n, (request, event, subject) in enumerate(kinds):
            body = json.dumps(subject).replace("\\", "\\\\").replace("'", "\\'")
            rows.append(
                "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject,"
                f" request_id) VALUES (now64(3), '{event}', '{org}', '-', '{request}-{n}',"
                f" '{body}', '{request}')"
            )
    return rows


async def test_the_erasure_rows_of_several_orgs_show_as_each_orgs_own(tmp_path: Path) -> None:
    """Fails when the summary's erasure term for several orgs at once
    (`erasure_rows_shown_by_org`) shows a row under `-` other than `erasure_rows_shown`
    shows it for the row's own org, its hidden names and its collections."""
    from server.observability.store.erasure_audit import (
        erasure_rows_shown,
        erasure_rows_shown_by_org,
    )

    ch = KeptCH(tmp_path, ddl("audit_log"), *_erasure_rows())
    hidden = {ORG: [LABELLED], OTHER: []}
    readable = {ORG: [OPEN], OTHER: []}
    shown_by_org: dict[str, set[str]] = {}
    for org in (ORG, OTHER):
        term, params = erasure_rows_shown(org, hidden[org], readable[org])
        rows = await ch.query_all(
            f"SELECT actor FROM loom.audit_log WHERE org = {{org:String}}{term}",
            {**params, "org": org},
        )
        shown_by_org[org] = {str(r["actor"]) for r in rows}
    term, params = erasure_rows_shown_by_org(
        [ORG, OTHER],
        [(org, name) for org, names in hidden.items() for name in names],
        [(org, name) for org, names in readable.items() for name in names],
    )
    rows = await ch.query_all(f"SELECT org, actor FROM loom.audit_log WHERE 1{term}", params)
    together: dict[str, set[str]] = {ORG: set(), OTHER: set()}
    for r in rows:
        together[str(r["org"])].add(str(r["actor"]))
    assert together == shown_by_org

    def kinds(org: str) -> set[str]:
        return {actor.rsplit("-", 1)[0] for actor in shown_by_org[org]}

    # The orgs differ: the preview that names the labelled namespace shows in `OTHER`
    # alone, and the one that names the collection `acme`'s reader reads in `acme` alone.
    assert "preview-0" in kinds(OTHER) - kinds(ORG)
    assert "preview-3" in kinds(ORG) - kinds(OTHER)


async def test_a_label_list_served_in_one_org_counts_there_alone(
    hiding_ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows of a label list count in every org once it is served in one:
    the same list, a shadow's name and set, is judged by each org's own label state."""
    assert (await _hiding_summary(hiding_ch, monkeypatch))["memory.update"] == 1


# `REPO` is a repository of `acme` that the caller's reach as an org admin does not cover
# (`context.repositories_hidden`): an org-wide `audit.list` lists none of its rows, nor an
# erasure row under `-` that names it.
REPO = "code-closed"
_REPOSITORY_ROWS = (
    _row(_ago(5), "memory.set"),
    _row(_ago(5), "memory.set", namespace=REPO),
    _row(_ago(6), "memory.get", namespace=REPO),
    _row(_ago(5), _SPEAKER_PREVIEW, subject={"namespaces": [REPO]}, namespace="-"),
    _row(_ago(6), _SPEAKER_PREVIEW, subject={"namespaces": [TARGET]}, namespace="-"),
)


async def test_the_summary_counts_no_row_of_a_repository_the_callers_reach_does_not_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row of such a repository, or an erasure row under `-` that names it, is
    counted, whether the call names the repository or not."""
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("code_repos"), *_REPOSITORY_ROWS)
    hidden = {ORG: [REPO]}
    assert await _hiding_summary(ch, monkeypatch, repositories=hidden) == {
        "memory.set": 1,
        _SPEAKER_PREVIEW: 1,
    }
    assert (
        await _hiding_summary(ch, monkeypatch, repositories=hidden, org=ORG, namespace=REPO) == {}
    )
    # A caller whose reach covers it counts its rows.
    assert await _hiding_summary(ch, monkeypatch) == {
        "memory.set": 2,
        "memory.get": 1,
        _SPEAKER_PREVIEW: 2,
    }


async def test_the_summary_answers_503_when_the_repository_registry_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the summary counts an org whose repositories hidden from the caller
    cannot be told: in its token's own org `repositories_hidden` answers `*`, in another
    the registry read of the repositories its platform grants name fails."""
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("code_repos"), *_REPOSITORY_ROWS)
    with pytest.raises(BackendUnavailableError):
        await _hiding_summary(ch, monkeypatch, repositories={ORG: ["*"]})
    unread = ClassificationUnavailable("the repository registry could not be read")
    with pytest.raises(BackendUnavailableError):
        await _hiding_summary(ch, monkeypatch, admitted=unread, org=OTHER)


# In `OTHER`, another org than the caller's token's, `code-a`, `code-b` and `code-retired`
# were registered from the page, `code-ops` is an operator's configured entry and `code-acl`
# holds a maintainer's access row of one: the caller's platform grants admit it to `code-a`
# alone. `plain` is no repository. In `acme`, its own org, `code-b` is a registered
# repository its `*` claim covers.
_REGISTRY_ROWS = (
    "INSERT INTO loom.code_repos (org, namespace, repo, active, row_kind) VALUES"
    f" ('{OTHER}', 'code-a', 'r/a', 1, 'page'),"
    f" ('{OTHER}', 'code-b', 'r/b', 1, 'page'),"
    f" ('{OTHER}', 'code-retired', 'r/c', 0, 'page'),"
    f" ('{OTHER}', 'code-acl', 'r/d', 1, 'access'),"
    f" ('{ORG}', 'code-b', 'r/b', 1, 'page')",
    _row(_ago(5), "memory.set", org=OTHER, namespace="code-a"),
    _row(_ago(5), "memory.get", org=OTHER, namespace="code-b"),
    _row(_ago(5), "memory.get", org=OTHER, namespace="code-ops"),
    _row(_ago(5), "memory.update", org=OTHER, namespace="code-retired"),
    _row(_ago(5), "memory.update", org=OTHER, namespace="code-acl"),
    _row(_ago(5), "memory.update", org=OTHER, namespace="plain"),
    _row(_ago(5), "memory.set", namespace="code-b"),
    _row(_ago(5), _SPEAKER_PREVIEW, subject={"namespaces": ["code-b"]}, org=OTHER, namespace="-"),
    _row(_ago(6), _SPEAKER_PREVIEW, subject={"namespaces": ["code-a"]}, org=OTHER, namespace="-"),
    _row(_ago(5), "erasure.request", subject=_NAMESPACE_REQUEST, org=OTHER, namespace="-"),
)


async def test_in_another_org_the_summary_counts_only_the_repositories_a_platform_grant_admits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, in an org where the caller's platform grants alone admit it to a
    repository, the summary counts a row of a repository they do not admit it to (one
    registered from the page, or an operator's entry), or an erasure row under `-` that
    names one, or one whose names are kept only as a hash, or when it leaves out a row of
    what is no repository there: a retired registration, an access row or a plain
    namespace. Its own org's registry hides nothing its claim covers. The statements bind
    the repositories it is admitted to, not the org's others, which they read from the
    registry."""
    from server.identity.app.directory import IdentityDirectory

    def operator(self: Any, org: str) -> frozenset[str]:
        return frozenset({"code-ops"}) if org == OTHER else frozenset()

    monkeypatch.setattr(IdentityDirectory, "operator_repositories", operator)
    ch = KeptCH(tmp_path, ddl("audit_log"), ddl("code_repos"), *_REGISTRY_ROWS)
    sent: list[dict[str, Any]] = []

    class Sent:
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            sent.append(dict(params or {}))
            return list(await ch.query_all(sql, params, **kw))

    counted = await _hiding_summary(Sent(), monkeypatch, admitted=["code-a"])
    assert counted == {"memory.set": 2, "memory.update": 3, _SPEAKER_PREVIEW: 1}
    bound = {repr(v) for params in sent for v in params.values()}
    assert any("code-a" in v for v in bound)
    assert not any("code-b" in v for v in bound)
    # Admitted to none of them, it counts none.
    assert await _hiding_summary(ch, monkeypatch, org=OTHER) == {"memory.update": 3}


def test_the_operators_repositories_are_its_configured_entries_of_the_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `operator_repositories`, which the summary leaves out by name in another
    org, names an entry the registry holds (a repository registered from the page) or an
    entry of another org: those the registry read leaves out, or no read of the org
    names."""
    from server.code.domain.index import repos
    from server.identity.app.directory import IdentityDirectory
    from tests.unit.code_fixtures import repo_config

    entries = [
        repo_config(org=OTHER, namespace="code-ops"),
        repo_config(org=OTHER, namespace="code-a", source="registry"),
        repo_config(org=ORG, namespace="code-own"),
    ]
    monkeypatch.setattr(repos, "config_entries", lambda: entries)
    directory = IdentityDirectory()
    assert directory.operator_repositories(OTHER) == frozenset({"code-ops"})
    assert directory.operator_repositories(ORG) == frozenset({"code-own"})
    assert directory.operator_repositories("nobody") == frozenset()


# ---- admin.users and the evidence pack ---------------------------------------------

# ann's newest rows are hidden from a reader of `READ_SET` alone; bob's one row, a person's,
# is hidden from it. Four label lists in all, the per-item reads' one: two are served to a
# reader of `READ_SET` alone.
_ACTIVITY_ROWS = (
    _row("'2026-09-01 00:00:00'", "memory.get", "ann"),
    _row("'2026-09-03 00:00:00'", "memory.set", "human:ann", READ),
    _row("'2026-09-05 00:00:00'", "memory.set", "ann", HIDDEN),
    _row("'2026-09-06 00:00:00'", "memory.sensitive_read", "ann", PER_ITEM),
    _row("'2026-09-07 00:00:00'", "memory.sensitive_read", "ann", PER_ITEM_OTHER),
    _row("'2026-09-04 00:00:00'", "memory.set", "human:bob", HIDDEN),
)


class _CH:
    """The audit statements run on clickhouse-local over `_ACTIVITY_ROWS`; ann and bob own
    a namespace each."""

    def __init__(self, path: Path, rows: tuple[str, ...] = _ACTIVITY_ROWS) -> None:
        self.audit = KeptCH(path, ddl("audit_log"), *rows)
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if "loom.audit_log" in sql:
            self.sent.append(sql)
            return list(await self.audit.query_all(sql, params, **kw))
        if "uniqExact" in sql:
            return [{"n": 2}]
        if "SELECT DISTINCT subject" in sql:
            return [{"subject": "ann"}, {"subject": "bob"}]
        if "UNION ALL" in sql:
            return [
                {
                    "subject": s,
                    "namespace": s,
                    "role": "admin",
                    "granted_at": None,
                    "pending_role": "",
                    "is_owner": 1,
                }
                for s in ("ann", "bob")
            ]
        return []


@pytest.fixture
def client(tmp_path: Path) -> _CH:
    return _CH(tmp_path)


@pytest.fixture
def users(monkeypatch: pytest.MonkeyPatch, client: _CH) -> Any:
    from server.core import org_admins
    from server.identity.app import admin_users as h

    monkeypatch.setattr(h, "get_client", lambda: client)
    monkeypatch.setattr(org_admins, "admins", AsyncMock(return_value=set()))
    set_current_auth(
        AuthInfo(
            subject="admin",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ORG_ADMIN,),
            is_service_account=False,
        )
    )
    yield h
    set_current_auth(None)


async def _listed(h: Any) -> tuple[dict[str, tuple[Any, Any]], int | None, list[str]]:
    """Each user's (last_active, is_service_account), the answer's count of users active in
    the last 7 days, and its `degraded` notes."""
    from server.identity.api.models_admin_users import AdminUsersInput

    with degradations.scoped():
        out = await h.handle_admin_users(AdminUsersInput(org=ORG))
        notes = degradations.current()
    listed = {u.subject: (u.last_active, u.is_service_account) for u in out.users}
    return listed, out.total_active_last_7d, notes


async def test_last_active_moves_only_on_rows_the_caller_is_served(
    users: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hidden row, or the read of a per-item decision, moves an account's last
    activity, or when a hidden row of a person's actor marks the account a person's."""
    _scope(monkeypatch, READS_ONE)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (datetime(2026, 9, 3), False), "bob": (None, None)}
    assert (active, notes) == (0, [])
    _scope(monkeypatch, READS_BOTH)
    listed, _, _ = await _listed(users)
    assert listed == {
        "ann": (datetime(2026, 9, 5), False),
        "bob": (datetime(2026, 9, 4), False),
    }


async def test_an_unread_label_state_withholds_every_last_activity(
    users: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No last activity, no evidence of a person and no count of active users, not a 0."""
    _scope(monkeypatch, None)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (None, None), "bob": (None, None)}
    assert active is None
    assert [n.split(" (")[0] for n in notes] == ["identity: last_active_unread"]


async def test_label_lists_past_the_bound_withhold_every_last_activity(
    users: Any, client: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the bound is passed is the number of label lists the actors' rows carry,
    served or not, whatever labels the caller is served: four here, two of them served.
    Past it no label is judged and no last event read. Both reads of per-item decisions are
    one list, so four lists pass."""
    _scope(monkeypatch, READS_ONE)
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 3)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (None, None), "bob": (None, None)}
    assert active is None
    assert notes == ["identity: last_active_unread (past_bound)"]
    assert len(client.sent) == 1
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 4)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (datetime(2026, 9, 3), False), "bob": (None, None)}
    assert (active, notes) == (0, [])


async def test_the_packs_last_activity_is_the_listings_for_every_actor(
    users: Any, client: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`last_active_by_subject` judges the rows as the listing does, in two statements
    whatever the number of actors, and answers None where the listing withholds, which the
    pack marks on each grant."""
    _scope(monkeypatch, READS_ONE)
    assert await users.last_active_by_subject(ORG) == {"ann": datetime(2026, 9, 3)}
    assert len(client.sent) == 2
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 3)
    assert await users.last_active_by_subject(ORG) is None
    _scope(monkeypatch, None)
    monkeypatch.setattr(users, "ACTIVITY_LABEL_LISTS_MAX", 50_000)
    assert await users.last_active_by_subject(ORG) is None


async def test_collections_that_cannot_be_read_withhold_every_last_activity(
    users: Any, client: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the last activity is read although the collections the caller reads could
    not be, where a row of a collection it cannot read could move it: the listing and the
    pack withhold it, the listing the contacts with it, and no audit row is read."""

    from server.auth import sharing

    async def unread(auth: Any, org: str) -> list[str]:
        raise LabelStateUnavailable()

    monkeypatch.setattr(sharing, "readable", unread)
    _scope(monkeypatch, READS_ONE)
    with pytest.raises(LabelStateUnavailable):
        await users._account_scope(ORG)
    listed, active, notes = await _listed(users)
    assert listed == {"ann": (None, None), "bob": (None, None)}
    assert active is None
    assert [n.split(" (")[0] for n in notes] == [
        "identity: last_active_unread",
        "identity: contacts_unread",
    ]
    assert await users.last_active_by_subject(ORG) is None
    assert client.sent == []


# ann's newest row is a person's removal of one document in TARGET, which carries no label.
_DOCUMENT_ACTIVITY_ROWS = (
    _row("'2026-09-01 00:00:00'", "memory.get", "ann"),
    _row(
        "'2026-09-08 00:00:00'",
        "knowledge.document.removed",
        "human:ann",
        {"address_hmac": "0" * 16},
    ),
)


@pytest.mark.parametrize(
    ("unheld", "last"),
    [({}, datetime(2026, 9, 8)), ({TARGET: ("e-1",)}, datetime(2026, 9, 1))],
    ids=["whole", "cut"],
)
async def test_a_row_of_one_document_moves_the_last_activity_where_the_scope_leaves_no_row_out(
    users: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unheld: dict[str, tuple[str, ...]],
    last: datetime,
) -> None:
    """A row of one document names a copy the caller's labels may hide and carries no
    label, so `audit.list` serves it only to a caller whose scope of its namespace leaves no
    row out. Fails when such a row moves an account's last activity, in the listing or in
    the pack's grants file, for a caller whose scope of the namespace leaves a row out, or
    moves it for no caller."""
    path = tmp_path / "documents"
    path.mkdir()
    rows = _CH(path, _DOCUMENT_ACTIVITY_ROWS)
    monkeypatch.setattr(users, "get_client", lambda: rows)
    _scope(monkeypatch, LabelScope(targets=(TARGET,), unheld=unheld))
    listed, _, notes = await _listed(users)
    assert (listed["ann"][0], notes) == (last, [])
    assert await users.last_active_by_subject(ORG) == {"ann": last}


# What a listing of the org leaves out beside the labels, with what `audit.list` leaves out
# beside that: ann's newer rows are in a collection the caller cannot read and, under `-`,
# name the namespace whose default label it does not hold; bob's only row of a namespace is
# in that namespace, and his erasure row under `-` names one the caller reads.
_HIDDEN_ACTIVITY_ROWS = (
    _row("'2026-09-01 00:00:00'", "memory.get", "ann"),
    _row("'2026-09-05 00:00:00'", "memory.get", "ann", namespace=SHUT),
    _row(
        "'2026-09-06 00:00:00'",
        _SPEAKER_PREVIEW,
        "ann",
        {"namespaces": [LABELLED]},
        namespace="-",
    ),
    _row("'2026-09-04 00:00:00'", "memory.set", "human:bob", namespace=LABELLED),
    _row("'2026-09-02 00:00:00'", _SPEAKER_PREVIEW, "bob", {"namespaces": [TARGET]}, namespace="-"),
)


async def test_last_active_moves_on_no_row_a_listing_or_audit_list_leaves_out(
    users: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row of a namespace whose default label the caller does not hold, of a
    collection it cannot read, or an erasure row under `-` that names such a namespace,
    moves an account's last activity in `admin.users` or the evidence pack."""
    from server.auth import namespace_labels, sharing

    async def labelled(auth: Any, org: str, among: Any = None) -> list[str]:
        return [LABELLED]

    async def readable(auth: Any, org: str) -> list[str]:
        return []

    client = _CH(tmp_path / "hidden", _HIDDEN_ACTIVITY_ROWS)
    monkeypatch.setattr(users, "get_client", lambda: client)
    monkeypatch.setattr(namespace_labels, "hidden_names", labelled)
    monkeypatch.setattr(sharing, "readable", readable)
    _scope(monkeypatch, READS_ONE)
    listed, _, notes = await _listed(users)
    assert listed == {"ann": (datetime(2026, 9, 1), None), "bob": (datetime(2026, 9, 2), None)}
    assert notes == []
    assert await users.last_active_by_subject(ORG) == {
        "ann": datetime(2026, 9, 1),
        "bob": datetime(2026, 9, 2),
    }


# ann's newer rows are of `REPO`, a repository the caller's reach does not cover, or under
# `-` name it; bob's one row, a person's, is of `REPO`.
_REPOSITORY_ACTIVITY_ROWS = (
    _row("'2026-09-01 00:00:00'", "memory.get", "ann"),
    _row("'2026-09-05 00:00:00'", "memory.get", "ann", namespace=REPO),
    _row("'2026-09-06 00:00:00'", _SPEAKER_PREVIEW, "ann", {"namespaces": [REPO]}, namespace="-"),
    _row("'2026-09-04 00:00:00'", "memory.set", "human:bob", namespace=REPO),
)


async def test_last_active_moves_on_no_row_of_a_repository_the_callers_reach_does_not_cover(
    users: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row of such a repository, or an erasure row under `-` that names it,
    moves an account's last activity in `admin.users` or the evidence pack, counts it as
    active or marks it a person's."""
    client = _CH(tmp_path / "repository", _REPOSITORY_ACTIVITY_ROWS)
    monkeypatch.setattr(users, "get_client", lambda: client)
    monkeypatch.setattr(context, "repositories_hidden", AsyncMock(return_value=[REPO]))
    _scope(monkeypatch, READS_ONE)
    listed, _, notes = await _listed(users)
    assert listed == {"ann": (datetime(2026, 9, 1), None), "bob": (None, None)}
    assert notes == []
    assert await users.last_active_by_subject(ORG) == {"ann": datetime(2026, 9, 1)}


async def test_an_unread_repository_registry_answers_503_before_any_audit_row_is_read(
    users: Any, client: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `admin.users` or the evidence pack answers a last activity or a contact
    while the repositories hidden from the caller cannot be told."""

    async def unread(auth: Any, org: str) -> list[str]:
        # As `repositories_hidden` answers a registry it cannot read: marked unverified.
        fail_closed.note_answered_unverified()
        return ["*"]

    monkeypatch.setattr(context, "repositories_hidden", unread)
    _scope(monkeypatch, READS_ONE)
    with pytest.raises(BackendUnavailableError):
        await _listed(users)
    with pytest.raises(BackendUnavailableError):
        await users.last_active_by_subject(ORG)
    assert client.sent == []
