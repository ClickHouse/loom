"""The audit key (`server.core.audit_keys`) over a fake `loom.audit_keys`: a note it signs
verifies with the public half alone, in the signed-note format; signing fails closed; a
rotation signs from two keyring intervals on and the retired key co-signs for its grace, then
loses its private half while its public half still verifies; a reseal or a root replacement
keeps it signing; and two processes ensuring at once make one key."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import time
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta, tzinfo
from typing import Any

import pytest

from server.core import audit_keys, datetimes, secrets_at_rest
from server.core.audit_keys import AuditKeyGone, AuditKeyUnavailable
from server.settings import settings
from tests.unit._audit_key_table import REFRESH_S, SEALING, SEALING_FIRST, Table, audit_key_table
from tests.unit.clock_fake import ManualClock
from tests.unit.schema_ddl import column_names


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Table]:
    yield from audit_key_table(monkeypatch)


def _run(coro: Any) -> Any:
    audit_keys._reset_for_tests()  # each call reads the table as a fresh process would
    return asyncio.run(coro)


def _vkeys() -> dict[str, str]:
    return dict(_run(audit_keys.public_keys()))


def test_the_writers_carry_every_column_of_the_table() -> None:
    """A re-insert that omits a column lands its default over the stored value."""
    assert [*audit_keys._COLUMNS, "version"] == column_names("audit_keys")


def test_key_hash_and_verifier_key_follow_the_signed_note_format() -> None:
    public = bytes(range(32))
    assert audit_keys.key_hash(public) == 0xE5DB9B95
    assert (
        audit_keys.vkey(public)
        == "loom.audit+e5db9b95+AQABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4f"
    )


def test_a_signed_note_verifies_with_the_public_half_alone(table: Table) -> None:
    kid = _run(audit_keys.ensure(keep=()))
    assert kid and kid.startswith("ak-")
    note = _run(audit_keys.sign_note("erased 3 rows\n"))
    body, _, block = note.partition("\n\n")
    assert body == "erased 3 rows"
    assert block.startswith("\u2014 loom.audit ") and block.endswith("\n")
    raw = base64.b64decode(block.removeprefix("\u2014 loom.audit ").strip())
    public = base64.b64decode(table.newest()[0]["public_key"])
    assert int.from_bytes(raw[:4], "big") == audit_keys.key_hash(public)
    vkey = _vkeys()[kid]
    assert audit_keys.verify_note(note, [vkey])
    assert not audit_keys.verify_note(note.replace("3 rows", "4 rows"), [vkey])
    assert not audit_keys.verify_note("erased 3 rows\n", [vkey])
    assert not audit_keys.verify_note(note, [audit_keys.vkey(bytes(32))])
    assert not audit_keys.verify_note(note, [])
    assert not audit_keys.verify_note(note, [vkey.replace("loom.audit", "loom.other")])


@pytest.mark.parametrize(
    "mangle",
    [
        lambda n: n[:-1],  # the block does not end in a newline
        lambda n: n.replace("\u2014 ", "- "),  # not a signature line
        lambda n: n.replace("loom.audit ", "loom.audit !!!"),  # not base64
        lambda n: n + "\u2014 loom.audit AAAA\n",  # too short to hold a key hash
        lambda n: n.replace("\n\n", "\n"),  # no signature block
    ],
)
def test_a_malformed_signature_block_does_not_verify(table: Table, mangle: Any) -> None:
    kid = _run(audit_keys.ensure(keep=()))
    note = _run(audit_keys.sign_note("text\n"))
    assert not audit_keys.verify_note(mangle(note), [_vkeys()[kid]])


def test_a_bad_line_by_a_given_key_fails_the_note_and_another_keys_line_is_skipped(
    table: Table,
) -> None:
    kid = _run(audit_keys.ensure(keep=()))
    note = _run(audit_keys.sign_note("text\n"))
    vkey = _vkeys()[kid]
    line = note.partition("\n\n")[2]
    raw = bytearray(base64.b64decode(line.removeprefix("\u2014 loom.audit ").strip()))
    other = bytes([raw[0] ^ 1]) + bytes(raw[1:])  # another key's hash
    raw[-1] ^= 1  # a bad signature by this key
    bad = f"\u2014 loom.audit {base64.b64encode(bytes(raw)).decode()}\n"
    skipped = f"\u2014 loom.audit {base64.b64encode(other).decode()}\n"
    assert not audit_keys.verify_note(note + bad, [vkey])
    assert audit_keys.verify_note(note + skipped, [vkey])
    assert not audit_keys.verify_note("text\n\n" + skipped, [vkey])


def test_signing_fails_closed(table: Table, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.sign_note("text\n"))
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.active())
    assert _run(audit_keys.ready()) is False
    _run(audit_keys.ensure(keep=()))
    assert _run(audit_keys.ready()) is True
    # The root it was sealed under is gone from this process.
    monkeypatch.setattr(settings, "sealing_secret", "x" * 40)
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.sign_note("text\n"))
    assert _run(audit_keys.ready()) is False
    monkeypatch.setattr(settings, "sealing_secret", SEALING_FIRST)
    table.fail = True
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.sign_note("text\n"))
    assert _run(audit_keys.ready()) is False


def test_a_body_without_its_newline_or_an_empty_kid_list_is_refused(table: Table) -> None:
    _run(audit_keys.ensure(keep=()))
    with pytest.raises(ValueError, match="ends in a newline"):
        _run(audit_keys.sign_note("text"))
    with pytest.raises(ValueError, match="names no key"):
        _run(audit_keys.sign_note("text\n", kids=[]))
    with pytest.raises(AuditKeyGone):
        _run(audit_keys.sign_note("text\n", kids=["ak-unknown"]))


def test_a_rotation_signs_later_and_the_retired_key_co_signs_for_its_grace(table: Table) -> None:
    first = _run(audit_keys.ensure(keep=()))
    assert _run(audit_keys.ensure(keep=())) is None  # one active: nothing made
    second = _run(audit_keys.rotate())
    rows = {r["kid"]: r for r in table.newest()}
    lead = rows[second]["activate_at"] - rows[second]["created_at"]
    assert lead == timedelta(seconds=2 * REFRESH_S)
    assert rows[first]["retired_at"] == rows[second]["activate_at"]
    assert _run(audit_keys.active()).kid == first
    vkeys = _vkeys()
    assert list(vkeys) == [first, second]
    early = _run(audit_keys.sign_note("before\n"))
    assert audit_keys.verify_note(early, [vkeys[first]])
    assert not audit_keys.verify_note(early, [vkeys[second]])

    table.ahead = timedelta(seconds=2 * REFRESH_S + 1)
    assert _run(audit_keys.active()).kid == second
    both = _run(audit_keys.sign_note("rotated\n", kids=[first, second]))
    assert audit_keys.verify_note(both, [vkeys[first]])
    assert audit_keys.verify_note(both, [vkeys[second]])
    assert _run(audit_keys.ensure(keep=())) is None
    assert table.executed == []  # within the grace: nothing blanked

    table.ahead += timedelta(seconds=audit_keys._RETIRED_SIGN_GRACE_S)
    assert _run(audit_keys.ensure(keep=())) is None
    blanked = {r["kid"]: r for r in table.newest()}[first]
    assert blanked["sealed_private"] == "" and blanked["public_key"] == rows[first]["public_key"]
    ((sql, params),) = table.executed
    assert sql.startswith("DELETE FROM loom.audit_keys WHERE kid = {kid:String}")
    assert params == {"kid": first, "version": blanked["version"]}
    assert [r["sealed_private"] for r in table.versions if r["kid"] == first] == [""]
    with pytest.raises(AuditKeyGone):
        _run(audit_keys.sign_note("late\n", kids=[first]))
    # Its public half stays: every earlier note still verifies.
    assert audit_keys.verify_note(early, [_vkeys()[first]])


def test_a_retired_key_a_signer_still_needs_keeps_its_private_part(table: Table) -> None:
    """Fails when a key past its grace is blanked while the governance journal still signs
    under it, which must co-sign the record of its rotation; or while the caller could not
    tell (`keep` None)."""
    first = _run(audit_keys.ensure(keep=()))
    _run(audit_keys.rotate())
    table.ahead = timedelta(seconds=2 * REFRESH_S + 1 + audit_keys._RETIRED_SIGN_GRACE_S)
    assert _run(audit_keys.ensure(keep=None)) is None
    assert _run(audit_keys.ensure(keep=[first])) is None
    assert table.executed == []
    _run(audit_keys.sign_note("rotated late\n", kids=[first]))
    _run(audit_keys.ensure(keep=()))
    with pytest.raises(AuditKeyGone):
        _run(audit_keys.sign_note("too late\n", kids=[first]))


def test_a_reseal_and_a_root_replacement_keep_the_key_signing(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    kid = _run(audit_keys.ensure(keep=()))
    sealed = table.newest()[0]["sealed_private"]
    assert secrets_at_rest.sealed_root("audit_key", sealed) == "sealing"
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    monkeypatch.setattr(settings, "sealing_secret_previous", SEALING_FIRST)
    assert secrets_at_rest.sealed_root("audit_key", sealed) == "sealing_previous"
    assert _run(audit_keys.reseal(dry_run=True, ch=table)) == (1, [])
    assert table.newest()[0]["sealed_private"] == sealed
    assert _run(audit_keys.reseal(dry_run=False, ch=table)) == (1, [])
    resealed = table.newest()[0]
    assert secrets_at_rest.sealed_root("audit_key", resealed["sealed_private"]) == "sealing"
    assert [r["version"] for r in table.versions] == [resealed["version"]]
    assert _run(audit_keys.reseal(dry_run=False, ch=table)) == (0, [])
    # The signing root replaced with no previous one: the key still opens.
    monkeypatch.setattr(settings, "jwt_secret", "x" * 40)
    note = _run(audit_keys.sign_note("text\n"))
    # The sealing root replaced, the old one kept as previous: it still opens.
    monkeypatch.setattr(settings, "sealing_secret", "t" * 40)
    monkeypatch.setattr(settings, "sealing_secret_previous", SEALING)
    assert audit_keys.verify_note(_run(audit_keys.sign_note("text\n")), [_vkeys()[kid]])
    assert audit_keys.verify_note(note, [_vkeys()[kid]])
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    assert _run(audit_keys.reseal(dry_run=True, ch=table)) == (0, [kid])


def test_a_reseal_moves_a_retired_key_still_in_its_grace(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reseal skips a key the inventory leaves out: its private half would
    stay under a root the deployment is retiring."""
    _run(audit_keys.ensure(keep=()))
    _run(audit_keys.rotate())
    table.ahead = timedelta(seconds=2 * REFRESH_S + 1)
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    monkeypatch.setattr(settings, "sealing_secret_previous", SEALING_FIRST)
    assert _run(audit_keys.reseal(dry_run=False, ch=table)) == (2, [])
    roots = {secrets_at_rest.sealed_root("audit_key", r["sealed_private"]) for r in table.newest()}
    assert roots == {"sealing"}


def test_only_a_reseal_that_writes_takes_the_lease_and_it_reads_the_keys_again_under_it(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run, or a reseal with no key to move, waits for the audit key's lease
    behind a rotation or the upkeep, or when a reseal writes what it read before it held the
    lease: here another reseal moved the key while this one waited for it."""
    _run(audit_keys.ensure(keep=()))
    taken: list[float] = []

    @contextlib.asynccontextmanager
    async def after_another_reseal(ch: Any, wait_s: float) -> AsyncIterator[None]:
        taken.append(wait_s)
        row = table.newest()[0]
        moved = secrets_at_rest.resealed("audit_key", row["sealed_private"])
        table.versions.append(row | {"version": time.time_ns(), "sealed_private": moved})
        yield

    monkeypatch.setattr(audit_keys, "_held", after_another_reseal)
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    monkeypatch.setattr(settings, "sealing_secret_previous", SEALING_FIRST)
    assert _run(audit_keys.reseal(dry_run=True, ch=table)) == (1, [])
    assert taken == []
    assert _run(audit_keys.reseal(dry_run=False, ch=table)) == (0, [])
    assert taken == [120] and table.executed == []
    assert _run(audit_keys.reseal(dry_run=False, ch=table)) == (0, [])
    assert taken == [120]


def test_two_processes_ensuring_at_once_make_one_key(table: Table) -> None:
    async def both() -> list[str | None]:
        return list(await asyncio.gather(audit_keys.ensure(keep=()), audit_keys.ensure(keep=())))

    made = _run(both())
    assert len([m for m in made if m]) == 1
    assert len(table.newest()) == 1


def test_a_rotation_before_the_first_key_leaves_ensure_nothing_to_make(table: Table) -> None:
    """A key made beside the waiting one would stop signing once that one activates, and
    nothing would retire it."""
    kid = _run(audit_keys.rotate())
    assert _run(audit_keys.ensure(keep=())) is None
    assert [r["kid"] for r in table.newest()] == [kid]
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.active())
    table.ahead = timedelta(seconds=2 * REFRESH_S + 1)
    assert _run(audit_keys.active()).kid == kid
    assert _run(audit_keys.ensure(keep=())) is None


@pytest.mark.parametrize("ahead_s", [600, -600])
def test_the_first_key_is_stamped_on_the_stores_clock(table: Table, ahead_s: int) -> None:
    """An empty table's read has no row to carry the store's clock, so the clock is read
    alone: the first key activates at the store's time, and signs at once whether the
    store is ahead of this host or behind it."""
    table.ahead = timedelta(seconds=ahead_s)
    kid = _run(audit_keys.ensure(keep=()))
    [row] = table.newest()
    assert abs(row["activate_at"] - table.now()) < timedelta(seconds=5)
    assert _run(audit_keys.active()).kid == kid


@pytest.mark.parametrize("forward", [True, False])
def test_a_wall_clock_step_between_reads_moves_no_key(
    table: Table, monkeypatch: pytest.MonkeyPatch, forward: bool
) -> None:
    """Between two reads a view counts the store's time on this host's monotonic clock, so
    a step of the wall clock neither starts a waiting key early nor keeps a retired key
    signing."""
    first = _run(audit_keys.ensure(keep=()))
    second = _run(audit_keys.rotate())
    step = timedelta(seconds=2 * REFRESH_S + 1)
    if not forward:
        table.ahead = step  # the second key signs and the first is retired
    signing = first if forward else second
    moved = step if forward else -step

    class Stepped(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Stepped:
            return super().now(tz) + moved

    async def read_then_step() -> tuple[str, str]:
        before = (await audit_keys.active()).kid
        # This host's wall clock steps past the rotation, or back before it.
        monkeypatch.setattr(datetimes, "datetime", Stepped)
        return before, (await audit_keys.active()).kid

    assert _run(read_then_step()) == (signing, signing)


def test_a_view_counts_the_stores_time_on_until_its_next_read(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a view stops the store's time at its read, or counts it backwards: a key
    due 10 s after the read signs 15 s on, from the same view."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(audit_keys, "elapsed_s", clock)
    first = _run(audit_keys.ensure(keep=()))
    second = _run(audit_keys.rotate())
    table.ahead = timedelta(seconds=2 * REFRESH_S - 10)  # the second key activates 10 s on

    async def read_then_wait() -> tuple[str, str]:
        before = (await audit_keys.active()).kid
        clock.advance(15)  # within the refresh interval: the view is not read again
        table.fail = True  # nor could it be
        return before, (await audit_keys.active()).kid

    assert _run(read_then_wait()) == (first, second)


@pytest.mark.parametrize("keyed", [True, False])
def test_a_read_that_brings_no_store_time_signs_and_makes_nothing(
    table: Table, monkeypatch: pytest.MonkeyPatch, keyed: bool
) -> None:
    """A view counts time from the store's clock alone: when the read answers none, on its
    rows or on the clock read an empty table takes, no key signs and no key is made."""
    if keyed:
        _run(audit_keys.ensure(keep=()))
    versions = list(table.versions)
    monkeypatch.setattr(table, "now", lambda: None)
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.active())
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.ensure(keep=()))
    assert table.versions == versions
