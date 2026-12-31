"""The read scope under an audience: a narrowed read serves the rows of no one user, a
call that names a user's rows is refused, and an op that cannot keep its answer to the
scope is refused, but for one that admits each namespace for the audience itself; for the
caller alone nothing changes."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reach
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.identity.domain.read_scope import (
    AUDIENCE_SCOPED_OPS,
    WHOLE_NAMESPACE,
    ReadFilters,
    clear_request_read_filters,
    honours_read_scope,
    nested_call_served,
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


def test_a_saved_message_listing_naming_a_user_is_refused_under_an_audience() -> None:
    """`conversation.list_saved_messages` answers the saved messages of the user the call
    names, so under an audience that narrows the read the scope step refuses a call that
    names one before its handler runs. A call for the rows of no one user is bound to
    that scope."""
    op = OPERATIONS_BY_NAME["conversation.list_saved_messages"]
    with pytest.raises(AuthInsufficientError) as refused:
        _call(op, user_id="alice")
    assert refused.value.extra["reason"] == "audience_user_rows"
    assert _call(op, user_id="-") == ReadFilters(scope="own_user", user_id="-", session_id=None)


def test_the_saved_status_is_read_for_the_caller_alone_whatever_audience_is_named() -> None:
    """`conversation.saved_status` answers message ids and no content, so the audience
    step resolves the caller alone whatever audience the request names. Its reach is
    never narrowed, and the scope step serves a call that names a user as it does for
    the caller alone."""
    op = OPERATIONS_BY_NAME["conversation.saved_status"]
    auth = principal("viewer")
    body = SimpleNamespace(org=ORG, user_id="alice")
    resolved, _ = asyncio.run(gates.audience(op, auth, body, "group:g", transport="http"))
    assert resolved.audience is reach.SELF
    assert _call(op, auth=auth, bound=resolved, user_id="alice").user_id == "alice"


@pytest.mark.parametrize("name", ["knowledge.reports.list", "assistant.feedback.list"])
def test_an_op_that_cannot_keep_to_the_scope_is_refused(name: str) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        _call(OPERATIONS_BY_NAME[name])
    assert refused.value.extra["reason"] == "audience_unsupported"


def test_a_live_read_is_served_for_the_audience_but_not_to_a_pinned_token() -> None:
    """`live.query` admits each call's namespace for the audience itself, so a narrowed
    read reaches it; a token pinned to one user is refused it, with an audience or without
    one."""
    op = OPERATIONS_BY_NAME["live.query"]
    assert _call(op) == ReadFilters(scope="own_user", user_id="-", session_id=None)
    pinned = principal("viewer", read_scope="own_user", read_user_id="alice")
    with pytest.raises(AuthInsufficientError) as refused:
        _call(op, auth=pinned)
    assert refused.value.extra["reason"] == "audience_user_rows"
    with pytest.raises(AuthInsufficientError):
        _call(op, auth=pinned, bound=reach.Reach(org=ORG))


@pytest.mark.parametrize("name", ["memory.record.query", "memory.record.history"])
def test_a_record_read_is_served_for_the_audience_but_not_to_a_pinned_token(name: str) -> None:
    """A record read for an audience serves the records written for no one user and counts
    what its label scope withheld (`server.memory.app.records`); records are keyed without
    a user, so a token pinned to one user is refused them, with an audience or without."""
    op = OPERATIONS_BY_NAME[name]
    assert _call(op) == ReadFilters(scope="own_user", user_id="-", session_id=None)
    pinned = principal("viewer", read_scope="own_user", read_user_id="alice")
    with pytest.raises(AuthInsufficientError) as refused:
        _call(op, auth=pinned)
    assert refused.value.extra["reason"] == "audience_user_rows"
    with pytest.raises(AuthInsufficientError):
        _call(op, auth=pinned, bound=reach.Reach(org=ORG))


def test_a_record_conflict_read_is_refused_under_an_audience() -> None:
    """Its rows quote both records' values and count nothing the audience cut."""
    with pytest.raises(AuthInsufficientError) as refused:
        _call(OPERATIONS_BY_NAME["memory.record.conflicts"])
    assert refused.value.extra["reason"] == "audience_unsupported"


def test_each_audience_only_op_is_registered_and_refused_to_a_pinned_token() -> None:
    for name in AUDIENCE_SCOPED_OPS:
        assert name in OPERATIONS_BY_NAME, name
        assert not honours_read_scope(name), name


def test_the_caller_alone_reads_as_before() -> None:
    assert _call(bound=reach.Reach(org=ORG)) == WHOLE_NAMESPACE
    assert _call(user_id="alice", bound=reach.Reach(org=ORG)).user_id == "alice"


def test_the_assistant_passes_the_scope_to_keep_the_audience_itself() -> None:
    """The assistant's answer token carries the audience to every read it makes, so the
    scope gate leaves the audience to it rather than refusing the op."""
    assert _call(OPERATIONS_BY_NAME["assistant.ask"]).user_id == "-"


@pytest.mark.parametrize("bound", [_group(), reach.Reach(org=ORG)], ids=["audience", "alone"])
@pytest.mark.parametrize(
    "auth",
    [principal("viewer"), principal("viewer", read_scope="own_user", read_user_id="alice")],
    ids=["namespace-token", "pinned-token"],
)
def test_a_nested_call_is_served_as_its_direct_call_would_be(bound: reach.Reach, auth: Any) -> None:
    """Under the read scope the gate bound for a `live.query` call, `nested_call_served`
    answers for a call a handler makes on the caller's behalf what the read-scope step
    answers for the same op called directly with no user, session or scope: every op, but
    one that keeps the audience itself. The gate refuses `live.query` to a pinned token,
    after it bound the token's scope, and the rule holds for that scope too."""
    body = SimpleNamespace(read_scope=None, user_id=None, session_id=None)
    with reach.bound(bound):
        with contextlib.suppress(AuthInsufficientError):
            gates.read_scope(OPERATIONS_BY_NAME["live.query"], auth, body)
        for op in OPERATIONS_BY_NAME.values():
            if op.name in gates._KEEPS_AUDIENCE_ITSELF:
                continue
            try:
                contextvars.copy_context().run(gates.read_scope, op, auth, body)
                direct = True
            except (AuthInsufficientError, IdentityIncompleteError):
                direct = False
            assert nested_call_served(op.name, auth, audience=reach.narrowed()) is direct, op.name
