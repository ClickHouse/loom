"""The scan and exact thresholds of each vector class
(`server/core/vectors/index/thresholds.py`): one live setting each per class, read at call
time.

A defect these fail on: a class with no threshold setting, a threshold read once and
kept past a settings change, and a separate training floor that would cluster a
namespace at another size than its threshold.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.vectors.index import thresholds
from server.core.vectors.index.classes import VECTOR_CLASSES, VectorClass
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("cls", VECTOR_CLASSES)
def test_each_class_reads_its_own_setting_live(cls: str, monkeypatch: pytest.MonkeyPatch) -> None:
    name = thresholds.setting(cls)  # type: ignore[arg-type]
    assert name == f"vector_method_threshold_{cls}"
    assert thresholds.scan_rows(cls) == getattr(settings, name)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, name, 12_345)
    assert thresholds.scan_rows(cls) == 12_345  # type: ignore[arg-type]


_EXACT: dict[VectorClass, str] = {
    "documents": "vector_method_threshold_exact_documents",
    "memory": "vector_method_threshold_exact_memory",
    "code": "vector_method_threshold_exact_code",
    "conversations": "vector_method_threshold_exact_conversations",
    "entities": "vector_method_threshold_exact_entities",
    "tracker": "vector_method_threshold_exact_tracker",
    "other": "vector_method_threshold_exact_other",
}


def test_each_class_reads_its_own_exact_threshold_live(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(_EXACT) == set(VECTOR_CLASSES)
    scans = {cls: thresholds.scan_rows(cls) for cls in _EXACT}
    for rows, name in enumerate(_EXACT.values(), 20_001):
        monkeypatch.setattr(settings, name, rows)
    assert [thresholds.exact_rows(cls) for cls in _EXACT] == list(range(20_001, 20_008))
    assert {cls: thresholds.scan_rows(cls) for cls in _EXACT} == scans


@pytest.mark.parametrize("cls", VECTOR_CLASSES)
def test_each_class_reads_its_own_exact_setting_live(
    cls: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = thresholds.exact_setting(cls)  # type: ignore[arg-type]
    assert name == f"vector_method_threshold_exact_{cls}"
    assert thresholds.exact_rows(cls) == getattr(settings, name)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, name, 23_456)
    assert thresholds.exact_rows(cls) == 23_456  # type: ignore[arg-type]


def test_no_module_names_a_training_floor() -> None:
    for path in (ROOT / "server").rglob("*.py"):
        assert "vector_ivf_train_min_rows" not in path.read_text(), path
