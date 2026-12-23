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
later signed checkpoint chains over it through both links; a window from the receipt
stream's start that holds no receipt seal is `unsealed`, whose receipts no seal protects.

Exit codes: 0 every window verified, unsigned, covered or unsealed; 1 a break, the first
named on stderr; 2 unreadable input (bad arguments, no database, a failed query, an
unreadable key history while a checkpoint it checks carries a note).

`server.cli.app.main` routes `loom compliance verify-chain` here before the SDK's
commands, so the route holds if the SDK comes to name `compliance` too.
"""

from __future__ import annotations

import argparse
import json
import sys
from bisect import bisect_right
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, get_args

from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient
from server.insights.domain import audit_chain as chain
from server.insights.domain.audit_checkpoints import Checkpoint, chain_breaks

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
HELP: Final = "Check the audit checkpoint chain with database access (verify-chain)."
VERIFY_HELP: Final = (
    "Recount every audit checkpoint window of a range (the audit rows and the read "
    "receipts), check each signed note and link, and recompute every audit row's hash; "
    "one state per window, never a count or digest. Exit 0 when every window is verified, "
    "unsigned, covered or unsealed, 1 on a break, 2 when the chain cannot be read."
)
_READS: Final = "reads the audit chain of every org"


class KeyHistoryUnreadable(RuntimeError):
    """The audit key's public history could not be read: no note can be checked."""


@dataclass(frozen=True)
class WindowReport:
    start: datetime
    end: datetime
    state: chain.WindowState
    stream: str = ""
    lawful: tuple[str, ...] = ()

    @property
    def broken(self) -> bool:
        return self.state in chain.BREAK_STATES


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


async def _keys(checkpoints: Sequence[Checkpoint]) -> dict[str, str]:
    """The audit key history, read only when one of `checkpoints` carries a note, as the
    audit verifier reads it, and no key otherwise; KeyHistoryUnreadable when it cannot be
    read."""
    from server.insights.app import audit_chain as chain_app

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
    checkpoint deleted between them and the later links recomputed still fails the note."""
    return nxt.prev_checkpoint_hash == last.checkpoint_hash and receipts_linked and sig != "bad"


async def _ahead_signatures(
    end: datetime, next_seq: int, keys: dict[str, str], ch: _CHClient, *, limit: int
) -> tuple[list[Checkpoint], list[chain.Signature]]:
    """The checkpoints after the range up to the first signed one, at most `limit`, with
    their signature states: the first one at least, when there is one. `keys` is empty
    when no checkpoint of the range carries a note: the history is read here then, when
    one of these does."""
    from server.insights.app.audit_chain import signature
    from server.insights.store import audit as audit_repo

    ahead = await audit_repo.checkpoints_between(end, None, limit=limit, ch=ch)
    keys = keys or await _keys(ahead)
    sigs: list[chain.Signature] = []
    for cp, seq in zip(ahead, chain.positions(ahead, next_seq), strict=True):
        sigs.append(signature(cp, seq, keys))
        if sigs[-1] == "ok":
            break
    return ahead[: len(sigs)], sigs


async def _across(start: datetime, end: datetime, ch: _CHClient) -> list[WindowReport]:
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
    if _follows(before[0], nxt, linked, signature(nxt, seq, await _keys(after))):
        return []
    return [WindowReport(start, end, "chain")]


async def check(start: datetime, end: datetime, ch: _CHClient) -> list[WindowReport]:
    """One report per checkpoint whose window starts in [start, end); for a range that
    holds none, a `chain` report over it when the chain across it breaks (`_across`)."""
    from server.insights.app import audit_chain as chain_app
    from server.insights.store import audit as audit_repo
    from server.insights.store import audit_markers

    checkpoints = await audit_repo.checkpoints_between(start, end, ch=ch)
    if not checkpoints:
        return await _across(start, end, ch)
    keys = await _keys(checkpoints)
    first_start = checkpoints[0].window_start
    before = await audit_repo.latest_checkpoints(1, before=first_start, ch=ch)
    receipts_before = await audit_repo.receipts_chain_before(first_start, ch=ch)
    receipts_from = await audit_markers.receipts_from(ch=ch)
    coverage = await audit_markers.expiry_coverage(ch=ch)
    first = await audit_repo.chain_position(first_start, ch=ch)
    receipts = await audit_markers.receipt_stats_many(checkpoints, ch=ch)
    recounted = await chain_app.recount(checkpoints, first, keys, coverage, receipts, ch=ch)
    # The first checkpoint after the range is always read, to check that it follows the
    # range's last; the lookahead runs on to a signed one only for an unsigned window.
    unsigned = any(r.verdict.state == "unsigned" for r in recounted)
    ahead, ahead_sigs = await _ahead_signatures(
        end, recounted[-1].seq + 1, keys, ch, limit=COVER_LOOKAHEAD if unsigned else 1
    )
    every = [*checkpoints, *ahead]
    receipt_links = chain.receipt_links(every, receipts_before)
    covered = chain.covered_by_signature(
        every, [*(r.signature for r in recounted), *ahead_sigs], receipt_links
    )
    n = len(checkpoints)
    links = {b["window_start"] for b in chain_breaks([*before, *checkpoints])}
    if ahead and not _follows(checkpoints[-1], ahead[0], receipt_links[n], ahead_sigs[0]):
        links.add(checkpoints[-1].window_start.isoformat())
    modified = await _modified(checkpoints, ch)
    out = []
    for r, is_covered, receipts_linked in zip(
        recounted, covered[:n], receipt_links[:n], strict=True
    ):
        cp, verdict = r.cp, r.verdict
        found = [(b["kind"], b["stream"]) for b in verdict.breaks if b["kind"] != "signature"]
        if cp.window_start in modified:
            found.append(("modification", "audit"))
        if cp.window_start.isoformat() in links:
            found.append(("chain", ""))
        if not receipts_linked:
            found.append(("chain", "receipts"))
        if r.signature == "bad":
            found.append(("signature", ""))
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


def _iso(t: datetime) -> str:
    return t.replace(tzinfo=None).isoformat() + "Z"


def _line(w: WindowReport) -> str:
    detail = w.stream or ", ".join(w.lawful)
    return f"{_iso(w.start)}..{_iso(w.end)} {w.state}" + (f" ({detail})" if detail else "")


def _tally(windows: Sequence[WindowReport]) -> dict[str, int]:
    counts = Counter(w.state for w in windows)
    return {s: counts[s] for s in get_args(chain.WindowState) if counts[s]}


def render(
    start: datetime,
    end: datetime,
    windows: Sequence[WindowReport],
    *,
    show_all: bool,
    as_json: bool,
) -> str:
    """The report: the range, the windows (only those not verified, unless `show_all`),
    the tally of every window and the newest-checkpoint note."""
    shown = [w for w in windows if show_all or w.state != "verified"]
    tally = _tally(windows)
    first = next((w for w in windows if w.broken), None)
    if as_json:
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
                    }
                    for w in shown
                ],
                "tally": tally,
                "first_break": None
                if first is None
                else {"start": _iso(first.start), "state": first.state, "stream": first.stream},
                "newest_checkpoint_note": NEWEST_CHECKPOINT_NOTE,
            }
        )
    counts = ", ".join(f"{n} {s}" for s, n in tally.items())
    return "\n".join(
        [
            f"Checked {_iso(start)}..{_iso(end)}",
            *(_line(w) for w in shown),
            f"{len(windows)} window{'' if len(windows) == 1 else 's'}"
            + (f": {counts}" if counts else ""),
            NEWEST_CHECKPOINT_NOTE,
        ]
    )


def _cmd_verify_chain(args: argparse.Namespace) -> int:
    from server.cli._ch import reads, run_connected

    try:
        start, end = resolve_range(args.start, args.end, datetime.now(UTC))
    except ValueError as e:
        print(f"  ✗ {e}", file=sys.stderr)
        return 2
    try:
        windows = run_connected(lambda ch: check(start, end, ch), org_free=reads(_READS))
    except (Exception, SystemExit) as e:  # noqa: BLE001 — an unread chain is exit 2, never a verdict
        print(
            f"  ✗ the audit chain could not be read: {str(e) or type(e).__name__}", file=sys.stderr
        )
        return 2
    print(render(start, end, windows, show_all=args.all, as_json=args.json))
    first = next((w for w in windows if w.broken), None)
    if first is None:
        return 0
    print(f"  ✗ first break: {_line(first)}", file=sys.stderr)
    return 1
