"""Repository groups' pure rules: the name, the member list, the version, every
refusal text, and an edit's or a trunk access change's audit row as a reader gets it.

These tests fail when a name the wire accepts differs from the documented pattern, when the
dashboard client's bounds differ from the server's, when a member list keeps a duplicate, a
blank or the wrong order, when a version can go back, and when a refusal or an audit row
names a member or a branch it must only count or a refusal leaves out the next step.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.code.api.models_repo_groups import CodeRepoGroupDeleteInput, CodeRepoGroupSetInput
from server.code.domain.repo_groups import (
    DELETE_OP,
    GROUP_NAME_RE,
    MAX_DESCRIPTION_CHARS,
    MAX_GROUP_MEMBERS,
    MAX_MEMBER_CHARS,
    MIN_GROUP_MEMBERS,
    NAMING_OPS,
    SET_OP,
    audit_members,
    member_diff,
    next_version,
    normalise_members,
    refusal_text,
    scoped_audit_subject,
)
from server.erasure.domain.failure_reason import caller_audit_subject
from server.operations.registry import OPERATIONS_BY_NAME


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
    with pytest.raises(ValidationError):
        CodeRepoGroupSetInput(repo_group="g", members=[f"m{i}" for i in range(17)])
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


# Stored as the audit log stores it: key order and spacing are the writer's.
STORED = json.dumps(
    {
        "repo_group": "g",
        "members": ["a", "b", "c"],
        "added": ["c"],
        "removed": ["d"],
        "version": 7,
    }
)


# A trunk access change's row, which names the branches it wrote with the trunk.
ACCESS = "code.repo.set_access"
ACCESS_STORED = json.dumps({"namespace": "t", "join_policy": "closed", "applied_to": ["b1", "b2"]})


def test_an_audit_row_names_every_namespace_it_touched() -> None:
    assert audit_members(SET_OP, STORED) == {"a", "b", "c", "d"}
    assert audit_members(SET_OP, '{"members": ["a", 7, null], "added": "b"}') == {"a"}
    assert audit_members(SET_OP, "not json") == audit_members(SET_OP, "[1]") == set()
    assert audit_members(ACCESS, ACCESS_STORED) == {"b1", "b2"}
    # Another event naming the same fields names none.
    assert audit_members("memory.set", STORED) == audit_members(SET_OP, ACCESS_STORED) == set()


def test_a_reader_who_lists_every_member_gets_the_row_as_stored() -> None:
    assert scoped_audit_subject(SET_OP, STORED, {"a", "b", "c", "d", "e"}) == STORED
    assert scoped_audit_subject(SET_OP, "{}", ()) == "{}"
    assert scoped_audit_subject(ACCESS, ACCESS_STORED, {"b1", "b2"}) == ACCESS_STORED


def test_a_member_the_reader_cannot_list_is_counted_never_named() -> None:
    got = json.loads(scoped_audit_subject(SET_OP, STORED, {"a", "b"}))
    assert got == {
        "repo_group": "g",
        "members": ["a", "b"],
        "added": [],
        "removed": [],
        "version": 7,
        "hidden_members": 2,
    }
    assert json.loads(scoped_audit_subject(SET_OP, STORED, ()))["hidden_members"] == 4


def test_a_branch_the_reader_cannot_list_is_counted_never_named() -> None:
    got = json.loads(scoped_audit_subject(ACCESS, ACCESS_STORED, {"b2"}))
    assert got == {
        "namespace": "t",
        "join_policy": "closed",
        "applied_to": ["b2"],
        "hidden_branches": 1,
    }


@pytest.mark.parametrize("event", sorted(NAMING_OPS))
@pytest.mark.parametrize("stored", ["not json", "[1, 2]", '"a"', "", "null"])
def test_a_subject_that_is_not_an_object_is_withheld_whole(event: str, stored: str) -> None:
    assert scoped_audit_subject(event, stored, {"a"}) == "{}"


@pytest.mark.parametrize(
    ("event", "stored", "names", "count"),
    [
        (SET_OP, STORED, {"a", "b", "c", "d"}, "hidden_members"),
        (DELETE_OP, STORED, {"a", "b", "c", "d"}, "hidden_members"),
        (ACCESS, ACCESS_STORED, {"b1", "b2"}, "hidden_branches"),
    ],
)
def test_every_audit_reader_scopes_a_naming_row_and_the_default_withholds(
    event: str, stored: str, names: set[str], count: str
) -> None:
    assert OPERATIONS_BY_NAME[event].audit
    assert caller_audit_subject(event, stored, listed_members=frozenset(names)) == stored
    assert json.loads(caller_audit_subject(event, stored))[count] == len(names)
    # Another event naming the same fields is answered as stored.
    assert caller_audit_subject("memory.set", stored) == stored
