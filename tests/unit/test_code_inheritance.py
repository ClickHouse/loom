"""Whether a repository branch takes its trunk's readers (`server.code.domain.inheritance`):
the strictness of a join rule, the value an undecided branch is given, and the reason a
branch keeps its own readers, in the order `code.repos` names it."""

from __future__ import annotations

import itertools

import pytest

from server.code.domain import inheritance
from server.code.domain.inheritance import BranchAccess
from server.core.paths import MIGRATIONS_DIR

POLICIES = ("open", "approval", "closed")


def _access(
    field: bool | None = None,
    classification: str = "standard",
    join_policy: str | None = "open",
    *,
    configured: bool = False,
) -> BranchAccess:
    return BranchAccess(field, classification, join_policy, configured)


def test_the_gate_names_the_migration_that_adds_the_column() -> None:
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if "ADD COLUMN IF NOT EXISTS `inherits_trunk_access`" in path.read_text(encoding="utf-8")
    ]
    assert made == [f"{inheritance.INHERITANCE_MIGRATION:03d}_branch_inheritance.sql"]


@pytest.mark.parametrize(("branch", "trunk"), list(itertools.product(POLICIES, POLICIES)))
def test_a_join_rule_is_stricter_only_above_the_trunks(branch: str, trunk: str) -> None:
    assert inheritance.stricter(branch, trunk) == (POLICIES.index(branch) > POLICIES.index(trunk))


def test_the_column_reads_undecided_as_none() -> None:
    assert inheritance.field_of(inheritance.NO) is False
    assert inheritance.field_of(inheritance.YES) is True
    assert inheritance.field_of(inheritance.UNDECIDED) is None


@pytest.mark.parametrize(
    ("branch", "trunk", "value"),
    [
        (_access(), _access(), True),
        (_access(join_policy="approval"), _access(join_policy="closed"), True),
        (_access(join_policy="closed"), _access(join_policy="open"), False),
        (_access(classification="restricted"), _access(classification="restricted"), False),
        (_access(classification="restricted"), _access(), False),
        (_access(join_policy=None), _access(), False),
        (_access(), _access(join_policy=None), False),
    ],
    ids=[
        "equal",
        "looser",
        "stricter",
        "restricted",
        "restricted-branch",
        "unknown",
        "unknown-trunk",
    ],
)
def test_an_undecided_branch_is_given_no_on_a_restricted_or_stricter_one(
    branch: BranchAccess, trunk: BranchAccess, value: bool
) -> None:
    assert inheritance.decided_value(branch, trunk) is value


@pytest.mark.parametrize(
    ("branch", "trunk", "blocked"),
    [
        (_access(True), _access(), ""),
        (_access(False), _access(), "field"),
        # A registry row the refresher has not decided reads no.
        (_access(None), _access(), "undecided"),
        # An operator entry with no key takes the rule at each read.
        (_access(None, configured=True), _access(), ""),
        (_access(None, join_policy="approval", configured=True), _access(), "join_policy"),
        (_access(None, "restricted", configured=True), _access(None, "restricted"), "field"),
        # A maintainer's yes does not lift a stricter join rule or another classification.
        (_access(True, join_policy="closed"), _access(join_policy="approval"), "join_policy"),
        (_access(True, "restricted"), _access(), "classification"),
        (_access(True, "restricted"), _access(None, "restricted"), ""),
        (_access(True, join_policy=None), _access(), "unknown"),
        # The reason a maintainer cannot lift is named before the one they can.
        (_access(False, "restricted"), _access(), "classification"),
        (_access(None, join_policy="closed"), _access(), "join_policy"),
    ],
)
def test_a_branch_inherits_only_with_its_value_its_classification_and_no_stricter_join(
    branch: BranchAccess, trunk: BranchAccess, blocked: str
) -> None:
    assert inheritance.blocked_by(branch, trunk) == blocked
    assert inheritance.inherits(branch, trunk) is (blocked == "")
