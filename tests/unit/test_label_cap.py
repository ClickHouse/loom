"""The bound on admin-named metric labels: the first values of a family keep their label,
the rest share `other`, a value seen keeps its own, and families count apart."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from server.observability import label_cap


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(label_cap, "_seen", {})


def test_the_first_values_keep_their_label_and_the_rest_share_other() -> None:
    cap = label_cap.RULE_LABELS_MAX
    assert [label_cap.capped("relation", f"r{i}") for i in range(cap)] == [
        f"r{i}" for i in range(cap)
    ]
    assert label_cap.capped("relation", "late") == label_cap.OTHER
    assert label_cap.capped("relation", "r3") == "r3"
    # another family counts its own values
    assert label_cap.capped("rule", "late") == "late"


def test_concurrent_callers_admit_no_more_than_the_cap() -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        labels = list(pool.map(lambda i: label_cap.capped("relation", f"r{i}", cap=10), range(200)))
    assert len({label for label in labels if label != label_cap.OTHER}) == 10
    assert labels.count(label_cap.OTHER) == 190
