"""`collection.settings_set` changes a collection's archive alone: it is an audited admin
op, refuses a call that sets nothing and a namespace that is no collection, writes nothing
for an unchanged value, and the row it writes carries every other column of the row it
read; a later `collection.budget_set` keeps the archive under either authority. A changed
default answer set waits for every live replica once its dry run is past, and a resend of
the stored set reads no fleet and writes nothing. A per-item limit waits for the fleet,
and MCP refuses it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import collection_settings as h
from server.identity.app import namespace_lifecycle
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS

ON = date(2026, 1, 31)


def test_the_op_is_an_audited_admin_write() -> None:
    op = {op.name: op for op in ALL_OPERATIONS}["collection.settings_set"]
    assert op.required_role == Role.ADMIN and op.audit and op.idempotent
    assert not op.skip_namespace_authz and not op.deployment_scoped


class Store:
    def __init__(self) -> None:
        self.held = False
        self.writes: list[dict[str, Any]] = []
        # The migrations every live replica runs, and each one a fleet check asked for.
        self.fleet = {namespace_lifecycle.LIFECYCLE_MIGRATION}
        self.fleet_asked: list[int] = []
        self.row: dict[str, Any] | None = {
            "org": "o",
            "namespace": "col-a",
            "kind": "collection",
            "active": True,
            "archived_on": None,
            "preferred_namespaces": [],
            "archived_down_rank_factor": None,
            "daily_cost_cap_usd": 2.0,
            "daily_user_cost_cap_usd": 0.0,
            "budget_alert_inbox": "",
            "updated_at": datetime(2026, 1, 2),
            "title": "Plans",
            "future_column": {"must": "remain"},
        }

    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        assert self.held and table == "loom.namespaces"
        [row] = rows
        self.writes.append(dict(row))
        self.row = dict(row)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()

    @asynccontextmanager
    async def held(org: str, ns: str) -> Any:
        s.held = True
        try:
            yield
        finally:
            s.held = False

    async def fetch(org: str, ns: str, **kw: Any) -> dict[str, Any] | None:
        assert s.held and (org, ns) == ("o", "col-a")
        return dict(s.row) if s.row else None

    async def live(org: str, ns: str, **kw: Any) -> dict[str, Any] | None:
        return {"namespace": ns}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        s.fleet_asked.append(migration)
        return migration in s.fleet

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace != "col-hidden"

    monkeypatch.setattr(h, "account_change", held)
    monkeypatch.setattr(h.namespaces_repo, "fetch_row", fetch)
    monkeypatch.setattr(h.collections_repo, "fetch", live)
    monkeypatch.setattr(h, "get_client", lambda: s)
    monkeypatch.setattr("server.core.ch.get_client", lambda: s)
    monkeypatch.setattr(h, "naive_utc_now_seconds", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(namespace_lifecycle.authz, "row_reach", row_reach)
    return s


def request(namespace: str = "col-a", **fields: Any) -> CollectionSettingsSetInput:
    return CollectionSettingsSetInput(org="o", namespace=namespace, **fields)


async def test_no_field_is_refused(store: Store) -> None:
    with pytest.raises(ValidationError, match="supply at least one collection setting"):
        await h.handle_collection_settings_set(request())
    with pytest.raises(ValidationError, match="supply at least one collection setting"):
        await h.handle_collection_settings_set(request(preferred_namespaces=None))
    assert store.writes == []


@pytest.mark.parametrize("namespace", ["team-a", "col-me-o"])
async def test_a_namespace_that_is_no_shared_collection_is_refused(
    store: Store, namespace: str
) -> None:
    with pytest.raises(ValidationError, match="require a non-personal collection"):
        await h.handle_collection_settings_set(request(namespace, archived_on=ON))
    assert store.writes == []


async def test_the_row_written_carries_every_other_column(store: Store) -> None:
    before = dict(store.row or {})
    out = await h.handle_collection_settings_set(
        request(
            archived_on=ON,
            preferred_namespaces=["col-b", "col-hidden"],
            archived_down_rank_factor=0.1,
        )
    )
    (written,) = store.writes
    assert {k: v for k, v in written.items() if k not in namespace_lifecycle.FIELDS} == {
        **{k: v for k, v in before.items() if k not in namespace_lifecycle.FIELDS},
        "updated_at": datetime(2026, 1, 2),  # never moved back
    }
    assert written["archived_on"] == ON
    assert written["preferred_namespaces"] == ["col-b", "col-hidden"]
    assert out.changed and out.archived_on == ON
    assert out.preferred_namespaces == ["col-b"]  # only those the caller reaches
    assert out.archived_down_rank_factor == 0.1


async def test_an_unchanged_value_writes_nothing(store: Store) -> None:
    await h.handle_collection_settings_set(request(archived_down_rank_factor=0.1))
    out = await h.handle_collection_settings_set(request(archived_down_rank_factor=0.1))
    assert not out.changed and len(store.writes) == 1


async def test_an_explicit_null_clears_the_date(store: Store) -> None:
    await h.handle_collection_settings_set(request(archived_on=ON))
    out = await h.handle_collection_settings_set(request(archived_on=None))
    assert out.changed and out.archived_on is None and store.writes[-1]["archived_on"] is None


async def test_a_dry_run_of_a_changed_default_set_reads_no_fleet(store: Store) -> None:
    """Fails when the dry run is refused while the fleet lags: it writes nothing."""
    out = await h.handle_collection_settings_set(
        request(assistant_default_namespaces=["docs"], dry_run=True)
    )
    assert not out.changed and store.writes == [] and store.fleet_asked == []


async def test_a_changed_default_set_waits_for_every_replica(store: Store) -> None:
    with pytest.raises(OverloadedError) as refused:
        await h.handle_collection_settings_set(request(assistant_default_namespaces=["docs"]))
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert refused.value.extra["retry_after_s"] == 30
    assert store.writes == [] and store.fleet_asked == [ANSWER_DEFAULTS_MIGRATION]


async def test_a_changed_default_set_is_stored_and_a_resend_writes_nothing(store: Store) -> None:
    before = dict(store.row or {})
    store.fleet.add(ANSWER_DEFAULTS_MIGRATION)
    out = await h.handle_collection_settings_set(
        request(assistant_default_namespaces=["docs", " wiki", "col-a", "docs"])
    )
    (written,) = store.writes
    assert out.changed
    assert written == {
        **before,
        "assistant_default_namespaces": ["docs", "wiki"],
        "updated_at": datetime(2026, 1, 2),  # never moved back
    }
    store.fleet.clear()
    store.fleet_asked.clear()
    out = await h.handle_collection_settings_set(
        request(assistant_default_namespaces=["docs", "wiki"])
    )
    assert not out.changed and len(store.writes) == 1 and store.fleet_asked == []


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_budget_write_keeps_the_archive(
    store: Store, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when `collection.budget_set`, under either authority, writes the collection's
    row without the archive `collection.settings_set` stored."""
    from types import SimpleNamespace

    from server.auth import namespace_rows
    from server.identity.api.models_collections import CollectionBudgetSetInput
    from server.identity.app import collection_budgets

    archive = {
        "archived_on": ON,
        "preferred_namespaces": ["col-b"],
        "archived_down_rank_factor": 0.25,
    }
    await h.handle_collection_settings_set(request(**archive))
    monkeypatch.setattr(collection_budgets, "account_change", h.account_change)
    monkeypatch.setattr(collection_budgets, "get_client", lambda: store)
    monkeypatch.setattr(collection_budgets, "naive_utc_now_seconds", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr(collection_budgets.budget, "forget", lambda org, namespace: None)
    if postgres:

        async def change_all(org: str, namespaces: list[str], edit: Any, **kw: Any) -> Any:
            # the head row read under its lock, edited and written back
            new = edit(dict(store.row or {}))
            store.writes.append(new)
            store.row = new
            return [new]

        monkeypatch.setattr(namespace_rows, "pg", SimpleNamespace(enabled=lambda: True))
        monkeypatch.setattr(namespace_rows.pg_registry, "change_all", change_all)
    out = await collection_budgets.handle_collection_budget_set(
        CollectionBudgetSetInput(org="o", namespace="col-a", daily_cost_cap_usd=5.0)
    )
    written = store.writes[-1]
    assert out.changed and len(store.writes) == 2 and written["daily_cost_cap_usd"] == 5.0
    assert namespace_lifecycle.stored(written) == archive


async def test_a_person_grouping_change_waits_for_the_fleet_and_is_audited(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change is stored before every replica runs the migration that adds the
    column, an unchanged value writes a row, the write is not committed before the call
    answers, or the change leaves no audit row naming the value before and after."""
    from server.core.ch_writes import committed_insert_settings
    from server.core.errors import OverloadedError
    from server.identity.domain.facet_grouping import FACET_GROUPING_MIGRATION
    from server.observability import audit

    rows: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        rows.append((event_type, kw["subject"]))
        return ""

    monkeypatch.setattr(audit, "emit", emit)
    with pytest.raises(OverloadedError) as refused:
        await h.handle_collection_settings_set(request(facet_person_grouping="deny"))
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert (store.writes, rows) == ([], [])

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration in (namespace_lifecycle.LIFECYCLE_MIGRATION, FACET_GROUPING_MIGRATION)

    committed: list[Any] = []
    write = h.namespace_rows.write

    async def recorded(org: str, rows_: Any, **kw: Any) -> Any:
        committed.append(kw.get("settings"))
        return await write(org, rows_, **kw)

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(h.namespace_rows, "write", recorded)
    out = await h.handle_collection_settings_set(request(facet_person_grouping="deny"))
    assert out.changed and store.writes[-1]["facet_person_grouping"] == "deny"
    assert committed == [committed_insert_settings()]
    assert rows == [("namespace.facet_person_grouping", {"from": "allow", "to": "deny"})]
    out = await h.handle_collection_settings_set(request(facet_person_grouping="deny"))
    assert not out.changed and len(store.writes) == 1 and len(rows) == 1


async def test_a_per_item_limit_waits_for_the_fleet_and_is_committed(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a limit is stored before every replica runs the migration that adds its
    column, which a replica below it never reads, an unchanged value reads the fleet or
    writes a row, or the write is not committed before the call answers."""
    from server.core.ch_writes import committed_insert_settings
    from server.core.errors import OverloadedError
    from server.core.per_item_scope import LIMITS_MIGRATION

    with pytest.raises(OverloadedError) as refused:
        await h.handle_collection_settings_set(request(recall_per_item="off"))
    assert refused.value.extra["reason"] == "rollout_incomplete" and store.writes == []

    reads: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        reads.append(migration)
        return migration in (namespace_lifecycle.LIFECYCLE_MIGRATION, LIMITS_MIGRATION)

    committed: list[Any] = []
    write = h.namespace_rows.write

    async def recorded(org: str, rows_: Any, **kw: Any) -> Any:
        committed.append(kw.get("settings"))
        return await write(org, rows_, **kw)

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(h.namespace_rows, "write", recorded)
    out = await h.handle_collection_settings_set(
        request(recall_per_item="off", bulk_per_item="people")
    )
    assert out.changed and (out.recall_per_item, out.bulk_per_item) == ("off", "people")
    assert (store.writes[-1]["recall_per_item"], store.writes[-1]["bulk_per_item"]) == (
        "off",
        "people",
    )
    assert committed == [committed_insert_settings()] and LIMITS_MIGRATION in reads
    reads.clear()
    out = await h.handle_collection_settings_set(request(recall_per_item="off"))
    assert not out.changed and len(store.writes) == 1 and LIMITS_MIGRATION not in reads
    # The deployment's default again: '' is stored.
    out = await h.handle_collection_settings_set(request(recall_per_item=""))
    assert out.changed and store.writes[-1]["recall_per_item"] == ""


def test_mcp_refuses_a_per_item_limit() -> None:
    op = {op.name: op for op in ALL_OPERATIONS}["collection.settings_set"]
    assert op.person_fields is not None
    sent = request(recall_per_item="off", bulk_per_item="any")
    assert op.person_fields(sent) == ("recall_per_item", "bulk_per_item")


@pytest.fixture
def label_settings(store: Store, monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], bool]:
    """The org's stored `label_person_writes` by (org, namespace), which `put_settings`
    writes under the account lock once every live build reads label settings."""
    from server.auth import namespace_labels
    from server.core import label_scope
    from server.identity.app import label_settings as settings_app

    held: dict[tuple[str, str], bool] = {}

    async def stored_settings(org: str, ns: str) -> namespace_labels.NamespaceLabelFacts:
        return namespace_labels.NamespaceLabelFacts(label_person_writes=held.get((org, ns), False))

    async def put_settings(
        org: str, ns: str, new: namespace_labels.NamespaceLabelFacts, *, set_by: str = ""
    ) -> None:
        assert store.held
        held[(org, ns)] = new.label_person_writes

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration in (
            namespace_lifecycle.LIFECYCLE_MIGRATION,
            label_scope.LABEL_READER_MIGRATION,
        )

    async def emit(event: str, **kw: Any) -> str:
        return ""

    monkeypatch.setattr(namespace_labels, "stored_settings", stored_settings)
    monkeypatch.setattr(namespace_labels, "put_settings", put_settings)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(settings_app.audit, "emit", emit)
    return held


async def test_people_s_writes_are_labelled_by_the_collection_s_name(
    store: Store, label_settings: dict[tuple[str, str], bool]
) -> None:
    """Fails when the call stores `label_person_writes` anywhere but the label settings of
    the collection's name, which the write-label path reads for a write into it
    (`labels._evidence`), writes the directory row for it, or says nothing changed."""
    out = await h.handle_collection_settings_set(request(label_person_writes=True))
    assert label_settings == {("o", "col-a"): True}
    assert out.changed and out.label_person_writes is True
    assert store.writes == []
    again = await h.handle_collection_settings_set(request(label_person_writes=True))
    assert not again.changed and again.label_person_writes is True
    off = await h.handle_collection_settings_set(request(label_person_writes=False))
    assert off.changed and label_settings == {("o", "col-a"): False}


async def test_a_dry_run_stores_no_label_setting(
    store: Store, label_settings: dict[tuple[str, str], bool]
) -> None:
    out = await h.handle_collection_settings_set(request(label_person_writes=True, dry_run=True))
    assert out.label_person_writes is True and not out.changed
    assert label_settings == {} and store.writes == []


def test_mcp_refuses_label_person_writes_on_a_collection() -> None:
    op = {op.name: op for op in ALL_OPERATIONS}["collection.settings_set"]
    assert op.person_fields is not None
    assert op.person_fields(request(label_person_writes=False)) == ("label_person_writes",)
    assert op.person_fields(request(archived_on=ON)) == ()
