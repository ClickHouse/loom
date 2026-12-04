"""The enrollment challenge binds the account to the approval's own collection."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.knowledge.app.mcp_worker_enrollment import EnrollmentRefused
from server.knowledge.app.mcp_worker_enrollment_flow import (
    EnrollmentAuthority,
    EnrollmentRoute,
    _challenge,
    link_worker_account,
)
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from server.knowledge.store import pg_mcp_worker_enrollment as enrollment
from server.knowledge.store.pg_mcp_worker_enrollment import WriteOrigin


def _authority(collection: str = "team") -> EnrollmentAuthority:
    route = EnrollmentRoute(
        approval_org="org",
        approval_namespace=collection,
        worker_id=UUID(int=2),
        profile_digest="a" * 64,
        approval_generation=3,
        issuer="loom",
        grant_key=Mock(),
        worker_key=Mock(),
        channel=Mock(),
    )
    return EnrollmentAuthority(
        org="org",
        owner="alice",
        origin=WriteOrigin("agent", "-", "alice", "asserted"),
        route=route,
        current_generation=AsyncMock(return_value=3),
    )


def test_the_account_is_enrolled_in_the_approval_collection() -> None:
    challenge, _ = _challenge(_authority(), UUID(int=4), 1)
    assert challenge.account.namespace == "team"


def test_an_approval_without_a_collection_is_refused() -> None:
    with pytest.raises(EnrollmentRefused):
        _challenge(_authority(""), UUID(int=4), 1)


class _Flow:
    """A fake worker and enrollment store around one real `link_worker_account` run."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, generations=(3,)) -> None:
        self.grant_key, self.worker_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        self.statement_generation: int | None = None
        self.issued: list[enrollment.Challenge] = []
        self.consumed: list[tuple[enrollment.Challenge, str | None]] = []
        # What the conflicting-account case's consume answers, and each committed write.
        self.accepts = True
        self.committed: list[str] = []
        # The approval generation each authority check reads, the last one repeating.
        self.generations = list(generations)
        route = EnrollmentRoute(
            approval_org="org",
            approval_namespace="team",
            worker_id=UUID(int=2),
            profile_digest="a" * 64,
            approval_generation=3,
            issuer="loom",
            grant_key=self.grant_key,
            worker_key=self.worker_key.public_key(),
            channel=Mock(request_enrollment=self._worker),
        )
        self.authority = EnrollmentAuthority(
            org="org",
            owner="alice",
            origin=WriteOrigin("agent", "-", "alice", "asserted"),
            route=route,
            current_generation=self._generation,
        )

        @asynccontextmanager
        async def owner_transaction(account):
            conn = Mock(writes=[])
            yield conn
            self.committed.extend(conn.writes)  # reached only when the block raised nothing

        async def issue(conn, challenge, origin):
            self.issued.append(challenge)
            conn.writes.append("issue")
            return True

        async def consume(conn, challenge, *, resource_space):
            self.consumed.append((challenge, resource_space))
            conn.writes.append("consume")
            return self.accepts

        monkeypatch.setattr(enrollment, "owner_transaction", owner_transaction)
        monkeypatch.setattr(enrollment, "issue_challenge", issue)
        monkeypatch.setattr(enrollment, "consume_challenge", consume)

    async def _generation(self, conn) -> int:
        return self.generations.pop(0) if len(self.generations) > 1 else self.generations[0]

    async def _worker(self, worker_id: UUID, grant: str) -> bytearray:
        claims = jwt.decode(
            grant,
            self.grant_key.public_key(),
            algorithms=["EdDSA"],
            audience=f"urn:loom:source-worker:{worker_id}:enrollment",
            issuer="loom",
        )
        binding = {**claims["binding"], "resource_space": "c" * 64}
        if self.statement_generation is not None:
            binding["generation"] = self.statement_generation
        statement = jwt.encode(
            {
                "iss": f"urn:loom:source-worker:{worker_id}",
                "aud": claims["aud"],
                "iat": claims["iat"],
                "exp": claims["exp"],
                "binding": binding,
            },
            self.worker_key,
            algorithm="EdDSA",
        )
        return bytearray(json.dumps({"statement": statement}).encode())

    async def link(self, seconds: float = 5):
        deadline = asyncio.get_running_loop().time() + seconds
        return await link_worker_account(
            self.authority, connection_id=UUID(int=4), generation=7, deadline=deadline
        )


@pytest.mark.asyncio
async def test_a_verified_statement_links_the_owners_account_once(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    linked = await flow.link()
    assert linked.binding == ReaderConnection("alice", UUID(int=2), UUID(int=4), 7, "a" * 64)
    assert linked.resource_space == "c" * 64
    assert flow.consumed == [(flow.issued[0], "c" * 64)]
    assert flow.committed == ["issue", "consume"]
    assert flow.issued[0].account.namespace == "team" and flow.issued[0].generation == 7


@pytest.mark.asyncio
async def test_an_approval_that_changes_before_consumption_links_nothing(monkeypatch) -> None:
    # Issue and both checks around the worker read see generation 3; consumption sees 4.
    flow = _Flow(monkeypatch, generations=(3, 3, 3, 4))
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert len(flow.issued) == 1 and flow.consumed == []


@pytest.mark.asyncio
async def test_a_statement_for_another_generation_links_nothing(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    flow.statement_generation = 8
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert len(flow.issued) == 1 and flow.consumed == []


@pytest.mark.asyncio
async def test_a_conflicting_account_refuses_and_spends_nothing(monkeypatch) -> None:
    flow = _Flow(monkeypatch)
    flow.accepts = False
    with pytest.raises(EnrollmentRefused):
        await flow.link()
    assert len(flow.consumed) == 1
    assert flow.committed == ["issue"]


@pytest.mark.asyncio
async def test_a_worker_that_never_answers_is_refused_at_the_deadline(monkeypatch) -> None:
    flow = _Flow(monkeypatch)

    async def silent(worker_id: UUID, grant: str) -> bytearray:
        await asyncio.Future[None]()
        raise AssertionError("the deadline did not cancel the request")

    flow.authority.route.channel.request_enrollment = silent
    async with asyncio.timeout(5):  # bounds the test if the deadline were not enforced
        with pytest.raises(EnrollmentRefused):
            await flow.link(seconds=0.05)
    assert len(flow.issued) == 1 and flow.consumed == []
