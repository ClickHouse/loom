"""Repository groups' pure rules: the name, the member list, the version and every
refusal text.

These tests fail when a name the wire accepts differs from the documented pattern, when the
dashboard client's bounds differ from the server's, when a member list keeps a duplicate, a
blank or the wrong order, when a version can go back, and when a refusal names a member
it must only count or leaves out the next step.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.code.api.models_repo_groups import CodeRepoGroupDeleteInput, CodeRepoGroupSetInput
from server.code.domain.repo_groups import (
    GROUP_NAME_RE,
    MAX_DESCRIPTION_CHARS,
    MAX_GROUP_MEMBERS,
    MAX_MEMBER_CHARS,
    MIN_GROUP_MEMBERS,
    member_diff,
    next_version,
    normalise_members,
    refusal_text,
)


@pytest.mark.parametrize("name", ["a", "a-b", "0x", "a" * 63, "orders-2", "9"])
def test_a_group_name_the_wire_accepts(name: str) -> None:
    assert CodeRepoGroupSetInput(repo_group=name, members=["x", "y"]).repo_group == name
    assert CodeRepoGroupDeleteInput(repo_group=name).repo_group == name


@pytest.mark.parametrize("name", ["-a", "A", "a_b", "a" * 64, "", "a b", "a.b"])
def test_a_group_name_the_wire_refuses(name: str) -> None:
    with pytest.raises(ValidationError):
        CodeRepoGroupSetInput(repo_group=name, members=["x", "y"])
    with pytest.raises(ValidationError):
        CodeRepoGroupDeleteInput(repo_group=name)


def test_the_member_list_is_bounded_on_the_wire() -> None:
    with pytest.raises(ValidationError):
        CodeRepoGroupSetInput(repo_group="g", members=["x"])
    assert (
        len(CodeRepoGroupSetInput(repo_group="g", members=[f"m{i}" for i in range(40)]).members)
        == 40
    )
    assert (
        len(CodeRepoGroupSetInput(repo_group="g", members=[f"m{i}" for i in range(64)]).members)
        == 64
    )
    with pytest.raises(ValidationError):
        CodeRepoGroupSetInput(repo_group="g", members=[f"m{i}" for i in range(65)])
    with pytest.raises(ValidationError):
        CodeRepoGroupSetInput(repo_group="g", members=["x", "y"], description="d" * 281)
    with pytest.raises(ValidationError):
        CodeRepoGroupSetInput(repo_group="g", members=["x", "y"], if_version=-1)
    assert CodeRepoGroupSetInput(repo_group="g", members=["x", "y"]).if_version is None


def test_the_dashboard_client_checks_the_bounds_the_server_takes() -> None:
    client = "frontend/src/api/repoGroups.ts"
    text = (Path(__file__).resolve().parents[2] / client).read_text()
    found = dict(re.findall(r"^export const (\w+) = (.+);$", text, re.M))
    expected = {
        "GROUP_NAME_PATTERN": GROUP_NAME_RE,
        "MIN_GROUP_MEMBERS": MIN_GROUP_MEMBERS,
        "MAX_GROUP_MEMBERS": MAX_GROUP_MEMBERS,
        "GROUP_DESCRIPTION_MAX": MAX_DESCRIPTION_CHARS,
    }
    bounds = {name: json.loads(found[name]) if name in found else None for name in expected}
    assert bounds == expected, f"edit {client} to match server/code/domain/repo_groups.py"


def test_members_are_stripped_deduplicated_and_kept_in_order() -> None:
    assert normalise_members([" b", "a", "b ", "", "  ", "c", "a"]) == ["b", "a", "c"]
    assert normalise_members(["", " "]) == []


def test_a_member_too_long_is_refused_on_the_wire() -> None:
    longest = "x" * MAX_MEMBER_CHARS
    assert CodeRepoGroupSetInput(repo_group="g", members=["ok", longest]).members[1] == longest
    with pytest.raises(ValidationError, match="at most 200 characters"):
        CodeRepoGroupSetInput(repo_group="g", members=["ok", longest + "x"])


def test_member_diff_keeps_each_lists_order() -> None:
    assert member_diff(["a", "b", "c"], ["d", "c", "a", "e"]) == (["d", "e"], ["b"])
    assert member_diff([], ["a", "b"]) == (["a", "b"], [])
    assert member_diff(["a", "b"], ["a", "b"]) == ([], [])


def test_the_next_version_never_goes_back() -> None:
    assert next_version(0, 1_000) == 1_000
    assert next_version(5_000, 1_000) == 5_001  # a clock behind the stored version
    assert next_version(1_000, 1_000) == 1_001
    stored = 0
    for now in (10, 10, 9, 50, 3):
        stored, prior = next_version(stored, now), stored
        assert stored > prior


@pytest.mark.parametrize(
    ("op", "named", "hidden", "readable", "expected"),
    [
        (
            "code.search",
            ["a", "b"],
            1,
            ["c", "d"],
            "code.search: repository group 'g' has members you cannot read: a, b; and 1 "
            "repository you cannot see; ask a maintainer of those repositories for access, or "
            "call again without repo_group (namespaces=[c, d] searches the members you can read)",
        ),
        (
            "code.grep",
            ["a"],
            0,
            ["c"],
            "code.grep: repository group 'g' has members you cannot read: a; ask a maintainer "
            "of those repositories for access, or call again without repo_group "
            "(namespaces=[c] searches the members you can read)",
        ),
        (
            "code.callers",
            ["a"],
            2,
            ["c"],
            "code.callers: repository group 'g' has members you cannot read: a; and 2 "
            "repositories you cannot see; ask a maintainer of those repositories for access, "
            "or call again without repo_group",
        ),
        (
            "code.symbol",
            [],
            2,
            ["c"],
            "code.symbol: repository group 'g' has 2 repositories you cannot see; ask a "
            "maintainer of those repositories for access, or call again without repo_group",
        ),
        (
            "code.search",
            [],
            1,
            [],
            "code.search: repository group 'g' has 1 repository you cannot see; ask a "
            "maintainer of those repositories for access, or call again without repo_group",
        ),
        # A service diagram draws the group itself, so a call without it draws nothing.
        (
            "code.diagram",
            ["a"],
            1,
            ["c"],
            "code.diagram: repository group 'g' has members you cannot read: a; and 1 "
            "repository you cannot see; ask a maintainer of those repositories for access",
        ),
    ],
)
def test_a_read_refusal(
    op: str, named: list[str], hidden: int, readable: list[str], expected: str
) -> None:
    assert refusal_text(op, "read", "g", named, hidden, readable) == expected


@pytest.mark.parametrize(
    ("named", "hidden", "expected"),
    [
        (
            ["a", "b"],
            2,
            "code.repo_group.set: you do not maintain these members of repository group 'g': "
            "a, b; and 2 repositories you cannot see; ask a maintainer of those repositories "
            "to make the change",
        ),
        (
            ["a"],
            0,
            "code.repo_group.set: you do not maintain these members of repository group 'g': "
            "a; ask a maintainer of those repositories to make the change",
        ),
        (
            [],
            2,
            "code.repo_group.set: you do not maintain 2 repositories of repository group 'g' "
            "that you cannot see; ask a maintainer of those repositories to make the change",
        ),
        (
            [],
            1,
            "code.repo_group.set: you do not maintain 1 repository of repository group 'g' "
            "that you cannot see; ask a maintainer of those repositories to make the change",
        ),
    ],
)
def test_a_maintain_refusal(named: list[str], hidden: int, expected: str) -> None:
    assert refusal_text("code.repo_group.set", "maintain", "g", named, hidden) == expected
