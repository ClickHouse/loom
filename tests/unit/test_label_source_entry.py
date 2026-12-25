"""What an entry a source carries in is labelled from (`labels.source_entry_declaration`):
a source whose card says `derived` takes the entry's own declaration and refuses an entry
that sends none; any other source takes the implicit `labels: []`, which an entry's own
declaration replaces, and which the label rules answer as `implicit`."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.core.errors import DerivationRequiredError
from server.memory.app import labels
from server.memory.domain.labels import Evidence, TargetFacts, compute


def _entry(labels: list[str] | None = None, run: str = "") -> SimpleNamespace:
    return SimpleNamespace(labels=labels, derived_from_run=run)


def test_a_derived_source_refuses_an_entry_that_declares_nothing() -> None:
    with pytest.raises(DerivationRequiredError) as e:
        labels.source_entry_declaration(_entry(), derived=True)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.DERIVED_SOURCE_TEXT,
        "reason": "derivation_required",
        "namespaces": [],
        "cause": "derived_source",
    }


def test_a_derived_source_takes_the_entrys_own_declaration() -> None:
    assert labels.source_entry_declaration(_entry([]), derived=True) == labels.Declared(labels=())
    assert labels.source_entry_declaration(_entry(run="x0"), derived=True) == labels.Declared(
        derived_from_run="x0"
    )
    named = labels.source_entry_declaration(_entry(["r2"], "x0"), derived=True)
    assert (named.labels, named.derived_from_run, named.implicit) == (("r2",), "x0", False)


def test_any_other_source_declares_the_implicit_empty_label() -> None:
    got = labels.source_entry_declaration(_entry(), derived=False)
    assert got == labels.Declared.implicit_empty()
    assert (got.labels, got.implicit) == ((), True)


def test_an_entrys_own_declaration_replaces_the_implicit_one() -> None:
    sent = labels.source_entry_declaration(_entry(["r1"]), derived=False)
    assert (sent.labels, sent.implicit) == (("r1",), False)
    cited = labels.source_entry_declaration(_entry(run="x0"), derived=False)
    assert cited == labels.Declared(derived_from_run="x0")


def test_an_entry_declares_with_either_field_and_not_with_neither() -> None:
    """Fails when an entry that sends `labels: []` or a run counts as declaring nothing,
    so its source's flag is read for it, or one that sends neither counts as declaring."""
    assert [labels.declares(e) for e in (_entry([]), _entry(run="x0"), _entry())] == [
        True,
        True,
        False,
    ]


def test_the_rules_answer_an_implicit_label_as_implicit() -> None:
    implicit = compute(
        Evidence(labels_given=True, implicit=True),
        TargetFacts("c"),
        "bot",
        "service_account",
        max_namespaces=16,
        family="sa:x",
    )
    explicit = compute(
        Evidence(labels_given=True),
        TargetFacts("c"),
        "bot",
        "service_account",
        max_namespaces=16,
        family="sa:x",
    )
    assert (implicit.entries, implicit.declaration) == ((), "implicit")
    assert explicit.declaration == "external"
