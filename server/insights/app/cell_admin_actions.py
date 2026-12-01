"""Bounded cell adapters for the ordinary settings, rate and budget owners."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel

from server.auth import subject_revocation
from server.core import settings_overrides
from server.core.ch import statement_timeout
from server.core.ch_bounded import BoundedReadError
from server.core.errors import ValidationError
from server.core.ratelimit import DEFAULT_LIMITS
from server.insights.api.models_cell_admin import (
    CellActionInput,
    CellBlacklistGlobalAddInput,
    CellBudgetSetInput,
    CellRatelimitNamespaceSetInput,
    CellSettingsHistoryInput,
    CellSettingsListInput,
    CellSettingsSetInput,
    CellSubjectRevokeInput,
)
from server.insights.app import limit_changes, settings_changes
from server.insights.app.admin_models import (
    BudgetSetOutput,
    CellSettingChange,
    CellSettingRow,
    CellSettingsHistoryOutput,
    CellSettingsListOutput,
    RatelimitSetOutput,
    SettingRow,
    SettingSetOutput,
)
from server.memory.app.blacklist_guard import compile_regex


@asynccontextmanager
async def _allowance(deadline: float) -> AsyncIterator[float]:
    # The caller's earlier auth/audit deadline remains authoritative.
    deadline = min(deadline, time.monotonic() + 30.0)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BoundedReadError("Cell action allowance exhausted")
    async with asyncio.timeout_at(deadline):
        with statement_timeout(min(2.0, remaining)):
            yield deadline


def check_arguments(input: CellActionInput) -> None:
    """Refuse an argument no stored state can make valid, before the started audit."""
    from server.operations.registry import OPERATIONS_BY_NAME

    try:
        if isinstance(input, CellSettingsSetInput):
            settings_overrides.check_change(input.name, input.value, clear=input.clear)
        elif isinstance(input, CellSettingsHistoryInput):
            settings_overrides.check_selected(input.name)
        elif isinstance(input, CellRatelimitNamespaceSetInput):
            if input.op_class not in DEFAULT_LIMITS:
                raise ValidationError(f"no rate-limit class is named {input.op_class!r}")
        elif isinstance(input, CellBudgetSetInput):
            if input.op != "*" and input.op not in OPERATIONS_BY_NAME:
                raise ValidationError(f"no operation is named {input.op!r}")
        elif isinstance(input, CellSubjectRevokeInput):
            if reason := subject_revocation.refusal(input.subject):
                raise ValidationError(reason)
        elif isinstance(input, CellBlacklistGlobalAddInput) and input.pattern_type == "regex":
            compile_regex(input.pattern)
    except (BoundedReadError, ValidationError) as error:
        raise HTTPException(422, detail={"code": "invalid_arguments"}) from error


def _result(model: BaseModel) -> dict[str, Any]:
    result = model.model_dump(mode="json")
    encoded = json.dumps(
        result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    if len(encoded.encode("utf-8")) > 2 * 1024**2:
        raise BoundedReadError("Cell action result exceeds its allowance")
    return result


async def settings_list(
    input: CellSettingsListInput,
    *,
    deadline: float,
    ch: Any = None,
) -> dict[str, Any]:
    async with _allowance(deadline) as deadline:
        await settings_overrides.refresh_bounded(deadline=deadline, ch=ch)
        rows = settings_overrides.selected_rows(prefix=input.prefix)
        return _result(CellSettingsListOutput(settings=[CellSettingRow(**row) for row in rows]))


async def settings_set(
    input: CellSettingsSetInput,
    *,
    actor: str,
    deadline: float,
    ch: Any = None,
) -> dict[str, Any]:
    async with _allowance(deadline) as deadline:
        row = await settings_changes.change(
            input.name,
            input.value,
            clear=input.clear,
            expected=(
                input.expected if input.expected is not None else settings_overrides.NOT_GIVEN
            ),
            actor=actor,
            ch=ch,
            deadline=deadline,
        )
        return _result(SettingSetOutput(ok=True, setting=SettingRow(**row) if row else None))


async def settings_history(
    input: CellSettingsHistoryInput,
    *,
    deadline: float,
    ch: Any = None,
) -> dict[str, Any]:
    async with _allowance(deadline) as deadline:
        rows = await settings_changes.history(input.name, input.limit, ch=ch, deadline=deadline)
        return _result(
            CellSettingsHistoryOutput(changes=[CellSettingChange(**row) for row in rows])
        )


async def ratelimit_namespace_set(
    input: CellRatelimitNamespaceSetInput,
    *,
    deadline: float,
    ch: Any = None,
) -> dict[str, Any]:
    async with _allowance(deadline) as deadline:
        result = await limit_changes.change_namespace_rate(
            input.namespace,
            input.op_class,
            capacity=input.capacity,
            rate=input.rate,
            clear=input.clear,
            deadline=deadline,
            ch=ch,
        )
        return _result(RatelimitSetOutput.model_validate(result))


async def budget_set(
    input: CellBudgetSetInput,
    *,
    deadline: float,
    ch: Any = None,
) -> dict[str, Any]:
    async with _allowance(deadline) as deadline:
        result = await limit_changes.change_budget(
            input.op,
            consumer=input.consumer,
            budget_ms=input.budget_ms,
            budget=input.budget,
            clear=input.clear,
            deadline=deadline,
            ch=ch,
        )
        return _result(BudgetSetOutput.model_validate(result))
