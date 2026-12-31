"""An open publication request admits its holder only while the holder still passes the
test that named it, and only to the version it was opened on, in this process over HTTP
(`publication_world`): l reads x's requested row until l loses writer on the target or the
declassify role of its item's collection, or the row's item leaves its list, while the
request stays open; a new version withdraws the request, one drawing on another item too,
and l then reads no version of the row, by id, in the Requests view or in its history; a
pin of the same value leaves it open. A search serves no requested row at all
(`test_publication_requests.py`). Under the Postgres authority the store of
the requests and the version a read renders run against a database of the test's own.
"""

from __future__ import annotations

import contextlib
import dataclasses
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.datetimes import naive_utc_now
from server.core.label_scope import LabelScope, RequestedRow
from server.core.set_ids import pg_int64
from server.memory.store import publication_requests as store
from server.memory.store.publication_requests import Request
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration.publication_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    TEXT,
    Requesting,
    detail,
    per_item,
    requesting,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

# The content hash of the requested version.
SHA = "c" * 64
NEXT = "The list price rises six percent next quarter."
# The history of the requested row's key under the identity its versions are kept under.
HISTORY = {"namespace": ENG, "agent": AGENT, "user_id": "x", "memory_key": "kept-plan"}


async def test_a_holder_who_loses_a_place_stops_reading_while_the_request_stays_open(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    request = await d.opened(memory_id)
    assert (await d.read("ld", memory_id))["found"]

    await d.grant("l", ENG, "viewer", version=3)
    assert not (await d.read("ld", memory_id))["found"]
    assert await d.requests_view() == []
    assert (await d.state(memory_id, None))["state"] == "open"
    preview = await d.request(memory_id, dry_run=True)
    assert preview.status_code == 200, preview.text
    assert preview.json()["request"]["request_id"] == request["request_id"]
    assert preview.json()["request"]["state"] == "open"
    assert preview.json()["holders"] == []
    assert not preview.json()["requested"]
    again = await d.request(memory_id)
    assert again.status_code == 409, again.text
    assert detail(again)["reason"] == "no_publisher"
    assert (await d.state(memory_id))["state"] == "open"

    await d.grant("l", ENG, "admin", version=4)
    assert (await d.read("ld", memory_id))["found"]
    await w.supersede_p()
    assert not (await d.read("ld", memory_id))["found"]
    # With `P` gone the row reads for nobody, x included, so x's dry run answers as for a
    # missing row: the store still holds the request as it was opened.
    held = await d.request(memory_id, None, dry_run=True)
    missing = await d.request(str(uuid.uuid4()), None, dry_run=True)
    assert held.status_code == missing.status_code == 200, held.text
    # The op's own fields: `mirrored` is the transport's flag, not one of them.
    answered = {k: v for k, v in held.json().items() if k != "mirrored"}
    assert answered == missing.json() and answered["found"] is False, held.text
    stored = {(r["request_id"], r["state"]) for r in await d.stored()}
    assert stored == {(request["request_id"], "open")}


async def test_a_new_version_withdraws_the_request_and_a_pin_of_the_same_value_does_not(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    await d.opened(memory_id)
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "kept-plan", "value": TEXT}
    pinned = await d.call("xw", "memory.pin", body)
    assert pinned.status_code == 200, pinned.text
    assert (await d.state(memory_id))["state"] == "open"
    assert (await d.read("ld", memory_id))["found"]

    # x's pin guards the key from a write that does not pin: the new value is pinned.
    revised = await d.writes.ok(
        "kept-plan", "The list price rises five percent next quarter.", pinned=True
    )
    assert revised["memory_id"] == memory_id, revised
    assert (await d.state(memory_id))["state"] == "withdrawn"
    assert not (await d.read("ld", memory_id))["found"]
    assert await d.requests_view() == []
    history = await d.call("ld", "memory.history", HISTORY)
    assert history.status_code == 200, history.text
    assert TEXT not in history.text


async def test_a_holder_who_loses_the_declassify_role_stops_reading_the_requested_row(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    await d.opened(memory_id)
    assert (await d.read("ld", memory_id))["found"]

    # Writer on `eng` still, without its declassify role (admin), which the item's
    # collection asks of whoever publishes it.
    await d.grant("l", ENG, "writer", version=3)
    assert not (await d.read("ld", memory_id))["found"]
    assert await d.requests_view() == []
    assert (await d.state(memory_id, None))["state"] == "open"


async def test_a_revision_drawing_on_another_item_withdraws_the_request(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    await d.opened(memory_id)
    assert (await d.read("ld", memory_id))["found"]

    # `Q`'s list names x alone: the revision is kept for x under a new label set.
    await d.writes.read(w.item_q)
    revised = await d.writes.ok("kept-plan", NEXT)
    assert revised["memory_id"] == memory_id, revised
    assert revised["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, revised
    assert (await d.state(memory_id, None))["state"] == "withdrawn"
    assert not (await d.read("ld", memory_id))["found"]
    assert await d.requests_view() == []
    history = await d.call("ld", "memory.history", HISTORY)
    assert history.status_code == 200, history.text
    assert TEXT not in history.text and NEXT not in history.text


@contextlib.asynccontextmanager
async def _own_postgres(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The Postgres authority on a database of the test's own, and a connection to it."""
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        conn = await asyncpg.connect(dsn)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()


async def test_postgres_keeps_the_requests_and_reads_the_requested_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not settings.pg_dsn:
        pytest.skip("needs LOOM_PG_DSN")
    async with _own_postgres(monkeypatch) as conn:
        org = unique_org("pub-pg")
        memory_id = str(uuid.uuid4())
        opened = Request(
            request_id=uuid.uuid4().hex,
            namespace="t~derived",
            memory_id=memory_id,
            label_set_id=2**63 + 5,
            content_sha256=SHA,
            target="t",
            requester="x",
            holders=("l",),
            state=store.OPEN,
            opened_at=naive_utc_now() - timedelta(minutes=1),
        )
        await store.insert(org, opened)
        await store.insert(org, opened)  # a retried open stores it once
        (row,) = await store.of_row(org, memory_id)
        assert dataclasses.asdict(row) == dataclasses.asdict(opened)
        await store.close(org, {row.request_id: store.DECLINED}, naive_utc_now())
        # A second call that read the same last request stores the same open request after
        # the decline: the decline stands.
        await store.insert(org, opened)
        closed = await store.by_id(org, opened.request_id)
        assert closed is not None and closed.state == store.DECLINED and closed.closed_at
        (declined,) = await store.declined_for(org, ["x"], 10)
        assert declined.request_id == opened.request_id

        # The version a holder's read renders binds its id as `uuid`, its content hash as
        # text and its set as the column holds it: signed in a `bigint` column, unsigned in a
        # head's `jsonb`.
        requested = RequestedRow(memory_id, opened.label_set_id, SHA, "t")
        scope = LabelScope(targets=("t",), org=org, requested={"t~derived": (requested,)})
        heads = {
            "": "$2::bigint AS label_set_id, ARRAY[]::text[] AS reach_removed",
            "row": "jsonb_build_object('label_set_id', $2::text::numeric,"
            " 'reach_removed', '[]'::jsonb) AS row",
        }
        versions = (
            (opened.label_set_id, SHA, 1),
            (opened.label_set_id + 1, SHA, 0),
            (opened.label_set_id, "d" * 64, 0),
        )
        for row_column, columns in heads.items():
            for label_set_id, content, served in versions:
                stored = pg_int64(label_set_id) if not row_column else str(label_set_id)
                args: list[Any] = [uuid.UUID(memory_id), stored, content]
                term = label_scope.pg_namespaces(
                    scope, label_scope.binder(args), row=row_column, table="loom.memory"
                )
                count = await conn.fetchval(
                    "SELECT count(*) FROM (SELECT 't~derived'::text AS namespace,"
                    f" $1::uuid AS memory_id, $3::text AS content_sha256, {columns}) AS m"
                    f" WHERE {term}",
                    *args,
                )
                assert count == served, (row_column, label_set_id, content)
