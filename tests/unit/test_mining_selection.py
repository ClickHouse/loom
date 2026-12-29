"""What a source's mining options pick to mine: a selection of containers by field and the
facet rules that exclude a document (`mining.not_mined_for`), how the stored options read
(`MiningOptions.parse`), how an add stores them and an update patches them
(`merge_mining`, `mining` on `knowledge.source.add` and `knowledge.source.update`, a
namespace administrator's alone) and what the `decision_mining` pass skips for them, an
update that lands mid-pass included.
The pass runs over the in-memory world of test_decision_mining_pass.py, the add and the
update over the source ops' registries."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.core.errors import (
    AuthInsufficientError,
    BadConfigError,
    OverloadedError,
    ValidationError,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceMiningOptions,
    KnowledgeSourceMiningSelect,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import mining, slack
from server.knowledge.domain.source_controls import (
    MINING_SELECT_FIELDS,
    MiningOptions,
    merge_mining,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, copy_tag
from server.knowledge.workers.decision_mining import outcome
from server.operations.base import Role
from tests.unit.test_decision_mining_pass import NOW, _known, _World
from tests.unit.test_decision_mining_pass import NS as HOME
from tests.unit.test_decision_mining_pass import ORG as MINED_ORG
from tests.unit.test_decision_mining_pass import world as world  # the fixture
from tests.unit.test_knowledge_sources import ACK, ATTESTED, FOLDER, NS, ORG, _Governed, _Store
from tests.unit.test_knowledge_sources import _add as add_input
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_source_uri_prefix import _assigned

CHANNEL = "C024BE91L"
THREAD = slack.thread_address("T0ACME001", CHANNEL, "1700000000.000100")
ISSUE_TAGS = ("team:ENG", "project:Payments", "label:bug", "label:billing")
REPO_TAGS = ("repository:acme/api", "state:open", "label:bug")


def _options(**kw: Any) -> MiningOptions:
    return MiningOptions(
        select={f: frozenset(v) for f, v in kw.pop("select", {}).items()},
        exclude=tuple((f, frozenset(v)) for f, v in kw.pop("exclude", [])),
        **kw,
    )


# --- Selection and exclusion ---


@pytest.mark.parametrize(
    ("kind", "uri", "tags", "select", "why"),
    [
        ("slack", THREAD, (), {"channels": [CHANNEL]}, ""),
        ("slack", THREAD, (), {"channels": ["C0OTHER01"]}, mining.NOT_SELECTED),
        ("linear", "linear://ENG-1", ISSUE_TAGS, {"projects": ["Payments"]}, ""),
        ("linear", "linear://ENG-1", ISSUE_TAGS, {"projects": ["payments"]}, mining.NOT_SELECTED),
        ("linear", "linear://ENG-1", ISSUE_TAGS, {"labels": ["feature", "billing"]}, ""),
        (
            "linear",
            "linear://ENG-1",
            ISSUE_TAGS,
            {"projects": ["Payments"], "labels": ["feature"]},
            mining.NOT_SELECTED,
        ),
        ("github", "github://acme/api/issues/1", REPO_TAGS, {"projects": ["acme/api"]}, ""),
        ("github", "github://acme/api/issues/1", REPO_TAGS, {"labels": ["bug"]}, ""),
        # A field the kind does not record reads as unset: the update refuses it, so only a
        # later build stores one.
        ("linear", "linear://ENG-1", ISSUE_TAGS, {"channels": [CHANNEL]}, ""),
    ],
    ids=[
        "channel",
        "other-channel",
        "project",
        "project-matched-exactly",
        "any-label",
        "every-field",
        "repository",
        "github-label",
        "field-not-recorded",
    ],
)
def test_a_selection_mines_a_document_in_one_container_of_every_field_named(
    kind: str, uri: str, tags: tuple[str, ...], select: dict[str, list[str]], why: str
) -> None:
    assert mining.not_mined_for(_options(select=select), kind, uri, tags, {}) == why


def test_no_option_mines_every_document() -> None:
    assert mining.not_mined_for(MiningOptions(), "linear", "linear://ENG-1", ISSUE_TAGS, {}) == ""


def test_a_facet_rule_excludes_the_documents_holding_one_of_its_values_alone() -> None:
    options = _options(exclude=[("status", ["draft", "wip"]), ("area", ["legal"])])

    def why(facets: dict[str, list[str]]) -> str:
        return mining.not_mined_for(options, "gdrive", "gdrive://f1", (), facets)

    assert why({"status": ["wip"]}) == mining.EXCLUDED
    assert why({"status": ["final"], "area": ["legal", "sales"]}) == mining.EXCLUDED
    assert why({"status": ["final"], "area": ["sales"]}) == ""
    assert why({}) == ""
    # Facets not derived at the document's revision: it waits, whatever it may hold.
    assert why(None) == mining.FACETS_PENDING
    assert mining.not_mined_for(MiningOptions(), "gdrive", "gdrive://f1", (), None) == ""
    selected = _options(select={"projects": ["Payments"]}, exclude=[("status", ["draft"])])
    assert mining.not_mined_for(selected, "linear", "linear://ENG-1", (), None) == (
        mining.NOT_SELECTED
    )


def test_the_selectable_fields_are_those_a_native_kind_records() -> None:
    def fields(kind: str) -> frozenset[str]:
        return mining.select_fields(
            KnowledgeSource(org=ORG, namespace=NS, name="s", kind=kind, source_id="id-s")
        )

    assert fields("slack") == {"channels"}
    assert fields("linear") == fields("github") == {"projects", "labels"}
    assert fields("gdrive") == frozenset()
    assert mining.select_fields(_assigned()) == frozenset()


def test_the_wire_the_stored_options_and_the_matching_name_the_same_fields() -> None:
    assert set(mining.SELECT_FIELDS) == MINING_SELECT_FIELDS
    assert set(KnowledgeSourceMiningSelect.model_fields) == MINING_SELECT_FIELDS


# --- The stored options ---


def test_the_stored_options_read_leniently() -> None:
    stored = {
        "mine_decisions": True,
        "daily_budget_usd": 2.5,
        "quiet_period_s": 60,
        "select": {"channels": [CHANNEL]},
        "exclude": [{"facet": "status", "values": ["draft"]}],
    }
    parsed = MiningOptions.parse(json.dumps(stored))
    assert parsed == _options(
        daily_budget_usd=2.5,
        quiet_period_s=60,
        select={"channels": [CHANNEL]},
        exclude=[("status", ["draft"])],
    )
    assert (parsed.budget_usd(25.0), MiningOptions().budget_usd(25.0)) == (2.5, 25.0)
    assert MiningOptions.parse('{"daily_budget_usd": 0}').budget_usd(25.0) == 0.0
    # What no update writes reads as unset, and the source mines as by default.
    odd = {
        "daily_budget_usd": -1,
        "quiet_period_s": True,
        "select": {"channels": [], "labels": [3]},
        "exclude": [{"facet": 3, "values": ["x"]}, {"facet": "status", "values": []}],
    }
    assert MiningOptions.parse(json.dumps(odd)) == MiningOptions()
    assert MiningOptions.parse("") == MiningOptions.parse("not json") == MiningOptions()


def test_a_selection_field_this_build_does_not_match_reads_as_unset() -> None:
    """Fails when a field a later build selects by makes this one skip every document:
    no document of this build names such a container, a known field a later build matches
    for another kind included."""
    later = {"select": {"paths": ["docs/"], "channels": [CHANNEL]}}
    assert MiningOptions.parse(json.dumps(later)).select == {"channels": frozenset({CHANNEL})}
    parsed = MiningOptions.parse('{"select": {"mailboxes": ["support@example.com"]}}')
    assert parsed == MiningOptions()
    assert mining.not_mined_for(parsed, "slack", THREAD, (), {}) == ""
    other_kind = MiningOptions.parse('{"select": {"labels": ["x"]}}')
    assert other_kind.select == {"labels": frozenset({"x"})}
    assert mining.not_mined_for(other_kind, "slack", THREAD, (), {}) == ""
    assert mining.not_mined_for(other_kind, "linear", "linear://ENG-1", ISSUE_TAGS, {}) == (
        mining.NOT_SELECTED
    )


def test_an_update_of_one_option_keeps_the_others() -> None:
    stored = {
        "mine_decisions": True,
        "daily_budget_usd": 5.0,
        "select": {"channels": [CHANNEL]},
        "exclude": [{"facet": "status", "values": ["draft"]}],
        "later_build_key": 1,
    }
    assert merge_mining(stored, {"daily_budget_usd": 10.0}, []) == {
        **stored,
        "daily_budget_usd": 10.0,
    }
    # A reset budget reads as the deployment's.
    reset = merge_mining(stored, {}, ["daily_budget_usd"])
    assert "daily_budget_usd" not in reset and reset["select"] == stored["select"]
    assert MiningOptions.parse(json.dumps(reset)).budget_usd(25.0) == 25.0
    cleared = merge_mining(stored, {}, ["exclude"])
    assert MiningOptions.parse(json.dumps(cleared)).exclude == ()
    assert cleared["mine_decisions"] is True and cleared["later_build_key"] == 1
    # A list sent replaces the stored one whole.
    widened = merge_mining(stored, {"select": {"projects": ["Payments"]}}, [])
    assert widened["select"] == {"projects": ["Payments"]}


def test_a_field_both_sent_and_reset_is_refused() -> None:
    with pytest.raises(ValidationError) as refused:
        merge_mining({}, {"select": {"channels": [CHANNEL]}}, ["select", "exclude"])
    assert refused.value.extra["reason"] == "mining_reset_conflict"


# --- The wire model ---


def test_an_empty_exclusion_list_is_refused_with_the_reset_hint() -> None:
    with pytest.raises(InputError) as refused:
        KnowledgeSourceMiningOptions(exclude=[])
    assert 'send reset: ["exclude"] to clear the exclusions' in str(refused.value)


def test_a_selection_names_a_known_field_with_values() -> None:
    with pytest.raises(InputError, match="select names at least one field"):
        KnowledgeSourceMiningSelect()
    with pytest.raises(InputError, match="mailboxes"):
        KnowledgeSourceMiningSelect(mailboxes=["support@example.com"])  # type: ignore[call-arg]
    with pytest.raises(InputError):
        KnowledgeSourceMiningSelect(channels=[])


@pytest.mark.parametrize("usd", [-0.01, 100_000.01])
def test_a_budget_outside_its_bounds_is_refused(usd: float) -> None:
    with pytest.raises(InputError):
        KnowledgeSourceMiningOptions(daily_budget_usd=usd)


def test_what_an_update_sends_leaves_out_the_reset_and_the_unset_fields() -> None:
    sent = KnowledgeSourceMiningOptions(
        daily_budget_usd=5, select={"labels": ["bug"]}, reset=["exclude"]
    )
    assert sent.sent() == {"daily_budget_usd": 5.0, "select": {"labels": ["bug"]}}


# --- knowledge.source.update ---


def _native(fake: _Store, **kw: Any) -> KnowledgeSource:
    """A stored Drive source with a terms attestation: not rolling, so it mines."""
    config = {"folder_ids": [FOLDER]}
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id="id-design-decks",
        config=config,
        kind_options=ATTESTED,
        **kw,
    )
    fake.rows[(ORG, NS, src.name)] = src
    return src


def _set(src: KnowledgeSource, **kw: Any) -> Any:
    body = KnowledgeSourceUpdateInput(org=src.org, namespace=src.namespace, name=src.name, **kw)
    return asyncio.run(app.handle_knowledge_source_update(body))


@pytest.fixture
def reopened(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def reopen(org: str, source_id: str, reasons: Any, version: int, **_: Any) -> None:
        calls.append((org, source_id, tuple(reasons)))

    monkeypatch.setattr(app.mining_store, "reopen", reopen)
    return calls


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller writes the namespace and does not administer it."""

    async def writer_only(org: str, namespace: str, role: Role, **_: Any) -> bool:
        return role <= Role.WRITER

    async def refusal(message: str, *_: Any) -> AuthInsufficientError:
        return AuthInsufficientError(message)

    monkeypatch.setattr(app.authz, "row_in_scope", writer_only)
    monkeypatch.setattr(app.authz, "scope_refusal", refusal)


def test_an_update_patches_the_stored_options(
    fake: _Store, governed: _Governed, reopened: list[tuple[Any, ...]]
) -> None:
    """Fails when an update of one option drops another, when a value the source holds is
    written again, or when a changed exclusion leaves the documents it skipped skipped."""
    src = _native(fake)

    def stored() -> dict[str, Any]:
        return json.loads(governed.controls[src.name]["mining_json"])

    _set(src, mining={"daily_budget_usd": 5})
    assert stored() == {"daily_budget_usd": 5.0} and reopened == []
    rules = [{"facet": "status", "values": ["draft"]}]
    _set(src, mining={"quiet_period_s": 600, "exclude": rules})
    assert stored() == {"daily_budget_usd": 5.0, "quiet_period_s": 600, "exclude": rules}
    assert reopened == [(ORG, src.source_id, (mining.NOT_SELECTED, mining.EXCLUDED))]
    written = governed.count_of("insert controls")
    _set(src, mining={"daily_budget_usd": 5})  # held already: nothing is written
    assert governed.count_of("insert controls") == written and len(reopened) == 1
    # The exclusion sent again writes nothing, and reopens again: a retry after a reopen
    # that failed once the options were written.
    _set(src, mining={"exclude": rules})
    assert governed.count_of("insert controls") == written and len(reopened) == 2
    _set(src, mining={"reset": ["daily_budget_usd", "exclude"]})
    assert stored() == {"quiet_period_s": 600}
    assert len(reopened) == 3
    # The registration is not rewritten: a native source's switch stays on its row.
    assert fake.rows[(ORG, NS, src.name)] is src


def test_mining_options_are_a_namespace_administrator_s(
    fake: _Store, governed: _Governed, writer: None
) -> None:
    """Fails when a writer sets a source's spend or what it mines."""
    src = _native(fake)
    with pytest.raises(AuthInsufficientError):
        _set(src, mining={"daily_budget_usd": 100_000, "quiet_period_s": 0})
    assert src.name not in governed.controls


def test_mining_is_its_own_change(fake: _Store, governed: _Governed) -> None:
    src = _native(fake)
    with pytest.raises(ValidationError) as refused:
        _set(src, mining={"daily_budget_usd": 5}, mine_decisions=False)
    assert refused.value.extra["reason"] == "mining_alone"
    with pytest.raises(ValidationError) as refused:
        _set(src, mining={"daily_budget_usd": 5}, add_items=[{"type": "folder", "id": "2Qr"}])
    assert refused.value.extra["reason"] == "mining_alone"
    assert src.name not in governed.controls


def test_a_selection_field_the_source_does_not_record_is_refused(
    fake: _Store, governed: _Governed
) -> None:
    src = _native(fake)
    with pytest.raises(ValidationError) as refused:
        _set(src, mining={"select": {"channels": [CHANNEL]}})
    assert refused.value.extra["reason"] == "mining_select_field"
    assert refused.value.extra["fields"] == ["mining.select.channels"]
    assert src.name not in governed.controls


def test_mining_options_wait_for_every_process(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when options are written before every process mines within them, or when an
    assigned source's switch alone waits for that build too."""
    from server.auth import machines

    async def fleet_at(client: Any, migration: int) -> bool:
        return migration != mining.MINING_SPEND_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    src = _native(fake)
    with pytest.raises(OverloadedError):
        _set(src, mining={"daily_budget_usd": 5})
    assert src.name not in governed.controls
    assigned = _assigned()
    fake.rows[(assigned.org, assigned.namespace, assigned.name)] = assigned
    _set(assigned, mine_decisions=True)
    assert json.loads(governed.controls[assigned.name]["mining_json"]) == {
        "default_reason": "set_by_admin",
        "mine_decisions": True,
    }


def test_a_source_that_never_mines_takes_no_mining_options(
    fake: _Store, governed: _Governed
) -> None:
    # A per-item rolling source: its decisions would outlive its copies in the mirror.
    mirrored = dataclasses.replace(_native(fake), access=MIRRORED_ACCESS, kind_options={})
    fake.rows[(ORG, NS, mirrored.name)] = mirrored
    with pytest.raises(BadConfigError) as refused:
        _set(mirrored, mining={"daily_budget_usd": 5})
    assert refused.value.extra["reason"] == "mining"  # the field sent
    assert mirrored.name not in governed.controls


def test_a_rolling_source_takes_mining_options_with_its_mining_off(
    fake: _Store, governed: _Governed
) -> None:
    """Fails when an update of a rolling Drive source's mining options is refused, or
    turns its mining on: only an admin's explicit `mine_decisions: true` stamps
    `mining_enabled_at`."""
    rolling = dataclasses.replace(_native(fake), kind_options={}, mine_decisions=False)
    fake.rows[(ORG, NS, rolling.name)] = rolling
    _set(rolling, mining={"daily_budget_usd": 5})
    assert json.loads(governed.controls[rolling.name]["mining_json"]) == {"daily_budget_usd": 5.0}
    stored = fake.rows[(ORG, NS, rolling.name)]
    assert not stored.mine_decisions and not stored.mining_enabled_at


def test_an_assigned_source_sets_its_switch_and_options_together(
    fake: _Store, governed: _Governed, reopened: list[tuple[Any, ...]]
) -> None:
    src = _assigned()
    fake.rows[(src.org, src.namespace, src.name)] = src
    _set(src, mine_decisions=True, mining={"daily_budget_usd": 2})
    assert json.loads(governed.controls[src.name]["mining_json"]) == {
        "default_reason": "set_by_admin",
        "mine_decisions": True,
        "daily_budget_usd": 2.0,
    }
    # Its documents record no container a selection could name.
    with pytest.raises(ValidationError) as refused:
        _set(src, mining={"select": {"labels": ["bug"]}})
    assert refused.value.extra["reason"] == "mining_select_field"


# --- knowledge.source.add ---


# A page store source: never rolling, so it may mine. Its permission path is an
# acknowledgement, which a call no person sends stores due.
PAGES = {
    "kind": "notion",
    "config": {"page_ids": ["01234567-89ab-cdef-0123-456789abcdef"]},
    "collection_wide_ack": ACK,
}


def _add(**kw: Any) -> Any:
    return asyncio.run(app.handle_knowledge_source_add(add_input(**kw)))


def test_an_add_stores_its_mining_options_before_the_source_row(
    fake: _Store, governed: _Governed
) -> None:
    """Fails when an add's options are not in force by the source's first pass, or when
    a field named in reset is stored."""
    rules = [{"facet": "status", "values": ["draft"]}]
    sent = {"daily_budget_usd": 2, "exclude": rules, "reset": ["quiet_period_s"]}
    _add(**PAGES, mining=sent)
    row = governed.controls["design-decks"]
    assert json.loads(row["mining_json"]) == {
        "daily_budget_usd": 2.0,
        "default_reason": "origin_not_listed",
        "exclude": rules,
    }
    assert row["source_id"] == fake.rows[(ORG, NS, "design-decks")].source_id
    assert governed.order == ["controls", "source"]


def test_a_rolling_add_stores_its_mining_options_with_its_mining_off(
    fake: _Store, governed: _Governed
) -> None:
    """Fails when an add of a rolling Drive source refuses mining options, or when they
    turn its mining on without an explicit `mine_decisions: true`."""
    _add(mining={"daily_budget_usd": 2})
    added = fake.rows[(ORG, NS, "design-decks")]
    assert not added.mine_decisions and not added.mining_enabled_at
    assert json.loads(governed.controls[added.name]["mining_json"]) == {
        "daily_budget_usd": 2.0,
        "default_reason": "rolling",
    }


@pytest.mark.parametrize(
    ("kw", "error", "reason"),
    [
        (
            {**PAGES, "mining": {"select": {"channels": [CHANNEL]}}},
            ValidationError,
            "mining_select_field",
        ),
        # A connected Drive source is kept in the namespace's mirror, so never mined.
        (
            {"credential_mode": "connected", "mining": {"daily_budget_usd": 2}},
            BadConfigError,
            "mining",
        ),
        (
            {**PAGES, "mining": {"quiet_period_s": 0, "reset": ["quiet_period_s"]}},
            ValidationError,
            "mining_reset_conflict",
        ),
    ],
    ids=["select-field", "connected", "reset-conflict"],
)
def test_an_add_refuses_options_its_source_cannot_take(
    fake: _Store, governed: _Governed, kw: dict[str, Any], error: type[Exception], reason: str
) -> None:
    with pytest.raises(error) as refused:
        _add(**kw)
    assert refused.value.extra["reason"] == reason  # type: ignore[attr-defined]
    assert fake.rows == {} and governed.controls == {}


def test_a_writer_s_add_with_options_is_refused(
    fake: _Store, governed: _Governed, writer: None
) -> None:
    """Fails when a writer's add stores mining options: a shared-credential source, the
    only one that takes them, is a namespace administrator's to add."""
    with pytest.raises(AuthInsufficientError):
        _add(**PAGES, mining={"daily_budget_usd": 100_000})
    assert fake.rows == {} and governed.controls == {}


def test_an_add_with_options_waits_for_every_process(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import machines

    async def fleet_at(client: Any, migration: int) -> bool:
        return migration != mining.MINING_SPEND_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    with pytest.raises(OverloadedError):
        _add(**PAGES, mining={"daily_budget_usd": 2})
    assert fake.rows == {} and governed.controls == {}
    _add(**PAGES)  # an add with none does not wait
    assert "design-decks" not in governed.controls


# --- The pass ---


def _issues() -> KnowledgeSource:
    return KnowledgeSource(
        org=MINED_ORG,
        namespace=HOME,
        name="issues",
        kind="linear",
        source_id="00000000-0000-4000-8000-0000000000e1",
    )


def test_a_pass_skips_what_the_selection_leaves_out_and_mines_it_once_widened(
    world: _World,
) -> None:
    """Fails when a document outside the selection is mined, or when a document the old
    selection skipped stays skipped once a wider one reopens it."""
    src = _issues()
    world.sources = [src]
    world.controls_of(src, '{"select": {"projects": ["Payments"]}}')
    _known(world)
    world.write("i1", src=src, tags=[copy_tag(src), "project:Payments"])
    world.write("i2", src=src, tags=[copy_tag(src), "project:Search"])
    result = world.run()
    assert world.uris_mined() == ["i1"] and outcome(result)["left_out"] == 1
    left = world.table.of("i2", src.source_id)
    assert (left.state, left.reason) == ("skipped", mining.NOT_SELECTED)
    # Widened: the update reopens the skipped rows, and the next pass mines them.
    world.controls_of(src, '{"select": {"projects": ["Payments", "Search"]}}')
    asyncio.run(
        app.mining_store.reopen(MINED_ORG, src.source_id, (mining.NOT_SELECTED, mining.EXCLUDED), 1)
    )
    world.run()
    assert world.uris_mined() == ["i1", "i2"]


def test_a_widening_that_lands_mid_pass_reopens_what_the_pass_skipped_after_it(
    world: _World,
) -> None:
    """Fails when a pass skips a document by the options it read after the update that
    widened them had reopened the skipped rows: it would stay skipped until its document
    changed."""
    src = _issues()
    world.sources = [src]
    world.controls_of(src, '{"select": {"projects": ["Payments"]}}')
    _known(world)
    world.write("i1", src=src, tags=[copy_tag(src), "project:Payments"])
    world.write("i2", src=src, tags=[copy_tag(src), "project:Search"], said=NOW - timedelta(2))

    def widened(uri: str) -> None:
        # The update lands while i1 is mined: i2 is still pending, so the update's own
        # reopen leaves it, and the pass then judges it by the options it read.
        world.controls_of(src, '{"select": {"projects": ["Payments", "Search"]}}')

    world.answer = widened
    result = world.run()
    assert world.uris_mined() == ["i1"] and result.left_out == 1
    assert world.table.of("i2", src.source_id).state == "pending"
    world.answer = None
    world.run()
    assert world.uris_mined() == ["i1", "i2"]


def test_options_unchanged_through_the_pass_leave_its_skips(world: _World) -> None:
    src = _issues()
    world.sources = [src]
    world.controls_of(src, '{"select": {"projects": ["Payments"]}}')
    _known(world)
    world.write("i2", src=src, tags=[copy_tag(src), "project:Search"])
    world.run()
    left = world.table.of("i2", src.source_id)
    assert (left.state, left.reason) == ("skipped", mining.NOT_SELECTED)


def test_a_pass_skips_a_document_a_facet_rule_excludes_and_mines_the_others(
    world: _World,
) -> None:
    src = world.sources[0]
    world.controls_of(src, '{"exclude": [{"facet": "status", "values": ["draft"]}]}')
    _known(world)
    for uri, status in [("d1", "draft"), ("d2", "final"), ("d3", "")]:
        world.write(uri)
        if status:
            world.facets[(HOME, uri)] = {"status": [status]}
    result = world.run()
    assert sorted(world.uris_mined()) == ["d2", "d3"] and result.left_out == 1
    skipped = world.table.of("d1")
    assert (skipped.state, skipped.reason, skipped.tries) == ("skipped", mining.EXCLUDED, 0)
    # One read of the facet the rule names, for the chosen documents.
    assert world.facet_reads == ["status"]


def test_a_document_whose_facets_are_not_derived_at_its_revision_waits_for_them(
    world: _World,
) -> None:
    """Fails when a source with exclusion rules judges a document before its facets are
    derived at its revision: with its derive pending, d1 would be mined though it holds an
    excluded value; on its older revision's facets, d2 would stay skipped once its new
    revision no longer holds one."""
    src = world.sources[0]
    world.controls_of(src, '{"exclude": [{"facet": "status", "values": ["draft"]}]}')
    _known(world)
    world.write("d1")
    world.derived[(HOME, "d1")] = (1, "pending")  # its derive failed: no facet written
    world.write("d2")
    world.write("d2", revision="r2")
    world.derived[(HOME, "d2")] = (1, "current")
    world.facets[(HOME, "d2")] = {"status": ["draft"]}  # its first revision's
    result = world.run()
    assert world.mined == [] and (result.waiting, result.left_out) == (2, 0)
    for uri in ("d1", "d2"):
        row = world.table.of(uri)
        assert (row.state, row.reason, row.tries) == ("waiting", mining.FACETS_PENDING, 0)
    # Both derived at their revisions: d1 holds the excluded value, d2 no longer does.
    world.derived.clear()
    world.facets = {(HOME, "d1"): {"status": ["draft"]}, (HOME, "d2"): {"status": ["final"]}}
    world.shift += timedelta(seconds=mining.FIRST_WAIT_S)
    result = world.run()
    assert world.uris_mined() == ["d2"] and result.left_out == 1
    assert (world.table.of("d1").state, world.table.of("d1").reason) == (
        "skipped",
        mining.EXCLUDED,
    )
