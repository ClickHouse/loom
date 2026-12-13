"""The dashboard keeps within each op's input bounds: its pagers offer no page that starts
past the largest `offset` an op serves, its Runs search is cut to the longest `q`, its quote
check refuses a quote outside the lengths a citation takes, and its Agent use windows are
days code.agent_use reports. Each constant in frontend/src/api must equal the model's bound,
or the request is a 422."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.code.api.models_agent_use import CodeAgentUseInput
from server.knowledge.api.models_citations import MAX_QUOTE_CHARS, MIN_QUOTE_CHARS
from server.knowledge.api.models_conversations import ConversationThreadsInput
from server.tasks.api.models_run import RunListInput

FRONTEND_API = Path(__file__).resolve().parents[2] / "frontend/src/api"


def _bound(model: type, field: str, bound: str) -> int:
    for meta in model.model_fields[field].metadata:
        if hasattr(meta, bound):
            return int(getattr(meta, bound))
    raise AssertionError(f"{model.__name__}.{field} has no {bound} bound")


def _constant(file: str, name: str) -> int:
    src = (FRONTEND_API / file).read_text()
    m = re.search(rf"export const {name} = ([0-9_]+);", src)
    assert m, f"{name} not found in frontend/src/api/{file}"
    return int(m.group(1).replace("_", ""))


@pytest.mark.parametrize(
    ("model", "file", "name"),
    [
        (RunListInput, "runs.ts", "RUN_LIST_MAX_OFFSET"),
        (ConversationThreadsInput, "conversations.ts", "THREADS_MAX_OFFSET"),
    ],
)
def test_the_pager_limit_is_the_ops_offset_bound(model: type, file: str, name: str) -> None:
    assert _constant(file, name) == _bound(model, "offset", "le")


def test_the_runs_search_limit_is_run_list_q_max_length() -> None:
    assert _constant("runs.ts", "RUN_LIST_MAX_Q") == _bound(RunListInput, "q", "max_length")


def test_the_quote_bounds_are_the_citation_checks() -> None:
    assert _constant("knowledge.ts", "QUOTE_MIN") == MIN_QUOTE_CHARS
    assert _constant("knowledge.ts", "QUOTE_MAX") == MAX_QUOTE_CHARS


def test_the_agent_use_windows_are_since_days_bounds() -> None:
    src = (FRONTEND_API / "agentUse.ts").read_text()
    m = re.search(r"export const AGENT_USE_WINDOWS = \[([0-9, ]+)\] as const;", src)
    assert m, "AGENT_USE_WINDOWS not found in frontend/src/api/agentUse.ts"
    windows = [int(w) for w in m.group(1).split(",")]
    ge, le = (_bound(CodeAgentUseInput, "since_days", b) for b in ("ge", "le"))
    assert all(ge <= w <= le for w in windows)
    assert max(windows) == le
    default = CodeAgentUseInput.model_fields["since_days"].default
    assert _constant("agentUse.ts", "AGENT_USE_DEFAULT_DAYS") == default
