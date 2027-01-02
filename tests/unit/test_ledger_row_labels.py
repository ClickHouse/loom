"""The ledger row of a call by id filed under a namespace it reached through a row its
readers may not all read, and the readers that serve such rows.

A call by the id of a per-item decision, or of a row held in a namespace's derived shadow,
files its `loom.agent_events` row under the collection or target, whose every reader reads
the ledger's participation columns (who called, which op, when). So the row carries the
entry its access rows carry, in its `row_labels` column (`event_source.ROW_LABELS`): the decision's key and its item's
entry once the item's list admits the caller, an entry no reader is served for a call that
fails before then or repeats a stored answer that served a mirrored item, or the labelled
row's label. A reader that serves those columns serves such a row only to a caller
`audit_label.served` serves its entry, and the SQL surface's ledger views leave it out. A
call by the id of a row every reader of the namespace reads leaves its row as before. The
`namespace.restricted_access` row of a by-id read of a labelled row carries its label too.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

import server.identity.app.namespace_classification as nc
from server.core import audit_label, label_scope, per_item_scope, request_work
from server.core.errors import BackendUnavailableError
from server.core.event_source import ROW_LABELS
from server.core.label_scope import LabelScope
from server.core.per_item_scope import RequestFacts
from server.insights.api.models_agents import AgentsConnectedInput
from server.insights.app import agents as agents_app
from server.memory.app import decision_review
from server.observability import ledger
from server.observability.events import AgentEvent
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    SURFACE_SOURCES,
    VIEWER,
    LocalCH,
    ddl,
    migration,
    schema_view,
)
from tests.unit.test_audit_label import (
    COLLECTION,
    DECISION_ID,
    DECISION_KEY,
    ITEM,
    LABEL,
    LABELLED,
    ORG,
    PLAIN,
    READ_SET,
    READS_EVERY_SET,
    TARGET,
    _decisions,
    _entry,
)
from tests.unit.test_per_item_access_rows import (
    AUTH,
    READ,
    REVIEW,
    UNREAD,
    _call,
    _reached,
    _written,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The target's scope of a reader the labelled row's set admits, and of one it leaves out.
READS_LABEL = LabelScope(targets=(TARGET,), shadows={f"{TARGET}~derived": (READ_SET,)})
HIDES_LABEL = LabelScope(targets=(TARGET,))
# The restricted-access row of the caller's token for a read by id.
ACCESS = {"op": "memory.get_by_id", "transport": "http", "token_id": "jti-1", "roles": ["viewer"]}


@pytest.fixture(autouse=True)
def restricted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The collection and the target are restricted, and each access row is waited for."""
    from server.settings import settings

    monkeypatch.setattr(settings, "restricted_audit_inline", True)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({COLLECTION, TARGET}))
    yield
    nc.reset()


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[tuple[str, str]]]:
    """The access rows written, by event type: each one's namespace and subject, as the
    audit log stores them."""
    from server.observability import audit
    from server.observability.audit import audit_row

    rows: dict[str, list[tuple[str, str]]] = {}

    async def emit(event_type: str, *, org: str, namespace: str, actor: str, subject: Any) -> str:
        row = audit_row(event_type, org, namespace, actor, subject)
        rows.setdefault(event_type, []).append((namespace, str(row["subject"])))
        return str(row["row_hash"])

    monkeypatch.setattr(audit, "emit", emit)
    return rows


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


def _ledger_row(
    monkeypatch: pytest.MonkeyPatch, op: str, namespace: str, *, success: bool = True
) -> str:
    """The `row_labels` of the ledger row the current request files under `namespace`, as
    the transport emits it once the handler answered or failed. No `args` key holds them."""
    emitter = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: emitter)
    ledger.emit_agent_event(
        op_name=op,
        identity={
            "org": ORG,
            "namespace": namespace,
            "agent": "desk",
            "user_id": "-",
            "session_id": "-",
        },
        request_id=str(uuid.uuid4()),
        latency_ms=1,
        success=success,
        error_code="" if success else "BACKEND_UNAVAILABLE",
        raw_args={"memory_id": DECISION_ID},
    )
    (event,) = emitter.events
    row = event.to_row()
    assert ROW_LABELS not in row["args"]
    return str(row[ROW_LABELS])


async def _served_to(
    monkeypatch: pytest.MonkeyPatch, labels: str, governs: dict[str, str], scope: LabelScope
) -> bool:
    """Whether a ledger reader serves a viewer the row that carries `labels`, where the
    decision's own check admits the viewer to the decisions of `governs` alone and its
    label scope is `scope`."""
    monkeypatch.setattr(label_scope, "_loader", _loader(scope))
    _decisions(monkeypatch, governs)
    facts = RequestFacts(op="agents.connected", transport="http")
    with (
        request_work.bind(request_work.RequestWork()),
        per_item_scope.bound(per_item_scope.resolve(None, None, facts)),
    ):
        (shown,) = await audit_label.served(ORG, [labels])
    return shown


def _unread(namespace: str) -> Any:
    """`audit_label.unread_entry(namespace)` as a ledger row stores it, in JSON."""
    return json.loads(json.dumps(audit_label.unread_entry(namespace)))


def _loader(scope: LabelScope) -> Any:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    return load


async def test_the_ledger_row_of_a_per_item_review_by_id_is_judged_by_its_item(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when the ledger row a review by the id of a per-item decision files under the
    collection carries no entry of the decision's item: every viewer of the collection, one
    the item's list leaves out among them, would list who reviewed there and when. The row
    carries the entry its access rows carry, in a column no marking strips, and it is
    served to a viewer the decision's own check admits alone."""
    _reached(monkeypatch, admitted=True)
    with _call():
        await decision_review._reviewed_row(ORG, DECISION_ID)
        labels = _ledger_row(monkeypatch, "decision.review", COLLECTION)
        await _written(REVIEW)
    ((_, access),) = stored["namespace.restricted_access"]
    assert json.loads(labels) == {"memory_key": DECISION_KEY, audit_label.FIELD: [_entry(ITEM)]}
    assert json.loads(labels) == {k: json.loads(access)[k] for k in json.loads(labels)}
    assert ITEM not in labels
    assert not await _served_to(monkeypatch, labels, {}, READS_EVERY_SET)
    assert await _served_to(monkeypatch, labels, {DECISION_KEY: ITEM}, READS_EVERY_SET)


async def test_the_ledger_row_of_a_per_item_call_that_fails_is_served_to_no_reader(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a review by the id of a per-item decision that fails once the collection
    was found, before the item's list admits the caller, files an unmarked ledger row there
    that any reader is served: the call reached the collection through a decision its
    readers may not read, and no item is known to judge the row by."""
    _reached(monkeypatch, admitted=True, fails=True)
    with _call():
        with pytest.raises(BackendUnavailableError):
            await decision_review._reviewed_row(ORG, DECISION_ID)
        labels = _ledger_row(monkeypatch, "decision.review", COLLECTION, success=False)
    assert json.loads(labels) == {audit_label.FIELD: [UNREAD]}
    assert not await _served_to(monkeypatch, labels, {DECISION_KEY: ITEM}, READS_EVERY_SET)


async def test_the_ledger_row_of_a_repeat_that_served_an_item_is_served_to_no_reader(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when a call by id repeated from the stored answer of a call that served a
    mirrored item, or touched a row held in the derived shadow, files its ledger row under
    the namespace the answer records with nothing to judge it by. A stored answer that did
    neither leaves the row as before."""
    import server.auth.authz as authz
    from server.core.idempotency import CacheHit
    from server.core.label_scope import ItemRef
    from server.transport import gates
    from server.transport.gates import Target

    async def row_in_scope(org: str, namespace: str, role: Any, *, files_row: bool) -> bool:
        request_work.note_row_namespace(org, namespace)
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    target = Target(org=ORG, namespace=None, named_namespace=None, register_namespace=None)
    item = (ItemRef("acl-0123456789abcdef01234567", ITEM),)
    rows = []
    for op, namespace, items, touched in (
        (REVIEW, COLLECTION, item, False),
        (READ, TARGET, (), True),
        (REVIEW, COLLECTION, (), False),
    ):
        hit = CacheHit(
            200, {}, {}, row_namespace=namespace, served_items=items, touched_labelled=touched
        )
        with request_work.bind(request_work.RequestWork()):
            assert await gates._stored_answer_admitted(op, AUTH, target, hit, transport="op")
            rows.append(_ledger_row(monkeypatch, op.name, namespace))
    served_item, touched_row, plain = rows
    assert json.loads(served_item) == {audit_label.FIELD: [UNREAD]}
    assert json.loads(touched_row) == {audit_label.FIELD: [_unread(TARGET)]}
    assert not await _served_to(monkeypatch, touched_row, {}, READS_LABEL)
    assert plain == ""


async def test_a_read_by_id_of_a_labelled_row_files_its_label_on_the_ledger_and_access_rows(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when `memory.get_by_id` of a row held in the target's derived shadow leaves the
    target's `namespace.restricted_access` row, or its ledger row there, without the row's
    label: every reader of the target, one the label scope leaves out among them, would
    list that someone read by id there, who and when."""
    with request_work.bind(request_work.RequestWork()):
        request_work.note_row_namespace(ORG, TARGET)
        audit_label.note(LABELLED)
        labels = _ledger_row(monkeypatch, "memory.get_by_id", TARGET)
        await _written(READ)
    ((namespace, access),) = stored["namespace.restricted_access"]
    assert namespace == TARGET
    assert json.loads(access) == {**ACCESS, audit_label.FIELD: [LABEL]}
    assert json.loads(labels) == {audit_label.FIELD: [LABEL]}
    for subject in (labels, access):
        assert await _served_to(monkeypatch, subject, {}, READS_LABEL)
        assert not await _served_to(monkeypatch, subject, {}, HIDES_LABEL)


async def test_a_read_by_id_of_a_row_every_reader_reads_leaves_its_rows_as_before(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, list[tuple[str, str]]]
) -> None:
    """Fails when the ledger or restricted-access row of a call by the id of a row the
    target holds itself carries anything new, or when a call that acts on no row there
    takes the labels of a labelled row it read elsewhere."""
    with request_work.bind(request_work.RequestWork()):
        request_work.note_row_namespace(ORG, TARGET)
        audit_label.note(PLAIN)
        labels = _ledger_row(monkeypatch, "memory.get_by_id", TARGET)
        await _written(READ)
    assert labels == ""
    ((_, access),) = stored["namespace.restricted_access"]
    assert json.loads(access) == ACCESS
    with request_work.bind(request_work.RequestWork()):
        audit_label.note(LABELLED)
        assert _ledger_row(monkeypatch, "memory.search", TARGET) == ""


@pytest.mark.parametrize("held", ["shadow", "removed", "target"])
async def test_a_read_by_id_that_fails_before_its_row_is_read_leaves_a_ledger_row_no_one_reads(
    monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """Fails when a read by the id of a row that carries a label entry, held in the
    target's derived shadow alone or by the target with a removal entry, that fails once
    the id was found there, before the read noted the row's label, files an unlabelled
    ledger row under the target: every reader of the target, one the label scope or the
    removal leaves out among them, would list that someone read by id there, who and when.
    The row carries an entry no reader is served. A row the target holds with no removal
    entry leaves the row unlabelled, as every reader of the target reads it."""
    import server.memory.store as memory_repo
    from server.auth import authz
    from server.memory.app import id_namespace
    from server.operations.base import Role

    memory_id = str(uuid.uuid4())
    stored = f"{TARGET}~derived" if held == "shadow" else TARGET

    async def namespaces_of_id(
        org: str, mid: str, *, removed: set[str] | None = None, **_: Any
    ) -> list[str]:
        if mid != memory_id:
            return []
        if held == "removed" and removed is not None:
            removed.add(TARGET)
        return [stored]

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset()

    async def row_reach(org: str, namespace: str, role: Role) -> bool:
        return namespace == TARGET

    monkeypatch.setattr(memory_repo, "namespaces_of_id", namespaces_of_id)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(label_scope, "_loader", _loader(READS_LABEL))
    with request_work.bind(request_work.RequestWork()):
        found = await id_namespace.namespace_for_id(ORG, memory_id, Role.VIEWER, strong=False)
        assert found == TARGET
        labels = _ledger_row(monkeypatch, "memory.get_by_id", TARGET, success=False)
    if held == "target":
        assert labels == ""
        return
    assert json.loads(labels) == {audit_label.FIELD: [_unread(TARGET)]}
    assert not await _served_to(monkeypatch, labels, {}, READS_LABEL)


def _event(table: str, agent: str, labels: dict[str, Any] | None, *, marked: bool) -> str:
    """The insert of one request's ledger row of `agent` under the collection, carrying
    `labels` (`ROW_LABELS`) when given."""
    held = json.dumps(labels, sort_keys=True) if labels else ""
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, operation, kind, request_id, ts, "
        f"{ROW_LABELS}, mirror_marked) VALUES ('{ORG}', '{COLLECTION}', '{agent}', "
        f"'memory.get_by_id', 'request', '{uuid.uuid4()}', now(), '{held}', {int(marked)})"
    )


# The collection's ledger: a call every viewer may see, one that failed before the item's
# list admitted it, and a marked read of a per-item decision the list admitted.
LEDGER = (
    ddl("agent_events"),
    ddl("agent_events_private"),
    _event("agent_events", "plain", None, marked=False),
    _event("agent_events", "failed", {audit_label.FIELD: [UNREAD]}, marked=False),
    _event(
        "agent_events_private",
        "reader",
        {"memory_key": DECISION_KEY, audit_label.FIELD: [_entry(ITEM)]},
        marked=True,
    ),
)


@needs_clickhouse
@pytest.mark.parametrize(
    ("governs", "shown"),
    [({}, ["plain"]), ({DECISION_KEY: ITEM}, ["plain", "reader"])],
    ids=["hidden", "admitted"],
)
async def test_agents_connected_lists_a_labelled_call_only_to_a_viewer_its_entry_serves(
    monkeypatch: pytest.MonkeyPatch, governs: dict[str, str], shown: list[str]
) -> None:
    """Fails when `agents.connected` of the collection lists an agent, or counts a call,
    from a ledger row whose entry the viewer is not served: a viewer the item's list leaves
    out would learn who read the per-item decision there, and when. A viewer the decision's
    own check admits is served the marked row, and no viewer the failed call's."""
    monkeypatch.setattr(agents_app, "get_client", lambda: LocalCH(*LEDGER))
    monkeypatch.setattr(label_scope, "_loader", _loader(READS_EVERY_SET))
    _decisions(monkeypatch, governs)
    agents_app.reset_connected_cache()
    facts = RequestFacts(op="agents.connected", transport="http")
    with (
        request_work.bind(request_work.RequestWork()),
        per_item_scope.bound(per_item_scope.resolve(None, None, facts)),
    ):
        out = await agents_app.handle_agents_connected(
            AgentsConnectedInput(org=ORG, namespace=COLLECTION)
        )
        count = await agents_app.handle_agents_connected(
            AgentsConnectedInput(org=ORG, namespace=COLLECTION, count_only=True)
        )
    agents_app.reset_connected_cache()
    assert sorted(r.agent for r in out.rows) == shown
    assert [r.ops for r in out.rows] == [1] * len(shown)
    assert count.new_count == len(shown)


# What the SQL surface's ledger views read, with the surface's sources.
SURFACE = [
    *(ddl(t) for t in ("sql_access", "namespaces", "code_repos")),
    *(schema_view(v) for v in SURFACE_SOURCES),
    VIEWER,
]


def _view(name: str, source: str) -> str:
    if source == "schema":
        return schema_view(name)
    (stmt,) = [s for s in migration("564_ledger_row_labels.sql") if f"VIEW loom.{name}\n" in s]
    return stmt


@needs_clickhouse
@pytest.mark.parametrize("source", ["migration", "schema"])
def test_the_sql_surface_ledger_views_leave_out_each_labelled_call(source: str) -> None:
    """Fails when `sql_v1_agent_events` or `sql_v1_usage_daily` show or count a ledger row
    that carries labels: a view cannot judge a user's label scope or item lists, so a
    user granted the collection would read who called there through a row it may not
    read. A row with no labels reads as before."""
    setup = [*LEDGER, *SURFACE]
    grant = (
        "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
        f"SELECT user_name, '{ORG}', '{COLLECTION}', true FROM loom.viewer"
    )
    events = clickhouse_local.run(
        [*setup, _view("sql_v1_agent_events", source), grant],
        "SELECT agent FROM loom.sql_v1_agent_events ORDER BY agent",
    )
    usage = clickhouse_local.run(
        [*setup, _view("sql_v1_usage_daily", source), grant],
        "SELECT agent, ops FROM loom.sql_v1_usage_daily ORDER BY agent",
    )
    assert [r["agent"] for r in events] == ["plain"]
    assert [(r["agent"], int(r["ops"])) for r in usage] == [("plain", 1)]
