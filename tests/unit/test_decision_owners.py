"""Open decisions whose owner left: the statement that counts a set of owners' open
decisions, the directory read that names the people who left, the worklist kind that
lists them and the gauge its alert reads."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import scim
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.request_work import RequestWork, bind
from server.memory.app import decision_cascade
from server.memory.app import decision_owners as app
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG, OWNER_TAG
from server.memory.domain.person_identity import PersonIdentity
from server.memory.domain.worklist import DECISION_OWNER_INACTIVE, Caller
from server.memory.store import decision_owners as store
from server.memory.store.records import DecisionRecord
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, KeptCH, LocalCH, ddl

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
ANN = ("person:ann-1", "person:ann-2")
BO = ("person:bo",)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
BOT = ("bot", "-", "-")


def _owner(key: str) -> str:
    return f"{OWNER_TAG}{key}"


def _id(key: str, agent: str = "bot") -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{agent}/{key}"))


def _row(
    key: str,
    tags: list[str],
    *,
    said: str | None = "2026-01-03 00:00:00",
    status: str = "active",
    memory_type: str = "decision",
    namespace: str = "n",
    org: str = "o",
    agent: str = "bot",
    user: str = "-",
    session: str = "-",
    version: int = 1,
    tombstoned: bool = False,
    expires: str | None = None,
    valid_to: str | None = None,
    label_set: int = 0,
    source_class: str = "asserted",
    sensitivity: str = "",
) -> str:
    def at(value: str | None) -> str:
        return "NULL" if value is None else f"toDateTime('{value}')"

    return (
        f"('{org}', '{namespace}', '{agent}', '{user}', '{session}', '{key}', '{_id(key, agent)}',"
        f" '{memory_type}', 'v', {version}, '{status}', {tags!r}, {at(said)}, {at(valid_to)},"
        f" toDateTime('2026-01-05 00:00:00'), {at(expires)},"
        f" {at('2026-01-04 00:00:00' if tombstoned else None)}, {label_set}, '{source_class}',"
        f" '{sensitivity}')"
    )


def _insert(rows: list[str]) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, tags, valid_at, valid_to,"
        " created_at, expires_at, tombstoned_at, label_set_id, source_class, sensitivity)"
        " VALUES " + ", ".join(rows)
    )


ROWS = [
    _row("open-1", [_owner(ANN[0])]),
    # Both of one person's keys on one decision: the person counts it once. A copy wrote
    # this row, the oldest of the person's.
    _row(
        "open-2",
        [_owner(ANN[0]), _owner(ANN[1])],
        said="2026-01-01 00:00:00",
        user="u-1",
        session="s-1",
        source_class="external",
    ),
    # No said time: the write time is the decision's.
    _row("open-bo", [_owner(BO[0])], said=None, source_class="imported"),
    _row("superseded", [_owner(ANN[0])], status="superseded"),
    _row("rejected", [_owner(ANN[0])], status="rejected"),
    # Served, but waiting on its conflict: the review queue lists no conflicted decision.
    _row("conflicted", [_owner(ANN[0])], status="conflicted"),
    _row("deleted", [_owner(ANN[0])], tombstoned=True),
    _row("known", [_owner(ANN[0]), OUTCOME_KNOWN_TAG]),
    _row("expired", [_owner(ANN[0])], expires="2026-01-10 00:00:00"),
    # A writer closed its stated validity: every read leaves it out.
    _row("closed", [_owner(ANN[0])], valid_to="2026-01-10 00:00:00"),
    _row("a-fact", [_owner(ANN[0])], memory_type="fact"),
    # The newest version names another owner: the one it replaced is not counted.
    _row("reassigned", [_owner(ANN[0])], version=1),
    _row("reassigned", [_owner("person:cy")], version=2),
    # Another writer records the same key with another owner: its row is its own, and the
    # row it restates still names Ann.
    _row("restated", [_owner(ANN[0])], said="2026-01-02 00:00:00"),
    _row("restated", [_owner("person:cy")], agent="recorder", said="2026-01-02 00:00:00"),
    _row("elsewhere", [_owner(ANN[1])], namespace="m", said="2026-01-02 00:00:00"),
    # Rows of the namespace's derived shadow under a label set the request reads, one of
    # them for the writer and key of a row of the namespace: decision.review corrects no
    # decision stored there, so neither counts.
    _row("derived", [_owner(ANN[0])], namespace="n~derived", label_set=7),
    _row("open-1", [_owner(ANN[0])], namespace="n~derived", label_set=7),
    _row("other-org", [_owner(ANN[0])], org="p"),
    _row("someone-else", [_owner("person:cy")]),
    # Said before every other decision of the person: counted, it would name the entry.
    _row("high", [_owner(ANN[0])], said="2025-12-01 00:00:00", sensitivity="high"),
    _row("medium", [_owner(BO[0])], said="2026-01-06 00:00:00", sensitivity="medium"),
]
OWNERS = {**{_owner(k): 1 for k in ANN}, _owner(BO[0]): 2}


@needs_clickhouse
async def test_only_open_decisions_count_once_per_person_in_the_namespace_or_the_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision that is not open counts (replaced, rejected, conflicted,
    deleted, with a known outcome, expired, past its stated validity, not a decision, or
    owned by a tag its newest version dropped), when a `high` decision counts or names the
    oldest in a read that takes none, or is left out of one that takes them, when one of
    another sensitivity does not count, when a person holding two keys counts one
    decision twice, when a same-key row of another writer clears the row it restates,
    when the oldest decision is not named by its key, id, whole writer and the class its
    row stores, when another namespace counts in the namespace's read, when a row of its
    derived shadow counts, though the request reads it, or when the org's read does not
    count each namespace apart or counts an internal namespace or another org."""

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=targets, shadows={"n~derived": (7,)} if targets else {})

    monkeypatch.setattr(label_scope, "scope", scope)
    ch = LocalCH(ddl("memory"), _insert(ROWS))
    counted = await store.count_by_owner("o", "n", OWNERS, with_high=False, ch=ch)  # type: ignore[arg-type]
    assert [tuple(c) for c in counted] == [
        (
            "n",
            1,
            3,
            "2026-01-01 00:00:00",
            "open-2",
            _id("open-2"),
            ("bot", "u-1", "s-1"),
            "external",
        ),
        ("n", 2, 2, "2026-01-05 00:00:00", "open-bo", _id("open-bo"), BOT, "imported"),
    ]
    whole = await store.count_by_owner("o", None, OWNERS, with_high=False, ch=ch)  # type: ignore[arg-type]
    assert [(c.namespace, c.person, c.open) for c in whole] == [
        ("n", 1, 3),
        ("m", 1, 1),
        ("n", 2, 2),
    ]
    # The read that names no owner counts the `high` decision, the oldest of its person.
    every = await store.count_by_owner("o", None, OWNERS, with_high=True, ch=ch)  # type: ignore[arg-type]
    assert [(c.namespace, c.person, c.open, c.oldest_key) for c in every] == [
        ("n", 1, 4, "high"),
        ("m", 1, 1, "elsewhere"),
        ("n", 2, 2, "open-bo"),
    ]


def test_the_one_predicate_takes_high_decisions_only_for_a_read_that_says_so() -> None:
    """Every read states whether it takes `high` decisions. Fails when the predicate of a
    read that takes none lacks the sensitivity term, with named owner tags or with any
    owner tag, or when the predicate of a read that takes them holds it."""
    tags = [_owner(ANN[0])]
    every = store.open_owned_sql({}, tags, with_high=True)
    assert "sensitivity" not in every and "hasAny(tags, " in every
    assert store.open_owned_sql({}, tags, with_high=False) == f"{every} AND sensitivity != 'high'"
    any_owner = store.open_owned_sql({}, None, with_high=True)
    assert "sensitivity" not in any_owner
    assert (
        store.open_owned_sql({}, None, with_high=False) == f"{any_owner} AND sensitivity != 'high'"
    )


@needs_clickhouse
async def test_the_owned_rows_of_a_mirror_leave_out_high_decisions_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count of a departed owner's per-item decisions reads a mirror's owned rows
    with no `high` one; the `owner_unadmitted` review kind reads them all, each saying
    whether it is `high`. Fails when the read asked to leave `high` decisions out returns
    one, when the plain read loses it, or when a row is named `high` that is not, or the
    `high` one is not."""

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "scope", scope)
    ann = [_owner(ANN[0])]
    rows = [
        _row("plain", ann),
        _row("secret", ann, sensitivity="high"),
        _row("medium", ann, sensitivity="medium"),
    ]
    ch: Any = LocalCH(ddl("memory"), _insert(rows))
    every = await store.open_owned_rows("o", "n", ann, limit=10, with_high=True, ch=ch)
    kept = await store.open_owned_rows("o", "n", ann, limit=10, with_high=False, ch=ch)
    assert {r.memory_key: r.high for r in every} == {
        "plain": False,
        "secret": True,
        "medium": False,
    }
    assert {r.memory_key: r.high for r in kept} == {"plain": False, "medium": False}


@needs_clickhouse
async def test_more_owner_tags_than_one_form_field_holds_are_counted_in_one_statement(
    tmp_path: Path,
) -> None:
    """Fails when the owner tags of many people who left are bound in one parameter past
    what ClickHouse takes in a form field, or the read is cut into several statements."""
    people = [f"person:{n:04d}-{'k' * 64}" for n in range(1, 2001)]
    owners = {_owner(k): n for n, k in enumerate(people, 1)}
    ch = FieldBoundCH(tmp_path, ddl("memory"))
    await ch.execute(
        _insert(
            [
                _row("first", [_owner(people[0])], said="2026-01-01 00:00:00"),
                _row("last", [_owner(people[-1]), _owner(people[0])]),
                _row("nobody", [_owner("person:cy")]),
            ]
        )
    )
    counted = await store.count_by_owner("o", "n", owners, with_high=False, ch=ch)  # type: ignore[arg-type]
    assert [(c.person, c.open, c.oldest_key) for c in counted] == [
        (1, 2, "first"),
        (2000, 1, "last"),
    ]
    assert ch.statements == 1


async def test_no_owner_reads_nothing() -> None:
    class _Refused:
        async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            raise AssertionError("no statement for no owner")

    refused: Any = _Refused()
    assert await store.count_by_owner("o", "n", {}, with_high=False, ch=refused) == []


async def test_the_org_wide_count_reads_by_every_index_in_exact_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the org-wide count, a worker read with no caller, gives up exact mode or
    an index under `FINAL`, or when one namespace's count sends a setting."""

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=targets, shadows={})

    class _Settings:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        async def query_all(self, *_: Any, settings: Any = None) -> list[dict[str, Any]]:
            self.sent.append(settings)
            return []

    monkeypatch.setattr(label_scope, "scope", scope)
    ch = _Settings()
    await store.count_by_owner("o", None, OWNERS, with_high=True, ch=ch)  # type: ignore[arg-type]
    await store.count_by_owner("o", "n", OWNERS, with_high=False, ch=ch)  # type: ignore[arg-type]
    exact = {"use_skip_indexes_if_final": 1, "use_skip_indexes_if_final_exact_mode": 1}
    assert ch.sent == [exact, None]


class _Directory:
    """The deactivated users SCIM answers and the person keys each email resolves to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.users: list[tuple[str, datetime]] = []
        self.keys: dict[str, tuple[str, ...]] = {}
        self.reads: list[tuple[str, int]] = []  # each read's SCIM scope and bound
        self.resolved: list[tuple[str, str]] = []  # each (org, email) resolved
        self.chunks: list[int] = []  # the emails each key statement resolved
        self.error: Exception | None = None
        self.unresolvable = ""  # an email whose key statement fails
        monkeypatch.setattr(app.scim, "inactive", self.inactive)
        monkeypatch.setattr(app.person_identity, "identify_principals", self.identify_principals)

    async def inactive(self, org: str, limit: int) -> list[tuple[str, datetime]]:
        self.reads.append((org, limit))
        await asyncio.sleep(0)  # a caller that asks meanwhile joins this read
        if self.error is not None:
            raise self.error
        return self.users[:limit]

    async def identify_principals(
        self, org: str, subjects: Any, *, include_inactive: bool = False
    ) -> dict[str, PersonIdentity]:
        assert include_inactive, "a person who left is keyed by a deactivated account too"
        if self.unresolvable in subjects:
            raise RuntimeError("directory down")
        self.chunks.append(len(subjects))
        self.resolved += [(org, s) for s in subjects]
        await asyncio.sleep(0)
        return {s: PersonIdentity(self.keys.get(s, ())) for s in subjects}


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> _Directory:
    return _Directory(monkeypatch)


async def test_the_people_who_left_are_those_with_person_keys_read_once(
    directory: _Directory,
) -> None:
    """Fails when a deactivated account with no person key is kept, when one person's
    keys are numbered as two people, or when a second read within the refresh, or one
    asked while the first runs, asks the directory again."""
    left = NOW - timedelta(days=20)
    directory.users = [
        ("ann@example.com", left),
        ("gone@example.com", left),
        ("bo@example.com", NOW),
    ]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    found, beside = await asyncio.gather(app.inactive_keys("o"), app.inactive_keys("o"))
    assert found == app.InactiveOwners(
        (app.Inactive(ANN, left), app.Inactive(BO, NOW)), False, OWNERS
    )
    assert beside is found
    assert await app.inactive_keys("o") is found
    # Under ClickHouse alone, SCIM keeps the cell's users only.
    assert directory.reads == [("", app.INACTIVE_MAX + 1)]


async def test_the_orgs_of_one_scim_scope_share_its_read_and_a_refresh_resolves_new_people(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when two orgs that read the same SCIM users each read them, when one org's
    keys answer another's, when a refresh resolves again the keys of a person resolved
    within KEYS_KEPT_S, or when under Postgres an org reads another org's users."""
    directory.users = [("ann@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    await asyncio.gather(app.inactive_keys("o"), app.inactive_keys("p"))
    assert directory.reads == [("", app.INACTIVE_MAX + 1)]
    assert sorted(directory.resolved) == [("o", "ann@example.com"), ("p", "ann@example.com")]
    # The directory read and the org's people last the refresh; the keys, longer.
    app._departed.clear()
    app._inactive.clear()
    directory.users.insert(0, ("bo@example.com", NOW))
    assert [p.keys for p in (await app.inactive_keys("o")).people] == [BO, ANN]
    assert directory.resolved[2:] == [("o", "bo@example.com")]
    app._departed.clear()
    app._inactive.clear()
    monkeypatch.setattr(app.revocation.pg, "enabled", lambda: True)
    await asyncio.gather(app.inactive_keys("o"), app.inactive_keys("p"))
    assert sorted(directory.reads[2:]) == [("o", app.INACTIVE_MAX + 1), ("p", app.INACTIVE_MAX + 1)]


async def test_the_keys_are_resolved_a_chunk_to_a_statement_each_kept_once_read(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when the keys are not resolved RESOLVE_CHUNK people to a statement, or when a
    chunk that fails throws away the keys of the chunks resolved before it."""
    monkeypatch.setattr(app, "RESOLVE_CHUNK", 2)
    directory.users = [(f"p{n}@example.com", NOW) for n in range(5)]
    directory.keys = {f"p{n}@example.com": (f"person:p{n}",) for n in range(5)}
    directory.unresolvable = "p4@example.com"
    with pytest.raises(RuntimeError):
        await app.inactive_keys("o")
    assert directory.chunks == [2, 2]
    directory.unresolvable = ""
    found = await app.inactive_keys("o")
    assert [p.keys for p in found.people] == [(f"person:p{n}",) for n in range(5)]
    # The two chunks read before the failure are kept: only the last is read again.
    assert directory.chunks == [2, 2, 1]


async def test_a_read_that_outlasts_the_refresh_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when the refresh is counted from the end of the read, not its start."""
    directory.users = [("ann@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN}
    ttl = float(settings.runtime_overrides_refresh_seconds)
    # The read started longer ago than the refresh, by the module's own clock alone.
    started = SimpleNamespace(monotonic=lambda: time.monotonic() - ttl - 1)
    monkeypatch.setattr(app, "time", started)
    await app.inactive_keys("o")
    await app.inactive_keys("o")
    assert len(directory.reads) == 2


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


def _record(
    key: str,
    owner: str | None,
    writer: tuple[str, str, str] = BOT,
    source_class: str = "asserted",
    basis: str | None = "asserted",
) -> DecisionRecord:
    """The active record of `key`: its owner as its writer sent it (`asserted`), or known
    by `basis`, None for a record that stores no basis."""
    record: dict[str, Any] = {"decision": "Ship the import tool"}
    if owner is not None:
        record |= {
            "owner": owner,
            "owner_ref": json.dumps({"group": "", "keys": list(ANN), "name": owner}),
        }
        if basis is not None:
            record["owner_basis"] = basis
    return DecisionRecord(
        key, json.dumps(record), NOW, False, "r-1", writer, source_class=source_class
    )


async def test_the_lister_names_each_person_by_the_owner_their_oldest_decision_quotes(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when the entries are not one per person, oldest first, with the count, the
    oldest decision's said time, key, writer and id, when a person whose decision quotes
    no owner has no label, when the total is cut to the limit, or when the count takes
    `high` decisions, whose owner and key an entry would name."""
    directory.users = [("ann@example.com", NOW), ("bo@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    asked: list[tuple[str, str | None, dict[str, int], bool]] = []
    said = datetime(2026, 1, 1, tzinfo=UTC)

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        asked.append((org, namespace, dict(owners), with_high))
        return [
            store.OwnerCount("n", 1, 3, said, "decision:ship", "m-1", BOT, "asserted"),
            store.OwnerCount(
                "n",
                2,
                1,
                said + timedelta(days=1),
                "decision:hire",
                "m-2",
                ("rec", "-", "-"),
                "asserted",
            ),
        ]

    async def records(org: str, namespace: str, keys: list[str]) -> list[DecisionRecord]:
        assert (org, namespace) == ("o", "n")
        kept = [
            _record("decision:ship", "Ann Lee"),
            _record("decision:hire", None, ("rec", "-", "-")),
        ]
        return [r for r in kept if r.memory_key in keys]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app, "active_decision_records", records)
    total, capped, entries = await app.owners_inactive("o", "n", 5, Caller("writer", "ann"))
    assert (total, capped) == (2, False)
    assert asked == [("o", "n", OWNERS, False)]
    assert [
        (e.kind, e.label, e.open_count, e.waiting_since, e.state, e.target_key, e.agent, e.ref)
        for e in entries
    ] == [
        (
            DECISION_OWNER_INACTIVE,
            "Ann Lee",
            3,
            said.replace(tzinfo=None),
            "open",
            "decision:ship",
            "bot",
            "m-1",
        ),
        (
            DECISION_OWNER_INACTIVE,
            app.UNNAMED,
            1,
            datetime(2026, 1, 2),
            "open",
            "decision:hire",
            "rec",
            "m-2",
        ),
    ]
    total, _, entries = await app.owners_inactive("o", "n", 1, Caller("writer", "ann"))
    assert (total, [e.label for e in entries]) == (2, ["Ann Lee"])


async def test_each_label_is_the_owner_the_oldest_decisions_own_writer_quotes(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when an entry's label is read from another writer's record of the oldest
    decision's key, which may name another owner, or when two people whose oldest decisions
    share a key are given one label."""
    directory.users = [("ann@example.com", NOW), ("bo@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    recorder = ("recorder", "u-1", "s-1")

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        return [
            store.OwnerCount("n", 1, 1, NOW, "decision:ship", "m-1", BOT, "asserted"),
            store.OwnerCount("n", 2, 1, NOW, "decision:ship", "m-2", recorder, "asserted"),
        ]

    async def records(org: str, namespace: str, keys: list[str]) -> list[DecisionRecord]:
        assert keys == ["decision:ship"]
        return [
            _record("decision:ship", "Cy Park", ("recorder", "-", "-")),
            _record("decision:ship", "Bo Chen", recorder),
            _record("decision:ship", "Ann Lee"),
        ]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app, "active_decision_records", records)
    _, _, entries = await app.owners_inactive("o", "n", 5, Caller("writer", "ann"))
    assert [(e.label, e.agent, e.ref) for e in entries] == [
        ("Ann Lee", "bot", "m-1"),
        ("Bo Chen", "recorder", "m-2"),
    ]


@pytest.mark.parametrize(
    ("row_class", "record_class", "basis", "named"),
    [
        ("external", "external", "asserted", "external"),
        ("imported", "imported", "asserted", "imported"),
        # A write in Loom replaced the row: the record a copy wrote stays copied.
        ("asserted", "external", "asserted", "external"),
        ("asserted", "imported", "asserted", "imported"),
        # A record that stores no class is read by its writer's row, and a row that stores
        # none either as copied.
        ("imported", "", "asserted", "imported"),
        ("", "", "asserted", "imported"),
        ("asserted", "", "asserted", None),
        ("asserted", "asserted", "reviewed", None),
        ("extracted", "derived", "asserted", None),
        # An owner a source named is the source's words on a decision of any class:
        # quoted from it, read from its own field, or stored with no basis.
        ("derived", "derived", "stated", "imported"),
        ("derived", "derived", "field", "imported"),
        ("asserted", "asserted", None, "imported"),
        # A copied decision names its own class, whoever named its owner.
        ("external", "external", "stated", "external"),
    ],
)
async def test_an_entry_names_the_class_the_owner_its_label_quotes_is_read_by(
    monkeypatch: pytest.MonkeyPatch,
    directory: _Directory,
    row_class: str,
    record_class: str,
    basis: str | None,
    named: str | None,
) -> None:
    """Fails when an entry whose label quotes the owner of a decision copied from outside
    Loom does not name the copied class that decision is read by, its record's and its
    writer's row's, when one whose owner a source named on a decision written in Loom
    does not name `imported`, so the fence cannot tell the label, or when one whose owner
    a writer or a person signed in gave of a decision written in Loom names a class."""
    directory.users = [("ann@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN}

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        return [store.OwnerCount("n", 1, 1, NOW, "decision:ship", "m-1", BOT, row_class)]

    async def records(org: str, namespace: str, keys: list[str]) -> list[DecisionRecord]:
        return [_record("decision:ship", "Ann Lee", source_class=record_class, basis=basis)]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app, "active_decision_records", records)
    _, _, (entry,) = await app.owners_inactive("o", "n", 5, Caller("writer", "ann"))
    assert (entry.label, entry.source_class) == ("Ann Lee", named)


async def test_an_entry_whose_label_quotes_no_owner_names_no_class(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when an entry labelled in Loom's own words names a class: one whose copied
    decision quotes no owner, and one whose decision has no active record of its writer,
    whose class is read from another writer's record of the key."""
    directory.users = [("ann@example.com", NOW), ("bo@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    recorder = ("recorder", "-", "-")

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        return [
            store.OwnerCount("n", 1, 1, NOW, "decision:ship", "m-1", BOT, "imported"),
            store.OwnerCount("n", 2, 1, NOW, "decision:hire", "m-2", BOT, "imported"),
        ]

    async def records(org: str, namespace: str, keys: list[str]) -> list[DecisionRecord]:
        return [
            _record("decision:ship", None, source_class="imported"),
            _record("decision:hire", "Cy Park", recorder, source_class="imported"),
        ]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app, "active_decision_records", records)
    _, _, entries = await app.owners_inactive("o", "n", 5, Caller("writer", "ann"))
    assert [(e.label, e.source_class) for e in entries] == [(app.UNNAMED, None)] * 2


async def test_the_lister_adds_the_mirror_decisions_the_caller_reviews_to_each_person(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when a person's per-item decisions in the collection's live mirror are not
    added to their count in the collection under the oldest decision, when a viewer is not
    listed the mirror's decisions they review, or when the caller's spellings are read for
    a collection with no live mirror."""
    from server.memory.app import decision_review_rights, decision_trust

    mirror = "acl-" + "ab" * 12
    directory.users = [("ann@example.com", NOW), ("bo@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    live = {"n": mirror}
    asked: list[tuple[str, str, bool]] = []

    async def item_mirror(org: str, collection: str) -> str:
        return live.get(collection, "")

    async def caller_ids(org: str, actor: Any) -> decision_trust.CallerIds:
        return decision_trust.CallerIds(("ann@example.com",), frozenset())

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        return [store.OwnerCount("n", 1, 2, NOW, "decision:ship", "m-1", BOT, "asserted")]

    async def inactive_owned(
        org: str, collection: str, ns: str, owners: Any, *, writes: bool, **kw: Any
    ) -> tuple[list[store.OwnerCount], bool]:
        asked.append((collection, ns, writes))
        earlier = NOW - timedelta(days=1)
        return [
            store.OwnerCount(ns, 1, 3, earlier, "decision:hire", "m-7", BOT, "derived"),
            store.OwnerCount(ns, 2, 1, NOW, "decision:pay", "m-8", BOT, "derived"),
        ], writes

    async def records(org: str, namespace: str, keys: list[str]) -> list[DecisionRecord]:
        kept = {"decision:ship": "Ann Lee", "decision:hire": "Ann L.", "decision:pay": "Bo"}
        return [_record(k, kept[k]) for k in keys]

    monkeypatch.setattr(app.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_trust, "caller_ids", caller_ids)
    monkeypatch.setattr(decision_review_rights, "inactive_owned", inactive_owned)
    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app, "active_decision_records", records)
    total, capped, entries = await app.owners_inactive("o", "n", 5, Caller("writer", "ann"))
    assert asked == [("n", mirror, True)]
    assert total == 2 and capped  # the mirror's read stopped at its bound: counts are floors
    assert [(e.label, e.open_count, e.ref) for e in entries] == [
        ("Ann L.", 5, "m-7"),
        ("Bo", 1, "m-8"),
    ]
    _, capped, entries = await app.owners_inactive("o", "n", 5, Caller("viewer", "ann"))
    assert asked[-1] == ("n", mirror, False) and not capped
    assert [(e.label, e.open_count) for e in entries] == [("Ann L.", 3), ("Bo", 1)]

    async def unread(org: str, actor: Any) -> decision_trust.CallerIds:
        raise AssertionError("no spellings for a collection with no live mirror")

    live.clear()
    monkeypatch.setattr(decision_trust, "caller_ids", unread)
    total, _, entries = await app.owners_inactive("o", "n", 5, Caller("writer", "ann"))
    assert (total, [e.open_count for e in entries]) == (1, [2])


async def test_a_capped_mirror_read_that_counts_none_for_the_caller_is_no_floor(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when a mirror read that stopped at its bound and counted no decision the
    caller reviews marks the kind `capped`: a viewer whose item lists refuse every row it
    read would learn that more than the bound of departed owners' decisions are open, and
    a writer's exact count of the collection's own decisions would read as a floor."""
    from server.memory.app import decision_review_rights, decision_trust

    directory.users = [("ann@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN}

    async def item_mirror(org: str, collection: str) -> str:
        return "acl-" + "ab" * 12

    async def caller_ids(org: str, actor: Any) -> decision_trust.CallerIds:
        return decision_trust.CallerIds(("cy@example.com",), frozenset())

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        return [store.OwnerCount("n", 1, 2, NOW, "decision:ship", "m-1", BOT, "asserted")]

    async def inactive_owned(*args: Any, **kw: Any) -> tuple[list[store.OwnerCount], bool]:
        return [], True  # the read stopped at its bound and the caller reviews none of it

    async def records(org: str, namespace: str, keys: list[str]) -> list[DecisionRecord]:
        return [_record(k, "Ann Lee") for k in keys]

    monkeypatch.setattr(app.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_trust, "caller_ids", caller_ids)
    monkeypatch.setattr(decision_review_rights, "inactive_owned", inactive_owned)
    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app, "active_decision_records", records)
    assert await app.owners_inactive("o", "n", 5, Caller("viewer", "cy")) == (0, False, [])
    total, capped, (entry,) = await app.owners_inactive("o", "n", 5, Caller("writer", "cy"))
    assert (total, capped, entry.open_count) == (1, False, 2)


@pytest.mark.parametrize(
    ("role", "left", "withheld"),
    [("writer", True, True), ("writer", False, False), ("viewer", True, False)],
)
async def test_a_writers_count_by_the_owners_who_left_withholds_its_store_parts(
    monkeypatch: pytest.MonkeyPatch,
    directory: _Directory,
    role: str,
    left: bool,
    withheld: bool,
) -> None:
    """A call that counts by the tags of the owners who left reports no store figures.
    Fails when such a call answers the statements counted or the bytes read in
    `Server-Timing`, or when one that counts no decision by those tags (nobody who left,
    a reader below writer) withholds them."""
    if left:
        directory.users = [("ann@example.com", NOW)]
        directory.keys = {"ann@example.com": ANN}

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        return []

    async def item_mirror(org: str, collection: str) -> str:
        return ""

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    monkeypatch.setattr(app.decision_mirror, "item_mirror", item_mirror)
    bag = RequestWork()
    with bind(bag):
        assert await app.owners_inactive("o", "n", 5, Caller(role, "ann")) == (0, False, [])
    assert bag.store_parts_withheld is withheld


def _directory_orgs(monkeypatch: pytest.MonkeyPatch, *orgs: str) -> None:
    """The namespace directory holds `orgs`."""

    async def listed() -> list[str]:
        return list(orgs)

    monkeypatch.setattr(app.store, "directory_orgs", listed)


async def test_the_gauge_reads_the_directory_orgs_a_pass_may_take(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org the registry refuses (suspended or being deleted) is counted."""
    _directory_orgs(monkeypatch, "o", "p", "q")
    assert await app.gauge_orgs(["p"]) == ["o", "q"]


@needs_clickhouse
async def test_the_directory_orgs_are_each_org_once_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store.pg, "enabled", lambda: False)
    rows = ", ".join(
        f"('{org}', '{ns}', 'ann')" for org, ns in [("p", "a"), ("o", "a"), ("o", "b")]
    )
    ch = LocalCH(
        ddl("namespaces"),
        f"INSERT INTO loom.namespaces (org, namespace, owner_email) VALUES {rows}",
    )
    assert await store.directory_orgs(ch=ch) == ["o", "p"]  # type: ignore[arg-type]


async def test_the_gauge_counts_the_decisions_of_people_who_left_past_the_alert_days(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a person who left within the alert days counts or has their tags bound,
    when the read is not org-wide, when the namespaces are not counted apart, when the
    count, which names no owner, leaves out `high` decisions, when the gauge sums the
    orgs wrong, or when its log line does not name where the decisions wait, the most
    first, within its bound."""
    days = settings.memory_decision_owner_inactive_alert_days
    directory.users = [
        ("ann@example.com", NOW - timedelta(days=days)),
        ("bo@example.com", NOW - timedelta(days=days - 1)),
    ]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}
    asked: list[tuple[str | None, dict[str, int], bool]] = []

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        asked.append((namespace, dict(owners), with_high))
        return [
            store.OwnerCount("n", 1, 3, NOW, "a", "m-1", BOT, "asserted"),
            store.OwnerCount("m", 1, 2, NOW, "b", "m-2", BOT, "asserted"),
        ]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    assert await app.aged_open("o", NOW) == ({"n": 3, "m": 2}, False)
    assert asked == [(None, {_owner(k): 1 for k in ANN}, True)]
    published: list[int] = []
    _directory_orgs(monkeypatch, "o", "p")
    monkeypatch.setattr(decision_cascade, "utc_now", lambda: NOW)
    monkeypatch.setattr(decision_cascade, "OWNERS_LOGGED", 3)
    monkeypatch.setattr(metrics_gauges, "set_decision_owners_inactive", published.append)
    with caplog.at_level(logging.INFO, logger=decision_cascade.log.name):
        await decision_cascade._owners_gauge([], {}, math.inf)
    assert published == [10]
    assert caplog.messages[-1].endswith(": o/n 3, p/n 3, o/m 2 and 1 more")


async def test_nobody_who_left_long_enough_reads_no_decision(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    directory.users = [("ann@example.com", NOW)]
    directory.keys = {"ann@example.com": ANN}

    async def counted(*_: Any, **__: Any) -> list[store.OwnerCount]:
        raise AssertionError("no decision read when nobody left long enough")

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    assert await app.aged_open("o", NOW) == ({}, False)


async def test_a_gauge_read_that_fails_is_noted_and_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when a directory read that failed publishes a count, is not noted, or fails
    the pass."""
    directory.error = RuntimeError("directory down")
    published: list[int] = []
    _directory_orgs(monkeypatch, "o")
    monkeypatch.setattr(metrics_gauges, "set_decision_owners_inactive", published.append)
    with pass_context.ensure_pass(decision_cascade.WORKER) as ctx:
        await decision_cascade._owners_gauge([], {}, math.inf)
    assert ([f[0] for f in ctx.failures], published, ctx.public_counts) == (
        ["owners_inactive"],
        [],
        {},
    )


async def test_a_capped_directory_counts_a_floor_that_is_published_and_no_failure(
    monkeypatch: pytest.MonkeyPatch, directory: _Directory
) -> None:
    """Fails when a directory read that left people out (those who left longest ago), a
    state that lasts, publishes nothing, is noted as a failed leg, or is not counted on
    the pass, or when the floor leaves out the decisions of the people it read."""
    monkeypatch.setattr(app, "INACTIVE_MAX", 1)
    directory.users = [
        ("ann@example.com", NOW - timedelta(days=30)),
        ("bo@example.com", NOW - timedelta(days=99)),
    ]
    directory.keys = {"ann@example.com": ANN, "bo@example.com": BO}

    async def counted(
        org: str, namespace: str | None, owners: Any, *, with_high: bool
    ) -> list[store.OwnerCount]:
        assert owners == {_owner(k): 1 for k in ANN}
        return [store.OwnerCount("n", 1, 2, NOW, "a", "m-1", BOT, "asserted")]

    monkeypatch.setattr(app.store, "count_by_owner", counted)
    assert await app.aged_open("o", NOW) == ({"n": 2}, True)
    published: list[int] = []
    _directory_orgs(monkeypatch, "o")
    monkeypatch.setattr(metrics_gauges, "set_decision_owners_inactive", published.append)
    with pass_context.ensure_pass(decision_cascade.WORKER) as ctx:
        await decision_cascade._owners_gauge([], {}, math.inf)
    assert (ctx.failures, published, ctx.public_counts) == (
        [],
        [2],
        {"owners_capped_orgs": 1, "owners_unread_orgs": 0},
    )


@needs_clickhouse
async def test_the_clickhouse_directory_read_keeps_deactivated_users_with_an_email(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the read keeps an active user, one with no email or one reactivated
    since, leaves out a deleted one, or orders the most recently changed anywhere but
    first."""
    kept = KeptCH(tmp_path, ddl("scim_users"))
    changed = datetime(2026, 5, 1, 9, tzinfo=UTC)
    for uid, email, active, deleted, hours, version in (
        ("ann", "ann@example.com", 0, 0, 1, 1),
        ("eve", "eve@example.com", 0, 1, 2, 1),
        ("bo", "bo@example.com", 1, 0, 3, 1),
        ("cy", "", 0, 0, 4, 1),
        ("dee", "dee@example.com", 0, 0, 5, 1),
        ("dee", "dee@example.com", 1, 0, 6, 2),
    ):
        at = (changed + timedelta(hours=hours)).replace(tzinfo=None)
        row = {"id": uid, "email": email, "active": active, "deleted": deleted}
        await kept.insert("loom.scim_users", [{**row, "updated_at": at, "version": version}])
    monkeypatch.setattr(scim.pg, "enabled", lambda: False)
    monkeypatch.setattr(scim, "get_client", lambda: kept)
    assert await scim.inactive("o", 7) == [
        ("eve@example.com", changed + timedelta(hours=2)),
        ("ann@example.com", changed + timedelta(hours=1)),
    ]
    assert await scim.inactive("o", 1) == [("eve@example.com", changed + timedelta(hours=2))]
