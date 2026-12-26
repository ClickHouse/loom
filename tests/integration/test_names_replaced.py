"""A memory that names something a replaced decision was about, against live stores:
memory.get says so once the decision's text is replaced, another memory supersedes it or it
is set aside, while the memory is older than that and nobody confirmed it since. An undo of
the replacement, an erasure of either text and a confirmation of the memory each clear it at
the next read, with the list of replacements still held.

Handlers run in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("names-replaced")
AGENT = "claude-code"
STORE = "decisions/session-store"
NOTE = "setup/integration-tests"
REDIS = "Sessions live in Redis."
POSTGRES = "Sessions live in Postgres."
EXPORT = "Export `REDIS_URL` before the integration tests."


@pytest.fixture
async def ns(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.auth import machines
    from server.memory.app import names_replaced

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    names_replaced._LISTS.clear()
    async with _in_process.stores():
        yield f"sessions-{uuid.uuid4().hex[:8]}"


async def _set(ns: str, key: str, value: str, **more: Any) -> Any:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    fields = {"org": ORG, "namespace": ns, "agent": AGENT, "memory_key": key, "value": value}
    fields["wait_for_verdict"] = True  # the list reads its search document
    return await handle_memory_set(MemorySetInput(**fields | more))


async def _decide(ns: str, value: str, key: str = STORE, **more: Any) -> Any:
    return await _set(ns, key, value, **{"memory_type": "decision"} | more)


async def _replaced(ns: str, note: str = EXPORT, **more: Any) -> Any:
    """The decision, the note about what it named, and then the decision's new text."""
    decided = await _decide(ns, REDIS, **more)
    await _set(ns, NOTE, note)
    await _decide(ns, POSTGRES, **more)
    return decided


async def _listed(ns: str) -> None:
    """The namespace's list as its next refresh builds it, with every write in ClickHouse
    (under the Postgres authority a write answers before it is there)."""
    from server.memory.app import names_replaced
    from server.memory.app.search import pg_validation

    await pg_validation.admit(ORG, [ns])
    await names_replaced._refresh((ORG, ns))


async def _marks(ns: str, key: str = NOTE, **more: Any) -> list[dict[str, Any]]:
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get

    out = await handle_memory_get(
        MemoryGetInput(org=ORG, namespace=ns, agent=AGENT, memory_key=key, **more)
    )
    assert out.found
    return out.model_dump(mode="json").get("names_replaced", [])


async def _marked(ns: str, key: str = NOTE) -> list[tuple[str, str, str]]:
    return [(m["name"], m["about"], m["change"]) for m in await _marks(ns, key)]


async def _supersede(ns: str, replaced: Any, by: Any, key: str = STORE) -> None:
    import server.memory.store as memory_repo

    row = {"agent": AGENT, "user_id": "-", "session_id": "-", "memory_key": key}
    row |= {"memory_id": str(replaced.memory_id), "superseded_by": str(by.memory_id)}
    await memory_repo.supersede_duplicates(ORG, [row], namespace=ns, strong=True)


async def _restore(ns: str, key: str = STORE) -> None:
    from server.memory.api.models_crud import MemoryRestoreInput
    from server.memory.app.restore import handle_memory_restore

    out = await handle_memory_restore(
        MemoryRestoreInput(org=ORG, namespace=ns, agent=AGENT, memory_key=key)
    )
    assert out.restored


async def _delete(ns: str, key: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=ns, agent=AGENT, memory_key=key)
    )


async def _redact(written: Any) -> None:
    from server.memory.api.models_crud import MemoryRedactInput
    from server.memory.app.curation import handle_memory_redact

    out = await handle_memory_redact(
        MemoryRedactInput(
            org=ORG, memory_id=str(written.memory_id), version=written.version, reason="a secret"
        )
    )
    assert out.redacted


async def _set_aside(ns: str, **more: Any) -> None:
    from server.memory.api.models_kinds import MemorySetAsideInput
    from server.memory.app.kind_records import handle_memory_set_aside

    await handle_memory_set_aside(
        MemorySetAsideInput(org=ORG, namespace=ns, agent=AGENT, memory_key=STORE, **more)
    )


async def _link(ns: str, from_key: str, to_key: str, **more: Any) -> None:
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.ops import handle_memory_link

    fields = {"org": ORG, "namespace": ns, "from_key": from_key, "to_key": to_key}
    out = await handle_memory_link(MemoryLinkInput(**fields | {"relation": "depends_on"} | more))
    assert out.linked


async def _next_second() -> None:
    await asyncio.sleep(1 - time.time() % 1 + 0.01)


REDIS_URL = [("REDIS_URL", "Redis", "replaced")]


async def test_get_marks_a_note_that_names_what_was_replaced(ns: str) -> None:
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app.handlers import handle_memory_get_by_id_op

    await _decide(ns, REDIS)
    note = await _set(ns, NOTE, EXPORT)
    await _set(ns, "ops/load", "Redistribute the load across the pools.")
    await _listed(ns)
    assert await _marks(ns) == []
    stands = await _decide(ns, POSTGRES)
    await _listed(ns)
    (mark,) = await _marks(ns)
    day = mark["changed_at"]
    assert mark == {
        "name": "REDIS_URL",
        "about": "Redis",
        "change": "replaced",
        "changed_at": day,
        "namespace": ns,
        "memory_key": STORE,
        "memory_id": str(stands.memory_id),
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "text": mark["text"],
    }
    assert mark["text"].startswith("Names `REDIS_URL`. A decision about Redis was replaced on ")
    assert mark["text"].endswith(f": {ns}/{STORE}. Check this note before you rely on it.")
    by_id = await handle_memory_get_by_id_op(
        MemoryGetByIdInput(org=ORG, memory_id=str(note.memory_id))
    )
    assert by_id.model_dump(mode="json")["names_replaced"] == [mark]
    # A note that names nothing replaced, and a read of other fields, carry nothing.
    assert await _marks(ns, "ops/load") == []
    assert await _marks(ns, fields=["value"]) == []


async def test_a_new_text_taken_back_clears_the_mark(ns: str) -> None:
    await _replaced(ns)
    await _set(ns, "ops/db", "Raise POSTGRES_MAX_CONNECTIONS to 200.")
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL
    await _decide(ns, REDIS)
    assert await _marks(ns) == []
    # What stood in between is what was replaced now.
    await _listed(ns)
    assert await _marks(ns) == []
    assert await _marked(ns, "ops/db") == [("POSTGRES_MAX_CONNECTIONS", "Postgres", "replaced")]


async def test_a_superseded_decision_names_what_took_its_place(ns: str) -> None:
    replaced = await _decide(ns, REDIS)
    await _set(ns, NOTE, EXPORT)
    by = await _decide(ns, POSTGRES, "decisions/session-table")
    await _supersede(ns, replaced, by)
    await _listed(ns)
    (mark,) = await _marks(ns)
    assert (mark["memory_key"], mark["memory_id"]) == ("decisions/session-table", str(by.memory_id))
    await _restore(ns)
    assert await _marks(ns) == []


@pytest.mark.parametrize("gone", ["decision", "successor"])
async def test_a_deleted_side_of_a_supersession_clears_the_mark(ns: str, gone: str) -> None:
    replaced = await _decide(ns, REDIS)
    await _set(ns, NOTE, EXPORT)
    by = await _decide(ns, POSTGRES, "decisions/session-table")
    await _supersede(ns, replaced, by)
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL
    await _delete(ns, STORE if gone == "decision" else "decisions/session-table")
    assert await _marks(ns) == []


async def test_a_successor_that_names_the_old_thing_again_clears_the_mark(ns: str) -> None:
    replaced = await _decide(ns, REDIS)
    await _set(ns, NOTE, EXPORT)
    by = await _set(ns, "facts/session-table", POSTGRES)
    await _supersede(ns, replaced, by)
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL
    await _set(ns, "facts/session-table", "Sessions live in Redis again.")
    assert await _marks(ns) == []


async def test_a_decision_set_aside_marks_until_it_is_restored(ns: str) -> None:
    await _decide(ns, REDIS)
    await _set(ns, NOTE, EXPORT)
    await _set_aside(ns, reason="scope")
    await _listed(ns)
    assert await _marked(ns) == [("REDIS_URL", "Redis", "set_aside")]
    await _set_aside(ns, restore=True)
    assert await _marks(ns) == []


async def test_a_deleted_decision_marks_nothing(ns: str) -> None:
    await _replaced(ns)
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL
    await _delete(ns, STORE)
    assert await _marks(ns) == []
    await _listed(ns)
    assert await _marks(ns) == []


async def test_a_redacted_text_marks_nothing(ns: str) -> None:
    first = await _replaced(ns)
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL
    await _redact(first)
    assert await _marks(ns) == []
    await _listed(ns)
    assert await _marks(ns) == []


async def test_a_redaction_in_between_dates_no_replacement(ns: str) -> None:
    from server.memory.store.rows import version_time

    await _decide(ns, REDIS)
    await _set(ns, NOTE, EXPORT)
    secret = await _decide(ns, "Sessions live in Postgres, password hunter2.")
    stands = await _decide(ns, POSTGRES)
    await _next_second()  # a redaction is stamped to the second
    await _redact(secret)
    await _listed(ns)
    (mark,) = await _marks(ns)
    replaced = datetime.fromisoformat(mark["changed_at"])
    assert replaced == version_time(stands.version).replace(tzinfo=UTC)


async def test_a_pinned_note_keeps_its_mark_when_its_first_version_is_redacted(ns: str) -> None:
    await _decide(ns, REDIS)
    first = await _set(ns, NOTE, EXPORT)
    await _decide(ns, POSTGRES)
    await _set(ns, NOTE, EXPORT, pinned=True)
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL
    await _redact(first)
    assert await _marked(ns) == REDIS_URL


async def test_a_moved_decision_marks_nothing(ns: str) -> None:
    from server.memory.api.models_move import MemoryMoveInput
    from server.memory.app.move import handle_memory_move

    await _replaced(ns)
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL
    fields = {"org": ORG, "namespace": ns, "agent": AGENT, "from_key": STORE}
    await handle_memory_move(MemoryMoveInput(**fields, to_key="decisions/sessions"))
    assert await _marks(ns) == []


async def test_a_confirmed_or_corrected_note_is_not_marked(ns: str) -> None:
    from server.memory.api.models_crud import MemoryVerifyInput
    from server.memory.app.verify import handle_memory_verify

    notes = {
        "setup/still-true": EXPORT,
        "setup/checked-before": "The load test reads REDIS_URL from the vault.",
        "setup/corrected": "Staging sets REDIS_URL to a shared host.",
        "setup/tagged": "Point REDIS_URL at port 6380 on a laptop.",
    }
    verify = {"org": ORG, "namespace": ns, "agent": AGENT, "actor": "process:you"}
    await _decide(ns, REDIS)
    for key, text in notes.items():
        await _set(ns, key, text)
    await handle_memory_verify(MemoryVerifyInput(**verify, memory_key="setup/checked-before"))
    await _next_second()  # a confirmation holds to the end of its second
    await _decide(ns, POSTGRES)
    await _set(ns, "setup/tagged", notes["setup/tagged"], tags=["env"])
    await _listed(ns)
    for key in notes:
        assert await _marked(ns, key) == REDIS_URL, key
    await handle_memory_verify(MemoryVerifyInput(**verify, memory_key="setup/still-true"))
    await _set(ns, "setup/corrected", "Staging sets REDIS_URL and DATABASE_URL to shared hosts.")
    assert await _marks(ns, "setup/still-true") == []
    assert await _marks(ns, "setup/corrected") == []


async def test_a_linked_note_carries_its_own_note_instead(ns: str) -> None:
    await _decide(ns, REDIS)
    await _set(ns, NOTE, EXPORT)
    await _set(ns, "reflection:run-1", "The run timed out until REDIS_URL was set.")
    await _link(ns, NOTE, STORE)
    # The edge `run.complete` writes for a run's reflection raises no note of its own.
    await _link(ns, "reflection:run-1", STORE, relation="derived_from", run_id="run-1")
    await _next_second()
    await _decide(ns, POSTGRES)
    await _listed(ns)
    assert await _marks(ns) == []
    assert await _marked(ns, "reflection:run-1") == REDIS_URL


async def test_only_a_standing_note_and_a_decision_of_the_namespace_count(ns: str) -> None:
    await _decide(ns, REDIS)
    await _set(ns, "ideas/redis", "Shard `REDIS_URL`.", tags=["decision:proposed"])
    await _set(ns, "events/redis", "The team tuned REDIS_URL.", memory_type="episodic")
    await _set(ns, "other/repo", EXPORT, tags=["repo:aaaaaaaaaa"])
    await _decide(ns, "Queues run on Kafka.", "decisions/queue", tags=["repo:bbbbbbbbbb"])
    await _set(ns, "other/kafka", "KAFKA_BROKERS has three hosts.", tags=["repo:aaaaaaaaaa"])
    await _set(ns, "this/kafka", "Consumers read KAFKA_BROKERS at boot.", tags=["repo:bbbbbbbbbb"])
    await _set(ns, "team/preference", "Metrics are in Grafana.", tags=["constraint"])
    await _set(ns, "ops/board", "GRAFANA_URL is set in CI.")
    await _set(ns, "facts/cache", "Celery runs the jobs.")
    await _set(ns, "ops/celery", "CELERY_BROKER is set in CI.")
    await _decide(ns, POSTGRES)
    await _decide(ns, "Queues run on Pulsar.", "decisions/queue", tags=["repo:bbbbbbbbbb"])
    await _set(ns, "team/preference", "Metrics are in Datadog.", tags=["constraint"])
    await _set(ns, "facts/cache", "Temporal runs the jobs. Celery is gone.")
    await _listed(ns)
    assert await _marks(ns, "ideas/redis") == []
    assert await _marks(ns, "events/redis") == []
    # A decision of the whole namespace marks a note of one repository, another
    # repository's decision does not.
    assert await _marked(ns, "other/repo") == REDIS_URL
    assert await _marks(ns, "other/kafka") == []
    assert await _marked(ns, "this/kafka") == [("KAFKA_BROKERS", "Kafka", "replaced")]
    assert await _marked(ns, "ops/board") == [("GRAFANA_URL", "Grafana", "replaced")]
    # A plain fact is no decision.
    assert await _marks(ns, "ops/celery") == []


async def test_another_namespace_and_another_user_mark_nothing(
    ns: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.app import names_replaced

    await _replaced(f"{ns}-other")
    await _set(ns, NOTE, EXPORT)
    await _listed(ns)
    assert await _marks(ns) == []
    # A token bounded to one user, and another user's decision.
    await _decide(ns, REDIS, "decisions/mine", user_id="ana")
    await _set(ns, "setup/bo", EXPORT, user_id="bo")
    await _decide(ns, POSTGRES, "decisions/mine", user_id="ana")
    await _listed(ns)
    assert await _marks(ns, "setup/bo", user_id="bo") != []
    bounded = ReadFilters(scope="user", user_id="bo", session_id=None)
    monkeypatch.setattr(names_replaced, "request_scope", lambda: bounded)
    assert await _marks(ns, "setup/bo", user_id="bo") == []


async def test_a_name_late_in_a_long_note_is_found(ns: str) -> None:
    await _replaced(ns, note=f"{'The suite needs its services up. ' * 60}{EXPORT}")
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL


async def test_a_name_a_later_decision_still_uses_marks_nothing(ns: str) -> None:
    from server.memory.app import names_replaced

    limits = "Rate limit counters are kept in Redis."
    await _decide(ns, limits, "decisions/rate-limit")
    await _replaced(ns)
    await _listed(ns)
    assert await _marked(ns) == REDIS_URL  # it was decided before the replacement
    await _decide(ns, f"{limits} A restart may lose them.", "decisions/rate-limit")
    names_replaced._LISTS.clear()  # what was read of a name stands for a while
    await _listed(ns)
    assert await _marks(ns) == []


async def test_a_name_in_more_than_twenty_notes_marks_nothing(ns: str) -> None:
    from server.memory.app import names_replaced

    await _decide(ns, REDIS)
    for i in range(20):
        await _set(ns, f"setup/{i}", f"Step {i}: export `REDIS_URL` for shard {i}.")
    await _decide(ns, POSTGRES)
    await _listed(ns)
    assert await _marked(ns, "setup/3") == REDIS_URL
    await _set(ns, "setup/20", "Step 20: export `REDIS_URL` for shard 20.")
    names_replaced._LISTS.clear()  # the answer of the read before stands for a while
    await _listed(ns)
    assert await _marks(ns, "setup/3") == []


async def test_a_note_written_often_is_one_note(ns: str) -> None:
    """Fails when the rows of one memory, one a version until they merge, count as that many
    memories and make its name too general to mark."""
    from server.core.ch import get_client
    from server.memory.app import names_replaced

    await _replaced(ns)
    await _listed(ns)
    await get_client().execute(
        "INSERT INTO loom.memory_embeddings SELECT e.* REPLACE (e.version + n.number + 1 AS version)"
        " FROM loom.memory_embeddings AS e CROSS JOIN numbers({rows:UInt32}) AS n"
        " WHERE e.org = {org:String} AND e.namespace = {ns:String} AND e.memory_key = {key:String}"
        " SETTINGS optimize_on_insert = 0",
        {"org": ORG, "ns": ns, "key": NOTE, "rows": names_replaced.store.NAMING_ROWS},
    )
    assert await _marked(ns) == REDIS_URL
