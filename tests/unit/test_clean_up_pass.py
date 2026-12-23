"""What the automatic clean-up expires, and what it leaves (`server.memory.app.clean_up_pass`).
The report's statements, the stores and the audit log are fakes: the report lists every
memory of the namespace as misleading, and a write is what the next head read answers."""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.insights.api.models_audit import AuditListRow
from server.memory.app import clean_up, clean_up_pass
from server.memory.app.auto_resolution import EVENT_TYPE
from server.memory.domain.clean_up import Group, ReportRow
from server.memory.domain.record_kinds import CLEAN_UP_TAKEN
from server.memory.store import MemoryRow, next_version
from server.memory.store.pg_memory import AdmissionContendedError
from server.observability import audit

NOON = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
# The columns an expiry changes.
WRITTEN = ("version", "tags", "expires_at", "on_expire", "expire_reason")


class _World:
    """One namespace with the clean-up on, its memories and its audit log."""

    def __init__(self) -> None:
        self.now = NOON
        self.heads: dict[str, MemoryRow] = {}
        self.audited: list[AuditListRow] = []
        self.audit_away = False
        self.moved: set[str] = set()
        self.mirrored: list[str] = []
        self.group_reads = 0
        self.leases: list[str] = []

    def memory(self, key: str, **columns: Any) -> None:
        text = f"what {key} says"
        row: dict[str, Any] = {
            "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
            "org": "o",
            "namespace": "n",
            "agent": "bot",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": json.dumps(text),
            "content_sha256": sha256_value(text),
            "source_class": "extracted",
            "confidence": 0.8,
            "pinned": False,
            "expires_at": None,
            "version": next_version(),
            "created_at": datetime(2026, 1, 1),
        }
        self.heads[key] = MemoryRow(**(row | columns))

    def expired(self) -> list[str]:
        return sorted(k for k, head in self.heads.items() if head.expires_at is not None)

    def next_day(self) -> None:
        self.now += timedelta(days=1)
        clean_up._kept.clear()

    async def group_rows(self, org: str, namespace: str, group: Group, **_: Any) -> Any:
        self.group_reads += 1
        rows = [
            ReportRow(
                memory_key=head.memory_key,
                memory_id=str(head.memory_id),
                agent=head.agent,
                user_id=head.user_id,
                session_id=head.session_id,
                sha=head.content_sha256,
                written_on="2026-01-01",
                misled=3,
                served_days=12,
            )
            for head in self.heads.values()
        ]
        return rows, len(rows)

    async def kept_since(self, org: str, **_: Any) -> datetime:
        return datetime(2026, 1, 1)

    async def heads_of(self, keys: Any) -> dict[Any, MemoryRow]:
        return {key: self.heads[key[-1]] for key in keys if key[-1] in self.heads}

    async def insert(self, rows: Any, heads: Any, *, exact: bool, **_: Any) -> None:
        assert exact
        for row, head in zip(rows, heads, strict=True):
            if head.memory_key in self.moved:
                raise AdmissionContendedError("the head moved")
            changed = {c: row[c] for c in WRITTEN}
            self.heads[head.memory_key] = head.model_copy(update=changed)

    async def emit(self, event_type: str, *, subject: Any, actor: str, **_: Any) -> bool:
        if self.audit_away:
            return False
        self.record(subject, event_type=event_type, actor=actor)
        return True

    def record(self, subject: Any, *, event_type: str = EVENT_TYPE, actor: str = "a") -> None:
        self.audited.append(
            AuditListRow(
                ts=self.now,
                event_type=event_type,
                org="o",
                namespace="n",
                actor=actor,
                subject=json.dumps(subject),
                request_id="-",
                row_hash="-",
            )
        )

    async def namespace_events(
        self,
        org: str,
        namespace: str,
        event_type: str,
        *,
        since: Any,
        limit: int,
        reasons: Any,
        **_: Any,
    ) -> list[AuditListRow]:
        rows = [
            r
            for r in reversed(self.audited)
            if r.ts >= since and (not reasons or json.loads(r.subject)["reason"] in reasons)
        ]
        return rows[:limit]

    async def mirror(self, head: MemoryRow, **_: Any) -> None:
        self.mirrored.append(head.memory_key)


def _answers(value: Any) -> Any:
    async def answer(*_: Any, **__: Any) -> Any:
        return value

    return answer


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    made = _World()

    @contextlib.asynccontextmanager
    async def lease(name: str, **_: Any) -> Any:
        made.leases.append(name)
        yield

    monkeypatch.setattr(clean_up_pass.private_notes, "ready", _answers(True))
    monkeypatch.setattr(clean_up_pass, "clean_up_namespaces", _answers([("o", "n", "misleading")]))
    monkeypatch.setattr(clean_up_pass, "cluster_lease", lease)
    monkeypatch.setattr(clean_up_pass.past_time, "window_days", _answers(None))
    monkeypatch.setattr(clean_up_pass.curator_gates, "served", _answers("open"))
    monkeypatch.setattr(clean_up_pass, "namespace_events", made.namespace_events)
    monkeypatch.setattr(clean_up_pass, "utc_now", lambda: made.now)
    monkeypatch.setattr(clean_up_pass, "get_client", lambda: None)
    monkeypatch.setattr(clean_up_pass.memory_repo, "insert_versions_over_heads", made.insert)
    monkeypatch.setattr(clean_up_pass.apply, "mirror", made.mirror)
    monkeypatch.setattr(clean_up, "memory_rows_by_identity_keys", made.heads_of)
    monkeypatch.setattr(clean_up.store, "group_rows", made.group_rows)
    monkeypatch.setattr(clean_up.store, "kept_since", made.kept_since)
    monkeypatch.setattr(audit, "emit", made.emit)
    clean_up._kept.clear()
    return made


@pytest.mark.asyncio
async def test_a_day_takes_fifty_however_many_passes_and_other_records(world: _World) -> None:
    """The first fifty go today, by either pass of the day, and the rest tomorrow. The
    namespace's other retirements, more than the pass reads, hide none of its own."""
    for n in range(120):
        world.memory(f"k{n:03}")
    first = await clean_up_pass.run()
    assert (first["namespaces"], first["expired"]) == (1, 50)
    assert world.leases == ["memory-clean-up/o/n"]
    for _ in range(2000):
        world.record({"reason": "conflict_resolver", "retired": []})
    assert (await clean_up_pass.run())["expired"] == 0
    world.next_day()
    assert (await clean_up_pass.run())["expired"] == 50
    world.next_day()
    assert (await clean_up_pass.run())["expired"] == 20
    assert len(world.expired()) == 120


@pytest.mark.asyncio
async def test_an_expired_memory_says_why_and_is_recorded(world: _World) -> None:
    world.memory("deploy", tags=["ops"])
    await clean_up_pass.run()
    head = world.heads["deploy"]
    assert (head.on_expire, head.expire_reason) == ("tombstone", "Misled 3 times, never used")
    assert head.tags == ["ops", CLEAN_UP_TAKEN]
    assert world.mirrored == ["deploy"]
    [record] = world.audited
    subject = json.loads(record.subject)
    assert (record.event_type, record.actor) == (EVENT_TYPE, "worker:memory_clean_up")
    assert subject["reason"] == "clean_up_misleading"
    assert subject["retired"] == [
        {
            "memory_id": str(head.memory_id),
            "memory_key": "deploy",
            "agent": "bot",
            "user_id": "-",
            "session_id": "-",
            "detail": "Misled 3 times, never used",
        }
    ]


@pytest.mark.asyncio
async def test_a_memory_someone_stands_behind_or_took_back_stays(world: _World) -> None:
    """A person's own, one with an expiry of its own, and one whose expiry was undone after
    its record left the days the pass reads."""
    world.memory("typed", source_class="asserted")
    world.memory("imported", source_class="imported")
    world.memory("ends_later", expires_at=datetime.now(UTC) + timedelta(days=9))
    world.memory("undone", tags=[CLEAN_UP_TAKEN])
    done = await clean_up_pass.run()
    assert (done["expired"], done["failed"]) == (0, 0)
    assert world.expired() == ["ends_later"]
    assert world.audited == []


@pytest.mark.asyncio
async def test_a_memory_that_moved_keeps_its_change_and_is_not_taken_the_next_day(
    world: _World,
) -> None:
    world.memory("busy")
    world.memory("idle")
    world.moved = {"busy"}
    done = await clean_up_pass.run()
    assert (done["expired"], done["moved"]) == (1, 1)
    world.moved = set()
    world.next_day()
    assert (await clean_up_pass.run())["expired"] == 0
    assert world.expired() == ["idle"]


@pytest.mark.asyncio
async def test_nothing_expires_whose_record_was_not_written(world: _World) -> None:
    world.memory("deploy")
    world.audit_away = True
    done = await clean_up_pass.run()
    assert (done["expired"], done["failed"]) == (0, 1)
    assert world.expired() == []


@pytest.mark.asyncio
async def test_a_namespace_that_removes_memories_by_age_is_left_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.memory("deploy")
    monkeypatch.setattr(clean_up_pass.past_time, "window_days", _answers(365))
    done = await clean_up_pass.run()
    assert (done["skipped_retention"], done["expired"]) == (1, 0)
    assert world.group_reads == 0


@pytest.mark.asyncio
async def test_a_restricted_namespace_is_read_only_where_they_are_served(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.memory("deploy")
    monkeypatch.setattr(clean_up_pass.curator_gates, "served", _answers(""))
    assert (await clean_up_pass.run())["expired"] == 0
    assert world.group_reads == 0


@pytest.mark.asyncio
async def test_a_pass_holds_until_every_server_keeps_the_tag(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.memory("deploy")
    monkeypatch.setattr(clean_up_pass.private_notes, "ready", _answers(False))
    assert not any((await clean_up_pass.run()).values())
    assert world.group_reads == 0


@pytest.mark.asyncio
async def test_unused_memories_go_only_where_the_admin_chose_them_too(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both groups share the day's fifty, the misleading ones first."""

    async def group_rows(org: str, namespace: str, group: Group, **kw: Any) -> Any:
        rows, _ = await world.group_rows(org, namespace, group, **kw)
        listed = [r for r in rows if r.memory_key.startswith(group)]
        return listed, len(listed)

    monkeypatch.setattr(clean_up.store, "group_rows", group_rows)
    for n in range(30):
        world.memory(f"misleading{n:02}")
        world.memory(f"unused{n:02}")
    both = [("o", "n", "misleading_and_unused")]
    monkeypatch.setattr(clean_up_pass, "clean_up_namespaces", _answers(both))
    assert (await clean_up_pass.run())["expired"] == 50
    assert sum(key.startswith("misleading") for key in world.expired()) == 30
    assert [json.loads(r.subject)["reason"] for r in world.audited] == [
        "clean_up_misleading",
        "clean_up_unused",
    ]


@pytest.mark.asyncio
async def test_one_namespace_that_fails_stops_no_other(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def window_days(org: str, namespace: str) -> int | None:
        if namespace == "away":
            raise TimeoutError("the retention could not be read")
        return None

    world.memory("deploy")
    pages = [("o", "away", "misleading"), ("o", "later", "a word of a newer build")]
    monkeypatch.setattr(
        clean_up_pass, "clean_up_namespaces", _answers([*pages, ("o", "n", "misleading")])
    )
    monkeypatch.setattr(clean_up_pass.past_time, "window_days", window_days)
    done = await clean_up_pass.run()
    assert (done["namespaces"], done["failed"], done["expired"]) == (2, 1, 1)
