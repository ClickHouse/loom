"""The label of a copy (`labels.label_for_copy`, `copy_ops`): a copy never carries its
source's label columns as stored, and computes its own from what the source row passes
on, so a removal the source carries stays in the copy's label or in its removals. A copy
a caller asks for (`memory.copy_to`, `memory.cross_promote`) leaves the source namespace
itself out, which the caller shares, and is stored as a labelled write is.

The world: `t`'s default label is `k`; a row of `t` is copied into `u`; `n` is granted to
everyone in the org."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope
from server.core.errors import LabelTooWideError
from server.core.label_scope import GrantFacts
from server.core.naming import shadow_of
from server.memory.app import copy_ops, copy_rules, labels, run_reads
from server.memory.domain.copy_outcome import Outcome
from server.memory.domain.labels import LabelSet, Pair, Principal
from server.memory.domain.run_reads import ServedEntry
from tests.unit.test_rmt_write_is_typed import _every_column_row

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


_LABEL_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed", "derived_from_run")


def _built(label: dict[str, Any] | None = None) -> dict[str, Any]:
    """The row a copy of a labelled source builds into `u`."""
    src = _every_column_row().model_copy(
        update={
            "input_namespaces": ["r#0"],
            "label_set_id": 77,
            "reach_removed": ["n#0:everyone"],
            "derived_from_run": "run-1",
        }
    )
    return copy_ops.copied_memory_row(
        src,
        org=src.org,
        namespace="u",
        agent="-",
        memory_key="k2",
        memory_id="22222222-2222-2222-2222-222222222222",
        version=7,
        value='"v"',
        from_memory_id=src.memory_id,
        from_namespace=src.namespace,
        actor="human:carol",
        label=label,
    )


def test_a_copy_resets_the_label_columns() -> None:
    """Fails when a copy carries the source's label columns as stored: a shadow's set id
    in another namespace names no set there."""
    row = _built()
    assert {c: row[c] for c in _LABEL_COLUMNS} == label_scope.head_defaults()
    label = LabelSet(("k#0",), ("n#0:everyone",), "bot", "workload")
    row = _built(labels.label_columns(label))
    assert {c: row[c] for c in _LABEL_COLUMNS} == labels.label_columns(label)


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


_PERSON = Principal("carol", "", "", "person", "person", "", "tok", "")


async def test_a_copy_a_caller_asks_for_leaves_the_source_namespace_out(world: Any) -> None:
    """Fails when a caller's own copy of a row of `t` into `u` names `t`, which the caller
    shares by asking, or drops what a reader of the row needs beside `t`: `k`, which
    `t`'s default label names, and the removal the row carries."""
    label = await labels.label_for_copy(ORG, _row(), "u", shared_by=_PERSON)
    assert (label.entries, label.reach_removed, label.writer_rule) == (("k#0",), (), "person")
    world["default_label"] = frozenset({"k"})
    row = _row(reach_removed=["n#0:everyone"])
    label = await labels.label_for_copy(ORG, row, "u", shared_by=_PERSON)
    assert (label.entries, label.reach_removed) == ((), ("k#0:default_label", "n#0:everyone"))


async def test_a_labelled_copy_a_caller_asks_for_is_stored_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller's copy that names a namespace is stored in the destination
    itself, before its label entries are written, or leaves the key's live version under
    the other name live beside it."""
    recorded: list[tuple[str, LabelSet]] = []
    other = SimpleNamespace(namespace="u", memory_key="k2")

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        recorded.append((target, label))

    async def key_pair(identity: Any, key: str, **_: Any) -> Pair[Any]:
        assert (identity.namespace, identity.agent, key) == ("u", "-", "k2")
        return Pair(served=other, hidden=(), live=(other,))

    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(copy_ops, "request_scope", lambda: None)
    src = _every_column_row()
    fields = {
        "org": src.org,
        "namespace": "u",
        "agent": "-",
        "memory_key": "k2",
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "version": 7,
        "value": '"v"',
        "from_memory_id": src.memory_id,
        "from_namespace": src.namespace,
        "actor": "human:carol",
    }
    label = LabelSet(("k#0",), (), "person", "person")
    row, superseded = await copy_ops._shared_row(src, label, **fields)
    assert (row["namespace"], row["input_namespaces"]) == (shadow_of("u"), ["k#0"])
    assert recorded == [("u", label)] and superseded == [other]
    # An unlabelled copy is stored in the destination, and writes no label state.
    row, superseded = await copy_ops._shared_row(src, None, **fields)
    assert (row["namespace"], row["input_namespaces"]) == ("u", [])
    assert len(recorded) == 1 and superseded == []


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
