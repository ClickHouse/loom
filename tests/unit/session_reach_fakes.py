"""Session reach stand-ins for tests: every session, only the caller's own turns, or the
real reach of a signed-in token over a stubbed namespace directory, read for the caller
alone or for an audience."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from server.auth import reach as auth_reach
from server.auth.context import current_auth
from server.core.naming import SENTINEL
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.knowledge.domain.session_reach import NamespaceReach, Reach
from server.knowledge.store import conversations as conversation_repo
from server.memory.app.provenance import session_owner
from server.settings import settings
from tests.unit.principals import acting_as, principal


def everyone(*namespaces: str) -> Reach:
    """A reach that reads every session in `namespaces`."""
    return Reach(
        me="",
        mine=(),
        by_ns={
            ns: NamespaceReach(
                ns, everyone=True, own=True, recording=False, not_before_s=0, owner_email=""
            )
            for ns in namespaces
        },
    )


def mine_only(namespace: str, me: str = "w-me") -> Reach:
    """The reach in a namespace that is not the caller's own and records no conversations:
    only the turns `me` wrote."""
    ns = NamespaceReach(
        namespace, everyone=False, own=False, recording=False, not_before_s=0, owner_email=""
    )
    return Reach(me=me, mine=(me,), by_ns={namespace: ns})


def kept_since(reach: Reach, not_before_s: int) -> Reach:
    """`reach` with a retention window that starts at `not_before_s`, in epoch seconds, in
    each of its namespaces (0: no window)."""
    by_ns = {ns: dataclasses.replace(r, not_before_s=not_before_s) for ns, r in reach.by_ns.items()}
    return dataclasses.replace(reach, by_ns=by_ns)


async def every_session(_org: str, namespaces: list[str]) -> Reach:
    """`session_reach` that reads every session in each namespace asked for."""
    return everyone(*namespaces)


async def no_directory_rows(*_a: object, **_kw: object) -> list[dict]:
    """`session_reach_rows` for a test with no namespace directory."""
    return []


@contextmanager
def reader_of(
    monkeypatch: pytest.MonkeyPatch,
    org: str,
    namespace: str,
    *,
    recording: bool,
    days: int = 0,
) -> Iterator[str]:
    """A signed-in service token (`sa:reader`) acting in `namespace`, which it does not
    own and whose directory row has the Record conversations switch `recording` and keeps
    turns `days` days (0: no window): the real `session_reach` then reads every session
    where `recording`, else the token's own. Yields the writer the token's own turns
    record."""

    async def directory(_org: str, _namespaces: list[str], **_: Any) -> list[dict[str, Any]]:
        return [
            {
                "namespace": namespace,
                "owner_email": "",
                "conversation_logging_enabled": recording,
                "retention_days": days,
                "org_retention_days": 0,
            }
        ]

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(conversation_repo, "session_reach_rows", directory)
    caller = principal("viewer", org=org, namespaces=(namespace,), subject="sa:reader")
    with acting_as(caller):
        yield session_owner()


@contextmanager
def read_for_a_group(org: str) -> Iterator[None]:
    """A content read for a group audience that narrows it, as a transport binds one
    around the handler: the request's reach names the audience, and its read scope is
    the rows of no one user (`gates.read_scope`)."""
    group = auth_reach.Audience("group", name="readers", sent="group:readers")
    no_user = ReadFilters(scope="own_user", user_id=SENTINEL, session_id=None)
    with (
        auth_reach.bound(auth_reach.Reach(org=org, audience=group)),
        read_filters_bound(current_auth(), no_user),
    ):
        yield
