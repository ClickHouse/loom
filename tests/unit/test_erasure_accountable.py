"""A user erasure writes `<erased>` in place of the person a bot's audience binding names
as accountable, on a native row's options and an assigned row's history options, under
each namespace's sources lease, and keeps the binding, which then admits nothing. No row
of the registry names the person after it, and a second run writes nothing."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest

from server.erasure.app import saga, saga_steps
from server.erasure.domain.scopes import ERASED
from server.erasure.store import census
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import audience_admission as admission
from server.knowledge.domain.assigned_source import with_audience_admission
from server.knowledge.domain.audience_admission import Binding, Enrolment
from server.knowledge.domain.sources import accountable_forgotten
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
    """The ClickHouse registry as the step reads and writes it: a holder listing, the
    read again under each lease, and the rows the step inserts read back by the next run."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.leases: list[str] = []
        self.ch = RecordingCH()
        self.ch.on("JSONHas(options_json, 'audience_admission')", lambda *_: self.rows)
        self.ch.on("toString(source_id)", lambda *_: self.rows)

    @contextlib.asynccontextmanager
    async def lease(self, org: str, namespace: str) -> AsyncIterator[None]:
        self.leases.append(namespace)
        yield

    def written(self) -> list[dict[str, Any]]:
        return self.ch.inserted("loom.knowledge_sources")


def _elsewhere(namespace: str, name: str, enrolments: tuple[Enrolment, ...]) -> Any:
    src = _native(audience_admission=enrolments)
    return dataclasses.replace(src, namespace=namespace, name=name, source_id=str(uuid4()))


def _held(src: Any) -> dict[str, Any]:
    history = src.worker_history
    columns = store._history_columns(src, history) if history else store._raw_columns(src)
    return store._row(src, columns)


def test_the_step_leaves_no_row_naming_the_person_and_runs_again_writing_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    named = (Enrolment("desk-bot", (ENG, OPS)),)
    rows = [
        _held(_native(audience_admission=named)),
        _held(with_audience_admission(_assigned(), named)),
        _held(_elsewhere("ops", "wiki", named)),
        _held(_elsewhere("sales", "crm", (Enrolment("desk-bot", (OPS,)),))),
    ]
    registry = _Registry(rows)
    monkeypatch.setattr(store, "_default_client", lambda: registry.ch)
    monkeypatch.setattr(source_ops, "sources_lease", registry.lease)

    assert asyncio.run(source_ops.forget_accountable("acme", SPELLINGS)) == 3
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

    registry.rows = [*written, rows[3]]
    registry.leases.clear()
    assert asyncio.run(source_ops.forget_accountable("acme", SPELLINGS)) == 0
    assert registry.leases == [] and len(registry.written()) == 3


def test_the_step_runs_in_the_user_saga_on_every_replay_and_the_census_names_it() -> None:
    step = "knowledge_sources.forget_accountable"
    names = [name for name, _ in saga_steps.USER_STEPS]
    assert names.index(step) < names.index("org_identity_members.rewrite")
    assert step in saga.PG_STEPS
    assert census.STEP_ONLY_TABLES[step] == ("loom.knowledge_sources",)
