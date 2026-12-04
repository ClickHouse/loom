import unittest
from typing import get_args
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.knowledge.store import pg_mcp_worker_approvals as approvals
from server.knowledge.store.pg_mcp_worker_enrollment import WriteOrigin


class TestWorkerApprovals(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(approvals.pg, "enabled", return_value=True))
        self.key = approvals.ApprovalKey("org", "team", UUID(int=2), "a" * 64)
        self.origin = WriteOrigin("agent", "-", "alice", "asserted")
        self.conn = Mock(is_in_transaction=Mock(return_value=True), fetchrow=AsyncMock())

    async def test_approval_is_locked_and_scoped_to_one_exact_profile(self) -> None:
        self.conn.fetchrow.return_value = {
            "generation": 3,
            "modes": approvals.LIVE,
            "team_access": False,
            "active": True,
        }
        entry = await approvals.current_on(self.conn, self.key, lock=True)
        self.assertEqual(entry, approvals.WorkerApproval(3, approvals.LIVE, False, True))
        query, *args = self.conn.fetchrow.await_args.args
        self.assertIn(
            "org = $1 AND namespace = $2 AND worker_id = $3 AND profile_digest = $4", query
        )
        self.assertTrue(query.endswith(" FOR SHARE NOWAIT"))
        self.assertEqual(tuple(args), self.key.arguments())

    async def test_stale_approval_cannot_write_or_reuse_generation(self) -> None:
        self.conn.fetchrow.return_value = None
        outcome = await approvals.replace_on(
            self.conn,
            self.key,
            expected_generation=4,
            modes=0,
            team_access=False,
            origin=self.origin,
        )
        self.assertIsNone(outcome)
        query, *args = self.conn.fetchrow.await_args.args
        self.assertIn("AND generation = $11", query)
        self.assertIn("nextval('loom.mcp_worker_approval_generations')", query)
        self.assertEqual(args[-1], 4)

    async def test_a_new_approval_cannot_overwrite_an_existing_scope(self) -> None:
        self.conn.fetchrow.return_value = None
        self.assertIsNone(
            await approvals.replace_on(
                self.conn,
                self.key,
                expected_generation=0,
                modes=approvals.LIVE,
                team_access=True,
                origin=self.origin,
            )
        )
        query, *_ = self.conn.fetchrow.await_args.args
        self.assertIn("ON CONFLICT (org, namespace, worker_id, profile_digest) DO NOTHING", query)

    async def test_invalid_or_untransactional_change_never_queries_the_store(self) -> None:
        self.assertIsNone(
            await approvals.replace_on(
                self.conn,
                self.key,
                expected_generation=1,
                modes=0,
                team_access=True,
                origin=self.origin,
            )
        )
        self.conn.is_in_transaction.return_value = False
        with self.assertRaises(RuntimeError):
            await approvals.current_on(self.conn, self.key, lock=True)
        self.conn.fetchrow.assert_not_awaited()

    async def test_a_page_reads_only_the_exact_provisioned_keys(self) -> None:
        keys = ((UUID(int=2), "a" * 64), (UUID(int=3), "b" * 64))
        row = {"worker_id": UUID(int=3), "profile_digest": "b" * 64, "generation": 7}
        row |= {"modes": approvals.SNAPSHOT, "team_access": False, "active": True}
        with patch.object(approvals.pg, "fetch", AsyncMock(return_value=[row])) as fetch:
            found = await approvals.page("org", "team", keys)
        self.assertEqual(
            found, {keys[1]: approvals.WorkerApproval(7, approvals.SNAPSHOT, False, True)}
        )
        query, *args = fetch.await_args.args
        self.assertIn("WHERE org = $1 AND namespace = $2", query)
        self.assertEqual(args, ["org", "team", [UUID(int=2), UUID(int=3)], ["a" * 64, "b" * 64]])
        with self.assertRaises(ValueError):
            await approvals.page("org", "team", (keys[0], keys[0]))
        with self.assertRaises(ValueError):
            await approvals.page("org", "team", tuple((UUID(int=i), "a" * 64) for i in range(51)))

    async def test_without_the_postgres_authority_a_page_is_unknown(self) -> None:
        with (
            patch.object(approvals.pg, "enabled", return_value=False),
            patch.object(approvals.pg, "fetch", AsyncMock()) as fetch,
        ):
            self.assertIsNone(await approvals.page("org", "team", ((UUID(int=2), "a" * 64),)))
        fetch.assert_not_awaited()


def test_every_worker_mode_has_its_own_approval_bit() -> None:
    bits = approvals.MODE_BITS
    assert set(bits) == set(get_args(WorkerMode.__value__))
    assert len(set(bits.values())) == len(bits)
