"""memory.clean_up over a running server: which memories each of its three groups lists.

The memories, their labels, the runs and the receipts are rows written into ClickHouse, so
they can be older than the test. Each rule and each exemption is one memory of one
namespace: a memory whose rule stops holding is named by its key. The last test writes
through the ops, so it holds under either memory authority, and expires what the report
lists.

Skips without LOOM_BASE_URL and without an explicit ClickHouse target
(tests/integration/conftest.py). No provider is called."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import pg
from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value
from server.memory import store as memory_repo
from server.memory.domain.clean_up import WHY_NOT_EXPIRE
from server.memory.domain.delete_marks import move_trace
from server.observability.consumer import UI_CONSUMER
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

rows_are_clickhouse_s = pytest.mark.skipif(
    pg.enabled(), reason="writes memory rows into ClickHouse, which that authority does not read"
)


def _ago(days: float) -> datetime:
    return naive_utc_now() - timedelta(days=days)


class _Space:
    """One namespace of a new org, whose rows are written into the store."""

    def __init__(self, url: str, ch: Any) -> None:
        self.url, self.ch = url, ch
        self.org, self.ns = unique_org("clean-up"), "team"
        self.ids: dict[str, str] = {}

    def _insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        scoped = [{"org": self.org, "namespace": self.ns, **row} for row in rows]
        self.ch.insert(
            f"loom.{table}", [list(r.values()) for r in scoped], column_names=list(scoped[0])
        )

    def memory(
        self, key: str, *, copy: str = "", text: str = "", days: float = 200, **columns: Any
    ) -> None:
        """A version of `key`, written `days` ago; a later one of a key keeps its id. `copy`
        names an agent that holds the key too, and its memory in the other calls."""
        value = text or f"what {key} says"
        row = {
            "memory_id": self.ids.setdefault(copy or key, str(uuid.uuid4())),
            "agent": copy or "bot",
            "memory_key": key,
            "memory_type": "semantic",
            "value": json.dumps(value),
            "content_sha256": sha256_value(value),
            "created_at": _ago(days),
            "updated_at": _ago(days),
            "version": memory_repo.next_version(),
        }
        self._insert("memory", [row | columns])

    def label(
        self,
        key: str,
        event: str,
        count: int,
        *,
        days: float = 1,
        credited_at: datetime | None = None,
    ) -> datetime:
        """An event written `days` ago, and the time of its credit: a label's own, or for
        one that takes a label back that label's, given as `credited_at`."""
        written = _ago(days)
        credited_at = credited_at or written
        self._insert(
            "memory_usage_events",
            [
                {
                    "memory_id": self.ids[key],
                    "event_type": event,
                    "event_count": count,
                    "ts": written,
                    "credited_at": credited_at,
                }
            ],
        )
        return credited_at

    def run(self, run_id: str, *, session: str = "-", **columns: Any) -> None:
        run = {"agent": "bot", "run_id": run_id, "session_id": session, "goal": "fix CI"}
        self._insert("agent_runs", [run | {"started_at": _ago(30)} | columns])

    def receipts(
        self, key: str, *days: float, table: str = "read_receipts", **columns: Any
    ) -> None:
        """A recall that served the memory on each of `days`; the private table records no
        hash of what it served."""
        sha = "" if table == "read_receipts_private" else sha256_value(f"what {key} says")
        served = {"kind": "memory", "item_key": key, "operation": "memory.search"}
        self._insert(
            table,
            [
                served | {"content_sha256": sha, "run_id": "r-tells"} | columns | {"ts": _ago(d)}
                for d in days
            ],
        )

    def daily(self, key: str, *days: float) -> None:
        """The memory's own served count of each of `days`."""
        row = {"memory_id": self.ids[key], "agent": "bot", "served": 1}
        self._insert(
            "memory_served_daily",
            [row | {"day": _ago(d).date(), "last_at": _ago(d)} for d in days],
        )

    def served(self, key: str, *days: float, **columns: Any) -> None:
        """Both records of a recall that served the memory on each of `days`."""
        self.receipts(key, *days, **columns)
        self.daily(key, *days)

    def reads_kept_since(self, days: float) -> None:
        """The org's oldest read, made in another namespace."""
        read = {"org": self.org, "namespace": "elsewhere", "kind": "memory", "item_key": "k"}
        self._insert("read_receipts", [read | {"operation": "memory.search", "ts": _ago(days)}])

    async def clean_up(self, group: str | None = None, **fields: Any) -> dict[str, Any]:
        body = {"org": self.org, "namespace": self.ns, "group": group, **fields}
        async with httpx.AsyncClient(base_url=self.url, timeout=30) as http:
            r = await http.post("/v1/memory.clean_up", json=body)
        assert r.status_code == 200, r.text
        answer: dict[str, Any] = r.json()
        assert not answer.get("degraded"), answer
        return answer


@pytest.fixture
def space(control_plane_url: str, ch_client: Any) -> _Space:
    return _Space(control_plane_url, ch_client)


def _reasons(answer: dict[str, Any]) -> dict[str, str]:
    return {row["memory_key"]: row["reason"] for row in answer["rows"]}


def _day(days: float) -> str:
    day = _ago(days)
    return f"{day.day} {day:%B}"


# What keeps a memory out of every group, whatever its labels or its reads.
KEPT: dict[str, dict[str, Any]] = {
    "pinned": {"pinned": 1},
    "locked": {"lock_mode": "read_only"},
    "no_delete": {"lock_mode": "no_delete", "lock_until": _ago(-30)},
    "verified": {"verified_by": "ana", "verified_sha256": sha256_value("what verified says")},
    "episodic": {"memory_type": "episodic"},
    "profile": {"memory_type": "profile"},
    "sensitive": {"sensitivity": "high"},
    "rejected": {"status": "rejected"},
    "deleted": {"tombstoned_at": _ago(1)},
    "expired": {"expires_at": _ago(1)},
    "removed_reach": {"reach_removed": ["docs-readers"]},
    "namespace_definition": {"memory_type": "definition", "agent": "-"},
}
# What looks like one of those and protects nothing.
LISTED: dict[str, dict[str, Any]] = {
    "plain": {},
    "conflicted": {"status": "conflicted"},
    "lock_over": {"lock_mode": "read_only", "lock_until": _ago(1)},
    "verified_before": {"verified_by": "ana", "verified_sha256": sha256_value("an older text")},
    "expires_next_year": {"expires_at": _ago(-365)},
    "agent_definition": {"memory_type": "definition"},
}


@rows_are_clickhouse_s
@pytest.mark.asyncio
async def test_misleading_lists_what_misled_more_often_than_it_was_used(space: _Space) -> None:
    for key, columns in {**KEPT, **LISTED, "file_rule": {"files": ["src/*.py"]}}.items():
        space.memory(key, **columns)
        space.label(key, "misled", 3)
        space.label(key, "used", 1)
    space.memory("never_used", days=1)
    space.label("never_used", "misled", 2)
    space.memory("used_as_often")
    space.label("used_as_often", "misled", 2)
    space.label("used_as_often", "used", 1)
    space.label("used_as_often", "used_cited", 1)
    space.memory("once")
    space.label("once", "misled", 1)
    space.memory("taken_back")
    credited_at = space.label("taken_back", "misled", 3, days=2)
    space.label("taken_back", "misled", -2, credited_at=credited_at)
    # A label that left the ledger before what took it back counts nothing.
    space.label("used_as_often", "used", -1, credited_at=_ago(3))
    space.label("never_used", "misled", -1, credited_at=_ago(3))
    # A run that failed is no report on what it was served.
    space.memory("failed_runs")
    space.label("failed_runs", "harm", 5)
    space.memory("rewritten")
    space.label("rewritten", "misled", 4, days=20)
    space.memory("rewritten", text="the corrected text", days=10)
    space.memory("retagged")
    space.label("retagged", "misled", 4, days=20)
    moved = move_trace("notes.md", str(uuid.uuid4()), "old_key")
    space.memory("retagged", days=10, tags=["ops"], source_trace=moved)
    # Two retractions at once take one use back twice: it counts zero, not less.
    credited_at = space.label("retagged", "used", 1, days=2)
    space.label("retagged", "used", -2, credited_at=credited_at)

    answer = await space.clean_up("misleading")

    assert _reasons(answer) == {
        **dict.fromkeys([*LISTED, "file_rule"], "Misled 3 times, used once"),
        "never_used": "Misled twice, never used",
        "retagged": "Misled 4 times, never used",
    }
    # The most misled over used first.
    first = answer["rows"][0]
    assert (first["memory_key"], first["source_ref"]) == ("retagged", "notes.md")
    assert answer["groups"] == [{"group": "misleading", "total": len(LISTED) + 3}]
    assert (answer["may_expire"], answer["why_not"], answer["receipts_since"]) == (True, "", None)


@rows_are_clickhouse_s
@pytest.mark.asyncio
async def test_unused_lists_what_agents_that_report_use_were_served_and_did_not_use(
    space: _Space,
) -> None:
    space.reads_kept_since(120)
    space.run("r-tells", memories_used=["another"])
    space.run("r-misled", metadata=json.dumps({"memories_misled": ["another"]}))
    space.run("r-session", session="s-1", memories_used=["another"])
    space.run("r-silent", session="s-2")
    ten = range(1, 11)
    for key, columns in {**KEPT, **LISTED, "file_rule": {"files": ["src/*.py"]}}.items():
        space.memory(key, **columns)
        space.served(key, *ten)
    space.memory("by_misled_report")
    space.served("by_misled_report", *ten, 11, run_id="r-misled")
    space.memory("by_session")
    space.served("by_session", *ten, run_id="-", session_id="s-1")
    # Used by inference only, which is no report.
    space.memory("likely")
    space.served("likely", *ten)
    space.label("likely", "likely_used", 1)
    for event in ("used", "used_cited", "evidence"):
        space.memory(event)
        space.served(event, *ten)
        space.label(event, event, 1)
    # Its usage event has left the ledger; the totals keep the use.
    space.memory("used_long_ago")
    space.served("used_long_ago", *ten)
    space._insert(
        "memory_usage_totals", [{"memory_id": space.ids["used_long_ago"], "used_count": 1}]
    )
    space.memory("nine_days")
    space.served("nine_days", *range(1, 10), 1.01)
    space.memory("silent_agent")
    space.served("silent_agent", *ten, run_id="r-silent", session_id="s-2")
    space.memory("inspected")
    space.served("inspected", *ten, consumer=UI_CONSUMER)
    space.memory("fetched")
    space.served("fetched", *ten, operation="memory.get")
    space.memory("rewritten", text="the corrected text")
    space.served("rewritten", *ten)

    answer = await space.clean_up("unused")

    words = "Served on {} days to agents that report use; none used it"
    assert _reasons(answer) == {
        **dict.fromkeys([*LISTED, "by_session", "likely"], words.format(10)),
        "by_misled_report": words.format(11),
    }
    assert answer["rows"][0]["memory_key"] == "by_misled_report"
    assert answer["groups"] == [{"group": "unused", "total": len(LISTED) + 3}]


@rows_are_clickhouse_s
@pytest.mark.asyncio
async def test_unused_tells_the_copies_of_a_key_apart(space: _Space) -> None:
    """A run reports a key and its use is credited to one memory of it, so no copy of a used
    key is unused. A receipt names a key too: the days count for the copy that holds the
    daily counts."""
    space.reads_kept_since(120)
    space.run("r-tells", memories_used=["another"])
    ten = range(1, 11)
    space.memory("used_by_one")
    space.memory("used_by_one", copy="ci")
    space.receipts("used_by_one", *ten)
    space.daily("used_by_one", *ten)
    space.daily("ci", *ten)
    space.label("ci", "used", 1)
    space.memory("served_to_one", days=300)
    space.memory("served_to_one", copy="docs")
    space.served("served_to_one", *ten)
    space.daily("docs", *range(1, 5))

    answer = await space.clean_up("unused")

    assert [(r["memory_key"], r["agent"], r["served_days"]) for r in answer["rows"]] == [
        ("served_to_one", "bot", 10)
    ]
    assert answer["groups"] == [{"group": "unused", "total": 1}]


@rows_are_clickhouse_s
@pytest.mark.asyncio
async def test_not_served_lists_what_no_agent_was_served_for_90_days(space: _Space) -> None:
    space.reads_kept_since(120)
    for key, columns in {**KEPT, **LISTED, "file_rule": {"files": ["src/*.py"]}}.items():
        space.memory(key, **columns)
    space.memory("served_before", days=300)
    space.daily("served_before", 100)
    space.memory("inspected")
    space.receipts("inspected", 5, consumer=UI_CONSUMER)
    space.memory("written_lately", days=80)
    space.memory("served")
    space.receipts("served", 5, operation="memory.get")
    # An answer that held one private item is recorded whole in the private store.
    space.memory("served_privately")
    space.receipts("served_privately", 5, table="read_receipts_private")
    space.memory("counted")
    space.daily("counted", 5)

    answer = await space.clean_up("not_served")

    assert _reasons(answer) == {
        **dict.fromkeys([*LISTED, "inspected"], f"Not served since {_day(200)}"),
        "served_before": f"Not served since {_day(100)}",
    }
    first = answer["rows"][0]
    assert (first["memory_key"], first["last_served_on"]) == (
        "served_before",
        _ago(100).date().isoformat(),
    )


@rows_are_clickhouse_s
@pytest.mark.asyncio
async def test_no_group_answers_totals_alone_and_pages_follow_each_other(space: _Space) -> None:
    space.reads_kept_since(120)
    keys = [f"m-{n}" for n in range(5)]
    for key in keys:
        space.memory(key)
        space.label(key, "misled", 2)

    totals = await space.clean_up()
    assert totals["rows"] == []
    assert totals["groups"] == [
        {"group": "misleading", "total": 5},
        {"group": "unused", "total": 0},
        {"group": "not_served", "total": 5},
    ]

    listed, cursor = [], None
    for size in (2, 2, 1):
        page = await space.clean_up("misleading", limit=2, cursor=cursor)
        assert len(page["rows"]) == size
        listed += [row["memory_key"] for row in page["rows"]]
        cursor = page["next_cursor"]
    assert sorted(listed) == keys
    assert cursor is None


@rows_are_clickhouse_s
@pytest.mark.asyncio
async def test_reads_kept_for_less_than_90_days_judge_no_read(space: _Space) -> None:
    """A memory misled twice is listed; one nobody was served is not called so."""
    space.memory("old")
    space.label("old", "misled", 2)

    none = await space.clean_up("not_served")
    assert (none["rows"], none["receipts_since"]) == ([], "")

    young = _Space(space.url, space.ch)
    young.reads_kept_since(50)
    young.memory("old")
    young.label("old", "misled", 2)
    totals = await young.clean_up()
    assert [g["total"] for g in totals["groups"]] == [1, 0, 0]
    assert totals["receipts_since"] == _ago(50).date().isoformat()


@rows_are_clickhouse_s
@pytest.mark.asyncio
async def test_a_namespace_that_removes_memories_by_age_may_expire_none(space: _Space) -> None:
    space._insert("namespaces", [{"owner_email": "ops@example.invalid", "retention_days": 365}])
    space.memory("old")
    space.label("old", "misled", 2)
    answer = await space.clean_up("misleading")
    assert [row["memory_key"] for row in answer["rows"]] == ["old"]
    assert (answer["may_expire"], answer["why_not"]) == (False, WHY_NOT_EXPIRE)


@pytest.mark.asyncio
async def test_a_listed_memory_expires_at_the_version_listed(
    control_plane_url: str, ch_client: Any
) -> None:
    """The rows of the report, sent to memory.apply as listed: one written since is
    refused, the other expires and leaves the group while the report is still kept."""
    space = _Space(control_plane_url, ch_client)
    scope = {"org": space.org, "namespace": space.ns}

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as http:

        async def call(op: str, **body: Any) -> dict[str, Any]:
            r = await http.post(f"/v1/{op}", json={**scope, **body})
            assert r.status_code == 200, r.text
            answer: dict[str, Any] = r.json()
            return answer

        for key in ("deploy", "rollback"):
            wrote = await call(
                "memory.set", agent="bot", memory_key=key, value=f"the {key} window is Friday"
            )
            space.ids[key] = wrote["memory_id"]

        # Under the Postgres authority the rows reach ClickHouse after the write.
        async def mirrored() -> bool:
            found = ch_client.query(
                "SELECT uniqExact(memory_id) FROM loom.memory WHERE org = {org:String}",
                parameters={"org": space.org},
            )
            return bool(found.result_rows[0][0] == 2)

        await eventually(mirrored, description="both memories are in loom.memory")
        for key in space.ids:
            space.label(key, "misled", 2, days=-0.001)

        listed = (await call("memory.clean_up", group="misleading"))["rows"]
        assert sorted(row["memory_key"] for row in listed) == ["deploy", "rollback"]
        await call("memory.set", agent="bot", memory_key="rollback", value="rewritten since")

        done = await call(
            "memory.apply",
            agent="bot",
            action="expire",
            expire={"ttl_seconds": 1, "on_expire": "tombstone"},
            reason="Misleading",
            dry_run=False,
            target={
                "rows": [
                    {"memory_key": row["memory_key"], "version": row["version_text"]}
                    for row in listed
                ]
            },
        )
        assert {row["memory_key"]: row["status"] for row in done["rows"]} == {
            "deploy": "applied",
            "rollback": "refused",
        }

        async def left() -> bool:
            after = await call("memory.clean_up", group="misleading")
            return (after["rows"], after["groups"][0]["total"]) == ([], 0)

        await eventually(left, description="neither memory is in the group")
