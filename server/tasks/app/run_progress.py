"""What `run.get` answers about a run beyond its row and the memory reads that derive
from it: the change summary and requirements its row stores, and the decisions recorded
under its id."""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from typing import TypedDict

from pydantic import TypeAdapter, ValidationError

from server.memory.api.models_decision import DecisionRow
from server.memory.app.decision import decisions_for_runs
from server.observability import degradations
from server.tasks.api.models_run import RequirementView, RunGetInput, RunSummary
from server.tasks.store.rows import RunLedgerRow

log = logging.getLogger(__name__)

# The decisions run.get lists for a run, newest first.
RUN_DECISIONS = 50

_SUMMARY = TypeAdapter(RunSummary | None)
_REQUIREMENTS = TypeAdapter(list[RequirementView])


class RunStory(TypedDict):
    """The `run.get` fields `run_story` answers."""

    summary: RunSummary | None
    requirements: list[RequirementView]
    decisions: list[DecisionRow]


def _stored[T](adapter: TypeAdapter[T], stored: object, empty: T) -> T:
    """The JSON column value `stored` read through `adapter`; `empty` for '' and for a
    value that does not parse, so a malformed row never fails the read."""
    if not stored:
        return empty
    try:
        return adapter.validate_json(str(stored))
    except ValidationError:
        return empty


async def _optional[T](part: str, read: Awaitable[T], empty: T) -> T:
    """`read`'s answer, or `empty` noted as `<part>_failed` when it fails."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — an optional part never fails run.get
        log.warning("run.get: the run's %s could not be read: %s", part, e)
        degradations.partial("run_get", f"{part}_failed", e)
        return empty


async def _decisions(input: RunGetInput) -> list[DecisionRow]:
    found = await decisions_for_runs(
        input.org, input.namespace, [input.run_id], per_run=RUN_DECISIONS
    )
    return found.get(input.run_id, [])


async def run_story(run: RunLedgerRow, input: RunGetInput) -> RunStory:
    """The summary and requirements the run's row `run` stores, and the decisions
    recorded under its id; a part that cannot be read answers empty."""
    return {
        "summary": _stored(_SUMMARY, run.get("summary"), None),
        "requirements": _stored(_REQUIREMENTS, run.get("requirements"), []),
        "decisions": await _optional("decisions", _decisions(input), []),
    }
