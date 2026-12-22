"""A tracker source's team and workspace items (server/knowledge/domain/sources.py): how
each is read and stored, what makes two the same, the bounds of each type, the shapes no
source reads together, and the data sets a source reads."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.sources import KnowledgeSource

TEAM_ID = "0f4c8a9e-1b2d-4e5f-8a7b-6c5d4e3f2a1b"
PROJECT_ID = "7e3f9c10-8a2b-4d5e-b6f7-0123456789ab"


def _items(*raw: Any) -> list[dict[str, Any]]:
    return domain.parse_items("linear", list(raw), "items")


def _src(*items: dict[str, Any]) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="eng",
        name="tracker",
        kind="linear",
        source_id="id-tracker",
        config={},
        items=list(items),
    )


def test_a_team_is_stored_by_its_id_lower_cased_or_its_key_upper_cased() -> None:
    assert _items({"type": "team", "id": TEAM_ID.upper()}) == [{"type": "team", "id": TEAM_ID}]
    assert _items({"type": "team", "key": " eng "}) == [{"type": "team", "key": "ENG"}]


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "team"},
        {"type": "team", "id": TEAM_ID, "key": "ENG"},
        {"type": "team", "id": "not-a-uuid"},
        {"type": "team", "key": "far-too-long-a-key"},
        {"type": "team", "key": "EN G"},
        {"type": "team", "key": "ENG", "include": []},
        {"type": "team", "key": "ENG", "include": ["issues", "issues"]},
        {"type": "team", "key": "ENG", "include": ["comments"]},
        {"type": "workspace", "include": "issues"},
    ],
)
def test_a_malformed_tracker_item_is_refused(raw: dict[str, Any]) -> None:
    with pytest.raises(BadConfigError):
        _items(raw)


def test_include_is_stored_in_the_data_sets_order_and_left_out_when_it_is_the_default() -> None:
    picked = _items({"type": "team", "key": "ENG", "include": ["documents", "issues"]})
    assert picked == [{"type": "team", "key": "ENG", "include": ["issues", "documents"]}]
    default = list(reversed(domain.LINEAR_DEFAULT_INCLUDE))
    assert _items({"type": "workspace", "include": default}) == [{"type": "workspace"}]


def test_customer_requests_are_read_only_when_named() -> None:
    assert "customer_requests" not in domain.LINEAR_DEFAULT_INCLUDE
    assert kind.DEFAULT_INCLUDE == domain.LINEAR_DEFAULT_INCLUDE
    item = {"type": "team", "id": TEAM_ID, "include": ["issues", "customer_requests"]}
    assert domain.item_data_sets(item) == ("issues", "customer_requests")
    assert domain.item_data_sets({"type": "team", "id": TEAM_ID}) == domain.LINEAR_DEFAULT_INCLUDE


def test_a_team_sent_again_with_other_data_sets_is_the_same_item() -> None:
    held = {"type": "team", "id": TEAM_ID}
    sent = {"type": "team", "id": TEAM_ID, "include": ["issues"]}
    assert domain.item_key(held) == domain.item_key(sent)
    assert domain.item_key({"type": "team", "key": "ENG"}) == "team:key:ENG"
    assert domain.item_key({"type": "workspace", "include": ["issues"]}) == "workspace"


def test_each_item_type_has_its_own_bound() -> None:
    teams = [{"type": "team", "id": f"{n:08x}-0000-4000-8000-000000000000"} for n in range(100)]
    domain.check_item_counts("linear", teams, "items")
    with pytest.raises(BadConfigError, match="at most 100 team items"):
        domain.check_item_counts("linear", [*teams, {"type": "team", "key": "ENG"}], "items")
    with pytest.raises(BadConfigError, match="at most 1 workspace item for"):
        domain.check_item_counts("linear", [{"type": "workspace"}] * 2, "items")
    projects = [
        {"type": "project", "id": f"{n:08x}-0000-4000-8000-000000000000"} for n in range(21)
    ]
    with pytest.raises(BadConfigError, match="at most 20 project items"):
        domain.check_item_counts("linear", projects, "items")


@pytest.mark.parametrize(
    "items, mode, refused",
    [
        ([{"type": "team", "key": "ENG"}], "connected", "need a shared source"),
        (
            [{"type": "team", "key": "ENG"}, {"type": "project", "id": PROJECT_ID}],
            "shared",
            "not both",
        ),
        (
            [{"type": "workspace"}, {"type": "team", "key": "ENG"}],
            "shared",
            "remove the team items",
        ),
        ([{"type": "team", "key": "ENG"}, {"type": "team", "key": "OPS"}], "shared", ""),
        ([{"type": "project", "id": PROJECT_ID}], "connected", ""),
    ],
)
def test_tracker_items_no_source_reads_together_are_refused(
    items: list[dict[str, Any]], mode: str, refused: str
) -> None:
    if not refused:
        domain.check_tracker_items(items, credential_mode=mode)
        return
    with pytest.raises(BadConfigError, match=refused):
        domain.check_tracker_items(items, credential_mode=mode)


def test_a_team_source_is_never_stored_in_the_project_list_form() -> None:
    team = _src({"type": "team", "id": TEAM_ID})
    assert domain.id_list_config(team) is None
    assert domain.id_list_config(_src({"type": "project", "id": PROJECT_ID})) == {
        "project_ids": [PROJECT_ID]
    }


def test_a_source_reads_the_data_sets_its_items_name_between_them() -> None:
    src = _src(
        {"type": "team", "id": TEAM_ID, "include": ["issues"]},
        {"type": "team", "key": "OPS", "include": ["documents", "customer_requests"]},
    )
    assert domain.data_sets(src) == ("issues", "documents", "customer_requests")
    assert domain.reads_issues(src)
    projects = _src({"type": "project", "id": PROJECT_ID})
    assert domain.data_sets(projects) == () and not domain.reads_issues(projects)
    assert not domain.reads_issues(dataclasses.replace(src, kind="notion"))


def test_the_kind_reads_every_item_type_the_items_take() -> None:
    assert set(kind.SPEC.item_types) == {"project", "team", "workspace"}
    assert kind.team_ids(_src({"type": "workspace"})) is None
    two = _src(
        {"type": "team", "id": TEAM_ID, "include": ["projects"]}, {"type": "team", "id": PROJECT_ID}
    )
    assert kind.team_ids(two) == [TEAM_ID, PROJECT_ID]
    assert kind.issue_teams(two) == [PROJECT_ID]
    assert kind.issue_teams(_src({"type": "workspace", "include": ["projects"]})) == []
