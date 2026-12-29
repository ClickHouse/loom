"""A user erasure writes `<erased>` in place of the person a bot's audience binding names
as accountable, on a native row's options and an assigned row's history options, under
each namespace's sources lease, and keeps the binding, which then admits nothing; then it
deletes every older version that names them. No version of the registry names the person
after it, and a second run writes nothing. A live row whose admission does not read fails
the step once the rest is erased, and under the Postgres authority the ClickHouse rows its
first boot copied are rewritten too."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator, Iterable
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from server.core import pg
from server.erasure.app import saga, saga_steps
from server.erasure.domain.scopes import ERASED
from server.erasure.store import census, mutations
from server.erasure.store import steps_knowledge_sources as version_steps
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import audience_admission as admission
from server.knowledge.domain.assigned_source import with_audience_admission
from server.knowledge.domain.audience_admission import AUDIENCE_ADMISSION, Binding, Enrolment
from server.knowledge.domain.sources import accountable_forgotten, json_object
from server.knowledge.store import pg_sources
from server.knowledge.store import sources as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_source_options_reads_as import _assigned, _native, _round_trip

ANN, BO = "ann", "bo"
ENG = Binding("group:eng", "C0ENG", False, ANN)
OPS = Binding("group:ops", "", True, BO)
SPELLINGS = ["ann", "ann@example.com"]


def test_the_word_written_in_a_person_s_place_is_the_erasure_s() -> None:
    assert admission.ERASED == ERASED


def test_only_the_bindings_the_person_answers_for_take_the_erased_word() -> None:
    held = (Enrolment("desk-bot", (ENG, OPS)), Enrolment("triage-bot", (ENG,)))
    erased = admission.accountable_erased(held, SPELLINGS)
    gone = dataclasses.replace(ENG, accountable=ERASED)
    assert erased == (Enrolment("desk-bot", (gone, OPS)), Enrolment("triage-bot", (gone,)))
    assert admission.accountable_erased(held, ["cy"]) == held


def test_a_native_row_keeps_the_binding_with_the_erased_word_in_its_options() -> None:
    src = _native(audience_admission=(Enrolment("desk-bot", (ENG, OPS)),))
    row = accountable_forgotten(src, SPELLINGS)
    assert row is not None
    options = store._raw_columns(row)["options_json"]
    assert f'"accountable":"{ANN}"' not in options and f'"accountable":"{BO}"' in options
    assert _round_trip(row).audience_admission == row.audience_admission
    assert accountable_forgotten(row, SPELLINGS) is None
    assert accountable_forgotten(_native(), SPELLINGS) is None


def test_an_assigned_row_takes_it_in_its_history_options() -> None:
    row = accountable_forgotten(
        with_audience_admission(_assigned(), (Enrolment("desk-bot", (ENG,)),)), SPELLINGS
    )
    assert row is not None and row.worker_history is not None
    assert f'"accountable":"{ANN}"' not in row.worker_history.options_json
    assert _round_trip(row).audience_admission == (
        Enrolment("desk-bot", (dataclasses.replace(ENG, accountable=ERASED),)),
    )


class _Registry:
    """The ClickHouse registry as the step reads and writes it, every version kept, each
    insert a version above every one before it: the holder listing and the read under
    each lease answer each row's live version, the read of older versions those below it
    that hold an audience admission, and a delete takes the versions it names."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.versions: list[dict[str, Any]] = []
        self.leases: list[str] = []
        self.ch = RecordingCH()
        self.ch.on("max(version)", lambda *_: self._replaced())
        self.ch.on("SELECT count() AS n", lambda _sql, params: self._counted(params))
        self.ch.on(f"JSONHas(options_json, '{AUDIENCE_ADMISSION}')", lambda *_: self._holding())
        self.ch.on("toString(source_id)", lambda *_: self.live())
        recorded = self.ch.insert

        async def insert(table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
            await recorded(table, rows, *a, **kw)
            self.write(rows)

        self.ch.insert = insert  # type: ignore[method-assign]
        self.write(rows)

    def write(self, rows: Iterable[dict[str, Any]]) -> None:
        for row in rows:
            self.versions.append({**row, "version": len(self.versions) + 1})

    def live(self) -> list[dict[str, Any]]:
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for row in self.versions:
            latest[row["namespace"], row["name"]] = row
        return sorted(latest.values(), key=lambda r: (r["namespace"], r["name"]))

    def _holding(self) -> list[dict[str, Any]]:
        return [r for r in self.live() if AUDIENCE_ADMISSION in json_object(r["options_json"])]

    def _replaced(self) -> list[dict[str, Any]]:
        live = {id(r) for r in self.live()}
        return [
            r
            for r in self.versions
            if id(r) not in live and AUDIENCE_ADMISSION in json_object(r["options_json"])
        ]

    def _counted(self, params: dict[str, Any]) -> list[dict[str, int]]:
        named = {tuple(v) for v in params["versions"]}
        return [{"n": sum(_key(r) in named for r in self.versions)}]

    def delete(self, params: dict[str, Any]) -> None:
        named = {tuple(v) for v in params["versions"]}
        self.versions = [r for r in self.versions if _key(r) not in named]

    @contextlib.asynccontextmanager
    async def lease(self, org: str, namespace: str) -> AsyncIterator[None]:
        self.leases.append(namespace)
        yield

    def written(self) -> list[dict[str, Any]]:
        return self.ch.inserted("loom.knowledge_sources")

    def naming(self, spellings: list[str]) -> list[tuple[str, str, int]]:
        """Every version, live or older, whose stored admission names one of `spellings`
        or does not read."""
        return [
            _key(r)
            for r in self.versions
            if (enrolments := _stored(r)) is None
            or admission.names_accountable(enrolments, spellings)
        ]


def _key(row: dict[str, Any]) -> tuple[str, str, int]:
    return (row["namespace"], row["name"], row["version"])


def _stored(row: dict[str, Any]) -> tuple[Enrolment, ...] | None:
    return admission.parse(json_object(row["options_json"]).get(AUDIENCE_ADMISSION))


def _elsewhere(namespace: str, name: str, enrolments: tuple[Enrolment, ...]) -> Any:
    src = _native(audience_admission=enrolments)
    return dataclasses.replace(src, namespace=namespace, name=name, source_id=str(uuid4()))


def _held(src: Any) -> dict[str, Any]:
    history = src.worker_history
    columns = store._history_columns(src, history) if history else store._raw_columns(src)
    return store._row(src, columns)


def _unread(src: Any) -> dict[str, Any]:
    """`src`'s row with an audience admission a newer build wrote, naming the person in a
    shape this build does not read."""
    row = _held(src)
    value = [{"bot": "desk-bot", "audiences": [{"group": "group:eng", "accountable": ANN}]}]
    row["options_json"] = json.dumps({AUDIENCE_ADMISSION: value})
    return row


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    """An empty registry the step reads and writes, its leases recorded, the user's
    spellings SPELLINGS and each delete applied when sent."""
    registry = _Registry()

    async def spellings(org: str, user_id: str) -> list[str]:
        return SPELLINGS

    async def run_lightweight_delete(table: str, *, where: str, params: Any, **_: Any) -> None:
        assert table == "loom.knowledge_sources"
        registry.delete(params)

    monkeypatch.setattr(store, "_default_client", lambda: registry.ch)
    monkeypatch.setattr(source_ops, "sources_lease", registry.lease)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(mutations, "run_lightweight_delete", run_lightweight_delete)
    monkeypatch.setattr(version_steps, "_default_client", lambda: registry.ch)
    return registry


def _step() -> int:
    return asyncio.run(saga_steps._step_forget_accountable_by_user("acme", ANN))


def test_the_step_leaves_no_version_naming_the_person_and_runs_again_writing_nothing(
    registry: _Registry,
) -> None:
    """Fails when an older version of a row still names the person once the step ran: a
    merge drops it only when one happens."""
    named = (Enrolment("desk-bot", (ENG, OPS)),)
    kept = (Enrolment("desk-bot", (OPS,)),)
    registry.write(
        [
            # An older version that names the person below one that names them still.
            _held(_native(audience_admission=(Enrolment("desk-bot", (ENG,)),))),
            _held(_native(audience_admission=named)),
            _held(with_audience_admission(_assigned(), named)),
            _held(_elsewhere("ops", "wiki", named)),
            # A binding an admin removed: only an older version names the person.
            _held(_elsewhere("hr", "files", named)),
            _held(_elsewhere("hr", "files", kept)),
            _held(_elsewhere("sales", "crm", kept)),
        ]
    )
    assert registry.naming(SPELLINGS)

    # Three live rows rewritten; five older versions deleted, those three among them.
    assert _step() == 3 + 5
    # Only the namespaces holding a binding the person answers for are leased, in order.
    assert registry.leases == ["docs", "ops"]
    written = registry.written()
    assert [(r["namespace"], r["name"]) for r in written] == [
        ("docs", "drive"),
        ("docs", "notes"),
        ("ops", "wiki"),
    ]
    gone = dataclasses.replace(ENG, accountable=ERASED)
    for row in written:
        stored = row["options_json"]
        assert f'"accountable":"{ANN}"' not in stored and f'"accountable":"{BO}"' in stored
        assert store._source(row).audience_admission == (Enrolment("desk-bot", (gone, OPS)),)
    # Every version read, not the live rows alone.
    assert registry.naming(SPELLINGS) == []
    assert [_stored(r) for r in registry.live()] == [
        (Enrolment("desk-bot", (gone, OPS)),),
        (Enrolment("desk-bot", (gone, OPS)),),
        kept,
        (Enrolment("desk-bot", (gone, OPS)),),
        kept,
    ]

    registry.leases.clear()
    assert _step() == 0
    assert registry.leases == [] and len(registry.written()) == 3


def test_a_row_whose_admission_does_not_read_fails_the_step_once_the_rest_is_erased(
    registry: _Registry,
) -> None:
    """Fails when the step reports done while a live row whose stored admission this build
    does not read may still name the person, or when that row stops the others."""
    registry.write(
        [
            _held(_native(audience_admission=(Enrolment("desk-bot", (ENG,)),))),
            _unread(_elsewhere("ops", "wiki", ())),
        ]
    )
    with pytest.raises(ValueError, match="the audience admissions of 'ops'/'wiki' did not read"):
        _step()
    # The readable row is rewritten and its older version deleted; the other is left.
    assert registry.naming(SPELLINGS) == [("ops", "wiki", 2)]
    assert [(r["namespace"], r["name"]) for r in registry.written()] == [("docs", "drive")]


def test_an_older_version_that_does_not_read_is_deleted(registry: _Registry) -> None:
    """Fails when a version below a row's live one keeps an admission this build does not
    read, which may name the person: no read serves it, so the step deletes it."""
    kept = _held(_elsewhere("sales", "crm", (Enrolment("desk-bot", (OPS,)),)))
    registry.write([{**_unread(_native()), "namespace": "sales", "name": "crm"}, kept])
    assert _step() == 1
    assert registry.naming(SPELLINGS) == []
    assert [_key(r) for r in registry.versions] == [("sales", "crm", 2)]


def test_under_postgres_the_rows_its_first_boot_copied_are_rewritten_without_a_lease(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a user erasure under the Postgres authority leaves the person in the
    ClickHouse rows its first boot copied, which a Postgres restore copies again."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_sources, "admission_rows", AsyncMock(return_value=[]))
    upsert = AsyncMock()
    monkeypatch.setattr(pg_sources, "upsert", upsert)
    registry.write([_held(_native(audience_admission=(Enrolment("desk-bot", (ENG,)),)))])
    assert _step() == 1 + 1
    assert registry.leases == [] and upsert.await_count == 0
    assert registry.naming(SPELLINGS) == []


def test_the_step_runs_in_the_user_saga_on_every_replay_and_the_census_names_it() -> None:
    step = "knowledge_sources.forget_accountable"
    names = [name for name, _ in saga_steps.USER_STEPS]
    assert names.index(step) < names.index("org_identity_members.rewrite")
    assert step in saga.PG_STEPS
    assert census.STEP_ONLY_TABLES[step] == ("loom.knowledge_sources",)
