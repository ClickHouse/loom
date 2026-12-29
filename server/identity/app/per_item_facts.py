"""The facts beside a call's body that its per-item scope resolves from
(`server.core.per_item_scope.RequestFacts`), built one way for the op endpoint's gate
(`server.transport.gates.per_item`) and for a route outside it that serves an op's
content (`GET /v1/knowledge.download`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, Literal

from server.core import client_build
from server.core.per_item_scope import CallerKind, OwnKept, RequestFacts

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

# The `X-Loom-Read` value of a read a client makes on its own.
AUTOMATIC_READ: Final = "automatic"


def request_facts(
    op: str,
    auth: AuthInfo | None,
    input_obj: Any = None,
    *,
    transport: Literal["http", "mcp"],
    sdk: str | None = None,
    read: str | None = None,
) -> RequestFacts:
    """The facts of a call to `op` with `input_obj`: the client build `sdk` names
    (`X-Loom-SDK`), whether the client made the read on its own (`read`, `X-Loom-Read:
    automatic`), whom the token speaks for, its writer actor, the rows its writes kept for
    its person leave (`caller_own_kept`), and whether the call exports the data held about
    one person (`erasure.export` of a `user_id` scope). An MCP tool call passes neither
    header: a model chose to make it, so it is never automatic and never an earlier client's
    read. Reads no store."""
    # Lazy: server.auth.context pulls in authz → operations → handlers (`writer_actor`).
    from server.auth import reach
    from server.auth.own_namespace import person_behind
    from server.auth.sign_in_client import is_dashboard_session
    from server.memory.app.provenance import writer_actor

    caller_kind: CallerKind = "other"
    if is_dashboard_session(auth):
        caller_kind = "dashboard"
    elif person_behind(auth, reach.org_of(auth)):
        caller_kind = "people"
    persons_export = op == "erasure.export" and getattr(input_obj, "scope_type", None) == "user_id"
    own_actor = writer_actor()
    return RequestFacts(
        op=op,
        transport=transport,
        build=client_build.parse(sdk),
        automatic=(read or "").strip().lower() == AUTOMATIC_READ,
        caller_kind=caller_kind,
        own_actor=own_actor,
        persons_export=persons_export,
        own_kept=caller_own_kept(auth, own_actor),
    )


def caller_own_kept(auth: AuthInfo | None, actor: str) -> OwnKept | None:
    """The rows the writes of `auth`'s caller, whose writer actor is `actor`, kept for its
    person leave: that person, as a write's per-item outcome names it
    (`run_reads.person_read_as`), and `actor`. None for a caller that reads as no person or
    has no writer actor. Reads no store."""
    # Lazy, as in `request_facts`.
    from server.memory.app.run_reads import person_read_as

    person = person_read_as(auth) if auth is not None else ""
    return OwnKept(person, actor) if person and actor else None
