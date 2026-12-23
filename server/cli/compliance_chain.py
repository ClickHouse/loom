"""`loom compliance verify-chain`: check the audit checkpoint chain with database access.

For every checkpoint of the range it recounts both streams as the audit verifier does
(the audit rows, and the read receipts with their removal markers), checks the note under
the audit key's history and the links between checkpoints, of `checkpoint_hash` and of
the receipt chain, and recomputes each audit row's hash, which a rewrite that kept its
stored hash would otherwise pass. The first checkpoint after the range must follow the
range's last through both links and its note, so checkpoints deleted from the range's end
break its last window, and a range left with no checkpoint between two that do not follow
each other is one `chain` report over the range. It prints one state per window and never
a row count, digest, org, namespace or person. An unsigned window is `covered` once a
later checkpoint whose note verifies, and is trusted, chains over it through both links;
a window from the receipt stream's start that holds no receipt seal is `unsealed`, whose
receipts no seal protects.

With a governance journal store (`--journal`, on by default when one is configured) it
also verifies the journal from the range's anchor to its head and matches each window's
checkpoint rows against the journal's latest `audit.checkpoint` record of the window: a
second state per window (`audit_chain.JournalState`). A row waits for its record only
while the outbox holds that record, its kind and body the row's, under an id the journal
does not hold yet, committed where the drainer reads the outbox again. A record of a
window that has no row, committed after the rows were read, is left out until the next
run. A window sealed again is accepted when a `restore.reconciled` record lies between
its records whose note the audit key signed over its run, its earliest point and its end
(`audit_chain.mark_text`), the earlier record committed between that point and that end:
an unsigned one, which any writer of the outbox could hand it, excuses nothing. A note of
a key rotated for compromise whose record is past the key's last trusted seq, or not in
the journal yet, is a `signature` break and covers no window. With a store configured,
the run reads the journal's key history from the store once, after the rows and, with
the journal, after its head, and checks every note under it, and with the journal every
restore record and journal record to that head. `--no-journal` leaves out the journal,
the match and the compromise check; the audit key table's history, which a write to it
would change, is never read.

Exit codes: 0 every window verified, unsigned, covered or unsealed, and with the journal
each one matched, restored or pending; 1 a break, the first named on stderr, or a journal
that does not verify; 2 unreadable input (bad arguments, no database, a failed query, an
unreadable key history, which without a store is read only while a checkpoint it checks
carries a note, a journal store that cannot be read, holds no genesis yet or is not
configured, the last refused before the range is read).

`server.cli.app.main` routes `loom compliance verify-chain` here before the SDK's
commands, so the route holds if the SDK comes to name `compliance` too.
"""

from __future__ import annotations

import argparse
import json
import sys
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, get_args

from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient
from server.insights.domain import audit_chain as chain
from server.insights.domain.audit_checkpoints import Checkpoint, chain_breaks

if TYPE_CHECKING:
    from server.core.governance_journal_store import Head, JournalStore, KeyHistory, StoredRecord

# not a setting: a week of hourly windows checks in minutes
DEFAULT_DAYS: Final = 7
# not a setting: the windows read past the range for a signed checkpoint that covers an
# unsigned one in it
COVER_LOOKAHEAD: Final = 10_000
# not a setting: the audit rows read per page of the walk that recomputes their hashes
PAGE_ROWS: Final = 10_000
NEWEST_CHECKPOINT_NOTE: Final = (
    "Deleting the newest checkpoints is detectable only against an earlier report of this command."
)
# With the journal matched, a deleted checkpoint it holds is `ch_missing`.
JOURNAL_NEWEST_CHECKPOINT_NOTE: Final = (
    "Deleting the newest checkpoints the governance journal does not hold yet is detectable "
    "only against an earlier report of this command."
)
HELP: Final = "Check the audit checkpoint chain with database access (verify-chain)."
VERIFY_HELP: Final = (
    "Recount every audit checkpoint window of a range (the audit rows and the read "
    "receipts), check each signed note and link, and recompute every audit row's hash; "
    "one state per window, never a count or digest. Exit 0 when every window is verified, "
    "unsigned, covered or unsealed, 1 on a break, 2 when the chain cannot be read. With a "
    "governance journal store, each window's checkpoint is also matched against the "
    "journal's latest record of it."
)
JOURNAL_FLAG_HELP: Final = (
    "Match each window's checkpoint against the governance journal's latest record of it "
    "(default: on when a governance journal store is configured)"
)
_READS: Final = "reads the audit chain of every org"
CHECKPOINT_KIND: Final = "audit.checkpoint"
RESTORE_KIND: Final = "restore.reconciled"
QUERY_TAG: Final = "compliance.verify_chain"


class KeyHistoryUnreadable(RuntimeError):
    """The audit key's public history could not be read: no note can be checked."""


class JournalUnreadable(RuntimeError):
    """The governance journal could not be read, holds no genesis yet, or no store is
    configured."""


@dataclass(frozen=True)
class WindowReport:
    start: datetime
    end: datetime
    state: chain.WindowState | None  # None: no checkpoint row, only a journal record
    stream: str = ""
    lawful: tuple[str, ...] = ()
    journal: chain.JournalState | None = None  # None: the journal was not matched

    @property
    def broken(self) -> bool:
        return self.state in chain.BREAK_STATES

    @property
    def journal_broken(self) -> bool:
        return self.journal in chain.JOURNAL_BREAKS


@dataclass(frozen=True)
class Checked:
    """What one run found: its windows, and with the journal matched, the reason the
    journal does not verify ('' when it does)."""

    windows: list[WindowReport]
    journal_fault: str = ""
    journal: bool = False


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--from",
        dest="start",
        metavar="DATE",
        help=f"First window, a date (its 00:00Z) or an ISO time (default: --to less "
        f"{DEFAULT_DAYS} days)",
    )
    p.add_argument(
        "--to",
        dest="end",
        metavar="DATE",
        help="End of the range, a date (through its whole day) or an ISO time (default: now)",
    )
    p.add_argument("--all", action="store_true", help="Print every window, verified ones included")
    p.add_argument("--json", action="store_true", help="Print one JSON object")
    p.add_argument(
        "--journal", action=argparse.BooleanOptionalAction, default=None, help=JOURNAL_FLAG_HELP
    )
    p.set_defaults(func=_cmd_verify_chain)


def add_parser(sub: Any) -> None:
    """The server's `compliance` family: `verify-chain`. `loom --help` lists it with the
    SDK's line, which names both families' commands (`SHARED_FAMILIES`)."""
    from server.cli.login import SDK_COMMANDS

    p = sub.add_parser("compliance", help=SDK_COMMANDS["compliance"], description=HELP)
    family = p.add_subparsers(dest="subcommand", required=True, metavar="SUBCOMMAND")
    add_arguments(family.add_parser("verify-chain", help=VERIFY_HELP, description=VERIFY_HELP))


def main(argv: list[str]) -> int:
    """`loom compliance verify-chain <argv>`, run as `loom` runs a parsed command."""
    from server.cli.dispatch import run_parsed

    p = argparse.ArgumentParser(prog="loom compliance verify-chain", description=VERIFY_HELP)
    add_arguments(p)
    args = p.parse_args(argv)
    args.cmd, args.subcommand = "compliance", "verify-chain"
    return run_parsed(args)


def _bound(text: str, *, end: bool) -> datetime:
    """A date's 00:00Z (the next day's for an end, so the day is covered), or an ISO time
    (UTC when it names no zone), as naive UTC."""
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return to_naive_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    return datetime.combine(day + timedelta(days=1 if end else 0), datetime.min.time())


def resolve_range(start: str | None, end: str | None, now: datetime) -> tuple[datetime, datetime]:
    """The range the arguments name: `--to` defaults to `now`, `--from` to `DEFAULT_DAYS`
    before it. ValueError for text that is no date or time, or an empty range."""
    stop = _bound(end, end=True) if end else to_naive_utc(now).replace(microsecond=0)
    first = _bound(start, end=False) if start else stop - timedelta(days=DEFAULT_DAYS)
    if first >= stop:
        raise ValueError("--from must be before --to")
    return first, stop


async def _modified(checkpoints: Sequence[Checkpoint], ch: _CHClient) -> set[datetime]:
    """The starts of the windows holding an audit row whose content no longer matches its
    stored hash, over the range's span walked as the audit verifier walks it
    (`verify_pages`)."""
    from server.insights.store import audit as audit_repo
    from server.observability.audit import row_matches_hash

    starts = [cp.window_start for cp in checkpoints]
    span = (chain.epoch(starts[0]), chain.epoch(checkpoints[-1].window_end))
    out: set[datetime] = set()
    async for page, _ in audit_repo.verify_pages(span, rows=lambda: PAGE_ROWS, ch=ch):
        for row in page:
            if row_matches_hash(row):
                continue
            ts = to_naive_utc(row["ts"])
            i = bisect_right(starts, ts) - 1
            if i >= 0 and ts < checkpoints[i].window_end:
                out.add(starts[i])
    return out


async def _keys(
    checkpoints: Sequence[Checkpoint], history: Mapping[str, str] | None = None
) -> Mapping[str, str]:
    """`history`, the journal's key history a run read, when given. Else the audit key
    history, read only when one of `checkpoints` carries a note, as the audit verifier
    reads it, and no key otherwise; KeyHistoryUnreadable when it cannot be read."""
    from server.insights.app import audit_chain as chain_app

    if history is not None:
        return history
    if not any(cp.note for cp in checkpoints):
        return {}
    keys = await chain_app.public_keys()
    if keys is None:
        raise KeyHistoryUnreadable("the audit key history could not be read")
    return keys


def _follows(
    last: Checkpoint, nxt: Checkpoint, receipts_linked: bool, sig: chain.Signature
) -> bool:
    """Whether `nxt`, the first checkpoint after `last`, follows it: its
    `prev_checkpoint_hash` is `last`'s hash, its receipt chain links (`receipts_linked`)
    and its note, checked at the position after `last`'s (`sig`), is not bad, so a
    checkpoint deleted between them and the later links recomputed still fails the note.
    `sig` is the note's state before `_trusted`: distrust withdraws what a note vouches
    for, not what its position shows."""
    return nxt.prev_checkpoint_hash == last.checkpoint_hash and receipts_linked and sig != "bad"


# Whether a checkpoint's note, which verifies, is by a key rotated for compromise past its
# trust (`JournalRead.distrusted`).
Distrust = Callable[[Checkpoint], bool]


def _trusted(sig: chain.Signature, cp: Checkpoint, distrusted: Distrust | None) -> chain.Signature:
    """`sig`, or `bad` for a note that verifies by a key `distrusted` names past its trust:
    it vouches for no window."""
    return "bad" if sig == "ok" and distrusted is not None and distrusted(cp) else sig


async def _ahead_signatures(
    end: datetime,
    next_seq: int,
    keys: Mapping[str, str],
    ch: _CHClient,
    *,
    limit: int,
    history: Mapping[str, str] | None,
    distrusted: Distrust | None,
) -> tuple[list[Checkpoint], list[chain.Signature]]:
    """The checkpoints after the range up to the first one signed by a key trusted for it,
    at most `limit`, with their signature states before `_trusted`: the first one at
    least, when there is one. `keys` is empty when no checkpoint of the range carries a note and
    no `history` was given: the history is read here then, when one of these does."""
    from server.insights.app.audit_chain import signature
    from server.insights.store import audit as audit_repo

    ahead = await audit_repo.checkpoints_between(end, None, limit=limit, ch=ch)
    keys = keys or await _keys(ahead, history)
    sigs: list[chain.Signature] = []
    for cp, seq in zip(ahead, chain.positions(ahead, next_seq), strict=True):
        sigs.append(signature(cp, seq, keys))
        if _trusted(sigs[-1], cp, distrusted) == "ok":
            break
    return ahead[: len(sigs)], sigs


async def _across(
    start: datetime, end: datetime, ch: _CHClient, history: Mapping[str, str] | None
) -> list[WindowReport]:
    """A range that holds no checkpoint: no report, unless the first checkpoint after it
    does not follow the newest one before it, the range's checkpoints deleted: one `chain`
    report over the range."""
    from server.insights.app.audit_chain import signature
    from server.insights.store import audit as audit_repo

    before = await audit_repo.latest_checkpoints(1, before=start, ch=ch)
    after = await audit_repo.checkpoints_between(end, None, limit=1, ch=ch)
    if not before or not after:
        return []
    nxt = after[0]
    seq = await audit_repo.chain_position(nxt.window_start, ch=ch)
    tip = await audit_repo.receipts_chain_before(nxt.window_start, ch=ch)
    (linked,) = chain.receipt_links(after, tip)
    if _follows(before[0], nxt, linked, signature(nxt, seq, await _keys(after, history))):
        return []
    return [WindowReport(start, end, "chain")]


async def check(start: datetime, end: datetime, ch: _CHClient) -> list[WindowReport]:
    """One report per checkpoint whose window starts in [start, end), each note checked
    under `audit_signing`'s history; for a range that holds none, a `chain` report over
    it when the chain across it breaks (`_across`)."""
    from server.insights.store import audit as audit_repo

    checkpoints = await audit_repo.checkpoints_between(start, end, ch=ch)
    return await _check(checkpoints, start, end, ch, None)


async def _check(
    checkpoints: Sequence[Checkpoint],
    start: datetime,
    end: datetime,
    ch: _CHClient,
    history: Mapping[str, str] | None,
    distrusted: Distrust | None = None,
) -> list[WindowReport]:
    """One report per checkpoint of the range [start, end), each note checked under
    `history` (key id -> verifier key), `audit_signing`'s when None (`_keys`). A note
    `distrusted` names is a `signature` break, and covers no window (`_trusted`)."""
    from server.insights.app import audit_chain as chain_app
    from server.insights.store import audit as audit_repo
    from server.insights.store import audit_markers

    if not checkpoints:
        return await _across(start, end, ch, history)
    keys = await _keys(checkpoints, history)
    first_start = checkpoints[0].window_start
    before = await audit_repo.latest_checkpoints(1, before=first_start, ch=ch)
    receipts_before = await audit_repo.receipts_chain_before(first_start, ch=ch)
    receipts_from = await audit_markers.receipts_from(ch=ch)
    coverage = await audit_markers.expiry_coverage(ch=ch)
    first = await audit_repo.chain_position(first_start, ch=ch)
    receipts = await audit_markers.receipt_stats_many(checkpoints, ch=ch)
    recounted = await chain_app.recount(checkpoints, first, keys, coverage, receipts, ch=ch)
    sigs = [_trusted(r.signature, r.cp, distrusted) for r in recounted]
    # The first checkpoint after the range is always read, to check that it follows the
    # range's last; the lookahead runs on to a signed one only for an unsigned window.
    unsigned = any(r.verdict.state == "unsigned" for r in recounted)
    ahead, ahead_sigs = await _ahead_signatures(
        end,
        recounted[-1].seq + 1,
        keys,
        ch,
        limit=COVER_LOOKAHEAD if unsigned else 1,
        history=history,
        distrusted=distrusted,
    )
    every = [*checkpoints, *ahead]
    receipt_links = chain.receipt_links(every, receipts_before)
    vouched = [_trusted(s, cp, distrusted) for s, cp in zip(ahead_sigs, ahead, strict=True)]
    covered = chain.covered_by_signature(every, [*sigs, *vouched], receipt_links)
    n = len(checkpoints)
    links = {b["window_start"] for b in chain_breaks([*before, *checkpoints])}
    if ahead and not _follows(checkpoints[-1], ahead[0], receipt_links[n], ahead_sigs[0]):
        links.add(checkpoints[-1].window_start.isoformat())
    modified = await _modified(checkpoints, ch)
    out = []
    for r, sig, is_covered, receipts_linked in zip(
        recounted, sigs, covered[:n], receipt_links[:n], strict=True
    ):
        cp, verdict = r.cp, r.verdict
        found = [(b["kind"], b["stream"]) for b in verdict.breaks if b["kind"] != "signature"]
        if cp.window_start in modified:
            found.append(("modification", "audit"))
        if cp.window_start.isoformat() in links:
            found.append(("chain", ""))
        if not receipts_linked:
            found.append(("chain", "receipts"))
        if sig == "bad":
            found.append(("signature", "" if r.signature == "bad" else "compromised key"))
        if found:
            out.append(WindowReport(cp.window_start, cp.window_end, *found[0]))
            continue
        state: chain.WindowState = (
            "covered" if verdict.state == "unsigned" and is_covered else verdict.state
        )
        stream = ""
        if state != "unsigned" and _unsealed(cp, receipts_from):
            state, stream = "unsealed", "receipts"
        lawful = tuple(sorted(verdict.removals))
        out.append(WindowReport(cp.window_start, cp.window_end, state, stream, lawful))
    return out


def _unsealed(cp: Checkpoint, receipts_from: datetime | None) -> bool:
    """The window lies from the receipt stream's start but holds no receipt seal: it was
    sealed while an older build still served, or its receipts could not be read."""
    return receipts_from is not None and cp.window_start >= receipts_from and not cp.receipts_digest


# -- the governance journal ----------------------------------------------------------------


@contextmanager
def _store_reads() -> Iterator[None]:
    """A failure of the governance journal store's, raised as JournalUnreadable."""
    from server.core.errors import BackendUnavailableError

    try:
        yield
    except BackendUnavailableError as e:  # the store's, and the key history's
        raise JournalUnreadable(f"governance journal store: {e}") from e


@dataclass(frozen=True)
class Keys:
    """The journal's key history as a run reads it, once (`read_keys`): as the store
    states it, which the journal's records are verified under, and each key's verifier
    key, first seq and last trusted seq, which the notes and the restore records are
    checked under."""

    stated: KeyHistory
    vkeys: Mapping[str, str]
    since: Mapping[str, int | None]
    compromised: Mapping[str, int | None]

    def trusts(self, kid: str, seq: int) -> bool:
        """Whether `kid` may sign the record at journal seq `seq`: the history lists it
        from that seq or an earlier one, and does not mark it compromised before it."""
        return (
            kid in self.vkeys
            and (self.since.get(kid) or 1) <= seq
            and not chain.untrusted(kid, seq, self.compromised)
        )


async def read_keys(st: JournalStore) -> Keys:
    """The audit key history from the governance journal store, read past every cache.
    JournalUnreadable when the store cannot be read or holds no genesis yet: it is never
    read from the audit key table, which a write to it would change."""
    from server.insights.app import audit_signing

    with _store_reads():
        stated, entries = await audit_signing.journal_history(st)
    return Keys(
        stated,
        {e.kid: e.vkey for e in entries},
        {e.kid: e.from_seq for e in entries},
        {e.kid: e.compromised_after for e in entries},
    )


def _body(record: StoredRecord) -> dict[str, Any]:
    """A record's body as stored: no key either kind reads here is sealed, so the record
    is not opened."""
    body = json.loads(record.body).get("body")
    return body if isinstance(body, dict) else {}


def _parsed(text: Any) -> Any:
    """`text` as JSON; None for text that is not JSON."""
    with suppress(TypeError, ValueError):
        return json.loads(text)
    return None


def _epoch(value: Any) -> int:
    """An ISO time of a record's body as epoch seconds. ValueError or TypeError for any
    other value."""
    return chain.epoch(datetime.fromisoformat(str(value)))


def _printable(epoch: int) -> bool:
    """Whether a report can print `epoch`: a window only the journal holds is printed to
    its end."""
    try:
        chain.naive_time(epoch)
    except (OverflowError, OSError, ValueError):
        return False
    return True


def _checkpoint(record: StoredRecord) -> chain.JournalCheckpoint | None:
    """An `audit.checkpoint` record as one; None when its body names no window: a bound
    missing or not an integer, or an end not after its start or past what a report prints.
    Any writer of the outbox can hand the journal such a record."""
    found = chain.JournalCheckpoint(record.seq, _body(record), chain.epoch(record.committed_at))
    try:
        start, end = found.window_start, found.window_end
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return found if start < end and _printable(end) else None


def _mark(record: StoredRecord, keys: Keys) -> chain.RestoreMark | None:
    """A `restore.reconciled` record as a restore mark: its earliest point and its run's
    end, when its note is the audit key's over them and its run (`audit_chain.mark_text`),
    signed by a key the history trusts at its seq (`Keys.trusts`). None for any other
    record, which takes back no row."""
    from server.insights.app import audit_signing

    body = _body(record)
    try:
        earliest = min(_epoch(point[1]) for point in body["points"])
        ended = _epoch(body["reconciled_at"])
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    note, kid = str(body.get("note") or ""), str(body.get("key_id") or "")
    if not keys.trusts(kid, record.seq):
        return None
    text = chain.mark_text(str(body.get("run_id") or ""), earliest, ended)
    if chain.note_body(note) != text or not audit_signing.verifies(note, keys.vkeys[kid]):
        return None
    return chain.RestoreMark(record.seq, earliest, ended)


@dataclass
class JournalRead:
    """The journal as one run read it against the range's checkpoint rows (`read_journal`):
    the key history it was verified under; the rows by window start (epoch seconds); the
    windows a row of which has its record waiting for the drainer, and those the verifier
    has not handed yet (`_owed`); the checkpoint records of the range's windows in seq
    order; by window start, those and the records of later windows whose note a key
    rotated for compromise signed; the restore marks; and `fault`, why the journal does
    not verify ('' when it does)."""

    keys: Keys
    rows: dict[int, list[Checkpoint]]
    waiting: set[int]
    unhanded: set[int]
    checkpoints: list[chain.JournalCheckpoint] = field(default_factory=list)
    by_window: dict[int, list[chain.JournalCheckpoint]] = field(default_factory=dict)
    marks: list[chain.RestoreMark] = field(default_factory=list)
    fault: str = ""

    def distrusted(self, cp: Checkpoint) -> bool:
        """Whether `cp`'s note is by a key rotated for compromise and its own record, the
        one whose body is its row, is past the key's last trusted seq or was not read."""
        if self.keys.compromised.get(cp.key_id) is None:
            return False
        body = chain.checkpoint_body(cp)
        records = self.by_window.get(chain.epoch(cp.window_start), ())
        seq = next((r.seq for r in records if r.body == body), None)
        return chain.untrusted(cp.key_id, seq, self.keys.compromised)


async def _owed(
    st: JournalStore, rows: Mapping[int, Sequence[Checkpoint]], start: datetime, ch: Any
) -> tuple[list[tuple[int, datetime]], set[int]]:
    """The rows' own records in the outbox that the journal does not hold yet, each as its
    window and its outbox row's commit: an `audit.checkpoint` row under the row's record
    id, its body the row's. The outbox takes a row from any writer, so a row under that id
    of another kind or body, or one the journal holds, which the drainer drops, is no
    record of the row. Then the windows the verifier has not handed yet: those after its
    progress row's `journalled_through`, every one while it has handed none."""
    from server.core.store import governance_outbox
    from server.insights.domain import audit_verify as verify
    from server.insights.store import audit as audit_repo
    from server.insights.workers.audit_verifier import checkpoint_change

    if not rows:
        return [], set()
    subject = await audit_repo.latest_progress(verify.PROGRESS_EVENT, ch=ch)
    through = verify.decode(subject).journalled_through if subject is not None else None
    unhanded = {ws for ws in rows if through is None or ws > through}
    asked = {
        checkpoint_change(cp).record_id: (ws, chain.checkpoint_body(cp))
        for ws, cps in rows.items()
        for cp in cps
    }
    found = await governance_outbox.rows_by_id(
        start, datetime.now(UTC) + timedelta(days=1), list(asked), in_pg=_outbox_in_pg(), ch=ch
    )
    own = [
        (r["record_id"], r["committed_at"])
        for r in found
        if r["kind"] == CHECKPOINT_KIND and _parsed(r["body"]) == asked[r["record_id"]][1]
    ]
    with _store_reads():
        journalled = await st.holds([i for i, _ in own]) if own else set()
    return [(asked[i][0], at) for i, at in own if i not in journalled], unhanded


def _outbox_in_pg() -> bool:
    from server.core import governance_journal

    return governance_journal.outbox_store() == "postgres"


async def _outbox_now(ch: Any) -> datetime:
    """The outbox store's clock, which stamps each record's commit."""
    from server.core.store import governance_outbox

    return await governance_outbox.store_now(in_pg=_outbox_in_pg(), ch=ch)


async def _reach(head: Head | None, ch: Any) -> datetime:
    """The oldest outbox commit the drainer may still read again: its re-read floor from
    the journal head's commit (`governance_journal_drainer.reread_floor`). The drainer's
    watermark is at or after that commit, so its own floor is no earlier, and it
    appends an older row only once the row's day leaves the outbox, at least a week later.
    Such a row defers no match: a writer could otherwise keep a rewritten row `pending`
    with a backdated outbox row of the row's own record."""
    from server.workers import governance_journal_drainer as drainer

    if head is None or head.committed_at is None:
        return datetime.min.replace(tzinfo=UTC)
    return drainer.reread_floor(head.committed_at, await drainer.hold_back(ch))


async def read_journal(
    st: JournalStore,
    start: datetime,
    end: datetime,
    checkpoints: Sequence[Checkpoint],
    ch: Any,
    *,
    read_at: datetime,
) -> JournalRead:
    """The journal against `checkpoints`, the rows of the windows starting in [start, end),
    read once the outbox store's clock read `read_at`. First what each row is owed
    (`_owed`); then the journal's head, so every record the journal was asked about is at
    or before it; then the key history (`read_keys`), which lists the key of every record
    to that head; then the journal verified under it from the anchor of `start` to that
    head. A window's record is appended after the window starts, so after that anchor. A
    row's record waits only within the drainer's reach (`_reach`). A record of a window no
    row holds that was committed from `read_at` on is of a window sealed after the rows
    were read, and is left out. JournalUnreadable when the store cannot be read."""
    from server.core import governance_journal_store as journal_store

    rows: dict[int, list[Checkpoint]] = {}
    for cp in checkpoints:
        rows.setdefault(chain.epoch(cp.window_start), []).append(cp)
    queued, unhanded = await _owed(st, rows, start, ch)
    with _store_reads():
        head = await st.head()
    keys = await read_keys(st)
    reach = await _reach(head, ch)
    read = JournalRead(keys, rows, {ws for ws, at in queued if at >= reach}, unhanded)
    first, last = chain.epoch(start), chain.epoch(end)
    compromised = {kid for kid, after in keys.compromised.items() if after is not None}

    def keep(page: Sequence[StoredRecord]) -> None:
        for record in page:
            if record.kind == RESTORE_KIND:
                if (mark := _mark(record, keys)) is not None:
                    read.marks.append(mark)
                continue
            found = _checkpoint(record) if record.kind == CHECKPOINT_KIND else None
            if found is None or found.window_start < first:
                continue
            in_range = found.window_start < last
            if in_range and found.window_start not in rows and record.committed_at >= read_at:
                continue
            if in_range:
                read.checkpoints.append(found)
            if in_range or str(found.body.get("key_id")) in compromised:
                read.by_window.setdefault(found.window_start, []).append(found)

    with _store_reads():
        anchor = await journal_store.anchor_seq(st, start.replace(tzinfo=UTC))
        checked = await journal_store.verify_range(
            st, first=anchor, last=head.seq if head else 0, on_page=keep, history=keys.stated
        )
    if not checked.ok:
        read.fault = (
            f"governance journal record {checked.broken_record or '?'} (seq "
            f"{checked.broken_seq}) fails verification: {checked.reason}"
        )
    return read


def match(read: JournalRead, windows: Sequence[WindowReport]) -> Checked:
    """`windows`, made from `read.rows`, each with its window's journal state, and a report
    for each window the journal alone holds; with a journal that does not verify, `windows`
    unmatched and the fault."""
    if read.fault:
        return Checked(list(windows), read.fault, journal=True)
    bodies = {ws: [chain.checkpoint_body(cp) for cp in cps] for ws, cps in read.rows.items()}
    states = chain.journal_states(
        bodies, read.checkpoints, read.marks, waiting=read.waiting, unhanded=read.unhanded
    )
    # Each row of a window sealed twice takes the window's state; a `chain` report over a
    # range with no row takes none.
    out = [
        replace(w, journal=states[ws]) if (ws := chain.epoch(w.start)) in read.rows else w
        for w in windows
    ]
    end_of = {r.window_start: r.window_end for r in read.checkpoints}
    out += [
        WindowReport(chain.naive_time(ws), chain.naive_time(end_of[ws]), None, journal=state)
        for ws, state in states.items()
        if ws not in read.rows
    ]
    return Checked(sorted(out, key=lambda w: w.start), journal=True)


async def verify(start: datetime, end: datetime, ch: _CHClient, *, journal: bool) -> Checked:
    """The range checked (`_check`), and matched against the journal when `journal`
    (`read_journal`, `match`), where a note of a key rotated for compromise is judged at
    its own record's seq, and covers no window when it is past the key's trust. With a
    store configured, every note is checked under the journal's key history, read once,
    after the rows (`read_keys`), so it lists the key of every row's note, whether or not
    the journal is matched. JournalUnreadable for `journal` with no store configured,
    before the range is read."""
    from server.core import governance_journal_store as journal_store
    from server.core.ch import query_tag
    from server.insights.store import audit as audit_repo

    st = journal_store.open_store(read_only=True)
    if journal and st is None:
        raise JournalUnreadable("no governance journal store is configured")
    with query_tag(QUERY_TAG):
        if st is None:
            return Checked(await check(start, end, ch))
        if not journal:
            checkpoints = await audit_repo.checkpoints_between(start, end, ch=ch)
            keys = (await read_keys(st)).vkeys
            return Checked(await _check(checkpoints, start, end, ch, keys))
        read_at = await _outbox_now(ch)
        checkpoints = await audit_repo.checkpoints_between(start, end, ch=ch)
        read = await read_journal(st, start, end, checkpoints, ch, read_at=read_at)
        distrusted = None if read.fault else read.distrusted
        windows = await _check(checkpoints, start, end, ch, read.keys.vkeys, distrusted)
        return match(read, windows)


# -- the report ----------------------------------------------------------------------------


def _iso(t: datetime) -> str:
    return t.replace(tzinfo=None).isoformat() + "Z"


def _line(w: WindowReport) -> str:
    detail = w.stream or ", ".join(w.lawful)
    line = f"{_iso(w.start)}..{_iso(w.end)} {w.state or '-'}" + (f" ({detail})" if detail else "")
    return line + (f" journal={w.journal}" if w.journal else "")


def _tally(windows: Sequence[WindowReport]) -> dict[str, int]:
    counts = Counter(w.state for w in windows)
    return {s: counts[s] for s in get_args(chain.WindowState) if counts[s]}


def _journal_tally(windows: Sequence[WindowReport]) -> dict[str, int]:
    counts = Counter(w.journal for w in windows)
    return {s: counts[s] for s in get_args(chain.JournalState) if counts[s]}


def _shown(w: WindowReport, show_all: bool) -> bool:
    return show_all or w.state != "verified" or w.journal not in (None, "matched", "restored")


def render(
    start: datetime,
    end: datetime,
    windows: Sequence[WindowReport],
    *,
    show_all: bool,
    as_json: bool,
    journal: bool = False,
    journal_fault: str = "",
) -> str:
    """The report: the range, the windows (only those not verified or whose journal state
    is neither matched nor restored, unless `show_all`), the tally of every window, with
    the journal's when `journal`, and the newest-checkpoint note, which with the journal
    covers only the checkpoints it does not hold yet. `--json` names why a journal read
    matched no window (`journal_fault`), null once it matched; the text report leaves that
    to stderr."""
    shown = [w for w in windows if _shown(w, show_all)]
    tally: dict[str, Any] = dict(_tally(windows))
    first = next((w for w in windows if w.broken), None)
    note = JOURNAL_NEWEST_CHECKPOINT_NOTE if journal else NEWEST_CHECKPOINT_NOTE
    if as_json:
        if journal:
            tally["journal"] = _journal_tally(windows)
        return json.dumps(
            {
                "from": _iso(start),
                "to": _iso(end),
                "windows": [
                    {
                        "start": _iso(w.start),
                        "end": _iso(w.end),
                        "state": w.state,
                        "stream": w.stream,
                        "lawful": list(w.lawful),
                        **({"journal": w.journal} if journal else {}),
                    }
                    for w in shown
                ],
                "tally": tally,
                "first_break": None
                if first is None
                else {"start": _iso(first.start), "state": first.state, "stream": first.stream},
                **({"journal_fault": journal_fault or None} if journal or journal_fault else {}),
                "newest_checkpoint_note": note,
            }
        )
    clauses = [", ".join(f"{n} {s}" for s, n in tally.items())]
    if journal:
        matched = ", ".join(f"{n} {s}" for s, n in _journal_tally(windows).items())
        clauses.append(f"journal: {matched or 'no records'}")
    counts = "; ".join(c for c in clauses if c)
    return "\n".join(
        [
            f"Checked {_iso(start)}..{_iso(end)}",
            *(_line(w) for w in shown),
            f"{len(windows)} window{'' if len(windows) == 1 else 's'}"
            + (f": {counts}" if counts else ""),
            note,
        ]
    )


def _cmd_verify_chain(args: argparse.Namespace) -> int:
    from server.cli._ch import reads, run_connected
    from server.core import governance_journal_store as journal_store

    try:
        start, end = resolve_range(args.start, args.end, datetime.now(UTC))
    except ValueError as e:
        print(f"  ✗ {e}", file=sys.stderr)
        return 2
    journal = bool(journal_store.configured()) if args.journal is None else args.journal
    try:
        checked = run_connected(
            lambda ch: verify(start, end, ch, journal=journal), org_free=reads(_READS)
        )
    except (Exception, SystemExit) as e:  # noqa: BLE001 — an unread chain is exit 2, never a verdict
        print(
            f"  ✗ the audit chain could not be read: {str(e) or type(e).__name__}", file=sys.stderr
        )
        return 2
    windows, matched = checked.windows, checked.journal and not checked.journal_fault
    print(
        render(
            start,
            end,
            windows,
            show_all=args.all,
            as_json=args.json,
            journal=matched,
            journal_fault=checked.journal_fault,
        )
    )
    if checked.journal_fault:
        print(f"  ✗ {checked.journal_fault}: no window was matched", file=sys.stderr)
    first = next((w for w in windows if w.broken), None)
    first_journal = next((w for w in windows if w.journal_broken), None)
    if first is not None:
        print(f"  ✗ first break: {_line(first)}", file=sys.stderr)
    if first_journal is not None:
        print(f"  ✗ first journal break: {_line(first_journal)}", file=sys.stderr)
    broken = first is not None or first_journal is not None or checked.journal_fault
    return 1 if broken else 0
