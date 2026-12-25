"""The assistant answer counters: `loom.answer.support`, `loom.answer.feedback` and
`loom.answer_judge.judgments` take closed attribute sets that name no namespace, org or person, count nothing for private
work, and never fail their caller. `loom.config.changed_at_seconds` reads the later of
the build's first start and the newest settings change."""

from __future__ import annotations

from typing import Any, get_args

import pytest

from server.assistant.app import answer_judge
from server.assistant.domain.feedback import AnswerLabel, EffectiveKind
from server.assistant.domain.support import NONE, SUPPORTED, UNCHECKED, UNSUPPORTED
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
    found = {"support": _Counter(), "feedback": _Counter(), "judgments": _Counter()}
    monkeypatch.setattr(m, "_answer_support", found["support"])
    monkeypatch.setattr(m, "_answer_feedback", found["feedback"])
    monkeypatch.setattr(m, "_answer_judgments", found["judgments"])
    return found


def test_an_answer_counts_by_grade_failed_check_and_abstention_alone(
    counters: dict[str, _Counter],
) -> None:
    m.record_answer_support(grade="unsupported", check_failed=True, abstain=False)
    m.record_answer_support(grade="not-a-grade", check_failed=False, abstain=True)
    assert counters["support"].added == [
        (1, {"grade": "unsupported", "check_failed": "true", "abstain": "false"}),
        (1, {"grade": "unchecked", "check_failed": "false", "abstain": "true"}),
    ]


def test_a_label_counts_by_label_and_labeler_kind_with_other_for_the_rest(
    counters: dict[str, _Counter],
) -> None:
    m.record_answer_feedback(label="wrong", labeler_kind="person")
    m.record_answer_feedback(label="retracted", labeler_kind="automation")
    m.record_answer_feedback(label="unknown", labeler_kind="judge")
    m.record_answer_feedback(label="acme-label", labeler_kind="bot:acme")
    assert counters["feedback"].added == [
        (1, {"label": "wrong", "labeler_kind": "person"}),
        (1, {"label": "retracted", "labeler_kind": "automation"}),
        (1, {"label": "unknown", "labeler_kind": "judge"}),
        (1, {"label": "other", "labeler_kind": "other"}),
    ]


def test_a_judgment_counts_by_outcome_and_the_reason_it_was_skipped(
    counters: dict[str, _Counter],
) -> None:
    m.record_answer_judgment(outcome="judged", reason="")
    m.record_answer_judgment(outcome="skipped", reason="no_consent")
    m.record_answer_judgment(outcome="skipped", reason="acme-reason")
    assert counters["judgments"].added == [
        (1, {"outcome": "judged", "reason": ""}),
        (1, {"outcome": "skipped", "reason": "no_consent"}),
        (1, {"outcome": "skipped", "reason": "error"}),
    ]


def test_the_closed_sets_are_the_values_an_answer_and_a_label_take() -> None:
    """A value the domain adds must reach the counters, and none it never writes."""
    assert m._SUPPORT_GRADES == {SUPPORTED, UNSUPPORTED, UNCHECKED, NONE}
    assert m._FEEDBACK_LABELS == set(get_args(AnswerLabel)) | set(answer_judge.LABELS)
    assert m._LABELER_KINDS == set(get_args(EffectiveKind))
    assert m._JUDGE_SKIPS == set(get_args(answer_judge.SkipReason))


def test_private_work_counts_nothing(counters: dict[str, _Counter]) -> None:
    with private_work():
        m.record_answer_support(grade="supported", check_failed=False, abstain=False)
        m.record_answer_feedback(label="correct", labeler_kind="person")
        m.record_answer_judgment(outcome="judged", reason="")
    assert counters["support"].added == counters["feedback"].added == []
    assert counters["judgments"].added == []


def test_a_failing_counter_never_fails_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def add(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("exporter down")

    for counter in (Broken(), None):
        monkeypatch.setattr(m, "_answer_support", counter)
        monkeypatch.setattr(m, "_answer_feedback", counter)
        monkeypatch.setattr(m, "_answer_judgments", counter)
        m.record_answer_support(grade="supported", check_failed=False, abstain=False)
        m.record_answer_feedback(label="correct", labeler_kind="person")
        m.record_answer_judgment(outcome="skipped", reason="cap")


@pytest.mark.parametrize(
    ("build_s", "setting_ns", "changed"),
    [(900.0, 0, [900.0]), (900.0, 10**12, [1000.0]), (None, 10**12, [])],
)
def test_the_config_change_gauge_reads_the_later_of_build_and_setting(
    monkeypatch: pytest.MonkeyPatch, build_s: float | None, setting_ns: int, changed: list[float]
) -> None:
    """A process with no live read of the instance rows observes nothing: its own start
    is no change, and the processes that beat carry the deployment's."""
    gauges: dict[str, Any] = {}

    class _Meter:
        def create_observable_gauge(self, *, name: str, callbacks: list[Any], **_: Any) -> None:
            gauges[name] = callbacks

    monkeypatch.setattr(instances, "build_started_s", lambda: build_s)
    newest = {runtime_overrides.SETTING: setting_ns}
    monkeypatch.setattr(runtime_overrides, "newest_version_ns", lambda kind: newest.get(kind, 0))
    metrics_gauges._register_config_changed_gauge(_Meter())
    (callback,) = gauges["loom.config.changed_at_seconds"]
    assert [p.value for p in callback(None)] == changed
