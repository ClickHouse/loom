"""Fakes for the `knowledge_document_purge` worker's pass: a clock, the removal records
in walk order, the purge's answers, and a driver that runs one pass and answers what the
supervisor would record (outcome, cursor, behind or idle)."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.domain.removals import Removal
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store.document_purge import PurgeResult
from server.knowledge.workers import document_purge as worker

EPOCH = datetime(2026, 12, 1, tzinfo=UTC)


@dataclass
class FakeClock:
    """Seconds since `EPOCH`, for the pass's deadline and its wall clock."""

    seconds: float = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def time(self) -> float:
        return EPOCH.timestamp() + self.seconds

    def now(self) -> datetime:
        return EPOCH + timedelta(seconds=self.seconds)

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


@dataclass
class FakeRemovals:
    """`loom.document_removals` in walk order, with what the pass wrote."""

    clock: FakeClock
    records: list[tuple[str, str, Removal]] = field(default_factory=list)
    finished: list[removals_store.FinishedKey] = field(default_factory=list)
    states: list[tuple[str, list[str]]] = field(default_factory=list)
    tombstoned: list[list[str]] = field(default_factory=list)
    tombstone_answer: list[str] | None = None  # None: every address asked
    deleted_finished: list[tuple[str, str, int, datetime]] = field(default_factory=list)
    selections: int = 0
    fail_delete: bool = False

    def add_removed(self, org: str, ns: str, uris: Sequence[str], at: datetime) -> None:
        for uri in uris:
            key = f"{uri:>64}"[:64]
            self.records.append(
                (
                    org,
                    ns,
                    Removal(
                        removal_id=f"r-{uri}",
                        kind="privacy",
                        cause="retention",
                        state="removed",
                        source_name="",
                        item_type="other_document",
                        item_time=None,
                        hold_ids=(),
                        pass_id="",
                        source_uri=uri,
                        address_sha256=key,
                        doc_id=f"d-{uri}",
                        changed_at=at,
                    ),
                )
            )
        self.records.sort(key=lambda r: (r[0], r[1], r[2].address_sha256, r[2].removal_id))

    def add_finished(self, org: str, ns: str, n: int, age_days: float) -> None:
        at = self.clock.now() - timedelta(days=age_days)
        self.finished += [
            removals_store.FinishedKey(org, ns, f"{i:064d}", f"f{i}", at) for i in range(n)
        ]

    async def due_for_purge(
        self, after: tuple[str, str, str, str], limit: int
    ) -> list[tuple[str, str, Removal]]:
        out = [
            r
            for r in self.records
            if (r[0], r[1], r[2].address_sha256, r[2].removal_id) > tuple(after)
            and r[2].state == "removed"
        ]
        return out[:limit]

    async def oldest_removed_age_s(self) -> float:
        stamps = [r[2].changed_at for r in self.records if r[2].state == "removed"]
        return (self.clock.now() - min(stamps)).total_seconds() if stamps else 0.0

    async def set_state(
        self, org: str, ns: str, removals: Sequence[Removal], state: str, **_: Any
    ) -> list[Removal]:
        names = {r.removal_id for r in removals}
        self.states.append((state, sorted(r.source_uri for r in removals)))
        self.records = [
            (o, n, r if r.removal_id not in names else _with_state(r, state))
            for o, n, r in self.records
        ]
        return list(removals)

    async def tombstone_again(
        self, org: str, ns: str, removals: Sequence[Removal], **_: Any
    ) -> list[str]:
        uris = sorted({r.source_uri for r in removals})
        self.tombstoned.append(uris)
        return uris if self.tombstone_answer is None else self.tombstone_answer

    async def expired_finished_keys(
        self, *, limit: int = removals_store.FINISHED_PAGE
    ) -> tuple[datetime, list[removals_store.FinishedKey]]:
        self.selections += 1
        cut = self.clock.now() - removals_store.FINISHED_KEPT
        page = sorted((k for k in self.finished if k.changed_at < cut), key=lambda k: k.changed_at)
        return cut, page[:limit]

    async def delete_finished(
        self, org: str, ns: str, keys: Sequence[tuple[str, str]], *, cut: datetime
    ) -> int:
        if self.fail_delete:
            raise RuntimeError("the delete failed")
        self.deleted_finished.append((org, ns, len(keys), cut))
        return len(keys)


def _with_state(r: Removal, state: str) -> Removal:
    from dataclasses import replace

    return replace(r, state=state)


@dataclass
class FakePurge:
    """`purge_documents`, `residue_by_uri` and `unfinished_mutations` as the pass sees
    them: every address done unless told, the clock moved by `batch_seconds` a call."""

    clock: FakeClock
    batch_seconds: float = 30.0
    unremoved: list[str] = field(default_factory=list)
    unclean: set[str] = field(default_factory=set)
    mutations: list[int] = field(default_factory=list)  # one answer a check; then 0
    calls: list[dict[str, Any]] = field(default_factory=list)
    checks: list[bool] = field(default_factory=list)
    failing: set[str] = field(default_factory=set)  # orgs whose purge raises

    async def purge_documents(
        self, org: str, ns: str, uris: Sequence[str], **kw: Any
    ) -> PurgeResult:
        self.clock.advance(self.batch_seconds)
        self.calls.append({"org": org, "ns": ns, "uris": list(uris), **kw})
        if org in self.failing:
            raise RuntimeError("the bucket refused the delete")
        unremoved = [u for u in uris if u in self.unremoved]
        self.unremoved = [u for u in self.unremoved if u not in unremoved]
        done = [u for u in uris if u not in unremoved]
        return PurgeResult(done=done, left=unremoved, statements=1, unremoved=unremoved)

    async def residue_by_uri(self, org: str, ns: str, uris: Sequence[str], **_: Any) -> dict:
        return {u: {"loom.chunks": 1} for u in uris if u in self.unclean}

    async def unfinished_mutations(self, *, postings: bool = True) -> int:
        self.checks.append(postings)
        return self.mutations.pop(0) if self.mutations else 0


@dataclass
class Ran:
    outcome: dict[str, Any]
    cursor: str
    behind: bool
    idle: bool
    public: dict[str, int]
    failures: list[str]
    lag: list[float]

    @property
    def after(self) -> list[str]:
        return list(json.loads(self.cursor)["after"])


def install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    removals: FakeRemovals,
    purge: FakePurge,
    clock: FakeClock,
    deadline_s: float = 900,
) -> Any:
    """Patch the worker's names; answers an async `run_pass(cursor="")` driver."""
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=clock.monotonic, time=clock.time))
    monkeypatch.setattr(worker.removals_store, "due_for_purge", removals.due_for_purge)
    monkeypatch.setattr(
        worker.removals_store, "oldest_removed_age_s", removals.oldest_removed_age_s
    )
    monkeypatch.setattr(
        worker.removals_store, "expired_finished_keys", removals.expired_finished_keys
    )
    monkeypatch.setattr(worker.removals_store, "delete_finished", removals.delete_finished)
    monkeypatch.setattr(worker.document_removals, "set_state", removals.set_state)
    monkeypatch.setattr(worker.document_removals, "tombstone_again", removals.tombstone_again)
    monkeypatch.setattr(worker.document_purge, "purge_documents", purge.purge_documents)
    monkeypatch.setattr(worker.document_purge, "residue_by_uri", purge.residue_by_uri)
    monkeypatch.setattr(worker.document_purge, "unfinished_mutations", purge.unfinished_mutations)
    monkeypatch.setattr("server.workers.registry.pass_deadline_seconds", lambda _w: deadline_s)
    audits: list[Any] = []

    async def audit_removed(rows: Sequence[Any], **kw: Any) -> None:
        audits.append((list(rows), kw))

    monkeypatch.setattr(worker.removal_audit, "audit_removed", audit_removed)

    async def run_pass(cursor: str = "") -> Ran:
        seen: dict[str, Any] = {
            "cursor": cursor,
            "behind": False,
            "idle": False,
            "public": {},
            "failures": [],
            "lag": [],
        }
        monkeypatch.setattr(worker.pass_context, "resume_cursor", lambda: cursor)
        monkeypatch.setattr(worker.pass_context, "set_cursor", lambda v: seen.update(cursor=v))
        monkeypatch.setattr(
            worker.pass_context, "mark_behind", lambda **_: seen.update(behind=True)
        )
        monkeypatch.setattr(worker.pass_context, "mark_idle", lambda: seen.update(idle=True))
        monkeypatch.setattr(worker.pass_context, "public_counts", lambda **c: seen.update(public=c))
        monkeypatch.setattr(worker.pass_context, "check_stop", lambda: None)
        monkeypatch.setattr(
            worker.pass_context, "note_failure", lambda e, what="": seen["failures"].append(what)
        )
        monkeypatch.setattr(worker.metrics_gauges, "set_purge_lag", seen["lag"].append)

        @contextlib.contextmanager
        def record_pass(_worker: str) -> Iterator[SimpleNamespace]:
            yield SimpleNamespace(outcome={})

        monkeypatch.setattr(worker, "record_pass", record_pass)
        outcome = await worker.run_pass()
        return Ran(
            outcome=outcome,
            cursor=seen["cursor"],
            behind=seen["behind"],
            idle=seen["idle"],
            public=seen["public"],
            failures=seen["failures"],
            lag=seen["lag"],
        )

    run_pass.audits = audits  # type: ignore[attr-defined]
    return run_pass
