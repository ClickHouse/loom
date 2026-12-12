"""A sign-in names a soft-deleted restricted namespace only where it can bring it back: a
live direct admin grant, on a sign-in whose own role reaches admin. No fan-out reads a
soft-deleted namespace, standard or restricted: a call reaches one only by naming it."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.authz import identity_write
from server.auth.login import widen_with_restricted_grants
from server.core.repo_base import _default_client
from server.identity.app import namespace_kinds
from server.identity.app.directory import IdentityDirectory
from tests.integration._resources import unique_org

# namespace -> (classification, active, ann's grant role, grant revoked)
ROWS = {
    "r-live-viewer": ("restricted", True, "viewer", False),
    "r-gone-admin": ("restricted", False, "admin", False),
    "r-gone-writer": ("restricted", False, "writer", False),
    "r-gone-revoked": ("restricted", False, "admin", True),
    "s-gone-admin": ("standard", False, "admin", False),
    "s-live-admin": ("standard", True, "admin", False),
}


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    ch: Any = _default_client()
    await ch.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    name = unique_org("soft-deleted-reach")
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    namespaces = [
        {
            "org": name,
            "namespace": ns,
            "kind": "memory",
            "active": active,
            "visibility": "private",
            "classification": classification,
            "join_policy": "closed",
            "created_at": now,
            "updated_at": now,
        }
        for ns, (classification, active, _, _) in ROWS.items()
    ]
    grants = [
        {
            "org": name,
            "namespace": ns,
            "subject": "Ann",  # the claim matches every case of the subject's spellings
            "role": role,
            "granted_by": "test",
            "revoked_at": now if revoked else None,
            "status": "active",
            "version": time.time_ns(),
        }
        for ns, (_, _, role, revoked) in ROWS.items()
    ]
    with identity_write(name):
        await ch.insert("loom.namespaces", namespaces)
    await ch.insert("loom.namespace_grants", grants)
    namespace_kinds.forget(name)
    try:
        yield name
    finally:
        namespace_kinds.forget(name)
        for table in ("loom.namespaces", "loom.namespace_grants"):
            await ch.execute(
                f"DELETE FROM {table} WHERE org = {{org:String}}", params={"org": name}
            )
        await ch.disconnect()


async def test_a_sign_in_that_reaches_admin_names_the_deleted_restricted_names_it_administers(
    org: str,
) -> None:
    revives = await widen_with_restricted_grants("ann", org, ["ann"], revives=True)
    assert revives == ["ann", "r-gone-admin", "r-live-viewer"]


async def test_a_writer_sign_in_names_live_restricted_names_only(org: str) -> None:
    assert await widen_with_restricted_grants("ann", org, ["ann"]) == ["ann", "r-live-viewer"]


@pytest.mark.parametrize("kinds", [None, ""], ids=["memory-kinds", "every-kind"])
async def test_no_fanout_reads_a_soft_deleted_namespace(org: str, kinds: str | None) -> None:
    claimed = ["ann", *ROWS]
    swept = await IdentityDirectory().fanout_namespaces(org, claimed, kinds)
    assert swept == ["ann", "r-live-viewer", "s-live-admin"]


async def test_a_delete_leaves_this_process_fanout_at_once(org: str) -> None:
    from server.identity.app.namespace import delete_namespace

    directory = IdentityDirectory()
    assert await directory.fanout_namespaces(org, ["s-live-admin"], "") == ["s-live-admin"]
    assert (await delete_namespace(org, "s-live-admin")).deleted
    assert await directory.fanout_namespaces(org, ["s-live-admin"], "") == []
