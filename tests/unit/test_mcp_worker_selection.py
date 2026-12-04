import asyncio
import unittest
from dataclasses import replace
from unittest.mock import create_autospec, patch
from uuid import UUID

from server.knowledge.app.mcp_worker_read import WorkerReadChannel, WorkerReadRefused
from server.knowledge.app.mcp_worker_selection import SelectionAuthority, verify_worker_selection
from server.knowledge.domain import mcp_worker_setup as setup
from server.knowledge.domain.mcp_identity import ResourceIdentity, selection_sha256
from server.knowledge.domain.mcp_worker_source import ReaderConnection


class TestSelectionVerification(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        connection = ReaderConnection("alice", UUID(int=1), UUID(int=2), 3, "b" * 64)
        self.authority = SelectionAuthority(
            "org", "team", UUID(int=4), UUID(int=5), 6, 7, connection
        )
        self.standing: SelectionAuthority | None = self.authority
        self.resources = tuple(
            ResourceIdentity(id=f"urn:document:{number}", type="resource") for number in range(5)
        )
        self.channel = create_autospec(WorkerReadChannel, instance=True)
        self.started: list[str] = []
        self.inflight = 0
        self.peak = 0

    async def _current(self):
        return self.standing

    async def _check_only(self, scope, *, require_current):
        self.assertEqual(scope, await require_current())
        self.assertEqual(scope.connection_id, self.authority.connection.connection_id)
        self.assertEqual(scope.source_owner, self.authority.connection)
        self.started.append(scope.resource_id)
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            await asyncio.sleep(0)
            self.assertEqual(scope, await require_current())
        finally:
            self.inflight -= 1

    async def _verify(self):
        return await verify_worker_selection(
            self.authority,
            self.resources,
            mode="snapshot",
            channel=self.channel,
            current=self._current,
        )

    async def test_all_resources_are_checked_under_sealed_destination_and_bounded_concurrency(self):
        self.channel.check_access.side_effect = self._check_only
        receipt = await self._verify()
        self.assertEqual(self.started, [item.id for item in self.resources])
        self.assertEqual(self.peak, 2)
        self.assertEqual(self.inflight, 0)
        self.assertEqual(receipt.resources_sha256, selection_sha256(self.resources))
        self.assertEqual(receipt.destination_id, self.authority.destination_id)
        self.assertEqual(receipt.source_id, self.authority.source_id)
        self.assertEqual(receipt.selection_generation, self.authority.selection_generation)

    async def test_the_grant_is_as_old_as_its_oldest_check(self):
        clock = iter(range(1_000, 2_000, 10))

        async def check(scope, *, require_current):
            await self._check_only(scope, require_current=require_current)

        self.channel.check_access.side_effect = check
        with patch("server.knowledge.app.mcp_worker_selection.time.time", lambda: next(clock)):
            receipt = await self._verify()
        self.assertEqual(receipt.confirmed_at, 1_000)
        self.assertEqual(
            receipt.expires_at - receipt.confirmed_at, setup.MAX_SELECTION_GRANT_AGE_SECONDS
        )

    async def test_revocation_cancels_batch_without_a_grant_or_remaining_requests(self):
        async def read(scope, *, require_current):
            if scope.resource_id == self.resources[0].id:
                self.standing = replace(self.authority, approval_generation=8)
            await self._check_only(scope, require_current=require_current)

        self.channel.check_access.side_effect = read
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._verify()
        self.assertEqual(self.channel.check_access.await_count, 2)
        self.assertEqual(self.inflight, 0)


def test_the_largest_selection_is_proved_with_time_left_to_confirm() -> None:
    seconds = setup.proof_seconds(setup.MAX_SETUP_RESOURCES)
    # 120 rounds of two checks and the final authority check, two seconds each; the
    # oldest evidence then has 58 seconds left for the preview and its confirmation.
    assert seconds == 242
    assert setup.MAX_SELECTION_GRANT_AGE_SECONDS - seconds == 58


class TestSelectionCapacity(unittest.IsolatedAsyncioTestCase):
    """A worker that takes one fixed time per check, at a scaled-down check bound."""

    async def _prove(self, count: int, check_seconds: float, per_check: float, *, first=None):
        connection = ReaderConnection("alice", UUID(int=1), UUID(int=2), 3, "b" * 64)
        authority = SelectionAuthority("org", "team", UUID(int=4), UUID(int=5), 6, 7, connection)
        channel = create_autospec(WorkerReadChannel, instance=True)
        checked: list[str] = []

        async def check(scope, *, require_current):
            assert await require_current() == scope
            slow = first is not None and scope.resource_id == "urn:d:0"
            await asyncio.sleep(first if slow else per_check)
            assert await require_current() == scope
            checked.append(scope.resource_id)

        async def current():
            return authority

        channel.check_access.side_effect = check
        items = tuple(ResourceIdentity(id=f"urn:d:{n}", type="resource") for n in range(count))
        with patch.object(setup, "SELECTION_CHECK_SECONDS", check_seconds):
            await verify_worker_selection(
                authority, items, mode="snapshot", channel=channel, current=current
            )
        return checked

    async def test_the_largest_selection_is_proved_by_a_worker_within_the_check_bound(self):
        checked = await self._prove(setup.MAX_SETUP_RESOURCES, 0.04, 0.02)
        self.assertEqual(len(checked), setup.MAX_SETUP_RESOURCES)
        with self.assertRaisesRegex(WorkerReadRefused, "^denied$"):
            await self._prove(setup.MAX_SETUP_RESOURCES + 1, 0.04, 0.02)

    async def test_a_check_past_its_bound_times_out(self):
        with self.assertRaisesRegex(WorkerReadRefused, "^timeout$"):
            await self._prove(4, 0.02, 0.05)
        # One slow identity fails the proof even when the whole proof is well in time.
        with self.assertRaisesRegex(WorkerReadRefused, "^timeout$"):
            await self._prove(10, 0.05, 0.0, first=0.08)
