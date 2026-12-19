"""Every governed rule that can widen names what makes the change again: a widening record
is a restore's audit event, and its `redo` is the op or route an operator runs to make the
change again after a restore drops it (`server/core/governance_fields.py`)."""

from __future__ import annotations

import pytest

from server.core import governance_fields as gf

RULES = {
    **{f"{table}.{name or 'row'}": rule for (table, name), rule in gf.GOVERNED_FIELDS.items()},
    **{f"setting {name}": rule for name, rule in gf.GOVERNED_SETTINGS.items()},
    **{f"override {kind}": rule for kind, (_, rule) in gf.OVERRIDE_LIMITS.items()},
}


@pytest.mark.parametrize("name", sorted(RULES))
def test_a_rule_that_can_widen_names_its_redo_or_why_it_has_none(name: str) -> None:
    rule = RULES[name]
    if rule.kind == "any_restrictive":  # every change restricts: nothing to make again
        assert not rule.redo and not rule.no_redo, name
        return
    assert bool(rule.redo) != bool(rule.no_redo), (
        f"{name} can widen: name the op or route that makes the change again in `redo`, "
        "or say in `no_redo` why none does"
    )
