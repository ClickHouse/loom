import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

from server.knowledge.domain.mcp_worker_source import (
    WORKER_REGISTRATION,
    WorkerSourceRefused,
    decode_worker_source,
)
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    WorkerSourceHistory,
)
from server.knowledge.store.sources import get_source

ITEMS = [{"type": "resource", "id": "urn:resource:Résumé"}]


def _history(config: dict, items: list = ITEMS) -> WorkerSourceHistory:
    """The raw columns a worker-aware build stores for this registration."""
    raw = json.dumps({WORKER_REGISTRATION: json.dumps(config)})
    return WorkerSourceHistory("", "mcp", raw, json.dumps(items), "")


class TestWorkerSource(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        connection = str(uuid4())
        self.config = {
            "version": 1,
            "worker_id": str(uuid4()),
            "profile_digest": "a" * 64,
            "owner_connection_id": connection,
            "owner_connection_generation": 3,
            "approval_generation": 2,
            "selection_generation": 4,
            "mode": "selected_refresh",
            "reader_policy": "current_team_access",
            "interval_seconds": 300,
        }
        self.source = KnowledgeSource(
            org="org",
            namespace="team",
            name="source",
            kind="mcp",
            source_id=str(uuid4()),
            access=MIRRORED_ACCESS,
            credential_mode="worker",
            owner_subject="alice",
            connection_id=connection,
            worker_history=_history(self.config),
        )

    def test_preserves_exact_selection_and_opaque_worker_connection(self) -> None:
        config, [document] = decode_worker_source(self.source)
        self.assertEqual(document.id, "urn:resource:Résumé")
        self.assertEqual(str(config.owner_connection_id), self.source.connection_id)
        self.assertEqual(config.selection_generation, 4)

    def test_never_interprets_older_or_inactive_authority(self) -> None:
        cases = (
            {"worker_history": _history({**self.config, "version": 2})},
            {"worker_history": None},
            {"kind": "linear"},
            {"credential_mode": "connected"},
            {"credential_enc": "legacy"},
            {"access": "namespace"},
            {"connection_id": str(uuid4())},
            {"active": False},
            {"pending_delete": True},
            {"approval_enc": "sealed"},
            {"registrant_subject": "admin"},
            {"crawl_generation": "1"},
            {"crawl_customer_id": "customer"},
            {"crawl_credential_hash": "hash"},
        )
        for fields in cases:
            with self.subTest(fields=tuple(fields)), self.assertRaises(WorkerSourceRefused):
                decode_worker_source(replace(self.source, **fields))

    def test_rejects_credential_data_ambiguous_modes_and_duplicate_selection(self) -> None:
        cases = ({"credential": "value"}, {"mode": "live"}, {"owner_connection_generation": "3"})
        for fields in cases:
            config = {**self.config, **fields}
            with self.subTest(fields=tuple(fields)), self.assertRaises(WorkerSourceRefused):
                decode_worker_source(replace(self.source, worker_history=_history(config)))
        repeated = _history(self.config, ITEMS * 2)
        with self.assertRaises(WorkerSourceRefused):
            decode_worker_source(replace(self.source, worker_history=repeated))

    async def test_a_stored_worker_row_decodes_from_its_raw_history(self) -> None:
        # This build writes no active worker row, so the row is the one a worker-aware
        # build stores; reading it keeps the raw bytes, and the live read decodes them.
        client = AsyncMock()
        client.query_one.return_value = {
            "org": self.source.org,
            "namespace": self.source.namespace,
            "name": self.source.name,
            "source_id": self.source.source_id,
            "kind": "",
            "source_kind": "mcp",
            "credential_mode": "worker",
            "access": MIRRORED_ACCESS,
            "owner_subject": self.source.owner_subject,
            "connection_id": self.source.connection_id,
            "config_json": _history(self.config).config_json,
            "items_json": json.dumps(ITEMS),
            "active": True,
            "pending_delete": False,
        }
        source = await get_source(
            self.source.org, self.source.namespace, self.source.name, ch=client
        )
        assert source is not None and source.config == {} and source.items == []
        assert decode_worker_source(source) == decode_worker_source(self.source)
        assert client.query_one.await_args.kwargs["params"] == {
            "org": self.source.org,
            "ns": self.source.namespace,
            "name": self.source.name,
        }
