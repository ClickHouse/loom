"""What the automatic clean-up expires, and what it leaves (`server.memory.app.clean_up_pass`).
The report's statements, the stores and the audit log are fakes: the report lists every
memory of the namespace as misleading, and a write is what the next head read answers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest

from server.core.hashing import sha256_value
from server.insights.api.models_audit import AuditListRow
from server.memory.app import clean_up, clean_up_pass
from server.memory.app.apply import mirror as search_mirror
from server.memory.app.auto_resolution import EVENT_TYPE
from server.memory.domain.clean_up import Group, ReportRow
from server.memory.domain.record_kinds import CLEAN_UP_TAKEN
from server.memory.store import MemoryRow, next_version, pg_held_admission
from server.memory.store.pg_memory import AdmissionContendedError
from server.observability import audit
from server.settings import settings
from server.workers import pass_context
from server.workers.registry import worker_spec
from server.workers.supervisor import next_interval_seconds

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
        self.unwritable: set[str] = set()
        self.head_reads = 0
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
        self.head_reads += 1
        return {key: self.heads[key[-1]] for key in keys if key[-1] in self.heads}

    async def insert(self, rows: Any, heads: Any, *, exact: bool, **_: Any) -> None:
        assert exact
        for row, head in zip(rows, heads, strict=True):
            if head.memory_key in self.moved:
                raise AdmissionContendedError("the head moved")
            if head.memory_key in self.unwritable:
                raise TimeoutError("the store did not answer")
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
async def test_a_failed_search_mirror_is_recorded_and_the_repair_expires_the_vectors(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Search reads the vector row's own `expires_at`, so an expiry whose mirror failed
    stays findable. The failure is recorded, and the repair copies the expired head onto
    the vectors, through the embeddings store's own copy code."""
    from server.memory.app import projection_failures as pf
    from server.memory.store import embeddings
    from tests.unit.claims_fake import no_erasure

    world.memory("deploy", tags=["ops"])
    head = world.heads["deploy"]
    vector = {
        **{c: getattr(head, c) for c in ("org", "namespace", "agent", "user_id", "session_id")},
        "memory_key": "deploy",
        "scope": "agent",
        "embedding_model": "m",
        "content_sha256": head.content_sha256,
        "content_excerpt": "what deploy says",
        "embedding": [0.1],
        "tags": ["ops"],
        "confidence": 0.8,
        "expires_at": None,
        "version": head.version,
        "created_at": datetime(2026, 1, 1),
    }
    down = True
    inserted: list[dict[str, Any]] = []

    async def live_rows(ch: Any, keys: Any, **_: Any) -> list[dict[str, Any]]:
        return [vector]

    async def insert(rows: Any, *, ch: Any = None, **_: Any) -> list[dict[str, Any]]:
        if down:
            raise ConnectionError("insert refused")
        inserted.extend(rows)
        return list(rows)

    recorded: list[dict[str, Any]] = []

    async def record(rows: Any, **_: Any) -> None:
        recorded.extend(rows)

    monkeypatch.setattr(clean_up_pass.apply, "mirror", search_mirror)
    monkeypatch.setattr(embeddings, "_live_rows_for_keys", live_rows)
    monkeypatch.setattr(embeddings, "insert_embedding_rows", insert)
    monkeypatch.setattr(embeddings, "retire_copies_under_unembedded_heads", _answers(0))
    monkeypatch.setattr(embeddings, "_default_client", lambda: object())
    monkeypatch.setattr(pf, "insert_projection_failures", record)

    assert (await clean_up_pass.run())["expired"] == 1
    expired = world.heads["deploy"]
    [failure] = recorded
    assert (failure["projection"], failure["source_operation"], failure["memory_keys"]) == (
        pf.EXPIRY_MIRROR,
        "worker.memory_clean_up",
        ["deploy"],
    )
    key = ["o", "n", "bot", "-", "-", "deploy"]
    assert json.loads(failure["payload"]) == {
        "items": [[key, expired.version, "demote"]],
        "user_id": "-",
    }

    down = False

    async def heads(keys: Any, **_: Any) -> dict[Any, MemoryRow]:
        return await world.heads_of(keys)

    marked: list[Any] = []

    class Repair:
        async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
            marked.append(params["failure_ids"])

    monkeypatch.setattr("server.memory.store.memory_rows_by_identity_keys", heads)
    no_erasure(monkeypatch)
    [result] = await pf.retry_failures([pf._row_from_ch(failure)], ch=Repair())
    assert result.resolved and marked == [[failure["failure_id"]]]
    [copy] = inserted
    assert copy["version"] == expired.version + 1  # below a later write's vectors
    # The vector expires with its memory, so search stops serving it.
    assert copy["expires_at"] == expired.expires_at is not None
    assert copy["tags"] == ["ops", CLEAN_UP_TAKEN]
    assert (copy["content_excerpt"], copy["embedding"]) == ("what deploy says", [0.1])


@pytest.mark.asyncio
async def test_a_turn_cancelled_mid_mirror_still_records_the_failed_mirrors(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn cancelled while it mirrors an expiry still records the failed mirrors of the
    expiries before: anyio cancels again at each await, so the record runs to its end
    outside the cancelled turn rather than at an insert the cancel stops."""
    from server.memory.app import projection_failures as pf
    from server.memory.store.rows import identity_key

    world.memory("deploy")
    world.memory("rollback")
    scope = anyio.CancelScope()
    calls: list[str] = []  # each mirror's key, in the order the report took them

    async def reemit(items: Any, **_: Any) -> int:
        calls.append(items[0][0][-1])
        if len(calls) == 1:
            raise ConnectionError("insert refused")
        scope.cancel()  # the pass goes away while the second expiry's mirror is in flight
        await asyncio.sleep(1)
        return len(items)

    recorded: list[list[dict[str, Any]]] = []

    async def record(rows: Any, **_: Any) -> None:
        await asyncio.sleep(0.01)  # the insert waits on the server
        recorded.append(rows)

    monkeypatch.setattr(clean_up_pass.apply, "mirror", search_mirror)
    monkeypatch.setattr("server.memory.store.reemit_embedding_rows_for_keys", reemit)
    monkeypatch.setattr(pf, "insert_projection_failures", record)
    with scope:
        await clean_up_pass.run()
    assert scope.cancelled_caught
    first = calls[0]
    [[failure]] = recorded
    assert (failure["source_operation"], failure["memory_keys"]) == (
        "worker.memory_clean_up",
        [first],
    )
    assert json.loads(failure["payload"])["items"] == [
        [list(identity_key(world.heads[first])), world.heads[first].version, "demote"]
    ]


@pytest.mark.asyncio
async def test_a_write_held_over_a_memory_it_expires_keeps_the_expiry_it_kept(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass picks a memory by what it holds, so it commits as the expiry pass does
    (`pg_held_admission.applying_expiry`): a write held over the memory keeps the expiry it
    kept, as it would had it committed first, and does not land expired."""
    applying: list[str | None] = []

    async def insert(rows: Any, heads: Any, **kw: Any) -> None:
        applying.append(pg_held_admission._expiring.get())
        await world.insert(rows, heads, **kw)

    monkeypatch.setattr(clean_up_pass.memory_repo, "insert_versions_over_heads", insert)
    world.memory("deploy")
    await clean_up_pass.run()
    assert applying == [""]
    assert world.expired() == ["deploy"]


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


@pytest.mark.asyncio
async def test_a_memory_that_cannot_be_written_holds_back_no_other_of_its_record(
    world: _World,
) -> None:
    for key in ("first", "second", "third"):
        world.memory(key)
    world.unwritable = {"second"}
    ctx = pass_context.begin(clean_up_pass.WORKER)
    done = await clean_up_pass.run()
    assert (done["expired"], done["failed"]) == (2, 1)
    assert world.expired() == ["first", "third"]
    assert [(what, error) for what, error, _ in ctx.failures] == [("memory", "TimeoutError")]


@pytest.mark.asyncio
async def test_a_small_rest_of_the_day_is_found_in_few_reads(world: _World) -> None:
    """One more may go today, behind 300 rows a person has taken over since the report."""
    world.record({"reason": "clean_up_misleading", "retired": [{"memory_id": "m"}] * 49})
    for n in range(300):
        world.memory(f"typed{n:03}", source_class="asserted")
    world.memory("deploy")
    assert (await clean_up_pass.run())["expired"] == 1
    assert world.expired() == ["deploy"]
    assert world.head_reads == 4


async def _paged(
    monkeypatch: pytest.MonkeyPatch, namespaces: list[str], cursor: str
) -> pass_context.PassContext:
    """One supervised pass, two namespaces a page, from where the last one stopped."""

    async def page(after: tuple[str, str], *, limit: int, **_: Any) -> list[tuple[str, str, str]]:
        rows = [("o", name, "misleading") for name in namespaces]
        return [row for row in rows if row[:2] > after][:limit]

    monkeypatch.setattr(clean_up_pass, "clean_up_namespaces", page)
    monkeypatch.setattr(clean_up_pass, "_NAMESPACES", 2)
    ctx = pass_context.begin(clean_up_pass.WORKER, resume_cursor=cursor)
    await clean_up_pass.run()
    return ctx


def _wait(ctx: pass_context.PassContext) -> float:
    """The seconds until the next pass."""
    return next_interval_seconds(worker_spec(clean_up_pass.WORKER), ctx, partial=ctx.count > 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["first", "last"])
@pytest.mark.parametrize("count", [4, 5])
async def test_every_namespace_has_its_turn_a_day_however_many_there_are(
    world: _World, monkeypatch: pytest.MonkeyPatch, count: int, failing: str
) -> None:
    """A page that leaves some is followed soon and the last page, a full one too, by the
    next day's first, whichever of them a namespace failed on."""
    away = "n0" if failing == "first" else f"n{count - 1}"

    async def window_days(org: str, namespace: str) -> int | None:
        if namespace == away:
            raise TimeoutError("the retention could not be read")
        return None

    monkeypatch.setattr(clean_up_pass.past_time, "window_days", window_days)
    names = [f"n{n}" for n in range(count)]
    waits, cursor = [], ""
    for _ in range((count + 1) // 2):
        ctx = await _paged(monkeypatch, names, cursor)
        waits.append(_wait(ctx))
        cursor = ctx.cursor
    soon, day = settings.memory_clean_up_behind_interval_s, settings.memory_clean_up_interval_s
    assert waits == [soon] * (len(waits) - 1) + [day]
    assert world.leases == [f"memory-clean-up/o/{name}" for name in names]
    assert json.loads(cursor) == ["", ""]


@pytest.mark.asyncio
async def test_a_pass_out_of_time_leaves_the_rest_to_one_that_follows_soon(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pass_context, "time_left", lambda: 10.0 if world.leases else 900.0)
    ctx = await _paged(monkeypatch, ["n0", "n1"], "")
    assert world.leases == ["memory-clean-up/o/n0"]
    assert json.loads(ctx.cursor) == ["o", "n0"]
    assert _wait(ctx) == settings.memory_clean_up_behind_interval_s
