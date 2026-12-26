"""memory.get of a decision serves its people fields and the count of its folded sources,
which the memory drawer shows from this one read. These tests fail when memory.get stops
serving the people fields, serves a people field the record does not hold, or serves
`lineage_folded` at 0."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_crud import MemoryGetInput
from server.memory.app import handlers as mem
from server.memory.app.decision_trust import RowTrust, TrustFields
from server.memory.domain.decision_people import People, PersonRef
from tests.unit.test_memory_get_if_version import _row, env  # noqa: F401 — the fixture

PEOPLE = People(
    decision_maker=PersonRef("Ana Ruiz", keys=("k-ana",)),
    decision_maker_basis="stated",
    owner=PersonRef("Ben"),
    owner_basis="asserted",
)


@pytest.fixture
def trust(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    env.row = _row().model_copy(update={"memory_type": "decision"})
    t = SimpleNamespace(fields=TrustFields(origin="meeting", people=PEOPLE, lineage_folded=3))

    def row_trust(*_a: Any, people: bool = False, **_kw: Any) -> Any:
        # As the real read: the people fields only for a read that asks for them.
        fields = t.fields if people or t.fields is None else replace(t.fields, people=None)

        async def read() -> RowTrust:
            return RowTrust(fields)

        return read()

    monkeypatch.setattr(mem, "row_trust", row_trust)
    return t


def _input(**kw: Any) -> MemoryGetInput:
    return MemoryGetInput(org="o", namespace="n", agent="a", memory_key="decision:k", **kw)


@pytest.mark.asyncio
async def test_a_decision_serves_its_people_and_folded_sources(trust: SimpleNamespace) -> None:
    served = (await mem.handle_memory_get(_input())).model_dump(mode="json")
    assert (served["decision_maker"], served["decision_maker_basis"]) == ("Ana Ruiz", "stated")
    assert (served["owner"], served["owner_basis"]) == ("Ben", "asserted")
    # The record holds no due date: the field is left out, not served empty.
    assert "due" not in served and "due_basis" not in served
    assert served["lineage_folded"] == 3


@pytest.mark.asyncio
async def test_no_folded_source_and_no_people_serve_nothing(trust: SimpleNamespace) -> None:
    trust.fields = TrustFields(origin="meeting", people=People(due=date(2026, 12, 1)))
    served = (await mem.handle_memory_get(_input())).model_dump(mode="json")
    assert "lineage_folded" not in served
    assert "owner" not in served and "decision_maker" not in served
    assert served["due"] == "2026-12-01"


@pytest.mark.asyncio
async def test_a_row_that_is_no_decision_serves_no_people_field(trust: SimpleNamespace) -> None:
    trust.fields = None
    served = (await mem.handle_memory_get(_input())).model_dump(mode="json")
    for name in ("decision_maker", "owner", "due", "lineage_folded"):
        assert name not in served
