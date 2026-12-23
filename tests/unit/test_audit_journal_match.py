"""The audit checkpoint chain against the governance journal: each window's checkpoint rows
matched against the journal's latest `audit.checkpoint` record of the window
(`audit_chain.journal_states`), a window sealed again accepted after a restore recorded
before it whose record the audit key signed, and `loom compliance verify-chain --journal`
reading a verified journal and reporting the second state. CH-free."""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import compliance_chain as cli
from server.core import governance_journal
from server.core import governance_journal_store as journal_store
from server.core.store import governance_outbox
from server.insights.app import audit_chain as chain_app
from server.insights.domain import audit_chain as chain
from server.insights.domain import audit_checkpoints as svc
from server.insights.domain import audit_verify as verify
from server.insights.store import audit as audit_repo
from server.insights.store import audit_markers
from server.insights.workers.audit_verifier import checkpoint_change
from tests.fixtures.governance import (
    AuditKeyRing,
    MemoryJournalStore,
    genesis_pending,
    journal_env,
    outbox_row,
    restore_row,
)

T0 = datetime(2026, 12, 1)
HOUR = 3600


def _cps(n: int) -> list[svc.Checkpoint]:
    out: list[svc.Checkpoint] = []
    for i in range(n):
        start = T0 + timedelta(hours=i)
        prev = out[-1].checkpoint_hash if out else ""
        out.append(svc.seal(start, start + timedelta(hours=1), 1, "d", prev))
    return out


def _ws(cp: svc.Checkpoint) -> int:
    return int(cp.window_start.replace(tzinfo=UTC).timestamp())


# A checkpoint's record is committed once the verifier sealed its window, after a grace.
SEALED_AFTER = 300


def _rec(seq: int, cp: svc.Checkpoint) -> chain.JournalCheckpoint:
    committed = _ws(cp) + HOUR + SEALED_AFTER
    return chain.JournalCheckpoint(seq, chain.checkpoint_body(cp), committed)


def _mark(seq: int, cp: svc.Checkpoint, before_commit: bool = True) -> chain.RestoreMark:
    """A restore recorded at `seq`, to a point a minute before or after the commit of the
    window's first record (`_rec`), by a run that ended a day after that commit."""
    committed = _rec(0, cp).committed_at
    point = committed - 60 if before_commit else committed + 60
    return chain.RestoreMark(seq, point, committed + 86_400)


# -- the pure match ---------------------------------------------------------------------


def test_a_row_the_journals_one_record_holds_is_matched() -> None:
    (a,) = _cps(1)
    body = chain.checkpoint_body(a)
    assert body["window_start"] == _ws(a) and body["window_end"] == _ws(a) + HOUR
    assert chain.journal_states({_ws(a): [body]}, [_rec(5, a)], []) == {_ws(a): "matched"}


def test_the_body_is_the_one_the_verifier_hands_the_outbox() -> None:
    """The match reads the record's body as the checkpoint leg builds it, so a window's
    record id is that of its body."""
    (a,) = _cps(1)
    change = checkpoint_change(a)
    assert change.body == chain.checkpoint_body(a)


@pytest.mark.parametrize(
    ("waiting", "unhanded", "state"),
    [(True, False, "pending"), (False, True, "pending"), (False, False, "journal_missing")],
)
def test_a_row_with_no_record_is_pending_only_while_it_is_owed(
    waiting: bool, unhanded: bool, state: str
) -> None:
    """Its record waits in the outbox, or the verifier has not handed the window yet."""
    (a,) = _cps(1)
    rows = {_ws(a): [chain.checkpoint_body(a)]}
    owed = {"waiting": {_ws(a)} if waiting else set(), "unhanded": {_ws(a)} if unhanded else set()}
    assert chain.journal_states(rows, [], [], **owed) == {_ws(a): state}


def test_a_row_that_is_not_the_latest_record_is_a_mismatch() -> None:
    """Any field: the note, the receipts' seal, the link."""
    (a,) = _cps(1)
    for changed in (
        replace(a, note="other"),
        replace(a, receipts_digest="e" * 64),
        replace(a, prev_checkpoint_hash="f" * 64),
    ):
        rows = {_ws(a): [chain.checkpoint_body(changed)]}
        assert chain.journal_states(rows, [_rec(5, a)], []) == {_ws(a): "journal_mismatch"}


# Fails when a rewrite of the verifier's progress row, which lives in ClickHouse beside the
# checkpoint rows, defers the match of a row with a record the journal holds.
def test_an_unhanded_row_other_than_its_windows_record_is_a_mismatch() -> None:
    """Unhanded, a window the journal holds a record of is pending only after a restore
    that took that record's row back; a row whose own record waits in the outbox is
    pending until the drain lands it."""
    (a,) = _cps(1)
    rows = {_ws(a): [chain.checkpoint_body(replace(a, note="forged"))]}
    unhanded = {_ws(a)}
    states = chain.journal_states(rows, [_rec(5, a)], [], unhanded=unhanded)
    assert states == {_ws(a): "journal_mismatch"}
    marks = [_mark(7, a)]
    assert chain.journal_states(rows, [_rec(5, a)], marks, unhanded=unhanded) == {_ws(a): "pending"}
    assert chain.journal_states(rows, [_rec(5, a)], [], waiting=unhanded) == {_ws(a): "pending"}


def test_a_window_sealed_again_is_restored_only_after_a_restore_that_took_its_row() -> None:
    (a,) = _cps(1)
    again = replace(a, note="sealed again")
    rows = {_ws(a): [chain.checkpoint_body(again)]}
    records = [_rec(5, a), _rec(9, again)]
    assert chain.journal_states(rows, records, [_mark(7, a)]) == {_ws(a): "restored"}
    # No restore between the records, one after them, or one to after the first record's
    # commit, which kept its row.
    for marks in ([], [_mark(11, a)], [_mark(7, a, before_commit=False)]):
        assert chain.journal_states(rows, records, marks) == {_ws(a): "journal_rewrite"}
    # The row must be the latest record, not the earlier one.
    old = {_ws(a): [chain.checkpoint_body(a)]}
    assert chain.journal_states(old, records, [_mark(7, a)]) == {_ws(a): "journal_mismatch"}


# Fails when a copy of an earlier restore's signed record, handed to the outbox again,
# excuses a rewrite of a window recorded after that restore ended.
def test_a_restore_takes_back_no_row_recorded_after_its_run_ended() -> None:
    (a,) = _cps(1)
    again = replace(a, note="sealed again")
    rows = {_ws(a): [chain.checkpoint_body(again)]}
    records = [_rec(5, a), _rec(9, again)]
    committed = records[0].committed_at
    ended_before = chain.RestoreMark(7, committed - 3600, committed - 1)
    assert chain.journal_states(rows, records, [ended_before]) == {_ws(a): "journal_rewrite"}
    assert chain.journal_states({}, records[:1], [ended_before]) == {_ws(a): "ch_missing"}
    # A run that ended in the commit's own second may have taken it.
    same = chain.RestoreMark(7, committed - 3600, committed)
    assert chain.journal_states(rows, records, [same]) == {_ws(a): "restored"}


# Fails when a second restore that brought back an earlier record's row reads as a
# mismatch for good: the verifier never seals a window that holds a row again.
def test_a_row_of_an_earlier_record_is_restored_after_a_restore_past_the_latest() -> None:
    (a,) = _cps(1)
    again = replace(a, note="sealed again")
    records = [_rec(5, a), _rec(9, again)]
    first = _mark(7, a)  # took a's row back, and the verifier sealed the window again
    # A later restore, to a backup taken before the first, brought a's row back.
    second = chain.RestoreMark(11, records[1].committed_at - 60, records[1].committed_at + 60)
    old = {_ws(a): [chain.checkpoint_body(a)]}
    assert chain.journal_states(old, records, [first, second]) == {_ws(a): "restored"}
    # With no restore after the latest record, the earlier row is a mismatch.
    assert chain.journal_states(old, records, [first]) == {_ws(a): "journal_mismatch"}
    # So is a row no record holds, whatever was restored.
    forged = {_ws(a): [chain.checkpoint_body(replace(a, note="forged"))]}
    marks = [first, second]
    assert chain.journal_states(forged, records, marks) == {_ws(a): "journal_mismatch"}


@pytest.mark.parametrize("owed", ["waiting", "unhanded"])
def test_a_row_sealed_again_waits_for_its_record_after_a_restore(owed: str) -> None:
    """The verifier sealed the window again since the restore, and its record is in the
    outbox or not handed yet: pending until the journal holds it."""
    (a,) = _cps(1)
    rows = {_ws(a): [chain.checkpoint_body(replace(a, note="again"))]}
    states = chain.journal_states(rows, [_rec(5, a)], [_mark(7, a)], **{owed: {_ws(a)}})
    assert states == {_ws(a): "pending"}


def test_a_record_with_no_row_is_missing_unless_a_restore_took_the_row_back() -> None:
    (a,) = _cps(1)
    assert chain.journal_states({}, [_rec(5, a)], []) == {_ws(a): "ch_missing"}
    assert chain.journal_states({}, [_rec(5, a)], [_mark(7, a)]) == {_ws(a): "pending"}
    assert chain.journal_states({}, [_rec(5, a)], [_mark(3, a)]) == {_ws(a): "ch_missing"}
    late = [_mark(7, a, before_commit=False)]
    assert chain.journal_states({}, [_rec(5, a)], late) == {_ws(a): "ch_missing"}


# Fails when a restore to a point after the window's end, before the verifier sealed it,
# reads as a deleted or rewritten checkpoint.
def test_a_restore_between_a_windows_end_and_its_seal_took_its_row() -> None:
    (a,) = _cps(1)
    end, ended = _ws(a) + HOUR, _ws(a) + 86_400
    point = [chain.RestoreMark(7, end + SEALED_AFTER // 2, ended)]
    assert chain.journal_states({}, [_rec(5, a)], point) == {_ws(a): "pending"}
    again = {_ws(a): [chain.checkpoint_body(replace(a, note="sealed again"))]}
    records = [_rec(5, a), _rec(9, replace(a, note="sealed again"))]
    assert chain.journal_states(again, records, point) == {_ws(a): "restored"}
    # A point in the commit's own second may precede it.
    same = [chain.RestoreMark(7, _rec(5, a).committed_at, ended)]
    assert chain.journal_states({}, [_rec(5, a)], same) == {_ws(a): "pending"}


def test_a_key_rotated_for_compromise_is_trusted_up_to_its_seq() -> None:
    compromised = {"ak-1": 10, "ak-2": None}
    assert not chain.untrusted("ak-1", 10, compromised)
    assert chain.untrusted("ak-1", 11, compromised)
    assert chain.untrusted("ak-1", None, compromised)  # no record yet: past it
    assert not chain.untrusted("ak-2", 99, compromised)
    assert not chain.untrusted("ak-3", 99, compromised)


# -- the command ------------------------------------------------------------------------


def _w(cp: svc.Checkpoint, state: str = "verified", **kw: Any) -> cli.WindowReport:
    return cli.WindowReport(cp.window_start, cp.window_end, state, **kw)  # type: ignore[arg-type]


def test_the_report_names_each_windows_journal_state_and_tallies_it() -> None:
    """Without `--all`, a verified window is printed only for a journal state other than
    matched or restored; the tallies count every window."""
    a, b, c, d = _cps(4)
    windows = [
        _w(a, journal="matched"),
        _w(b, journal="pending"),
        _w(c, journal="journal_mismatch"),
        _w(d, journal="restored"),
        cli.WindowReport(
            d.window_end, d.window_end + timedelta(hours=1), None, journal="ch_missing"
        ),
    ]
    end = T0 + timedelta(hours=5)
    text = cli.render(T0, end, windows, show_all=False, as_json=False, journal=True)
    assert text.splitlines()[1:] == [
        "2026-12-01T01:00:00Z..2026-12-01T02:00:00Z verified journal=pending",
        "2026-12-01T02:00:00Z..2026-12-01T03:00:00Z verified journal=journal_mismatch",
        "2026-12-01T04:00:00Z..2026-12-01T05:00:00Z - journal=ch_missing",
        "5 windows: 4 verified; journal: 1 matched, 1 restored, 1 pending,"
        " 1 journal_mismatch, 1 ch_missing",
        cli.JOURNAL_NEWEST_CHECKPOINT_NOTE,
    ]
    out = json.loads(cli.render(T0, end, windows, show_all=True, as_json=True, journal=True))
    assert out["tally"] == {
        "verified": 4,
        "journal": {
            "matched": 1,
            "restored": 1,
            "pending": 1,
            "journal_mismatch": 1,
            "ch_missing": 1,
        },
    }
    assert [w["journal"] for w in out["windows"]] == [
        "matched",
        "pending",
        "journal_mismatch",
        "restored",
        "ch_missing",
    ]
    assert out["windows"][4]["state"] is None
    assert out["newest_checkpoint_note"] == cli.JOURNAL_NEWEST_CHECKPOINT_NOTE
    # Without the journal the report is as it was.
    plain = json.loads(cli.render(T0, end, [_w(a)], show_all=True, as_json=True))
    assert "journal" not in plain["windows"][0] and "journal" not in plain["tally"]
    assert plain["newest_checkpoint_note"] == cli.NEWEST_CHECKPOINT_NOTE
    text = cli.render(T0, end, [_w(a)], show_all=False, as_json=False)
    assert text.splitlines()[-1] == cli.NEWEST_CHECKPOINT_NOTE


# Fails when the tally line runs an empty clause into the journal's: a range whose
# checkpoint rows were all deleted is the tampering the journal finds.
def test_a_range_with_no_recount_state_tallies_the_journal_alone() -> None:
    end = T0 + timedelta(hours=3)
    text = cli.render(T0, end, [], show_all=False, as_json=False, journal=True)
    assert text.splitlines()[-2] == "0 windows: journal: no records"
    deleted = [
        cli.WindowReport(cp.window_start, cp.window_end, None, journal="ch_missing")
        for cp in _cps(3)
    ]
    text = cli.render(T0, end, deleted, show_all=False, as_json=False, journal=True)
    assert text.splitlines()[-2] == "3 windows: journal: 3 ch_missing"
    assert cli.render(T0, end, [], show_all=False, as_json=False).splitlines()[-2] == "0 windows"


def _main(monkeypatch: pytest.MonkeyPatch, outcome: Any, *argv: str) -> tuple[int, list[bool]]:
    asked: list[bool] = []

    def connected(run: Any, **_: Any) -> Any:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def verify(start: Any, end: Any, ch: Any, *, journal: bool) -> Any:
        asked.append(journal)
        return outcome

    monkeypatch.setattr("server.cli._ch.run_connected", lambda run, **kw: asyncio.run(run(None)))
    monkeypatch.setattr(cli, "verify", verify)
    if isinstance(outcome, BaseException):
        monkeypatch.setattr("server.cli._ch.run_connected", connected)
    monkeypatch.setattr("server.cli._entrypoint._load_dotenv_like_the_container", lambda: None)
    from server.cli.app import main

    return main(["compliance", "verify-chain", *argv]), asked


def test_the_journal_is_matched_by_default_where_a_store_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (a,) = _cps(1)
    clean = cli.Checked([_w(a, journal="matched")], journal=True)
    monkeypatch.setattr(journal_store, "configured", lambda: "bucket")
    assert _main(monkeypatch, clean) == (0, [True])
    assert _main(monkeypatch, clean, "--no-journal") == (0, [False])
    monkeypatch.setattr(journal_store, "configured", lambda: "")
    assert _main(monkeypatch, clean) == (0, [False])
    assert _main(monkeypatch, clean, "--journal") == (0, [True])


def test_a_journal_break_exits_one_and_names_the_first(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    a, b = _cps(2)
    broken = cli.Checked(
        [_w(a, journal="restored"), _w(b, journal="journal_rewrite")], journal=True
    )
    assert _main(monkeypatch, broken, "--journal")[0] == 1
    err = capsys.readouterr().err
    assert "first journal break: 2026-12-01T01:00:00Z..2026-12-01T02:00:00Z verified" in err
    assert "first break:" not in err.replace("first journal break:", "")


def test_a_journal_that_does_not_verify_exits_one_and_an_unread_one_two(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (a,) = _cps(1)
    reason = "governance journal record r (seq 4) fails verification: hash"
    fault = cli.Checked([_w(a)], reason, True)
    assert _main(monkeypatch, fault, "--journal")[0] == 1
    assert "fails verification: hash: no window was matched" in capsys.readouterr().err
    # A JSON reader gets the reason too, and no window's journal state.
    assert _main(monkeypatch, fault, "--journal", "--json", "--all")[0] == 1
    out = json.loads(capsys.readouterr().out)
    assert out["journal_fault"] == reason and out["first_break"] is None
    assert "journal" not in out["windows"][0] and "journal" not in out["tally"]
    clean = cli.Checked([_w(a, journal="matched")], journal=True)
    assert _main(monkeypatch, clean, "--journal", "--json")[0] == 0
    assert json.loads(capsys.readouterr().out)["journal_fault"] is None
    assert _main(monkeypatch, cli.Checked([_w(a)]), "--no-journal", "--json")[0] == 0
    assert "journal_fault" not in json.loads(capsys.readouterr().out)
    unread = cli.JournalUnreadable("no governance journal store is configured")
    assert _main(monkeypatch, unread, "--journal")[0] == 2
    assert "no governance journal store is configured" in capsys.readouterr().err


# -- the journal read -------------------------------------------------------------------


@pytest.fixture
def ring(monkeypatch: pytest.MonkeyPatch) -> AuditKeyRing:
    return journal_env(monkeypatch)


def _record(cp: svc.Checkpoint) -> dict[str, Any]:
    change = checkpoint_change(cp)
    body = json.loads(governance_journal.canonical(change.body))
    row = outbox_row(datetime.now(UTC), body=body, kind=change.kind, record_id=change.record_id)
    return {**row, "org": "", "namespace": "", "filed_on": "deployment"}


# The run's own key history read, which each deployment wraps rather than the attribute,
# so no deployment's `compromised` carries into the next one a test builds.
_READ_KEYS = cli.read_keys


class _Deployment:
    """The journal, the verifier's progress row and the outbox's rows, which stay there
    once the journal holds them, on a single outbox server; the run's key history with
    the keys `compromised` names rotated for compromise."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing) -> None:
        self.ring = ring
        self.store = MemoryJournalStore()
        asyncio.run(self.store.append([genesis_pending(ring)]))
        self.through: int | None = None
        self.outbox: list[dict[str, Any]] = []
        self.compromised: dict[str, int | None] = {}

        async def read_keys(st: Any) -> cli.Keys:
            keys = await _READ_KEYS(st)
            return replace(keys, compromised={**keys.compromised, **self.compromised})

        async def no_replica(**_: Any) -> float:
            return 0.0

        monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: self.store)
        monkeypatch.setattr(audit_repo, "latest_progress", self.progress)
        monkeypatch.setattr(governance_outbox, "rows_by_id", self.rows_by_id)
        monkeypatch.setattr(governance_outbox, "replica_delay", no_replica)
        monkeypatch.setattr(cli, "read_keys", read_keys)

    def append(self, *rows: dict[str, Any]) -> None:
        asyncio.run(self.store.append([journal_store.Pending.from_row(r) for r in rows]))

    async def progress(self, event: str, **_: Any) -> str | None:
        if self.through is None:
            return None
        return json.dumps(
            verify.encode(verify.Progress(through=0, journalled_through=self.through))
        )

    async def rows_by_id(
        self, a: datetime, b: datetime, ids: list[str], **_: Any
    ) -> list[dict[str, Any]]:
        a, b = (t if t.tzinfo else t.replace(tzinfo=UTC) for t in (a, b))
        return [r for r in self.outbox if r["record_id"] in ids and a <= r["committed_at"] < b]

    def restore(self, point: datetime) -> dict[str, Any]:
        """A restore to `point` as `loom reconcile --apply` records it, signed."""
        return restore_row(self.ring, point)

    def read(
        self, cps: list[svc.Checkpoint], end: datetime, read_at: datetime | None = None
    ) -> cli.JournalRead:
        """The journal read against `cps`, rows read when the outbox's clock read `read_at`
        (now)."""
        at = read_at or datetime.now(UTC)
        return asyncio.run(cli.read_journal(self.store, T0, end, cps, None, read_at=at))

    def check(
        self, cps: list[svc.Checkpoint], end: datetime, read_at: datetime | None = None
    ) -> cli.Checked:
        """The journal match of `cps`, verified rows each."""
        return cli.match(self.read(cps, end, read_at), [_w(cp) for cp in cps])


def _states(checked: cli.Checked) -> list[tuple[str | None, str | None]]:
    return [(w.state, w.journal) for w in checked.windows]


def test_each_window_is_matched_against_the_verified_journal(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """Matched where the journal holds the row, pending where its record waits in the
    outbox or the verifier has not handed the window, missing where it was handed."""
    a, b, c, d = _cps(4)
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a))
    dep.through = _ws(c)
    dep.outbox = [_record(a), _record(b)]
    checked = dep.check([a, b, c, d], T0 + timedelta(hours=4))
    assert checked.journal and not checked.journal_fault
    assert _states(checked) == [
        ("verified", "matched"),
        ("verified", "pending"),  # in the outbox
        ("verified", "journal_missing"),  # handed, held by neither
        ("verified", "pending"),  # after the progress row's window
    ]


# Fails when a row of a window the verifier handed waits on any outbox row under its record
# id: the outbox keeps a row once the journal holds it and takes one from any writer, who
# could keep a rewrite of the row pending under a row of another kind or body.
def test_only_the_rows_own_record_the_journal_does_not_hold_defers_its_match(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """A rewritten row whose id the outbox holds under another kind or another body, or
    under its own kind and body when the journal holds that id already, so the drainer
    drops it, is a mismatch; under its own kind and body unheld, it is pending."""
    (a,) = _cps(1)
    rewritten = svc.seal(a.window_start, a.window_end, 0, "d", "")
    own = _record(rewritten)
    other_kind = {**own, "kind": "compliance.export"}
    other_body = {**own, "body": _record(a)["body"]}
    cases: list[tuple[list[dict[str, Any]], list[dict[str, Any]], str]] = [
        ([other_kind], [], "journal_mismatch"),
        ([other_body], [], "journal_mismatch"),
        ([own], [other_kind], "journal_mismatch"),  # the journal holds the id
        ([own], [], "pending"),
    ]
    for outbox, held, state in cases:
        dep = _Deployment(monkeypatch, ring)
        dep.append(_record(a), *held)
        dep.through, dep.outbox = _ws(a), [_record(a), *outbox]
        assert _states(dep.check([rewritten], T0 + timedelta(hours=1))) == [("verified", state)]


# Fails when an outbox row of the row's own record that the drainer no longer reads defers
# the match: a writer who rewrote a checkpoint row could keep it pending with such a row
# backdated past the drainer's watermark, which the journal takes only when its day leaves
# the outbox.
def test_a_row_of_its_own_record_the_drainer_no_longer_reads_defers_no_match(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """The rewritten row's own record committed one hold back behind the journal's head is
    pending; committed a day behind, past the drainer's reach, it is a mismatch."""
    from server.core.pg import write_margin

    (a,) = _cps(1)
    rewritten = svc.seal(a.window_start, a.window_end, 0, "d", "")
    for behind, state in [(write_margin(), "pending"), (timedelta(days=1), "journal_mismatch")]:
        dep = _Deployment(monkeypatch, ring)
        dep.append(_record(a))
        own = _record(rewritten)
        own["committed_at"] -= behind
        dep.through, dep.outbox = _ws(a), [_record(a), own]
        assert _states(dep.check([rewritten], T0 + timedelta(hours=1))) == [("verified", state)]


# Fails when a record the drainer appends after the rows were read, of a window the
# verifier sealed meanwhile, reads as a deleted checkpoint row.
def test_a_record_of_a_window_with_no_row_committed_after_the_rows_were_read_is_left_out(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    a, b = _cps(2)
    dep = _Deployment(monkeypatch, ring)
    rows_read = datetime.now(UTC)
    dep.append(_record(a), _record(b))
    dep.through = _ws(b)
    end = T0 + timedelta(hours=2)
    assert _states(dep.check([a], end, read_at=rows_read)) == [("verified", "matched")]
    assert _states(dep.check([a], end)) == [("verified", "matched"), (None, "ch_missing")]


# Fails when the journal's head is read before the outbox and the ids the journal holds: a
# record the drainer appends between the two is then in neither read, and its row, handed,
# reads `journal_missing`.
def test_a_record_appended_after_the_outbox_was_read_is_in_the_journal_read(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """The drainer appends the row's own record once the journal answered that it does not
    hold it: the window is matched."""
    (a,) = _cps(1)
    dep = _Deployment(monkeypatch, ring)
    dep.through, dep.outbox = _ws(a), [_record(a)]
    holds = MemoryJournalStore.holds

    async def appended_after(store: MemoryJournalStore, ids: Any) -> set[str]:
        held = await holds(store, ids)
        await store.append([journal_store.Pending.from_row(_record(a))])
        return held

    monkeypatch.setattr(MemoryJournalStore, "holds", appended_after)
    checked = dep.check([a], T0 + timedelta(hours=1))
    assert not checked.journal_fault
    assert _states(checked) == [("verified", "matched")]


# Fails when the journal is verified past the head read before its key history: a rotation
# the drainer appends meanwhile leaves the records after it under a key that history does
# not list, a journal fault.
def test_the_journal_is_verified_to_the_head_read_before_its_key_history(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    (a,) = _cps(1)
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a))
    dep.through = _ws(a)
    stated = cli.read_keys

    async def rotated_meanwhile(st: Any) -> cli.Keys:
        keys = await stated(st)
        body = {
            "kid": "ak-2",
            "public_key": base64.b64encode(ring.add("ak-2").public_key).decode(),
            "previous_kid": "ak-1",
            "from_seq": None,
            "compromised_after": None,
        }
        at = datetime.now(UTC)
        rotation = journal_store.control("rotation", journal_store.rotation_id("ak-2"), at, body)
        await dep.store.append([rotation], kids=["ak-1", "ak-2"])
        later = _record(replace(a, note="sealed later"))
        await dep.store.append([journal_store.Pending.from_row(later)])
        return keys

    monkeypatch.setattr(cli, "read_keys", rotated_meanwhile)
    checked = dep.check([a], T0 + timedelta(hours=1))
    assert not checked.journal_fault
    assert _states(checked) == [("verified", "matched")]


def test_a_restore_lets_a_window_sealed_again_through_and_a_lost_row_wait(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    a, b, c = _cps(3)
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a), _record(b), _record(c))
    dep.append(dep.restore(T0 + timedelta(minutes=30)))
    again = replace(b, note="sealed again")
    dep.append(_record(again))
    dep.through = _ws(c)
    # The restore took c's row back and the verifier has not sealed it again yet.
    checked = dep.check([a, again], T0 + timedelta(hours=3))
    assert [w.start for w in checked.windows] == [a.window_start, b.window_start, c.window_start]
    assert _states(checked) == [
        ("verified", "matched"),  # one record: a restore alone changes nothing
        ("verified", "restored"),
        (None, "pending"),  # no row since the restore: the verifier seals it again
    ]
    assert checked.windows[2].end == c.window_end


# Fails when a restore record any writer of the outbox could hand it, the actor who also
# deleted or rewrote checkpoint rows among them, excuses that change.
def test_a_restore_record_the_audit_key_did_not_sign_takes_back_no_row(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """Unsigned, signed by another key under the id of one the journal's history holds,
    signed over another point, or signed by a key rotated for compromise before it: the
    window sealed again is a rewrite, and the row taken back is missing. Signed by the
    audit key, trusted, the re-seal is restored and the row taken back pending."""
    a, b = _cps(2)
    again = replace(a, note="sealed again")
    point = T0 - timedelta(hours=1)
    forger = AuditKeyRing()
    forger.add("ak-1")
    other = [["clickhouse", "2026-11-01T00:00:00.000Z"]]
    rewrite = [("verified", "journal_rewrite"), (None, "ch_missing")]
    cases: list[tuple[AuditKeyRing, dict[str, Any], dict[str, int | None], list[Any]]] = [
        (ring, {"note": "", "key_id": ""}, {}, rewrite),
        (forger, {}, {}, rewrite),
        (ring, {"points": other}, {}, rewrite),
        (ring, {}, {"ak-1": 3}, rewrite),  # trusted to the record before the restore's
        (ring, {}, {}, [("verified", "restored"), (None, "pending")]),
    ]
    for signer, body, compromised, states in cases:
        dep = _Deployment(monkeypatch, ring)
        dep.append(_record(a), _record(b))  # seqs 2 and 3
        dep.append(restore_row(signer, point, body=body))  # seq 4
        dep.append(_record(again))
        dep.through, dep.compromised = _ws(b), compromised
        assert _states(dep.check([again], T0 + timedelta(hours=2))) == states


# Fails when a restore record is trusted under a key the journal's history lists only from
# a later seq, one that could not sign at the record's seq.
def test_a_restore_record_signed_before_its_key_is_listed_takes_back_no_row(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """The history lists `ak-2`, which signed the restore's record at seq 4, from seq 5:
    the re-seal is a rewrite; listed from seq 4, it is restored."""
    ring.add("ak-2", activate=False)
    a, b = _cps(2)
    again = replace(a, note="sealed again")
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a), _record(b))  # seqs 2 and 3
    dep.append(restore_row(ring, T0 - timedelta(hours=1), kid="ak-2"))  # seq 4
    dep.append(_record(again))
    dep.through = _ws(b)
    since: dict[str, int] = {}
    _restated(monkeypatch, "from_seq", since)
    for listed_from, state in [(5, "journal_rewrite"), (4, "restored")]:
        since["ak-2"] = listed_from
        checked = dep.check([again], T0 + timedelta(hours=2))
        assert _states(checked)[0] == ("verified", state)


def test_each_row_of_a_window_sealed_twice_takes_the_windows_journal_state(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """Two checkpoint rows of one window are two reports, judged together against the
    journal: each carries the state, and the tally counts both."""
    (a,) = _cps(1)
    twice = replace(a, note="sealed twice")
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a))
    dep.through = _ws(a)
    checked = dep.check([a, twice], T0 + timedelta(hours=1))
    assert _states(checked) == [("verified", "journal_mismatch")] * 2
    end = T0 + timedelta(hours=1)
    text = cli.render(T0, end, checked.windows, show_all=False, as_json=False, journal=True)
    assert "2 windows: 2 verified; journal: 2 journal_mismatch" in text.splitlines()


def test_a_journal_that_does_not_verify_matches_no_window(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    (a,) = _cps(1)
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a))
    key = sorted(k for k in dep.store.objects if k.startswith("seq/"))[-1]
    data = dep.store.objects[key]
    dep.store.rewrite(key, data.replace(b'"note"', b'"nota"'))
    dep.store = dep.store.twin()  # a fresh reader
    checked = dep.check([a], T0 + timedelta(hours=1))
    assert "fails verification" in checked.journal_fault
    assert _states(checked) == [("verified", None)]


def test_a_note_of_a_compromised_key_past_its_trusted_seq_is_distrusted(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    """Judged at the seq of its own record, the one whose body is its row: past the key's
    last trusted seq, or with no record read yet, it is distrusted; another key's never."""
    a, b, c = (replace(cp, note="signed", key_id="ak-old") for cp in _cps(3))
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a))  # seq 2
    dep.append(_record(b))  # seq 3
    dep.through = _ws(b)
    dep.compromised = {"ak-old": 2}
    read = dep.read([a, b], T0 + timedelta(hours=2))
    assert [read.distrusted(cp) for cp in (a, b, c)] == [False, True, True]
    assert not read.distrusted(replace(b, key_id="ak-1"))


# Fails when a compromised key on one row of a window sealed twice distrusts the row a
# trusted key signed, or when a row is judged at the seq of another row's record.
def test_each_row_of_a_window_sealed_twice_is_judged_by_its_own_key_and_record(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    (a,) = _cps(1)
    old = replace(a, note="signed", key_id="ak-old")
    new = replace(a, note="signed again", key_id="ak-new")
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(old))  # seq 2
    dep.append(dep.restore(T0 - timedelta(hours=1)))  # seq 3
    dep.append(_record(new))  # seq 4
    dep.through = _ws(a)
    dep.compromised = {"ak-old": 2, "ak-new": None}
    read = dep.read([old, new], T0 + timedelta(hours=1))
    assert [read.distrusted(cp) for cp in (old, new)] == [False, False]
    assert _states(cli.match(read, [_w(old), _w(new)])) == [("verified", "restored")] * 2
    dep.compromised = {"ak-old": 1, "ak-new": None}
    read = dep.read([old, new], T0 + timedelta(hours=1))
    assert [read.distrusted(cp) for cp in (old, new)] == [True, False]


def _raw(body: dict[str, Any]) -> dict[str, Any]:
    """An `audit.checkpoint` outbox row with `body`, as any writer of the outbox hands one."""
    row = outbox_row(datetime.now(UTC), body=body, kind="audit.checkpoint")
    return {**row, "org": "", "namespace": "", "filed_on": "deployment"}


# Fails when a checkpoint record whose window does not read stops the match: the run would
# exit 2 as for an unreadable chain instead of reporting each window.
def test_a_checkpoint_record_that_names_no_window_is_left_out(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    a, b = _cps(2)
    ws = _ws(b)
    dep = _Deployment(monkeypatch, ring)
    dep.append(_record(a))
    for end in (None, "end", ws, ws - 1, 10**20):
        dep.append(
            _raw({"window_start": ws} if end is None else {"window_start": ws, "window_end": end})
        )
    dep.through = _ws(b)
    assert _states(dep.check([a], T0 + timedelta(hours=2))) == [("verified", "matched")]


# Fails when `--journal` with no store configured recounts the whole range before it
# refuses.
def test_with_no_store_or_an_unread_one_the_journal_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing
) -> None:
    (a,) = _cps(1)

    async def unread(*args: Any, **kw: Any) -> None:
        raise AssertionError("the range was read")

    monkeypatch.setattr(journal_store, "configured", lambda: "")
    monkeypatch.setattr(audit_repo, "checkpoints_between", unread)
    with pytest.raises(cli.JournalUnreadable, match="no governance journal store"):
        asyncio.run(cli.verify(T0, T0 + timedelta(hours=1), None, journal=True))  # type: ignore[arg-type]
    dep = _Deployment(monkeypatch, ring)
    dep.store.down = True
    with pytest.raises(cli.JournalUnreadable, match="governance journal store"):
        asyncio.run(cli.read_keys(dep.store))
    # The journal's read, and the ask whether it holds a record the outbox holds.
    for outbox in ([], [_record(a)]):
        dep.outbox = outbox
        with pytest.raises(cli.JournalUnreadable, match="governance journal store"):
            dep.read([a], T0 + timedelta(hours=1))


# Fails when verify-chain checks notes under the audit key table while the journal holds
# no genesis, with the match or without it: a write to that table would pass.
@pytest.mark.parametrize("journal", [True, False])
def test_a_journal_with_no_genesis_yet_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing, table: _Table, journal: bool
) -> None:
    store = MemoryJournalStore()
    monkeypatch.setattr(journal_store, "configured", lambda: "bucket")
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: store)
    with pytest.raises(cli.JournalUnreadable, match="holds no genesis yet"):
        asyncio.run(cli.verify(T0, T0 + timedelta(hours=1), None, journal=journal))  # type: ignore[arg-type]


@dataclass
class _Table:
    """The checkpoint table as a run reads it: `rows` in the range, `ahead` after it."""

    rows: list[svc.Checkpoint] = field(default_factory=list)
    ahead: list[svc.Checkpoint] = field(default_factory=list)


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    """The checkpoint table, the chain starting at position 1, each window's audit rows as
    sealed, none altered, and the outbox's clock; the audit key table's history is never
    read."""
    found = _Table()

    async def now(**_: Any) -> datetime:
        return datetime.now(UTC)

    async def between(start: datetime, end: datetime | None, **_: Any) -> list[svc.Checkpoint]:
        return list(found.rows if end is not None else found.ahead)

    async def none(*args: Any, **kw: Any) -> list[Any]:
        return []

    async def position(ws: datetime, **_: Any) -> int:
        return 1

    async def receipts_before(ws: datetime, **_: Any) -> str:
        return ""

    async def receipts_from(**_: Any) -> None:
        return None

    async def stats(windows: list[svc.Checkpoint], **_: Any) -> dict[datetime, tuple[int, str]]:
        return {cp.window_start: (1, "d") for cp in windows}

    async def receipts(windows: list[svc.Checkpoint], **_: Any) -> dict[datetime, Any]:
        return {}

    async def coverage(**_: Any) -> dict[str, Any]:
        return {"audit": None, "receipts": None}

    async def key_table() -> None:
        raise AssertionError("the audit key table's history was read")

    monkeypatch.setattr(audit_repo, "checkpoints_between", between)
    monkeypatch.setattr(audit_repo, "latest_checkpoints", none)
    monkeypatch.setattr(audit_repo, "chain_position", position)
    monkeypatch.setattr(audit_repo, "receipts_chain_before", receipts_before)
    monkeypatch.setattr(audit_markers, "receipts_from", receipts_from)
    monkeypatch.setattr(audit_repo, "window_stats_many", stats)
    monkeypatch.setattr(audit_markers, "receipt_stats_many", receipts)
    monkeypatch.setattr(audit_repo, "verify_page", none)
    monkeypatch.setattr(audit_markers, "expiry_coverage", coverage)
    monkeypatch.setattr(chain_app, "public_keys", key_table)
    monkeypatch.setattr(governance_outbox, "store_now", now)
    return found


def _restated(monkeypatch: pytest.MonkeyPatch, name: str, values: dict[str, int]) -> list[bool]:
    """The store's key history with the field `name` of each key `values` names set to its
    value, as `values` stands at each read; the reads, each by whether it was `fresh`."""
    reads: list[bool] = []
    stated = MemoryJournalStore.key_history

    def restated(entry: journal_store.KeyEntry) -> journal_store.KeyEntry:
        changed: dict[str, Any] = {name: values[entry.kid]} if entry.kid in values else {}
        return replace(entry, **changed)

    async def key_history(
        store: MemoryJournalStore, *, fresh: bool = False
    ) -> journal_store.KeyHistory:
        reads.append(fresh)
        history = await stated(store, fresh=fresh)
        return replace(history, entries=tuple(map(restated, history.entries)))

    monkeypatch.setattr(MemoryJournalStore, "key_history", key_history)
    return reads


def _signed(ring: AuditKeyRing, kid: str, cp: svc.Checkpoint, seq: int) -> svc.Checkpoint:
    return replace(cp, note=ring.note(chain.note_text(cp, seq), kids=[kid]), key_id=kid)


# Fails when a run checks its notes under one key history and verifies the journal or
# judges a compromised key under another read, or reads the audit key table once a store
# is configured.
@pytest.mark.parametrize("journal", [True, False])
def test_a_run_reads_the_journals_key_history_once(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing, table: _Table, journal: bool
) -> None:
    """The one read past the store's cache states `ak-old` rotated for compromise after
    seq 2: its note on the window recorded at seq 3 is a signature break with the journal
    matched, and verified without it, which judges no compromise."""
    ring.add("ak-old", activate=False)
    dep = _Deployment(monkeypatch, ring)
    a, b = (_signed(ring, "ak-old", cp, seq) for seq, cp in enumerate(_cps(2), start=1))
    dep.append(_record(a))  # seq 2
    dep.append(_record(b))  # seq 3
    dep.through = _ws(b)
    table.rows += [a, b]
    reads = _restated(monkeypatch, "compromised_after", {"ak-old": 2})
    checked = asyncio.run(cli.verify(T0, T0 + timedelta(hours=2), None, journal=journal))  # type: ignore[arg-type]
    assert reads == [True]
    if journal:
        assert [(w.state, w.stream, w.journal) for w in checked.windows] == [
            ("verified", "", "matched"),
            ("signature", "compromised key", "matched"),
        ]
    else:
        assert _states(checked) == [("verified", None), ("verified", None)]


# Fails when a note of a key rotated for compromise past its trust vouches for the unsigned
# windows before it: past the range, the run would exit 0 with them `covered`.
def test_a_note_of_a_compromised_key_past_its_trust_covers_no_window(
    monkeypatch: pytest.MonkeyPatch, ring: AuditKeyRing, table: _Table
) -> None:
    """The note on the window after the range, recorded at seq 4, covers the two unsigned
    windows before it while its key is trusted to seq 4, and none once it is trusted to
    seq 3; in the range it is then a signature break of its own."""
    ring.add("ak-old", activate=False)
    dep = _Deployment(monkeypatch, ring)
    a, b, c = _cps(3)
    c = _signed(ring, "ak-old", c, 3)
    dep.append(_record(a), _record(b), _record(c))  # seqs 2 to 4
    dep.through = _ws(c)
    table.rows, table.ahead = [a, b], [c]
    after = {"ak-old": 4}
    _restated(monkeypatch, "compromised_after", after)
    end = T0 + timedelta(hours=2)
    for trusted_to, state in [(4, "covered"), (3, "unsigned")]:
        after["ak-old"] = trusted_to
        checked = asyncio.run(cli.verify(T0, end, None, journal=True))  # type: ignore[arg-type]
        assert _states(checked) == [(state, "matched")] * 2
    table.rows, table.ahead = [a, b, c], []
    checked = asyncio.run(cli.verify(T0, T0 + timedelta(hours=3), None, journal=True))  # type: ignore[arg-type]
    assert [(w.state, w.stream) for w in checked.windows] == [
        ("unsigned", ""),
        ("unsigned", ""),
        ("signature", "compromised key"),
    ]
