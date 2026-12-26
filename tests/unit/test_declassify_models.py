"""The validators of `governance.declassify`'s request: one selector, a drop unless a
lapsed filter or a review implies none, a review of one run alone ('' for none), a confirm
with its preview's hash, and no person entry dropped."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_declassify import (
    GovernanceDeclassifyInput,
    GovernanceLabelledListInput,
)

HASH = "a" * 64


def _input(**fields: Any) -> GovernanceDeclassifyInput:
    return GovernanceDeclassifyInput(org="acme", namespace="team", **fields)


def _refused(message: str, **fields: Any) -> None:
    with pytest.raises(ValidationError) as e:
        _input(**fields)
    assert message in str(e.value)


def test_a_dry_run_is_the_default() -> None:
    assert _input(run="r1", drop_namespaces=["legal"]).dry_run is True


def test_exactly_one_selector() -> None:
    _refused("Pick one of items, run or filter.", drop_namespaces=["legal"])
    _refused(
        "Pick one of items, run or filter.",
        run="r1",
        items=[{"kind": "memory", "id": "m1"}],
        drop_namespaces=["legal"],
    )
    _refused(
        "Pick one of items, run or filter.",
        run="r1",
        filter={"tags": ["x"]},
        drop_namespaces=["legal"],
    )


def test_a_drop_is_named_unless_a_lapsed_filter_or_a_review_implies_none() -> None:
    _refused("Name the namespaces to drop (drop_namespaces).", run="r1")
    _refused("Name the namespaces to drop (drop_namespaces).", filter={"tags": ["x"]})
    assert _input(filter={"lapsed": True}).drop_namespaces == []
    assert _input(run="r1", reviewed=True).reviewed is True


def test_a_review_names_one_run_and_nothing_else() -> None:
    text = "reviewed marks one run's Declared complete writes; send run and no drop_namespaces."
    _refused(text, reviewed=True, run="r1", drop_namespaces=["legal"])
    _refused(text, reviewed=True, items=[{"kind": "memory", "id": "m1"}])
    _refused(text, reviewed=True, filter={"lapsed": True})
    _refused(text, reviewed=True)


def test_a_run_of_no_run_is_the_empty_run() -> None:
    assert _input(run="", reviewed=True).run == ""
    assert _input(run="", drop_namespaces=["legal"]).run == ""
    assert _input(filter={"run": ""}, drop_namespaces=["legal"]).filter.run == ""  # type: ignore[union-attr]
    _refused("at most 128 characters", run="r" * 129, drop_namespaces=["legal"])


def test_the_filter_fields() -> None:
    _refused("filter.lapsed_rule needs filter.lapsed=true.", filter={"lapsed_rule": "public"})
    _refused(
        "filter.since is after filter.until.",
        filter={"since": "2026-02-01T00:00:00Z", "until": "2026-01-01T00:00:00Z"},
        drop_namespaces=["legal"],
    )


def test_a_confirm_sends_the_preview_hash() -> None:
    _refused(
        "Confirm with the preview_sha256 of a dry run.",
        run="r1",
        drop_namespaces=["legal"],
        dry_run=False,
    )
    confirmed = _input(run="r1", drop_namespaces=["legal"], dry_run=False, preview_sha256=HASH)
    assert confirmed.preview_sha256 == HASH
    _refused("preview_sha256", run="r1", drop_namespaces=["legal"], preview_sha256="not-a-hash")


def test_a_person_entry_is_never_dropped() -> None:
    _refused("A person entry cannot be declassified.", run="r1", drop_namespaces=["user:ana"])


def test_the_list_takes_a_writer_and_a_day_together() -> None:
    with pytest.raises(ValidationError):
        GovernanceLabelledListInput(
            org="acme", namespace="team", view="external_content", writer="ana@example.com"
        )
    out = GovernanceLabelledListInput(
        org="acme",
        namespace="team",
        view="external_content",
        writer="ana@example.com",
        day="2026-01-02",
    )
    assert out.limit == 50
