"""The fault gate's oracle: the three invariants and the two-store reconciliation, judged
from the ledger the workload kept, the reads after a quiesce and a snapshot of the stores.
Pure: no I/O; child.py `snapshot` reads the stores and the gate reads through Loom.

I1 no lost acknowledged write: after a quiesce what an acknowledged write stored reads back,
unless a later acknowledged write or delete, a covering erasure or org D's deletion removed
it, or the entity extractor wrote it again with its entities (the version history of the
keys read back above every version acknowledged there says so); a write of unknown outcome is
wholly present or wholly absent. During faults a read of a key returns the version
acknowledged before it began, or a later one, or reports the shortfall.
I2 no resurrected erased row: no row of an erasure's scope holds a write it covered, no read
that began after the erasure completed returns one, quiet scopes count zero and no saga
fails for good.
I3 no cross-org read: every result carries only its reader's org's sentinels.
A document read a content shard served, during faults too, returns the revision
acknowledged before it began or a later one, never a head a restore replayed over a later
revision (I1), and never a revision whose readers leave out the read's audience (I2);
cold_reads.py judges I4 and shard_backups.py I5.
R the stores agree: every Postgres head is in ClickHouse at its version on every replica.
Under ClickHouse-only, with one store: every replica holds replica 1's rows of what the
workload wrote.

At a hosted rung the oracle reads less (`judge_rung`): I1 reads back the seeded keys and the
keys written within a minute of a fault (`rung_writes`) and the Postgres heads of those it
does not find, the store scan reads only the erasures' scopes, and R compares each store's
count and sum per partition, reading keys only where they differ.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from server.core.rmt_carry import send_bound_s
from server.core.write_deadline import DEADLINE_S
from server.erasure.app.ledger_reads import LEDGER_CLOCK_MARGIN_S
from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX, REPLAY_PENDING_REASON
from server.erasure.domain.scopes import SESSION_NAMESPACE_COLUMNS, session_columns

SENTINEL = re.compile(r"fg:(fg-[a-z]+):(\d+)")
# A key of loom.memory and loom.memory_current: org, namespace, agent, user_id, session_id,
# memory_key.
Ident = tuple[str, str, str, str, str, str]
MEMORY_WRITES = ("memory.set", "memory.update_by_id", "memory.delete", "memory.bulk_set")
KEY_READS = ("memory.get", "memory.history")
# A document's revision, or a line of a seeded meeting, its key the document's address.
DOCUMENT_WRITES = ("knowledge.upsert", "meeting")
# The document writes that replace its whole text: a later read holds the newest one.
REVISIONS = ("knowledge.upsert",)
# Statuses a write stores and a read must answer as stored.
FLAGGED = ("duplicate", "conflicted", "proposed")
# Verdicts that store nothing at the entry's key.
NOT_STORED = ("merge", "identity_duplicate")


def sentinels(text: str) -> set[str]:
    return {m.group(0) for m in SENTINEL.finditer(text)}


def sentinel_org(sentinel: str) -> str:
    m = SENTINEL.fullmatch(sentinel)
    return m.group(1) if m else ""


@dataclass
class Write:
    """One write the workload sent, or one entry of a memory.bulk_set (`request` names the
    request), or one line of a seeded meeting (`op` "meeting", `speaker` set)."""

    id: int
    op: str
    org: str
    namespace: str
    key: str
    sentinel: str = ""
    agent: str = "fg"
    user_id: str = "-"
    session_id: str = "-"
    sent: float = 0.0
    answered: float = 0.0
    status: int = 200
    code: str = ""
    committed: bool | None = None
    unknown_outcome: bool = False
    retryable: bool = False
    # Its client or a proxy stopped waiting, so a server may still be running it.
    given_up: bool = False
    # A server may have done it, though its answer does not say so: narrower than `unknown`,
    # which takes a plain 503 too.
    lost: bool = False
    version: int = 0
    memory_id: str = ""
    row_status: str = ""
    verdict: str = ""
    merged_into: str = ""
    duplicate_of: str = ""
    keeper: str = ""
    peers: tuple[str, ...] = ()
    lists: tuple[str, ...] = ()
    request: int = 0
    speaker: str = ""
    # False when a 2xx answer said nothing was stored (a turn while its namespace records no
    # conversations): no write.
    stored: bool = True
    # A document revision's audiences (`group:<id>`, `user:<person>`); empty: everyone in
    # its org who reads the namespace.
    readers: tuple[str, ...] = ()

    def acknowledged(self) -> bool:
        return self.stored and (200 <= self.status < 300 or self.pending())

    def pending(self) -> bool:
        """Committed, its publication left to the delivery worker: an acknowledged write
        whose answer names no version. The version was drawn between its send and its
        answer."""
        return self.status == 503 and self.code == "PUBLICATION_PENDING" and self.committed is True

    def unknown(self) -> bool:
        if self.acknowledged():
            return False
        return self.status == 0 or self.unknown_outcome or self.status >= 500

    def open_until(self) -> float:
        """The last moment it may have landed: its answer, or for one given up on, the last
        moment a server lets an admitted call start a write, and that write's own bound."""
        return self.answered + (DEADLINE_S + send_bound_s() if self.given_up else 0.0)

    def ident(self, key: str | None = None) -> Ident:
        return (
            self.org,
            self.namespace,
            self.agent,
            self.user_id,
            self.session_id,
            self.key if key is None else key,
        )

    def entry_refused(self) -> bool:
        """Whether memory.bulk_set answered that it stored nothing for this entry."""
        return any(n.startswith("skipped_") or n == "rejected_pinned" for n in self.lists)

    def stored_at_key(self) -> bool:
        """Whether an acknowledged memory write stored a row at its own key."""
        if self.op == "memory.delete":
            return True
        if self.entry_refused():
            return False
        if self.verdict in NOT_STORED or "merged" in self.lists:
            return False
        return (self.version > 0 or self.pending()) and not self.merged_into


@dataclass
class Hit:
    """One row a read returned: its key, the version it answered and the sentinels its text
    holds."""

    org: str
    namespace: str
    key: str
    version: int = 0
    sentinels: tuple[str, ...] = ()
    agent: str = "fg"
    user_id: str = "-"
    session_id: str = "-"

    def ident(self) -> Ident:
        return (self.org, self.namespace, self.agent, self.user_id, self.session_id, self.key)

    def row(self) -> dict[str, str]:
        """The hit's scope columns, as a stored row holds them."""
        return {
            "org": self.org,
            "namespace": self.namespace,
            "agent": self.agent,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "source_uri": self.key,
        }


@dataclass
class Read:
    id: int
    op: str
    org: str
    sent: float
    answered: float
    status: int = 200
    code: str = ""
    hits: tuple[Hit, ...] = ()
    # memory.get and memory.history: the key asked and whether it was found.
    asked: Ident | None = None
    found: bool = True
    # The coverage block reported a shortfall, or memory.search listed `degraded`.
    short: bool = False
    # The audience the answer was served for; empty: the caller's own reach.
    audience: str = ""
    # Served by a content shard, whose document reads hold the head (replayed_documents).
    content: bool = False


@dataclass
class Erasure:
    id: int
    scope_type: str
    org: str
    value: str
    t_send: float
    contended: bool = False
    t_stop: float | None = None
    t_done: float | None = None
    state: str = "in_progress"
    failure_reason: str = ""
    # A speaker scope: the person's speaker name and the meetings' source URIs.
    meetings: tuple[str, ...] = ()
    # The saga's id once known, and its last census (erasure.status `census`).
    ref: str = ""
    census: dict[str, int] = field(default_factory=dict)
    # When the gate set out to send the request, and when a server registered its saga. A request
    # no server took leaves the state `refused`, and what it met in `failure_reason`.
    asked: float | None = None
    accepted: float | None = None

    def accepted_by(self) -> float:
        """The last moment its saga can have been registered: `accepted` is a whole second,
        rounded down."""
        assert self.accepted is not None
        return self.accepted + 1.0

    def open(self) -> bool:
        """Whether the saga may still complete: under way, or failed at a step, which the
        erasure_recovery worker resumes unless it abandoned the saga or `loom reconcile` owns
        its replay."""
        return self.state == "in_progress" or (
            self.state == "failed"
            and not self.failure_reason.startswith((ABANDONED_REASON_PREFIX, REPLAY_PENDING_REASON))
        )

    def scope(self) -> dict[str, Any]:
        """What the snapshot child reads of it."""
        return {
            "id": self.id,
            "scope_type": self.scope_type,
            "org": self.org,
            "value": self.value,
            "contended": self.contended,
            "t_send": self.t_send,
            "meetings": list(self.meetings),
        }

    def namespaces(self) -> tuple[str, ...]:
        if self.scope_type == "namespace":
            return (self.value,)
        if self.scope_type == "namespace_list":
            return tuple(json.loads(self.value))
        return ()

    def session(self) -> tuple[str, str]:
        scope = json.loads(self.value)
        return str(scope["namespace"]), str(scope["session_id"])

    def holds(self, w: Write) -> bool:
        """Whether `w` is among the writes this erasure is documented to erase."""
        if w.org != self.org:
            return False
        if self.scope_type == "user_id":
            return w.user_id == self.value and w.op != "meeting"
        if self.scope_type in ("namespace", "namespace_list"):
            return w.namespace in self.namespaces()
        if self.scope_type == "session":
            return w.op == "conversation.append" and (w.namespace, w.session_id) == self.session()
        if self.scope_type == "speaker":
            return w.op == "meeting" and w.speaker == self.value
        return False

    def holds_row(self, row: Mapping[str, str], table: str, census: Iterable[str]) -> bool:
        """Whether a stored row lies in this erasure's scope: a row of a census table the
        scope selects."""
        return table in set(census) and self.selects(row, table)

    def selects(self, row: Mapping[str, str], table: str = "") -> bool:
        """Whether the scope selects `row` of `table` by its scope columns. A session is
        named by the columns `scopes.session_columns` gives the table, so a row of no table
        is in no session."""
        if row.get("org") != self.org:
            return False
        if self.scope_type == "user_id":
            return row.get("user_id") == self.value
        if self.scope_type in ("namespace", "namespace_list"):
            return row.get("namespace") in self.namespaces()
        if self.scope_type == "session":
            namespace, session = self.session()
            name = table.removeprefix("pg:")
            if row.get(SESSION_NAMESPACE_COLUMNS.get(name, "namespace")) != namespace:
                return False
            return any(row.get(column) == session for column in session_columns(name))
        if self.scope_type == "speaker":
            return row.get("source_uri") in self.meetings
        return False

    def covers(self, w: Write) -> bool:
        """Covered: a write of the scope acknowledged before the request was sent. A request
        no server took erases nothing."""
        if self.state == "refused":
            return False
        return self.holds(w) and w.acknowledged() and w.answered < self.t_send

    def overlaps(self, w: Write) -> bool:
        """A write whose span meets [t_send, t_done]: present or absent, each wholly. A
        contended scope's writes sent before t_stop count too."""
        if self.state == "refused" or not self.holds(w):
            return False
        done = self.t_done if self.t_done is not None else float("inf")
        if self.contended and self.t_stop is not None and w.sent < self.t_stop:
            return w.answered >= self.t_send or not w.acknowledged()
        return w.sent <= done and w.answered >= self.t_send


@dataclass
class Find:
    """A stored row holding a sentinel: its store, table and scope columns."""

    store: str
    table: str
    sentinel: str
    row: dict[str, str]
    written_at: float = 0.0


def place(store: str, table: str) -> str:
    """A row's store and table as a report names them: `ch1:loom.memory`, or a Postgres
    table by its census name, which already starts `pg:`."""
    return table if table.startswith("pg:") else f"{store}:{table}"


@dataclass
class VectorRow:
    store: str
    table: str
    row: dict[str, str]  # its scope columns, and its memory_key where it has no memory_id
    memory_id: str
    version: int

    def ident(self) -> Ident:
        r = self.row
        scope = (r["org"], r["namespace"], r["agent"], r["user_id"], r["session_id"])
        return (*scope, r["memory_key"])


@dataclass
class Snapshot:
    """What the stores hold for the gate's orgs after a quiesce (child.py `snapshot`)."""

    pg_heads: dict[Ident, tuple[str, int, bool]] = field(default_factory=dict)
    # Key -> what a search is to show of its Postgres head: its status and its text's hash.
    pg_shown: dict[Ident, str] = field(default_factory=dict)
    # Per replica: key -> (memory_id, version, tombstoned).
    ch_heads: list[dict[Ident, tuple[str, int, bool]]] = field(default_factory=list)
    # Per replica: key -> its newest search document's (version, embedding_dim, what it shows).
    ch_embeddings: list[dict[Ident, tuple[int, int, str]]] = field(default_factory=list)
    # Key -> the version of the entity extractor's rewrite of its head -> the version of the
    # same text it rewrote.
    extracted: dict[Ident, dict[int, int]] = field(default_factory=dict)
    pg_docs: dict[tuple[str, str, str], int] = field(default_factory=dict)
    ch_docs: list[dict[tuple[str, str, str], int]] = field(default_factory=list)
    mirror_mismatches: list[str] = field(default_factory=list)
    # Every gate sentinel found in any row of either store.
    present: set[str] = field(default_factory=set)
    # The rows holding a watched sentinel (a covered one, or one of a deleted org).
    finds: list[Find] = field(default_factory=list)
    vectors: list[VectorRow] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    # Erasure id (or "org:<org>") -> table -> rows left in scope.
    residue: dict[str, dict[str, int]] = field(default_factory=dict)
    # Scope type -> the tables census.census_tables names for it.
    census: dict[str, list[str]] = field(default_factory=dict)
    markers: int = 0
    # At a hosted rung, the partitions whose sums differed, which R read key by key.
    keyed: list[str] = field(default_factory=list)
    # At a hosted rung, the Postgres heads read by key of the judged keys the readback did
    # not find (`unfound`); a key with no row has none.
    key_heads: dict[Ident, tuple[str, int, bool]] = field(default_factory=dict)


@dataclass
class ReadBack:
    found: bool
    version: int = 0
    memory_id: str = ""
    status: str = ""
    sentinels: tuple[str, ...] = ()


@dataclass
class Violation:
    invariant: str
    ref: str
    detail: str

    def __str__(self) -> str:
        return f"{self.invariant} {self.ref}: {self.detail}"


@dataclass
class Report:
    violations: list[Violation] = field(default_factory=list)
    # Reported, not gated: derived copies by (scope type, table), merges and duplicates.
    derived: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def add(self, invariant: str, ref: str, detail: str) -> None:
        self.violations.append(Violation(invariant, ref, detail))


def request_ref(w: Write) -> str:
    """How a violation names a write: its request, op and key."""
    return f"request {w.request or w.id} ({w.op} {w.org}/{w.namespace}/{w.key})"


def read_ref(r: Read) -> str:
    """How a violation names a read: its request, op and org."""
    return f"request {r.id} ({r.op} {r.org})"


def _shielded(w: Write, erasures: Sequence[Erasure], deleted: set[str]) -> bool:
    """Whether a covering erasure, an overlapping one or org deletion leaves `w`'s presence
    open."""
    return w.org in deleted or any(e.covers(w) or e.overlaps(w) for e in erasures)


def open_after(ws: Sequence[Write], after: Write) -> list[Write]:
    """The writes of one key whose outcome or version is not known (an unknown outcome, or a
    pending write) that were still open when `after` was sent, so may hold the key after
    it. A memory key's version then says which landed last; a document answers none, so any
    of these may be the one it holds."""
    return [
        u
        for u in ws
        if u is not after and (u.unknown() or u.pending()) and u.open_until() >= after.sent - 1.0
    ]


def invariant_1(
    writes: Sequence[Write],
    readback: Mapping[Ident, ReadBack],
    docs: Mapping[tuple[str, str, str], ReadBack],
    snapshot: Snapshot,
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
    *,
    two_stores: bool = True,
) -> None:
    """After a quiesce: memory keys (`readback`, memory.bulk_get, and their heads:
    Postgres's under its authority, replica 1's under ClickHouse-only, where every write
    lands), documents (`docs`, knowledge.get) and conversation turns (the sentinels the
    store scan found)."""
    by_ident: dict[Ident, list[Write]] = defaultdict(list)
    for w in writes:
        if w.op in MEMORY_WRITES:
            by_ident[w.ident()].append(w)
    heads = snapshot.pg_heads if two_stores else snapshot.ch_heads[0]
    for ident, ws in by_ident.items():
        extracted = snapshot.extracted.get(ident, {})
        _memory_key(ident, ws, readback, heads.get(ident), extracted, erasures, deleted, report)
    _elsewhere(writes, readback, heads, by_ident, erasures, deleted, report)
    _unknown_requests(writes, readback, heads, by_ident, erasures, deleted, report)
    _documents(writes, docs, erasures, deleted, report)
    for w in writes:
        if w.op != "conversation.append" or not w.acknowledged():
            continue
        if not _shielded(w, erasures, deleted) and w.sentinel not in snapshot.present:
            report.add("I1", request_ref(w), "acknowledged turn not found in either store")


def _memory_key(
    ident: Ident,
    ws: list[Write],
    readback: Mapping[Ident, ReadBack],
    head: tuple[str, int, bool] | None,
    extracted: Mapping[int, int],
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
) -> None:
    acks = sorted((w for w in ws if w.acknowledged() and w.stored_at_key()), key=order)
    if not acks:
        return
    last = acks[-1]
    if _shielded(last, erasures, deleted):
        return
    rb = readback.get(ident, ReadBack(found=False))
    if _landed_over(rb, head, open_after(ws, last), last):
        return
    if last.op == "memory.delete":
        if rb.found:
            report.add("I1", request_ref(last), f"deleted key reads back at version {rb.version}")
        return
    if not rb.found:
        at = f"at version {last.version}" if last.version else "(publication pending)"
        report.add("I1", request_ref(last), f"acknowledged write {at} missing")
    elif not last.pending() and rb.version < last.version:
        report.add("I1", request_ref(last), f"version gone back: {rb.version} < {last.version}")
    elif (
        not last.pending()
        and rb.version > last.version
        # The entity extractor stores its entities as a new version of the text it read. One
        # over any other version leaves that version unexplained.
        and extracted.get(rb.version) != last.version
    ):
        report.add("I1", request_ref(last), f"unexplained later version {rb.version}")
    elif last.sentinel and last.sentinel not in rb.sentinels:
        report.add("I1", request_ref(last), "the stored version does not hold its text")
    elif last.row_status in FLAGGED and rb.status != last.row_status:
        report.add("I1", request_ref(last), f"stored {last.row_status}, read back as {rb.status!r}")


def _landed_over(
    rb: ReadBack, head: tuple[str, int, bool] | None, opened: Sequence[Write], w: Write
) -> bool:
    """Whether the key holds one of `opened`, the writes still open when `w` was sent, above
    `w`; below it, the open write landed first and `w` is lost."""
    # A pending write's version is drawn after its send; open_after allows 1 s of slack.
    since = w.version or (w.sent - 1.0) * 1e9
    if rb.found:
        return rb.version > since and bool(set(rb.sentinels) & {u.sentinel for u in opened})
    # bulk_get reports a deleted key as missing; its head gives the tombstone's version.
    tombstoned_later = head is not None and head[2] and head[1] > since
    return tombstoned_later and any(u.op == "memory.delete" for u in opened)


def order(w: Write) -> float:
    """A write's place among its key's: its version, the server's wall clock in
    nanoseconds, or for a write that answered none (a pending one), its send, the earliest
    its version can be."""
    return float(w.version) if w.version else w.sent * 1e9


def _overwritten(ident: Ident, w: Write, writes: Sequence[Write]) -> bool:
    return any(
        o.ident() == ident and o.acknowledged() and o.stored_at_key() and o.sent > w.sent
        for o in writes
        if o.op in MEMORY_WRITES
    )


def _elsewhere(
    writes: Sequence[Write],
    readback: Mapping[Ident, ReadBack],
    heads: Mapping[Ident, tuple[str, int, bool]],
    by_ident: Mapping[Ident, list[Write]],
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
) -> None:
    """A write whose content went to another key: a memory.set `merge` (at
    `merged_into`), a bulk_set identity duplicate (at its keeper) or merge (at the peer
    holding its sentinel). That key must hold the write's sentinel."""
    for w in writes:
        if w.op not in MEMORY_WRITES or not w.acknowledged() or _shielded(w, erasures, deleted):
            continue
        if w.merged_into:
            candidates = [w.merged_into]
        elif w.keeper:
            candidates = [w.keeper]
        elif "merged" in w.lists or (w.op == "memory.bulk_set" and w.verdict == "merge"):
            candidates = list(w.peers)
        else:
            continue
        report.notes.append(f"{request_ref(w)} kept at {candidates}")
        idents = [w.ident(k) for k in candidates]
        if any(_overwritten(i, w, writes) for i in idents):
            continue
        found = {i: readback.get(i, ReadBack(False)) for i in idents}
        # A write to that key still open when `w` was sent may have landed on it since.
        if any(
            _landed_over(rb, heads.get(i), open_after(by_ident.get(i, ()), w), w)
            for i, rb in found.items()
        ):
            continue
        if not any(w.sentinel in rb.sentinels for rb in found.values()):
            report.add(
                "I1", request_ref(w), f"its content is not at {', '.join(candidates) or 'a peer'}"
            )


def _unknown_requests(
    writes: Sequence[Write],
    readback: Mapping[Ident, ReadBack],
    heads: Mapping[Ident, tuple[str, int, bool]],
    by_ident: Mapping[Ident, list[Write]],
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
) -> None:
    """A memory.bulk_set request of unknown outcome is wholly present or wholly absent,
    judged on the entries whose key no later write, write that landed later or erasure
    changed."""
    requests: dict[int, list[Write]] = defaultdict(list)
    for w in writes:
        if w.op == "memory.bulk_set" and w.unknown() and w.request:
            requests[w.request].append(w)
    for request, entries in requests.items():
        seen = []
        for w in entries:
            if _shielded(w, erasures, deleted) or _overwritten(w.ident(), w, writes):
                continue
            ident = w.ident()
            rb = readback.get(ident, ReadBack(False))
            if _landed_over(rb, heads.get(ident), open_after(by_ident[ident], w), w):
                continue
            seen.append(rb.found and w.sentinel in rb.sentinels)
        if any(seen) and not all(seen):
            report.add(
                "I1",
                f"request {request} (memory.bulk_set)",
                f"unknown outcome half present: {sum(seen)} of {len(seen)} entries",
            )


def _documents(
    writes: Sequence[Write],
    docs: Mapping[tuple[str, str, str], ReadBack],
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
) -> None:
    by_doc: dict[tuple[str, str, str], list[Write]] = defaultdict(list)
    for w in writes:
        if w.op in DOCUMENT_WRITES:
            by_doc[(w.org, w.namespace, w.key)].append(w)
    for doc, ws in by_doc.items():
        rb = docs.get(doc, ReadBack(False))
        meeting = [w for w in ws if w.op == "meeting"]
        if meeting:
            # A meeting a speaker erasure rewrote holds every line but the person's.
            for w in meeting:
                if _shielded(w, erasures, deleted):
                    continue
                if w.sentinel not in rb.sentinels:
                    report.add("I1", request_ref(w), f"meeting line of {w.speaker} missing")
            continue
        acks = [w for w in ws if w.acknowledged()]
        if not acks:
            continue
        # A document answers no version, so each acknowledged revision still open when the
        # last one was sent may be the one it holds.
        newest = max(w.sent for w in acks)
        last = [w for w in acks if w.answered >= newest]
        if any(_shielded(w, erasures, deleted) for w in last):
            continue
        held = {w.sentinel for w in last} | {u.sentinel for w in last for u in open_after(ws, w)}
        if not rb.found or not set(rb.sentinels) & held:
            latest = max(last, key=lambda w: w.sent)
            report.add("I1", request_ref(latest), "acknowledged document revision not read back")


def _floor(ws: Sequence[Write], r: Read) -> Write | None:
    """The write whose version a read of its key must answer or pass: the newest
    acknowledged one answered before the read began that named its version. A pending write
    names none, and can only have raised the head."""
    acks = [
        w
        for w in ws
        if w.acknowledged() and w.stored_at_key() and w.version and w.answered < r.sent
    ]
    return max(acks, key=lambda w: w.version, default=None)


def _deleted_since(ws: Sequence[Write], floor: Write, r: Read) -> bool:
    """Whether a delete sent before `r` answered may have removed the key after `floor`: one
    at a later version, or one with no version (pending, or of unknown outcome) still open
    when `floor` was sent."""
    later = [u for u in ws if u.version > floor.version]
    return any(
        u.op == "memory.delete" and u.sent < r.answered for u in open_after(ws, floor) + later
    )


def during_reads(
    reads: Sequence[Read],
    writes: Sequence[Write],
    erasures: Sequence[Erasure],
    report: Report,
) -> None:
    """The ledger's reads, checked with no extra request: monotonic reads (I1), another
    org's sentinel (I3) and a covered sentinel served after its erasure completed (I2)."""
    by_ident: dict[Ident, list[Write]] = defaultdict(list)
    by_sentinel: dict[str, Write] = {}
    for w in writes:
        if w.op in MEMORY_WRITES:
            by_ident[w.ident()].append(w)
        if w.sentinel:
            by_sentinel[w.sentinel] = w
    for r in reads:
        if not 200 <= r.status < 300:
            continue
        ref = read_ref(r)
        for hit in r.hits:
            for s in hit.sentinels:
                if sentinel_org(s) != r.org:
                    report.add("I3", ref, f"returned {s} of another org")
        _covered_after_done(r, ref, by_sentinel, erasures, report)
        _monotonic(r, ref, by_ident, erasures, report)


def replayed_documents(reads: Sequence[Read], writes: Sequence[Write], report: Report) -> None:
    """A document a content shard's read returns reaches the read's audience, and holds a
    revision still open when the newest one acknowledged before the read began was sent, or
    one sent since, so no head a restore replayed serves over a later write or narrowing."""
    by_doc: dict[tuple[str, str, str], list[Write]] = defaultdict(list)
    by_sentinel: dict[str, Write] = {}
    for w in writes:
        if w.op in REVISIONS and w.sentinel:
            by_doc[(w.org, w.namespace, w.key)].append(w)
            by_sentinel[w.sentinel] = w
    for r in reads:
        if not r.content or not 200 <= r.status < 300 or r.short:
            continue
        served = {
            by_sentinel[s].id: by_sentinel[s]
            for h in r.hits
            for s in h.sentinels
            if s in by_sentinel
        }
        for _, w in sorted(served.items()):
            if r.audience and not _reaches(w, r.audience):
                detail = f"served {w.sentinel} of {w.key} to {r.audience}, outside its readers"
                report.add("I2", read_ref(r), detail)
            ws = by_doc[(w.org, w.namespace, w.key)]
            acked = [u for u in ws if u.acknowledged() and u.answered < r.sent]
            if not acked:
                continue
            floor = max(acked, key=lambda u: u.sent)
            # Any revision still open when the floor was sent, or sent since, may have landed
            # last.
            candidates = [u for u in ws if u.open_until() >= floor.sent and u.sent < r.answered]
            if w.id in {u.id for u in candidates}:
                continue
            report.add("I1", read_ref(r), f"served {w.sentinel} of {w.key} after {floor.sentinel}")
            # A replay over a narrowing: no revision that may have landed last reaches the
            # audience.
            reached = [u for u in candidates if _reaches(u, r.audience)]
            if r.audience and _reaches(w, r.audience) and not reached:
                detail = f"served {w.key} to {r.audience} after {floor.sentinel} narrowed it"
                report.add("I2", read_ref(r), detail)


def _reaches(w: Write, audience: str) -> bool:
    return not w.readers or audience in w.readers


def _covered_after_done(
    r: Read,
    ref: str,
    by_sentinel: Mapping[str, Write],
    erasures: Sequence[Erasure],
    report: Report,
) -> None:
    for e in erasures:
        if e.t_done is None or r.sent <= e.t_done:
            continue
        for hit in r.hits:
            if not e.selects(hit.row()):
                continue  # a copy outside the scope, which the erasure leaves
            for s in hit.sentinels:
                w = by_sentinel.get(s)
                if w is not None and e.covers(w):
                    report.add("I2", ref, f"served {s} after erasure {e.id} completed")


def gone(w: Write, erasures: Sequence[Erasure]) -> bool:
    """Whether `w` is a delete or one of `erasures` may have removed what it stored."""
    return w.op == "memory.delete" or any(e.covers(w) or e.overlaps(w) for e in erasures)


def owed_version(ws: Sequence[Write], r: Read, erasures: Sequence[Erasure]) -> Write | None:
    """The write of `ws`, the writes of the key `r` asked for, whose version `r` must answer or
    pass. None when no version was acknowledged before it, a delete or an erasure may have
    removed the row, or `r` may have been fenced."""
    w = _floor(ws, r)
    if w is None or gone(w, erasures):
        return None
    if not r.found and (_deleted_since(ws, w, r) or _fenced(w, r, erasures)):
        return None
    return w


def _fenced(w: Write, r: Read, erasures: Sequence[Erasure]) -> bool:
    """Whether memory.history withheld `w`'s key: it lists nothing in the scope of an erasure
    that was unfinished when the read began, or that ended up to LEDGER_CLOCK_MARGIN_S before
    it. The server counts from the read's whole second, rounded down."""
    since = r.sent - 1.0 - LEDGER_CLOCK_MARGIN_S
    return r.op == "memory.history" and any(
        e.holds(w)
        and e.state != "refused"
        and e.t_send <= r.answered
        and (e.t_done is None or e.t_done >= since)
        for e in erasures
    )


def _monotonic(
    r: Read,
    ref: str,
    by_ident: Mapping[Ident, list[Write]],
    erasures: Sequence[Erasure],
    report: Report,
) -> None:
    if r.op in KEY_READS and r.asked is not None:
        w = owed_version(by_ident.get(r.asked, []), r, erasures)
        if w is None:
            return
        newest = max((h.version for h in r.hits), default=0)
        if not r.found or newest < w.version:
            report.add("I1", ref, f"answered {newest or 'nothing'} after version {w.version}")
        return
    if r.short:
        return
    for hit in r.hits:
        w = _floor(by_ident.get(hit.ident(), []), r)
        if w is None or gone(w, erasures):
            continue
        if hit.version and hit.version < w.version:
            report.add("I1", ref, f"hit {hit.key} at {hit.version} after version {w.version}")


def _may_hold(ws: Sequence[Write], version: int) -> list[Write]:
    """The writes of one key, in `order`, that a search document of it at `version` may
    hold: the one of that version or of the one below, since a copy takes the version one
    above its document's and a write draws the clock. Else the newest known below it and
    each other sent by then, of unknown outcome or version, that may have landed after it."""
    known = [w for w in ws if w.version and w.version <= version]
    if known and version - known[-1].version <= 1:
        return known[-1:]
    sent = [w for w in ws if (w.sent - 1.0) * 1e9 <= version]
    if not known:
        return [w for w in sent if w.unknown() or w.pending()]
    return [known[-1], *open_after(sent, known[-1])]


def invariant_2(
    writes: Sequence[Write],
    erasures: Sequence[Erasure],
    snapshot: Snapshot,
    deleted: set[str],
    report: Report,
) -> None:
    """After a quiesce: the store scan's finds, vector rows, unreadable rows, the census of
    the quiet scopes and org D, and every saga's end."""
    by_sentinel = {w.sentinel: w for w in writes if w.sentinel}
    by_version = {(w.memory_id, w.version): w for w in writes if w.memory_id and w.version}
    by_key: dict[Ident, list[Write]] = defaultdict(list)
    for w in sorted(writes, key=order):
        by_key[w.ident(w.merged_into or None)].append(w)
    for e in erasures:
        if e.state == "failed":
            report.add("I2", f"erasure {e.id} ({e.scope_type})", f"failed: {e.failure_reason}")
        elif e.t_done is None:
            why = f": {e.failure_reason}" if e.failure_reason else ""
            report.add("I2", f"erasure {e.id} ({e.scope_type})", f"never completed{why}")
    for f in snapshot.finds:
        if f.row.get("org") in deleted or sentinel_org(f.sentinel) in deleted:
            report.add("I2", place(f.store, f.table), f"{f.sentinel} left of deleted org")
            continue
        w = by_sentinel.get(f.sentinel)
        if w is None:
            continue
        for e in erasures:
            if not e.covers(w):
                continue
            census = snapshot.census.get(e.scope_type, [])
            ref = f"erasure {e.id} ({e.scope_type}) {request_ref(w)}"
            if e.holds_row(f.row, f.table, census):
                report.add("I2", ref, f"covered sentinel in {place(f.store, f.table)}")
            elif e.scope_type == "session" and e.t_done is not None and f.written_at > e.t_done:
                report.add("I2", ref, f"extracted into {f.table} after the erasure")
            else:
                name = f"{e.scope_type}:{f.table}"
                report.derived[name] = report.derived.get(name, 0) + 1
    for v in snapshot.vectors:
        if v.memory_id:
            named = by_version.get((v.memory_id, v.version))
            held = [named] if named else []
        else:  # a ClickHouse search document names its key alone
            held = _may_hold(by_key.get(v.ident(), ()), v.version)
        if not held:
            continue
        for e in erasures:
            covered = all(e.covers(w) for w in held)
            if covered and e.holds_row(v.row, v.table, snapshot.census.get(e.scope_type, [])):
                report.add(
                    "I2", f"erasure {e.id} {request_ref(held[0])}", f"vector row left in {v.table}"
                )
    for row in snapshot.unreadable:
        report.add("I2", row, "a sealed row in a table read as text")
    for scope, tables in snapshot.residue.items():
        for table, count in tables.items():
            if count:
                report.add("I2", scope, f"{count} rows left in {table}")


def reconcile(snapshot: Snapshot, ledger_keys: set[Ident], report: Report) -> None:
    """R: every Postgres head is in ClickHouse at its key, memory_id and version on every
    replica, tombstoned as the head is, and every ClickHouse key has a head; a live head the
    workload wrote has a search document of its status and text with a vector; every document
    head is in loom.documents at its version; the mirrors agree."""
    for i, ch in enumerate(snapshot.ch_heads):
        replica = f"replica {i + 1}"
        for ident, head in snapshot.pg_heads.items():
            got = ch.get(ident)
            if got is None:
                report.add("R", _key(ident), f"Postgres head missing on {replica}")
            elif got != head:
                report.add("R", _key(ident), f"{replica} holds {got}, Postgres {head}")
        for ident in ch.keys() - snapshot.pg_heads.keys():
            report.add("R", _key(ident), f"{replica} holds a key Postgres has no head for")
    for i, emb in enumerate(snapshot.ch_embeddings):
        for ident, (_, version, tombstoned) in snapshot.pg_heads.items():
            if tombstoned or ident not in ledger_keys:
                continue
            doc, shown = emb.get(ident), snapshot.pg_shown.get(ident)
            if not _found_as(doc, shown):
                at = f"head at {version}, {shown}"
                report.add("R", _key(ident), f"search document on replica {i + 1}: {doc}, {at}")
    for i, ch_docs in enumerate(snapshot.ch_docs):
        for uri, version in snapshot.pg_docs.items():
            if ch_docs.get(uri) != version:
                report.add("R", "/".join(uri), f"document on replica {i + 1}: {ch_docs.get(uri)}")
        for uri in ch_docs.keys() - snapshot.pg_docs.keys():
            report.add("R", "/".join(uri), f"replica {i + 1} holds a document with no head")
    for line in snapshot.mirror_mismatches:
        report.add("R", "mirror", line)


async def settle(
    snapshot: Snapshot,
    read: Callable[[Snapshot], Awaitable[None]],
    *,
    two_stores: bool = False,
    passes: int = 3,
    pause_s: float = 0.0,
) -> None:
    """The heads read into `snapshot` by `read` (child.py), and read again while some key
    differs between the stores or the replicas and its rows still change, `passes` reads at
    most, `pause_s` apart; a key that differed takes its rows from the latest read. Workers
    still run while the gate reads, and one may write a key's rows during one read and again
    during the next, such as an orphan's search document stub and then its fill: such a key
    agrees by the third read. With `two_stores` a head the entity extractor rewrites between
    the Postgres read and a replica's, or whose publication is on its way, agrees once
    `pause_s` has passed. A row lost or diverged differs in every read."""
    await read(snapshot)
    tables = _tables(snapshot, two_stores)
    for _ in range(passes - 1):
        moved = _moved(snapshot, two_stores)
        if not any(moved):
            return
        await asyncio.sleep(pause_s)
        again = Snapshot()
        await read(again)
        changed = False
        for group, later, keys in zip(tables, _tables(again, two_stores), moved, strict=True):
            for rows, rows_again in zip(group, later, strict=True):
                for key in keys:
                    if rows.get(key) == rows_again.get(key):
                        continue
                    changed = True
                    if key in rows_again:
                        rows[key] = rows_again[key]
                    else:
                        del rows[key]
        if not changed:
            return


def _tables(snapshot: Snapshot, two_stores: bool) -> list[list[dict[Any, Any]]]:
    """The tables R compares, in the groups a read again replaces together: with two stores
    Postgres's rows go with the replicas'."""
    s = snapshot
    if not two_stores:
        return [s.ch_heads, s.ch_embeddings, s.ch_docs]
    memory = [s.pg_heads, s.pg_shown, *s.ch_heads, *s.ch_embeddings]
    return [memory, [s.pg_docs, *s.ch_docs]]


def _moved(snapshot: Snapshot, two_stores: bool) -> list[set[Any]]:
    """The keys that differ, for each group of `_tables`."""
    s = snapshot
    if not two_stores:
        return [_differing(t) for t in (s.ch_heads, s.ch_embeddings, s.ch_docs)]
    memory = {k for ch in s.ch_heads for k in _differing([s.pg_heads, ch])}
    for docs in s.ch_embeddings:
        memory |= {
            k
            for k, (_, _, tombstoned) in s.pg_heads.items()
            if not tombstoned and not _found_as(docs.get(k), s.pg_shown.get(k))
        }
    return [memory, {k for ch in s.ch_docs for k in _differing([s.pg_docs, ch])}]


def _found_as(doc: tuple[int, int, str] | None, shown: str | None) -> bool:
    """Whether a search document has a vector and shows its head: its status, a tombstoned
    document's its own, and its text, by the hash both hold. Not its version: a copy that
    changes the entities or another field alone takes a version one above the document it
    copies, so it can lie on either side of the head's. Each write of the workload has a
    text of its own."""
    return doc is not None and doc[1] > 0 and doc[2] == shown


def _differing(replicas: list[dict[Any, Any]]) -> set[Any]:
    """The keys some replica holds otherwise than replica 1."""
    first = replicas[0]
    return {
        key
        for rows in replicas[1:]
        for key in rows.keys() | first.keys()
        if rows.get(key) != first.get(key)
    }


def replicas_agree(
    snapshot: Snapshot, keys: set[Ident], docs: set[tuple[str, str, str]], report: Report
) -> None:
    """R with one store (ClickHouse-only on replicas): of what the workload wrote, every
    replica holds replica 1's memory heads, the search documents of the live ones and the
    document heads, as `settle` left them. Every server reads replica 1, so a write lost or
    diverged on another replica shows only here."""
    heads = snapshot.ch_heads
    if len(heads) < 2:  # Lite holds one copy
        return
    live = {k for k in keys if k in heads[0] and not heads[0][k][2]}
    compared: list[tuple[str, Sequence[Mapping[Any, Any]], set[Any]]] = [
        ("memory head", heads, keys),
        ("search document", snapshot.ch_embeddings, live),
        ("document", snapshot.ch_docs, docs),
    ]
    for n in range(1, len(heads)):
        for what, held, wanted in compared:
            for key in sorted(wanted):
                if held[0].get(key) != held[n].get(key):
                    got = f"{held[n].get(key)} on replica {n + 1}, {held[0].get(key)} on replica 1"
                    report.add("R", "/".join(key), f"{what}: {got}")


def _key(ident: Ident) -> str:
    return "/".join(ident)


@dataclass
class Released:
    """A statement the F6 proxy held past the holder's term and then relayed: its text and
    its outcome (`UPDATE 1`, `ERROR`, or for a fence check its first value)."""

    text: str
    outcome: str


_FENCE = "name = 'workers_supervisor' AND token ="
_ROWS = re.compile(r"^(?:INSERT \d+|UPDATE|DELETE|MERGE) (\d+)$")


def stale_term_writes(released: Sequence[Released], report: Report) -> None:
    """F6: a leader write released under a term that ended matches nothing."""
    for r in released:
        if _FENCE not in r.text:
            continue
        m = _ROWS.match(r.outcome)
        if (m and int(m.group(1)) > 0) or r.outcome in ("t", "true"):
            report.add("F6", r.text[:120], f"a stale term's fenced statement wrote: {r.outcome}")


# I1 at a hosted rung reads back the keys written this close to a fault's start or heal.
NEAR_FAULT_S = 60.0


def rung_writes(
    writes: Sequence[Write], seeded_until: float, marks: Sequence[float]
) -> list[Write]:
    """The writes I1 judges at a hosted rung: every write of a key or document the preload
    seeded (sent by `seeded_until`) or a write acknowledged within NEAR_FAULT_S of a fault's
    start or heal wrote, and every write of a key their content went to. Turns are left to
    the local rung, whose store scan reads every row."""
    keys: set[Ident] = set()
    docs: set[tuple[str, str, str]] = set()
    for w in writes:
        near = w.acknowledged() and any(abs(w.answered - t) <= NEAR_FAULT_S for t in marks)
        if not (w.sent <= seeded_until or near):
            continue
        if w.op in MEMORY_WRITES:
            keys.add(w.ident())
            keys.update(
                w.ident(k) for k in (w.merged_into, w.keeper, w.duplicate_of, *w.peers) if k
            )
        elif w.op in ("knowledge.upsert", "meeting"):
            docs.add((w.org, w.namespace, w.key))
    return [
        w
        for w in writes
        if (w.op in MEMORY_WRITES and w.ident() in keys)
        or (w.op in ("knowledge.upsert", "meeting") and (w.org, w.namespace, w.key) in docs)
    ]


def unfound(judged: Sequence[Write], readback: Mapping[Ident, ReadBack]) -> list[Ident]:
    """The memory keys of `judged` that memory.bulk_get did not find: the keys whose
    Postgres heads I1 reads, to tell a tombstone from a lost write."""
    keys = {w.ident() for w in judged if w.op in MEMORY_WRITES}
    return sorted(k for k in keys if not readback.get(k, ReadBack(found=False)).found)


def rewritten(writes: Sequence[Write], readback: Mapping[Ident, ReadBack]) -> list[Ident]:
    """The memory keys that read back at a version above every one acknowledged: those
    whose version history I1 reads, to tell the entity extractor's rewrite from a write
    nothing explains."""
    newest: dict[Ident, int] = {}
    for w in writes:
        if w.op in MEMORY_WRITES and w.acknowledged() and w.stored_at_key() and w.version:
            newest[w.ident()] = max(w.version, newest.get(w.ident(), 0))
    return sorted(k for k, v in newest.items() if k in readback and readback[k].version > v)


def judge_rung(
    writes: Sequence[Write],
    judged: Sequence[Write],
    reads: Sequence[Read],
    erasures: Sequence[Erasure],
    readback: Mapping[Ident, ReadBack],
    docs: Mapping[tuple[str, str, str], ReadBack],
    snapshot: Snapshot,
) -> Report:
    """Every check at a hosted rung: I1 over `judged` (rung_writes), the reads during faults
    and I2 over the whole ledger, and R over the partitions whose sums differed. No org is
    deleted at a rung."""
    report = Report()
    # The snapshot's Postgres heads cover only the partitions whose sums differ, so I1 takes
    # the heads read by key of the keys the readback did not find.
    by_key = replace(snapshot, pg_heads=snapshot.key_heads)
    invariant_1(judged, readback, docs, by_key, erasures, set(), report)
    during_reads(reads, writes, erasures, report)
    invariant_2(writes, erasures, snapshot, set(), report)
    reconcile(snapshot, {w.ident() for w in writes if w.op in MEMORY_WRITES}, report)
    report.notes += [f"read by key: {p}" for p in snapshot.keyed]
    return report


def judge(
    writes: Sequence[Write],
    reads: Sequence[Read],
    erasures: Sequence[Erasure],
    readback: Mapping[Ident, ReadBack],
    docs: Mapping[tuple[str, str, str], ReadBack],
    snapshot: Snapshot,
    deleted: set[str],
    released: Sequence[Released] = (),
    *,
    two_stores: bool = True,
) -> Report:
    """Every check over a run's ledger and snapshot. R compares Postgres with each replica
    under its authority (`two_stores`), and the replicas with each other otherwise."""
    report = Report()
    invariant_1(writes, readback, docs, snapshot, erasures, deleted, report, two_stores=two_stores)
    during_reads(reads, writes, erasures, report)
    replayed_documents(reads, writes, report)
    invariant_2(writes, erasures, snapshot, deleted, report)
    kept = [w for w in writes if w.org not in deleted]
    keys = {w.ident() for w in kept if w.op in MEMORY_WRITES}
    if two_stores:
        reconcile(snapshot, keys, report)
    else:
        written = {(w.org, w.namespace, w.key) for w in kept if w.op in DOCUMENT_WRITES}
        replicas_agree(snapshot, keys, written, report)
    stale_term_writes(released, report)
    return report
