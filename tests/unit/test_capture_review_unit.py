"""Whether a namespace is the caller's own (`capture_review.own`) and whose captures the
`mine` listing holds there (`capture_review.captures_of`)."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.memory.app import capture_review
from server.operations.base import Role
from tests.unit.principals import acting_as, principal
from tests.unit.proposal_caller import own_namespace
from tests.unit.single_user import from_peer, serve


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[bool | Exception]:
    """`namespace_is_own` answers each queued value in turn (raising an exception) and
    removes it. Each test names a namespace of its own, which no cache entry holds yet."""
    from server.identity.app import namespace

    answers: list[bool | Exception] = []

    async def is_own(org: str, ns: str, auth: AuthInfo | None) -> bool:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(namespace, "namespace_is_own", is_own)
    return answers


async def test_own_true_is_cached(reads: list[bool | Exception]) -> None:
    reads.append(True)
    with acting_as(principal("writer")):
        assert await capture_review.own("o", "cached") and await capture_review.own("o", "cached")
    assert reads == []


async def test_own_false_not_cached(reads: list[bool | Exception]) -> None:
    """Fails when a False, or a read that failed, is kept: a passing failure must not
    stick."""
    reads.extend([False, RuntimeError("directory unavailable"), True])
    with acting_as(principal("writer")):
        assert not await capture_review.own("o", "unkept")
        with pytest.raises(RuntimeError):
            await capture_review.own("o", "unkept")
        assert await capture_review.own("o", "unkept")
    assert reads == []


async def test_own_is_kept_per_credential(reads: list[bool | Exception]) -> None:
    """Fails when one credential's True answers for another credential of the same
    subject, as a general token and a personal token share one."""
    reads.extend([True, False])
    with acting_as(principal("writer", subject="ana", token_id="personal")):
        assert await capture_review.own("o", "per-credential")
    with acting_as(principal("writer", subject="ana", token_id="general")):
        assert not await capture_review.own("o", "per-credential")
    assert reads == []


ADMIN = principal("admin", subject="alice", service_account=False)
WRITER = principal("writer", subject="bob", service_account=False)
AGENT = principal("admin", subject="sa:agent")


@pytest.mark.parametrize(
    ("auth", "own", "want"),
    [
        (ADMIN, True, ""),
        (ADMIN, False, "me"),
        (WRITER, True, "me"),
        # A service account is no person, whatever its role.
        (AGENT, True, "me"),
    ],
    ids=["admin, own", "admin, shared", "writer, own", "service account, own"],
)
async def test_captures_of(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, own: bool, want: str
) -> None:
    """Fails when `mine` lists every capture to a caller who may not keep each of them,
    or only its own to a person administering a namespace that is its own."""
    from server.auth import authz

    async def admits(self: authz.CachedGate, namespace: str, role: Role) -> bool:
        return role in self.auth.roles

    monkeypatch.setattr(authz.CachedGate, "admits", admits)
    own_namespace(monkeypatch, own)
    with acting_as(auth):
        assert await capture_review.captures_of("o", "n", "me") == want


async def test_the_single_user_lists_every_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the one user of a local single-user server lists only its own."""
    serve(monkeypatch)
    own_namespace(monkeypatch, True)
    with acting_as(None), from_peer():
        assert await capture_review.captures_of("o", "n", "human:you") == ""


async def test_no_single_user_from_another_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call without a token from another host lists every capture."""
    serve(monkeypatch)
    own_namespace(monkeypatch, True)
    with acting_as(None), from_peer("10.0.0.7"):
        assert await capture_review.captures_of("o", "n", "process:x") == "process:x"


async def test_mine_without_a_writer_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a `mine` listing with no writer behind the call reads proposals."""
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops

    def no_client() -> Any:
        raise AssertionError("a mine listing with no writer reads nothing")

    monkeypatch.setattr(proposals_ops, "get_client", no_client)
    with acting_as(None):
        out = await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", mine=True)
        )
    assert (out.total, out.proposals) == (0, [])


@pytest.mark.parametrize(("own", "mine"), [(False, True), (True, True), (True, False)])
async def test_mine_counts_only_the_captures_the_caller_decides(
    monkeypatch: pytest.MonkeyPatch, own: bool, mine: bool
) -> None:
    """Fails when a writer's `mine` count holds another writer's rows or a proposal that is
    not a capture, or when a listing without `mine` is narrowed."""
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals, proposals_ops
    from server.memory.domain.capture_review import CAPTURE_SQL
    from server.memory.domain.proposal_policy import ProposalPolicy

    sent: list[tuple[str, dict[str, Any]]] = []

    class CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append((sql, dict(params or {})))
            return [{"n": 3}]

    async def policy(*_a: Any, **_k: Any) -> ProposalPolicy:
        return ProposalPolicy()

    monkeypatch.setattr(proposals_ops, "get_client", CH)
    monkeypatch.setattr(proposals, "policy_for", policy)
    own_namespace(monkeypatch, own)
    with acting_as(principal("writer", subject="sa:agent")):
        out = await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", mine=mine, count_only=True)
        )
    ((sql, params),) = sent
    assert out.total == 3
    assert (CAPTURE_SQL in sql, "actor = {me:String}" in sql) == (mine, mine)
    assert params.get("me") == ("process:sa:agent" if mine else None)
