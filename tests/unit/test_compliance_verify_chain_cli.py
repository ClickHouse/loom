"""`loom compliance verify-chain`: its range, what it checks per window, what it prints
(one state per window, never a count, digest, org or person) and its exit codes."""

from __future__ import annotations

import base64
import json
import struct
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import compliance_chain as cli
from server.core import audit_keys
from server.insights.app import audit_chain as chain_app
from server.insights.domain import audit_chain as chain
from server.insights.domain import audit_checkpoints as svc
from server.insights.store import audit as audit_repo
from server.insights.store import audit_markers

T0 = datetime(2026, 12, 1, 0, 0, 0)
NOW = datetime(2026, 12, 8, 12, 30, 15, 500, tzinfo=UTC)


def _w(hour: int, state: str, **kw: Any) -> cli.WindowReport:
    start = T0 + timedelta(hours=hour)
    return cli.WindowReport(start, start + timedelta(hours=1), state, **kw)  # type: ignore[arg-type]


# ----------------------------------------------------------------------
# The range
# ----------------------------------------------------------------------


def test_the_range_defaults_to_the_last_seven_days() -> None:
    assert cli.resolve_range(None, None, NOW) == (
        datetime(2026, 12, 1, 12, 30, 15),
        datetime(2026, 12, 8, 12, 30, 15),
    )


def test_a_date_bound_covers_its_whole_day_and_a_time_is_read_as_utc() -> None:
    assert cli.resolve_range("2026-12-01", "2026-12-02", NOW) == (
        datetime(2026, 12, 1),
        datetime(2026, 12, 3),
    )
    assert cli.resolve_range("2026-12-01T05:00:00+02:00", "2026-12-01T06:00:00Z", NOW) == (
        datetime(2026, 12, 1, 3),
        datetime(2026, 12, 1, 6),
    )
    assert cli.resolve_range(None, "2026-12-02", NOW)[0] == datetime(2026, 11, 26)
    for start, end in (("2026-12-03", "2026-12-02"), ("yesterday", None)):
        with pytest.raises(ValueError):
            cli.resolve_range(start, end, NOW)


# ----------------------------------------------------------------------
# The report
# ----------------------------------------------------------------------


def test_the_text_report_names_states_and_never_a_count() -> None:
    windows = [
        _w(0, "verified"),
        _w(1, "verified", lawful=("erased", "expired")),
        _w(2, "unsigned"),
        _w(3, "deletion", stream="receipts"),
        _w(4, "unsealed", stream="receipts"),
    ]
    text = cli.render(T0, T0 + timedelta(hours=5), windows, show_all=False, as_json=False)
    assert text.splitlines() == [
        "Checked 2026-12-01T00:00:00Z..2026-12-01T05:00:00Z",
        "2026-12-01T02:00:00Z..2026-12-01T03:00:00Z unsigned",
        "2026-12-01T03:00:00Z..2026-12-01T04:00:00Z deletion (receipts)",
        "2026-12-01T04:00:00Z..2026-12-01T05:00:00Z unsealed (receipts)",
        "5 windows: 2 verified, 1 unsigned, 1 unsealed, 1 deletion",
        cli.NEWEST_CHECKPOINT_NOTE,
    ]
    every = cli.render(T0, T0 + timedelta(hours=5), windows, show_all=True, as_json=False)
    assert "2026-12-01T01:00:00Z..2026-12-01T02:00:00Z verified (erased, expired)" in every
    empty = cli.render(T0, T0 + timedelta(hours=1), [], show_all=False, as_json=False)
    assert empty.splitlines()[1] == "0 windows"
    one = cli.render(T0, T0 + timedelta(hours=1), windows[:1], show_all=False, as_json=False)
    assert one.splitlines()[1] == "1 window: 1 verified"


def test_the_json_report_has_the_first_break_and_the_tally() -> None:
    windows = [_w(0, "covered"), _w(1, "signature"), _w(2, "chain")]
    out = json.loads(cli.render(T0, T0 + timedelta(hours=3), windows, show_all=True, as_json=True))
    assert out["from"] == "2026-12-01T00:00:00Z" and out["to"] == "2026-12-01T03:00:00Z"
    assert out["windows"][0] == {
        "start": "2026-12-01T00:00:00Z",
        "end": "2026-12-01T01:00:00Z",
        "state": "covered",
        "stream": "",
        "lawful": [],
    }
    assert out["tally"] == {"covered": 1, "chain": 1, "signature": 1}
    assert out["first_break"] == {
        "start": "2026-12-01T01:00:00Z",
        "state": "signature",
        "stream": "",
    }
    assert out["newest_checkpoint_note"] == cli.NEWEST_CHECKPOINT_NOTE
    clean = json.loads(cli.render(T0, T0, [_w(0, "verified")], show_all=False, as_json=True))
    assert clean["windows"] == [] and clean["first_break"] is None


# ----------------------------------------------------------------------
# Exit codes
# ----------------------------------------------------------------------


def _run(monkeypatch: pytest.MonkeyPatch, outcome: Any, *argv: str) -> int:
    def _connected(run: Any, **_: Any) -> Any:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr("server.cli._ch.run_connected", _connected)
    monkeypatch.setattr("server.cli._entrypoint._load_dotenv_like_the_container", lambda: None)
    from server.cli.app import main

    return main(["compliance", "verify-chain", *argv])


def test_every_window_intact_exits_zero(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    windows = [
        _w(0, "verified"),
        _w(1, "unsigned"),
        _w(2, "covered"),
        _w(3, "unsealed", stream="receipts"),
    ]
    assert _run(monkeypatch, windows) == 0
    assert "4 windows" in capsys.readouterr().out


def test_a_break_exits_one_and_names_the_first(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    windows = [_w(0, "late_insert", stream="audit"), _w(1, "deletion", stream="receipts")]
    assert _run(monkeypatch, windows, "--json") == 1
    err = capsys.readouterr().err
    assert "first break: 2026-12-01T00:00:00Z..2026-12-01T01:00:00Z late_insert (audit)" in err


@pytest.mark.parametrize(
    ("outcome", "named"),
    [
        (cli.KeyHistoryUnreadable("unread"), "unread"),
        (RuntimeError("query failed"), "query failed"),
        (SystemExit(2), "2"),
        (TimeoutError(), "TimeoutError"),  # no message: its kind is named
    ],
)
def test_an_unread_chain_exits_two(
    monkeypatch: pytest.MonkeyPatch, capsys, outcome: Any, named: str
) -> None:
    assert _run(monkeypatch, outcome) == 2
    assert capsys.readouterr().err.strip().endswith(f"could not be read: {named}")


def test_a_bad_range_exits_two_before_any_read(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    assert (
        _run(monkeypatch, AssertionError("no read"), "--from", "2026-12-03", "--to", "2026-12-02")
        == 2
    )
    assert "--from must be before --to" in capsys.readouterr().err


# ----------------------------------------------------------------------
# What a window's state is
# ----------------------------------------------------------------------


def _signer() -> tuple[Any, str]:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = Ed25519PrivateKey.from_private_bytes(bytes([7]) * 32)
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return private, audit_keys.vkey(public)


def _sign(cp: svc.Checkpoint, seq: int, private: Any) -> svc.Checkpoint:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    body = chain.note_text(cp, seq)
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    sig = struct.pack(">I", audit_keys.key_hash(public)) + private.sign(body.encode())
    note = f"{body}\n— {audit_keys.KEY_NAME} {base64.b64encode(sig).decode()}\n"
    return replace(cp, note=note, key_id="kid1")


def _chain(n: int, **receipts: Any) -> list[svc.Checkpoint]:
    """`n` windows sealed as the verifier seals them, with the receipt seal `receipts`."""
    out: list[svc.Checkpoint] = []
    prev_hash = before = ""
    for i in range(n):
        start = T0 + timedelta(hours=i)
        cp = replace(svc.seal(start, start + timedelta(hours=1), 1, "d", prev_hash), **receipts)
        cp = replace(cp, receipts_chain=chain.receipts_chain(before, cp))
        out.append(cp)
        prev_hash, before = cp.checkpoint_hash, cp.receipts_chain
    return out


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The chain as the store answers it: `cps` in the range, `before` and `ahead` before
    and after it, the audit rows each window recounts (`stats` by window start, one row of
    digest `d` by default) and the rows the walk finds altered."""
    private, vkey = _signer()
    state: dict[str, Any] = {
        "cps": [],
        "before": [],
        "ahead": [],
        "altered": [],
        "stats": {},
        "private": private,
        "receipts_from": None,
    }

    def _known() -> list[svc.Checkpoint]:
        return [*state["before"], *state["cps"], *state["ahead"]]

    async def _between(
        start: datetime, end: datetime | None, *, limit: int | None = None, **_: Any
    ) -> list[Any]:
        return state["cps"] if end is not None else state["ahead"][:limit]

    async def _latest(limit: int, *, before: datetime, **_: Any) -> list[Any]:
        return [cp for cp in state["before"] if cp.window_start < before][-limit:]

    async def _position(ws: datetime, **_: Any) -> int:
        return 1 + len({cp.window_start for cp in _known() if cp.window_start < ws})

    async def _receipts_before(ws: datetime, **_: Any) -> str:
        older = [cp.receipts_chain for cp in _known() if cp.window_start < ws]
        return next((c for c in reversed(older) if c), "")

    async def _receipts_from(**_: Any) -> datetime | None:
        return state["receipts_from"]

    async def _stats(windows: list[svc.Checkpoint], **_: Any) -> dict[datetime, tuple[int, str]]:
        return {cp.window_start: state["stats"].get(cp.window_start, (1, "d")) for cp in windows}

    async def _receipts(windows: list[svc.Checkpoint], **_: Any) -> dict[datetime, Any]:
        return {
            cp.window_start: chain.ReceiptObs(cp.receipt_count, cp.receipts_digest)
            for cp in windows
        }

    async def _page(span: Any, **_: Any) -> list[dict[str, Any]]:
        return list(state["altered"])

    async def _coverage(**_: Any) -> dict[str, Any]:
        return {"audit": None, "receipts": None}

    async def _keys() -> dict[str, str]:
        return {"kid1": vkey}

    monkeypatch.setattr(audit_repo, "checkpoints_between", _between)
    monkeypatch.setattr(audit_repo, "latest_checkpoints", _latest)
    monkeypatch.setattr(audit_repo, "chain_position", _position)
    monkeypatch.setattr(audit_repo, "receipts_chain_before", _receipts_before)
    monkeypatch.setattr(audit_markers, "receipts_from", _receipts_from)
    monkeypatch.setattr(audit_repo, "window_stats_many", _stats)
    monkeypatch.setattr(audit_markers, "receipt_stats_many", _receipts)
    monkeypatch.setattr(audit_repo, "verify_page", _page)
    monkeypatch.setattr(audit_markers, "expiry_coverage", _coverage)
    monkeypatch.setattr(chain_app, "public_keys", _keys)
    return state


async def _states(store: dict[str, Any], hours: int | None = None) -> list[tuple[str, str]]:
    """The states of the range from `T0`, `hours` long (one per window in it by default)."""
    end = T0 + timedelta(hours=len(store["cps"]) if hours is None else hours)
    found = await cli.check(T0, end, ch=None)  # type: ignore[arg-type]
    return [(w.state, w.stream) for w in found]


@pytest.mark.asyncio
async def test_unsigned_windows_are_covered_by_a_later_signature(store: dict[str, Any]) -> None:
    a, b, c = _chain(3)
    store["cps"] = [a, b, _sign(c, 3, store["private"])]
    assert await _states(store) == [("covered", ""), ("covered", ""), ("verified", "")]
    # signed only after the range: the windows are covered through the lookahead
    d = svc.seal(c.window_end, c.window_end + timedelta(hours=1), 1, "d", c.checkpoint_hash)
    store["cps"], store["ahead"] = [a, b, c], [_sign(d, 4, store["private"])]
    assert await _states(store) == [("covered", "")] * 3
    store["ahead"] = [d]
    assert await _states(store) == [("unsigned", "")] * 3


@pytest.mark.asyncio
async def test_a_later_signature_covers_receipt_seals_and_a_blanked_one_is_a_break(
    store: dict[str, Any],
) -> None:
    """A note signs the receipt chain, which chains every earlier receipt seal: unsigned
    windows that sealed receipts are covered by a later note. A writer who blanks one
    window's receipt seal and note, to rewrite its receipts unseen, breaks the receipt
    chain there, and blanking its receipt chain too breaks the next window's link."""
    a, b, c = _chain(3, receipt_count=2, receipts_digest="e" * 64)
    store["cps"] = [a, b, _sign(c, 3, store["private"])]
    assert await _states(store) == [("covered", ""), ("covered", ""), ("verified", "")]
    store["cps"][1] = replace(b, receipts_digest="")
    assert await _states(store) == [("unsigned", ""), ("chain", "receipts"), ("verified", "")]
    store["cps"][1] = replace(b, receipts_digest="", receipts_chain="")
    assert await _states(store) == [("unsigned", ""), ("unsigned", ""), ("chain", "receipts")]


@pytest.mark.asyncio
async def test_a_window_from_the_stream_start_without_a_receipt_seal_is_unsealed(
    store: dict[str, Any],
) -> None:
    """A window sealed from the receipt stream's start without its receipts (an older
    build still served, or they could not be read) reads `unsealed`, never `verified` or
    `covered`: no seal protects its receipts. An unsigned one stays `unsigned`; neither
    is a break."""
    a, b, c = _chain(3)
    store["receipts_from"] = b.window_start
    store["cps"] = [_sign(a, 1, store["private"]), b, _sign(c, 3, store["private"])]
    assert await _states(store) == [
        ("verified", ""),
        ("unsealed", "receipts"),
        ("unsealed", "receipts"),
    ]
    store["cps"] = [a, b, c]
    assert await _states(store) == [("unsigned", "")] * 3


@pytest.mark.asyncio
async def test_a_bad_note_a_broken_link_and_a_rewritten_row_are_breaks(
    store: dict[str, Any],
) -> None:
    a, b, c = _chain(3)
    store["cps"] = [_sign(a, 2, store["private"]), replace(b, prev_checkpoint_hash="f" * 64), c]
    assert await _states(store) == [("signature", ""), ("chain", ""), ("unsigned", "")]
    store["cps"] = [a, b, c]
    store["altered"] = [
        {
            "partition": 202612,
            "ts": b.window_start + timedelta(minutes=5),
            "event_type": "memory.set",
            "org": "acme",
            "namespace": "team",
            "actor": "alice@example.com",
            "subject": "{}",
            "request_id": "r1",
            "row_hash": "0" * 64,
        }
    ]
    assert await _states(store) == [("unsigned", ""), ("modification", "audit"), ("unsigned", "")]


@pytest.mark.asyncio
async def test_a_rewrite_with_its_checkpoints_recomputed_fails_as_signature(
    store: dict[str, Any],
) -> None:
    """A writer with database access rewrites a row with its hash, then recomputes its
    window's checkpoint and every later one so each link holds: no note can be signed
    again without the audit key, so each recomputed window fails as `signature`."""
    a, b, c = (_sign(cp, i, store["private"]) for i, cp in enumerate(_chain(3), 1))
    store["cps"] = [a, b, c]
    assert await _states(store) == [("verified", "")] * 3
    rewritten = svc.seal(b.window_start, b.window_end, 1, "d2", a.checkpoint_hash)
    b2 = replace(rewritten, note=b.note, key_id=b.key_id, receipts_chain=b.receipts_chain)
    c2 = replace(
        svc.seal(c.window_start, c.window_end, 1, "d", b2.checkpoint_hash),
        note=c.note,
        key_id=c.key_id,
        receipts_chain=c.receipts_chain,
    )
    store["cps"], store["stats"] = [a, b2, c2], {b.window_start: (1, "d2")}
    assert await _states(store) == [("verified", ""), ("signature", ""), ("signature", "")]


@pytest.mark.asyncio
async def test_checkpoints_deleted_from_the_range_end_break_its_last_window(
    store: dict[str, Any],
) -> None:
    """The first checkpoint after the range must follow the range's last: deleting the
    range's last checkpoint breaks the window before it, and so does relinking the next
    checkpoint past it, whose note was signed at a position one further on."""
    a, b, c, d = (_sign(cp, i, store["private"]) for i, cp in enumerate(_chain(4), 1))
    store["cps"], store["ahead"] = [a, b, c], [d]
    assert await _states(store) == [("verified", "")] * 3
    store["cps"] = [a, b]
    assert await _states(store, hours=3) == [("verified", ""), ("chain", "")]
    relinked = svc.seal(d.window_start, d.window_end, 1, "d", b.checkpoint_hash)
    d2 = replace(
        relinked,
        note=d.note,
        key_id=d.key_id,
        receipts_chain=chain.receipts_chain(b.receipts_chain, relinked),
    )
    store["ahead"] = [d2]
    assert await _states(store, hours=3) == [("verified", ""), ("chain", "")]


@pytest.mark.asyncio
async def test_a_range_with_no_checkpoint_breaks_only_when_the_chain_across_it_does(
    store: dict[str, Any],
) -> None:
    """A range that holds no checkpoint (inside one window, before the chain's first or
    after its newest) reads no window while the checkpoint after it follows the one before
    it; with the range's checkpoints deleted, it reads one `chain` report over the range."""
    a, b, c = (_sign(cp, i, store["private"]) for i, cp in enumerate(_chain(3), 1))
    inside = (a.window_start + timedelta(minutes=10), a.window_start + timedelta(minutes=20))
    store["before"], store["ahead"] = [a], [b]
    assert await cli.check(*inside, ch=None) == []  # type: ignore[arg-type]
    store["ahead"] = [c]
    found = await cli.check(b.window_start, b.window_end, ch=None)  # type: ignore[arg-type]
    assert [(w.start, w.end, w.state) for w in found] == [(b.window_start, b.window_end, "chain")]
    for store["before"], store["ahead"] in (([], [c]), ([a], [])):
        assert await cli.check(b.window_start, b.window_end, ch=None) == []  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_key_history_is_read_only_for_a_note_to_check(
    store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the key history unreadable, checkpoints that carry no note, in the range, after
    it or across a range that holds none, read as ever; a note among them cannot be checked,
    so the chain is unreadable."""

    async def _unread() -> None:
        return None

    monkeypatch.setattr(chain_app, "public_keys", _unread)
    a, b, c = _chain(3)
    signed_b, signed_c = _sign(b, 2, store["private"]), _sign(c, 3, store["private"])
    store["cps"], store["ahead"] = [a, b], [c]
    assert await _states(store) == [("unsigned", "")] * 2
    inside = (b.window_start + timedelta(minutes=10), b.window_start + timedelta(minutes=20))
    store["cps"], store["before"] = [], [a, b]
    assert await cli.check(*inside, ch=None) == []  # type: ignore[arg-type]
    store["ahead"] = [signed_c]
    with pytest.raises(cli.KeyHistoryUnreadable):
        await cli.check(*inside, ch=None)  # type: ignore[arg-type]
    for store["cps"], store["ahead"] in (([a, b], [signed_c]), ([a, signed_b], [c])):
        store["before"] = []
        with pytest.raises(cli.KeyHistoryUnreadable):
            await _states(store)


def test_an_sdk_compliance_command_keeps_the_server_parser(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Once the SDK names `compliance`, `compliance verify-chain` still runs here and its
    other words go to the SDK, and every command still builds its parser: the SDK's entry
    of the name is skipped, the server's parser listed."""
    from server.cli import app, login

    monkeypatch.setitem(login.SDK_COMMANDS, "compliance", "An SDK compliance command.")
    sent: list[list[str]] = []
    monkeypatch.setattr(app, "run_sdk_command", lambda argv: sent.append(argv) or 0)
    assert _run(monkeypatch, [_w(0, "verified")]) == 0
    assert app.main(["compliance", "export", "--out", "pack.zip"]) == 0
    assert sent == [["compliance", "export", "--out", "pack.zip"]]
    capsys.readouterr()
    for argv in (["--help"], ["doctor", "--help"]):
        with pytest.raises(SystemExit) as done:
            app.main(argv)
        assert done.value.code == 0
    out = capsys.readouterr().out
    assert "An SDK compliance command." not in out and "(verify-chain)" in out
