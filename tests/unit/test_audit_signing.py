"""The audit key as audit notes are signed and checked with it
(`server/insights/app/audit_signing.py`): the key history from the governance journal's
genesis and rotation records when a store is configured, else from the audit key table;
the journal's copy, read past the store's own, kept for `HISTORY_TTL_S` and served through
an outage; and no note signed by a key the journal's history does not list. CH-free."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from server.core import governance_journal_store as journal_store
from server.core.governance_journal_store import JournalUnavailable, KeyEntry, KeyHistory
from server.insights.app import audit_signing
from tests.unit._audit_key_fake import FakeAuditKeys


class _Store:
    """A read-only journal store's key history: its entries, and whether it answers. It
    keeps what it read, as a bucket store's reader does, until asked `fresh`."""

    def __init__(self, keys: FakeAuditKeys, listed: int) -> None:
        self.keys, self.listed, self.down, self.reads = keys, listed, False, 0
        self.compromised: dict[str, int] = {}
        self.kept: KeyHistory | None = None

    async def key_history(self, *, fresh: bool = False) -> KeyHistory:
        if self.kept is not None and not fresh:
            return self.kept
        self.reads += 1
        if self.down:
            raise JournalUnavailable("bucket unreachable")
        entries = tuple(
            KeyEntry(
                self.keys.kids[i],
                self.keys.public[i],
                1 + 10 * i,
                self.compromised.get(self.keys.kids[i]),
            )
            for i in range(self.listed)
        )
        self.kept = KeyHistory(entries)
        return self.kept


@pytest.fixture
def keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAuditKeys]:
    fake = FakeAuditKeys()
    fake.install(monkeypatch)
    audit_signing._reset_for_tests()
    yield fake
    audit_signing._reset_for_tests()


def _journal(monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys, listed: int = 1) -> _Store:
    store = _Store(keys, listed)
    monkeypatch.setattr(journal_store, "configured", lambda: "bucket")
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **kw: store)
    return store


def _stale() -> None:
    audit_signing._kept.fresh_until = 0.0


def test_without_a_journal_store_the_audit_key_tables_history_signs(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    monkeypatch.setattr(journal_store, "configured", lambda: "")
    keys.rotate()
    history = asyncio.run(audit_signing.history())
    assert [(e.kid, e.vkey, e.from_seq) for e in history] == [
        (keys.kids[0], keys.vkey(0), None),
        (keys.kids[1], keys.vkey(1), None),
    ]
    note, kid = asyncio.run(audit_signing.sign("body\n"))
    assert kid == keys.kids[1] and audit_signing.verifies(note, keys.vkey(1))
    assert not audit_signing.verifies(note, keys.vkey(0))


def test_with_a_journal_store_its_history_is_read_with_each_keys_trust(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    """The journal's genesis and rotation records, which a write to the audit key table
    cannot change: each key with the seq it signs from and, rotated for compromise, the
    last seq it is trusted for."""
    keys.rotate()
    store = _journal(monkeypatch, keys, listed=2)
    store.compromised[keys.kids[0]] = 7
    history = asyncio.run(audit_signing.history())
    assert [(e.kid, e.vkey, e.from_seq, e.compromised_after) for e in history] == [
        (keys.kids[0], keys.vkey(0), 1, 7),
        (keys.kids[1], keys.vkey(1), 11, None),
    ]


def test_a_journal_reader_reads_the_stores_history_past_its_cache_once(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    """As the store states it, which the journal's records verify under, and as the
    entries notes verify under, from the one read; the copy this process keeps for
    signing is neither read nor served."""
    keys.rotate()
    store = _journal(monkeypatch, keys, listed=2)
    store.compromised[keys.kids[0]] = 7
    asyncio.run(audit_signing.history())
    stated, entries = asyncio.run(audit_signing.journal_history(store))  # type: ignore[arg-type]
    assert store.reads == 2 and stated is store.kept
    assert [(e.kid, e.vkey, e.from_seq, e.compromised_after) for e in entries] == [
        (keys.kids[0], keys.vkey(0), 1, 7),
        (keys.kids[1], keys.vkey(1), 11, None),
    ]


def test_the_journals_history_is_kept_and_served_through_an_outage(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    store = _journal(monkeypatch, keys)
    first = asyncio.run(audit_signing.history())
    assert asyncio.run(audit_signing.history()) == first and store.reads == 1
    store.down = True
    _stale()
    assert asyncio.run(audit_signing.history()) == first  # the kept copy
    # A reader that must not trust a kept copy gets the store's failure.
    with pytest.raises(JournalUnavailable):
        asyncio.run(audit_signing.journal_history(store))  # type: ignore[arg-type]
    audit_signing._reset_for_tests()
    with pytest.raises(audit_signing.KeyNotInHistory, match="store did not answer"):
        asyncio.run(audit_signing.history())


# Fails when every call during an outage waits on the store's failure again, when the
# outage is logged on every call or not at all, or when an error that is not the store's
# is served the kept copy.
def test_an_outage_asks_the_store_again_only_after_a_retry_and_is_logged_once(
    monkeypatch: pytest.MonkeyPatch,
    keys: FakeAuditKeys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _journal(monkeypatch, keys)
    first = asyncio.run(audit_signing.history())
    store.down = True
    _stale()
    with caplog.at_level("WARNING", logger=audit_signing.__name__):
        assert asyncio.run(audit_signing.history()) == first
        assert asyncio.run(audit_signing.history()) == first
        assert store.reads == 2  # the second call is served within HISTORY_RETRY_S
        _stale()
        assert asyncio.run(audit_signing.history()) == first and store.reads == 3
    (logged,) = [r.getMessage() for r in caplog.records]
    assert logged.endswith(": JournalUnavailable") and "bucket" not in logged
    # Once the store answers, the next outage is logged again.
    store.down = False
    _stale()
    assert asyncio.run(audit_signing.history()) == first and not audit_signing._kept.failing

    async def broken(*, fresh: bool = False) -> None:
        raise KeyError("public_key")

    monkeypatch.setattr(store, "key_history", broken)
    _stale()
    with pytest.raises(KeyError):
        asyncio.run(audit_signing.history())


def test_before_the_genesis_the_table_signs_and_a_journal_reader_is_refused(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    """The drainer's first pass appends the genesis, which names the table's keys: until
    then the audit key table's history signs, but a reader that trusts the journal alone
    is never answered from a table a write to it would change."""
    store = _journal(monkeypatch, keys, listed=0)
    assert [(e.kid, e.from_seq) for e in asyncio.run(audit_signing.history())] == [
        (keys.kids[0], None)
    ]
    note, kid = asyncio.run(audit_signing.sign("body\n"))
    assert kid == keys.kids[0] and audit_signing.verifies(note, keys.vkey(0))
    with pytest.raises(audit_signing.KeyNotInHistory, match="holds no genesis yet"):
        asyncio.run(audit_signing.journal_history(store))  # type: ignore[arg-type]


def test_a_key_the_journal_does_not_list_signs_nothing(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    """A key made by a rotation the drainer has not recorded yet is refused under the copy
    kept, with no read of the store; once the copy is read again past the store's own, and
    the journal lists the key, it signs."""
    store = _journal(monkeypatch, keys, listed=1)
    assert asyncio.run(audit_signing.current_kid()) == keys.kids[0]
    keys.rotate()
    store.listed = 2  # the drainer recorded the rotation
    with pytest.raises(audit_signing.KeyNotInHistory, match="does not list the audit key"):
        asyncio.run(audit_signing.sign("body\n"))
    assert store.reads == 1
    _stale()  # read again past the store's own copy, which lists one key
    note, kid = asyncio.run(audit_signing.sign("body\n"))
    assert kid == keys.kids[1] and audit_signing.verifies(note, keys.vkey(1))
    assert store.reads == 2
    # A key named by its caller is checked the same way, and so is a store that is down.
    store.listed, store.down = 1, True
    audit_signing._reset_for_tests()
    with pytest.raises(audit_signing.KeyNotInHistory, match="store did not answer"):
        asyncio.run(audit_signing.sign("body\n", kid=keys.kids[0]))


# Fails when a key the journal marks compromised signs again once a restore of the audit
# key table to before its rotation makes it active: the checkpoint leg, an evidence pack
# and a restore record would sign with it.
def test_a_key_the_journal_marks_compromised_signs_nothing(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    store = _journal(monkeypatch, keys, listed=2)
    store.compromised[keys.kids[0]] = 7
    for signing in (
        audit_signing.current_kid(),
        audit_signing.sign("body\n"),
        audit_signing.sign("body\n", kid=keys.kids[0]),
    ):
        with pytest.raises(audit_signing.KeyNotInHistory, match="rotated for compromise"):
            asyncio.run(signing)
    assert keys.signed_with == []
    keys.rotate()  # the key that replaced it signs
    note, kid = asyncio.run(audit_signing.sign("body\n"))
    assert kid == keys.kids[1] and audit_signing.verifies(note, keys.vkey(1))


def test_a_named_key_the_journal_lists_signs(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    _journal(monkeypatch, keys, listed=2)
    keys.rotate()
    note, kid = asyncio.run(audit_signing.sign("body\n", kid=keys.kids[0]))
    assert kid == keys.kids[0] and keys.signed_with == [keys.kids[0]]
    assert audit_signing.verifies(note, keys.vkey(0))


def test_ready_answers_the_audit_keys_readiness(
    monkeypatch: pytest.MonkeyPatch, keys: FakeAuditKeys
) -> None:
    assert asyncio.run(audit_signing.ready()) is True

    async def not_ready() -> bool:
        return False

    monkeypatch.setattr(audit_signing.audit_keys, "ready", not_ready)
    assert asyncio.run(audit_signing.ready()) is False
