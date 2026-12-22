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
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import audit_keys, leases, secrets_at_rest
from server.core import ch as ch_module
from server.core.audit_keys import AuditKeyGone, AuditKeyUnavailable
from server.settings import settings
from tests.unit.schema_ddl import column_names

SIGNING = "j" * 40
SEALING_FIRST = "f" * 40
SEALING = "s" * 40
REFRESH_S = 30


class Table:
    """`loom.audit_keys` as ReplacingMergeTree(version) answers under FINAL, on a clock
    the test moves."""

    def __init__(self) -> None:
        self.versions: list[dict[str, Any]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.ahead = timedelta(0)
        self.fail = False

    def now(self) -> datetime:
        return datetime.now(UTC).replace(tzinfo=None) + self.ahead

    def newest(self) -> list[dict[str, Any]]:
        by_kid: dict[str, dict[str, Any]] = {}
        for row in self.versions:
            if row["kid"] not in by_kid or row["version"] >= by_kid[row["kid"]]["version"]:
                by_kid[row["kid"]] = row
        return sorted(by_kid.values(), key=lambda r: (r["activate_at"], r["kid"]))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        await asyncio.sleep(0)
        if self.fail:
            raise ConnectionError("store down")
        assert sql == audit_keys._READ_SQL, sql
        return [r | {"server_now": self.now()} for r in self.newest()]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        await asyncio.sleep(0)
        assert table == audit_keys.TABLE
        # The real client takes the column list from the first row and refuses a row
        # whose keys differ from it.
        assert all(set(row) == set(rows[0]) for row in rows), rows
        for row in rows:
            assert set(row) <= {*audit_keys._COLUMNS, "version"}, row
            self.versions.append({"version": time.time_ns()} | row)

    async def execute(self, sql: str, params: dict[str, Any], **_: Any) -> None:
        self.executed.append((sql, params))
        self.versions = [
            r
            for r in self.versions
            if not (r["kid"] == params["kid"] and r["version"] < params["version"])
        ]


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Table]:
    """The fake table as every process's client, an in-memory cluster lease, the signing
    root alone, and no cached read."""
    store = Table()
    held: set[str] = set()

    @contextlib.asynccontextmanager
    async def lease(name: str, *, wait_s: float = 0, **_: Any) -> AsyncIterator[None]:
        while name in held:
            if not wait_s:
                raise leases.LeaseBusy(name)
            await asyncio.sleep(0)
        held.add(name)
        try:
            yield
        finally:
            held.discard(name)

    monkeypatch.setattr(ch_module, "get_client", lambda: store)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "jwt_keyring_refresh_seconds", REFRESH_S)
    monkeypatch.setattr(settings, "jwt_secret", SIGNING)
    monkeypatch.setattr(settings, "sealing_secret", SEALING_FIRST)
    for name in ("sealing_secret_previous", "sealing_kms_key"):
        monkeypatch.setattr(settings, name, "")
    secrets_at_rest._reset_for_tests()
    audit_keys._reset_for_tests()
    yield store
    secrets_at_rest._reset_for_tests()
    audit_keys._reset_for_tests()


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
    kid = _run(audit_keys.ensure())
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
    kid = _run(audit_keys.ensure())
    note = _run(audit_keys.sign_note("text\n"))
    assert not audit_keys.verify_note(mangle(note), [_vkeys()[kid]])


def test_a_bad_line_by_a_given_key_fails_the_note_and_another_keys_line_is_skipped(
    table: Table,
) -> None:
    kid = _run(audit_keys.ensure())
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
    _run(audit_keys.ensure())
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
    _run(audit_keys.ensure())
    with pytest.raises(ValueError, match="ends in a newline"):
        _run(audit_keys.sign_note("text"))
    with pytest.raises(ValueError, match="names no key"):
        _run(audit_keys.sign_note("text\n", kids=[]))
    with pytest.raises(AuditKeyGone):
        _run(audit_keys.sign_note("text\n", kids=["ak-unknown"]))


def test_a_rotation_signs_later_and_the_retired_key_co_signs_for_its_grace(table: Table) -> None:
    first = _run(audit_keys.ensure())
    assert _run(audit_keys.ensure()) is None  # one active: nothing made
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
    assert _run(audit_keys.ensure()) is None
    assert table.executed == []  # within the grace: nothing blanked

    table.ahead += timedelta(seconds=audit_keys._RETIRED_SIGN_GRACE_S)
    assert _run(audit_keys.ensure()) is None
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


def test_a_reseal_and_a_root_replacement_keep_the_key_signing(
    table: Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    kid = _run(audit_keys.ensure())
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
    _run(audit_keys.ensure())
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
    _run(audit_keys.ensure())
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
        return list(await asyncio.gather(audit_keys.ensure(), audit_keys.ensure()))

    made = _run(both())
    assert len([m for m in made if m]) == 1
    assert len(table.newest()) == 1


def test_a_rotation_before_the_first_key_leaves_ensure_nothing_to_make(table: Table) -> None:
    """A key made beside the waiting one would stop signing once that one activates, and
    nothing would retire it."""
    kid = _run(audit_keys.rotate())
    assert _run(audit_keys.ensure()) is None
    assert [r["kid"] for r in table.newest()] == [kid]
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.active())
    table.ahead = timedelta(seconds=2 * REFRESH_S + 1)
    assert _run(audit_keys.active()).kid == kid
    assert _run(audit_keys.ensure()) is None
