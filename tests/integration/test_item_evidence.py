"""The per-item reads that attribute a write, against a real ClickHouse.

In this process: a person's read of a mirrored document recorded by `record_reply` under
the run and the person's writer identity key; `run_reads.reads_of` with the writer
identity key beside a write's run and `labels.item_evidence` over it. A write in the run
that read holds the item at any age; a write in another run of the same writer identity
holds it within `labels_token_run_window_s` and not after; another sign-in of the same
person holds nothing; a bot's read under one audience holds for a write under another,
unless the bot keeps contexts apart; a child run holds what its parent read; an old
identity marker refuses nothing while a run's does; and old identity rows past the level
limit neither truncate the read nor fill it. The cases read ClickHouse, so they skip under
the Postgres authority, whose statements `test_run_read_items_pg.py` runs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core import ch, pg
from server.core.datetimes import naive_utc_now_ms
from server.core.label_scope import ItemRef
from server.core.request_work import Served
from server.memory.app import labels, run_reads
from server.memory.domain.labels import ItemEvidence, Principal
from server.memory.domain.run_reads import READS_MAX
from server.observability import run_context
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

MIRROR = "acl-" + "ef" * 12
P = ItemRef(MIRROR, "https://docs.example.com/plan")
NOTHING = ItemRef("", "")
WINDOW = timedelta(seconds=settings.labels_token_run_window_s)


def _person(session: str, token: str) -> AuthInfo:
    return AuthInfo(
        subject="x@example.com",
        org="",
        namespaces=("eng",),
        roles=(),
        is_service_account=False,
        token_id=token,
        session_id=session,
    )


def _bot(*, isolates: bool = False) -> AuthInfo:
    return AuthInfo(
        subject="sa:b",
        org="",
        namespaces=("eng",),
        roles=(),
        is_service_account=True,
        token_id="jti-b",
        bot_flags=BotFlags(isolates_contexts=isolates),
    )


async def _open() -> str:
    """The run record's gate, open as for a current fleet, without the deployment-wide key
    the real gate stores: this process sends no heartbeat."""
    return "open"


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    if pg.enabled():
        pytest.skip("the cases read the run records from ClickHouse")
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(run_reads, "get_client", lambda: connected)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_reads, "gate", _open)
    monkeypatch.setattr(run_reads.instances, "every_live_replica_at", lambda m: True)
    monkeypatch.setattr(run_reads, "returns_content", lambda op: True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    run_reads._families.clear()
    run_reads._seen.clear()
    run_reads._items_seen.clear()
    yield connected
    run_reads._families.clear()
    run_reads._seen.clear()
    run_reads._items_seen.clear()
    await connected.disconnect()


def _principal(auth: AuthInfo) -> Principal:
    p = run_reads.principal(auth)
    assert p is not None
    return p


async def _store(
    org: str,
    key: str,
    auth: AuthInfo,
    ref: ItemRef = P,
    *,
    kind: str = "item",
    audience: str = "",
    ago: timedelta = timedelta(0),
    n: int = 1,
) -> None:
    """`n` rows of `ref` under `key`, as the recorder writes them, read `ago` before now."""
    p = _principal(auth)
    ident = run_reads.Ident(actor=p.subject)
    rows = []
    for i in range(n):
        row = run_reads._row(
            org,
            key,
            kind,
            ref.mirror,
            0,
            audience,
            p,
            ident,
            item=f"{ref.source_uri}{i or ''}" if ref.source_uri else "",
            delegator=p.delegator,
        )
        rows.append({**row, "first_read_at": naive_utc_now_ms() - ago})
    # A plain insert keeps that time: the store's waited insert stamps the time it sends.
    await ch.get_client().insert(run_reads.store.TABLE, rows)


async def _evidence(org: str, auth: AuthInfo, run: str, *, audience: str = "") -> ItemEvidence:
    """The item evidence of a write in `run` by `auth`, for `audience`."""
    p = _principal(auth)
    key = run_reads.writer_key(p, auth)
    reads = await run_reads.reads_of(org, f"run:{run}", extra_keys=(key,))
    ctx = labels.WriteContext(org, "eng", OPERATIONS_BY_NAME["memory.set"], auth, p, audience)
    return await labels.item_evidence(ctx, reads)


def _items(found: ItemEvidence) -> set[ItemRef]:
    return {e.item for e in found.entries}


async def test_a_read_recorded_in_a_run_holds_there_and_for_its_writer_within_the_window(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("item-evidence")
    x = _person("s-x1", "jti-x1")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    await run_reads.begin(org, "r1", _principal(x))
    op = OPERATIONS_BY_NAME["memory.get"]
    rec = await run_reads.recording(op, x, org, SimpleNamespace(org=org), MIRROR)
    assert rec is not None
    await run_reads.record_reply(rec, op, MIRROR, Served({MIRROR}, items={P}))
    assert _items(await _evidence(org, x, "r1")) == {P}
    assert _items(await _evidence(org, x, "r2")) == {P}
    # Another sign-in of the same person is another writer identity.
    assert _items(await _evidence(org, _person("s-x2", "jti-x2"), "r2")) == set()


async def test_a_read_older_than_the_window_holds_only_in_its_run(client: Any) -> None:
    org = unique_org("item-evidence")
    x = _person("s-x1", "jti-x1")
    for key in ("run:r1", run_reads.writer_key(run_reads.principal(x), x)):
        await _store(org, key, x, ago=WINDOW + timedelta(minutes=5))
    assert _items(await _evidence(org, x, "r1")) == {P}
    assert _items(await _evidence(org, x, "r2")) == set()


async def test_a_bot_that_keeps_contexts_apart_holds_only_its_own_audience(client: Any) -> None:
    org = unique_org("item-evidence")
    b = _bot()
    await _store(org, "wid:bot:sa:b", b, audience="group:g1")
    assert _items(await _evidence(org, b, "r2", audience="group:g2")) == {P}
    apart = _bot(isolates=True)
    assert _items(await _evidence(org, apart, "r2", audience="group:g2")) == set()
    assert _items(await _evidence(org, apart, "r3", audience="group:g1")) == {P}


async def test_a_child_run_holds_what_its_parent_read(client: Any) -> None:
    org = unique_org("item-evidence")
    x = _person("s-x1", "jti-x1")
    p = _principal(x)
    await run_reads.begin(org, "r1", p)
    await _store(org, "run:r1", x)
    await run_reads.begin(org, "r4", p, parent="r1")
    assert _items(await _evidence(org, _person("s-x9", "jti-x9"), "r4")) == {P}


async def test_an_old_identity_marker_refuses_nothing_and_a_runs_does(client: Any) -> None:
    org = unique_org("item-evidence")
    x = _person("s-x1", "jti-x1")
    old = WINDOW + timedelta(minutes=5)
    wid = run_reads.writer_key(run_reads.principal(x), x)
    await _store(org, wid, x, NOTHING, kind="item_incomplete", ago=old)
    found = await _evidence(org, x, "r2")
    assert not (found.incomplete or found.identity_incomplete)
    await _store(org, "run:r1", x, NOTHING, kind="item_incomplete", ago=old)
    assert (await _evidence(org, x, "r1")).incomplete


async def test_old_identity_rows_neither_truncate_nor_fill_the_read(client: Any) -> None:
    org = unique_org("item-evidence")
    x = _person("s-x1", "jti-x1")
    wid = run_reads.writer_key(run_reads.principal(x), x)
    await _store(org, wid, x, ago=WINDOW + timedelta(minutes=5), n=READS_MAX + 1)
    reads = await run_reads.reads_of(org, "run:r2", extra_keys=(wid,))
    assert not (reads.truncated or reads.items_truncated) and reads.items == ()
