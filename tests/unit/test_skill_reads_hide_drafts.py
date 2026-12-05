"""A namespace's skill is answered only to a caller who may write to the namespace.

No revision is published by this build, and a draft, its count and its existence are
its writers' to read. These tests fail when a caller below WRITER gets a team row, a
count or a `found=true`, from any field of `skill.list` or `skill.get`.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.identity.api.models_skills import SkillGetInput, SkillGetOutput, SkillListInput
from server.identity.app import skills
from server.identity.app.skill_save import handle_skill_save
from server.settings import settings
from tests.unit import skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_store import Skills, folder, save_input

ALICE = principal("writer", subject="alice@example.com", service_account=False)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
# A writer of another namespace, who holds no role on this one.
OUTSIDER = principal("writer", namespaces=("elsewhere",), subject="oscar@example.com")
BELOW_WRITER = [VIEWER, OUTSIDER]
IDS = ["a viewer of the namespace", "a writer of another namespace"]


@pytest.fixture()
async def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    """One skill with a draft, and one a later build published and drafted again."""
    store = skill_store.install(monkeypatch)
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder("deploy-notes", "canary-draft-text")))
        served = await handle_skill_save(save_input(folder("runbook", "canary-served-text")))
    store.add("runbook", 2, "publish", 1, served.content_sha256, description="canary-served")
    with acting_as(ALICE):
        await handle_skill_save(save_input(folder("runbook", "canary-next-draft"), 1))
    return store


async def _list(auth: AuthInfo | None, **fields: Any) -> dict[str, Any]:
    with acting_as(auth):
        out = await skills.handle_skill_list(SkillListInput(org=ORG, namespace=NAMESPACE, **fields))
    return out.model_dump()


async def _get(auth: AuthInfo | None, **fields: Any) -> SkillGetOutput:
    with acting_as(auth):
        return await skills.handle_skill_get(SkillGetInput(org=ORG, namespace=NAMESPACE, **fields))


LISTS: list[dict[str, Any]] = [
    {"kind": "team"},
    {"kind": "team", "state": "all"},
    {"kind": "team", "state": "unpublished"},
    {"kind": "team", "state": "all", "open_draft_only": True},
    {"kind": "team", "state": "all", "query": "deploy"},
    {"kind": "team", "state": "all", "query": "canary"},
    {"kind": "team", "state": "all", "namespace_scope": "this"},
    {"kind": "team", "state": "all", "count_only": True},
    {"kind": "team", "state": "all", "open_draft_only": True, "count_only": True},
]


@pytest.mark.parametrize("auth", BELOW_WRITER, ids=IDS)
@pytest.mark.parametrize("fields", LISTS, ids=[str(sorted(f.items())) for f in LISTS])
async def test_a_caller_below_writer_lists_no_team_row_and_no_count(
    store: Skills, auth: AuthInfo, fields: dict[str, Any]
) -> None:
    answer = await _list(auth, **fields)
    assert answer == {"skills": [], "total": 0, "next_cursor": "", "namespaces_skipped": []}
    # The same listing answers the namespace's writer, so the rows were there to hide.
    assert (await _list(ALICE, **fields))["total"] > 0


@pytest.mark.parametrize("auth", BELOW_WRITER, ids=IDS)
async def test_a_caller_below_writer_lists_the_built_in_skills_alone(
    store: Skills, auth: AuthInfo
) -> None:
    answer = await _list(auth, state="all")
    assert [(s["kind"], s["name"]) for s in answer["skills"]] == [
        ("builtin", "loom"),
        ("builtin", "loom-code"),
        ("builtin", "loom-memory"),
    ]
    assert answer["total"] == 3


GETS: list[dict[str, Any]] = [
    {"name": "deploy-notes"},
    {"name": "deploy-notes", "revision": 1},
    {"name": "deploy-notes", "revision": 1, "include_files": True},
    {"name": "deploy-notes", "history": True},
    {"name": "deploy-notes", "path": "reference.md"},
    # A published skill too: this build serves no revision to a reader.
    {"name": "runbook"},
    {"name": "runbook", "revision": 1},
    {"name": "runbook", "revision": 2, "history": True},
    {"name": "no-such-skill"},
]


@pytest.mark.parametrize("auth", BELOW_WRITER, ids=IDS)
@pytest.mark.parametrize("fields", GETS, ids=[str(sorted(f.items())) for f in GETS])
async def test_a_caller_below_writer_reads_the_one_missing_body(
    store: Skills, auth: AuthInfo, fields: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "build_commit", "abc1234")
    answer = await _get(auth, **fields)
    assert answer.model_dump_json() == SkillGetOutput().model_dump_json()
    assert "canary" not in answer.model_dump_json()


async def test_with_sign_in_required_and_no_principal_nothing_is_read(
    store: Skills, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    assert (await _list(None, kind="team", state="all"))["total"] == 0
    assert (await _get(None, name="deploy-notes")).found is False
