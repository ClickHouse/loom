"""The assistant answer counters: `loom.answer.support` and `loom.answer.feedback` take
closed attribute sets that name no namespace, org or person, count nothing for private
work, and never fail their caller. `loom.config.changed_at_seconds` reads the later of
the build's first start and the newest settings change."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import instances, runtime_overrides
from server.core.diagnostics import private_work
from server.observability import metrics as m
from server.observability import metrics_gauges


class _Counter:
    def __init__(self) -> None:
        self.added: list[tuple[int, dict[str, Any]]] = []

    def add(self, value: int, attributes: dict[str, Any] | None = None) -> None:
        self.added.append((value, dict(attributes or {})))


@pytest.fixture
def counters(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Counter]:
    found = {"support": _Counter(), "feedback": _Counter()}
    monkeypatch.setattr(m, "_answer_support", found["support"])
    monkeypatch.setattr(m, "_answer_feedback", found["feedback"])
    return found


def test_an_answer_counts_by_grade_refusal_and_abstention_alone(
    counters: dict[str, _Counter],
) -> None:
    m.record_answer_support(grade="unsupported", citation_refused=True, abstain=False)
    m.record_answer_support(grade="not-a-grade", citation_refused=False, abstain=True)
    assert counters["support"].added == [
        (1, {"grade": "unsupported", "citation_refused": "true", "abstain": "false"}),
        (1, {"grade": "unchecked", "citation_refused": "false", "abstain": "true"}),
    ]


def test_a_label_counts_by_label_and_labeler_kind_with_other_for_the_rest(
    counters: dict[str, _Counter],
) -> None:
    m.record_answer_feedback(label="wrong", labeler_kind="person")
    m.record_answer_feedback(label="unknown", labeler_kind="judge")
    m.record_answer_feedback(label="acme-label", labeler_kind="bot:acme")
    assert counters["feedback"].added == [
        (1, {"label": "wrong", "labeler_kind": "person"}),
        (1, {"label": "unknown", "labeler_kind": "judge"}),
        (1, {"label": "other", "labeler_kind": "other"}),
    ]


def test_private_work_counts_nothing(counters: dict[str, _Counter]) -> None:
    with private_work():
        m.record_answer_support(grade="supported", citation_refused=False, abstain=False)
        m.record_answer_feedback(label="correct", labeler_kind="person")
    assert counters["support"].added == counters["feedback"].added == []


def test_a_failing_counter_never_fails_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def add(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("exporter down")

    monkeypatch.setattr(m, "_answer_support", Broken())
    monkeypatch.setattr(m, "_answer_feedback", Broken())
    m.record_answer_support(grade="supported", citation_refused=False, abstain=False)
    m.record_answer_feedback(label="correct", labeler_kind="person")
    monkeypatch.setattr(m, "_answer_support", None)
    monkeypatch.setattr(m, "_answer_feedback", None)
    m.record_answer_support(grade="supported", citation_refused=False, abstain=False)
    m.record_answer_feedback(label="correct", labeler_kind="person")


@pytest.mark.parametrize(
    ("build_s", "setting_ns", "changed"), [(900.0, 0, 900.0), (900.0, 10**12, 1000.0)]
)
def test_the_config_change_gauge_reads_the_later_of_build_and_setting(
    monkeypatch: pytest.MonkeyPatch, build_s: float, setting_ns: int, changed: float
) -> None:
    gauges: dict[str, Any] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list[Any], **_: Any) -> None:
            gauges[name] = callbacks

    monkeypatch.setattr(instances, "build_started_s", lambda: build_s)
    newest = {runtime_overrides.SETTING: setting_ns}
    monkeypatch.setattr(runtime_overrides, "newest_version_ns", lambda kind: newest.get(kind, 0))
    metrics_gauges._register_config_changed_gauge(_Meter())
    (callback,) = gauges["loom.config.changed_at_seconds"]
    assert [p.value for p in callback(None)] == [changed]
