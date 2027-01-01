"""The label of a row a derivation leg writes (`labels.derive_label`): computed for no
request from what each source row passes on, the entries of its namespace with its default
label's and everything its own label carries. What every reader of the target reaches
anyway is dropped, as a removal when a rule drops it; a removal a source carries stays. A
source of an access mirror, or one whose label carries items, refuses: a derived row
carries neither.

The world: `t`'s default label is `k`; rows of `t` and `s` feed a row written into `t` or
`u`; `n` is granted to everyone in the org."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core.errors import DerivedFromMirrorError, OverloadedError
from server.core.label_scope import ItemRef, TargetGrants
from server.memory.app import labels, run_reads

ORG = "acme"
MIRROR = "acl-0123456789abcdef01234567"
DEFAULT_LABELS = {"t": ("k",)}


def _row(namespace: str = "t", **columns: Any) -> Any:
    base = {"input_namespaces": [], "reach_removed": [], "label_set_id": 0}
    return SimpleNamespace(namespace=namespace, **{**base, **columns})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The label state; `ready` says whether every build stores labelled rows, and
    `sets` holds each shadow's label sets, which a test fills."""
    state: dict[str, Any] = {"ready": True, "sets": {}}

    async def label_state(org: str, names: Any, **_: Any) -> dict[str, NamespaceLabelFacts]:
        out = {n: NamespaceLabelFacts(default_label=DEFAULT_LABELS.get(n, ())) for n in names}
        return out | {k: NamespaceLabelFacts() for n in names for k in DEFAULT_LABELS.get(n, ())}

    async def target_grants(org: str, target: str, names: Any) -> TargetGrants:
        return TargetGrants(
            target,
            default_label=frozenset(DEFAULT_LABELS.get(target, ())),
            granted_everyone=frozenset({"n"}) & set(names),
        )

    async def ready() -> bool:
        return bool(state["ready"])

    async def shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
        return {s: SimpleNamespace(sets=state["sets"].get(s, ()), capped=False) for s in shadows}

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {i: (ItemRef(MIRROR, "https://docs.example.com/1"),) for i in ids}

    monkeypatch.setattr(run_reads, "label_state", label_state)
    monkeypatch.setattr(namespace_labels, "target_grants", target_grants)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "item_sets", item_sets)
    return state


async def test_a_row_derived_in_its_own_namespace_carries_the_namespaces_removal(
    world: Any,
) -> None:
    """Fails when a decision mined from a document of `t`, whose default label `k` every
    write into `t` drops, leaves the removal out: once `k` leaves `t`'s default label, the
    decision would still reach readers outside `k`."""
    label = await labels.derive_label(ORG, "t", [_row()])
    assert (label.entries, label.reach_removed) == ((), ("k#0:default_label",))
    assert (label.writer_rule, label.writer_kind) == ("bot", "workload")


async def test_a_row_derived_into_another_namespace_names_every_source(world: Any) -> None:
    label = await labels.derive_label(ORG, "u", [_row("t"), _row("s")])
    assert (label.entries, label.reach_removed) == (("k#0", "s#0", "t#0"), ())
    assert label.stored_apart


async def test_what_a_source_carries_stays_in_the_label_or_its_removals(world: Any) -> None:
    row = _row(reach_removed=["n#0:everyone"])
    label = await labels.derive_label(ORG, "t", [row])
    assert (label.entries, label.reach_removed) == ((), ("k#0:default_label", "n#0:everyone"))
    world["sets"]["t~derived"] = (SimpleNamespace(label_set_id=7, item_set_id=0, item_count=0),)
    shadow = _row("t~derived", input_namespaces=["r#0"], label_set_id=7)
    label = await labels.derive_label(ORG, "t", [shadow])
    assert (label.entries, label.reach_removed) == (("r#0",), ("k#0:default_label",))


async def test_a_source_of_a_mirror_or_with_items_refuses(world: Any) -> None:
    """Fails when a derived row is stored from a per-item document or from a row whose
    label carries items: its readers would not be checked against each item's list."""
    with pytest.raises(DerivedFromMirrorError):
        await labels.derive_label(ORG, "t", [_row(MIRROR)])
    world["sets"]["t~derived"] = (SimpleNamespace(label_set_id=7, item_set_id=70, item_count=1),)
    with pytest.raises(DerivedFromMirrorError):
        await labels.derive_label(ORG, "t", [_row("t~derived", label_set_id=7)])


async def test_a_row_derived_into_a_mirror_from_its_own_documents_names_no_mirror(
    world: Any,
) -> None:
    """Fails when a decision mined from a per-item document into the document's own mirror
    is refused, or one mined there from another mirror's document is not."""
    label = await labels.derive_label(ORG, MIRROR, [_row(MIRROR)])
    assert (label.entries, label.reach_removed, label.stored_apart) == ((), (), False)
    other = "acl-76543210fedcba9876543210"
    with pytest.raises(DerivedFromMirrorError):
        await labels.derive_label(ORG, MIRROR, [_row(MIRROR), _row(other)])


async def test_a_label_waits_for_every_build_to_store_it(world: Any) -> None:
    world["ready"] = False
    with pytest.raises(OverloadedError):
        await labels.derive_label(ORG, "t", [_row()])
    plain = await labels.derive_label(ORG, "s", [_row("s")])
    assert (plain.entries, plain.reach_removed) == ((), ())


@pytest.mark.parametrize(
    ("source", "target", "removed"),
    [("n", "u", "n#0:everyone"), ("k", "t", "k#0:default_label")],
)
async def test_a_row_derived_from_a_namespace_every_reader_reads_names_none(
    world: Any, source: str, target: str, removed: str
) -> None:
    """Fails when a row derived into another namespace (a decision mined `--into repo`)
    from one every reader of the target reads anyway, through a grant to everyone (`n`) or
    the target's default label (`k` for `t`), names the source: such a decision would not
    be mined, though it keeps no reader of the target from the document. The source is
    dropped as a removal instead."""
    label = await labels.derive_label(ORG, target, [_row(source)])
    assert (label.entries, label.reach_removed) == ((), (removed,))
    assert not label.stored_apart
