"""The label of a copy (`labels.label_for_copy`, `copy_ops`): a copy never carries its
source's label columns as stored, and computes its own from what the source row passes
on, so a removal the source carries stays in the copy's label or in its removals.

The world: `t`'s default label is `k`; a row of `t` is copied into `u`; `n` is granted to
everyone in the org."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core.errors import LabelTooWideError
from server.core.label_scope import GrantFacts
from server.memory.app import copy_ops, copy_rules, labels, run_reads
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.run_reads import ServedEntry

ORG = "acme"


def _row(**columns: Any) -> Any:
    base = {"namespace": "t", "input_namespaces": [], "reach_removed": [], "memory_key": "a"}
    return SimpleNamespace(**{**base, **columns})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, frozenset[str]]:
    """`u`'s default label, which a test sets."""
    u: dict[str, frozenset[str]] = {"default_label": frozenset()}

    async def served(org: str, names: Any, **_: Any) -> list[ServedEntry]:
        assert set(names) == {"t"}
        return [ServedEntry("t"), ServedEntry("k")]

    async def grant_facts(org: str, target: str, names: Any) -> GrantFacts:
        assert target == "u"
        return GrantFacts(
            target,
            default_label=u["default_label"],
            granted_everyone=frozenset({"n"}) & set(names),
        )

    async def ready() -> bool:
        return True

    monkeypatch.setattr(run_reads, "entries_of", served)
    monkeypatch.setattr(namespace_labels, "grant_facts", grant_facts)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", ready)
    return u


def test_a_copy_resets_the_label_columns() -> None:
    """Fails when a copy carries the source's label columns as stored: a shadow's set id
    in another namespace names no set there."""
    assert {
        c: copy_ops._COPY_RESETS[c]
        for c in ("input_namespaces", "label_set_id", "reach_removed", "derived_from_run")
    } == {"input_namespaces": [], "label_set_id": 0, "reach_removed": [], "derived_from_run": ""}


def test_evidence_of_passes_on_the_holder_of_every_removal() -> None:
    row = _row(input_namespaces=["r#0"], reach_removed=["n#2:everyone", "k#0:default_label"])
    assert labels.evidence_of(row) == ("k#0", "n#2", "r#0")


async def test_a_default_label_entry_stays_in_the_copys_label(world: Any) -> None:
    """Fails when a copy of a row of `t` into `u` drops `k`, which `t`'s default label
    names and `u`'s does not: `u`'s readers outside `k` would be served it."""
    label = await labels.label_for_copy(ORG, _row(), "u")
    assert (label.entries, label.reach_removed) == (("k#0", "t#0"), ())


async def test_a_default_label_entry_the_destination_names_is_a_removal(world: Any) -> None:
    world["default_label"] = frozenset({"k"})
    label = await labels.label_for_copy(ORG, _row(), "u")
    assert (label.entries, label.reach_removed) == (("t#0",), ("k#0:default_label",))


async def test_a_removal_the_source_carries_stays_a_removal(world: Any) -> None:
    row = _row(reach_removed=["n#0:everyone"])
    label = await labels.label_for_copy(ORG, row, "u")
    assert (label.entries, label.reach_removed) == (("k#0", "t#0"), ("n#0:everyone",))


async def test_a_label_too_wide_copy_is_refused_by_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy whose label cannot be stored is reported by the error's code
    rather than the label rule that refused it, or fails the run."""

    async def too_wide(row: Any, **_: Any) -> Outcome:
        raise LabelTooWideError("too wide", namespaces=["r1", "r2"], limit=1, cause="width")

    monkeypatch.setattr(copy_rules, "copy_one", too_wide)
    out = await copy_rules._propose(_row(), Outcome("would_apply", "", "id-1"))
    assert out == Outcome("refused", "label_too_wide", "id-1")
