"""The knowledge_pg_delivery worker: publishes the knowledge documents a request
committed to the Postgres authority and did not publish, parks one that keeps failing,
and parks unsent one of a document whose privacy removal record reads `purged`."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_errors, org_registry, pg
from server.core.ch import DEADLINE_MESSAGE, late_send
from server.core.errors import BackendUnavailableError
from server.core.naming import is_mirror_name
from server.knowledge.app import pg_delivery, restore_reconcile
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.removals import NIL_DOC_ID
from server.knowledge.domain.sealed_documents import seal_document
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import document_removals, pg_documents
from server.knowledge.store import documents as documents_repo
from server.settings import settings
from server.workers.registry import _WORKERS
from tests.unit.ch_fake import server_error

# The content key the deliveries below are sealed under, and the one a rotation made.
KEY, ROTATED = bytes(32), bytes([2]) * 32


# When the `purged` records of the cases below entered the state, a whole second, and
# that moment as a document version (nanoseconds since the epoch).
PURGED_AT = datetime(2026, 5, 1, 10, 0, 0, tzinfo=UTC)
PURGED_NS = int(PURGED_AT.timestamp()) * 1_000_000_000
ONE, TWO = "doc://made-up/one", "doc://made-up/two"
DOC_1 = "11111111-1111-4111-8111-111111111111"
DOC_2 = "22222222-2222-4222-8222-222222222222"


def _delivery(
    uri: str,
    *,
    targets: int = pg_documents.DOCUMENT_ROW,
    attempts: int = 0,
    org: str = "o",
    ns: str = "n",
    version: int = 7,
    doc_id: str = "",
    withheld: bool = False,
) -> pg_documents.Delivery:
    """A claimed delivery; `withheld`: its row carries the text a publication parks a
    withheld delivery with, as the claim answers it."""
    row = {"org": org, "namespace": ns, "source_uri": uri, "version": version}
    if doc_id:
        row["doc_id"] = doc_id
    return pg_documents.Delivery(
        org, ns, uri, version, seal_document(row, KEY), targets, 2, attempts, KEY, withheld
    )


def _record(
    doc_id: str, *, org: str = "org-a", ns: str = "a", uri: str = ONE, below: int = 0
) -> tuple[str, str, str, str, int, datetime]:
    """A `purged` record as `document_removals.purges` answers it; `below`: the version
    of the head its removal read, 0 for a record that holds none."""
    return org, ns, address_sha256(uri), doc_id, below, PURGED_AT


async def _no_records(addresses: Any, **_: object) -> list[Any]:
    return []


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"published": [], "completed": [], "failed": [], "released": []}
    due: list[pg_documents.Delivery] = []
    seen["due"] = due
    seen["lease_s"] = [60.0]
    # The `purged` records a case set, the error their read raises, each read's
    # addresses, and the text each counted or parked delivery was given.
    seen |= {"records": [], "records_error": [], "records_read": [], "failed_text": []}

    async def _purges(addresses: Any, **_: object) -> list[Any]:
        seen["records_read"].append(list(addresses))
        if seen["records_error"]:
            raise seen["records_error"][0]
        return [r for r in seen["records"] if r[:3] in set(addresses)]

    async def _claim(limit: int, **_: object) -> tuple[list[pg_documents.Delivery], float]:
        return list(due), time.monotonic() + seen["lease_s"][0]

    async def _publish(rows: Any, *, retire_older: Any = frozenset()) -> None:
        if rows[0]["source_uri"] == "bad":
            raise RuntimeError("refused")
        if rows[0]["source_uri"] == "down":
            raise BackendUnavailableError("ClickHouse unreachable")
        if rows[0]["source_uri"] == "retire-down":  # the row in, then ClickHouse gone
            raise documents_repo.OlderNotRetired(BackendUnavailableError("unreachable"))
        if rows[0]["source_uri"] == "retire-refused":
            raise documents_repo.OlderNotRetired(RuntimeError("refused"))
        if rows[0]["source_uri"] == "outlasts":  # a send the lease's end cut off
            late = late_send(
                server_error(f"{DEADLINE_MESSAGE}: while executing throwIf"),
                "a write",
            )
            assert late is not None
            raise late
        seen["published"].append((rows[0]["source_uri"], set(retire_older)))

    async def _complete(org: str, ns: str, uri: str, version: int, *, token: int) -> None:
        seen["completed"].append((uri, version, token))

    async def _failed(d: pg_documents.Delivery, error: str, *, park: bool) -> None:
        seen["failed"].append((d.source_uri, park))
        seen["failed_text"].append(error)

    async def _release(claims: Any) -> None:
        seen["released"] += [d.source_uri for d in claims]

    async def _probe() -> bool:
        return False

    # The addresses whose key a case rotated to `ROTATED`, and each address whose
    # delivery read its key again (`pg_documents.content_key`), which reads the one its
    # claim read unless the case rotated it.
    seen |= {"rotated": [], "keys_read": []}

    async def _content_key(d: pg_documents.Delivery) -> bytes | None:
        seen["keys_read"].append(d.source_uri)
        return ROTATED if d.source_uri in seen["rotated"] else d.content_key

    monkeypatch.setattr(pg_documents, "claim_due", _claim)
    monkeypatch.setattr(document_removals, "purges", _purges)
    monkeypatch.setattr(pg_documents, "release", _release)
    monkeypatch.setattr(ch_errors, "clickhouse_answers", _probe)
    monkeypatch.setattr(pg_documents, "complete", _complete)
    monkeypatch.setattr(pg_documents, "failed", _failed)
    monkeypatch.setattr(documents_repo, "publish", _publish)
    monkeypatch.setattr(pg_documents, "content_key", _content_key)
    return seen


def test_a_due_delivery_is_published_and_completed_under_its_token(store: Any) -> None:
    store["due"] += [
        _delivery("a", targets=pg_documents.DOCUMENT_ROW),
        _delivery("b", targets=pg_documents.DOCUMENT_ROW | pg_documents.RETIRE_OLDER),
    ]
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 2, 0)
    assert store["published"] == [("a", set()), ("b", {"b"})]
    assert store["completed"] == [("a", 7, 2), ("b", 7, 2)]


def test_two_deletes_of_a_namespace_keep_their_own_retirement_stamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore finds a delete's chunks by the stamp its tombstone retired them at: two
    tombstones published in one pass each retire their source at their own delete's
    time, not the first one's, each bounded by its own version."""

    def tomb(uri: str, version: int, at: datetime) -> pg_documents.Delivery:
        row = {"org": "o", "namespace": "n", "source_uri": uri, "version": version}
        row["superseded_at"] = at
        targets = pg_documents.DOCUMENT_ROW | pg_documents.RETIRE_OLDER
        stored = seal_document(row, KEY)
        return pg_documents.Delivery("o", "n", uri, version, stored, targets, 2, 0, KEY)

    first, second = datetime(2026, 5, 1, 10, 0, 1), datetime(2026, 5, 1, 10, 0, 5)
    due = [tomb("a", 7, first), tomb("b", 9, second)]
    stamps: list[tuple[dict[str, int], Any]] = []

    async def claim(limit: int, **_: object) -> tuple[list[pg_documents.Delivery], float]:
        return due, time.monotonic() + 60

    async def retire(org: str, ns: str, before: dict[str, int], **kw: Any) -> None:
        stamps.append((dict(before), kw.get("when")))

    class _CH:
        async def insert(self, *a: Any, **kw: Any) -> None:
            return None

    async def noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(pg_documents, "claim_due", claim)
    monkeypatch.setattr(document_removals, "purges", _no_records)
    monkeypatch.setattr(pg_documents, "complete", noop)
    monkeypatch.setattr(pg_documents, "release", noop)
    monkeypatch.setattr(pg_documents, "failed", noop)
    monkeypatch.setattr(chunks_repo, "mark_docs_superseded", retire)
    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH())
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 2, 0)
    assert stamps == [({"a": 7}, first), ({"b": 9}, second)]


@pytest.mark.parametrize("attempts", [1, 2])
def test_a_failing_delivery_holds_back_only_itself_and_parks_at_the_limit(
    store: Any, monkeypatch: pytest.MonkeyPatch, attempts: int
) -> None:
    monkeypatch.setattr(settings, "pg_delivery_max_attempts", 3)
    store["due"] += [
        _delivery("bad", targets=pg_documents.DOCUMENT_ROW, attempts=attempts),
        _delivery("a", targets=pg_documents.DOCUMENT_ROW),
    ]
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 1, 1)
    assert store["failed"] == [("bad", attempts + 1 >= 3)]  # the third refusal parks it
    assert store["completed"] == [("a", 7, 2)]


def test_a_sealed_delivery_is_opened_in_its_own_publish(store: Any) -> None:
    """A sealed row is opened with its source's key; one that cannot be opened (read without
    its key, or under another) fails alone, as a refused publish does."""
    key = KEY

    def sealed(uri: str, content_key: bytes | None) -> pg_documents.Delivery:
        row = {"org": "o", "namespace": "n", "source_uri": uri, "version": 7}
        stored = seal_document({**row, "content": f"text of {uri}"}, key)
        delivery = _delivery(uri, targets=pg_documents.DOCUMENT_ROW)
        return delivery._replace(row=stored, content_key=content_key)

    store["due"] += [sealed("keyless", None), sealed("other", bytes([1]) * 32), sealed("a", key)]
    assert asyncio.run(pg_delivery.publish_due(10)) == (3, 1, 2)
    assert store["failed"] == [("keyless", False), ("other", False)]
    assert store["published"] == [("a", set())] and store["completed"] == [("a", 7, 2)]
    assert store["due"][2].document()["content"] == "text of a"


def test_a_claim_that_read_the_key_before_a_rotation_opens_its_row_under_the_key_read_again(
    store: Any,
) -> None:
    """A claim whose statement began before a purge rotated the source's key, and that
    locked the row once the rotation committed, holds the row sealed under the new key
    beside the old one (`pg_documents.rotate_keys`): the key read again opens it, and no
    attempt is counted. A row the key read again does not open either fails alone."""

    def rotated(uri: str) -> pg_documents.Delivery:
        row = {"org": "o", "namespace": "n", "source_uri": uri, "version": 7}
        stored = seal_document({**row, "content": f"text of {uri}"}, ROTATED)
        return _delivery(uri)._replace(row=stored)

    store["due"] += [rotated("a"), rotated("b")]
    store["rotated"].append("a")
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 1, 1)
    assert store["keys_read"] == ["a", "b"]
    assert store["published"] == [("a", set())] and store["completed"] == [("a", 7, 2)]
    assert store["failed"] == [("b", False)] and store["released"] == []


def test_clickhouse_unavailable_counts_no_attempt_and_releases_the_rest(store: Any) -> None:
    store["due"] += [
        _delivery("a", targets=pg_documents.DOCUMENT_ROW),
        _delivery("down", targets=pg_documents.DOCUMENT_ROW),
        _delivery("b", targets=pg_documents.DOCUMENT_ROW),
    ]
    assert asyncio.run(pg_delivery.publish_due(10)) == (3, 1, 0)
    assert store["failed"] == [] and store["released"] == ["down", "b"]
    assert store["completed"] == [("a", 7, 2)]


def test_clickhouse_gone_during_the_retirement_counts_no_attempt(store: Any) -> None:
    store["due"].append(
        _delivery("retire-down", targets=pg_documents.DOCUMENT_ROW | pg_documents.RETIRE_OLDER)
    )
    assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 0)
    assert store["failed"] == [] and store["released"] == ["retire-down"]


def test_a_retirement_clickhouse_refused_counts_an_attempt(store: Any) -> None:
    """Judged by the retirement's own error, not by the wrapper the row's success left."""
    store["due"].append(
        _delivery("retire-refused", targets=pg_documents.DOCUMENT_ROW | pg_documents.RETIRE_OLDER)
    )
    assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 1)
    assert store["failed"] == [("retire-refused", False)] and store["released"] == []


def test_claims_whose_lease_is_about_to_end_are_released_unpublished(store: Any) -> None:
    """A publish past its lease could land after an erasure that waited the lease out."""
    store["lease_s"][0] = -1.0
    store["due"] += [_delivery("a", targets=pg_documents.DOCUMENT_ROW)]
    assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 0)
    assert store["published"] == [] and store["released"] == ["a"]


def test_a_send_the_leases_end_cut_off_counts_an_attempt(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A send that would start past the lease is refused by its start guard as a late
    send while ClickHouse answers: it counts, so one that always outlasts the lease
    parks instead of being claimed again on every pass."""

    async def answers() -> bool:
        return True

    monkeypatch.setattr(ch_errors, "clickhouse_answers", answers)
    row = pg_documents.DOCUMENT_ROW
    store["due"][:] = [_delivery("outlasts", targets=row, attempts=9), _delivery("b", targets=row)]
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 1, 1)
    assert store["failed"] == [("outlasts", True)]
    assert [u for u, _ in store["published"]] == ["b"] and store["released"] == []


@pytest.mark.parametrize(("attempts", "parked"), [(0, False), (9, True)])
def test_a_head_the_store_refuses_counts_an_attempt_with_its_code_and_parks_at_the_limit(
    monkeypatch: pytest.MonkeyPatch, attempts: int, parked: bool
) -> None:
    """A head committed with an access list outside a mirror before the store refused one
    fails its delivery on the table's constraint (code 469), on every attempt: a refused
    row, counted and parked at the limit with its code, never a stopped pass whose claims
    are released to be tried again; the deliveries after it are published."""
    monkeypatch.setattr(settings, "pg_delivery_max_attempts", 10)
    listed = {
        "org": "o",
        "namespace": "team",
        "source_uri": "listed",
        "version": 7,
        "access_json": '{"anyone":true}',
    }
    due = [
        pg_documents.Delivery(
            "o",
            "team",
            "listed",
            7,
            seal_document(listed, KEY),
            pg_documents.DOCUMENT_ROW,
            2,
            attempts,
            KEY,
        ),
        _delivery("a", targets=pg_documents.DOCUMENT_ROW),
    ]
    seen: dict[str, list[Any]] = {"inserted": [], "failed": [], "released": []}

    class _CH:
        async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
            if any(r.get("access_json") and not is_mirror_name(r["namespace"]) for r in rows):
                raise server_error(
                    "Constraint `access_list_in_mirror_only` for table loom.documents is"
                    " violated at row 1.",
                    469,
                )
            seen["inserted"] += [r["source_uri"] for r in rows]

    async def claim(limit: int, **_: object) -> tuple[list[pg_documents.Delivery], float]:
        return due, time.monotonic() + 60

    async def failed(d: pg_documents.Delivery, error: str, *, park: bool) -> None:
        seen["failed"].append((d.source_uri, error, park))

    async def release(claims: Any) -> None:
        seen["released"] += [d.source_uri for d in claims]

    async def noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(pg_documents, "claim_due", claim)
    monkeypatch.setattr(document_removals, "purges", _no_records)
    monkeypatch.setattr(pg_documents, "complete", noop)
    monkeypatch.setattr(pg_documents, "failed", failed)
    monkeypatch.setattr(pg_documents, "release", release)
    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH())
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 1, 1)
    assert seen["failed"] == [("listed", "DatabaseError code 469", parked)]
    assert seen["inserted"] == ["a"] and seen["released"] == []


def test_the_worker_runs_on_the_postgres_delivery_cadence() -> None:

    row = next(w for w in _WORKERS if w.name == "knowledge_pg_delivery")
    assert row.module == "server.knowledge.workers.pg_delivery"
    assert row.idle_interval == "pg_delivery_idle_interval_seconds"


def test_a_claim_is_leased_for_the_delivery_workers_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's lease (LOOM_PG_DELIVERY_LEASE_SECONDS), as the memory worker's, not a
    request's: one lease covers a whole pass's claims."""

    leases: list[float] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        leases.append(args[1])
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(settings, "pg_delivery_lease_seconds", 30)
    monkeypatch.setattr(settings, "pg_publish_lease_seconds", 5)
    claims, deadline = asyncio.run(pg_documents.claim_due(10, refused=[]))
    assert claims == [] and leases == [30.0] and deadline > time.monotonic() + 20


def test_delivered_documents_are_focused_and_a_focus_failure_fails_none(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document the delivery published ran none of its write's effects: the anchor
    reconcile is asked to parse it, once per org, naming only what was delivered."""
    from server.knowledge.app import anchor_reconcile

    focused: list[tuple[str, list[tuple[str, str]]]] = []

    async def focus(org: str, *, documents: Any, live_only: bool = False) -> None:
        focused.append((org, list(documents)))

    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    store["due"] += [
        _delivery("a", targets=pg_documents.DOCUMENT_ROW),
        _delivery("bad", targets=pg_documents.DOCUMENT_ROW),
        _delivery("c", targets=pg_documents.DOCUMENT_ROW),
    ]
    assert asyncio.run(pg_delivery.publish_due(10)) == (3, 2, 1)
    assert focused == [("o", [("n", "a"), ("n", "c")])]

    async def down(org: str, *, documents: Any, live_only: bool = False) -> None:
        raise BackendUnavailableError("ClickHouse unreachable")

    monkeypatch.setattr(anchor_reconcile, "focus", down)
    store["completed"].clear()
    assert asyncio.run(pg_delivery.publish_due(10)) == (3, 2, 1)
    assert [u for u, _, _ in store["completed"]] == ["a", "c"]


def _held_once(store: Any, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """`restore_reconcile.publish_held` over the fixture: a claim that answers what is due
    once and nothing after, and no held delivery to release. Returns the claims made."""
    passes: list[int] = []

    async def claim(limit: int, **_: object) -> tuple[list[pg_documents.Delivery], float]:
        passes.append(limit)
        return (list(store["due"]) if len(passes) == 1 else []), time.monotonic() + 60

    async def release_held() -> int:
        return 0

    monkeypatch.setattr(pg_documents, "claim_due", claim)
    monkeypatch.setattr(pg_documents, "release_held", release_held)
    return passes


@pytest.mark.parametrize(
    ("doc_id", "version", "named", "content_key"),
    [
        pytest.param(DOC_1, PURGED_NS + 1, DOC_1, KEY, id="a record names its id"),
        pytest.param(DOC_2, PURGED_NS - 1, DOC_1, KEY, id="written before the record's time"),
        pytest.param("", PURGED_NS + 1, NIL_DOC_ID, KEY, id="no id, the zero UUID"),
        pytest.param(DOC_1, PURGED_NS + 1, DOC_1, None, id="a row that cannot be opened"),
    ],
)
def test_a_delivery_of_a_document_whose_removal_reads_purged_is_parked_unsent(
    store: Any,
    caplog: pytest.LogCaptureFixture,
    doc_id: str,
    version: int,
    named: str,
    content_key: bytes | None,
) -> None:
    """A claimed delivery at an address where a privacy removal record reads `purged`,
    whose stored row carries the id the record names (the zero UUID for a row with
    none) or a version older than the moment the record entered the state: no row is
    sent and it is not completed; it is parked under its token with the text an
    operator reads, and counts as refused. A row read without its key is judged by what
    it stores plain and parked the same way. The warning names the delivery by the hash
    of its address, as the audit rows of a removal do, never by the address. Fails when
    the pass publishes it, or opens the row before it judges it."""
    claim = _delivery(ONE, org="org-a", ns="a", version=version, doc_id=doc_id)
    store["due"].append(claim._replace(content_key=content_key))
    store["records"].append(_record(named))
    with caplog.at_level(logging.WARNING, logger=pg_delivery.log.name):
        assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 1)
    assert store["published"] == [] and store["completed"] == []
    assert store["failed"] == [(ONE, True)] and store["released"] == []
    assert store["failed_text"] == [pg_documents.PURGED_NOT_PUBLISHED]
    (said,) = [r.getMessage() for r in caplog.records]
    assert address_sha256(ONE) in said and ONE not in said
    assert f"org-a/a {address_sha256(ONE)} v{version} " in said
    assert said.endswith(pg_documents.PURGED_NOT_PUBLISHED)


def test_the_warning_of_a_withheld_delivery_escapes_its_org_and_namespace(
    store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning writes the org and the namespace of a withheld delivery escaped: a
    value that holds a line break reads as its escaped form, so the warning stays one
    line. Fails when either is logged as stored."""
    org, ns = "org-a\nx", "a\rb"
    store["due"].append(_delivery(ONE, org=org, ns=ns, version=PURGED_NS - 1, doc_id=DOC_2))
    store["records"].append(_record(DOC_1, org=org, ns=ns))
    with caplog.at_level(logging.WARNING, logger=pg_delivery.log.name):
        assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 1)
    assert store["failed"] == [(ONE, True)] and store["published"] == []
    (said,) = [r.getMessage() for r in caplog.records]
    assert "\n" not in said and "\r" not in said
    assert rf"org-a\nx/a\rb {address_sha256(ONE)} " in said


def test_a_withheld_delivery_made_due_again_is_parked_again(store: Any) -> None:
    """A parked delivery made due again is claimed as any due delivery, and the claim
    answers that its row carries the text it was parked with: the pass parks it again,
    unsent, with no `purged` record left at its address. Each pass still reads the
    records at the addresses it claimed. Fails when the second pass publishes it."""
    store["due"].append(_delivery(ONE, org="org-a", ns="a", version=PURGED_NS - 1, doc_id=DOC_2))
    store["records"].append(_record(DOC_1))
    assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 1)
    store["records"].clear()
    store["due"][0] = store["due"][0]._replace(withheld=True)
    assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 1)
    assert store["records_read"] == [[("org-a", "a", address_sha256(ONE))]] * 2
    assert store["published"] == [] and store["completed"] == []
    assert store["failed"] == [(ONE, True)] * 2 and store["released"] == []
    assert store["failed_text"] == [pg_documents.PURGED_NOT_PUBLISHED] * 2


@pytest.mark.parametrize(
    ("records", "content_key"),
    [
        pytest.param([], KEY, id="no record at its address"),
        pytest.param([DOC_1], KEY, id="a record of another document, purged before its version"),
        pytest.param([], None, id="no record, a row that cannot be opened"),
    ],
)
def test_a_claimed_delivery_that_carries_the_withheld_text_is_parked_again_whatever_the_records_hold(
    store: Any,
    caplog: pytest.LogCaptureFixture,
    records: list[str],
    content_key: bytes | None,
) -> None:
    """A claim whose row carries the text a publication parks a withheld delivery with,
    at an address with no `purged` record or with one the rule over the records does not
    match to it (another document's, entered before the claim's version): no row is sent
    and it is not completed or released; it is parked again under its token with the
    same text, and counts as refused. A row read without its key is parked the same way,
    with no failed publish before the park. The warning names the delivery by the hash
    of its address. Fails when the pass publishes it, or opens the row before it judges
    it."""
    version = PURGED_NS + 1
    claim = _delivery(ONE, org="org-a", ns="a", version=version, doc_id=DOC_2, withheld=True)
    store["due"].append(claim._replace(content_key=content_key))
    store["records"] += [_record(doc_id) for doc_id in records]
    with caplog.at_level(logging.WARNING, logger=pg_delivery.log.name):
        assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 1)
    assert store["published"] == [] and store["completed"] == []
    assert store["failed"] == [(ONE, True)] and store["released"] == []
    assert store["failed_text"] == [pg_documents.PURGED_NOT_PUBLISHED]
    (said,) = [r.getMessage() for r in caplog.records]
    assert f"org-a/a {address_sha256(ONE)} v{version} " in said and ONE not in said
    assert said.endswith(pg_documents.PURGED_NOT_PUBLISHED)


def test_the_reconciles_publication_parks_again_a_delivery_that_carries_the_withheld_text(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The publication `loom reconcile --restored clickhouse` runs sends through the same
    pass: a delivery it claims whose row carries the withheld text is parked again, not
    published, with no `purged` record at its address. Fails when it answers one
    document published."""
    passes = _held_once(store, monkeypatch)
    store["due"].append(
        _delivery(ONE, org="org-a", ns="a", version=PURGED_NS + 1, doc_id=DOC_1, withheld=True)
    )
    assert asyncio.run(restore_reconcile.publish_held()) == 0
    assert store["published"] == [] and store["completed"] == []
    assert store["failed"] == [(ONE, True)] and len(passes) == 2
    assert store["failed_text"] == [pg_documents.PURGED_NOT_PUBLISHED]


def test_the_withheld_text_withholds_only_the_claim_that_carries_it(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One page, no `purged` record: beside a claim whose row carries the withheld text,
    a claim of the same address at a later version with another id, one of another org
    at the same address text, one at another address and one of another namespace of the
    org at the same address and version are published and completed in claim order, and
    the anchor reconcile is asked to parse those four alone. Fails when the text of one
    claim withholds another, or a withheld delivery is focused."""
    from server.knowledge.app import anchor_reconcile

    focused: list[tuple[str, list[tuple[str, str]]]] = []

    async def focus(org: str, *, documents: Any, live_only: bool = False) -> None:
        focused.append((org, list(documents)))

    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    store["due"] += [
        _delivery(ONE, org="org-a", ns="a", version=PURGED_NS + 1, doc_id=DOC_1, withheld=True),
        _delivery(ONE, org="org-a", ns="a", version=PURGED_NS + 2, doc_id=DOC_2),
        _delivery(ONE, org="org-b", ns="a", version=PURGED_NS + 1, doc_id=DOC_1),
        _delivery(TWO, org="org-a", ns="a", version=PURGED_NS + 1, doc_id=DOC_1),
        _delivery(ONE, org="org-a", ns="b", version=PURGED_NS + 1, doc_id=DOC_1),
    ]
    assert asyncio.run(pg_delivery.publish_due(10)) == (5, 4, 1)
    assert store["failed"] == [(ONE, True)] and store["released"] == []
    assert [uri for uri, _ in store["published"]] == [ONE, ONE, TWO, ONE]
    assert store["completed"] == [
        (ONE, PURGED_NS + 2, 2),
        (ONE, PURGED_NS + 1, 2),
        (TWO, PURGED_NS + 1, 2),
        (ONE, PURGED_NS + 1, 2),
    ]
    assert focused == [
        ("org-a", [("a", ONE), ("a", TWO), ("b", ONE)]),
        ("org-b", [("a", ONE)]),
    ]


def test_records_that_cannot_be_read_release_a_claim_that_carries_the_withheld_text_with_the_rest(
    store: Any,
) -> None:
    """The read of the `purged` records raises with a claim that carries the withheld
    text and one that does not: the error leaves the pass, both are released with no
    attempt counted, and nothing is sent, completed or parked. Fails when a claim is
    parked or sent on records the pass did not read."""
    error = BackendUnavailableError("ClickHouse unreachable")
    store["due"] += [
        _delivery(ONE, org="org-a", ns="a", doc_id=DOC_1, withheld=True),
        _delivery(TWO, org="org-a", ns="a"),
    ]
    store["records_error"].append(error)
    with pytest.raises(BackendUnavailableError) as raised:
        asyncio.run(pg_delivery.publish_due(10))
    assert raised.value is error
    assert store["published"] == [] and store["completed"] == [] and store["failed"] == []
    assert store["released"] == [ONE, TWO]


def _claimed_row(uri: str, *, withheld: bool) -> dict[str, Any]:
    """A row as the claim statement answers it: every column `claim_due` reads."""
    stored = seal_document({"org": "org-a", "namespace": "a", "source_uri": uri, "version": 7}, KEY)
    return {
        "org": "org-a",
        "namespace": "a",
        "source_uri": uri,
        "version": 7,
        "row": stored,
        "content_key": KEY,
        "targets": pg_documents.DOCUMENT_ROW,
        "lease_token": 3,
        "attempts": 1,
        "withheld": withheld,
    }


def test_a_claim_answers_whether_its_row_carries_the_withheld_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim statement compares each claimed row's `last_error` with the withheld
    text, bound as a parameter, and each claim reads the answer. Fails when the text is
    not bound, or a claim reads another row's answer."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return [_claimed_row(ONE, withheld=True), _claimed_row(TWO, withheld=False)]

    monkeypatch.setattr(pg, "fetch", fetch)
    claims, _ = asyncio.run(pg_documents.claim_due(10, refused=[]))
    ((sql, args),) = sent
    at = args.index(pg_documents.PURGED_NOT_PUBLISHED) + 1
    assert f"d.last_error = ${at} AS withheld" in sql.split("RETURNING")[1]
    assert [(d.source_uri, d.withheld) for d in claims] == [(ONE, True), (TWO, False)]
    assert [(d.token, d.attempts, d.content_key) for d in claims] == [(3, 1, KEY)] * 2


def test_a_hold_writes_over_no_delivery_that_carries_the_withheld_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two holds of a reconcile update a delivery their insert conflicts with only
    where its `last_error` is not the withheld text, bound as a parameter. Fails when a
    hold's update has no such condition."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(sql: str, *args: Any) -> str:
        sent.append((sql, args))
        return "INSERT 0 0"

    monkeypatch.setattr(pg, "execute", execute)
    assert asyncio.run(pg_documents.hold_for_republish(PURGED_AT)) == 0
    assert asyncio.run(pg_documents.hold_heads([("org-a", "a", ONE)])) == 0
    assert len(sent) == 2
    for sql, args in sent:
        at = args.index(pg_documents.PURGED_NOT_PUBLISHED) + 1
        assert sql.split("DO UPDATE SET")[1].endswith(f" WHERE d.last_error <> ${at}")


def test_the_reconciles_publication_parks_a_delivery_of_a_purged_document_unsent(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The publication `loom reconcile --restored clickhouse` runs sends through the same
    pass: a delivery it claims at the address of a `purged` record is parked, not
    published. Fails when it answers one document published."""
    passes = _held_once(store, monkeypatch)
    store["due"].append(_delivery(ONE, org="org-a", ns="a", version=PURGED_NS - 1, doc_id=DOC_2))
    store["records"].append(_record(DOC_1))
    assert asyncio.run(restore_reconcile.publish_held()) == 0
    assert store["published"] == [] and store["completed"] == []
    assert store["failed"] == [(ONE, True)] and len(passes) == 2
    assert store["failed_text"] == [pg_documents.PURGED_NOT_PUBLISHED]


@pytest.mark.parametrize(
    "error", [BackendUnavailableError("ClickHouse unreachable"), RuntimeError("no answer")]
)
def test_records_that_cannot_be_read_send_nothing_and_release_the_claims_of_orgs_that_take_work(
    store: Any, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """The read of the `purged` records raises, ClickHouse unavailable or any other
    error: the pass sends, completes and parks nothing, releases every claim of an org
    that takes work with no attempt counted and raises the error; the reconcile's
    publication raises it after that one pass. A claim of an org that takes no work is
    left as claimed. Fails when a pass publishes on records it did not read, answers as
    a pass that had nothing to send, or releases every claim."""
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: org != "org-b")
    store["due"] += [
        _delivery(ONE, org="org-a", ns="a", doc_id=DOC_1),
        _delivery(TWO, org="org-a", ns="b"),
        _delivery(ONE, org="org-b", ns="a"),
    ]
    store["records_error"].append(error)
    with pytest.raises(type(error)) as raised:
        asyncio.run(pg_delivery.publish_due(10))
    assert raised.value is error
    assert store["published"] == [] and store["completed"] == [] and store["failed"] == []
    assert store["released"] == [ONE, TWO]

    store["released"].clear()
    passes = _held_once(store, monkeypatch)
    with pytest.raises(type(error)) as raised:
        asyncio.run(restore_reconcile.publish_held())
    assert raised.value is error and len(passes) == 1
    assert store["published"] == [] and store["completed"] == [] and store["failed"] == []
    assert store["released"] == [ONE, TWO]


def test_one_read_of_the_records_answers_a_page_of_claims(store: Any) -> None:
    """A pass reads the `purged` records once, before its first send, at the claimed
    addresses: each claim's own org, namespace and address hash. Fails when a pass
    publishes with no read, or reads once for each claim."""
    store["due"] += [
        _delivery(ONE, org="org-a", ns="a"),
        _delivery(TWO, org="org-a", ns="b"),
        _delivery(ONE, org="org-b", ns="a"),
    ]
    assert asyncio.run(pg_delivery.publish_due(10)) == (3, 3, 0)
    (read,) = store["records_read"]
    assert sorted(read) == sorted(
        [
            ("org-a", "a", address_sha256(ONE)),
            ("org-a", "b", address_sha256(TWO)),
            ("org-b", "a", address_sha256(ONE)),
        ]
    )


def test_a_purged_record_withholds_only_the_deliveries_of_its_document_at_its_own_scope(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One page beside a withheld delivery: a document written at the address since the
    record entered `purged` (another id, a later version), a delivery of another org and
    one of another namespace at the same address text, and one at another address are
    published and completed in claim order, and the anchor reconcile is asked to parse
    each of them once and nothing for the withheld one. Fails when a record is matched
    by its address alone, or to a claim of another org or namespace, or when a withheld
    delivery is focused."""
    from server.knowledge.app import anchor_reconcile

    focused: list[tuple[str, list[tuple[str, str]]]] = []

    async def focus(org: str, *, documents: Any, live_only: bool = False) -> None:
        focused.append((org, list(documents)))

    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    store["due"] += [
        _delivery(ONE, org="org-a", ns="a", version=PURGED_NS + 1, doc_id=DOC_1),
        _delivery(ONE, org="org-a", ns="a", version=PURGED_NS + 2, doc_id=DOC_2),
        _delivery(ONE, org="org-b", ns="a", version=PURGED_NS - 1, doc_id=DOC_1),
        _delivery(ONE, org="org-a", ns="b", version=PURGED_NS - 1, doc_id=DOC_1),
        _delivery(TWO, org="org-a", ns="a", version=PURGED_NS - 1, doc_id=DOC_1),
    ]
    store["records"].append(_record(DOC_1))
    assert asyncio.run(pg_delivery.publish_due(10)) == (5, 4, 1)
    assert store["failed"] == [(ONE, True)]
    assert [uri for uri, _ in store["published"]] == [ONE, ONE, ONE, TWO]
    assert store["completed"] == [
        (ONE, PURGED_NS + 2, 2),
        (ONE, PURGED_NS - 1, 2),
        (ONE, PURGED_NS - 1, 2),
        (TWO, PURGED_NS - 1, 2),
    ]
    assert focused == [("org-a", [("a", ONE), ("b", ONE), ("a", TWO)]), ("org-b", [("a", ONE)])]


def test_a_delivery_above_the_version_a_purged_record_holds_is_sent(store: Any) -> None:
    """One page at the address of a `purged` record that holds the version of the head
    its removal read: a delivery of another document above that version, written before
    the record entered the state, is published and completed; one at the version is
    parked unsent. With a record that holds no version both are parked. Fails when a
    document written above the version the removal read is withheld by the record's
    time, or when a delivery at or below the version is sent."""
    below = PURGED_NS - 10
    due = [
        _delivery(ONE, org="org-a", ns="a", version=below + 1, doc_id=DOC_2),
        _delivery(ONE, org="org-a", ns="a", version=below, doc_id=DOC_2),
    ]
    store["due"] += due
    store["records"].append(_record(DOC_1, below=below))
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 1, 1)
    assert store["published"] == [(ONE, set())]
    assert store["completed"] == [(ONE, below + 1, 2)]
    assert store["failed"] == [(ONE, True)]
    assert store["failed_text"] == [pg_documents.PURGED_NOT_PUBLISHED]
    store["records"][:] = [_record(DOC_1)]
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 0, 2)
    assert store["published"] == [(ONE, set())] and len(store["failed"]) == 3


def test_a_pass_with_nothing_to_send_reads_no_record(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass that claimed nothing, or only for an org that stopped taking work since
    the claim, reads no `purged` record and leaves such a claim as claimed."""
    assert asyncio.run(pg_delivery.publish_due(10)) == (0, 0, 0)
    assert store["records_read"] == []

    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: False)
    store["due"].append(_delivery(ONE, org="org-a", ns="a", doc_id=DOC_1))
    assert asyncio.run(pg_delivery.publish_due(10)) == (1, 0, 0)
    assert store["records_read"] == [] and store["published"] == []
    assert store["failed"] == [] and store["released"] == []


def test_a_claim_whose_address_was_not_read_is_not_sent_once_its_org_takes_work_again(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org that takes no work when a pass asks about its claim, and takes work from
    then on: its claim's address is not read, so nothing of it is published, completed,
    parked or released in that pass, while a claim of another org is published. Fails
    when a claim whose address was not read is sent."""
    asked: list[str] = []

    def takes_work(org: str, refused: Any) -> bool:
        asked.append(org)
        return org != "org-a" or asked.count("org-a") > 1

    monkeypatch.setattr(org_registry, "takes_work", takes_work)
    store["due"] += [
        _delivery(ONE, org="org-a", ns="a", version=PURGED_NS + 1, doc_id=DOC_1),
        _delivery(TWO, org="org-b", ns="b"),
    ]
    store["records"].append(_record(DOC_1))
    assert asyncio.run(pg_delivery.publish_due(10)) == (2, 1, 0)
    assert store["records_read"] == [[("org-b", "b", address_sha256(TWO))]]
    assert [uri for uri, _ in store["published"]] == [TWO]
    assert [uri for uri, _, _ in store["completed"]] == [TWO]
    assert store["failed"] == [] and store["released"] == []


def test_a_claim_of_an_org_that_stops_taking_work_after_the_read_is_left_as_claimed(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org that takes work when a pass reads the records and none when the pass
    reaches its claims: nothing of it is published, completed, parked or released, a
    delivery the records withhold included, while a claim of another org is published.
    Fails when a claim is sent on the answer the read was made with."""

    def takes_work(org: str, refused: Any) -> bool:
        return org != "org-a" or not store["records_read"]

    monkeypatch.setattr(org_registry, "takes_work", takes_work)
    store["due"] += [
        _delivery(ONE, org="org-a", ns="a", version=PURGED_NS + 1, doc_id=DOC_1),
        _delivery(TWO, org="org-a", ns="a"),
        _delivery(TWO, org="org-b", ns="b"),
    ]
    store["records"].append(_record(DOC_1))
    assert asyncio.run(pg_delivery.publish_due(10)) == (3, 1, 0)
    (read,) = store["records_read"]
    assert ("org-a", "a", address_sha256(ONE)) in read and len(read) == 3
    assert [uri for uri, _ in store["published"]] == [TWO]
    assert store["completed"] == [(TWO, 7, 2)]
    assert store["failed"] == [] and store["released"] == []


def test_a_stopped_pass_releases_no_claim_of_an_org_that_stopped_taking_work(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse unavailable at a send stops the pass, which releases what it did not
    publish: the claims of orgs that still take work. One whose org stopped taking work
    since the read is left as claimed."""
    monkeypatch.setattr(
        org_registry, "takes_work", lambda org, refused: org != "org-a" or not store["published"]
    )
    store["due"] += [
        _delivery("a", org="org-b", ns="b"),
        _delivery("down", org="org-b", ns="b"),
        _delivery(ONE, org="org-a", ns="a"),
        _delivery(TWO, org="org-b", ns="b"),
    ]
    assert asyncio.run(pg_delivery.publish_due(10)) == (4, 1, 0)
    assert [uri for uri, _ in store["published"]] == ["a"]
    assert store["failed"] == [] and store["released"] == ["down", TWO]


@pytest.mark.parametrize("page", ["docs/operations/postgres.md", "docs/operations/alerts.md"])
def test_the_pages_name_the_text_a_withheld_delivery_is_parked_with(page: str) -> None:
    """An operator finds the row by its `last_error`: the pages quote it."""
    text = (Path(__file__).resolve().parents[2] / page).read_text(encoding="utf-8")
    assert pg_documents.PURGED_NOT_PUBLISHED in " ".join(text.split())
