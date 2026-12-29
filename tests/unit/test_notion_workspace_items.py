"""A page store source's `workspace` item and its exclusions (`exclude_data_source`,
`exclude_creator`): the rules on which items go together, the form each is stored in, the
fleet gate on every add and update that stores one, the full sync an exclusion change
asks for, and the refusal of a database's id where a data source's belongs."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from server.auth import machines
from server.clients import notion
from server.core.errors import BadConfigError, LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceCheckInput,
    KnowledgeSourceListInput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_gates, source_probes
from server.knowledge.app import sources as app
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.sources import (
    MAX_NOTION_EXCLUSIONS,
    NOTION_WORKSPACE_MIGRATION,
    KnowledgeSource,
    fits_id_list,
    id_list_config,
    notion_item_rules,
    parse_items,
)
from server.settings import settings
from tests.unit.test_knowledge_sources import ACK, NS, ORG, REAL_PROBE, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

TOKEN = "ntn_integration_token_for_tests"
DS = "33333333-3333-4333-8333-333333333333"
DS_HEX = DS.replace("-", "")
DS_LINK = f"https://www.notion.so/acme/Rows-{DS_HEX}?v=0123456789abcdef0123456789abcdef"
DB = "22222222-2222-4222-8222-222222222222"
DB_SOURCES = ["44444444-4444-4444-8444-444444444444", "55555555-5555-4555-8555-555555555555"]
PERSON = "66666666-6666-4666-8666-666666666666"
PAGE = "11111111-1111-4111-8111-111111111111"
ROLLOUT = ("OVERLOADED", "rollout_incomplete", 30)
WORKSPACE = {"type": "workspace"}


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The highest migration every live process runs, and each one a call asked about."""
    state: dict[str, Any] = {"at": NOTION_WORKSPACE_MIGRATION, "asked": []}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


@pytest.fixture
def store_answers(monkeypatch: pytest.MonkeyPatch, fake: _Store) -> list[str]:
    """The page store an exclusion's check reads: `DS` is a data source, `DB` a database
    holding two; every other id is not shared. Answers the paths read. The kind's probe
    keeps the items as sent, as the page store's does, and runs under the real `probe`,
    which checks the exclusions within its bound."""
    read: list[str] = []

    async def _probe(items: Any, config: Any, credential: Any) -> source_probes.Probe:
        return source_probes.Probe(documents=3, sample=["Handbook"])

    monkeypatch.setattr(source_probes, "probe", REAL_PROBE)
    monkeypatch.setitem(source_probes.PROBES, "notion", _probe)

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        read.append(path)
        if path == f"/data_sources/{DS}":
            return httpx.Response(200, json={"object": "data_source", "id": DS})
        if path == f"/databases/{DB}":
            held = [{"id": d, "name": "rows"} for d in DB_SOURCES]
            return httpx.Response(200, json={"object": "database", "id": DB, "data_sources": held})
        return httpx.Response(404, json={"object": "error", "code": "object_not_found"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(notion, "get_client", lambda: client)
    return read


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value.to_detail()


def _rollout(call: Any) -> tuple[Any, ...]:
    detail = _refusal(call)
    return (detail["code"], detail["reason"], detail["retry_after_s"])


def _added(items: list[dict[str, Any]], **kw: Any) -> Any:
    # Its permission path: an acknowledgement no person sends stores the source due.
    kw.setdefault("collection_wide_ack", ACK)
    body = _add(kind="notion", name="wiki", config=None, items=items, credential=TOKEN, **kw)
    return app.handle_knowledge_source_add(body)


def _update(**kw: Any) -> Any:
    body = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="wiki", **kw)
    return app.handle_knowledge_source_update(body)


def _stored(fake: _Store) -> KnowledgeSource:
    return fake.rows[(ORG, NS, "wiki")]


def _rule(items: list[dict[str, Any]], mode: str = "shared") -> str:
    with pytest.raises(BadConfigError) as e:
        notion_item_rules(items, credential_mode=mode)
    return str(e.value)


def test_each_rule_on_the_items_says_what_to_change() -> None:
    page = {"type": "page", "id": PAGE}
    creator = {"type": "exclude_creator", "id": PERSON}
    assert _rule([WORKSPACE, WORKSPACE]) == "items: one workspace item at most"
    assert _rule([WORKSPACE, page]) == (
        "items: a workspace item reads every shared page; remove the page and database items"
    )
    assert _rule([page, creator]) == "items: exclusions apply to a workspace item"
    many = [{"type": "exclude_creator", "id": f"{n:032x}"} for n in range(101)]
    assert _rule([WORKSPACE, *many]) == f"items: at most {MAX_NOTION_EXCLUSIONS} exclusion items"
    assert _rule([creator]) == "items: exclusions apply to a workspace item"
    assert _rule([], "shared") == "items: a page, a database or a workspace"
    assert _rule([WORKSPACE], "connected") == (
        "items: a workspace item reads with a shared integration token; a connected "
        "account reads its own pages"
    )
    notion_item_rules([WORKSPACE, creator], credential_mode="shared")
    notion_item_rules([page], credential_mode="connected")


def test_a_connected_add_of_a_workspace_item_is_refused_with_the_page_store_s_rule(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    detail = _refusal(_added([WORKSPACE], credential_mode="connected"))
    assert (detail["code"], detail["message"]) == (
        "BAD_CONFIG",
        "items: a workspace item reads with a shared integration token; a connected "
        "account reads its own pages",
    )
    assert fake.rows == {}


def test_a_workspace_source_has_no_id_list_form() -> None:
    items = parse_items("notion", [WORKSPACE, {"type": "exclude_creator", "id": PERSON}])
    assert items == [WORKSPACE, {"type": "exclude_creator", "id": PERSON}]
    assert not fits_id_list("notion", items)
    src = KnowledgeSource(
        org=ORG, namespace=NS, name="wiki", kind="notion", source_id="id-wiki", items=items
    )
    assert id_list_config(src) is None


@pytest.mark.parametrize("given", [DS, DS_HEX, DS_LINK], ids=["dashed", "bare", "link"])
def test_an_excluded_data_source_is_stored_as_its_dashed_id(given: str) -> None:
    items = parse_items("notion", [WORKSPACE, {"type": "exclude_data_source", "id": given}])
    assert items[1] == {"type": "exclude_data_source", "id": DS}


def test_an_excluded_data_source_that_names_no_id_is_refused() -> None:
    with pytest.raises(BadConfigError, match="exclude_data_source: a data source id or a link"):
        parse_items("notion", [WORKSPACE, {"type": "exclude_data_source", "id": "rows"}])


def test_a_database_s_id_stored_past_the_checked_exclusions_keeps_its_rows_out() -> None:
    ex = kind.Exclusions.of([{"type": "exclude_data_source", "id": DB}])
    held = DB_SOURCES[0]
    row = {
        "object": "page",
        "id": PAGE,
        "parent": {"type": "data_source_id", "data_source_id": held, "database_id": DB},
    }
    data_source = {
        "object": "data_source",
        "id": held,
        "parent": {"type": "database_id", "database_id": DB},
    }
    assert all(kind.excluded(o, ex) for o in (row, data_source, {"object": "database", "id": DB}))
    assert not kind.excluded({**row, "parent": {"type": "page_id", "page_id": PAGE}}, ex)


def test_a_page_an_excluded_creator_made_is_kept_out_under_the_item_s_index() -> None:
    """Fails when the rule a creator exclusion is noted under names the person, or names an
    item other than the first `exclude_creator` item that excludes the page's creator."""
    items = [
        WORKSPACE,
        {"type": "exclude_data_source", "id": DB},
        {"type": "exclude_creator", "id": PERSON},
        {"type": "exclude_creator", "id": PERSON},
    ]
    page = {"object": "page", "id": PAGE, "created_by": {"object": "user", "id": PERSON}}
    assert kind.excluded(page, kind.Exclusions.of(items))
    assert kind.creator_rule(page, items) == "creator:2"
    assert kind.creator_rule({**page, "created_by": {"id": PAGE}}, items) == ""
    assert kind.creator_rule({"object": "page", "id": PAGE}, items) == ""


def test_the_gate_reads_a_workspace_item_and_each_exclusion() -> None:
    page = [{"type": "page", "id": PAGE}]
    assert source_gates.gate_of("notion", page, {}, {}) < NOTION_WORKSPACE_MIGRATION
    assert source_gates.gate_of("notion", [WORKSPACE], {}, {}) == NOTION_WORKSPACE_MIGRATION
    creator = [{"type": "exclude_creator", "id": PERSON}]
    assert source_gates.gate_of("notion", creator, {}, {}) == NOTION_WORKSPACE_MIGRATION


def test_the_gate_migration_is_a_comment_only_file() -> None:
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [found] = migrations.glob(f"{NOTION_WORKSPACE_MIGRATION:03d}_*.sql")
    lines = [ln for ln in found.read_text().splitlines() if ln.strip()]
    assert lines and all(ln.startswith("--") for ln in lines)
    assert "NOTION_WORKSPACE_MIGRATION" in found.read_text()


def test_an_add_or_update_waits_for_the_fleet_and_goes_through_at_the_gate(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    fleet["at"] = NOTION_WORKSPACE_MIGRATION - 1
    assert _rollout(_added([WORKSPACE])) == ROLLOUT
    assert fake.rows == {} and NOTION_WORKSPACE_MIGRATION in fleet["asked"]
    fleet["at"] = NOTION_WORKSPACE_MIGRATION
    asyncio.run(_added([WORKSPACE]))
    assert _stored(fake).items == [WORKSPACE]
    fleet["at"] = NOTION_WORKSPACE_MIGRATION - 1
    creator = {"type": "exclude_creator", "id": PERSON}
    assert _rollout(_update(add_items=[creator])) == ROLLOUT
    assert _stored(fake).items == [WORKSPACE]
    fleet["at"] = NOTION_WORKSPACE_MIGRATION
    asyncio.run(_update(add_items=[creator]))
    assert _stored(fake).items == [WORKSPACE, creator]


def test_an_update_adding_an_exclusion_asks_for_a_full_sync(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    asyncio.run(_added([WORKSPACE]))
    fake.states.pop("wiki", None)
    asyncio.run(_update(add_items=[{"type": "exclude_data_source", "id": DS_LINK}]))
    assert _stored(fake).items == [WORKSPACE, {"type": "exclude_data_source", "id": DS}]
    detail = json.loads(fake.states["wiki"]["detail"])
    assert detail["full"] is True and detail["requested_at"]
    assert store_answers == [f"/data_sources/{DS}"]


@pytest.mark.parametrize("named", [DS, DS_HEX, DS_LINK], ids=["dashed", "bare", "link"])
def test_an_exclusion_is_removed_by_its_link_or_either_form_of_its_id(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str], named: str
) -> None:
    asyncio.run(_added([WORKSPACE, {"type": "exclude_data_source", "id": DS}]))
    asyncio.run(_update(remove_items=[{"type": "exclude_data_source", "id": named}]))
    assert _stored(fake).items == [WORKSPACE]


def test_removing_a_data_source_the_source_does_not_exclude_is_refused(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    asyncio.run(_added([WORKSPACE]))
    other = "77777777-7777-4777-8777-777777777777"
    detail = _refusal(_update(remove_items=[{"type": "exclude_data_source", "id": other}]))
    assert detail["code"] == "BAD_CONFIG"
    assert detail["message"] == f"not an item of the source: exclude_data_source:{other}"


def test_a_workspace_source_answers_no_data_sets_as_its_include(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    """Fails when a page store's workspace item reads as a tracker's, whose `include` is
    the data sets it reads."""
    assert asyncio.run(_added([WORKSPACE])).include == []
    creator = {"type": "exclude_creator", "id": PERSON}
    assert asyncio.run(_update(add_items=[creator])).include == []
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    [entry] = listed.sources
    assert (entry.items, entry.include) == ([WORKSPACE, creator], [])


def test_an_add_checks_its_exclusions_apart_from_the_items_its_probe_samples(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    creator = {"type": "exclude_creator", "id": PERSON}
    answer = asyncio.run(_added([WORKSPACE, {"type": "exclude_data_source", "id": DS}, creator]))
    assert (answer.probe.checked, answer.probe.sampled) == (1, False)
    assert store_answers == [f"/data_sources/{DS}"]


def test_a_check_or_a_rotate_weighs_its_sample_without_the_exclusions(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    """Fails when a check or a rotate counts a workspace source's exclusions among the
    items its probe samples from, so a sample that left nothing out answers `sampled`; or
    when either checks the exclusions, which only an add or update does."""
    excluded = [
        {"type": "exclude_data_source", "id": DS},
        {"type": "exclude_creator", "id": PERSON},
        {"type": "exclude_creator", "id": "88888888-8888-4888-8888-888888888888"},
    ]
    asyncio.run(_added([WORKSPACE, *excluded]))
    check = KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="wiki")
    checked = asyncio.run(app.handle_knowledge_source_check(check))
    assert checked.reachable and (checked.checked, checked.sampled) == (1, False)
    rotate = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="wiki", credential=TOKEN)
    rotated = asyncio.run(app.handle_knowledge_source_rotate(rotate))
    assert (rotated.probe.checked, rotated.probe.sampled) == (1, False)
    assert store_answers == [f"/data_sources/{DS}"]  # the add's check alone


def test_an_add_checks_its_exclusions_within_the_probe_s_bound(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the exclusions are checked under a bound of their own, so an add may
    take twice LOOM_KNOWLEDGE_SOURCE_PROBE_TIMEOUT_S."""
    monkeypatch.setattr(settings, "knowledge_source_probe_timeout_s", 0.5)

    async def _probe(items: Any, config: Any, credential: Any) -> source_probes.Probe:
        await asyncio.sleep(0.3)
        return source_probes.Probe(documents=3, sample=["Handbook"])

    async def _check(credential: Any, data_source_id: str) -> None:
        await asyncio.sleep(0.3)

    monkeypatch.setitem(source_probes.PROBES, "notion", _probe)
    monkeypatch.setattr(source_probes, "_excluded_data_source", _check)
    detail = _refusal(_added([WORKSPACE, {"type": "exclude_data_source", "id": DS}]))
    assert detail["code"] == "SOURCE_UNREACHABLE" and "within 0.5 s" in detail["message"]
    assert fake.rows == {}


def test_a_database_s_id_is_refused_with_its_data_sources(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    detail = _refusal(_added([WORKSPACE, {"type": "exclude_data_source", "id": DB}]))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "database_not_data_source")
    assert detail["database"] == DB and detail["data_sources"] == DB_SOURCES
    assert fake.rows == {}
    detail = _refusal(_added([WORKSPACE, {"type": "exclude_data_source", "id": PAGE}]))
    assert detail["message"] == f"exclude_data_source {PAGE}: not shared with the integration"


def test_replacing_the_workspace_item_with_a_page_drops_the_traversal_s_state(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    creator = {"type": "exclude_creator", "id": PERSON}
    asyncio.run(_added([WORKSPACE, creator]))
    walked = {
        kind.TRAVERSAL: kind.Traversal(generation=3, phase="listing").state(),
        kind.CHANGES: kind.Changes(since="2026-01-02T00:00:00.000Z").state(),
        kind.QUEUE: {DB: "db:"},
        kind.DATA_SOURCES: {DS: "|3"},
        kind.CHECKPOINT: "2026-01-02T00:00:00.000Z",
        # Every page the traversal knew, an excluded one among them.
        kind.CHILD_PAGES: {PAGE: "|3", DB_SOURCES[0]: f"{PAGE}|-3"},
    }
    fake.states["wiki"] = {"state_value": "", "detail": json.dumps(walked)}
    page = {"type": "page", "id": PAGE}
    asyncio.run(_update(add_items=[page], remove_items=[WORKSPACE, creator]))
    assert _stored(fake).items == [page]
    detail = json.loads(fake.states["wiki"]["detail"])
    assert sorted(walked.keys() & detail.keys()) == []
    assert detail["full"] is True
