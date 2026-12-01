"""The bounded setting reads of cell administration on `clickhouse local`: a value of any
length that the ordinary settings path stores reads back, as a prefix where it is too
long to read whole, and a stored row that fails its field's check is skipped as the
ordinary refresh skips it."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import runtime_overrides as ro
from server.core import settings_overrides as so
from server.core.ch_bounded import BoundedReadError
from server.insights.api.models_cell_admin import CellSettingsListInput
from server.insights.app import cell_admin_actions, settings_changes
from server.observability import audit
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

TEXT = "observe_skip_tools"
NUMBER = "memory_ask_recency_weight"
CHOICE = "memory_ask_deep_evidence_select"
# Quotes double under each layer of JSON escaping: far past every bounded read's limit.
LONG = '"' * 40_000


class StreamCH(KeptCH):
    """KeptCH that also answers a bounded read with the bytes clickhouse-local prints."""

    @asynccontextmanager
    async def raw_stream(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
        out = clickhouse_local.stdout([], sql, params, path=self.path).encode()

        async def chunks() -> Any:
            yield out

        yield chunks()


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ro, "_own", {})
    monkeypatch.setattr(so, "_applied", {})
    monkeypatch.setattr(so, "_started_with", {})
    monkeypatch.setattr(so, "_warned", set())
    for name in (TEXT, NUMBER, CHOICE):
        monkeypatch.setattr(settings, name, settings.__class__.model_fields[name].default)


@pytest.fixture
def ch(tmp_path: Path) -> StreamCH:
    return StreamCH(tmp_path, ddl("runtime_overrides"), ddl("audit_log"))


def _deadline() -> float:
    return time.monotonic() + 30


def test_a_long_override_lists_as_a_prefix_and_stays_in_force(ch: StreamCH) -> None:
    async def go() -> dict[str, Any]:
        await so.change(TEXT, LONG, ch=ch)
        await so.change(NUMBER, 0.25, ch=ch)
        ro._own.clear()  # another process wrote them: the rows alone carry them
        snapshot = await ro.load_settings(deadline=_deadline(), ch=ch)
        assert snapshot[ro.SETTING][(TEXT,)] is ro.UNREAD
        assert snapshot[ro.SETTING][(NUMBER,)] == 0.25
        listed = CellSettingsListInput.model_construct(prefix=TEXT)
        return await cell_admin_actions.settings_list(listed, deadline=_deadline(), ch=ch)

    result = asyncio.run(go())
    (row,) = result["settings"]
    assert row["value"] == LONG[: so.SHOWN_CHARS] and row["value_truncated"] is True
    # Not adopted from the unread row, and not put back either: the ordinary refresh
    # holds the value in force.
    assert settings.observe_skip_tools == LONG
    assert settings.memory_ask_recency_weight == 0.25


def test_a_long_override_refuses_only_an_expected_value_it_cannot_compare(
    ch: StreamCH,
) -> None:
    async def go() -> None:
        await so.change(TEXT, LONG, ch=ch)
        ro._own.clear()
        with pytest.raises(BoundedReadError):
            await so.change_bounded(TEXT, "a", expected=LONG, deadline=_deadline(), ch=ch)
        before, after = await so.change_bounded(TEXT, "a", deadline=_deadline(), ch=ch)
        assert before is not None and before["value"] == LONG
        assert after is not None and after["value"] == "a"

    asyncio.run(go())


def test_setting_history_returns_a_prefix_of_a_long_value(ch: StreamCH) -> None:
    async def go() -> list[dict[str, Any]]:
        changes = ((LONG, "a", 1), ("b", LONG, 2))
        for value, previous, second in changes:
            subject = {
                "name": TEXT,
                "value": value,
                "previous": previous,
                "previous_source": "override",
                "cleared": False,
            }
            await audit.emit_strict(
                settings_changes.EVENT,
                org="-",
                namespace="-",
                actor="op",
                subject=subject,
                ts=datetime(2026, 1, 1, 0, 0, second, tzinfo=UTC),
                ch=ch,
            )
        return await settings_changes.history(TEXT, 50, deadline=_deadline(), ch=ch)

    newer, older = asyncio.run(go())
    assert (newer["value"], newer["value_truncated"]) == ("b", False)
    assert newer["previous_truncated"] is True
    assert older["value"] == '"' + '\\"' * 1023 + "\\" and older["value_truncated"] is True
    assert (older["previous"], older["previous_truncated"]) == ("a", False)
    assert older["previous_source"] == "override" and older["cleared"] is False


def test_a_stored_value_its_field_refuses_is_skipped_beside_a_good_one(
    ch: StreamCH, caplog: pytest.LogCaptureFixture
) -> None:
    async def go() -> None:
        # The ordinary write path stores what a newer build's field took.
        await ro.put(ro.SETTING, (CHOICE,), "nonsense", ch=ch)
        await ro.put(ro.SETTING, (NUMBER,), 0.25, ch=ch)
        ro._own.clear()
        with caplog.at_level(logging.WARNING):
            await so.refresh_bounded(deadline=_deadline(), ch=ch)
        assert settings.memory_ask_recency_weight == 0.25
        assert settings.memory_ask_deep_evidence_select == "llm"
        assert f"setting override {CHOICE} ignored" in caplog.text
        # A change of the refused row proceeds as the ordinary change does: from the
        # value the process started with, and a reset finds the stored override.
        before, after = await so.change_bounded(CHOICE, "top", deadline=_deadline(), ch=ch)
        assert before is not None and before["value"] == "llm"
        assert after is not None and after["value"] == "top"
        await ro.put(ro.SETTING, (CHOICE,), "nonsense", ch=ch)
        ro._own.clear()
        _, after = await so.change_bounded(CHOICE, clear=True, deadline=_deadline(), ch=ch)
        assert after is not None and after["value"] == "llm"

    asyncio.run(go())
