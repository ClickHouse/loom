"""The audit chain's receipt stream and signed notes: the record hash and its SQL mirror,
the receipt digest, the note text, how a recount is classified and split into statements,
and how a checkpoint is signed and checked. CH-free except the record hash, which runs on
clickhouse-local when the binary is installed."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import struct
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import audit_keys, secrets_at_rest
from server.insights.app import audit_chain as chain_app
from server.insights.domain import audit_chain as chain
from server.insights.domain import audit_checkpoints as svc
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit._audit_key_table import REFRESH_S, SEALING, Table, audit_key_table
from tests.unit.schema_ddl import column_names, columns

H = 3600
T0 = datetime(2026, 12, 1, 10, 0, 0)
MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Table]:
    yield from audit_key_table(monkeypatch)


def _receipt(**kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "receipt_id": "6f1c1b0e-3f5c-4d7a-9a51-0c1d2e3f4a5b",
        "ts": datetime(2026, 12, 1, 10, 15, 30),
        "org": "acme",
        "namespace": "team",
        "kind": "memory",
        "item_key": "k1",
        "version": 3,
        "content_sha256": "ab" * 32,
        "doc_version": 0,
        "chunk_idx": -1,
        "operation": "memory.get",
        "request_id": "r1",
        "run_id": "-",
        "actor": "alice@example.com",
        "token_id": "t1",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "consumer": "",
        "as_of_ns": 0,
        "bot": "",
        "person": "",
        "audience": [],
        "source_id": "",
        "leg": "indexed",
        "credential_mode": "",
        "op_digest": "",
        "rows": 0,
        "bytes": 0,
    }
    row.update(kw)
    return row


def _cp(start: datetime, *, receipts: int = 0, digest: str = "", prev: str = "") -> svc.Checkpoint:
    cp = svc.seal(start, start + timedelta(hours=1), 2, "d", prev)
    return replace(cp, receipt_count=receipts, receipts_digest=digest)


# ----------------------------------------------------------------------
# The record hash
# ----------------------------------------------------------------------


def test_the_hashed_columns_are_every_column_of_both_receipt_tables() -> None:
    """A column added to a receipt table without its place in the hash would leave its
    value unsealed; one removed would fail every seal."""
    for name in ("read_receipts", "read_receipts_private"):
        assert sorted(column_names(name)) == sorted(chain.RECEIPT_COLUMNS), name


def test_the_migration_constant_names_its_file() -> None:
    assert (MIGRATIONS / f"{chain.AUDIT_CHAIN_MIGRATION}_audit_chain_receipts.sql").is_file()
    assert f"'{chain.AUDIT_CHAIN_MIGRATION}_'" in chain.RECEIPTS_FROM_SQL


def test_no_value_can_move_a_field_boundary() -> None:
    """Every value is named and length-prefixed, audience entries too, so two rows whose
    texts concatenate alike hash apart, and a value moved to a field left out as zero
    is another field's."""
    base = chain.receipt_hash(_receipt())
    assert chain.receipt_hash(_receipt(audience=["ab"])) != chain.receipt_hash(
        _receipt(audience=["a", "b"])
    )
    assert chain.receipt_hash(_receipt(bot="a", person="")) != chain.receipt_hash(
        _receipt(bot="", person="a")
    )
    assert chain.receipt_hash(_receipt(ts=datetime(2026, 12, 1, 10, 15, 31))) != base
    # a naive time is UTC: the server's zone never enters the hash
    assert chain.receipt_hash(_receipt(ts=1796120130)) == base
    # a field holding its zero value is left out, but a change to or from it is seen
    assert chain.receipt_hash(_receipt(bot="0")) != base
    assert chain.receipt_hash(_receipt(rows=1)) != base
    assert chain.receipt_hash(_receipt(version=0)) != base


# The columns whose default is not their type's zero value. A column added later defaults
# to its zero value, so the receipts stored before it keep their hashes.
_NONZERO_DEFAULTS = {
    "ts",
    "receipt_id",
    "chunk_idx",
    "run_id",
    "agent",
    "user_id",
    "session_id",
    "leg",
}


def _zero_text(column_type: str) -> str:
    base = column_type.removeprefix("LowCardinality(")
    if base.startswith("UUID"):
        return "00000000-0000-0000-0000-000000000000"
    return "0" if base.startswith(("UInt", "Int", "DateTime")) else ""


def test_each_column_leaves_the_hash_at_its_types_zero_and_only_old_ones_default_past_it() -> None:
    for name in ("read_receipts", "read_receipts_private"):
        for column, spec in columns(name).items():
            column_type, _, default = spec.partition(" DEFAULT ")
            assert chain._ZERO_TEXT.get(column, "") == _zero_text(column_type), (name, column)
            if default and column not in _NONZERO_DEFAULTS:
                assert default in ("''", "0", "[]"), (name, column, default)


_ROWS = [
    _receipt(),
    _receipt(audience=["ab", "c"], person="Zoë", bot="helper", rows=7, bytes=1024),
    _receipt(item_key="ключ", chunk_idx=4, doc_version=2, audience=[""]),
    # zero values, and a string holding a number's zero text
    _receipt(receipt_id="00000000-0000-0000-0000-000000000000", version=0, chunk_idx=0, bot="0"),
]


def _setup(name: str, rows: list[dict[str, Any]]) -> list[str]:
    return [
        clickhouse_local.ddl(name),
        *(
            f"INSERT INTO loom.{name} ({', '.join(r)}) SELECT {', '.join(r)} "
            f"FROM format(JSONEachRow, $${_json(r)}$$)"
            for r in rows
        ),
    ]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
def test_the_record_hash_in_sql_is_the_python_one() -> None:
    for name in ("read_receipts", "read_receipts_private"):
        got = clickhouse_local.run(
            _setup(name, _ROWS), f"SELECT item_key, {chain.RECEIPT_HASH_SQL} AS h FROM loom.{name}"
        )
        assert sorted(g["h"] for g in got) == sorted(chain.receipt_hash(r) for r in _ROWS), name


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
def test_a_column_added_with_its_zero_default_keeps_every_stored_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receipts stored before a column was added read its default, its type's zero
    value, which the hash leaves out: every sealed digest still recounts."""
    before = sorted(chain.receipt_hash(r) for r in _ROWS)
    monkeypatch.setattr(chain, "RECEIPT_COLUMNS", (*chain.RECEIPT_COLUMNS, "note", "hops"))
    monkeypatch.setitem(chain._ZERO_TEXT, "hops", "0")  # a number's zero
    setup = [
        *_setup("read_receipts", _ROWS),
        "ALTER TABLE loom.read_receipts ADD COLUMN note String DEFAULT '', "
        "ADD COLUMN hops UInt32 DEFAULT 0",
    ]
    got = clickhouse_local.run(setup, f"SELECT {chain._hash_sql()} AS h FROM loom.read_receipts")
    assert sorted(g["h"] for g in got) == before
    assert sorted(chain.receipt_hash({**r, "note": "", "hops": 0}) for r in _ROWS) == before
    assert chain.receipt_hash({**_ROWS[0], "note": "x", "hops": 0}) not in before


def _json(r: dict[str, Any]) -> str:
    return json.dumps(
        {k: v.isoformat(sep=" ") if isinstance(v, datetime) else v for k, v in r.items()}
    )


# ----------------------------------------------------------------------
# The receipt digest and the statements of a recount
# ----------------------------------------------------------------------


def test_the_receipt_digest_is_over_every_bucket_in_order() -> None:
    empty = "".join(f"{b}:{svc.EMPTY_DIGEST}\n" for b in chain.BUCKETS)
    assert chain.receipts_digest({}) == hashlib.sha256(empty.encode()).hexdigest()
    obs = chain.receipt_obs([("3", 2, 1, "x"), ("a", 1, 1, "y")])
    assert (obs.count, obs.erased_seen) == (3, 1)
    assert obs.digest == chain.receipts_digest({"3": "x", "a": "y"})
    assert chain.receipt_obs([]) == chain.ReceiptObs(0, chain.receipts_digest({}), 0)


def test_contiguous_windows_share_a_statement_up_to_the_bound() -> None:
    a = _cp(T0, receipts=4, digest="x")
    b = _cp(T0 + timedelta(hours=1), receipts=5, digest="x")
    c = _cp(T0 + timedelta(hours=2), receipts=2, digest="x")
    gap = _cp(T0 + timedelta(hours=5), receipts=1, digest="x")
    big = _cp(T0 + timedelta(hours=6), receipts=50, digest="x")

    def receipts(cp: svc.Checkpoint) -> int:
        return cp.receipt_count

    assert chain.runs([a, b, c, gap, big], 10, receipts) == [[a, b], [c], [gap], [big]]
    assert chain.runs([a, b, c], 11, receipts) == [[a, b, c]]
    assert chain.runs([], 10, receipts) == []
    # the audit rows' runs count the rows each window sealed (2 each here)
    assert chain.runs([a, b, c, gap], 4, lambda cp: cp.row_count) == [[a, b], [c], [gap]]


def test_a_window_is_read_by_bucket_after_a_large_seal_or_with_none_to_go_by() -> None:
    assert not chain.seal_bucketed(0)
    assert not chain.seal_bucketed(chain.ONE_PASS_MAX)
    assert chain.seal_bucketed(chain.ONE_PASS_MAX + 1)
    assert chain.seal_bucketed(None)


def test_a_window_sealed_twice_holds_one_position() -> None:
    a, b = _cp(T0), _cp(T0 + timedelta(hours=1))
    assert chain.positions([a, a, b], 5) == [5, 5, 6]


def test_expiry_coverage_advances_a_window_at_a_time() -> None:
    assert chain.expiry_due(T0, None, H)
    assert not chain.expiry_due(None, None, H)
    assert not chain.expiry_due(T0 + timedelta(minutes=59), T0, H)
    assert chain.expiry_due(T0 + timedelta(hours=1), T0, H)
    assert chain.is_covered(T0, T0) and not chain.is_covered(T0 + timedelta(seconds=1), T0)
    assert not chain.is_covered(T0, None)


# ----------------------------------------------------------------------
# Classification
# ----------------------------------------------------------------------


def _verdict(
    audit: tuple[int, str] = (2, "d"),
    receipts: chain.ReceiptObs | None = None,
    *,
    sealed: tuple[int, str] = (3, "r"),
    coverage: dict[str, datetime | None] | None = None,
    signature: chain.Signature = "ok",
) -> chain.Verdict:
    cp = _cp(T0, receipts=sealed[0], digest=sealed[1])
    return chain.classify_window(cp, audit, receipts, coverage or {}, signature)


def test_each_stream_is_classified_against_its_own_seal() -> None:
    ok = chain.ReceiptObs(3, "r")
    assert _verdict(receipts=ok).state == "verified"
    assert _verdict(receipts=ok, signature="none").state == "unsigned"
    assert _verdict(receipts=ok, signature="unchecked").state == "verified"
    assert _verdict((1, "d"), ok).breaks[0]["stream"] == "audit"
    found = _verdict(receipts=chain.ReceiptObs(2, "q"))
    assert (found.state, found.breaks[0]["stream"]) == ("deletion", "receipts")
    assert (found.breaks[0]["sealed_count"], found.breaks[0]["observed_count"]) == (3, 2)
    assert _verdict(receipts=chain.ReceiptObs(3, "q")).state == "modification"
    assert _verdict(receipts=chain.ReceiptObs(4, "q")).state == "late_insert"
    bad = _verdict(receipts=ok, signature="bad")
    assert bad.state == "signature" and bad.breaks == (
        {"window_start": T0.isoformat(), "kind": "signature", "stream": ""},
    )
    # a stream break comes before the note's
    assert _verdict((1, "d"), ok, signature="bad").state == "deletion"


def test_an_erased_receipt_is_lawful_and_retention_makes_fewer_lawful() -> None:
    erased = _verdict(receipts=chain.ReceiptObs(3, "r", erased_seen=1))
    assert (erased.state, erased.removals) == ("verified", frozenset({"erased"}))
    end = T0 + timedelta(hours=1)
    expired = _verdict((0, ""), chain.ReceiptObs(0, "q"), coverage={"audit": end, "receipts": end})
    assert (expired.state, expired.removals) == ("verified", frozenset({"expired"}))
    # coverage short of the window's end leaves it a deletion
    early = {"receipts": end - timedelta(seconds=1)}
    assert _verdict(receipts=chain.ReceiptObs(0, "q"), coverage=early).state == "deletion"
    # coverage never excuses a changed record or a late one
    covered = {"receipts": end}
    assert _verdict(receipts=chain.ReceiptObs(3, "q"), coverage=covered).state == "modification"


@pytest.mark.parametrize(
    ("observed", "kinds"),
    [
        ((2, "d"), []),
        ((1, "d"), ["deletion"]),
        ((2, "x"), ["modification"]),
        ((3, "d"), ["late_insert"]),
    ],
)
def test_a_window_with_no_receipt_seal_classifies_its_audit_rows_as_before(
    observed: tuple[int, str], kinds: list[str]
) -> None:
    """Outside coverage the audit stream reads on its count and digest alone, as the
    previous build reads it (fewer rows a deletion, more a late insert, another digest a
    modification), so that build and this one agree on every window."""
    verdict = chain.classify_window(_cp(T0), observed, chain.ReceiptObs(9, "z"), {}, "none")
    assert [b["kind"] for b in verdict.breaks] == kinds
    assert {b["stream"] for b in verdict.breaks} <= {"audit"}


def test_the_checkpoint_hash_leaves_out_the_receipt_seal_and_the_note() -> None:
    cp = svc.seal(T0, T0 + timedelta(hours=1), 2, "d", "p")
    sealed = replace(cp, receipt_count=4, receipts_digest="x", note="n", key_id="k")
    assert sealed.checkpoint_hash == svc.checkpoint_hash(T0, T0 + timedelta(hours=1), 2, "d", "p")
    assert chain.recomputes(sealed) and svc.chain_breaks([sealed]) == []


def _chained(*cps: svc.Checkpoint, before: str = "") -> list[svc.Checkpoint]:
    """`cps` with their receipt chains, as the verifier seals them."""
    out = []
    for cp in cps:
        cp = replace(cp, receipts_chain=chain.receipts_chain(before, cp))
        out.append(cp)
        before = cp.receipts_chain
    return out


def _three(**b: Any) -> list[svc.Checkpoint]:
    """Three chained windows, the middle one sealed with `b`."""
    a = _cp(T0)
    mid = _cp(T0 + timedelta(hours=1), prev=a.checkpoint_hash, **b)
    return _chained(a, mid, _cp(T0 + timedelta(hours=2), prev=mid.checkpoint_hash))


def test_a_later_signature_covers_the_windows_chained_to_it() -> None:
    a, b, c = _three()
    links = chain.receipt_links([a, b, c], "")
    assert links == [True] * 3
    assert chain.covered_by_signature([a, b, c], ["none", "none", "ok"], links) == [
        True,
        True,
        False,
    ]
    assert chain.covered_by_signature([a, b, c], ["none", "none", "none"], links) == [False] * 3
    broken = replace(c, prev_checkpoint_hash="f" * 64)
    assert chain.covered_by_signature([a, b, broken], ["none", "none", "ok"], links) == [False] * 3
    assert chain.covered_by_signature([a, b, c], ["none", "ok", "none"], links) == [
        True,
        False,
        False,
    ]
    assert chain.covered_by_signature([], [], []) == []


def test_a_later_signature_vouches_for_the_receipt_seals_chained_to_it() -> None:
    """A note signs the receipt chain, which chains every earlier receipt seal as
    `checkpoint_hash` chains the audit fields: an unsigned window that sealed receipts is
    covered too, and a seal blanked or rewritten breaks a link, so no window before it is
    covered and the break is reported."""
    sealed = _three(receipts=3, digest="e" * 64)
    links = chain.receipt_links(sealed, "")
    assert links == [True] * 3
    assert chain.covered_by_signature(sealed, ["none", "none", "ok"], links) == [
        True,
        True,
        False,
    ]
    a, b, c = sealed
    for forged in (
        [a, replace(b, receipts_digest=""), c],  # the seal blanked: its own link breaks
        [a, replace(b, receipts_digest="", receipts_chain=""), c],  # with it the next one's
        [a, replace(b, receipts_digest="f" * 64), c],
    ):
        links = chain.receipt_links(forged, "")
        assert links.count(False) == 1
        assert chain.covered_by_signature(forged, ["none", "none", "ok"], links) == [False] * 3


def test_the_receipt_chain_goes_on_past_a_window_the_previous_build_sealed() -> None:
    """A window the previous build sealed holds no receipt chain and no receipt seal: the
    next window chains to the one before it, and so links, from the anchor before the
    first window too."""
    a, b, c = _three(receipts=3, digest="e" * 64)
    older = _cp(c.window_end, prev=c.checkpoint_hash)
    (d,) = _chained(_cp(older.window_end, prev=older.checkpoint_hash), before=c.receipts_chain)
    assert chain.receipt_links([b, c, older, d], a.receipts_chain) == [True] * 4
    assert chain.receipts_chain_tip([b, c, older], "") == c.receipts_chain
    assert chain.receipts_chain_tip([older], a.receipts_chain) == a.receipts_chain
    assert chain.receipt_links([b, c, older, d], "") == [False, True, True, True]
    # a receipt seal with no chain is no previous build's
    assert chain.receipt_links([replace(b, receipts_chain="")], a.receipts_chain) == [False]


# ----------------------------------------------------------------------
# Notes
# ----------------------------------------------------------------------


def test_the_note_text_names_the_window_its_position_and_both_seals() -> None:
    (cp,) = _chained(_cp(T0, receipts=4, digest="e" * 64), before="c" * 64)
    assert (
        cp.receipts_chain
        == hashlib.sha256(f"{'c' * 64}\n1796119200\n4\n{'e' * 64}\n".encode()).hexdigest()
    )
    assert chain.note_text(cp, 7) == (
        "loom-audit-checkpoint/v1\n1796119200\n1796122800\n7\n"
        f"{cp.checkpoint_hash}\n4\n{'e' * 64}\n{cp.receipts_chain}\n"
    )
    # no receipt seal: no blank line inside the text
    assert "\n\n" not in chain.note_text(_cp(T0), 1)
    assert chain.note_body("a\nb\n\n— sig\n") == "a\nb\n"
    assert chain.note_body("a\nb\n\n\n— sig\n") == "a\nb\n\n"
    assert chain.note_body("a\nb\n") == ""


def _key(seed: int) -> tuple[Any, str]:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return private, audit_keys.vkey(public)


def _signed(body: str, private: Any) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    sig = struct.pack(">I", audit_keys.key_hash(public)) + private.sign(body.encode())
    return f"{body}\n— {audit_keys.KEY_NAME} {base64.b64encode(sig).decode()}\n"


@pytest.mark.parametrize("digest", ["", "e" * 64])
def test_a_note_verifies_under_the_key_it_names_and_for_this_window_only(digest: str) -> None:
    (k1, v1), (k2, v2) = _key(1), _key(2)
    keys = {"kid1": v1, "kid2": v2}
    cp = _cp(T0, receipts=4 if digest else 0, digest=digest)
    signed = replace(cp, note=_signed(chain.note_text(cp, 3), k1), key_id="kid1")
    assert chain_app.signature(signed, 3, keys) == "ok"
    assert chain_app.signature(signed, 4, keys) == "bad"  # another position
    assert chain_app.signature(replace(signed, key_id="kid2"), 3, keys) == "bad"
    assert chain_app.signature(replace(signed, key_id="gone"), 3, keys) == "bad"
    assert chain_app.signature(replace(signed, receipt_count=5), 3, keys) == "bad"
    assert chain_app.signature(replace(signed, receipts_chain="f" * 64), 3, keys) == "bad"
    by_other = replace(signed, note=_signed(chain.note_text(cp, 3), k2))
    assert chain_app.signature(by_other, 3, keys) == "bad"
    # its signature lines stripped, with or without the blank line before them
    for stripped in (chain.note_text(cp, 3), chain.note_text(cp, 3) + "\n"):
        assert chain_app.signature(replace(signed, note=stripped), 3, keys) == "bad"
    # a blank line added after the text, unsigned or signed: the signed text is not this one
    added = signed.note.replace("\n\n", "\n\n\n", 1)
    assert chain_app.signature(replace(signed, note=added), 3, keys) == "bad"
    longer = _signed(chain.note_text(cp, 3) + "\n", k1)
    assert chain_app.signature(replace(signed, note=longer), 3, keys) == "bad"
    assert chain_app.signature(cp, 3, keys) == "none"
    assert chain_app.signature(signed, 3, None) == "unchecked"


@pytest.mark.asyncio
async def test_a_checkpoint_is_signed_by_the_key_read_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[tuple[str, Any]] = []

    async def _active() -> Any:
        return audit_keys.AuditKey("kid1", b"\x00" * 32, T0, None)

    async def _sign(body: str, *, kids: Any = None) -> str:
        calls.append((body, kids))
        return body + "\n— sig\n"

    monkeypatch.setattr(audit_keys, "active", _active)
    monkeypatch.setattr(audit_keys, "sign_note", _sign)
    cp = _cp(T0)
    signed = await chain_app.sign(cp, 2)
    assert calls == [(chain.note_text(cp, 2), ["kid1"])]
    assert (signed.key_id, signed.note) == ("kid1", chain.note_text(cp, 2) + "\n— sig\n")
    assert signed.checkpoint_hash == cp.checkpoint_hash

    async def _unavailable() -> Any:
        raise audit_keys.AuditKeyUnavailable()

    monkeypatch.setattr(audit_keys, "active", _unavailable)
    with caplog.at_level(logging.WARNING):
        assert await chain_app.sign(cp, 2) == cp
    assert "sealed unsigned" in caplog.text


@pytest.mark.asyncio
async def test_an_unread_key_history_leaves_every_note_unchecked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fails() -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(audit_keys, "public_keys", _fails)
    assert await chain_app.public_keys() is None


def _fresh(coro: Any) -> Any:
    audit_keys._reset_for_tests()  # each call reads the key table as a fresh process would
    return asyncio.run(coro)


def test_notes_verify_after_a_reseal_restore_and_a_rotation(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore onto new roots reseals the audit key, which keeps its id and public half,
    and a rotation keeps the retired key's public half: every note of the chain, signed
    before and after both, still checks under the key history."""
    first = _fresh(audit_keys.ensure())
    a = _fresh(chain_app.sign(_cp(T0), 1))
    # the key resealed under a sealing root, and the signing root replaced, as a restore
    # onto a deployment with new roots leaves it
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    secrets_at_rest.set_seal_target(True)
    assert _fresh(audit_keys.reseal(dry_run=False, ch=table)) == (1, [])
    monkeypatch.setattr(settings, "jwt_secret", "x" * 40)
    b = _fresh(chain_app.sign(_cp(T0 + timedelta(hours=1), prev=a.checkpoint_hash), 2))
    second = _fresh(audit_keys.rotate())
    table.ahead = timedelta(seconds=2 * REFRESH_S + 1)
    c = _fresh(chain_app.sign(_cp(T0 + timedelta(hours=2), prev=b.checkpoint_hash), 3))
    assert [cp.key_id for cp in (a, b, c)] == [first, first, second]
    keys = _fresh(chain_app.public_keys())
    assert keys is not None and list(keys) == [first, second]
    assert [chain_app.signature(cp, seq, keys) for seq, cp in enumerate((a, b, c), 1)] == ["ok"] * 3


def _signed_note_verify(note: str, vkey: str) -> bool:
    """A signed note checked as the signed-note format reads it, with nothing of
    `server.core.audit_keys`: the verifier key's name, key hash and Ed25519 key; the text up
    to the last blank line; a signature line by that name whose first four bytes are the
    key hash, then the signature over the text."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    name, key_hash, encoded = vkey.split("+", 2)
    key = base64.b64decode(encoded)
    assert key[0] == 1  # the Ed25519 algorithm byte
    assert hashlib.sha256(name.encode() + b"\n" + key).digest()[:4].hex() == key_hash
    text, blank, block = note.rpartition("\n\n")
    if not blank:
        return False
    for line in block.splitlines():
        signer, _, sig = line.removeprefix("\u2014 ").partition(" ")
        raw = base64.b64decode(sig)
        if signer == name and raw[:4].hex() == key_hash:
            try:
                Ed25519PublicKey.from_public_bytes(key[1:]).verify(raw[4:], (text + "\n").encode())
            except InvalidSignature:
                return False
            return True
    return False


@pytest.mark.parametrize("digest", ["", "e" * 64])
def test_a_checkpoint_note_verifies_under_an_independent_signed_note_verifier(
    table: Table, digest: str
) -> None:
    _fresh(audit_keys.ensure())
    cp = _cp(T0, receipts=4 if digest else 0, digest=digest)
    signed = _fresh(chain_app.sign(cp, 5))
    keys = _fresh(chain_app.public_keys())
    assert keys is not None
    assert _signed_note_verify(signed.note, keys[signed.key_id])
    assert signed.note.startswith(chain.note_text(cp, 5) + "\n")
    altered = signed.note.replace(f"\n5\n{cp.checkpoint_hash}", f"\n6\n{cp.checkpoint_hash}")
    assert altered != signed.note and not _signed_note_verify(altered, keys[signed.key_id])
