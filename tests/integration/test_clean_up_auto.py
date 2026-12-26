"""The automatic clean-up over a running server: a misleading memory leaves search at once,
an Undo brings it back before and after the expiry sweep, and it is not taken again; and what
`memory.list` with `deleted_only` answers around that sweep and after a delete.

The clean-up's pass runs in this process, on the stores of the server under test. It reads
every namespace that turned the clean-up on, so each test asserts on its own org. The first
test and the one of the rows a restore would refuse write through the ops, so they hold
under either memory authority.

Skips without LOOM_BASE_URL and without an explicit ClickHouse target
(tests/integration/conftest.py). No provider is called."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from server.memory.app import clean_up, clean_up_pass
from server.memory.domain.record_kinds import CLEAN_UP_TAKEN
from server.memory.store import next_version
from server.memory.store.clean_up import LISTED_MAX
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration.test_memory_clean_up import _ago, _Space, rows_are_clickhouse_s

pytestmark = pytest.mark.asyncio


async def _call(space: _Space, op: str, *, status: int = 200, **body: Any) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=space.url, timeout=30) as http:
        r = await http.post(f"/v1/{op}", json={"org": space.org, "namespace": space.ns, **body})
    assert r.status_code == status, r.text
    answer: dict[str, Any] = r.json()
    return answer


async def _pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """One pass, on a report made now."""

    async def ready() -> bool:
        return True

    monkeypatch.setattr(clean_up_pass.private_notes, "ready", ready)
    clean_up._kept.clear()
    async with _in_process.stores():
        await clean_up_pass.run()


async def _states(space: _Space) -> dict[str, tuple[str, bool]]:
    """Each memory's status and whether it is `expired`."""
    found = await _call(space, "memory.statuses", memory_ids=list(space.ids.values()))
    by_id = {row["memory_id"]: (row["status"], row["expired"]) for row in found["rows"]}
    return {key: by_id[memory_id] for key, memory_id in space.ids.items()}


async def _taken(space: _Space, key: str) -> list[tuple[bool, bool]]:
    """Of the three newest versions of `key`, whether each has the clean-up's tag and is a
    delete: how the dashboard tells what the clean-up left from what came after an Undo."""
    found = await _call(space, "memory.history", agent="bot", memory_key=key, limit=3)
    return [(CLEAN_UP_TAKEN in v["tags"], bool(v["tombstoned_at"])) for v in found["rows"]]


async def test_a_misleading_memory_expires_once_and_an_undo_brings_it_back(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    space = _Space(control_plane_url, ch_client)

    async def served() -> set[str]:
        found = await _call(space, "memory.search", agent="bot", query="window is Friday")
        return {hit["memory_key"] for hit in found["results"]}

    async def served_are(*keys: str) -> None:
        async def same() -> bool:
            return await served() == set(keys)

        await eventually(same, description=f"search serves {sorted(keys)}")

    async def waiting() -> list[str]:
        found = await _call(space, "namespace.worklist", kinds=["misleading_memory"])
        assert found["not_listed"] == []
        return sorted(e["target_key"] for e in found["entries"])

    registered = await _call(
        space, "namespace.register", owner_email="ops@example.invalid", clean_up_auto="misleading"
    )
    assert registered["clean_up_auto"] == "misleading"
    for key, declared in (
        ("deploy", {"source_class": "derived"}),
        ("rollback", {"source_class": "derived"}),
        ("typed", {}),
    ):
        text = f"the {key} window is Friday"
        wrote = await _call(
            space, "memory.set", agent="bot", memory_key=key, value=text, **declared
        )
        space.ids[key] = wrote["memory_id"]

    # Under the Postgres authority the rows reach ClickHouse after the write.
    async def mirrored() -> bool:
        found = ch_client.query(
            "SELECT uniqExact(memory_id) FROM loom.memory WHERE org = {org:String}",
            parameters={"org": space.org},
        )
        return bool(found.result_rows[0][0] == 3)

    await eventually(mirrored, description="the memories are in loom.memory")
    for key in space.ids:
        space.label(key, "misled", 2, days=-0.001)
    await served_are("deploy", "rollback", "typed")
    assert await waiting() == ["deploy", "rollback", "typed"]

    await _pass(monkeypatch)

    # Not swept yet, and no longer served.
    gone, live = ("active", True), ("active", False)
    assert await _states(space) == {"deploy": gone, "rollback": gone, "typed": live}
    await served_are("typed")

    async def only_typed_waits() -> bool:
        return await waiting() == ["typed"]

    await eventually(only_typed_waits, description="an expired memory leaves the worklist")
    deleted = await _call(space, "memory.list", agent="bot", deleted_only=True)
    assert {e["memory_key"]: e.get("expired") for e in deleted["entries"]} == {
        "deploy": True,
        "rollback": True,
    }

    before, taken = (False, False), (True, False)
    assert await _taken(space, "deploy") == [taken, before]

    # Before the sweep the expiry is cleared; after it, the delete is restored.
    undo = {"agent": "bot", "memory_key": "deploy", "clear_expiry": True}
    assert (await _call(space, "memory.touch", **undo))["touched"] is True
    await _call(space, "memory.sweep_expired")
    assert await _states(space) == {"deploy": live, "rollback": ("deleted", False), "typed": live}
    assert await _taken(space, "rollback") == [(True, True), taken, before]
    assert await _taken(space, "deploy") == [taken, taken, before]
    undo["memory_key"] = "rollback"
    assert (await _call(space, "memory.touch", **undo))["touched"] is False
    restored = await _call(space, "memory.restore", agent="bot", memory_key="rollback")
    assert restored["restored"] is True
    await served_are("deploy", "rollback", "typed")
    for key in ("deploy", "rollback"):
        back = await _call(space, "memory.get", agent="bot", memory_key=key)
        assert (back["expires_at"], back["on_expire"], back["expire_reason"]) == (None, "", "")

    await _pass(monkeypatch)
    assert await _states(space) == {"deploy": live, "rollback": live, "typed": live}

    async def recorded() -> bool:
        entries = (await _call(space, "memory.auto_retirements"))["rows"]
        return sorted((e["memory_key"], e["reason"], e["detail"]) for e in entries) == [
            (key, "clean_up_misleading", "Misled twice, never used")
            for key in ("deploy", "rollback")
        ]

    await eventually(recorded, description="each expiry has one record")


@rows_are_clickhouse_s
async def test_memories_the_clean_up_never_takes_hide_none_it_may(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More memories a person wrote than a report lists, each more misleading than the
    captured one."""
    space = _Space(control_plane_url, ch_client)
    await _call(
        space, "namespace.register", owner_email="ops@example.invalid", clean_up_auto="misleading"
    )
    ids = [str(uuid.uuid4()) for _ in range(LISTED_MAX + 1)]
    written = {"agent": "bot", "value": '"typed"', "created_at": _ago(200), "updated_at": _ago(200)}
    space._insert(
        "memory",
        [
            written | {"memory_id": i, "memory_key": f"typed-{i}", "version": next_version()}
            for i in ids
        ],
    )
    misled = {"event_type": "misled", "event_count": 3, "ts": _ago(1), "credited_at": _ago(1)}
    space._insert("memory_usage_events", [misled | {"memory_id": i} for i in ids])
    space.memory("captured", source_class="extracted", user_id="-", session_id="-")
    space.label("captured", "misled", 2)

    await _pass(monkeypatch)
    assert await _states(space) == {"captured": ("active", True)}


@rows_are_clickhouse_s
async def test_deleted_only_lists_an_expired_memory_behind_newer_live_ones(
    control_plane_url: str, ch_client: Any
) -> None:
    space = _Space(control_plane_url, ch_client)
    writer = {"user_id": "-", "session_id": "-"}
    space.memory("swept", tombstoned_at=_ago(1), **writer)
    space.memory("expired", expires_at=_ago(0.01), on_expire="tombstone", **writer)
    space.memory("demoted", expires_at=_ago(0.01), on_expire="demote", **writer)
    space.memory("ends_later", expires_at=_ago(-9), **writer)
    live = {"agent": "bot", "value": '"live"', "created_at": _ago(0), **writer}
    space._insert(
        "memory",
        [
            live
            | {
                "memory_id": str(uuid.uuid4()),
                "memory_key": f"live{n:03}",
                "version": next_version(),
            }
            for n in range(600)
        ],
    )

    async def deleted() -> dict[str, bool | None]:
        page = await _call(space, "memory.list", agent="bot", deleted_only=True, limit=500)
        assert page["total"] == len(page["entries"])
        return {e["memory_key"]: e.get("expired") for e in page["entries"]}

    assert await deleted() == {"swept": None, "expired": True}
    await _call(space, "memory.sweep_expired")
    assert await deleted() == {"swept": None, "expired": None}


async def test_deleted_only_says_which_deleted_rows_a_restore_would_refuse(
    control_plane_url: str, ch_client: Any
) -> None:
    """Five deleted memories: a text and a JSON object a delete removed, one an expiry
    removed that holds the deleted text in another case and spacing, one an expiry
    removed that no deletion names, and one of another user, removed by an expiry, that
    holds the deleted text whole. Each user's list marks the first alone, the row whose
    whole text the delete recorded for its own user. `memory.restore` refuses the first
    three and restores the last two: an entry without the mark says nothing."""
    space = _Space(control_plane_url, ch_client)
    kept, expiring = {"agent": "bot"}, {"agent": "bot", "ttl_seconds": 1}
    written: dict[str, tuple[Any, dict[str, Any]]] = {
        "deleted": ("The deploy window is Friday", kept),
        "record": ({"door": "east", "shift": "night"}, kept),
        "respelled": ("Reminder for ops: the  DEPLOY window is friday, as agreed.", expiring),
        "expired": ("The rollback window is Monday", expiring),
        "others": ("The deploy window is Friday", expiring | {"user_id": "ines"}),
    }
    for key, (value, how) in written.items():
        await _call(space, "memory.set", memory_key=key, value=value, **how)

    def whose(key: str) -> dict[str, Any]:
        """The identity `key` was written under, as a read or a restore names it."""
        how = written[key][1]
        return {"memory_key": key} | {k: how[k] for k in ("agent", "user_id") if k in how}

    async def lapsed() -> bool:
        found = [
            await _call(space, "memory.get", **whose(key))
            for key, (_value, how) in written.items()
            if "ttl_seconds" in how
        ]
        return not any(row["found"] for row in found)

    await eventually(lapsed, interval=0.2, description="the three memories to expire")
    await _call(space, "memory.sweep_expired")
    # After the sweep: the delete refuses the text `respelled` holds, for a later write too.
    for key in ("deleted", "record"):
        removed = await _call(space, "memory.delete", agent="bot", memory_key=key)
        assert removed["tombstoned"] is True

    # Per key: the mark the list gives the row, and whether `memory.restore` refuses it.
    answers = {
        "deleted": (True, True),
        "record": (None, True),
        "respelled": (None, True),
        "expired": (None, False),
        "others": (None, False),
    }

    async def marked() -> bool:
        """Each deleted row's mark, on the list of the user it was written for."""
        marks: dict[str, bool | None] = {}
        for user in ({}, {"user_id": "ines"}):
            page = await _call(space, "memory.list", agent="bot", deleted_only=True, **user)
            marks |= {e["memory_key"]: e.get("restore_refused") for e in page["entries"]}
        return marks == {key: mark for key, (mark, _refused) in answers.items()}

    # A list that could not read the policy in its time leaves the marks out and answers.
    await eventually(marked, description="the list marks the row whose whole text was deleted")
    for key, (_mark, refused) in answers.items():
        asked = whose(key)
        if refused:
            answer = await _call(space, "memory.restore", status=422, **asked)
            detail = answer["detail"]
            assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "forgotten")
        else:
            assert (await _call(space, "memory.restore", **asked))["restored"] is True


@rows_are_clickhouse_s
async def test_the_clean_up_is_refused_where_memories_are_removed_by_age(
    control_plane_url: str, ch_client: Any
) -> None:
    """The setting, the refusal and its record. A later retention is taken, and the pass
    then leaves the namespace alone."""
    space = _Space(control_plane_url, ch_client)
    owner = {"owner_email": "ops@example.invalid"}
    refused = await _call(
        space,
        "namespace.register",
        status=422,
        retention_days=90,
        clean_up_auto="misleading",
        **owner,
    )
    assert refused["detail"]["code"] == "RETENTION_APPLIES"
    await _call(space, "namespace.register", clean_up_auto="misleading", **owner)
    kept = await _call(space, "namespace.register", retention_days=90, **owner)
    assert kept["clean_up_auto"] == "misleading"
    await _call(space, "namespace.register", clean_up_auto="", **owner)
    assert (await _call(space, "namespace.get"))["clean_up_auto"] == ""

    async def recorded() -> bool:
        found = ch_client.query(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
            " AND event_type = 'namespace.clean_up_auto' ORDER BY ts",
            parameters={"org": space.org},
        )
        return [row[0] for row in found.result_rows] == [
            '{"from": "", "to": "misleading"}',
            '{"from": "misleading", "to": ""}',
        ]

    await eventually(recorded, description="each change of the setting is recorded")
