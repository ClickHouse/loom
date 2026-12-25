"""Open decisions whose owner left: the statement that counts a set of owners' open
decisions, the directory read that names the people who left, the worklist kind that
lists them and the gauge its alert reads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import scim
from server.memory.app import decision_cascade
from server.memory.app import decision_owners as app
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG, OWNER_TAG
from server.memory.domain.worklist import DECISION_OWNER_INACTIVE, Caller
from server.memory.store import decision_owners as store
from server.memory.store.records import DecisionRecord
from server.observability import metrics_gauges
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
ANN = ("person:ann-1", "person:ann-2")
BO = ("person:bo",)


@pytest.fixture(autouse=True)
def _no_kept_directory() -> Iterator[None]:
    """Each test reads the directory afresh."""
    app._inactive.clear()
    yield
    app._inactive.clear()


def _owner(key: str) -> str:
    return f"{OWNER_TAG}{key}"


def _row(
    key: str,
    tags: list[str],
    *,
    said: str | None = "2026-01-03 00:00:00",
    status: str = "active",
    memory_type: str = "decision",
    namespace: str = "n",
    org: str = "o",
    version: int = 1,
    tombstoned: bool = False,
    expires: str | None = None,
) -> str:
    def at(value: str | None) -> str:
        return "NULL" if value is None else f"toDateTime('{value}')"

    return (
        f"('{org}', '{namespace}', 'bot', '-', '-', '{key}', '{memory_type}', 'v', {version},"
        f" '{status}', {tags!r}, {at(said)}, toDateTime('2026-01-05 00:00:00'),"
        f" {at(expires)}, {at('2026-01-04 00:00:00' if tombstoned else None)})"
    )


ROWS = [
    _row("open-1", [_owner(ANN[0])]),
    # Both of one person's keys on one decision: the person counts it once.
    _row("open-2", [_owner(ANN[0]), _owner(ANN[1])], said="2026-01-01 00:00:00"),
    # No said time: the write time is the decision's.
    _row("open-bo", [_owner(BO[0])], said=None),
    _row("superseded", [_owner(ANN[0])], status="superseded"),
    _row("rejected", [_owner(ANN[0])], status="rejected"),
    _row("deleted", [_owner(ANN[0])], tombstoned=True),
    _row("known", [_owner(ANN[0]), OUTCOME_KNOWN_TAG]),
    _row("expired", [_owner(ANN[0])], expires="2026-01-10 00:00:00"),
    _row("a-fact", [_owner(ANN[0])], memory_type="fact"),
    # The newest version names another owner: the one it replaced is not counted.
    _row("reassigned", [_owner(ANN[0])], version=1),
    _row("reassigned", [_owner("person:cy")], version=2),
    _row("elsewhere", [_owner(ANN[1])], namespace="m", said="2026-01-02 00:00:00"),
    _row("derived", [_owner(ANN[0])], namespace="n~derived"),
    _row("other-org", [_owner(ANN[0])], org="p"),
    _row("someone-else", [_owner("person:cy")]),
]
INSERT = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, version, status, tags, valid_at, created_at, expires_at,"
    " tombstoned_at) VALUES " + ", ".join(ROWS)
)
OWNERS = {**{_owner(k): 1 for k in ANN}, _owner(BO[0]): 2}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_only_open_decisions_count_once_per_person_in_the_namespace_or_the_org() -> None:
    """Fails when a decision that is no longer open counts (replaced, rejected, deleted,
    with a known outcome, expired, not a decision, or owned by a tag its newest version
    dropped), when a person holding two keys counts one decision twice, or when another
    namespace, an internal one or another org counts."""
    ch = LocalCH(ddl("memory"), INSERT)
    counted = await store.count_by_owner("o", "n", OWNERS, ch=ch)  # type: ignore[arg-type]
    assert [tuple(c) for c in counted] == [
        (1, 2, "2026-01-01 00:00:00", "open-2"),
        (2, 1, "2026-01-05 00:00:00", "open-bo"),
    ]
    whole = await store.count_by_owner("o", None, OWNERS, ch=ch)  # type: ignore[arg-type]
    assert [(c.person, c.open) for c in whole] == [(1, 3), (2, 1)]


async def test_no_owner_reads_nothing() -> None:
    class _Refused:
        async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            raise AssertionError("no statement for no owner")

    assert await store.count_by_owner("o", "n", {}, ch=_Refused()) == []  # type: ignore[arg-type]


def test_the_predicate_names_every_condition_of_an_open_decision() -> None:
    sql = store.open_owned_sql()
    for part in (
        "memory_type = 'decision'",
        "tombstoned_at IS NULL",
        "status IN ('active', 'conflicted')",
        "expires_at > now()",
        f"NOT has(tags, '{OUTCOME_KNOWN_TAG}')",
        "hasAny(tags, {owner_tags:Array(String)})",
    ):
        assert part in sql


class _Directory:
    """The deactivated users SCIM answers and the person keys each email resolves to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.users: list[tuple[str, datetime]] = []
        self.keys: dict[str, tuple[str, ...]] = {}
        self.reads: list[int] = []
        self.error: Exception | None = None
        monkeypatch.setattr(app.scim, "inactive", self.inactive)
        monkeypatch.setattr(app, "person_keys", self.person_keys)

    async def inactive(self, org: str, limit: int) -> list[tuple[str, datetime]]:
        assert org == "o"
        self.reads.append(limit)
        if self.error is not None:
            raise self.error
        return self.users[:limit]

    async def person_keys(self, org: str, value: str) -> tuple[str, ...]:
        return self.keys.get(value, ())


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> _Directory:
    return _Directory(monkeypatch)


async def test_the_people_who_left_are_those_with_person_keys_read_once(
    directory: _Directory,
) -> None:
    """Fails when a deactivated account with no person key is kept, when one person's
    keys are numbered as two people, or when a second read within the refresh asks the
    directory again."""
    left = NOW - timedelta(days=20)
    directory.users = [
        ("ann@example.com", left),
        ("gone@example.com", left),
        ("bo@example.com", NOW),
    ]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    found = await app.inactive_keys("o")
    assert found == app.InactiveOwners(
        (app.Inactive(ANN, left), app.Inactive(BO, NOW)), capped=False
    )
    assert found.owner_tags() == OWNERS
    assert await app.inactive_keys("o") is found
    assert directory.reads == [app.INACTIVE_MAX + 1]


async def test_past_one_reads_bound_the_people_are_capped(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    monkeypatch.setattr(app, "INACTIVE_MAX", 1)
    directory.users = [("ann@example.com", NOW), ("bo@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    found = await app.inactive_keys("o")
    assert (found.people, found.capped) == ((app.Inactive(ANN, NOW),), True)


async def test_a_directory_read_that_fails_raises_and_is_never_kept(directory: _Directory) -> None:
    """Fails when a failed read answers that nobody left, or is kept so the next read
    within the refresh does not ask again."""
    directory.error = RuntimeError("directory down")
    with pytest.raises(RuntimeError):
        await app.inactive_keys("o")
    directory.error = None
    directory.users = [("ann@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN}
    assert (await app.inactive_keys("o")).people == (app.Inactive(ANN, NOW),)
    assert len(directory.reads) == 2


def _record(key: str, owner: str | None) -> DecisionRecord:
    record: dict[str, Any] = {"decision": "Ship the import tool"}
    if owner is not None:
        record |= {
            "owner": owner,
            "owner_ref": json.dumps({"group": "", "keys": list(ANN), "name": owner}),
        }
    return DecisionRecord(key, json.dumps(record), NOW, False, "r-1", ("bot", "-", "-"))


async def test_the_lister_names_each_person_by_the_owner_their_oldest_decision_quotes(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when the entries are not one per person, oldest first, with the count and
    the oldest decision's said time, when a person whose decision quotes no owner has no
    label, or when the total is cut to the limit."""
    directory.users = [("ann@example.com", NOW), ("bo@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    asked: list[tuple[str, str | None, dict[str, int]]] = []
    said = datetime(2026, 1, 1, tzinfo=UTC)

    async def counted(org: str, namespace: str | None, owners: Any) -> list[store.OwnerCount]:
        asked.append((org, namespace, dict(owners)))
        return [
            store.OwnerCount(1, 3, said, "decision:ship"),
            store.OwnerCount(2, 1, said + timedelta(days=1), "decision:hire"),
        ]

    async def records(org: str, namespace: str, keys: list[str]) -> list[DecisionRecord]:
        assert (org, namespace) == ("o", "n")
        return [_record("decision:ship", "Ann Lee"), _record("decision:hire", None)][: len(keys)]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app, "active_decision_records", records)
    total, capped, entries = await app.owners_inactive("o", "n", 5, Caller("writer", "ann"))
    assert (total, capped) == (2, False)
    assert asked == [("o", "n", OWNERS)]
    assert [(e.kind, e.label, e.open_count, e.waiting_since, e.state) for e in entries] == [
        (DECISION_OWNER_INACTIVE, "Ann Lee", 3, said.replace(tzinfo=None), "open"),
        (DECISION_OWNER_INACTIVE, app.UNNAMED, 1, datetime(2026, 1, 2), "open"),
    ]
    total, _, entries = await app.owners_inactive("o", "n", 1, Caller("writer", "ann"))
    assert (total, [e.label for e in entries]) == (2, ["Ann Lee"])


async def test_the_gauge_counts_the_decisions_of_people_who_left_past_the_alert_days(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when a person who left within the alert days counts, when the read is not
    org-wide, or when the gauge sums the orgs wrong."""
    days = settings.memory_decision_owner_inactive_alert_days
    directory.users = [
        ("ann@example.com", NOW - timedelta(days=days)),
        ("bo@example.com", NOW - timedelta(days=days - 1)),
    ]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    namespaces: list[str | None] = []

    async def counted(org: str, namespace: str | None, owners: Any) -> list[store.OwnerCount]:
        namespaces.append(namespace)
        return [store.OwnerCount(1, 3, NOW, "a"), store.OwnerCount(2, 4, NOW, "b")]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    assert await app.aged_open("o", NOW) == 3
    assert namespaces == [None]
    published: list[int] = []
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    monkeypatch.setattr(metrics_gauges, "set_owners_inactive", published.append)
    await app.publish_aged(["o", "o"])
    assert published == [6]


async def test_nobody_who_left_long_enough_reads_no_decision(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    directory.users = [("ann@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN}

    async def counted(*_: Any) -> list[store.OwnerCount]:
        raise AssertionError("no decision read when nobody left long enough")

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    assert await app.aged_open("o", NOW) == 0


async def test_a_failed_directory_read_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    directory.error = RuntimeError("directory down")
    published: list[int] = []
    monkeypatch.setattr(metrics_gauges, "set_owners_inactive", published.append)
    with pytest.raises(RuntimeError):
        await app.publish_aged(["o"])
    assert published == []


async def test_a_gauge_that_fails_is_noted_and_never_fails_the_cascades_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[str] = []
    asked: list[list[str]] = []

    async def failing(orgs: list[str]) -> None:
        asked.append(orgs)
        raise RuntimeError("directory down")

    monkeypatch.setattr(decision_cascade.decision_owners, "publish_aged", failing)
    monkeypatch.setattr(
        decision_cascade.pass_context, "note_failure", lambda e, what="": noted.append(what)
    )
    await decision_cascade._owners_gauge({"p", "o"})
    assert (asked, noted) == ([["o", "p"]], ["owners_inactive"])


def test_the_clickhouse_directory_read_keeps_deactivated_users_with_an_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read keeps an active user or one with no email, or orders the
    most recently changed anywhere but first."""
    calls: list[tuple[str, dict[str, Any]]] = []
    changed = datetime(2026, 5, 1, 9)

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            calls.append((sql, params))
            return [{"email": "ann@example.com", "updated_at": changed}]

    monkeypatch.setattr(scim.pg, "enabled", lambda: False)
    monkeypatch.setattr(scim, "get_client", lambda: _CH())
    assert asyncio.run(scim.inactive("o", 7)) == [("ann@example.com", changed.replace(tzinfo=UTC))]
    ((sql, params),) = calls
    assert "WHERE active = 0 AND email != ''" in sql
    assert "ORDER BY updated_at DESC, id LIMIT {limit:UInt32}" in sql
    assert params == {"limit": 7}
