"""The store settings that only work in one order are refused in the other."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.settings import Settings


def test_the_defaults_hold_the_order() -> None:
    s = Settings(_env_file=None)
    assert s.code_store_rho_evict > s.code_store_rho_admit
    assert s.code_store_intent_grace_seconds >= s.code_store_sweep_interval_seconds


@pytest.mark.parametrize(("evict", "admit"), [(2.0, 2.0), (1.5, 2.0)])
def test_a_store_that_would_move_a_member_out_at_the_bound_it_moves_in_at_is_refused(
    evict: float, admit: float
) -> None:
    with pytest.raises(ValueError, match="RHO_EVICT"):
        Settings(_env_file=None, code_store_rho_evict=evict, code_store_rho_admit=admit)


def test_a_grace_shorter_than_the_sweep_interval_is_refused() -> None:
    with pytest.raises(ValueError, match="INTENT_GRACE"):
        Settings(
            _env_file=None,
            code_store_intent_grace_seconds=2700,
            code_store_sweep_interval_seconds=3600,
        )
    ok = Settings(
        _env_file=None,
        code_store_intent_grace_seconds=7200,
        code_store_sweep_interval_seconds=3600,
    )
    assert ok.code_store_intent_grace_seconds == 7200


def _intents_ttl_seconds() -> int:
    ddl = (
        Path(__file__).resolve().parents[2] / "schemas/migrations/263_code_stores.sql"
    ).read_text()
    days = re.search(r"TTL toDateTime\(at\) \+ INTERVAL (\d+) DAY", ddl)
    assert days, "code_store_intents lost its TTL"
    return int(days.group(1)) * 86400


def test_a_grace_that_outlives_the_intents_table_is_refused() -> None:
    """`loom.code_store_intents` drops a pin after its TTL: a grace past it would count on
    pins that are gone, and a sweep pass would reclaim rows a writer still holds."""
    ttl = _intents_ttl_seconds()
    with pytest.raises(ValueError, match="code_store_intent_grace_seconds"):
        Settings(_env_file=None, code_store_intent_grace_seconds=ttl)
    ok = Settings(_env_file=None, code_store_intent_grace_seconds=ttl // 2)
    assert ok.code_store_intent_grace_seconds == ttl // 2
