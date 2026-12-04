"""The enrollment challenge binds the account to the approval's own collection."""

from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from server.knowledge.app.mcp_worker_enrollment import EnrollmentRefused
from server.knowledge.app.mcp_worker_enrollment_flow import (
    EnrollmentAuthority,
    EnrollmentRoute,
    _challenge,
)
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
