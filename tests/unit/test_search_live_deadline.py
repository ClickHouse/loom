"""`search.query`'s `live_deadline_ms` sets the live sources' time: unset is the default,
a value past the ceiling is served at the ceiling and named in `applied`."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.core import settings_overrides
from server.core.errors import ValidationError as LoomValidationError
from server.core.read_envelope import Applied
from server.memory.api.models_loom_search import SearchInput, SearchOutput
from server.memory.app.loom_search import plan
from server.settings import Settings, settings


@pytest.fixture
def bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_live_search_timeout_s", 20.0)
    monkeypatch.setattr(settings, "knowledge_live_search_timeout_max_s", 30.0)


def test_no_field_takes_the_default(bounds: None) -> None:
    assert plan._live_deadline(None) == (20.0, None)


def test_a_field_within_the_ceiling_is_served_as_sent(bounds: None) -> None:
    assert plan._live_deadline(25_000) == (25.0, None)
    assert plan._live_deadline(30_000) == (30.0, None)


def test_a_field_past_the_ceiling_is_clamped_and_named(bounds: None) -> None:
    assert plan._live_deadline(60_000) == (
        30.0,
        Applied(
            field="live_deadline_ms",
            requested=60_000,
            served=30_000,
            setting="LOOM_KNOWLEDGE_LIVE_SEARCH_TIMEOUT_MAX_S",
        ),
    )


@pytest.mark.parametrize("value", [0, 600_001, 1.5, "100"])
def test_a_deadline_off_the_wire_bound_is_refused(value: object) -> None:
    with pytest.raises(ValidationError):
        SearchInput(org="acme", namespace="team", query="q", live_deadline_ms=value)


def test_the_wire_bound_is_the_ceiling_setting_bound() -> None:
    wire = next(
        m.le for m in SearchInput.model_fields["live_deadline_ms"].metadata if hasattr(m, "le")
    )
    setting = next(
        m.le
        for m in Settings.model_fields["knowledge_live_search_timeout_max_s"].metadata
        if hasattr(m, "le")
    )
    assert wire == setting * 1000


def test_a_default_past_its_ceiling_is_refused_live() -> None:
    with pytest.raises(LoomValidationError):
        settings_overrides.check(
            "knowledge_live_search_timeout_s", settings.knowledge_live_search_timeout_max_s + 1
        )


def test_the_answer_names_a_clamp_and_leaves_applied_out_otherwise() -> None:
    clamp = Applied(field="live_deadline_ms", requested=60_000, served=30_000)
    dumped = SearchOutput(applied=[clamp]).model_dump(mode="json")
    assert dumped["applied"][0]["served"] == 30_000
    assert "applied" not in SearchOutput().model_dump(mode="json")
