"""The audit checkpoint chain's second stream, its removal markers and its signed notes.

A checkpoint (`audit_checkpoints`) seals a closed window of the audit log. It also seals
the window's read receipts, both receipt tables, as a count and a digest over record
hashes, and the hashes of the removed receipts' markers present at seal time: every
receipt delete writes one marker per receipt it removes, before the delete (`erased` for an
erasure, `revoked` for a revocation purge), so the set a recount reads is the set the
seal read. The verifier writes an expired marker per stream one day before retention
drops a window's records; a window ending at or before it is covered, and a recount there
reads fewer records as lawful. Once every live process runs `AUDIT_CHAIN_MIGRATION` and
the audit key is loaded, each checkpoint carries a signed note over its fields and its
position in the chain. `checkpoint_hash`, which the previous build computes too, chains
the audit fields of every earlier window; the receipt chain (`receipts_chain`) chains the
receipt seals the same way, so a note vouches for both streams of every window before it.

Pure helpers: the record hash and the receipt seal's digest (their SQL mirrors), the note
text, how a recount is classified and how a recount is split into statements. Statements
live in `server/insights/store/audit_markers.py` and `server/insights/store/audit.py`, the
removed receipts' marker insert in `server/erasure/store/removal_markers.py`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal

from server.core.datetimes import as_aware_utc, to_naive_utc
from server.insights.domain.audit_checkpoints import EMPTY_DIGEST, Checkpoint, recomputes

AUDIT_CHAIN_MIGRATION: Final = 355
# Both receipt stores, which the chain seals and every receipt delete takes from, and the
# removal markers' table. Literals: neither the erasure nor the insights store may import
# the memory store; a unit test ties them to `read_receipts.TABLE` and `PRIVATE_TABLE`.
RECEIPT_TABLES: Final = ("loom.read_receipts", "loom.read_receipts_private")
MARKERS: Final = "loom.audit_removal_markers"
# Every column both receipt tables hold, in this order (a unit test compares the tuple to
# both tables in schemas/schema.sql). The record hash leaves out a field holding its type's
# zero value ('', 0, [], the zero UUID), so a column added to both tables, and here, with
# that value as its default keeps every stored receipt's hash and every sealed digest (a
# unit test holds the other columns to the defaults they have). Builds that do and do not
# list a column hash a row holding another value apart: none is written until every live
# process lists it.
RECEIPT_COLUMNS: Final = (
    "receipt_id",
    "ts",
    "org",
    "namespace",
    "kind",
    "item_key",
    "version",
    "content_sha256",
    "doc_version",
    "chunk_idx",
    "operation",
    "request_id",
    "run_id",
    "actor",
    "token_id",
    "agent",
    "user_id",
    "session_id",
    "consumer",
    "as_of_ns",
    "bot",
    "person",
    "audience",
    "source_id",
    "leg",
    "credential_mode",
    "op_digest",
    "rows",
    "bytes",
)
# A column's text in the hash, where `toString` alone is not it: `ts` as Unix seconds,
# never in the server's time zone, and each audience entry length-prefixed as the whole
# value is. Every other column is `toString(col)`: a number in decimal, a string as stored.
_AS_TEXT: Final = {
    "ts": "toString(toUnixTimestamp(ts))",
    "audience": "arrayStringConcat(arrayMap(a -> concat(toString(length(a)), ':', a), audience))",
}
# The text of a column's zero value where it is not '' (a string's, an empty list's).
_ZERO_TEXT: Final = {
    "receipt_id": "00000000-0000-0000-0000-000000000000",
    **dict.fromkeys(
        ("ts", "version", "doc_version", "chunk_idx", "as_of_ns", "rows", "bytes"), "0"
    ),
}


def _hash_sql() -> str:
    fields = []
    for column in RECEIPT_COLUMNS:
        value = _AS_TEXT.get(column, f"toString({column})")
        zero = _ZERO_TEXT.get(column, "")
        fields.append(
            f"if({value} = '{zero}', '', "
            f"concat('{column}:', toString(length({value})), ':', {value}))"
        )
    return f"lower(hex(SHA256(concat({', '.join(fields)}))))"


# A receipt's record hash in ClickHouse: SHA-256 over each field that does not hold its zero
# value, as its name, its text's byte length and its text, so no value can move a field
# boundary and a field left out cannot be mistaken for another. `receipt_hash` is its mirror.
RECEIPT_HASH_SQL: Final = _hash_sql()
# When the receipt stream starts: the time the ledger recorded this migration, NULL until it
# is applied. The latest row, the one a merge of the ledger keeps should the file ever be
# recorded twice. No window before it is receipt-sealed and no marker is written for it. A
# baseline that replaces the file must make this read the baseline's row as well
# (`tests/unit/test_schema_baseline.py` fails on one until then).
RECEIPTS_FROM_SQL: Final = (
    "SELECT maxOrNull(applied_at) AS applied_at FROM loom._migrations "
    f"WHERE startsWith(filename, '{AUDIT_CHAIN_MIGRATION:03d}_')"
)
# not a setting: the records one grouped statement holds in memory, 0.5 to 1 GiB at the
# bound by thread count: a receipt window's record hashes, past which a window is read one
# hash bucket at a time, and a run of audit windows' row hashes (`audit.window_stats_many`,
# gathered whole for the digest), past which a window is recounted alone
ONE_PASS_MAX: Final = 2_000_000
# not a setting: the receipt runs (`runs`) one verifier pass recounts, the newest first, so
# its recount reads a merged month once a run, 16 times for a run of one window sealed past
# ONE_PASS_MAX (read by hash bucket). Contiguous windows are all recounted while they hold
# at most twice ONE_PASS_MAX, since each two neighbouring runs hold more than it;
# `loom compliance verify-chain` recounts the rest
RECOUNT_MAX_RUNS: Final = 4
# not a setting: an expired marker is written this long before retention may drop the
# window's first part, so coverage always precedes the drop
EXPIRY_LEAD: Final = timedelta(days=1)
# not a setting: the TTL of a removed receipt's marker outlives the longest receipt
# retention the setting accepts by this much, past the expired marker that covers its
# window; the verifier drops it sooner, once that marker is written
# (`audit_markers.drop_covered_removed`)
REMOVED_KEEP_MARGIN: Final = timedelta(days=2)
# The hash buckets a receipt digest is built from: a record's bucket is its hash's first
# hex digit.
BUCKETS: Final = "0123456789abcdef"
STREAMS: Final = ("audit", "receipts")
NOTE_HEADER: Final = "loom-audit-checkpoint/v1"
MARK_HEADER: Final = "loom-restore-reconciled/v1"

Signature = Literal["ok", "bad", "none", "unchecked"]
WindowState = Literal[
    "verified",
    "unsigned",
    "covered",
    "unsealed",
    "deletion",
    "modification",
    "late_insert",
    "chain",
    "signature",
]
# The reasons of a removed receipt's marker, each written before its delete with the
# receipt's time and hash: `erased` by an erasure, under the erasure's id, and by an org's
# deletion, with an empty removal id; `revoked` by the purge of a rolling source whose
# credential was revoked, under the source's id and the time the revocation was learned.
# The seal and the recount read the hashes of both with the live receipts as one set.
# `expired` is the verifier's coverage.
RemovedReason = Literal["erased", "revoked"]
REMOVED_REASONS: Final[tuple[RemovedReason, ...]] = ("erased", "revoked")
REMOVED_SQL: Final = (
    "stream = 'receipts' AND reason IN (" + ", ".join(f"'{r}'" for r in REMOVED_REASONS) + ")"
)
Removal = Literal["erased", "revoked", "expired"]
# Writes the markers of the receipts of a table that a delete of a WHERE clause under its
# parameters takes, through the client the delete runs on (table, where, params, client),
# and raises unless every one is written: a receipt delete outside an erasure takes one and
# runs it before each statement (`server/erasure/app/receipt_markers.py`).
MarkRemoved = Callable[[str, str, dict[str, Any], Any], Awaitable[None]]
BREAK_STATES: Final = frozenset({"deletion", "modification", "late_insert", "chain", "signature"})


def stream_start(row: Mapping[str, Any] | None) -> datetime | None:
    """When the receipt stream starts, from the row `RECEIPTS_FROM_SQL` answers: None when
    the ledger holds no row for the migration."""
    at = (row or {}).get("applied_at")
    return to_naive_utc(at) if isinstance(at, datetime) else None


def epoch(ts: datetime) -> int:
    """Unix seconds of `ts`, a naive one read as UTC."""
    return int(as_aware_utc(ts).timestamp())


def naive_time(seconds: int) -> datetime:
    """Unix seconds as the naive UTC time a checkpoint row holds: `epoch`'s inverse."""
    return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None)


def _text(column: str, value: Any) -> str:
    if column == "ts":
        return str(value if isinstance(value, int) else epoch(value))
    if column == "audience":
        return "".join(f"{len(a.encode())}:{a}" for a in value)
    return str(value)


def receipt_hash(row: Mapping[str, Any]) -> str:
    """The Python mirror of `RECEIPT_HASH_SQL` over a receipt row (`RECEIPT_COLUMNS`)."""
    data = bytearray()
    for column in RECEIPT_COLUMNS:
        text = _text(column, row[column])
        if text != _ZERO_TEXT.get(column, ""):
            value = text.encode()
            data += b"%s:%d:%s" % (column.encode(), len(value), value)
    return hashlib.sha256(data).hexdigest()


def receipts_digest(bucket_digests: Mapping[str, str]) -> str:
    """A window's receipt digest from its buckets' digests (`EMPTY_DIGEST` for a bucket
    with no record): SHA-256 over one `<bucket>:<digest>` line per bucket, in order."""
    text = "".join(f"{b}:{bucket_digests.get(b, EMPTY_DIGEST)}\n" for b in BUCKETS)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class ReceiptObs:
    """A window's receipt stream as read: the distinct record hashes of both tables and of
    the removed receipts' markers there, their digest, how many are markers alone, and the
    reasons the window's markers give."""

    count: int
    digest: str
    removed_seen: int = 0
    reasons: frozenset[RemovedReason] = frozenset()


def receipt_obs(buckets: Iterable[tuple[str, int, int, str, Iterable[str]]]) -> ReceiptObs:
    """A window's figures from its bucket rows (bucket, records, live records, digest, the
    reasons of its markers)."""
    n = live = 0
    digests: dict[str, str] = {}
    reasons: set[RemovedReason] = set()
    for bucket, records, live_records, digest, marked in buckets:
        n += int(records)
        live += int(live_records)
        digests[bucket] = digest
        reasons.update(r for r in REMOVED_REASONS if r in marked)
    return ReceiptObs(n, receipts_digest(digests), n - live, frozenset(reasons))


def seal_bucketed(expected: int | None) -> bool:
    """Whether a window is sealed one hash bucket at a time: a window's count is known only
    once read, so the newest receipt seal before it stands in (`expected`), and with none
    to go by the window is read by bucket."""
    return expected is None or expected > ONE_PASS_MAX


def runs(
    windows: Sequence[Checkpoint], bound: int, size: Callable[[Checkpoint], int]
) -> list[list[Checkpoint]]:
    """`windows` (sorted) split into runs of contiguous windows whose sealed record counts
    (`size`) sum to at most `bound`; a window sealed past `bound` is a run of its own. One
    statement recounts a run, so each record is read once a pass."""
    out: list[list[Checkpoint]] = []
    total = 0
    for cp in windows:
        last = out[-1] if out else None
        n = size(cp)
        if last is not None and last[-1].window_end == cp.window_start and total + n <= bound:
            last.append(cp)
            total += n
        else:
            out.append([cp])
            total = n
    return out


def receipts_chain(prev: str, cp: Checkpoint) -> str:
    """The receipt chain at `cp`: SHA-256 over the newest receipt chain before it (`prev`,
    '' for none), its window and its receipt seal, as `checkpoint_hash` chains the audit
    fields. A note signs it, so the note vouches for the receipt seal of every earlier
    window."""
    text = f"{prev}\n{epoch(cp.window_start)}\n{cp.receipt_count}\n{cp.receipts_digest or '-'}\n"
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def receipt_links(chain: Sequence[Checkpoint], before: str) -> list[bool]:
    """For each checkpoint of `chain` (in order), whether its receipt chain is the one its
    receipt seal and the newest receipt chain before it give, `before` being the newest
    one before the first. A checkpoint the previous build sealed holds none, and no
    receipt seal: the chain goes on past it, so blanking a checkpoint's receipt chain
    breaks the next link."""
    out: list[bool] = []
    prev = before
    for cp in chain:
        if not cp.receipts_chain:
            out.append(not cp.receipts_digest)
            continue
        out.append(cp.receipts_chain == receipts_chain(prev, cp))
        prev = cp.receipts_chain
    return out


def receipts_chain_tip(chain: Sequence[Checkpoint], before: str) -> str:
    """The newest receipt chain of `chain`, else `before`: the one the next window's
    chains to."""
    return next((cp.receipts_chain for cp in reversed(chain) if cp.receipts_chain), before)


def note_text(cp: Checkpoint, seq: int) -> str:
    """The text a checkpoint's note signs: the window, its 1-based position in the chain,
    the checkpoint hash (which chains every earlier window's audit fields), the receipt
    seal and the receipt chain (which chains every earlier window's receipt seal). A field
    with no value reads `-`, so the text holds no blank line, which would end it for a
    reader that splits a note at its first blank line."""
    return (
        f"{NOTE_HEADER}\n{epoch(cp.window_start)}\n{epoch(cp.window_end)}\n{seq}\n"
        f"{cp.checkpoint_hash}\n{cp.receipt_count}\n{cp.receipts_digest or '-'}\n"
        f"{cp.receipts_chain or '-'}\n"
    )


def note_body(note: str) -> str:
    """The text of a signed note: everything before its last blank line, with the final
    newline, the text `audit_keys.verify_note` checks the signatures over; '' for a note
    with no blank line."""
    text, blank, _ = note.rpartition("\n\n")
    return text + "\n" if blank else ""


def positions(chain: Sequence[Checkpoint], first: int) -> list[int]:
    """Each checkpoint's position in the chain (`note_text`'s `seq`), the first one's
    being `first`: a window sealed twice holds one position."""
    out: list[int] = []
    seq, prev = first - 1, None
    for cp in chain:
        if cp.window_start != prev:
            seq, prev = seq + 1, cp.window_start
        out.append(seq)
    return out


def covered_by_signature(
    chain: Sequence[Checkpoint], signatures: Sequence[Signature], links: Sequence[bool]
) -> list[bool]:
    """For each checkpoint of `chain` (in order), whether a later signed one ('ok') vouches
    for every field it sealed: each link from this one to it holds, of `checkpoint_hash`
    and of the receipt chain (`links`, from `receipt_links`)."""
    out = [False] * len(chain)
    reachable = bool(chain) and signatures[-1] == "ok"  # from the next checkpoint on
    for i in range(len(chain) - 2, -1, -1):
        nxt = chain[i + 1]
        out[i] = (
            reachable
            and links[i]
            and links[i + 1]
            and nxt.prev_checkpoint_hash == chain[i].checkpoint_hash
            and recomputes(nxt)
        )
        reachable = signatures[i] == "ok" or out[i]
    return out


def expiry_due(through: datetime | None, latest: datetime | None, window_seconds: int) -> bool:
    """Whether a stream's expired marker advances to `through`: at least a window past
    the newest one written, so a pass writes at most one row per stream."""
    if through is None:
        return False
    return latest is None or through >= latest + timedelta(seconds=window_seconds)


def is_covered(window_end: datetime, through: datetime | None) -> bool:
    """Whether a window lies inside its stream's expiry coverage."""
    return through is not None and window_end <= through


@dataclass(frozen=True)
class Verdict:
    """What a recount says about one window. `state` is `verified`, `unsigned` or the
    first break's kind; `removals` the lawful removals seen; `breaks` one entry per break
    ({"window_start", "kind", "stream"}, with the counts of a stream break)."""

    state: WindowState
    removals: frozenset[Removal]
    breaks: tuple[dict[str, Any], ...]


def _stream_break(
    sealed: tuple[int, str], observed: tuple[int, str], covered: bool
) -> tuple[str | None, bool]:
    """(break kind or None, expired) of one stream: more records than sealed is a late
    insert; fewer a deletion, or lawful once retention covers the window; the same count
    with another digest a modification."""
    (sealed_n, sealed_d), (n, digest) = sealed, observed
    if n > sealed_n:
        return "late_insert", False
    if n < sealed_n:
        return (None, True) if covered else ("deletion", False)
    if (digest or EMPTY_DIGEST) != sealed_d:
        return "modification", False
    return None, False


def classify_window(
    cp: Checkpoint,
    audit_obs: tuple[int, str],
    rcpt_obs: ReceiptObs | None,
    coverage: Mapping[str, datetime | None],
    signature: Signature,
) -> Verdict:
    """Classify a recounted window: each stream against its seal (the receipt stream only
    when it was sealed and read), then its note. Outside expiry coverage the audit stream
    is classified on its count and digest alone, as the previous build classifies it, so
    builds that recount one window agree. `unchecked` (the key history unreadable) leaves
    the window `verified`."""
    ws = cp.window_start.isoformat()
    breaks: list[dict[str, Any]] = []
    removals: set[Removal] = set()
    streams: list[tuple[str, tuple[int, str], tuple[int, str]]] = [
        ("audit", (cp.row_count, cp.rows_digest), audit_obs)
    ]
    if cp.receipts_digest and rcpt_obs is not None:
        observed = (rcpt_obs.count, rcpt_obs.digest)
        streams.append(("receipts", (cp.receipt_count, cp.receipts_digest), observed))
        if rcpt_obs.removed_seen > 0:
            # A record present as a marker alone: the reasons the window's markers give.
            removals.update(rcpt_obs.reasons)
    for stream, sealed, observed in streams:
        covered = is_covered(cp.window_end, coverage.get(stream))
        kind, expired = _stream_break(sealed, observed, covered)
        if expired:
            removals.add("expired")
        if kind is not None:
            breaks.append(
                {
                    "window_start": ws,
                    "kind": kind,
                    "stream": stream,
                    "sealed_count": sealed[0],
                    "observed_count": observed[0],
                }
            )
    if signature == "bad":
        breaks.append({"window_start": ws, "kind": "signature", "stream": ""})
    state: WindowState = (
        breaks[0]["kind"] if breaks else "unsigned" if signature == "none" else "verified"
    )
    return Verdict(state, frozenset(removals), tuple(breaks))


# -- the checkpoints in the governance journal ----------------------------------------------

# A window's state against the governance journal's `audit.checkpoint` records, apart from
# its recount's (`WindowState`); docs/operations/backup-and-recovery.md has the full rules.
JournalState = Literal[
    "matched",  # the row is the journal's one record of the window
    "restored",  # each later record follows a restore that took back the row before it
    "pending",  # the journal is still owed the row's record, or a restore took the row back
    "journal_missing",  # the verifier handed the row, and the journal holds no record of it
    "journal_mismatch",  # a row is no record, or an earlier one with no restore after the latest
    "journal_rewrite",  # two records of the window with no restore between them
    "ch_missing",  # a record with no row, and no restore took the row back
]
JOURNAL_BREAKS: Final = frozenset(
    {"journal_missing", "journal_mismatch", "journal_rewrite", "ch_missing"}
)


def checkpoint_body(cp: Checkpoint) -> dict[str, Any]:
    """The body of a checkpoint's `audit.checkpoint` governance record: its row as sealed,
    the window as epoch seconds."""
    return {
        "window_start": epoch(cp.window_start),
        "window_end": epoch(cp.window_end),
        "row_count": cp.row_count,
        "rows_digest": cp.rows_digest,
        "prev_checkpoint_hash": cp.prev_checkpoint_hash,
        "checkpoint_hash": cp.checkpoint_hash,
        "receipt_count": cp.receipt_count,
        "receipts_digest": cp.receipts_digest,
        "note": cp.note,
        "key_id": cp.key_id,
        "receipts_chain": cp.receipts_chain,
    }


@dataclass(frozen=True)
class JournalCheckpoint:
    """An `audit.checkpoint` record: its journal seq, its body (`checkpoint_body`) and its
    commit, as epoch seconds. Its row was inserted before its commit, since the verifier
    hands the outbox a checkpoint once the table holds it."""

    seq: int
    body: Mapping[str, Any]
    committed_at: int

    @property
    def window_start(self) -> int:
        return int(self.body["window_start"])

    @property
    def window_end(self) -> int:
        return int(self.body["window_end"])


def mark_text(run_id: str, earliest_point: int, reconciled_at: int) -> str:
    """The text a `restore.reconciled` record's note signs: its run, the earliest restore
    point it names and when the run ended, as epoch seconds. The audit key signs it, so a
    record no reconcile run wrote is no restore, and a copy of a run's record takes back
    no row that run's own did not."""
    return f"{MARK_HEADER}\n{run_id}\n{earliest_point}\n{reconciled_at}\n"


@dataclass(frozen=True)
class RestoreMark:
    """A `restore.reconciled` record whose note the audit key signed (`mark_text`): its
    journal seq, the earliest restore point it names and when its run ended, as epoch
    seconds."""

    seq: int
    earliest_point: int
    reconciled_at: int


def _marked(record: JournalCheckpoint, before: int | None, marks: Sequence[RestoreMark]) -> bool:
    """Whether the journal records, after `record` and before seq `before` (None: its
    head), a restore that may have taken back `record`'s row: to a point before the
    record's commit, which follows the row's insert, by a run that ended after it. Whole
    seconds, so a point or an end in the commit's own second counts."""
    return any(
        m.earliest_point <= record.committed_at <= m.reconciled_at
        and record.seq < m.seq
        and (before is None or m.seq < before)
        for m in marks
    )


def journal_state(
    rows: Sequence[Mapping[str, Any]],
    records: Sequence[JournalCheckpoint],
    marks: Sequence[RestoreMark],
    *,
    waiting: bool,
    unhanded: bool,
) -> JournalState:
    """One window's journal state from its rows in the table (`checkpoint_body` each), its
    records in seq order, the journal's restore marks, whether the record of a row the
    journal does not hold waits in the outbox (`waiting`), and whether the verifier has
    not handed the window yet (`unhanded`). Such a row is `pending` while its record
    waits. Unhanded, it is `pending` too while the journal holds no record of the window,
    and otherwise only after a restore that took the latest record's row back, the one
    case the verifier seals a window again: its progress row is ClickHouse's, so a
    rewrite of that row never defers the match with a record the journal holds."""
    bodies = [dict(r.body) for r in records]
    unrecorded = [row for row in rows if dict(row) not in bodies]
    for old, new in zip(records, records[1:], strict=False):
        if not _marked(old, new.seq, marks):
            return "journal_rewrite"
    if not records:
        return "pending" if waiting or unhanded else "journal_missing"
    # A restore after the latest record may have taken its row back: with no row the
    # verifier seals the window again, and a row of an earlier record is one the restore
    # brought back, which the verifier keeps.
    taken = _marked(records[-1], None, marks)
    if unrecorded and (waiting or (taken and unhanded)):
        return "pending"
    if not rows:
        return "pending" if taken else "ch_missing"
    if unrecorded:
        return "journal_mismatch"
    if bodies[-1] in [dict(row) for row in rows]:
        return "restored" if len(records) > 1 else "matched"
    return "restored" if taken else "journal_mismatch"


def journal_states(
    rows: Mapping[int, Sequence[Mapping[str, Any]]],
    records: Sequence[JournalCheckpoint],
    marks: Sequence[RestoreMark],
    *,
    waiting: Collection[int] = (),
    unhanded: Collection[int] = (),
) -> dict[int, JournalState]:
    """The journal state of every window either side holds, by window start (epoch
    seconds): `rows` the table's rows of each window, `records` the journal's checkpoint
    records in seq order, `waiting` the windows a row of which has its record in the
    outbox, `unhanded` those the verifier has not handed yet (`journal_state`)."""
    by_window: dict[int, list[JournalCheckpoint]] = {}
    for record in records:
        by_window.setdefault(record.window_start, []).append(record)
    return {
        ws: journal_state(
            rows.get(ws, ()),
            by_window.get(ws, []),
            marks,
            waiting=ws in waiting,
            unhanded=ws in unhanded,
        )
        for ws in sorted(rows.keys() | by_window.keys())
    }


def untrusted(key_id: str, seq: int | None, compromised: Mapping[str, int | None]) -> bool:
    """Whether a note signed by `key_id` whose journal record is at `seq` (None: none) is
    past the last record its key is trusted for: a key rotated for compromise is trusted
    up to its `compromised_after` seq alone."""
    after = compromised.get(key_id)
    return after is not None and (seq is None or seq > after)
