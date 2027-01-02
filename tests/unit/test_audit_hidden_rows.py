"""An audit read's rows, cursor and counted work tell its caller nothing of the rows it is
not served.

`audit.list` needs only the viewer role and filters by event type and actor in the
statement, then leaves out the rows the caller's label scope does not admit
(`audit_label.served`). A page cut at the rows read, with a cursor naming the last of them,
would tell a viewer who pages one row at a time each hidden row's time and request id, and
how many there are: one empty page each. These tests fail when a page is short or empty
while served rows remain, when rows left out at the end answer a page of their own, when a
cursor holds a hidden row's time or request id, when a cursor of another listing or caller,
an edited one or one of the previous build is read, when a page reads past its bound, when
slow reads cut a page short before it has read its row floor, when `Server-Timing` counts a
page's reads or an answer shaped once per read, or when a snapshot's audit tail, an
export's audit section, a lineage's audit chain or the retirements list counts or lists a
row the caller is not served.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Awaitable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import sharing
from server.auth.jwt import AuthInfo
from server.core import label_scope, request_work
from server.core.cursors import decode_bound_key, decode_cursor, encode_cursor
from server.core.errors import ValidationError
from server.core.label_scope import LabelScope
from server.insights.api.models_audit import AuditListInput, AuditListOutput
from server.insights.app import audit as handler
from server.insights.store.audit import AuditRow
from server.operations.base import Role
from tests.unit.clock_fake import ManualClock

ORG, NS, SHADOW = "acme", "team", "team~derived"
READER = "sa:reader"
EVENT = "memory.sensitive_read"
T0 = datetime(2030, 1, 1, tzinfo=UTC)
# The label of a row stored in the namespace's shadow, which the viewer's scope does not
# admit (it reads no shadow set).
LABEL = {"namespace": SHADOW, "input_namespaces": ["r1#0"], "label_set_id": 7, "reach_removed": []}


def _row(n: int, *, hidden: bool, event: str = EVENT) -> AuditRow:
    """The `n`-th row of the log (a larger `n` is newer), a hidden one carrying a label the
    viewer's scope does not admit."""
    subject: dict[str, Any] = {"memory_key": f"k{n}"}
    if hidden:
        subject["row_labels"] = [LABEL]
    return AuditRow(
        ts=T0 + timedelta(seconds=n),
        event_type=event,
        org=ORG,
        namespace=NS,
        actor=READER,
        subject=json.dumps(subject, sort_keys=True),
        request_id=f"{'hidden' if hidden else 'shown'}-read-{n:04d}",
    )


def _log(*rows: AuditRow) -> list[AuditRow]:
    """The rows newest first, the store's order."""
    return sorted(rows, key=lambda r: (r.ts, r.request_id), reverse=True)


class _Store:
    """`audit_repo.list_page` over `rows`: the filters, the keyset and the limit; each read's
    limit kept in `reads`, the request id of every row a read answered in `seen`, and each
    read noted as one statement of 100 bytes a row (`request_work.note_ch_summary`)."""

    def __init__(self, rows: Sequence[AuditRow]) -> None:
        self.rows = _log(*rows)
        self.reads: list[int] = []
        self.seen: set[str] = set()

    async def list_page(
        self,
        org: str,
        *,
        limit: int,
        event_type: str | None = None,
        actors: list[str] | None = None,
        before: tuple[datetime, str] | None = None,
        write: tuple[datetime, str] | None = None,
        **_: Any,
    ) -> list[AuditRow]:
        self.reads.append(limit)
        found = [
            r
            for r in self.rows
            if (event_type is None or r.event_type == event_type)
            and (actors is None or r.actor in actors)
            and (before is None or (r.ts, r.request_id) < before)
            and (write is None or (r.ts, r.request_id) == write)
        ][:limit]
        self.seen.update(r.request_id for r in found)
        n = len(found)
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1})
        return found


def _viewer(subject: str = "ops") -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(NS,), roles=(Role.VIEWER,), is_service_account=False
    )


@pytest.fixture
def viewer(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A viewer of `NS` whose label scope reads no shadow set; `auth` swaps the caller. A
    load of the scope, which a listing of one namespace takes before it reads (whether its
    rows of one document are served) and a labelled row asks for again, is noted as one
    statement, so a label filter counted in `Server-Timing` shows there."""
    import server.auth.authz as authz
    import server.auth.context as ctx

    state: dict[str, Any] = {"auth": _viewer()}

    async def load(org: str, targets: Any) -> LabelScope:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        return LabelScope(targets=(NS,))

    monkeypatch.setattr(ctx, "current_auth", lambda: state["auth"])
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", AsyncMock(return_value=[]))
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    monkeypatch.setattr(authz, "row_in_scope", AsyncMock(return_value=True))
    monkeypatch.setattr(handler, "gate_row", AsyncMock())
    monkeypatch.setattr(label_scope, "_loader", load)
    return state


def _store(monkeypatch: pytest.MonkeyPatch, *rows: AuditRow) -> _Store:
    store = _Store(rows)
    monkeypatch.setattr(handler.audit_repo, "list_page", store.list_page)
    monkeypatch.setattr(handler, "get_client", lambda: None)
    return store


@pytest.fixture
def slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read of a page's clock finds `SCAN_S` more passed: each check of the time
    bound finds it past."""
    from server.insights.app import audit_pages

    clock = ManualClock()

    def elapsed() -> float:
        clock.advance(audit_pages.SCAN_S)
        return clock.t

    monkeypatch.setattr(audit_pages, "elapsed_s", elapsed)


async def _timed(answer: Awaitable[Any]) -> tuple[Any, str]:
    """`answer`'s result and the `Server-Timing` of a request that made only it."""
    from server.transport.http import server_timing_header

    request_work.begin()
    try:
        return await answer, server_timing_header(0, 0, narrowed=False)
    finally:
        request_work._current.set(None)


def _asked(**kw: Any) -> AuditListInput:
    return AuditListInput(org=ORG, namespace=NS, event_type=EVENT, actor=[READER], **kw)


async def _walk(asked: AuditListInput) -> list[AuditListOutput]:
    """Every page of the listing, following its cursors."""
    pages = [await handler.handle_audit_list(asked)]
    while pages[-1].next_cursor is not None and len(pages) < 50:
        sent = asked.model_copy(update={"cursor": pages[-1].next_cursor})
        pages.append(await handler.handle_audit_list(sent))
    return pages


def _readable(cursor: str) -> bytes:
    """What a client reads of a cursor: its text, and the bytes it holds as base64."""
    text = cursor.encode()
    try:
        return text + base64.urlsafe_b64decode(text + b"=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return text


def _tells_of(cursor: str, rows: Sequence[AuditRow]) -> list[str]:
    """The times and request ids of `rows` a client reads in `cursor`."""
    read = _readable(cursor)
    told = []
    for r in rows:
        for mark in (r.request_id, r.ts.isoformat(), r.ts.strftime("%Y-%m-%d %H:%M:%S")):
            if mark.encode() in read:
                told.append(mark)
    return told


async def test_a_viewer_paging_one_row_at_a_time_learns_nothing_of_the_hidden_reads(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing a viewer pages with `limit=1` over a reader's sensitive reads answers one
    page per read it is served and none for the reads its label scope leaves out, before,
    between or after them, and no cursor holds a hidden read's time or request id."""
    hidden = [_row(n, hidden=True) for n in (9, 7, 6, 4, 3, 2)]
    _store(monkeypatch, *hidden, _row(8, hidden=False), _row(5, hidden=False))
    pages = await _walk(_asked(limit=1))
    assert [[r.request_id for r in p.rows] for p in pages] == [
        ["shown-read-0008"],
        ["shown-read-0005"],
    ]
    assert pages[-1].next_cursor is None
    for page in pages:
        assert page.next_cursor is None or _tells_of(page.next_cursor, hidden) == []


async def test_a_page_fills_past_the_rows_the_caller_is_not_served(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(
        monkeypatch,
        _row(9, hidden=True),
        _row(8, hidden=True),
        _row(7, hidden=False),
        _row(6, hidden=True),
        _row(5, hidden=False),
        _row(4, hidden=False),
    )
    first = await handler.handle_audit_list(_asked(limit=2))
    assert [r.request_id for r in first.rows] == ["shown-read-0007", "shown-read-0005"]
    assert first.next_cursor is not None
    # The first read is of the page's size, one more and the row it looks ahead to; the
    # next of four times as many.
    assert store.reads[:2] == [4, 13]
    rest = await handler.handle_audit_list(_asked(limit=2, cursor=first.next_cursor))
    assert [r.request_id for r in rest.rows] == ["shown-read-0004"] and rest.next_cursor is None


async def test_a_page_that_leaves_no_row_out_takes_one_read(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first read holds the page and the served row after it, so a page with a next
    one and nothing left out reads once. A first read of the page's size alone fails
    here: it reads again to learn that a served row follows."""
    store = _store(monkeypatch, *(_row(n, hidden=False) for n in range(1, 6)))
    page = await handler.handle_audit_list(_asked(limit=2))
    assert [r.request_id for r in page.rows] == ["shown-read-0005", "shown-read-0004"]
    assert page.next_cursor is not None and store.reads == [4]


async def test_server_timing_is_the_same_with_or_without_rows_left_out(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Server-Timing` shows the statements, rows and bytes the request's work bag counts.
    Every read of a page, its first included, runs as private work, so its counted parts
    are the same whether the page read past rows left out or not: here the hidden rows sit
    among the page's first rows, which a counted first read would show in its rows and
    bytes. The one load counted is the caller's label scope of the namespace, taken before
    any read to decide whether the page reads its rows of one document, which the fixture
    notes as one statement of one row. A page that counted its first read fails here."""
    from server.transport.http import server_timing_header

    shown = [_row(n, hidden=False) for n in (7, 4)]
    headers = []
    for hidden in ([], [_row(6, hidden=True), _row(5, hidden=True)]):
        store = _store(monkeypatch, *shown, *hidden)
        bag = request_work.begin()
        try:
            page = await handler.handle_audit_list(_asked(limit=2))
            headers.append(server_timing_header(0, 0, narrowed=False))
        finally:
            request_work._current.set(None)
        assert [r.request_id for r in page.rows] == ["shown-read-0007", "shown-read-0004"]
        assert page.next_cursor is None and store.reads
        assert (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes) == (1, 1, 100)
    assert headers[0] == headers[1] == "app;dur=0, handler;dur=0"


async def test_an_unseen_step_that_raises_keeps_the_unverified_mark() -> None:
    """Fails when a check that could not verify, noted inside a step run unseen whose
    failure it swallowed, leaves the request unmarked once a later statement of the step
    raises: private work hides the request's bag from the note, and a caller that swallows
    the error answers with less."""
    from server.auth import fail_closed
    from server.insights.app import audit_pages

    async def step() -> None:
        fail_closed.note_answered_unverified()
        raise RuntimeError("a later read failed")

    bag = request_work.begin()
    try:
        with pytest.raises(RuntimeError, match="a later read failed"):
            await audit_pages.unseen(step())
    finally:
        request_work._current.set(None)
    assert bag.answered_unverified is True


async def test_a_pages_reads_carry_the_op_alone_in_their_log_comment(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page's reads run as private work, which sends an empty `log_comment`, but name
    their op there (`ch.op_named`), so an operator can trace a long scan to `audit.list`
    in `system.query_log`; the request id stays off, in `log_comment` and in `query_id`,
    so the compute meter, which joins `<op> <request id>` to the request's ledger row,
    counts none of it."""
    from server.core import ch

    comments: list[str] = []
    query_ids: list[str | None] = []
    store = _store(monkeypatch, _row(3, hidden=True), _row(2, hidden=False))
    read = store.list_page

    async def logged(*a: Any, **k: Any) -> list[AuditRow]:
        comments.append(ch.query_settings()["log_comment"])
        query_ids.append(ch.statement_settings("SELECT 1").get("query_id"))
        return await read(*a, **k)

    monkeypatch.setattr(handler.audit_repo, "list_page", logged)
    request_work.begin()
    try:
        with ch.query_tag("audit.list req-123"):
            page = await handler.handle_audit_list(_asked(limit=1))
            assert ch.query_settings()["log_comment"] == "audit.list req-123"
            assert ch.statement_settings("SELECT 1")["query_id"].startswith("req-123:")
    finally:
        request_work._current.set(None)
    assert [r.request_id for r in page.rows] == ["shown-read-0002"]
    assert comments and set(comments) == {"audit.list"}
    assert query_ids and not any(q and "req-123" in q for q in query_ids)


async def test_a_page_stops_at_its_scan_bound_with_a_cursor_that_tells_nothing(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that has read `SCAN_ROWS_MAX` rows past its own size answers the rows it
    serves, none here, with a cursor past the last row it read, which tells nothing of it;
    the walk then reaches the row past the hidden ones and ends with it."""
    from server.insights.app import audit_pages

    monkeypatch.setattr(audit_pages, "SCAN_ROWS_MAX", 6)
    monkeypatch.setattr(audit_pages, "READ_ROWS_MAX", 4)
    hidden = [_row(n, hidden=True) for n in range(11, 31)]
    store = _store(monkeypatch, *hidden, _row(10, hidden=False), _row(9, hidden=True))
    pages = await _walk(_asked(limit=1))
    assert [[r.request_id for r in p.rows] for p in pages] == [[], [], [], ["shown-read-0010"]]
    # Each bounded page reads 2 rows past its size, then the 4 left of its bound of 6, the
    # row each read looks ahead to included (each read asks one more).
    assert store.reads[:6] == [3, 5, 3, 5, 3, 5]
    for page in pages[:-1]:
        assert page.next_cursor is not None and _tells_of(page.next_cursor, hidden) == []
        assert audit_pages.opened(
            handler.list_scope(_asked(limit=1), "audit.list"), page.next_cursor
        )


async def test_a_page_reads_no_more_than_its_scan_bound(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each read past the first takes at most what is left of `SCAN_ROWS_MAX`, so a page
    reads its own size and that bound, the row its last read looks ahead to included, and
    no row more. A read of four times the last, or of `READ_ROWS_MAX`, past the bound
    fails here."""
    from server.insights.app import audit_pages

    monkeypatch.setattr(audit_pages, "SCAN_ROWS_MAX", 50)
    monkeypatch.setattr(audit_pages, "READ_ROWS_MAX", 30)
    store = _store(monkeypatch, *(_row(n, hidden=True) for n in range(1, 201)))
    page = await handler.handle_audit_list(_asked(limit=1))
    assert page.rows == [] and page.next_cursor is not None
    assert store.reads == [3, 9, 31, 11]
    assert len(store.seen) == 1 + 50


async def test_a_page_past_its_row_floor_starts_no_read_past_its_time_bound(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, slow: None
) -> None:
    """Once a page has read `SCAN_ROWS_MIN` rows past its size and `SCAN_S` has passed, it
    starts no further read and answers the rows it serves with a cursor that tells nothing
    of the rows it read, so an org-wide read, which sorts the window's rows again for each
    read, stops when its reads are slow. Below the floor it reads on whatever the time, so
    a page cut short by time tells only that at least that many rows were left out. A
    time bound honoured before the floor fails here: the first page stops after one read."""
    from server.insights.app import audit_pages

    monkeypatch.setattr(audit_pages, "SCAN_ROWS_MIN", 4)
    hidden = [_row(n, hidden=True) for n in range(2, 31)]
    store = _store(monkeypatch, *hidden, _row(1, hidden=False))
    first = await handler.handle_audit_list(_asked(limit=1))
    assert first.rows == [] and first.next_cursor is not None
    assert _tells_of(first.next_cursor, hidden) == []
    # Its size, one more and the row it looks ahead to, 2 rows past its size; then four
    # times that batch, 10 rows past it, which passes the floor.
    assert store.reads == [3, 9]
    pages = await _walk(_asked(limit=1, cursor=first.next_cursor))
    assert [[r.request_id for r in p.rows] for p in pages] == [[], ["shown-read-0001"]]
    assert store.reads == [3, 9] * 3


async def test_a_slow_walk_past_fewer_hidden_rows_than_the_floor_pages_as_with_none(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, slow: None
) -> None:
    """With every read slow, a `limit=1` walk over a reader's sensitive reads among fewer
    hidden ones than `SCAN_ROWS_MIN` answers the pages a walk with no hidden row answers:
    one per served read, none empty. A time bound honoured before the floor fails here,
    with an empty page for about every two hidden rows."""
    shown = [_row(n, hidden=False) for n in (8, 5)]
    walks = []
    for hidden in ([], [_row(n, hidden=True) for n in (9, 7, 6, 4, 3, 2)]):
        _store(monkeypatch, *shown, *hidden)
        pages = await _walk(_asked(limit=1))
        walks.append([[r.request_id for r in p.rows] for p in pages])
    assert walks[0] == walks[1] == [["shown-read-0008"], ["shown-read-0005"]]


async def test_a_cursor_of_another_listing_an_edited_one_or_the_previous_builds_is_refused(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(n, hidden=False) for n in (3, 2, 1)]
    _store(monkeypatch, *rows)
    first = await handler.handle_audit_list(_asked(limit=1))
    cursor = first.next_cursor
    assert cursor is not None
    middle = len(cursor) // 2
    edited = cursor[:middle] + ("A" if cursor[middle] != "A" else "B") + cursor[middle + 1 :]
    # What the previous build wrote: base64 of `<ts>|<request_id>`.
    previous = encode_cursor(rows[0].ts, rows[0].request_id)
    for sent in (
        _asked(limit=1, cursor=edited),
        _asked(limit=1, cursor=previous),
        _asked(limit=1, cursor=cursor).model_copy(update={"event_type": "memory.set"}),
        _asked(limit=1, cursor=cursor).model_copy(update={"actor": ["sa:other"]}),
    ):
        with pytest.raises(ValidationError) as refused:
            await handler.handle_audit_list(sent)
        assert refused.value.status_code == 422
    # The previous build reads a cursor as `decode_cursor` does, and refuses this one.
    with pytest.raises(ValidationError):
        decode_cursor(cursor)
    viewer["auth"] = _viewer("someone-else")
    with pytest.raises(ValidationError):
        await handler.handle_audit_list(_asked(limit=1, cursor=cursor))
    viewer["auth"] = _viewer()
    again = await handler.handle_audit_list(_asked(limit=1, cursor=cursor))
    assert [r.request_id for r in again.rows] == ["shown-read-0002"]


def _snapshot(monkeypatch: pytest.MonkeyPatch, n: int) -> Any:
    """`namespace.snapshot` of `NS` with an audit tail of `n` rows, over a namespace that
    holds nothing but the audit log `_store` installed; awaited by the caller."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return []

        async def query_one(self, sql: str, params: Any = None) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    return ns_handlers.handle_namespace_snapshot(
        NamespaceSnapshotInput(org=ORG, namespace=NS, include_audit_tail_n=n)
    )


# The tail rows a caller is served, newest first, and two newer rows it is not.
_TAIL = [_row(n, hidden=False, event="memory.set") for n in (3, 2, 1)]
_HIDDEN_TAIL = [_row(n, hidden=True, event="memory.set") for n in (5, 4)]


def _tail(out: Any) -> tuple[int, list[Any]]:
    return out.audit_tail_count, [json.loads(a.subject_json) for a in out.audit_tail]


async def test_the_snapshot_tail_counts_only_the_rows_it_serves(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tail holds the newest `include_audit_tail_n` rows the caller is served, read
    past the newer rows it is not, so `audit_tail_count` tells nothing of those."""
    _store(monkeypatch, *_HIDDEN_TAIL, *_TAIL)
    out = await _snapshot(monkeypatch, 2)
    assert _tail(out) == (2, [{"memory_key": "k3"}, {"memory_key": "k2"}])


async def test_a_slow_tail_past_fewer_hidden_rows_than_the_floor_counts_as_with_none(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch, slow: None
) -> None:
    """With every read slow, a tail read past fewer hidden rows than `SCAN_ROWS_MIN` holds
    and counts what it holds with no hidden row. A time bound honoured before the floor
    fails here: the tail stops after its first read, one row short for each hidden row
    that read held."""
    tails = []
    for hidden in ([], _HIDDEN_TAIL):
        _store(monkeypatch, *hidden, *_TAIL)
        tails.append(_tail(await _snapshot(monkeypatch, 2)))
    assert tails[0] == tails[1] == (2, [{"memory_key": "k3"}, {"memory_key": "k2"}])


async def test_the_snapshot_server_timing_is_the_same_with_or_without_tail_rows_left_out(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tail's reads and its label filter run as private work: a snapshot's
    `Server-Timing` is the same whether its tail read past rows it leaves out or not. A
    tail that counted a read, or the label scope a hidden row loads, fails here."""
    answers = []
    for hidden in ([], _HIDDEN_TAIL):
        store = _store(monkeypatch, *hidden, *_TAIL)
        out, header = await _timed(_snapshot(monkeypatch, 2))
        assert store.reads
        answers.append((_tail(out), header))
    assert answers[0] == answers[1]


async def test_a_tail_larger_than_the_scan_bound_reads_past_its_size(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tail whose own size passes `SCAN_ROWS_MAX` still reads past the rows it leaves out
    in its first read, so how many it answers tells nothing of them."""
    from server.insights.app import audit_pages

    monkeypatch.setattr(audit_pages, "SCAN_ROWS_MAX", 2)
    rows = [_row(n, hidden=n == 6, event="memory.set") for n in range(1, 8)]
    _store(monkeypatch, *rows)
    tail = await handler.namespace_tail(ORG, NS, 5, ch=None)
    assert [r.request_id for r in tail] == [f"shown-read-{n:04d}" for n in (7, 5, 4, 3, 2)]


async def test_a_lineage_audit_chain_counts_only_the_rows_it_serves(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(1, hidden=True), _row(2, hidden=False), _row(3, hidden=False)]

    async def by_request(org: str, namespace: str, request_id: str, *, limit: int) -> Any:
        return rows[:limit]

    monkeypatch.setattr(handler.audit_repo, "list_by_request_id", by_request)
    chain = await handler.audit_rows_for_request(ORG, NS, "promotion", limit=2)
    assert [r.request_id for r in chain] == ["shown-read-0002", "shown-read-0003"]


async def test_an_export_audit_section_reads_past_the_rows_it_leaves_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace export's audit section serves `section_limit` rows the caller is
    served, read past the ones it is not, and a run of those at the end gives no next
    page; the cursor that carries a position tells nothing of it."""
    from server.core.key_range import key_json
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h
    from server.erasure.domain import export_pages as ep
    from server.erasure.store import exports as store_exports
    from server.erasure.store.exports import AUDIT_KEY

    def stored(n: int, hidden: bool) -> dict[str, Any]:
        return {
            "namespace": NS,
            "event_type": EVENT,
            "ts": T0.replace(tzinfo=None),
            "request_id": f"{'hidden' if hidden else 'shown'}-read-{n:04d}",
            "subject": json.dumps({"labelled": hidden}),
        }

    rows = [stored(0, True), stored(1, False), stored(2, True), stored(3, False), stored(4, True)]

    async def by_namespace(org, namespaces, *, limit, shown, after, as_of):  # type: ignore[no-untyped-def]
        return [r for r in rows if after is None or AUDIT_KEY.of(r) > tuple(after)][:limit]

    async def label_served(org, audit_rows):  # type: ignore[no-untyped-def]
        return [r for r in audit_rows if not json.loads(r["subject"])["labelled"]]

    async def as_answered(org, events, audit_rows):  # type: ignore[no-untyped-def]
        return events, audit_rows

    monkeypatch.setattr(store_exports, "export_audit_namespaces", by_namespace)
    monkeypatch.setattr(h, "_label_served", label_served)
    monkeypatch.setattr(h, "_as_answered", as_answered)
    request = ErasureExportInput(
        org=ORG, scope_type="namespace", scope_value=NS, requester="ops", section_limit=1
    )
    export = h._Export(
        request, store_exports.Shown(), T0.replace(tzinfo=None), (("namespace", NS),)
    )
    page, after = await h._user_page(export, "audit_log", None)
    assert [r["request_id"] for r in page] == ["shown-read-0001"] and after is not None
    page, after = await h._user_page(export, "audit_log", after)
    assert [r["request_id"] for r in page] == ["shown-read-0003"] and after is None

    scope = ep.cursor_scope("ops", ORG, "namespace", NS, "ops", 1, False)
    at = ep.Cursor("audit_log", {"k": key_json(AUDIT_KEY.of(rows[2]))}, T0, 1000)
    cursor = ep.encode(scope, at)
    assert b"hidden-read-0002" not in _readable(cursor)
    assert ep.decode(cursor, scope, now=1000, ttl_s=60) == at
    # The previous build read its cursor as a bound key, and refuses this one.
    with pytest.raises(ValidationError):
        decode_bound_key(cursor, scope)


def _record(n: int, hidden: bool) -> AuditRow:
    """The `n`-th `memory.auto_supersede` record, of one retired memory `m<n>`; a hidden
    one carries a label the viewer's scope does not admit."""
    from server.memory.app import auto_resolution as ar

    entry = ar.retired_entry(
        {"memory_id": f"m{n}", "memory_key": f"k{n}", "agent": "a", "user_id": "u"},
        superseded_by="w",
    )
    subject: dict[str, Any] = {"reason": ar.CONFLICT_RESOLVER, "count": 1, "retired": [entry]}
    if hidden:
        subject["row_labels"] = [LABEL]
    return _row(n, hidden=hidden, event=ar.EVENT_TYPE).model_copy(
        update={"subject": json.dumps(subject)}
    )


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
async def test_an_export_audit_page_is_answered_once_whatever_it_reads_past(
    monkeypatch: pytest.MonkeyPatch, scope_type: str
) -> None:
    """An export's audit page decides which rows it serves as it reads, with no mark on
    the request, and answers its rows once it is filled. Each served row here names a
    restricted source the caller reads, whose check leaves a restricted-access row (noted
    as one statement), and the hidden rows between the served ones make the page read
    twice. A page that answered each read's rows as it went fails here: it leaves one
    access row, and counts one statement, for each read that served a row."""
    from server.auth import authz
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h
    from server.erasure.store import exports as store_exports
    from server.erasure.store.exports import AUDIT_KEY
    from server.identity.app import restricted_access

    noted: list[str] = []
    value = NS if scope_type == "namespace" else "ana"

    async def reaches(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        return True

    async def note(auth: Any, *, op: str, namespace: str, **_: Any) -> bool:
        noted.append(namespace)
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        return True

    async def label_served(org: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [r for r in rows if not json.loads(r["subject"])["labelled"]]

    def stored(n: int, hidden: bool) -> dict[str, Any]:
        subject = {"from_namespace": "legal", "user_id": "ana", "labelled": hidden}
        return {
            "namespace": NS,
            "event_type": "memory.copy_to",
            "ts": T0.replace(tzinfo=None),
            "request_id": f"r{n:02d}",
            "subject": json.dumps(subject, sort_keys=True),
        }

    monkeypatch.setattr(authz, "row_reach", reaches)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    monkeypatch.setattr(h, "_label_served", label_served)
    request = ErasureExportInput(
        org=ORG, scope_type=scope_type, scope_value=value, requester="ops", section_limit=1
    )
    export = h._Export(
        request, store_exports.Shown(), T0.replace(tzinfo=None), ((scope_type, value),)
    )
    log: list[dict[str, Any]] = []

    async def read(org: str, scoped: Any, *, limit: int, after: Any, **_: Any) -> Any:
        return [r for r in log if after is None or AUDIT_KEY.of(r) > tuple(after)][:limit]

    monkeypatch.setattr(store_exports, "export_audit_namespaces", read)
    monkeypatch.setattr(store_exports, "export_audit_by_subject_substring", read)
    answers = []
    for hidden in (0, 2):
        log[:] = [
            stored(0, False),
            *(stored(n, True) for n in range(1, 1 + hidden)),
            stored(9, False),
        ]
        noted.clear()
        (page, after), header = await _timed(h._user_page(export, "audit_log", None))
        answers.append(([r["request_id"] for r in page], after is not None, list(noted), header))
    assert answers[0] == answers[1]
    assert answers[0][:3] == (["r00"], True, ["legal"])


async def test_the_report_audit_section_notes_a_named_namespace_once_whatever_it_reads_past(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A compliance report's audit section reads `AUDIT_PAGE` rows a page and answers the
    served ones. Each served row here names a restricted source the caller reads, whose
    check leaves a restricted-access row (noted as one statement), and the hidden rows
    between them move the served rows across a page boundary. Fails when the section
    leaves the row, and counts the statement, once for each page that names the source:
    the count would tell how the hidden rows fell."""
    from server.identity.app import restricted_access
    from server.insights.app import compliance_sections as sections
    from server.insights.domain.compliance import Window

    noted: list[str] = []

    async def note(auth: Any, *, op: str, namespace: str, **_: Any) -> bool:
        noted.append(namespace)
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        return True

    async def org_scope(org: str) -> tuple[str, dict[str, Any]]:
        return " AND namespace = {ns:String}", {"ns": NS}

    def copied(n: int, hidden: bool) -> AuditRow:
        row = _row(n, hidden=hidden, event="memory.copy_to")
        subject = {**json.loads(row.subject), "from_namespace": "legal"}
        return row.model_copy(update={"subject": json.dumps(subject, sort_keys=True)})

    async def section() -> list[list[dict[str, Any]]]:
        window = Window(T0, T0 + timedelta(days=1))
        return [page async for page in sections._Audit().pages(ORG, window)]

    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    monkeypatch.setattr(sections, "AUDIT_PAGE", 2)
    monkeypatch.setattr(sections, "org_wide_scope", org_scope)
    answers = []
    for hidden in ([], [copied(4, True), copied(2, True)]):
        store = _store(monkeypatch, copied(5, False), copied(3, False), copied(1, False), *hidden)
        noted.clear()
        pages, header = await _timed(section())
        assert len(store.reads) == len(pages) > 1
        served = [r["request_id"] for page in pages for r in page]
        answers.append((served, list(noted), header))
    assert answers[0] == answers[1]
    assert answers[0][:2] == ([f"shown-read-{n:04d}" for n in (5, 3, 1)], ["legal"])


async def test_the_retirements_server_timing_is_the_same_with_or_without_records_left_out(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retirements page's reads and its label filter run as private work: its
    `Server-Timing` is the same whether it read past records it leaves out or not. A page
    that counted a read, or the label scope a hidden record loads, fails here."""
    from server.memory.api.models_crud import MemoryAutoRetirementsInput
    from server.memory.app import auto_resolution as ar

    asked = MemoryAutoRetirementsInput(org=ORG, namespace=NS, limit=2, since=T0)
    answers = []
    for hidden in ([], [_record(3, True), _record(2, True)]):
        store = _store(monkeypatch, _record(4, False), *hidden, _record(1, False))
        out, header = await _timed(ar.handle_memory_auto_retirements(asked))
        assert store.reads
        answers.append(([r.memory_id for r in out.rows], out.next_cursor, header))
    assert answers[0] == answers[1]
    assert answers[0][:2] == (["m4", "m1"], None)


async def test_the_retirements_list_no_record_the_label_scope_leaves_out(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.api.models_crud import MemoryAutoRetirementsInput
    from server.memory.app import auto_resolution as ar

    _store(monkeypatch, _record(4, True), _record(3, False), _record(2, True), _record(1, False))
    asked = MemoryAutoRetirementsInput(org=ORG, namespace=NS, limit=1, since=T0)
    first = await ar.handle_memory_auto_retirements(asked)
    assert [r.memory_id for r in first.rows] == ["m3"] and first.next_cursor is not None
    assert b"hidden-read-0002" not in _readable(first.next_cursor)
    rest = await ar.handle_memory_auto_retirements(
        asked.model_copy(update={"cursor": first.next_cursor})
    )
    assert [r.memory_id for r in rest.rows] == ["m1"] and rest.next_cursor is None


def _export_of(*users: str) -> Any:
    """A person's `erasure.export` over the user ids `users`, one audit row a page."""
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h
    from server.erasure.store import exports as store_exports

    request = ErasureExportInput(
        org=ORG, scope_type="user_id", scope_value=users[-1], requester="ops", section_limit=1
    )
    subjects = tuple(("user_id", u) for u in users)
    return h._Export(request, store_exports.Shown(), T0.replace(tzinfo=None), subjects)


def _export_log(monkeypatch: pytest.MonkeyPatch, *subjects: dict[str, Any]) -> None:
    """The audit log the export reads, one `memory.copy_to` row of `NS` for each of
    `subjects`, every row past the label filter."""
    from server.erasure.app import handlers as h
    from server.erasure.store import exports as store_exports
    from server.erasure.store.exports import AUDIT_KEY

    log = [
        {
            "namespace": NS,
            "event_type": "memory.copy_to",
            "ts": T0.replace(tzinfo=None),
            "request_id": f"r{n:02d}",
            "subject": json.dumps(subject, sort_keys=True),
        }
        for n, subject in enumerate(subjects)
    ]

    async def read(org: str, scoped: Any, *, limit: int, after: Any, **_: Any) -> Any:
        return [r for r in log if after is None or AUDIT_KEY.of(r) > tuple(after)][:limit]

    async def label_served(org: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(store_exports, "export_audit_by_subject_substring", read)
    monkeypatch.setattr(h, "_label_served", label_served)


@pytest.mark.parametrize("check", ["unverified", "fails"])
async def test_a_persons_export_page_that_withholds_a_name_it_could_not_check_marks_the_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, check: str
) -> None:
    """The only row holds the user id in the name of the source it was copied from, whose
    viewer check could not be verified or failed, so the page leaves the row out. Fails
    when the answer is not marked the server's, which the decision's private work hid, or
    when a failed check logs nothing, since private work drops the warning."""
    from server.auth import authz, fail_closed
    from server.core.errors import BackendUnavailableError
    from server.erasure.app import handlers as h

    async def reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        if check == "fails":
            raise BackendUnavailableError("grants unread")
        return None

    monkeypatch.setattr(authz, "row_reach", reach)
    _export_log(monkeypatch, {"from_namespace": "ana-notes"})
    request_work.begin()
    try:
        with caplog.at_level("WARNING"):
            page, after = await h._audit_page(_export_of("ana"), 0, None)
        assert (page, after) == ([], None)
        assert fail_closed.answered_unverified()
    finally:
        request_work._current.set(None)
    logged = [r.getMessage() for r in caplog.records]
    assert any("the name is withheld" in m for m in logged) == (check == "fails")


async def test_an_export_page_leaves_platform_access_only_for_the_rows_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform grant admits the caller on every namespace. The page for `ana` reads past
    a row that names `bo`, the export's earlier user id, which `bo`'s pages serve, and
    which names its own source. Fails when the checks that decide which rows the page
    serves keep the platform grant's admission: the hidden row's source would leave a
    `namespace.platform_access` row that the page with no such row does not."""
    from server.auth import authz
    from server.erasure.app import handlers as h
    from server.identity.app import restricted_access

    async def admits(*a: Any, **k: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "_check_authorized_claims", admits)
    monkeypatch.setattr(restricted_access, "note_restricted_access", AsyncMock())
    served = {"from_namespace": "legal", "user_id": "ana"}
    hidden = {"from_namespace": "finance", "user_ids": ["bo", "ana"]}
    answers = []
    for subjects in ([served], [hidden, served]):
        _export_log(monkeypatch, *subjects)
        request_work.begin()
        try:
            page, _ = await h._audit_page(_export_of("bo", "ana"), 1, None)
            answers.append(
                ([json.loads(str(r["subject"])) for r in page], request_work.take_platform_access())
            )
        finally:
            request_work._current.set(None)
    assert answers[0] == answers[1] == ([served], [(ORG, "legal")])


async def test_the_snapshot_per_item_entry_is_the_same_with_or_without_a_tail_row_left_out(
    viewer: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller's per-item scope counts and is clamped by the bulk limit, and the label
    scope of `legal` names that limit and leaves a document out. A tail row the caller is
    not served carries a label of `legal`'s shadow; the rows it is served carry none.
    Fails when the label scope the hidden row loads notes on the request: the reply's
    per-item entry would name the limit and count the document only when the tail read
    past that row."""
    from server.auth import namespace_labels
    from server.core import per_item_scope
    from server.core.per_item_scope import BULK_LIMIT, Items, PerItemScope, Rows

    async def load(org: str, targets: Any) -> LabelScope:
        if targets == ("legal",):
            scope = LabelScope(
                targets=targets,
                left_out=frozenset({per_item_scope.left_out_key("acl-legal", "doc")}),
                clamped=frozenset({BULK_LIMIT}),
            )
        else:
            scope = LabelScope(targets=targets)
        namespace_labels._note_taken(scope)
        return scope

    def legal_row(n: int) -> AuditRow:
        row = _row(n, hidden=False, event="memory.set")
        label = {**LABEL, "namespace": "legal~derived"}
        subject = {**json.loads(row.subject), "row_labels": [label]}
        return row.model_copy(update={"subject": json.dumps(subject, sort_keys=True)})

    monkeypatch.setattr(label_scope, "_loader", load)
    scope = PerItemScope(Items.ADMITTED, Rows.ADMITTED, clamp=frozenset({BULK_LIMIT}), counts=True)
    entries = []
    for hidden in ([], [legal_row(4)]):
        _store(monkeypatch, *hidden, *_TAIL)
        with per_item_scope.bound(scope):
            per_item_scope.note_left_out()
            out = await _snapshot(monkeypatch, 2)
            entry = per_item_scope.applied_entry()
        assert entry is not None
        entries.append((_tail(out), entry.setting, entry.left_out))
    assert entries[0] == entries[1]
    assert entries[0] == ((2, [{"memory_key": "k3"}, {"memory_key": "k2"}]), None, 0)
