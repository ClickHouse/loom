"""The redacted operand sweep: once every live process stores an operand's content hash,
deletes, at each key with a redacted version, the operands stated beside redacted text or
stored with no hash.

A redaction deletes the operands stated beside the text it scrubs by the content hash
each operand carries, and those of its key stored with none
(`redaction.derived_fact_scrub`). A process below `OPERAND_HASH_MIGRATION` stores an
operand with no hash, so the walk starts once none can still write: the newest beat of
one, which `instances.read_below` keeps after the process is gone, is older than a live
window and the shutdown drain, and none is live. The pass that starts it reads the store's
clock first (`since`), and any later pass that finds a beat of such a process after that
time, a walk that has passed included, drops the cursor, so the walk starts again from
the first namespace once no such process can still write.

Under the Postgres memory authority a version can reach ClickHouse with its stamp on it:
a redaction scrubs the journal row of a version ClickHouse does not hold yet, and the
delivery's later send publishes the scrubbed row (`pg_memory.redact`). There a walk
starts only once no revision still owes ClickHouse a memory row that a process below the
migration could have stamped, a parked delivery's included (`pg_memory.redacted_owed`):
until then the pass answers `waiting`, logs the org and namespace of one such revision
and leaves no cursor, and the next pass asks again. Such a process stamps no row after
the margin past its newest beat, and a redaction's time is read on its process's clock,
which may run ahead of the store's by the tolerance between two servers
(`past_time.CLOCK_MARGIN_S`): a row whose version and stamp are no later counts,
whichever process stamped it. A version is a writer's clock at a write, or just above a
head that ran ahead of it (`rows.version_over`), so a row of a later version is not
counted, whatever stamp it stores. A row stamped later is one of a process at or above
the migration, which deletes the operands its redaction names before it stamps
(`curation.purge_operands`), so a redaction made after that time holds no walk. The read
counts a delivery until its memory row is cleared, with or without an unconfirmed
marker: ClickHouse has then acknowledged the stamped row, and the walk's pages read with
sequential consistency, which sees every acknowledged insert on one server and on
SharedMergeTree. On self-managed replicas a page reads what the replica that answers it
holds. A walk dropped for a later beat asks again before it starts.

The walk reads the namespaces that hold operands in order, and in each, pages of
`redaction.OPERAND_PAGE` keys that hold both a redacted version and an operand such a
version names (`redaction.redacted_operand_keys`). For each key it reads the live head as
a redaction does (`reads.live_heads_of_key`, strong, whatever a reader may see) and
deletes what a redaction of each stamped version would (`redaction_lineage.operands_gone`):
the operands stated beside a redacted text the head does not hold, and with any such text
the key's operands stored with no hash. A text the head still holds keeps its operands. It
writes no other table, and its delete runs on the redaction's removal path
(`governance_journal.journalled_by`). No lock on the key holds the delete, as none holds
a recorded redaction that is replayed or an erasure's scrub: the redaction was allowed
when it was made, so a key whose live head a lock holds loses its operands stored with no
hash with the rest. A page's heads are read before its delete, so a write that makes a
redacted text a key's head again between the two is judged by the head the page read, as
a redaction that races such a write judges by the head it read.

On a cell the walk holds where it is while the cell gate is shut, or while a move lists
the org it reached `moving`, `sealed` or `incoming`: the move ends with the org held here,
whose keys the walk then reads, or moved away. It passes by the namespaces of an org
listed `moved`, which this cell no longer serves or changes: a delete of its rows is
refused (`org_registry.check_mutation`).

The cursor is on `loom.worker_status`, which ClickHouse holds under both authorities: it
is left after each page, and every pass's row carries it again. It names the org, the
namespace and the agent the walk reached, never a user, a session or a memory key: a
status row names no person and no memory key. A walk that has passed names no place. The
process keeps the key it reached and goes on from it while the stored cursor is the one it
left; a process that resumes from the stored cursor reads that agent's keys again. A pass
goes on while it has room for a page; a page read twice counts nothing and sends no
delete, so a lost cursor only repeats pages, and a page that fails in a way a retry may
pass, in its reads or in its delete, is sent once more. Once the walk has passed, a pass
reads the newest beat of a process below the migration and the store's clock, and nothing
else.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Final

from server.core import ch_errors, governance_journal, instances, org_move, org_registry, pg
from server.core.ch import decision_reads, get_client, set_query_tag, statement_timeout
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.past_time import CLOCK_MARGIN_S
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.redaction_lineage import OperandKey, operands_gone
from server.memory.store import entity_repair, pg_memory, reads, records_copy, redaction
from server.memory.store.rows import Identity
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "redacted_operand_sweep"
# The migration that adds `loom.derived_facts.content_sha256`: a process below it stores
# an operand with no hash.
OPERAND_HASH_MIGRATION: Final = 543
# not a setting: the deadline of one pass, as the other one-time walks'
MAX_PASS_SECONDS: Final = 900.0
# A page starts only with this much of the pass left: a read of the namespace's operands
# and redacted versions, a head read for each of its `redaction.OPERAND_PAGE` keys, then
# a count and a delete. A page the pass's deadline cuts leaves the cursor before it.
# not a setting: what a page is started with, no bound on the page
_PAGE_ROOM_S: Final = 120.0
# The deadline of the page's read of a namespace's operands and redacted versions, in
# place of a read's own, which a large namespace can pass.
# not a setting: half of a page's room, the rest being its head reads and its delete
_PAGE_READ_S: Final = _PAGE_ROOM_S / 2
# The cursor of no walk: what a pass leaves when a process below the migration beat after
# the walk began. A status row keeps a cursor only when it is not empty.
_NO_WALK: Final = "{}"
# Where a namespace's keys start: no version has an empty key.
_FIRST_KEY: Final[OperandKey] = ("", "", "", "")
_WAITING: Final = "a process that stores operands with no content hash may still write"
_OWED: Final = (
    "a version redacted while a process that stores operands with no content hash could "
    "write still owes ClickHouse its row"
)
_MOVING: Final = "the org the walk reached is moving between cells"


@dataclass(frozen=True)
class Cursor:
    """Where the walk stands. `since` is the store's clock in epoch milliseconds, read
    before the walk began. `after` is empty before the first namespace, (org, namespace)
    once every key of that namespace is read, and (org, namespace, agent, user_id,
    session_id, memory_key) inside the namespace, past that key. `passed`: every
    namespace is read, and `after` is empty again."""

    since: int
    after: tuple[str, ...] = ()
    passed: bool = False

    @classmethod
    def parse(cls, text: str) -> Cursor | None:
        """The cursor a status row stores, which inside a namespace stands before the
        first key of the agent it names; None for none, for `_NO_WALK` and for a text
        that is not one, each of which starts the walk again."""
        try:
            stored = json.loads(text or _NO_WALK)
            after = tuple(str(part) for part in stored["after"])
            if len(after) not in (0, 2, 3):
                return None
            if len(after) == 3:
                after = (*after, "", "", "")
            return cls(int(stored["since"]), after, stored["passed"] is True)
        except (ValueError, TypeError, KeyError):
            return None

    def text(self) -> str:
        """The cursor as the status row stores it. Inside a namespace it names the agent
        and no more of the key: a status row names no user, session or memory key. One
        too long to keep (`pass_context.MAX_CURSOR`) is written at the start
        of its namespace. A pass that resumes from the text reads that agent's keys, or
        that namespace's, again."""
        text = self._text(self.after[:3])
        if len(text) > pass_context.MAX_CURSOR:
            text = self._text((*self.after[:2], ""))
        return text

    def _text(self, after: tuple[str, ...]) -> str:
        stored = {"since": self.since, "after": list(after), "passed": self.passed}
        return json.dumps(stored, ensure_ascii=False, separators=(",", ":"))

    def place(self) -> tuple[str, str]:
        """The (org, namespace) the walk reached, two empty strings before the first."""
        return (self.after[0], self.after[1]) if self.after else ("", "")

    def key(self) -> OperandKey:
        """Inside a namespace, the key the walk is past."""
        agent, user_id, session_id, memory_key = self.after[2:]
        return (agent, user_id, session_id, memory_key)


# The cursor this process left last, with the key it reached: the stored text names no
# key, so a pass goes on from this one while the stored cursor is its text.
_reached: Cursor | None = None


def _resumed() -> Cursor | None:
    """The cursor the pass goes on from: this process's own while the stored cursor is
    the text it left, else the stored one."""
    text = pass_context.resume_cursor()
    if _reached is not None and _reached.text() == text:
        return _reached
    return Cursor.parse(text)


def _leave(cursor: Cursor) -> Cursor:
    """Leave `cursor` for the next pass and keep it as the place this process reached."""
    global _reached
    _reached = cursor
    pass_context.set_cursor(cursor.text())
    return cursor


async def run_pass() -> dict[str, Any]:
    """One pass: the walk from the cursor the last pass left (`_pass`)."""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        rec.outcome = await _pass(_resumed())
    return rec.outcome


async def _pass(cursor: Cursor | None) -> dict[str, Any]:
    """The walk from `cursor`, None with no walk begun. A walk whose start a process
    below the migration beat after is dropped; one not begun starts once no such process
    can still write (`instances.older_build_margin_s` after its newest beat) and, under
    the Postgres authority, no version such a process could have redacted still owes
    ClickHouse its row (`pg_memory.redacted_owed`); one that has passed reads no more."""
    if cursor is not None and await _beat_after(cursor.since):
        pass_context.set_cursor(_NO_WALK)
        log.warning(
            "redacted operand sweep: a process below migration %d beat after the walk "
            "began; the walk starts again from the first namespace",
            OPERAND_HASH_MIGRATION,
        )
        return {"restarted": 1}
    if cursor is None:
        # Before the beat is read: a beat between the two reads then counts as a later one.
        since = await _clock_ms()
        age_ms, live = await instances.read_below(get_client(), OPERAND_HASH_MIGRATION)
        margin_s = instances.older_build_margin_s()
        if live or age_ms / 1000 <= margin_s:
            return {"waiting": _WAITING}
        # The walk reads the stamps ClickHouse holds: a row still owed that such a process
        # could have stamped holds it. It stamped none after its margin, on a clock up to
        # the tolerance ahead of the store's.
        if pg.enabled() and (
            holder := await pg_memory.redacted_owed(age_ms / 1000 - margin_s - CLOCK_MARGIN_S)
        ):
            log.info(
                "redacted operand sweep: the walk waits for a delivery of %s/%s to send its "
                "redacted row",
                *map(log_value, holder),
            )
            return {"waiting": _OWED}
        cursor = _leave(Cursor(since))
    if cursor.passed:
        return {"passed": 1}
    return await _walk(cursor)


async def _beat_after(since: int) -> bool:
    """Whether a process below the migration is live, or beat after `since` on the
    store's clock. The beat is kept, so every later pass, on any process, finds it too."""
    age_ms, live = await instances.read_below(get_client(), OPERAND_HASH_MIGRATION)
    # The clock is read after the age, so the beat's time comes out late, never early.
    return live or await _clock_ms() - age_ms > since


async def _clock_ms() -> int:
    """The present in epoch milliseconds on the clock the beats are judged on
    (`instances.read_below`): Postgres's under its authority, else ClickHouse's."""
    if pg.enabled():
        return int((await records_copy.clock()).timestamp() * 1000)
    return await entity_repair.clock_ns(get_client()) // 1_000_000


def _move_state(org: str) -> str:
    """The state a move between cells lists `org` in, `held` with none."""
    listed = org_registry.listing(org)
    return org_move.HELD if listed is None else listed.state


async def _walk(cursor: Cursor) -> dict[str, Any]:
    """The pages past `cursor` while the pass has room for one, the cursor left after
    each, and the walk marked passed once no namespace is left. The pass ends, with the
    cursor where it is, at a shut cell gate and at an org whose move has not ended; the
    namespaces of an org that moved away are passed by. Counts the namespaces begun, the
    keys whose head it read and the operands deleted."""
    done: Counter[str] = Counter()
    while pass_context.time_left() > _PAGE_ROOM_S:
        pass_context.check_stop()
        if org_registry.gate_shut():
            return {**done, "waiting": "cell_gate"}
        began = len(cursor.after) < 6
        if began:
            following = await _once_more(redaction.next_operand_namespace, cursor.place())
            if following is None:
                _leave(replace(cursor, after=(), passed=True))
                log.info(
                    "redacted operand sweep: every namespace read; %d operands deleted this pass",
                    done["operands_deleted"],
                )
                return {**done, "passed": 1}
            cursor = replace(cursor, after=(*following, *_FIRST_KEY))
        org, namespace = cursor.place()
        state = _move_state(org)
        if state in org_move.FENCES_ANY:
            # The stored cursor stays before this namespace: the next pass asks again.
            return {**done, "waiting": _MOVING}
        if state in org_move.REFUSES_WORK:
            # Moved away: the walk goes past what the org left here.
            cursor = _leave(replace(cursor, after=(org, namespace)))
            continue
        found, deleted = await _once_more(_swept, org, namespace, cursor.key())
        done.update(namespaces=int(began), keys_checked=len(found), operands_deleted=deleted)
        # A full page may leave keys of the namespace behind it; a short one leaves none.
        full = len(found) >= redaction.OPERAND_PAGE
        after = (org, namespace, *found[-1].key) if full else (org, namespace)
        cursor = _leave(replace(cursor, after=after))
    return dict(done)


async def _once_more[T](step: Callable[..., Awaitable[T]], *args: Any) -> T:
    """`step(*args)`, a read or a whole page with its delete, sent once more after a
    failure a retry may pass (`ch_errors.retry_may_pass`) while the pass has room for
    another page. A page sent again counts what is left and deletes no more than that."""
    try:
        return await step(*args)
    except Exception as e:  # raised again unless a retry may pass it
        if not ch_errors.retry_may_pass(e) or pass_context.time_left() <= _PAGE_ROOM_S:
            raise
        log.warning("redacted operand sweep: a step failed, sent once more: %s", error_summary(e))
    return await step(*args)


async def _swept(
    org: str, namespace: str, after: OperandKey
) -> tuple[list[redaction.RedactedOperands], int]:
    """One page: the next keys of the namespace past `after` that hold a redacted version
    and an operand it names, and how many operands the page deleted: those a redaction of
    each stamped version would delete under the key's live head
    (`redaction_lineage.operands_gone`), on the redaction's removal path. The page's read
    has a deadline of its own; the head reads decide what is deleted, so they are
    decision reads."""
    with statement_timeout(_PAGE_READ_S):
        found = await redaction.redacted_operand_keys(org, namespace, after)
    heads: dict[OperandKey, str] = {}
    with decision_reads():
        for held in found:
            if sha := await _head_sha(org, namespace, held.key):
                heads[held.key] = sha
    gone = operands_gone({held.key: held.stamped for held in found}, heads)
    if not gone:
        return found, 0
    pass_context.check_stop()
    # The removal each redaction recorded covers its operands: the delete goes on that
    # path, as quorum writes.
    with governance_journal.journalled_by("memory.redact"):
        deleted = await redaction.purge_operand_page(org, namespace, gone)
    if deleted:
        # The namespace and the count, as a redaction logs its own; no key.
        log.info(
            "redacted operand sweep deleted %d derived facts in %s/%s",
            deleted,
            log_value(org),
            log_value(namespace),
        )
    return found, deleted


async def _head_sha(org: str, namespace: str, key: OperandKey) -> str:
    """The content hash of the key's live head stored under `namespace` that is not
    redacted, '' with none: the head a redaction judges the key's operands by
    (`curation.live_heads`), read strong, whatever a reader may see."""
    agent, user_id, session_id, memory_key = key
    identity = Identity(
        org=org, namespace=namespace, agent=agent, user_id=user_id, session_id=session_id
    )
    heads = await reads.live_heads_of_key(identity, memory_key, scope=WHOLE_NAMESPACE, strong=True)
    for head in heads:
        if head.namespace == namespace and head.redacted_at is None:
            return str(head.content_sha256)
    return ""
