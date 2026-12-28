"""A code op's audit row as a reader gets it: the code namespaces a repository group
edit's or a trunk access change's subject names, and that subject scoped to the names
`code.repos` lists to the reader.

These tests fail when an audit row names a member or a branch its reader must only count,
when a reader who lists every name gets the row other than as stored, or when an audit
reader answers such a row unscoped.
"""

from __future__ import annotations

import json

import pytest

from server.code.domain.audit_names import NAMING_OPS, audit_namespaces, scoped_audit_subject
from server.code.domain.repo_groups import DELETE_OP, SET_OP
from server.erasure.domain.failure_reason import caller_audit_subject
from server.operations.registry import OPERATIONS_BY_NAME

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
    assert audit_namespaces(SET_OP, STORED) == {"a", "b", "c", "d"}
    assert audit_namespaces(SET_OP, '{"members": ["a", 7, null], "added": "b"}') == {"a"}
    assert audit_namespaces(SET_OP, "not json") == audit_namespaces(SET_OP, "[1]") == set()
    assert audit_namespaces(ACCESS, ACCESS_STORED) == {"b1", "b2"}
    # Another event naming the same fields names none.
    assert (
        audit_namespaces("memory.set", STORED) == audit_namespaces(SET_OP, ACCESS_STORED) == set()
    )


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
    assert (
        caller_audit_subject(event, stored, org="acme", listed_namespaces=frozenset(names))
        == stored
    )
    assert json.loads(caller_audit_subject(event, stored, org="acme"))[count] == len(names)
    # Another event naming the same fields is answered as stored.
    assert caller_audit_subject("memory.set", stored, org="acme") == stored
