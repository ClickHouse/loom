"""run.reliance with `include_content`: what a run was served, as it was then, beside
what each item says now.

A run that read a key still reads the text it was served after the key is edited or
deleted, with today's state beside it. The history names a revision by its hash, then
its version, then the nearest version of one writer's key, and otherwise returns no
text. A run with no receipt, and one that began before the namespace kept receipts, are
never complete. A redacted version is its marker, a high-sensitivity key and an
erased one return no text. A request id finds one request's items, `keys` reaches an item a cut
answer left out, a read about a past time marks its receipts with the record time it
answered for, `run.list` finds the runs an item was served to, and the read writes
nothing.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_past_time_get import (  # noqa: E402
    _now,
    _put,
    _stamp_head_deleted,
    client,  # noqa: F401 — the fixture, used by name
    me,  # noqa: F401 — the fixture, used by name
)
from tests.integration.test_read_receipts import _landed as _landed_in  # noqa: E402
from tests.integration.test_read_receipts import _read  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("run-as-served")
FIRST = "the orders cluster keeps seven daily snapshots"
SECOND = "the orders cluster keeps fourteen daily snapshots"

_COLUMNS = ["ts", "org", "namespace", "kind", "item_key", "version", "content_sha256", "run_id"]


def _ns(label: str) -> str:
    return f"ras-{label}-{uuid.uuid4().hex[:6]}"


def _agent(control_plane_url: str, ns: str, agent: str = "w") -> Any:
    from loom import Agent

    return Agent(org=ORG, namespace=ns, agent=agent, base_url=control_plane_url)


async def _landed(ch: Any, namespace: str, **equals: Any) -> list[dict[str, Any]]:
    return await _landed_in(ch, namespace, ORG, **equals)


async def _stored(ch: Any, namespace: str, key: str, agent: str = "w") -> tuple[int, str]:
    """The version and content hash of the live row `agent` holds under `key`, once
    ClickHouse holds it."""

    async def row() -> list[tuple[int, str]]:
        return list(
            ch.query(
                "SELECT version, toString(content_sha256) FROM loom.memory FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " AND memory_key = {key:String} AND agent = {agent:String}"
                " AND tombstoned_at IS NULL",
                parameters={"org": ORG, "ns": namespace, "key": key, "agent": agent},
            ).result_rows
        )

    [(version, sha256)] = await eventually(row, description=f"loom.memory holds {key}")
    return int(version), str(sha256)


async def _begin(agent: Any) -> str:
    return str((await agent.run.begin(goal="answer a retention question"))["run_id"])


def _store(ch: Any, ns: str, run: str, rows: list[tuple[str, int, str]], at: datetime) -> None:
    """Receipts of memory keys in `ns` under `run`: (key, version, hash) each."""
    ch.insert(
        "loom.read_receipts",
        [[at, ORG, ns, "memory", key, version, sha256, run] for key, version, sha256 in rows],
        column_names=_COLUMNS,
    )


async def _as_served(agent: Any, run: str, items: int, **more: Any) -> dict[str, Any]:
    """The run's answer with content once it lists `items` items: a receipt is written
    after its answer."""

    async def answer() -> dict[str, Any]:
        got: dict[str, Any] = await agent.run.reliance(run, include_content=True, **more)
        return got if len(got["items"]) >= items else {}

    return await eventually(answer, description=f"{items} items of {run} are listed")


def _by_key(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in answer["items"]}


def _gaps(answer: dict[str, Any]) -> set[tuple[str, str]]:
    return {(gap["kind"], gap["reason"]) for gap in answer["coverage"]["gaps"]}


async def test_served_text_by_hash(control_plane_url: str) -> None:
    ns = _ns("hash")
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        run = await _begin(a)
        got = await _read(a, "memory.get", run, memory_key="snapshots")
        await a.memory.set("snapshots", SECOND, memory_type="semantic")
        today = await a.memory.get("snapshots")
        answer = await _as_served(a, run, 1)

    [item] = answer["items"]
    [revision] = item["revisions"]
    assert (revision["match"], revision["past_time"]) == ("hash", False)
    served = revision["served"]
    assert (served["value"], served["version"]) == (FIRST, str(got["version"]))
    assert (served["since"], served["withheld"]) == ("changed", "")
    assert served["superseded_at"] is not None and served["recorded_at"] is not None
    # Today's state stands beside it: the value is given because it changed.
    assert item["now"]["found"] is True
    assert (item["now"]["value"], item["now"]["version"]) == (SECOND, str(today["version"]))
    kinds = {k["kind"]: k["level"] for k in answer["coverage"]["kinds"]}
    assert kinds["receipts"] == "identified" and kinds["memory"] == "exact"


async def test_now_stands_beside_served(control_plane_url: str) -> None:
    """An unchanged, an edited and a deleted key: the text the run read is returned for
    each, with what happened since."""
    ns = _ns("now")
    async with _agent(control_plane_url, ns) as a:
        for key in ("unchanged", "edited", "deleted"):
            await a.memory.set(key, f"{FIRST} ({key})", memory_type="semantic")
        run = await _begin(a)
        for key in ("unchanged", "edited", "deleted"):
            await _read(a, "memory.get", run, memory_key=key)
        await a.memory.set("edited", SECOND, memory_type="semantic")
        await a.memory.delete("deleted")
        answer = await _as_served(a, run, 3)

    items = _by_key(answer)
    served = {key: item["revisions"][0]["served"] for key, item in items.items()}
    assert {key: s["value"] for key, s in served.items()} == {
        key: f"{FIRST} ({key})" for key in ("unchanged", "edited", "deleted")
    }
    assert {key: s["since"] for key, s in served.items()} == {
        "unchanged": "current",
        "edited": "changed",
        "deleted": "deleted",
    }
    assert {key: item["now"]["found"] for key, item in items.items()} == {
        "unchanged": True,
        "edited": True,
        "deleted": False,
    }
    # Today's value is read only for an item that changed since.
    assert items["unchanged"]["now"]["value"] is None
    assert items["edited"]["now"]["value"] == SECOND
    assert items["deleted"]["now"]["value"] is None


async def test_ladder_version_then_nearest_then_none(
    control_plane_url: str, ch_client: Any
) -> None:
    """Receipts with no hash, with a version the history does not hold, and with
    neither; and a version between two writers' rows of one key."""
    ns = _ns("ladder")
    async with _agent(control_plane_url, ns) as a, _agent(control_plane_url, ns, "other") as b:
        for key in ("by_version", "by_nearest", "by_nothing"):
            await a.memory.set(key, f"{FIRST} ({key})", memory_type="semantic")
        await a.memory.set("two_writers", FIRST, memory_type="semantic")
        await b.memory.set("two_writers", SECOND, memory_type="semantic")
        version = {
            key: (await _stored(ch_client, ns, key))[0]
            for key in ("by_version", "by_nearest", "by_nothing")
        }
        theirs = (await _stored(ch_client, ns, "two_writers", agent="other"))[0]
        run = await _begin(a)
        _store(
            ch_client,
            ns,
            run,
            [
                ("by_version", version["by_version"], ""),
                ("by_nearest", version["by_nearest"] + 5, ""),
                ("by_nothing", 0, ""),
                ("never_held", 7, ""),
                ("two_writers", theirs + 5, ""),
            ],
            datetime.now(UTC).replace(microsecond=0),
        )
        answer = await _as_served(a, run, 5)

    items = _by_key(answer)
    # A receipt with neither a hash nor a version names no revision at all.
    assert items.pop("by_nothing")["revisions"] == []
    assert {key: item["revisions"][0]["match"] for key, item in items.items()} == {
        "by_version": "version",
        "by_nearest": "nearest_version",
        "never_held": "none",
        # Two writers hold the key below that version: a wrong text is worse than none.
        "two_writers": "none",
    }
    assert items["by_version"]["revisions"][0]["served"]["value"] == f"{FIRST} (by_version)"
    assert items["by_nearest"]["revisions"][0]["served"]["value"] == f"{FIRST} (by_nearest)"
    for key in ("never_held", "two_writers"):
        assert items[key]["revisions"][0]["served"] is None
    kinds = {k["kind"]: k["level"] for k in answer["coverage"]["kinds"]}
    assert kinds["memory"] == "identified"
    assert answer["coverage"]["complete"] is False
    [gap] = [g for g in answer["coverage"]["gaps"] if g["kind"] == "memory"]
    assert (gap["reason"], gap["count"]) == ("not_recorded", 2)


async def test_not_recorded_is_not_shown_as_not_served(control_plane_url: str) -> None:
    """A run with no receipt in a namespace that kept none before it began."""
    ns = _ns("none")
    async with _agent(control_plane_url, ns) as a:
        run = await _begin(a)
        plain = await a.run.reliance(run)
        with_content = await a.run.reliance(run, include_content=True)

    for answer in (plain, with_content):
        assert (answer["found"], answer["items"]) == (True, [])
        assert answer["coverage"]["complete"] is False
        assert _gaps(answer) >= {
            ("receipts", "not_recorded"),
            ("receipts", "before_retained_history"),
        }


async def test_lookup_by_request_id(control_plane_url: str, ch_client: Any) -> None:
    ns = _ns("request")
    request_id = f"ras-{uuid.uuid4().hex[:12]}"
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        await a.memory.set("other", SECOND, memory_type="semantic")
        await _read(a, "memory.get", request_id=request_id, memory_key="snapshots")
        await _read(a, "memory.get", memory_key="other")
        await _landed(ch_client, ns, request_id=request_id)
        answer = await a.run.reliance(request_id=request_id, include_content=True)
        unknown = await a.run.reliance(request_id=f"ras-{uuid.uuid4().hex[:12]}")

    assert answer["found"] is True
    [item] = answer["items"]
    assert (item["key"], item["state"]) == ("snapshots", "returned")
    assert item["revisions"][0]["served"]["value"] == FIRST
    # A request has no start: the receipts' own retention is not judged.
    assert ("receipts", "before_retained_history") not in _gaps(answer)
    assert (unknown["found"], unknown["items"]) == (False, [])
    assert unknown["coverage"]["complete"] is False


async def test_run_id_and_request_id_together_refused(control_plane_url: str) -> None:
    body = {"org": ORG, "namespace": _ns("both")}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        both = await c.post("/v1/run.reliance", json={**body, "run_id": "r", "request_id": "q"})
        neither = await c.post("/v1/run.reliance", json=body)
        widened = await c.post(
            "/v1/run.reliance", json={**body, "request_id": "q", "namespaces": ["other"]}
        )
    assert (both.status_code, neither.status_code, widened.status_code) == (422, 422, 422)


async def test_keys_filter_reaches_an_item_past_the_cap(
    control_plane_url: str, ch_client: Any
) -> None:
    ns = _ns("keys")
    async with _agent(control_plane_url, ns) as a:
        run = await _begin(a)
        now = datetime.now(UTC).replace(microsecond=0)
        _store(ch_client, ns, run, [("oldest", 3, "")], now - timedelta(seconds=30))
        _store(ch_client, ns, run, [(f"item-{n:03d}", 3, "") for n in range(210)], now)
        cut = await _as_served(a, run, 200)

        async def named() -> dict[str, Any]:
            got: dict[str, Any] = await a.run.reliance(run, include_content=True, keys=["oldest"])
            return got if got["items"] else {}

        reached = await eventually(named, description="the named item is listed")

    assert cut["truncated"] is True and len(cut["items"]) == 200
    assert "oldest" not in _by_key(cut)
    assert ("receipts", "cut") in _gaps(cut)
    assert [item["key"] for item in reached["items"]] == ["oldest"]
    assert reached["truncated"] is False


@pytest.mark.parametrize("op", ["memory.get", "memory.bulk_get"])
async def test_past_time_read_receipt_is_marked(
    control_plane_url: str, ch_client: Any, op: str
) -> None:
    """A read at a record time leaves a receipt of the revision held then, stamped with
    the record time the answer names; a read with no time field leaves a zero."""
    from server.core.past_time import record_bound_ns

    ns = _ns("mark")
    keys = {"memory_key": "snapshots"} if op == "memory.get" else {"memory_keys": ["snapshots"]}
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        version, sha256 = await _stored(ch_client, ns, "snapshots")
        then = datetime.now(UTC)
        await a.memory.set("snapshots", SECOND, memory_type="semantic")
        newest, newest_sha256 = await _stored(ch_client, ns, "snapshots")
        assert newest > version
        run = await _begin(a)
        past = await _read(a, op, run, request_id=f"ras-past-{uuid.uuid4().hex[:8]}", **keys)
        assert past  # the plain read answers
        marked_id, plain_id = (f"ras-{kind}-{uuid.uuid4().hex[:8]}" for kind in ("at", "now"))
        at = await _read(a, op, run, request_id=marked_id, known_as_of=then.isoformat(), **keys)
        await _read(a, op, run, request_id=plain_id, **keys)
        [marked] = await _landed(ch_client, ns, request_id=marked_id)
        [plain] = await _landed(ch_client, ns, request_id=plain_id)
        answer = await _as_served(a, run, 1)

    def stamp(request_id: str) -> int:
        [(as_of_ns,)] = ch_client.query(
            "SELECT as_of_ns FROM loom.read_receipts WHERE org = {org:String}"
            " AND namespace = {ns:String} AND request_id = {rid:String}",
            parameters={"org": ORG, "ns": ns, "rid": request_id},
        ).result_rows
        return int(as_of_ns)

    known_as_of = datetime.fromisoformat(at["coverage"]["known_as_of"])
    assert stamp(marked_id) == record_bound_ns(known_as_of) == record_bound_ns(then)
    assert stamp(plain_id) == 0
    assert (marked["version"], marked["content_sha256"]) == (version, sha256)
    assert (plain["version"], plain["content_sha256"]) == (newest, newest_sha256)
    for row, request_id in ((marked, marked_id), (plain, plain_id)):
        assert (row["kind"], row["namespace"], row["item_key"]) == ("memory", ns, "snapshots")
        assert (row["operation"], row["request_id"], row["run_id"]) == (op, request_id, run)
        assert (row["doc_version"], row["chunk_idx"]) == (0, -1)
        assert (row["agent"], row["user_id"], row["session_id"]) == ("w", "-", "-")
    # The revision read as recorded then is marked; the one read as current is not.
    [item] = answer["items"]
    assert [(r["versions"], r["past_time"]) for r in item["revisions"]] == [
        ([str(newest)], False),
        ([str(version)], True),
    ]
    assert [r["served"]["value"] for r in item["revisions"]] == [SECOND, FIRST]


async def test_run_list_by_served_key(control_plane_url: str, ch_client: Any) -> None:
    ns = _ns("list")
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        await a.memory.set("other", SECOND, memory_type="semantic")
        served, unserved = await _begin(a), await _begin(a)
        await _read(a, "memory.get", served, memory_key="snapshots")
        await _read(a, "memory.get", unserved, memory_key="other")
        await _landed(ch_client, ns, run_id=served)
        await _landed(ch_client, ns, run_id=unserved)
        listed = await a.run.list(served_key="snapshots")
        unknown = await a.run.list(served_key="never_written")
        as_document = await a.run.list(served_key="snapshots", served_kind="document")

    assert [run["run_id"] for run in listed["runs"]] == [served]
    assert listed["coverage"]["complete"] is True
    assert {k["kind"] for k in listed["coverage"]["kinds"]} == {"receipts"}
    for answer in (unknown, as_document):
        assert (answer["runs"], answer["total"]) == ([], 0)
        assert answer["coverage"] is not None


async def test_reliance_writes_nothing(control_plane_url: str, ch_client: Any) -> None:
    ns = _ns("reads")
    request_id = f"ras-{uuid.uuid4().hex[:12]}"
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        run = await _begin(a)
        await _read(a, "memory.get", run, memory_key="snapshots")
        await _as_served(a, run, 1)
        before = len(await _landed(ch_client, ns, run_id=run))
        answer = await _read(
            a, "run.reliance", request_id=request_id, run_id=run, include_content=True
        )
    assert answer["items"][0]["revisions"][0]["served"]["value"] == FIRST

    ch_client.command("SYSTEM FLUSH LOGS query_log")
    kinds = [
        str(kind)
        for (kind,) in ch_client.query(
            "SELECT query_kind FROM system.query_log WHERE type = 'QueryFinish'"
            " AND event_date >= yesterday() AND position(log_comment, {rid:String}) > 0",
            parameters={"rid": request_id},
        ).result_rows
    ]
    # The request's statements are found by its id, and none of them writes.
    assert kinds and set(kinds) == {"Select"}
    # The read of a run's receipts leaves no receipt of its own.
    assert len(await _landed(ch_client, ns, run_id=run)) == before


async def test_older_build_writes_zero(control_plane_url: str, ch_client: Any) -> None:
    """A build one release behind inserts a receipt without `as_of_ns`: the row reads as
    a current read."""
    from server.memory.domain.read_receipts import MEMORY, Item, Noted
    from server.memory.store import read_receipts as store

    ns = _ns("older")
    async with _agent(control_plane_url, ns) as a:
        run = await _begin(a)
        reader = store.Reader(org=ORG, operation="memory.get", request_id="older", run_id=run)
        [row] = store.build_rows(reader, [(Item(MEMORY, ns, "k", 3), Noted(3))])
        older = {column: value for column, value in row.items() if column != "as_of_ns"}
        ch_client.insert(store.TABLE, [list(older.values())], column_names=list(older))
        answer = await _as_served(a, run, 1)

    [(as_of_ns,)] = ch_client.query(
        f"SELECT as_of_ns FROM {store.TABLE} WHERE org = {{org:String}}"
        " AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    assert as_of_ns == 0
    [item] = answer["items"]
    assert [(r["versions"], r["past_time"]) for r in item["revisions"]] == [(["3"], False)]


async def _served_of(
    client: httpx.AsyncClient,  # noqa: F811 — the fixture's value
    me: dict[str, str],  # noqa: F811
    ch: Any,
    receipts: list[tuple[str, int, str]],
) -> dict[str, Any]:
    """The answer with content for a run opened in the caller's namespace with
    `receipts` (key, version, hash) under it."""
    scope = {"org": me["org"], "namespace": me["namespace"]}
    begun = await client.post("/v1/run.begin", json={**scope, "agent": "writer", "goal": "read"})
    assert begun.status_code == 200, begun.text
    run = begun.json()["run_id"]
    ch.insert(
        "loom.read_receipts",
        [
            [_now(), me["org"], me["namespace"], "memory", key, version, sha256, run]
            for key, version, sha256 in receipts
        ],
        column_names=_COLUMNS,
    )

    async def answer() -> dict[str, Any]:
        r = await client.post(
            "/v1/run.reliance", json={**scope, "run_id": run, "include_content": True}
        )
        assert r.status_code == 200, r.text
        got: dict[str, Any] = r.json()
        return got if len(got["items"]) >= len(receipts) else {}

    return await eventually(answer, description=f"the receipts of {run} are listed")


async def test_redacted_since_is_a_marker(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """The version a run read was redacted: the marker stands for the text, and the
    text of the version before it is not returned in its place."""
    t1, t2 = _now() - timedelta(hours=3), _now() - timedelta(hours=2)
    _put(ch_client, me, "scrubbed", FIRST, t1)
    version = _put(
        ch_client, me, "scrubbed", "", t2, created_at=t1, redacted_at=t2, redaction_reason="pii"
    )
    answer = await _served_of(client, me, ch_client, [("scrubbed", version, "")])

    [revision] = answer["items"][0]["revisions"]
    served = revision["served"]
    assert revision["match"] == "version" and served["value"] is None
    assert served["redaction_reason"] == "pii" and served["redacted_at"] is not None
    assert FIRST not in json.dumps(answer)


async def test_high_key_is_withheld(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A key that holds a high-sensitivity version returns no text here, then or now."""
    secret = "4111 1111 1111 1111"
    version = _put(ch_client, me, "card", secret, _now() - timedelta(hours=3), sensitivity="high")
    answer = await _served_of(client, me, ch_client, [("card", version, "")])

    [item] = answer["items"]
    served = item["revisions"][0]["served"]
    assert (served["withheld"], served["value"]) == ("high", None)
    assert (item["now"]["withheld"], item["now"]["value"]) == ("high", None)
    assert secret not in json.dumps(answer)


async def test_served_text_erased_since_is_unavailable(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A key erased in place after the run read it answers as a key the history never
    held: no text, and no field or count that tells the two apart."""
    version = _put(ch_client, me, "erased", "must not return", _now() - timedelta(hours=3))
    _stamp_head_deleted(ch_client, me, "erased")
    answer = await _served_of(
        client, me, ch_client, [("erased", version, ""), ("never_held", version, "")]
    )

    items = _by_key(answer)
    assert items["erased"]["revisions"] == items["never_held"]["revisions"]
    assert items["erased"]["revisions"][0]["match"] == "none"
    assert items["erased"]["revisions"][0]["served"] is None
    assert items["erased"]["now"] == items["never_held"]["now"]
    assert "must not return" not in json.dumps(answer)
    [gap] = [g for g in answer["coverage"]["gaps"] if g["kind"] == "memory"]
    assert (gap["reason"], gap["count"]) == ("not_recorded", 2)
