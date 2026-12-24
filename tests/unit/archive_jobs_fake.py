"""`loom.knowledge_source_archive_imports` held in process memory, for unit tests of what
writes and reads archive import jobs.

`FakeJobs.install(monkeypatch)` answers `archive_imports.job`, `jobs_of`, `active_in_org`,
`cancel_requested`, `insert_job`, `insert_decision`, `index_of` and `insert_index` from
`jobs`, `decisions` and `indexes`, each keyed as the table's sorting key is, so a later
insert of a key replaces the row as a merge does. An index row goes through JSON, as the
table stores it. `now` stands in for the server's clock in `active_in_org`, and
`unreadable` makes every read raise. `inserts` records each insert's row kind and job id in
order, and `rows` each job row inserted.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.archive_jobs import (
    JOB_STALL,
    DecisionRow,
    JobRow,
    JobView,
    last_change,
)
from server.knowledge.store import archive_imports

# (org, namespace, source name, job id)
_Key = tuple[str, str, str, str]


@dataclass
class FakeJobs:
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    jobs: dict[_Key, JobRow] = field(default_factory=dict)
    # (org, namespace, source name, job id) -> row kind -> the decision
    decisions: dict[_Key, dict[str, DecisionRow]] = field(default_factory=dict)
    # (org, namespace, source name, job id) -> the index row's body
    indexes: dict[_Key, dict[str, Any]] = field(default_factory=dict)
    inserts: list[tuple[str, str]] = field(default_factory=list)
    rows: list[JobRow] = field(default_factory=list)
    unreadable: bool = False

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeJobs:
        monkeypatch.setattr(archive_imports, "job", self._job)
        monkeypatch.setattr(archive_imports, "jobs_of", self._jobs_of)
        monkeypatch.setattr(archive_imports, "active_in_org", self._active_in_org)
        monkeypatch.setattr(archive_imports, "cancel_requested", self._cancel_requested)
        monkeypatch.setattr(archive_imports, "insert_job", self._insert_job)
        monkeypatch.setattr(archive_imports, "insert_decision", self._insert_decision)
        monkeypatch.setattr(archive_imports, "index_of", self._index_of)
        monkeypatch.setattr(archive_imports, "insert_index", self._insert_index)
        return self

    def seed(self, job: JobRow, *decisions: DecisionRow) -> JobRow:
        key = _key(job)
        self.jobs[key] = job
        for d in decisions:
            self.decisions.setdefault(key, {})[d.row_kind] = d
        return job

    def view(self, key: _Key) -> JobView:
        return JobView(self.jobs[key], dict(self.decisions.get(key, {})))

    def of(self, job_id: str) -> JobView:
        """The one job of `job_id`, whichever source holds it."""
        (key,) = [k for k in self.jobs if k[3] == job_id]
        return self.view(key)

    def _read(self) -> None:
        if self.unreadable:
            raise ConnectionError("the archive import table is not readable")

    async def _job(
        self, org: str, namespace: str, source: str, job_id: str, *, ch: Any = None
    ) -> JobView | None:
        self._read()
        key = (org, namespace, source, job_id)
        return self.view(key) if key in self.jobs else None

    async def _jobs_of(
        self, org: str, namespace: str, source: str, *, limit: int = 5, ch: Any = None
    ) -> list[JobView]:
        self._read()
        keys = [k for k in self.jobs if k[:3] == (org, namespace, source)]
        keys.sort(key=lambda k: (self.jobs[k].created_at, k[3]), reverse=True)
        return [self.view(k) for k in keys[:limit]]

    async def _active_in_org(self, org: str, *, ch: Any = None) -> list[JobView]:
        self._read()
        views = [self.view(k) for k in self.jobs if k[0] == org]
        return [v for v in views if last_change(v) > self.now - JOB_STALL]

    async def _cancel_requested(
        self, org: str, namespace: str, source: str, job_id: str, *, ch: Any = None
    ) -> bool:
        self._read()
        return "cancel" in self.decisions.get((org, namespace, source, job_id), {})

    async def _insert_job(self, row: JobRow, *, ch: Any = None) -> None:
        self.inserts.append(("job", row.job_id))
        self.rows.append(row)
        self.jobs[_key(row)] = row

    async def _insert_decision(self, row: DecisionRow, *, ch: Any = None) -> None:
        self.inserts.append((row.row_kind, row.job_id))
        key = (row.org, row.namespace, row.source_name, row.job_id)
        self.decisions.setdefault(key, {})[row.row_kind] = row

    async def _index_of(
        self, org: str, namespace: str, source: str, job_id: str, *, ch: Any = None
    ) -> dict[str, Any] | None:
        self._read()
        found = self.indexes.get((org, namespace, source, job_id))
        return json.loads(json.dumps(found)) if found is not None else None

    async def _insert_index(
        self, job: JobRow, body: Mapping[str, Any], *, at: datetime, ch: Any = None
    ) -> None:
        self.inserts.append(("index", job.job_id))
        self.indexes[_key(job)] = json.loads(json.dumps(body, sort_keys=True))


def _key(job: JobRow) -> _Key:
    return (job.org, job.namespace, job.source_name, job.job_id)


__all__ = ["FakeJobs"]
