"""The dashboard keeps within each op's input bounds: its pagers offer no page that starts
past the largest `offset` an op serves, its Runs search is cut to the longest `q`, and its
quote check refuses a quote outside the lengths a citation takes, and its group dialog a
name, member list or description that code.repo_group.set refuses. Each constant in
frontend/src/api must equal the model's bound, or the request is a 422."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.code.api.models_repo_groups import CodeRepoGroupSetInput
from server.knowledge.api.models_citations import MAX_QUOTE_CHARS, MIN_QUOTE_CHARS
from server.knowledge.api.models_conversations import ConversationThreadsInput
from server.tasks.api.models_run import RunListInput

FRONTEND_API = Path(__file__).resolve().parents[2] / "frontend/src/api"


def _offset_le(model: type) -> int:
    for meta in model.model_fields["offset"].metadata:
        if hasattr(meta, "le"):
            return int(meta.le)
    raise AssertionError(f"{model.__name__}.offset has no upper bound")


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
    assert _constant(file, name) == _offset_le(model)


def test_the_runs_search_limit_is_run_list_q_max_length() -> None:
    bound = next(
        int(m.max_length)
        for m in RunListInput.model_fields["q"].metadata
        if hasattr(m, "max_length")
    )
    assert _constant("runs.ts", "RUN_LIST_MAX_Q") == bound


def test_the_quote_bounds_are_the_citation_checks() -> None:
    assert _constant("knowledge.ts", "QUOTE_MIN") == MIN_QUOTE_CHARS
    assert _constant("knowledge.ts", "QUOTE_MAX") == MAX_QUOTE_CHARS


def _bound(model: type, field: str, attr: str) -> object:
    for meta in model.model_fields[field].metadata:
        if getattr(meta, attr, None) is not None:
            return getattr(meta, attr)
    raise AssertionError(f"{model.__name__}.{field} has no {attr}")


def test_the_group_dialog_bounds_are_the_set_ops_schema() -> None:
    """The group dialog refuses what code.repo_group.set would answer 422 for: a name off
    the pattern, too few or too many members, a description over the bound."""
    assert _constant("repoGroups.ts", "MIN_GROUP_MEMBERS") == _bound(
        CodeRepoGroupSetInput, "members", "min_length"
    )
    assert _constant("repoGroups.ts", "MAX_GROUP_MEMBERS") == _bound(
        CodeRepoGroupSetInput, "members", "max_length"
    )
    assert _constant("repoGroups.ts", "GROUP_DESCRIPTION_MAX") == _bound(
        CodeRepoGroupSetInput, "description", "max_length"
    )
    src = (FRONTEND_API / "repoGroups.ts").read_text()
    m = re.search(r'export const GROUP_NAME_PATTERN = "(.+)";', src)
    assert m, "GROUP_NAME_PATTERN not found in frontend/src/api/repoGroups.ts"
    assert m.group(1) == _bound(CodeRepoGroupSetInput, "repo_group", "pattern")
