"""A skill.get that finds nothing answers one body, whatever was asked.

An unknown built-in name and every `kind="team"` read answer `found=false` with every
other field empty. The body echoes no argument and carries no fact of the server, so a
reader learns nothing from it. These tests fail when any such read answers anything
else.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.identity.api.models_skills import SkillGetInput, SkillGetOutput
from server.identity.app import skills
from server.settings import settings

MISSING = {
    "found": False,
    "namespace": "",
    "name": "",
    "kind": "",
    "description": "",
    "frontmatter": {},
    "notice": "",
    "content": "",
    "files": [],
    "origin": {"source": {"repo": "", "path": "", "commit": ""}},
    "build_commit": "",
}

READS: list[dict[str, Any]] = [
    # An unknown built-in name.
    {"name": "no-such-skill", "kind": "builtin"},
    {"name": "", "kind": "builtin"},
    {"name": "LOOM", "kind": "builtin"},
    {"name": "loom/reference.md", "kind": "builtin"},
    # A skill the repository tracks and the image does not hold.
    {"name": "loom-status", "kind": "builtin", "include_files": True},
    {"name": "no-such-skill", "kind": "builtin", "path": "reference.md"},
    # Every team read, the name of a built-in included: no namespace holds a skill.
    {"name": "loom", "kind": "team"},
    {"name": "loom-memory", "kind": "team", "include_files": True},
    {"name": "loom-code", "kind": "team", "path": "reference.md"},
    {"name": "deploy-notes", "kind": "team"},
    # The default kind is `team`.
    {"name": "loom"},
]


@pytest.fixture(autouse=True)
def _a_build_with_a_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    # A found skill carries the commit, so an empty one below is the missing body's own.
    monkeypatch.setattr(settings, "build_commit", "abc1234")


def _get(**fields: Any) -> SkillGetOutput:
    return asyncio.run(skills.handle_skill_get(SkillGetInput(org="o", namespace="n", **fields)))


@pytest.mark.parametrize("fields", READS, ids=[str(sorted(r.items())) for r in READS])
def test_a_read_that_finds_nothing_answers_the_one_empty_body(fields: dict[str, Any]) -> None:
    assert _get(**fields).model_dump() == MISSING


def test_every_missing_answer_is_the_same_bytes() -> None:
    assert {_get(**fields).model_dump_json() for fields in READS} == {
        SkillGetOutput().model_dump_json()
    }
    assert set(MISSING) == set(SkillGetOutput.model_fields)


def test_the_default_kind_is_team_so_a_name_alone_never_reads_a_built_in() -> None:
    assert SkillGetInput(org="o", namespace="n", name="loom").kind == "team"
    assert _get(name="loom", kind="builtin").found is True
    assert _get(name="loom").found is False
