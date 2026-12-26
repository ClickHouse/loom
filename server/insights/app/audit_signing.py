"""The audit key as audit notes are signed and checked with it: every audit note is
signed, and its key history read, through this module rather than `server.core.audit_keys`
or the governance journal store directly.

A note is signed by the audit key (`audit_keys.sign_note`). It is checked against a key
history: with a governance journal store configured, the journal's own (its genesis and
rotation records, `JournalStore.key_history`), which a write to the audit key table cannot
change; without one, or before the drainer has appended the genesis, which names every key
the table holds, the audit key table's. With a journal history, only a key it lists and
does not mark rotated for compromise signs, so every note verifies under the history
`loom compliance verify-chain` reads: a key made by `loom secrets rotate --audit-key` signs
once the drainer has recorded its rotation and this process has read the history again.

The journal's history is read past the store's own cache and kept for `HISTORY_TTL_S` in
this process, and served from there while the store does not answer, so signing and
exports go on through a journal outage: the store is asked again every `HISTORY_RETRY_S`
meanwhile, and the outage logged once. With nothing kept, an outage is `KeyNotInHistory`,
and the signer refuses rather than sign under a history it has not read. A reader that must
not trust a kept copy reads the store's history itself (`journal_history`) and gets the
store's failure; it is never answered from the table, so before the genesis it gets
`KeyNotInHistory`."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Final

from server.core import audit_keys
from server.core import governance_journal_store as journal_store
from server.core.errors import BackendUnavailableError

log = logging.getLogger(__name__)

AuditKeyGone = audit_keys.AuditKeyGone
AuditKeyUnavailable = audit_keys.AuditKeyUnavailable

# not a setting: a rotation another process records is seen within it
HISTORY_TTL_S: Final = journal_store.HISTORY_TTL_S
# not a setting: while the store does not answer, the copy kept is served this long before
# the store is asked again, so a call does not wait on every outage's failure
HISTORY_RETRY_S: Final = 5.0


class KeyNotInHistory(AuditKeyUnavailable):
    """AuditKeyUnavailable where the governance journal's key history is the cause: it
    could not be read and no copy is kept (raised from the store's BackendUnavailableError),
    it does not list the key yet or marks it rotated for compromise, or a reader that
    trusts the journal alone finds no genesis. The message says which."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class KeyEntry:
    kid: str
    vkey: str  # the signed-note verifier key
    from_seq: int | None  # the journal seq it signs from; None from the audit key table
    compromised_after: int | None  # the last journal seq it is trusted for, when compromised


@dataclass
class _Kept:
    entries: list[KeyEntry] | None = None
    fresh_until: float = 0.0  # time.monotonic() before which `entries` is served unread
    failing: bool = False  # the store's last read failed, and the copy kept is served


_kept = _Kept()


async def _table_history() -> list[KeyEntry]:
    return [KeyEntry(kid, vkey, None, None) for kid, vkey in await audit_keys.public_keys()]


def _entries(history: journal_store.KeyHistory) -> list[KeyEntry]:
    return [
        KeyEntry(e.kid, audit_keys.vkey(e.public_key), e.from_seq, e.compromised_after)
        for e in history.entries
    ]


async def journal_history(
    st: journal_store.JournalStore,
) -> tuple[journal_store.KeyHistory, list[KeyEntry]]:
    """The store's key history read past every cache, as the store states it and as
    KeyEntry, for a reader that trusts the journal alone and verifies the journal's own
    records under the same read. The store's failure is raised, and KeyNotInHistory while
    it holds no genesis: such a reader is never answered from the audit key table, which
    a write to it would change."""
    stated = await st.key_history(fresh=True)
    if not stated.entries:
        raise KeyNotInHistory("the governance journal holds no genesis yet")
    return stated, _entries(stated)


async def _journal_history(st: journal_store.JournalStore) -> list[KeyEntry]:
    stated = await st.key_history(fresh=True)
    if not stated.entries:
        # No genesis yet: the drainer's first pass appends one naming the table's keys,
        # which sign meanwhile.
        return await _table_history()
    entries = _entries(stated)
    _kept.entries, _kept.fresh_until = entries, time.monotonic() + HISTORY_TTL_S
    _kept.failing = False
    return entries


async def history() -> list[KeyEntry]:
    """The audit key history, oldest first: the journal store's when one is configured
    and holds its genesis, else the audit key table's, retired keys included. With a
    store, a copy read within HISTORY_TTL_S is served, and so is an older one while the
    store does not answer, which is asked again after HISTORY_RETRY_S (KeyNotInHistory
    with none)."""
    st = journal_store.open_store(read_only=True)
    if st is None:
        return await _table_history()
    kept = _kept.entries
    if kept is not None and time.monotonic() < _kept.fresh_until:
        return kept
    try:
        return await _journal_history(st)
    except BackendUnavailableError as e:  # the store's: the copy kept serves, signing goes on
        if kept is None:
            raise KeyNotInHistory(
                "the governance journal's key history could not be read: its store did not "
                "answer, and no copy is kept"
            ) from e
        if not _kept.failing:
            # The class only: the error's text can name a host.
            log.warning(
                "audit signing: the governance journal's key history could not be read, "
                "the copy kept is served: %s",
                type(e).__name__,
            )
        _kept.fresh_until, _kept.failing = time.monotonic() + HISTORY_RETRY_S, True
        return kept


async def _listed(kid: str) -> None:
    """KeyNotInHistory unless the journal's history lists `kid` and does not mark it
    rotated for compromise: a restore of the audit key table to before that rotation makes
    the key active again, and it signs nothing. A copy kept is read again once it is
    HISTORY_TTL_S old, so a key signs within that of the drainer recording its rotation."""
    entry = next((e for e in await history() if e.kid == kid), None)
    if entry is None:
        raise KeyNotInHistory(
            f"the governance journal's key history does not list the audit key {kid} yet"
        )
    if entry.compromised_after is not None:
        raise KeyNotInHistory(
            f"the audit key {kid} was rotated for compromise in the governance journal's key "
            "history and signs nothing"
        )


async def current_kid() -> str:
    """The key that signs now. AuditKeyUnavailable when none is active, or with a journal
    store KeyNotInHistory when its history does not list it yet or marks it compromised."""
    kid = (await audit_keys.active()).kid
    if journal_store.configured():
        await _listed(kid)
    return kid


async def sign(text: str, *, kid: str | None = None) -> tuple[str, str]:
    """`text` (ending in a newline) as a note signed by `kid`, the active key when None,
    and the key that signed it. AuditKeyUnavailable when the key does not open, or with a
    journal store KeyNotInHistory when its history does not list the key or marks it
    compromised; AuditKeyGone for a named key that can no longer sign."""
    signer = kid or await current_kid()
    if kid is not None and journal_store.configured():
        await _listed(kid)
    return await audit_keys.sign_note(text, kids=[signer]), signer


async def ready() -> bool:
    """A key is active and its private part opens here. Never raises."""
    return await audit_keys.ready()


def verifies(note: str, vkey: str) -> bool:
    """Whether `note` is signed by the key `vkey` names (`audit_keys.verify_note`)."""
    return audit_keys.verify_note(note, [vkey])


def _reset_for_tests() -> None:
    _kept.entries, _kept.fresh_until, _kept.failing = None, 0.0, False
