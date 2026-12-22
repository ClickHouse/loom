"""The scan threshold of each vector class (`server/core/vectors/index/thresholds.py`):
one live setting per class, read at call time.

A defect these fail on: a class with no threshold setting, a threshold read once and
kept past a settings change, and a separate training floor that would cluster a
namespace at another size than its threshold.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.vectors.index import thresholds
from server.core.vectors.index.classes import VECTOR_CLASSES
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("cls", VECTOR_CLASSES)
def test_each_class_reads_its_own_setting_live(cls: str, monkeypatch: pytest.MonkeyPatch) -> None:
    name = thresholds.setting(cls)  # type: ignore[arg-type]
    assert name == f"vector_method_threshold_{cls}"
    assert thresholds.scan_rows(cls) == getattr(settings, name)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, name, 12_345)
    assert thresholds.scan_rows(cls) == 12_345  # type: ignore[arg-type]


def test_the_documents_threshold_is_its_own_default() -> None:
    assert type(settings).model_fields["vector_method_threshold_documents"].default == 2_200_000
    assert type(settings).model_fields["vector_method_threshold_memory"].default == 1_070_000


def test_no_module_names_a_training_floor() -> None:
    for path in (ROOT / "server").rglob("*.py"):
        assert "vector_ivf_train_min_rows" not in path.read_text(), path
