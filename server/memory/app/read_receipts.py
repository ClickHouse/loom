"""Read receipts: the revision of each item an agent read's answer carried.

`loom.read_receipts` holds one row per memory row or document chunk an answer carried:
the item, the revision the read held, and who read it in which request and run. It
answers "which revision of this did that run see" after the item has changed, which the
exposure ledger (keys only) cannot. It holds identifiers and a hash, never content or
query text.

Two halves meet in the op's wrapper (`records_receipts`), applied where the op is
declared:

- The code that holds a row while the op runs notes its revision (`note_memory`,
  `note_document` and the helpers over them). A note is kept only while a receipted op
  is running and never under private work, so a private connected source's reads leave
  nothing.
- When the handler returns, the wrapper asks the answer which items it carried
  (`items_of`) and writes a row for each. An item the op trimmed has no row. A revision
  comes from the answer or from a note made while the op ran, never from a later read.

The write is gated: `read_receipts_enabled`, every live replica on the table's migration
or later (an older one's erasure has no step for it), and a request that read no mirrored
source. The rows queue for one sender per process, which sends them one insert an
interval, so receipts hold one ClickHouse connection and a fixed insert rate whatever the
read rate, and a slow store drops receipts instead of refusing reads. A missing receipt
reads as "not recorded".
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from typing import Any, Protocol

from server.core import instances, request_work
from server.core.diagnostics import public_diagnostics
from server.core.naming import is_reserved_name, named
from server.memory.app import after_write
from server.memory.app.log_once import LogOnce
from server.memory.app.served_reads import reader
from server.memory.domain.read_receipts import (
    DOCUMENT,
    MEMORY,
    Item,
    Noted,
    Notes,
    add_note,
    every_noted,
    receipts,
)
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_types import hit_row
from server.memory.domain.trust import row_content_sha256
from server.memory.store import read_receipts as store
from server.settings import settings

log = logging.getLogger(__name__)

# The revisions noted while a receipted op runs; None outside one. A note mutates the
# dict and never sets the variable, so every task the handler starts shares it.
_notes: ContextVar[Notes | None] = ContextVar("loom_read_receipt_notes", default=None)

# The rows waiting for the process's one sender. Past the bound an answer's rows are
# dropped and counted: a slow store must not grow the process, and a dropped receipt
# reads as "not recorded".
_MAX_QUEUED_ROWS = 10_000  # not a setting: a bound on memory held, not a capacity to tune
# The sender waits this long before each insert. An insert costs the process about two
# milliseconds of CPU whatever it carries, so the answers of the interval share one.
_SEND_INTERVAL_S = 0.5  # not a setting: the insert rate the design page states follows from it
_queued: list[dict[str, Any]] = []
_sender: asyncio.Task[Any] | None = None
_dropped = 0  # rows, ever
_failed = 0  # inserts, ever
_GATE_LOGGED = LogOnce()

# The sender outlives the request that started it; the tag names its inserts.
SEND_QUERY_TAG = "memory.read_receipts"

# What an answer's items are, from the op's input and output.
ItemsOf = Callable[[Any, Any], Iterable[Item]]


# ------------------------------------------------------------------------- noting


def _open_notes() -> Notes | None:
    """The running op's notes; None outside a receipted op and under private work."""
    notes = _notes.get()
    return notes if notes is not None and public_diagnostics() else None


def _never_fails[**P](note: Callable[P, None]) -> Callable[P, None]:
    """A note runs inside the read it describes and must not fail it."""

    @functools.wraps(note)
    def safe(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            note(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 — a note must not fail the read
            log.warning("read-receipt note failed (non-fatal): %s", e)

    return safe


@_never_fails
def note_memory(
    namespace: str,
    key: str,
    *,
    version: int,
    sha256: str = "",
    high: bool = False,
    redacted: bool = False,
) -> None:
    """Note the revision of a memory row the running op holds. `sha256` is the hash the
    read holds; it is left out for a high-sensitivity row (a short secret's hash names it
    as well as the value does) and a redacted one (its stored hash is the removed
    text's)."""
    notes = _open_notes()
    if notes is not None and namespace and key:
        blank = high or redacted or not is_content_hash(sha256)
        add_note(notes, MEMORY, namespace, key, Noted(int(version or 0), "" if blank else sha256))


@_never_fails
def note_row(row: Any) -> None:
    """Note a `loom.memory` row a read holds, with its content hash as stored: the hash
    an attestation binds to (`row_content_sha256`), the same from every op and table.
    `memory.get` serves a hash of the decoded value, which differs for some objects."""
    if _open_notes() is None:
        return
    note_memory(
        str(row.namespace),
        str(row.memory_key),
        version=int(row.version or 0),
        sha256=row_content_sha256(row),
        high=str(getattr(row, "sensitivity", "") or "") == "high",
        redacted=getattr(row, "redacted_at", None) is not None,
    )


@_never_fails
def note_selected(namespace: str, rows: Iterable[Mapping[str, Any]]) -> None:
    """Note rows as a statement selected them from `loom.memory` or its search documents:
    each row's `memory_key` and `version`, with `content_sha256` when it was selected.
    The hash of a redacted row is left out, and of a high-sensitivity one when the
    statement selected `sensitivity`; a statement that does not must exclude those rows."""
    notes = _open_notes()
    if notes is None:
        return
    for row in rows:
        key = str(row.get("memory_key") or "")
        if not key:
            continue
        sha = row.get("content_sha256")
        text = sha.decode("ascii", "replace") if isinstance(sha, bytes) else str(sha or "")
        blank = (
            row.get("redacted_at") is not None
            or str(row.get("sensitivity") or "") == "high"
            or not is_content_hash(text)
        )
        add_note(
            notes,
            MEMORY,
            str(row.get("namespace") or namespace),
            key,
            Noted(int(row.get("version") or 0), "" if blank else text),
        )


@_never_fails
def note_document(namespace: str, source_uri: str, *, revision: int, doc_version: int = 0) -> None:
    """Note the revision of a document the running op holds."""
    notes = _open_notes()
    if notes is not None and namespace and source_uri:
        noted = Noted(int(revision or 0), "", int(doc_version or 0))
        add_note(notes, DOCUMENT, namespace, source_uri, noted)


# ------------------------------------------------------------------------ the wrapper


class _KeepsSignature(Protocol):
    """A decorator that returns a handler of the same input and output."""

    def __call__[I, O](
        self, handler: Callable[[I], Awaitable[O]], /
    ) -> Callable[[I], Awaitable[O]]: ...


def records_receipts(items_of: ItemsOf | None = None) -> _KeepsSignature:
    """Wrap an op's handler so each item of its answer (`items_of`) gets a receipt. With
    no `items_of` the answer is every row the handler noted: a key lookup notes exactly
    the rows it serves."""

    def wrap[I, O](handler: Callable[[I], Awaitable[O]]) -> Callable[[I], Awaitable[O]]:
        @functools.wraps(handler)
        async def handle(input: I) -> O:
            # Through `__wrapped__` (the handler, set by functools.wraps), so a test can
            # stand in the answer of a registered op and check what the op records.
            if _notes.get() is not None or not _recording():
                # Inside a receipted op, that op writes what its own answer carries.
                # While nothing is written, nothing is noted either.
                return await handle.__wrapped__(input)
            notes: Notes = {}
            token = _notes.set(notes)
            try:
                out = await handle.__wrapped__(input)
            finally:
                _notes.reset(token)
            # No await from here to the scheduled write: a note a background task of the
            # request makes later is not this answer's.
            _record(handler.__name__, input, out, items_of, notes)
            return out

        return handle

    return wrap


def _recording() -> bool:
    """Whether this process writes receipts now: the switch is on and every live replica
    can erase them. Read when an op starts."""
    if not settings.read_receipts_enabled:
        return False
    if instances.every_live_replica_at(store.MIGRATION):
        return True
    if _GATE_LOGGED.first("replicas"):
        log.warning(
            "read receipts are not written while a live replica is below migration %d "
            "or no replica heartbeat was read",
            store.MIGRATION,
        )
    return False


def _record(name: str, input: Any, out: Any, items_of: ItemsOf | None, notes: Notes) -> None:
    """Queue the receipts of one answer. Never raises: a receipt must not fail a read."""
    try:
        # An item that carries its version needs no note, so private work is refused here
        # as well as at each note.
        if request_work.mirror_marked() or not public_diagnostics():
            return
        served = every_noted(notes) if items_of is None else receipts(items_of(input, out), notes)
        # The table refuses a row under a mirror's or a code store's name, and with it
        # every row of its insert.
        served = [(item, noted) for item, noted in served if not is_reserved_name(item.namespace)]
        if served:
            _enqueue(store.build_rows(_reader(input), served))
    except Exception as e:  # noqa: BLE001 — a receipt must not fail the read
        log.warning("read receipts of %s not recorded (non-fatal): %s", name, e)


def _enqueue(rows: list[dict[str, Any]]) -> None:
    """Hand one answer's rows to the sender, starting it when it is not running."""
    global _dropped, _sender
    if len(_queued) + len(rows) > _MAX_QUEUED_ROWS:
        _dropped += len(rows)
        if _worth_logging(_dropped, len(rows)):
            log.warning("read receipts dropped past the queue bound: %d rows", _dropped)
        return
    _queued.extend(rows)
    # A sender left on a closed loop is never done and never sends.
    if _sender is None or _sender.done() or _sender.get_loop().is_closed():
        _sender = after_write.schedule(_send_queued(), name=SEND_QUERY_TAG, detached=True)
        if _sender is None:  # no running loop: built, not written
            _queued.clear()


async def _send_queued() -> None:
    """Send what has queued, one insert an interval, until nothing is left. The rows that
    queue meanwhile go in the next insert, so the batch grows with the read rate and the
    inserts and the connections held do not."""
    global _failed
    from server.core.ch import set_query_tag

    set_query_tag(SEND_QUERY_TAG)
    while _queued:
        await asyncio.sleep(_SEND_INTERVAL_S)
        rows = _queued.copy()
        _queued.clear()
        try:
            await store.insert(rows)
        except Exception as e:  # noqa: BLE001 — a receipt must not fail a read
            _failed += 1
            if _worth_logging(_failed):
                log.warning(
                    "read-receipt write failed (non-fatal; %d failed, %d rows lost now): %s",
                    _failed,
                    len(rows),
                    e,
                )


def _worth_logging(count: int, step: int = 1) -> bool:
    """Whether a counter that just rose by `step` to `count` passed a power of ten: the
    first is logged, then the 10th, the 100th and so on."""
    return any(count - step < 10**n <= count for n in range(len(str(count))))


def _reset_for_tests() -> None:
    """Drop the queued rows and forget the sender and the counters (test seam)."""
    global _sender, _dropped, _failed
    _queued.clear()
    _sender, _dropped, _failed = None, 0, 0


def _reader(input: Any) -> store.Reader:
    """Who read, from the request: the token's subject and id, the agent the read counts
    as, the user and session it read as, the run and the op the caller invoked. The user
    and session are the input's, else the token's read scope, else what the request named
    to the transport (a document op's input has neither)."""
    from server.auth.context import current_auth
    from server.core.logging_config import request_id_var
    from server.identity.app.request_scope import request_scope
    from server.observability.genai import current_operation, request_identity
    from server.observability.run_context import ledger_run_for

    auth = current_auth()
    scope = request_scope()
    named_to_transport = request_identity()
    subject = str(getattr(auth, "subject", "") or "")
    # A transport traces a request that names no user under the token's subject. That is
    # `actor` here: a read made as no end user says so.
    traced_user = named(named_to_transport.get("user_id"))
    return store.Reader(
        org=str(input.org),
        operation=current_operation(),
        request_id=request_id_var.get() or "",
        # The run the op ledger and the exposure ledger file this request under, so
        # the three join on it: the request's own `run_id`, else the run bound to it.
        run_id=ledger_run_for(getattr(input, "run_id", None)),
        actor=subject,
        token_id=str(getattr(auth, "token_id", "") or ""),
        agent=reader(input) or named(named_to_transport.get("agent")) or "",
        user_id=(
            named(getattr(input, "user_id", None))
            or scope.user_id
            or (traced_user if traced_user != subject else None)
            or ""
        ),
        session_id=(
            named(getattr(input, "session_id", None))
            or scope.session_id
            or named(named_to_transport.get("session_id"))
            or ""
        ),
    )


# ------------------------------------------------- what each op's answer carried

# The search planes whose hit is a stored memory row; a chunk is a passage of one.
_ROW_SOURCES = frozenset({"fact", "anchor"})
_PASSAGE_SOURCE = "chunk"


def _field(hit: Any) -> Callable[[str], Any]:
    """A reader of a hit's fields, for a hit object and a wire hit dict alike."""
    return hit.get if isinstance(hit, dict) else lambda name: getattr(hit, name, None)


def _hit_item(hit: Any, namespace: str) -> Item | None:
    """The stored row a search hit is, at the version the hit carries (none when the hit
    carries none); a chunk hit is its parent row at version 0 (the read held the passage,
    not the row). None for a hit of another plane (a summary, a record, a computed row):
    it is no stored memory row."""
    get = _field(hit)
    source = str(get("source") or "fact")
    if source == _PASSAGE_SOURCE:
        if not get("parent_memory_key"):
            return None
        return Item(MEMORY, *hit_row(hit, namespace), 0)
    if source not in _ROW_SOURCES or not get("memory_key"):
        return None
    # The private version is the stored row the answer's text came from, when that is
    # not the hit's own: a tier row, a governed definition's shared copy, a whole body
    # read after the search.
    version = int(get("_row_version") or get("version") or 0)
    return Item(MEMORY, *hit_row(hit, namespace), version or None)


def _hit_items(hits: Iterable[Any], namespace: str) -> list[Item]:
    return [item for hit in hits if (item := _hit_item(hit, namespace)) is not None]


def _document_items(hits: Iterable[Any], namespace: str) -> list[Item]:
    """The document chunk each knowledge hit is, at the revision the hit carries."""
    items: list[Item] = []
    for hit in hits:
        get = _field(hit)
        uri, idx = get("source_uri"), get("chunk_idx")
        if uri:
            items.append(
                Item(
                    DOCUMENT,
                    str(get("namespace") or namespace),
                    str(uri),
                    int(get("revision") or 0),
                    -1 if idx is None else int(idx),
                )
            )
    return items


def search_items(input: Any, out: Any) -> list[Item]:
    """memory.search and memory.ask: the hits the answer returns."""
    return _hit_items(out.results, input.namespace)


def brief_items(input: Any, out: Any) -> list[Item]:
    """memory.brief: the hits its evidence was made from."""
    return _hit_items(out._evidence_hits, input.namespace)


def search_query_items(input: Any, out: Any) -> list[Item]:
    """search.query: the hits its memory and knowledge sections kept."""
    memory = [h for h in (out.memory or {}).get("results") or [] if isinstance(h, dict)]
    knowledge = [h for h in (out.knowledge or {}).get("results") or [] if isinstance(h, dict)]
    return _hit_items(memory, input.namespace) + _document_items(knowledge, input.namespace)


def knowledge_items(input: Any, out: Any) -> list[Item]:
    """knowledge.search: the chunks the answer returns."""
    return _document_items(out.results, input.namespace)


def memory_rows(keys_of: Callable[[Any, Any], Iterable[tuple[str, str]]]) -> ItemsOf:
    """The stored rows an answer names without a version, from the extractor that names
    them for the served-reads log (`served_reads`)."""

    def items(input: Any, out: Any) -> list[Item]:
        return [Item(MEMORY, namespace, key) for namespace, key in keys_of(input, out)]

    return items
