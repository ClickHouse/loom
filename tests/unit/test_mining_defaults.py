"""A new source's decision mining default: the origin of each kind and declared shape, the
switch an add or a first assignment stores with none sent (on only for an origin
`knowledge_mine_decisions_default_origins` lists), the answer's `applied` entry naming the
setting, the reason stored with the source's mining options, and a later assignment with
none sent keeping the stored switch."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS, STRATUM_ORIGINS
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import sources as app
from server.knowledge.domain import mining, mining_defaults
from server.knowledge.domain.mail_guard import SHAPE as EMAIL_SHAPE
from server.knowledge.domain.mining_defaults import (
    ORIGIN_LISTED,
    ORIGIN_NOT_LISTED,
    SET_BY_ADMIN,
    Choice,
    choose,
    shown_reason,
    source_origin,
    stored_reason,
)
from server.knowledge.domain.source_controls import Controls, StoredControls, defaults
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import Settings, settings
from tests.unit.test_assigned_source import _assign, _refusal
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

SETTING = "knowledge_mine_decisions_default_origins"
PAGES = {"page_ids": ["01234567-89ab-cdef-0123-456789abcdef"]}


@pytest.mark.parametrize(
    ("kind", "shape", "origin"),
    [
        ("recording", None, "meeting"),
        ("slack", None, "chat"),
        ("linear", None, "issue"),
        ("github", None, "issue"),
        ("notion", None, "document"),
        ("gdrive", None, "document"),
        ("mcp", EMAIL_SHAPE, "email"),
        ("mcp", None, "document"),
        # A native kind's origin is its kind's, whatever shape is named beside it.
        ("linear", EMAIL_SHAPE, "issue"),
    ],
)
def test_each_kind_and_declared_shape_is_mined_as_its_origin(
    kind: str, shape: str | None, origin: str
) -> None:
    assert source_origin(kind, shape) == origin
    assert origin in STRATUM_ORIGINS


def test_a_sent_switch_is_stored_as_sent_and_none_takes_the_origin_s_default() -> None:
    assert choose("issue", True, refused=False, listed=()) == Choice(True, SET_BY_ADMIN)
    assert choose("meeting", False, refused=False, listed=("meeting",)) == Choice(
        False, SET_BY_ADMIN
    )
    assert choose("meeting", None, refused=False, listed=("meeting",)) == Choice(
        True, ORIGIN_LISTED, defaulted=True
    )
    assert choose("issue", None, refused=False, listed=("meeting",)) == Choice(
        False, ORIGIN_NOT_LISTED, defaulted=True
    )
    # A source whose documents are never mined takes no default and no reason.
    assert choose("meeting", None, refused=True, listed=("meeting",)) == Choice(False, "")


def test_a_default_reason_the_switch_no_longer_has_reads_as_set_by_an_admin() -> None:
    assert stored_reason(json.dumps({"default_reason": ORIGIN_LISTED})) == ORIGIN_LISTED
    assert stored_reason(json.dumps({"default_reason": "later"})) == ""
    assert stored_reason("") == "" and stored_reason("not json") == ""
    assert shown_reason(ORIGIN_LISTED, True) == ORIGIN_LISTED
    assert shown_reason(ORIGIN_LISTED, False) == SET_BY_ADMIN
    assert shown_reason(ORIGIN_NOT_LISTED, False) == ORIGIN_NOT_LISTED
    assert shown_reason(ORIGIN_NOT_LISTED, True) == SET_BY_ADMIN
    assert shown_reason(SET_BY_ADMIN, False) == SET_BY_ADMIN
    assert shown_reason("", True) == ""


def test_the_setting_lists_the_released_origins_and_refuses_any_other() -> None:
    assert Settings.model_fields[SETTING].default == ",".join(RELEASED_DEFAULT_ORIGINS)
    listed = Settings(**{SETTING: "meeting, chat"})
    assert listed.knowledge_mine_decisions_default_origin_set() == {"meeting", "chat"}
    assert Settings(**{SETTING: ""}).knowledge_mine_decisions_default_origin_set() == set()
    with pytest.raises(ValidationError, match="slack"):
        Settings(**{SETTING: "meeting,slack"})


def _controls_written(monkeypatch: pytest.MonkeyPatch) -> list[Controls]:
    """Every controls row an add writes, kept rather than stored; the fleet keeps a
    stored reason."""
    written: list[Controls] = []

    async def insert(src: KnowledgeSource, asked: tuple[Controls, str] | None) -> None:
        if asked is not None:
            written.append(asked[0])

    async def fleet(migration: int) -> bool:
        return migration == mining.DECISION_MINING_MIGRATION

    monkeypatch.setattr(app, "_insert_add_controls", insert)
    monkeypatch.setattr(app.instances, "fleet_at_cached", fleet)
    return written


def test_an_add_without_the_switch_takes_its_origin_s_default_and_says_why(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)
    out = asyncio.run(app.handle_knowledge_source_add(_add(kind="notion", config=PAGES)))
    assert fake.rows[(ORG, NS, "design-decks")].mine_decisions is False
    [taken] = out.applied
    assert (taken.field, taken.requested, taken.served) == ("mine_decisions", None, False)
    assert (taken.setting, taken.reason) == (SETTING, "default")
    assert out.mining_origin == "document"
    [controls] = written
    assert json.loads(controls.mining_json) == {"default_reason": ORIGIN_NOT_LISTED}
    assert (
        app.source_add_audit_subject(_add(kind="notion"), out.model_dump())["mine_decisions"]
        is False
    )


def test_an_add_of_a_listed_origin_mines_and_a_sent_switch_is_no_default(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)
    monkeypatch.setattr(settings, SETTING, "document")
    out = asyncio.run(app.handle_knowledge_source_add(_add(kind="notion", config=PAGES)))
    assert fake.rows[(ORG, NS, "design-decks")].mine_decisions is True
    assert [a.served for a in out.applied] == [True]
    added = _add(name="wiki", kind="notion", config=PAGES, mine_decisions=False)
    out = asyncio.run(app.handle_knowledge_source_add(added))
    assert fake.rows[(ORG, NS, "wiki")].mine_decisions is False and out.applied == []
    assert [json.loads(c.mining_json) for c in written] == [
        {"default_reason": ORIGIN_LISTED},
        {"default_reason": SET_BY_ADMIN},
    ]
    assert app.source_add_audit_subject(added, out.model_dump())["mine_decisions"] is False


def test_an_add_before_the_fleet_keeps_its_reason_stores_the_switch_alone(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)

    async def behind(migration: int) -> bool:
        return False

    monkeypatch.setattr(app.instances, "fleet_at_cached", behind)
    out = asyncio.run(app.handle_knowledge_source_add(_add(kind="notion", config=PAGES)))
    assert [a.served for a in out.applied] == [False] and written == []


def test_a_rolling_source_takes_no_default_and_no_reason(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)
    monkeypatch.setattr(settings, SETTING, "document")
    out = asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.rows[(ORG, NS, "design-decks")].mine_decisions is False
    assert out.applied == [] and out.mining_origin == "" and written == []


def _assigned_controls(monkeypatch: pytest.MonkeyPatch, registry: Any) -> dict[str, Any]:
    """The controls an assignment writes: the new source's row, and a later call's write
    over the row it read. The cached fleet check answers as the registry's fleet does."""
    kept: dict[str, Any] = {"inserted": [], "written": [], "stored": defaults("mcp", "")}

    async def cached(migration: int) -> bool:
        return bool(registry.fleet_ready) and migration not in registry.fleet_behind

    async def insert(src: KnowledgeSource, asked: tuple[Controls, str] | None) -> None:
        assert asked is not None
        kept["inserted"].append(asked[0])
        kept["stored"] = asked[0]

    async def stored(src: KnowledgeSource) -> Any:
        return StoredControls(kept["stored"], "")

    async def write(src: KnowledgeSource, controls: Controls, **_: Any) -> None:
        kept["written"].append(controls)
        kept["stored"] = controls

    monkeypatch.setattr(assigned.source_ops, "_insert_add_controls", insert)
    monkeypatch.setattr(assigned.source_controls, "stored_controls", stored)
    monkeypatch.setattr(assigned.source_controls, "write_controls", write)
    monkeypatch.setattr(assigned.instances, "fleet_at_cached", cached)
    return kept


def test_a_first_assignment_takes_its_shape_s_default_and_a_later_one_keeps_it(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _assigned_controls(monkeypatch, registry)
    out = _assign()
    assert out.created is True and out.mining_origin == "document"
    [taken] = out.applied
    assert (taken.field, taken.served, taken.setting) == ("mine_decisions", False, SETTING)
    [row] = kept["inserted"]
    assert json.loads(row.mining_json) == {
        "default_reason": ORIGIN_NOT_LISTED,
        "mine_decisions": False,
    }
    # A later call with none sent keeps the switch, and answers no default.
    out = _assign(generation=2)
    assert out.applied == [] and kept["written"] == []
    # One that sends it sets it, beside the reason it no longer holds.
    _assign(generation=3, mine_decisions=True)
    [after] = kept["written"]
    assert json.loads(after.mining_json) == {
        "default_reason": ORIGIN_NOT_LISTED,
        "mine_decisions": True,
    }


def test_a_first_assignment_of_a_listed_origin_mines(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _assigned_controls(monkeypatch, registry)
    monkeypatch.setattr(settings, SETTING, "document")
    out = _assign()
    assert [a.served for a in out.applied] == [True]
    assert json.loads(kept["inserted"][0].mining_json)["mine_decisions"] is True


def test_a_first_assignment_before_the_fleet_stores_no_switch(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _assigned_controls(monkeypatch, registry)
    registry.fleet_behind.add(mining.DECISION_MINING_MIGRATION)
    out = _assign()
    assert out.created is True and out.applied == [] and kept["inserted"] == []
    # A sent switch waits for the fleet instead.
    registry.rows.clear()
    assert _refusal(mine_decisions=True)[0] == 503
    assert registry.rows == {}


def test_the_default_reason_is_one_of_the_known_reasons() -> None:
    assert mining_defaults.DEFAULT_REASONS == (ORIGIN_LISTED, ORIGIN_NOT_LISTED, SET_BY_ADMIN)
    assert dataclasses.is_dataclass(Choice)
