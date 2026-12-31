"""A new source's decision mining default: the origin of each kind and declared shape,
the switch an add or a first assignment stores with none sent (on only for an origin
`knowledge_mine_decisions_default_origins` lists, and never for a rolling source) or with
that default sent, the answer's `applied` entry naming the setting or the rolling reason,
the reason stored with the source's mining options, a later assignment with none sent
keeping the stored switch, one that sends another storing it as an admin's and one that
sends the stored switch keeping its reason unless a window holds it off, a mirrored
assignment's default and switch waiting for every process to mine a per-item document,
and the mining options an add sends: stored beside the reason once every process mines
within them, and refused before any probe for a source never mined, a field both sent and
reset or a selection field the kind does not record."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.auth import machines
from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS, STRATUM_ORIGINS
from server.core.errors import (
    BadConfigError,
    LoomServerError,
    OverloadedError,
    PreconditionFailedError,
)
from server.core.read_envelope import Applied
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import collection_wide_ack
from server.knowledge.app import sources as app
from server.knowledge.app.conformance import CONTRACT_KEY
from server.knowledge.domain import mining, rolling
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain.kinds import Exposure
from server.knowledge.domain.mail_guard import SHAPE as EMAIL_SHAPE
from server.knowledge.domain.mining_defaults import (
    ORIGIN_LISTED,
    ORIGIN_NOT_LISTED,
    ROLLING,
    SET_BY_ADMIN,
    Choice,
    applied,
    choose,
    listed_origins,
    set_switch,
    shown_reason,
    source_origin,
    stored_reason,
)
from server.knowledge.domain.source_controls import Controls, StoredControls, defaults
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.memory.domain.decision_scope import DECISION_SCOPE_MIGRATION
from server.settings import Settings, settings
from server.settings._live import coerce, is_live
from tests.unit.test_assigned_source import DIGEST, _assign, _preview, _refusal
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_knowledge_sources import ACK, ATTESTED, NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

SETTING = "knowledge_mine_decisions_default_origins"
PAGES = {"page_ids": ["01234567-89ab-cdef-0123-456789abcdef"]}
# What a page store add's dry run finds the source exposes, read from no upstream.
NOTHING = Exposure((), more_roots=0, other=0, counted=0, complete=True, roots_digest="")


def _mining(out: Any) -> list[Applied]:
    """The `applied` entries of an add's answer `out` that name the mining switch: a page
    store add no person acknowledges names its due acknowledgement beside them."""
    return [a for a in out.applied if a.field == "mine_decisions"]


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
    assert choose("issue", True, refused=False, listed=()) == Choice(True, SET_BY_ADMIN, True)
    assert choose("meeting", False, refused=False, listed=("meeting",)) == Choice(
        False, SET_BY_ADMIN, False
    )
    assert choose("meeting", None, refused=False, listed=("meeting",)) == Choice(
        True, ORIGIN_LISTED
    )
    assert choose("issue", None, refused=False, listed=("meeting",)) == Choice(
        False, ORIGIN_NOT_LISTED
    )
    # A source whose documents are never mined takes no default and no reason.
    assert choose("meeting", None, refused=True, listed=("meeting",)) == Choice(False, "")


def test_a_sent_switch_equal_to_the_origin_s_default_holds_by_it() -> None:
    """Fails when the switch a client sends to confirm the default its dry run named (the
    add after a Slack notice) is stored, and answered, as an admin's choice."""
    off = choose("chat", False, refused=False, listed=())
    assert off == Choice(False, ORIGIN_NOT_LISTED, False)
    on = choose("chat", True, refused=False, listed=("chat",))
    assert on == Choice(True, ORIGIN_LISTED, True)
    [taken] = applied(off)
    assert (taken.field, taken.requested, taken.served) == ("mine_decisions", False, False)
    assert (taken.setting, taken.reason) == (SETTING, "default")
    assert [a.served for a in applied(on)] == [True]
    assert applied(choose("chat", True, refused=False, listed=())) == []


def test_a_rolling_source_defaults_off_even_for_a_listed_origin_and_an_admin_turns_it_on() -> None:
    listed = ("document",)
    assert choose("document", None, refused=False, listed=listed, rolling=True) == Choice(
        False, ROLLING
    )
    # Sent off, the default, it holds by being rolling, as a default sent back does.
    assert choose("document", False, refused=False, listed=listed, rolling=True) == Choice(
        False, ROLLING, False
    )
    assert choose("document", True, refused=False, listed=(), rolling=True) == Choice(
        True, SET_BY_ADMIN, True
    )
    assert shown_reason(ROLLING, False, rolling=True) == ROLLING
    assert shown_reason(ROLLING, True, rolling=True) == SET_BY_ADMIN
    assert stored_reason({"default_reason": ROLLING}) == ROLLING
    # Attested since its add: no longer rolling, the default it took holds no reason.
    assert shown_reason(ROLLING, False, rolling=False) == ""
    assert shown_reason(ROLLING, True, rolling=False) == SET_BY_ADMIN


def test_a_default_reason_the_switch_no_longer_has_reads_as_set_by_an_admin() -> None:
    assert stored_reason({"default_reason": ORIGIN_LISTED}) == ORIGIN_LISTED
    assert stored_reason({"default_reason": "later"}) == ""
    assert stored_reason({}) == "" and stored_reason({"default_reason": ["x"]}) == ""
    assert shown_reason(ORIGIN_LISTED, True, rolling=False) == ORIGIN_LISTED
    assert shown_reason(ORIGIN_LISTED, False, rolling=False) == SET_BY_ADMIN
    assert shown_reason(ORIGIN_NOT_LISTED, False, rolling=False) == ORIGIN_NOT_LISTED
    assert shown_reason(ORIGIN_NOT_LISTED, True, rolling=False) == SET_BY_ADMIN
    assert shown_reason(SET_BY_ADMIN, False, rolling=False) == SET_BY_ADMIN
    assert shown_reason("", True, rolling=False) == ""


def test_an_admin_s_switch_the_source_holds_keeps_the_stored_reason() -> None:
    """Fails when a sent switch the source already holds is stored as an admin's, so a
    repeated call writes and the card says an admin set a switch that never changed."""
    held = {"mine_decisions": True, "default_reason": ORIGIN_LISTED, "daily_budget_usd": 5.0}
    assert set_switch(held, True) == held
    assert set_switch(held, False) == {
        **held,
        "mine_decisions": False,
        "default_reason": SET_BY_ADMIN,
    }
    # With no switch stored, the source reads off: either switch sent is the admin's.
    assert set_switch({}, False) == {"mine_decisions": False, "default_reason": SET_BY_ADMIN}
    # A window that holds the stored switch off makes the admin's switch on a change.
    assert set_switch(held, True, held=True) == {**held, "default_reason": SET_BY_ADMIN}
    off = {"mine_decisions": False, "default_reason": ORIGIN_NOT_LISTED}
    assert set_switch(off, False, held=True) == off


def test_the_setting_lists_the_released_origins_and_refuses_any_other() -> None:
    """Fails when the setting ships another list, is read as other origins than it names,
    or takes an origin outside the five from the environment or a live override."""
    assert Settings.model_fields[SETTING].default == ",".join(RELEASED_DEFAULT_ORIGINS)
    assert is_live(Settings.model_fields[SETTING])
    assert listed_origins("meeting, chat") == {"meeting", "chat"}
    assert listed_origins("") == set()
    with pytest.raises(ValidationError, match="slack"):
        Settings(**{SETTING: "meeting,slack"})
    with pytest.raises(ValueError, match="slack"):
        coerce(Settings, SETTING, "meeting,slack")


def _controls_written(monkeypatch: pytest.MonkeyPatch) -> list[Controls]:
    """Every controls row an add writes, kept rather than stored; the fleet keeps a
    stored reason."""
    written: list[Controls] = []

    async def insert(src: KnowledgeSource, asked: tuple[Controls, str] | None) -> None:
        if asked is not None:
            written.append(asked[0])

    async def fleet(migration: int) -> bool:
        return migration == mining.DECISION_MINING_MIGRATION

    monkeypatch.setattr(app, "insert_add_controls", insert)
    monkeypatch.setattr(app.instances, "fleet_at_cached", fleet)
    return written


def test_an_add_without_the_switch_takes_its_origin_s_default_and_says_why(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(kind="notion", config=PAGES, collection_wide_ack=ACK))
    )
    assert fake.rows[(ORG, NS, "design-decks")].mine_decisions is False
    [taken] = _mining(out)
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
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(kind="notion", config=PAGES, collection_wide_ack=ACK))
    )
    assert fake.rows[(ORG, NS, "design-decks")].mine_decisions is True
    assert [a.served for a in _mining(out)] == [True]
    added = _add(
        name="wiki", kind="notion", config=PAGES, mine_decisions=False, collection_wide_ack=ACK
    )
    out = asyncio.run(app.handle_knowledge_source_add(added))
    assert fake.rows[(ORG, NS, "wiki")].mine_decisions is False and _mining(out) == []
    assert [json.loads(c.mining_json) for c in written] == [
        {"default_reason": ORIGIN_LISTED},
        {"default_reason": SET_BY_ADMIN},
    ]
    assert app.source_add_audit_subject(added, out.model_dump())["mine_decisions"] is False


def test_an_add_before_the_fleet_keeps_the_reason_stores_the_switch_without_it(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)

    async def behind(migration: int) -> bool:
        return False

    monkeypatch.setattr(app.instances, "fleet_at_cached", behind)
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(kind="notion", config=PAGES, collection_wide_ack=ACK))
    )
    assert [a.served for a in _mining(out)] == [False] and written == []
    assert fake.rows[(ORG, NS, "design-decks")].mine_decisions is False


def _fleet_runs(monkeypatch: pytest.MonkeyPatch, *, spend: bool = True) -> None:
    """Every live process runs the mining worker, and mines within a budget unless not
    `spend`."""

    async def fleet_at(client: Any, migration: int) -> bool:
        return spend or migration != mining.MINING_SPEND_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)


def test_an_add_stores_its_mining_options_beside_the_reason(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)
    _fleet_runs(monkeypatch)
    options = {"daily_budget_usd": 5, "quiet_period_s": 600, "reset": ["exclude"]}
    added = _add(kind="notion", config=PAGES, mining=options, collection_wide_ack=ACK)
    out = asyncio.run(app.handle_knowledge_source_add(added))
    assert [a.served for a in _mining(out)] == [False]
    [controls] = written
    assert json.loads(controls.mining_json) == {
        "daily_budget_usd": 5,
        "default_reason": ORIGIN_NOT_LISTED,
        "quiet_period_s": 600,
    }


def test_an_add_s_options_wait_for_every_process_to_mine_within_them_before_any_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an add's mining options are stored before every live process mines
    within them, when the add probes upstream before it waits, or when a dry run, which
    stores nothing, waits."""
    written = _controls_written(monkeypatch)
    _fleet_runs(monkeypatch, spend=False)
    monkeypatch.setattr(collection_wide_ack, "exposure_of", AsyncMock(return_value=NOTHING))
    added = _add(
        kind="notion", config=PAGES, mining={"daily_budget_usd": 5}, collection_wide_ack=ACK
    )
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(app.handle_knowledge_source_add(added))
    assert refused.value.status_code == 503
    assert fake.probes == [] and fake.rows == {} and written == []
    checked = asyncio.run(
        app.handle_knowledge_source_add(added.model_copy(update={"dry_run": True}))
    )
    assert checked.dry_run is True and fake.rows == {}


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"daily_budget_usd": 5, "reset": ["daily_budget_usd"]}, "mining_reset_conflict"),
        # A Notion source's documents record no channel.
        ({"select": {"channels": ["C024BE91L"]}}, "mining_select_field"),
    ],
    ids=["reset_conflict", "select_field"],
)
def test_options_the_source_cannot_take_are_refused_before_any_probe(
    fake: _Store, dry_run: bool, options: dict[str, Any], reason: str
) -> None:
    """Fails when an add spends an upstream probe, a dry run's included, before refusing
    an option both sent and reset or a selection field its kind does not record."""
    added = _add(
        kind="notion", config=PAGES, mining=options, dry_run=dry_run, collection_wide_ack=ACK
    )
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(app.handle_knowledge_source_add(added))
    assert refused.value.to_detail()["reason"] == reason
    assert fake.probes == [] and fake.rows == {}


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"credential_mode": "connected", "credential": ""}, mining.CONNECTED_NOT_MINED),
        # A crawl source is a per-item Drive source that takes no kind options, so rolling.
        ({"credential_mode": "crawl", "credential": ""}, mining.ROLLING_NOT_MINED),
    ],
    ids=["connected", "crawl"],
)
@pytest.mark.parametrize(
    "sent", [{"mining": {"daily_budget_usd": 5}}, {"mine_decisions": True}], ids=["options", "on"]
)
def test_mining_for_a_source_never_mined_is_refused_before_any_probe(
    fake: _Store, changes: dict[str, Any], why: str, sent: dict[str, Any]
) -> None:
    """Fails when an add of a source whose documents are never mined stores, or probes
    for, mining options or mining sent on instead of refusing them with the sentence and
    the reason, the field sent, an update gives."""
    added = _add(**sent, **changes)
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(added))
    assert str(refused.value) == why
    assert refused.value.to_detail()["reason"] == next(iter(sent))
    assert fake.probes == [] and fake.rows == {}


def test_a_rolling_source_s_add_defaults_off_despite_its_listed_origin_and_says_why(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = _controls_written(monkeypatch)
    monkeypatch.setattr(settings, SETTING, "document")
    out = asyncio.run(app.handle_knowledge_source_add(_add()))
    row = fake.rows[(ORG, NS, "design-decks")]
    assert (row.mine_decisions, row.mining_enabled_at) == (False, "")
    [taken] = _mining(out)
    assert (taken.field, taken.requested, taken.served) == ("mine_decisions", None, False)
    assert (taken.setting, taken.reason) == (None, ROLLING)
    assert out.mining_origin == "document"
    [controls] = written
    assert json.loads(controls.mining_json) == {"default_reason": ROLLING}
    # A Drive source an org admin attested the terms of is not rolling: its origin decides.
    attested = asyncio.run(app._add_mining(_add(), "gdrive", ATTESTED, access=NAMESPACE_ACCESS))
    assert attested == (Choice(True, ORIGIN_LISTED), "", "")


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

    monkeypatch.setattr(assigned.source_ops, "insert_add_controls", insert)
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
    [taken] = _mining(out)
    assert (taken.field, taken.served, taken.setting) == ("mine_decisions", False, SETTING)
    [row] = kept["inserted"]
    assert json.loads(row.mining_json) == {
        "default_reason": ORIGIN_NOT_LISTED,
        "mine_decisions": False,
    }
    # A later call with none sent keeps the switch, and answers no default.
    out = _assign(generation=2)
    assert _mining(out) == [] and kept["written"] == []
    # One that sends it sets it, with the reason that an admin did: turned back off, the
    # card never reads the admin's choice as the default.
    _assign(generation=3, mine_decisions=True)
    _assign(generation=4, mine_decisions=False)
    assert [json.loads(c.mining_json) for c in kept["written"]] == [
        {"default_reason": SET_BY_ADMIN, "mine_decisions": True},
        {"default_reason": SET_BY_ADMIN, "mine_decisions": False},
    ]


def test_a_later_assignment_that_sends_only_the_switch_answers_and_previews_a_change(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a later call that changes only the switch answers `changed: false` or its
    preview says the assignment would write nothing, or when a switch the source already
    holds reads as a change."""
    kept = _assigned_controls(monkeypatch, registry)
    _assign()
    assert _assign().changed is False
    assert _preview(mine_decisions=True).changed is True and kept["written"] == []
    assert _assign(mine_decisions=True).changed is True and len(kept["written"]) == 1
    # Sent again, the switch is already as sent: nothing would be written, and nothing is.
    assert _preview(mine_decisions=True).changed is False
    assert _assign(mine_decisions=True).changed is False and len(kept["written"]) == 1


def test_a_later_switch_over_controls_this_build_cannot_read_is_refused(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a later call's switch, or its preview, over controls this build cannot
    read answers a 500 or writes the switch over a row it did not read."""
    kept = _assigned_controls(monkeypatch, registry)
    _assign()
    written = len(registry.written)

    async def unreadable(src: KnowledgeSource) -> Any:
        raise controls_domain.ControlsUnreadable("a later build's value")

    monkeypatch.setattr(assigned.source_controls, "stored_controls", unreadable)
    for call in (_preview, _assign):
        with pytest.raises(PreconditionFailedError) as refused:
            call(mine_decisions=True)
        detail = refused.value.to_detail()
        assert detail["reason"] == "retention_unreadable"
        assert "its mining options are unchanged" in detail["message"]
    assert kept["written"] == [] and len(registry.written) == written


def test_an_identical_assignment_again_keeps_the_switch_its_default_set(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the identical call that made a source, sent again with the switch its
    origin's default holds, rewrites that switch as an admin's: it answers and previews a
    change, and the card says an admin set a switch that never changed."""
    kept = _assigned_controls(monkeypatch, registry)
    monkeypatch.setattr(settings, SETTING, "document")
    assert _assign(mine_decisions=True).created is True
    assert _preview(mine_decisions=True).changed is False
    assert _assign(mine_decisions=True).changed is False and kept["written"] == []
    by_default = {"default_reason": ORIGIN_LISTED, "mine_decisions": True}
    assert json.loads(kept["stored"].mining_json) == by_default


def test_a_switch_on_sent_while_a_window_holds_the_default_off_is_the_admin_s(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `mine_decisions: true`, sent on a later assignment to a worker-fed source
    whose origin's default stored its switch on, writes nothing once its worker declared
    terms that bound its copies: the window holds that default off, so the source would
    read off with reason `rolling` until the switch was sent off and on again. Also when a
    call that sends terms bounding the copies is judged by the terms before it."""
    kept = _assigned_controls(monkeypatch, registry)
    monkeypatch.setattr(settings, SETTING, "document")
    assert _assign().created is True
    by_default = {"default_reason": ORIGIN_LISTED, "mine_decisions": True}
    assert json.loads(kept["stored"].mining_json) == by_default
    week = {"storage": "bounded", "bounded_days": 7}
    declared = {CONTRACT_KEY: {"digest": DIGEST, "contract": {"terms": week}}}
    registry.states["notes"] = {"state_value": "", "detail": json.dumps(declared)}
    src = registry.rows["notes"]
    assert not mining.mines(src, kept["stored"].mining_json, windowed=True)
    assert _preview(mine_decisions=True).changed is True and kept["written"] == []
    assert _assign(mine_decisions=True).changed is True
    raw = kept["stored"].mining_json
    assert json.loads(raw) == {"default_reason": SET_BY_ADMIN, "mine_decisions": True}
    assert mining.mines(src, raw, windowed=True)
    # Terms the call sends are the ones the source is then kept under.
    sent = {"terms_override": json.dumps(week)}
    plan = assigned._Plan("notes", src, created=False, changed=False, card_changes=sent)
    assert asyncio.run(assigned._window_after(plan)) == rolling.Rolling(7, True, worker_fed=True)


def test_a_mirrored_assignment_under_bounded_terms_refuses_mining_before_any_write(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `mine_decisions: true` on an assignment that leaves a source mirrored
    under terms that bound its copies is taken, or refused only after the call wrote
    (`mining.window_refuses`). The preview refuses it the same way."""
    kept = _assigned_controls(monkeypatch, registry)
    week = {"storage": "bounded", "bounded_days": 7}
    assert _refusal(access="mirrored", mine_decisions=True, terms=week) == (422, "BAD_CONFIG")
    assert registry.rows == {} and kept["inserted"] == []
    # Once a namespace source's worker declared such terms, a call that narrows it to
    # mirrored and turns mining on is refused before the switch retires any copy.
    assert _assign().created is True
    declared = {CONTRACT_KEY: {"digest": DIGEST, "contract": {"terms": week}}}
    registry.states["notes"] = {"state_value": "", "detail": json.dumps(declared)}
    held = registry.rows["notes"]
    with pytest.raises(BadConfigError) as refused:
        _preview(generation=2, access="mirrored", mine_decisions=True)
    assert str(refused.value) == mining.WINDOWED_NOT_MINED
    assert _refusal(generation=2, access="mirrored", mine_decisions=True) == (422, "BAD_CONFIG")
    assert registry.rows["notes"] == held and kept["written"] == []


@pytest.mark.parametrize(
    ("earlier", "sent", "reads"),
    [
        pytest.param([{"access": "mirrored"}], {"mine_decisions": True}, 2, id="on, mirrored"),
        pytest.param([{}], {"mine_decisions": True}, 1, id="on, held on by a default"),
        pytest.param([], {"access": "mirrored", "mine_decisions": True}, 1, id="on, made here"),
        pytest.param([{"mine_decisions": False}], {"mine_decisions": True}, 0, id="on, held off"),
        pytest.param(
            [{"mine_decisions": False}, {"mine_decisions": True}],
            {"mine_decisions": True},
            0,
            id="on, held on by an admin",
        ),
        pytest.param([{"access": "mirrored"}], {"mine_decisions": False}, 0, id="off, mirrored"),
        pytest.param([{"access": "mirrored"}], {}, 0, id="none sent, mirrored"),
    ],
)
def test_the_window_a_switch_is_judged_under_is_read_only_where_it_decides(
    registry: Any,
    monkeypatch: pytest.MonkeyPatch,
    earlier: list[dict[str, Any]],
    sent: dict[str, Any],
    reads: int,
) -> None:
    """Fails when an assignment, or its preview, reads the window its source's copies are
    kept under as stored (`source_windows.windows`, which reads the sync states first) more
    often than its switch is judged by it: twice for a switch on sent to a source that is
    mirrored after the call, for the refusal before any write and for the merge; once for
    one a namespace source holds on by a default, and for one sent with the call that makes
    a mirrored source; never for one a namespace source holds off or holds on as an
    admin's, for a switch off or for none. `earlier` is the assignments before the one
    counted: the first makes the source, of a listed origin, so it holds its switch on by
    that default unless it sent one, and each one after it changes the switch."""
    _assigned_controls(monkeypatch, registry)
    monkeypatch.setattr(settings, SETTING, "document")
    for call in earlier[:1]:
        assert _assign(**call).created is True
    for call in earlier[1:]:
        assert _assign(**call).changed is True
    read = registry.read_states_across
    seen: list[list[str]] = []  # the names of the sources each read asks for

    async def counted(sources: dict[Any, str], **kw: Any) -> dict[Any, Any]:
        seen.append(sorted(key[2] for key in sources))
        return await read(sources, **kw)

    monkeypatch.setattr(registry, "read_states_across", counted)
    _preview(**sent)
    assert seen == [["notes"]] * reads
    _assign(**sent)
    assert seen == [["notes"]] * (2 * reads)


def test_a_first_assignment_of_a_listed_origin_mines(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _assigned_controls(monkeypatch, registry)
    monkeypatch.setattr(settings, SETTING, "document")
    out = _assign()
    assert [a.served for a in _mining(out)] == [True]
    assert json.loads(kept["inserted"][0].mining_json)["mine_decisions"] is True


def test_a_first_assignment_before_the_fleet_stores_no_switch(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a default the fleet cannot keep yet is stored, or is skipped without the
    answer naming `mining_default_unset` in `degraded`."""
    kept = _assigned_controls(monkeypatch, registry)
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        assigned.degradations, "partial", lambda op, effect, *_: noted.append((op, effect))
    )
    registry.fleet_behind.add(mining.DECISION_MINING_MIGRATION)
    out = _assign()
    assert out.created is True and _mining(out) == [] and kept["inserted"] == []
    assert noted == [("knowledge.source.worker_assign", "mining_default_unset")]
    # A sent switch waits for the fleet instead.
    registry.rows.clear()
    assert _refusal(mine_decisions=True)[0] == 503
    assert registry.rows == {}


def test_a_mirrored_assignment_s_mining_waits_for_the_fleet_to_mine_per_item(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored assignment stores a default or a sent switch before every live
    process mines a per-item document into the mirror, which an older build refuses on such
    a source: the default must be skipped and named `mining_default_unset`, a sent switch
    refused 503 with nothing written; or when that wait holds back an assignment of its
    namespace."""
    kept = _assigned_controls(monkeypatch, registry)
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        assigned.degradations, "partial", lambda op, effect, *_: noted.append((op, effect))
    )
    registry.fleet_behind.add(DECISION_SCOPE_MIGRATION)
    out = _assign(access="mirrored")
    assert out.created is True and kept["inserted"] == []
    assert "mine_decisions" not in [a.field for a in out.applied]
    assert noted == [("knowledge.source.worker_assign", "mining_default_unset")]
    # A later call that sends the switch waits too, and so does a first one.
    assert _refusal(generation=2, mine_decisions=True) == (503, "OVERLOADED")
    assert kept["written"] == []
    registry.rows.clear()
    assert _refusal(access="mirrored", mine_decisions=True)[0] == 503
    assert registry.rows == {}
    # An assignment of its namespace mines no per-item document, and takes its default.
    assert "mine_decisions" in [a.field for a in _assign().applied]
    assert len(kept["inserted"]) == 1
