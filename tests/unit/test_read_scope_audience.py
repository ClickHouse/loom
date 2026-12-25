"""The read scope under an audience: a narrowed read serves the rows of no one user, a
call that names a user's rows is refused, and an op that cannot keep its answer to the
scope is refused; for the caller alone nothing changes."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reach
from server.core.errors import AuthInsufficientError
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    clear_request_read_filters,
    request_read_filters,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.principals import principal

ORG = "acme"
SEARCH = OPERATIONS_BY_NAME["memory.search"]


@pytest.fixture(autouse=True)
def _unbound() -> Iterator[None]:
    yield
    clear_request_read_filters()


def _group() -> reach.Reach:
    return reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


def _call(op: Any = SEARCH, *, bound: reach.Reach | None = None, **fields: Any) -> ReadFilters:
    auth = fields.pop("auth", None) or principal("viewer")
    body = SimpleNamespace(**{"read_scope": None, "user_id": None, "session_id": None, **fields})
    with reach.bound(bound or _group()):
        gates.read_scope(op, auth, body)
    return request_read_filters(auth)


def test_a_narrowed_read_serves_the_rows_of_no_one_user() -> None:
    assert _call() == ReadFilters(scope="own_user", user_id="-", session_id=None)


@pytest.mark.parametrize(
    "fields",
    [
        {"user_id": "alice"},
        {"auth": principal("viewer", read_scope="own_user", read_user_id="alice")},
    ],
    ids=["body-user", "pinned-token"],
)
def test_a_call_naming_a_user_s_rows_is_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        _call(**fields)
    assert refused.value.extra["reason"] == "audience_user_rows"


def test_an_op_that_cannot_keep_to_the_scope_is_refused() -> None:
    op = OPERATIONS_BY_NAME["knowledge.reports.list"]
    with pytest.raises(AuthInsufficientError) as refused:
        _call(op)
    assert refused.value.extra["reason"] == "audience_unsupported"


def test_the_caller_alone_reads_as_before() -> None:
    assert _call(bound=reach.Reach(org=ORG)) == WHOLE_NAMESPACE
    assert _call(user_id="alice", bound=reach.Reach(org=ORG)).user_id == "alice"


def test_the_assistant_passes_the_scope_to_refuse_the_audience_itself() -> None:
    """The assistant names its own refusal and next step (`assistant_audience_unsupported`),
    so the scope gate leaves it to the assistant rather than refusing in its own words."""
    assert _call(OPERATIONS_BY_NAME["assistant.ask"]).user_id == "-"
