"""A key's live versions under a target and its derived shadow, as one request sees them
(`server.memory.domain.labels.Pair`), and the label a keyed write stores over them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.memory.domain import labels as rules
from server.memory.domain.labels import LabelSet

T = "acme"
SHADOW = naming.shadow_of(T)


def _row(namespace: str, version: int, *, set_id: int = 0, actor: str = "", **cols: Any) -> Any:
    return SimpleNamespace(
        namespace=namespace,
        version=version,
        label_set_id=set_id,
        reach_removed=cols.pop("reach_removed", []),
        input_namespaces=cols.pop("input_namespaces", []),
        actor=actor,
        **cols,
    )


def _scope(*readable: int) -> LabelScope:
    return LabelScope(targets=(T,), shadows={SHADOW: tuple(readable)} if readable else {})


def test_the_served_version_is_the_newest_admitted_one() -> None:
    target_row = _row(T, 5)
    shadow_row = _row(SHADOW, 9, set_id=11)
    pair = rules.pair_of([target_row, shadow_row], _scope(11))
    assert pair.served is shadow_row
    assert pair.hidden == ()
    assert pair.others(SHADOW) == (target_row,)


def test_a_version_the_scope_does_not_admit_is_hidden_and_never_served() -> None:
    target_row = _row(T, 5)
    shadow_row = _row(SHADOW, 9, set_id=11)
    pair = rules.pair_of([target_row, shadow_row], _scope())
    assert pair.served is target_row
    assert pair.hidden == (shadow_row,)
    # Once a row is stored under the target, the version under the shadow goes.
    assert pair.others(T) == (shadow_row,)


def test_a_key_whose_only_version_is_hidden_serves_nothing() -> None:
    shadow_row = _row(SHADOW, 9, set_id=11)
    pair = rules.pair_of([shadow_row], _scope(12))
    assert pair.served is None
    assert pair.hidden == (shadow_row,)


def test_after_a_rollback_the_newest_served_version_wins() -> None:
    older = _row(SHADOW, 7, set_id=11)
    newer = _row(T, 8)
    assert rules.pair_of([older, newer], _scope(11)).served is newer
    assert rules.pair_of([_row(T, 6), older], _scope(11)).served is older


def test_the_own_writer_clause_admits_only_on_a_table_whose_rows_carry_their_writer() -> None:
    mine = _row(SHADOW, 9, set_id=11, actor="user:alice")
    assert rules.pair_of([mine], _scope()).served is None
    assert rules.pair_of([mine], _scope(), own_actor="user:bob", table="loom.memory").served is None
    served = rules.pair_of([mine], _scope(), own_actor="user:alice", table="loom.memory").served
    assert served is mine
    assert "loom.documents" not in label_scope.OWN_ACTOR_COLUMNS
    assert (
        rules.pair_of([mine], _scope(), own_actor="user:alice", table="loom.documents").served
        is None
    )


def test_the_own_writer_clause_renders_on_the_writer_column_alone() -> None:
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(_scope(), params, own_actor="user:alice", table="loom.memory")
    assert "actor = {ls_o:String}" in sql
    assert params["ls_o"] == "user:alice"
    plain: dict[str, Any] = {}
    unchanged = label_scope.namespaces_sql(
        _scope(), plain, own_actor="user:alice", table="loom.chunks"
    )
    assert "actor" not in unchanged and "ls_o" not in plain


def _label(entries: tuple[str, ...], removed: tuple[str, ...] = ()) -> LabelSet:
    return LabelSet(
        entries=entries, reach_removed=removed, writer_rule="bot", writer_kind="registered_bot"
    )


def test_a_revision_keeps_the_replaced_versions_label() -> None:
    replaced = (("r1#1",), ("x#1:bot",))
    out = rules.stored_label(replaced, _label(("r2#1",)))
    assert out is not None
    assert out.entries == ("r1#1", "r2#1")
    assert out.reach_removed == ("x#1:bot",)
    assert out.writer_rule == "bot"


def test_a_write_over_an_unlabelled_version_stores_its_own_label() -> None:
    own = _label(("r2#1",))
    assert rules.stored_label(rules.UNLABELLED, own) is own
    assert rules.stored_label(rules.UNLABELLED, None) is None


def test_a_write_that_computes_no_label_keeps_the_replaced_one() -> None:
    out = rules.stored_label((("r1#1",), ()), None)
    assert out is not None and out.entries == ("r1#1",) and out.label_set_id != 0
    # A label no write computed names no writer.
    assert (out.writer_rule, out.writer_kind, out.checked) == ("", "", False)


def test_the_admitted_versions_are_those_the_scope_does_not_hide() -> None:
    target_row = _row(T, 5)
    shadow_row = _row(SHADOW, 9, set_id=11)
    pair = rules.pair_of([target_row, shadow_row], _scope())
    assert pair.admitted(pair.live) == (target_row,)
    assert pair.admitted(pair.others(T)) == ()


def test_a_summary_of_three_rows_carries_every_label_they_carry() -> None:
    members = [
        {"input_namespaces": ["r1#1"], "reach_removed": []},
        {"input_namespaces": ["r2#1", "r1#1"], "reach_removed": ["x#1:bot"]},
        {"input_namespaces": [], "reach_removed": []},
    ]
    joined = rules.joined(*(rules.row_label(m) for m in members))
    assert joined == (("r1#1", "r2#1"), ("x#1:bot",))
    assert rules.labelled(joined)
    assert not rules.labelled(rules.row_label(members[2]))


def test_a_union_past_the_width_limit_is_refused_naming_its_namespaces() -> None:
    """Fails when a revision stores a label wider than the limit a computed label is held
    to: each write may add up to the limit, so its versions would grow without bound."""
    replaced = (("r1#1", "r2#1"), ())
    out = rules.union(replaced, _label(("r3#1",)))
    refusal = rules.widened(out.entries, [replaced], 2)
    assert refusal == rules.Refusal("label_too_wide", ("r1", "r2", "r3"), cause="width")
    assert rules.widened(out.entries, [replaced], 3) is None


def test_a_union_that_adds_no_namespace_keeps_a_label_stored_under_a_higher_limit() -> None:
    """Fails when the limit refuses a write that widens nothing: a row stored before the
    limit was lowered could then not be revised at all, by a server-internal write either."""
    replaced = (("r1#1", "r2#1", "r3#1"), ())
    assert rules.widened(rules.union(replaced, _label(("r2#1",))).entries, [replaced], 2) is None
    kept = rules.stored_label(replaced, None)
    assert kept is not None and rules.widened(kept.entries, [replaced], 2) is None


def test_a_summary_wider_than_each_merged_row_and_the_limit_is_refused() -> None:
    members = [(("r1#1",), ()), (("r2#1",), ()), (("r3#1",), ())]
    joined = rules.joined(*members)
    assert rules.widened(joined[0], members, 2) is not None
    assert rules.widened(joined[0], members, 3) is None
    # One merged row as wide as the summary: the merge widens no label.
    assert rules.widened(joined[0], [*members, joined], 2) is None
