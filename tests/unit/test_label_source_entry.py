"""What an entry a source carries in is labelled from (`labels.source_entry_declaration`):
a source whose options say `derived` takes the entry's own declaration and refuses an
entry that sends none; any other source takes the implicit `labels: []`, which an entry's
own declaration replaces, and which the label rules answer as `implicit`."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.core.errors import DerivationRequiredError
from server.memory.app import labels
from server.memory.domain.labels import Evidence, TargetFacts, compute

DERIVED = {"derived": True}


def _entry(labels: list[str] | None = None, run: str = "") -> SimpleNamespace:
    return SimpleNamespace(labels=labels, derived_from_run=run)


def test_a_derived_source_refuses_an_entry_that_declares_nothing() -> None:
    with pytest.raises(DerivationRequiredError) as e:
        labels.source_entry_declaration(DERIVED, _entry())
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.DERIVED_SOURCE_TEXT,
        "reason": "derivation_required",
        "namespaces": [],
        "cause": "derived_source",
    }


def test_a_derived_source_takes_the_entrys_own_declaration() -> None:
    assert labels.source_entry_declaration(DERIVED, _entry([])) == labels.Declared(labels=())
    assert labels.source_entry_declaration(DERIVED, _entry(run="x0")) == labels.Declared(
        derived_from_run="x0"
    )
    named = labels.source_entry_declaration(DERIVED, _entry(["r2"], "x0"))
    assert (named.labels, named.derived_from_run, named.implicit) == (("r2",), "x0", False)


@pytest.mark.parametrize("options", [{}, {"derived": False}, {"derived": "true"}])
def test_any_other_source_declares_the_implicit_empty_label(options: dict[str, object]) -> None:
    got = labels.source_entry_declaration(options, _entry())
    assert got == labels.Declared.implicit_empty()
    assert (got.labels, got.implicit) == ((), True)


def test_an_entrys_own_declaration_replaces_the_implicit_one() -> None:
    sent = labels.source_entry_declaration({}, _entry(["r1"]))
    assert (sent.labels, sent.implicit) == (("r1",), False)
    cited = labels.source_entry_declaration({}, _entry(run="x0"))
    assert cited == labels.Declared(derived_from_run="x0")


def test_the_rules_answer_an_implicit_label_as_implicit() -> None:
    implicit = compute(
        Evidence(labels_given=True, implicit=True),
        TargetFacts("c"),
        "bot",
        "service_account",
        max_namespaces=16,
    )
    explicit = compute(
        Evidence(labels_given=True), TargetFacts("c"), "bot", "service_account", max_namespaces=16
    )
    assert (implicit.entries, implicit.declaration) == ((), "implicit")
    assert explicit.declaration == "external"
