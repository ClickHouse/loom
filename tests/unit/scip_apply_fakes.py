"""A pending SCIP batch and a fake code repository that serves it, shared by the
`code_scip_apply` worker's unit tests."""

from __future__ import annotations

import hashlib


def pending_batch(ns: str, batch_id: str) -> dict:
    """One complete pending batch of a single part, as the poll returns it."""
    return {
        "org": "clickhouse",
        "namespace": ns,
        "batch_id": batch_id,
        "commit_sha": b"c" * 40,
        "base_sha": b"\x00" * 40,
        "total_parts": 1,
        "producer": "scip-python",
        "created_at": None,
    }


class FakeApplyRepo:
    """The repository calls the apply worker makes, recorded: the polls, the batch
    status writes and the watermark writes with their times."""

    def __init__(self, batches: list[dict], payloads: dict[str, str] | None = None) -> None:
        self.batches = batches
        self.payloads = payloads or {}  # batch_id -> its one part's payload
        self.polls: list[dict] = []
        self.upserts: list[tuple[str, str, str]] = []
        self.states: list[tuple[str, str, str]] = []
        self.states_at: list[tuple[str, object]] = []
        self.fail_mark: set[str] = set()
        self.applying: dict[str, str] = {}  # the batch each tier's `applying_key` names
        self.applying_at: dict[str, str] = {}  # and the commit beside it
        self.watermarks: dict[str, dict] = {}  # each watermark's row, as last written

    async def pending_scip_batches(self, **kw):
        self.polls.append(kw)
        return self.batches

    async def scip_parts(self, org, ns, batch_id, total):
        payload = self.payloads.get(batch_id, '{"commit": "' + "c" * 40 + '"}')
        digest = hashlib.sha256(payload.encode()).hexdigest()
        return [{"seq": 0, "payload": payload, "payload_hash": digest}]

    async def scip_part_hashes(self, batches):
        ((org, ns, batch_id),) = batches
        return await self.scip_parts(org, ns, batch_id, 1)

    async def upsert_scip_batch(self, org, ns, batch_id, **kw):
        if kw["status"] == "failed" and batch_id in self.fail_mark:
            raise RuntimeError("insert timed out")
        self.upserts.append((ns, batch_id, kw["status"]))

    async def get_state(self, org, ns, key):
        return self.applying.get(key, "")

    async def get_state_entry(self, org, ns, key):
        if key not in self.applying:
            return self.watermarks.get(key)
        return {"value": self.applying[key], "detail": self.applying_at.get(key, "")}

    async def get_scip_batch(self, org, ns, batch_id):
        """The batch's last recorded status; pending while the poll returns it."""
        polled = [b for b in self.batches if b["batch_id"] == batch_id]
        recorded = [status for _, b, status in self.upserts if b == batch_id]
        if not polled and not recorded:
            return None
        record = polled[0] if polled else {"batch_id": batch_id, "total_parts": 1}
        return {**record, "status": (recorded or ["pending"])[-1]}

    async def scip_parts_received(self, org, ns, batch_id, total):
        return next((b["total_parts"] for b in self.batches if b["batch_id"] == batch_id), 0)

    async def set_state(self, org, ns, key, value, detail="", *, updated_at=None, past=None):
        if key.endswith("_applying"):
            self.applying[key], self.applying_at[key] = value, detail
            return
        self.states.append((ns, key, value))
        self.states_at.append((key, updated_at))
        self.watermarks[key] = {"value": value, "detail": detail, "updated_at": updated_at}
