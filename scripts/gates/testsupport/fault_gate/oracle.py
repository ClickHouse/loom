"""The fault gate's oracle: the three invariants and the two-store reconciliation, judged
from the ledger the workload kept, the reads after a quiesce and a snapshot of the stores.
Pure: no I/O; `snapshot.py` reads the stores and the gate reads through Loom.

I1 no lost acknowledged write: after a quiesce what an acknowledged write stored reads back,
unless a later acknowledged write or delete, a covering erasure or org D's deletion removed
it; a write of unknown outcome is wholly present or wholly absent. During faults a read of a
key returns the version acknowledged before it began, or a later one, or reports the
shortfall.
I2 no resurrected erased row: no row of an erasure's scope holds a write it covered, no read
that began after the erasure completed returns one, quiet scopes count zero and no saga
fails for good.
I3 no cross-org read: every result carries only its reader's org's sentinels.
R the stores agree: every Postgres head is in ClickHouse at its version on every replica.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

SENTINEL = re.compile(r"fg:(fg-[a-z]+):(\d+)")
# A key of loom.memory and loom.memory_current: org, namespace, agent, user_id, session_id,
# memory_key.
Ident = tuple[str, str, str, str, str, str]
MEMORY_WRITES = ("memory.set", "memory.update_by_id", "memory.delete", "memory.bulk_set")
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

    def acknowledged(self) -> bool:
        return 200 <= self.status < 300 or (
            self.status == 503 and self.code == "PUBLICATION_PENDING" and self.committed is True
        )

    def unknown(self) -> bool:
        if self.acknowledged():
            return False
        return self.status == 0 or self.unknown_outcome or self.status >= 500

    def ident(self, key: str | None = None) -> Ident:
        return (
            self.org,
            self.namespace,
            self.agent,
            self.user_id,
            self.session_id,
            self.key if key is None else key,
        )

    def stored_at_key(self) -> bool:
        """Whether an acknowledged memory write stored a row at its own key."""
        if self.op == "memory.delete":
            return True
        if any(name.startswith("skipped_") or name == "rejected_pinned" for name in self.lists):
            return False
        if self.verdict in NOT_STORED or "merged" in self.lists:
            return False
        return self.version > 0 and not self.merged_into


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
        if row.get("org") != self.org or table not in set(census):
            return False
        if self.scope_type == "user_id":
            return row.get("user_id") == self.value
        if self.scope_type in ("namespace", "namespace_list"):
            return row.get("namespace") in self.namespaces()
        if self.scope_type == "session":
            namespace, session = self.session()
            return (row.get("namespace"), row.get("session_id")) == (namespace, session)
        if self.scope_type == "speaker":
            return row.get("source_uri") in self.meetings
        return False

    def covers(self, w: Write) -> bool:
        """Covered: a write of the scope acknowledged before the request was sent."""
        return self.holds(w) and w.acknowledged() and w.answered < self.t_send

    def overlaps(self, w: Write) -> bool:
        """A write whose span meets [t_send, t_done]: present or absent, each wholly. A
        contended scope's writes sent before t_stop count too."""
        if not self.holds(w):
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


@dataclass
class VectorRow:
    store: str
    table: str
    row: dict[str, str]
    memory_id: str
    version: int


@dataclass
class Snapshot:
    """What the stores hold for the gate's orgs after a quiesce (snapshot.py)."""

    pg_heads: dict[Ident, tuple[str, int, bool]] = field(default_factory=dict)
    # Per replica: key -> (memory_id, version, tombstoned).
    ch_heads: list[dict[Ident, tuple[str, int, bool]]] = field(default_factory=list)
    # Per replica: key -> (version, embedding_dim).
    ch_embeddings: list[dict[Ident, tuple[int, int]]] = field(default_factory=list)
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


def _req(w: Write) -> str:
    return f"request {w.request or w.id} ({w.op} {w.org}/{w.namespace}/{w.key})"


def _shielded(w: Write, erasures: Sequence[Erasure], deleted: set[str]) -> bool:
    """Whether a covering erasure, an overlapping one or org deletion leaves `w`'s presence
    open."""
    return w.org in deleted or any(e.covers(w) or e.overlaps(w) for e in erasures)


def _later_unknowns(ws: Sequence[Write], after: Write) -> set[str]:
    return {u.sentinel for u in ws if u.unknown() and u.sent >= after.sent - 1.0 and u.sentinel}


def invariant_1(
    writes: Sequence[Write],
    readback: Mapping[Ident, ReadBack],
    docs: Mapping[tuple[str, str, str], ReadBack],
    present: set[str],
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
) -> None:
    """After a quiesce: memory keys (`readback`, memory.bulk_get), documents (`docs`,
    knowledge.get) and conversation turns (`present`, the sentinels the store scan found)."""
    by_ident: dict[Ident, list[Write]] = defaultdict(list)
    for w in writes:
        if w.op in MEMORY_WRITES:
            by_ident[w.ident()].append(w)
    for ident, ws in by_ident.items():
        _memory_key(ident, ws, readback, erasures, deleted, report)
    _elsewhere(writes, readback, erasures, deleted, report)
    _unknown_requests(writes, readback, by_ident, erasures, deleted, report)
    _documents(writes, docs, erasures, deleted, report)
    for w in writes:
        if w.op != "conversation.append" or not w.acknowledged():
            continue
        if not _shielded(w, erasures, deleted) and w.sentinel not in present:
            report.add("I1", _req(w), "acknowledged turn not found in either store")


def _memory_key(
    ident: Ident,
    ws: list[Write],
    readback: Mapping[Ident, ReadBack],
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
) -> None:
    acks = sorted((w for w in ws if w.acknowledged() and w.stored_at_key()), key=_order)
    if not acks:
        return
    last = acks[-1]
    if _shielded(last, erasures, deleted):
        return
    rb = readback.get(ident, ReadBack(found=False))
    unknown = _later_unknowns(ws, last)
    if rb.found and set(rb.sentinels) & unknown:
        return  # a later write of unknown outcome landed
    if last.op == "memory.delete":
        if rb.found and rb.status != "tombstoned":
            report.add("I1", _req(last), f"deleted key reads back at version {rb.version}")
        return
    if not rb.found:
        report.add("I1", _req(last), f"acknowledged write at version {last.version} missing")
    elif rb.version < last.version:
        report.add("I1", _req(last), f"version gone back: {rb.version} < {last.version}")
    elif rb.version > last.version:
        report.add("I1", _req(last), f"unexplained later version {rb.version}")
    elif last.sentinel and last.sentinel not in rb.sentinels:
        report.add("I1", _req(last), "the stored version does not hold its text")
    elif last.row_status in FLAGGED and rb.status != last.row_status:
        report.add("I1", _req(last), f"stored {last.row_status}, read back as {rb.status!r}")


def _order(w: Write) -> float:
    """A write's place among its key's: its version, a nanosecond, or for a delete, which
    answers none, the time it was answered."""
    return float(w.version) if w.version else w.answered * 1e9


def _overwritten(ident: Ident, w: Write, writes: Sequence[Write]) -> bool:
    return any(
        o.ident() == ident and o.acknowledged() and o.stored_at_key() and o.sent > w.sent
        for o in writes
        if o.op in MEMORY_WRITES
    )


def _elsewhere(
    writes: Sequence[Write],
    readback: Mapping[Ident, ReadBack],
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
        report.notes.append(f"{_req(w)} kept at {candidates}")
        idents = [w.ident(k) for k in candidates]
        if any(_overwritten(i, w, writes) for i in idents):
            continue
        if not any(w.sentinel in readback.get(i, ReadBack(False)).sentinels for i in idents):
            report.add("I1", _req(w), f"its content is not at {', '.join(candidates) or 'a peer'}")


def _unknown_requests(
    writes: Sequence[Write],
    readback: Mapping[Ident, ReadBack],
    by_ident: Mapping[Ident, list[Write]],
    erasures: Sequence[Erasure],
    deleted: set[str],
    report: Report,
) -> None:
    """A memory.bulk_set request of unknown outcome is wholly present or wholly absent,
    judged on the entries whose key no later write or erasure changed."""
    requests: dict[int, list[Write]] = defaultdict(list)
    for w in writes:
        if w.op == "memory.bulk_set" and w.unknown() and w.request:
            requests[w.request].append(w)
    for request, entries in requests.items():
        seen = []
        for w in entries:
            if _shielded(w, erasures, deleted) or _overwritten(w.ident(), w, writes):
                continue
            rb = readback.get(w.ident(), ReadBack(False))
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
        if w.op in ("knowledge.upsert", "meeting"):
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
                    report.add("I1", _req(w), f"meeting line of {w.speaker} missing")
            continue
        acks = sorted((w for w in ws if w.acknowledged()), key=lambda w: (w.version, w.answered))
        if not acks or _shielded(acks[-1], erasures, deleted):
            continue
        last = acks[-1]
        if rb.found and set(rb.sentinels) & _later_unknowns(ws, last):
            continue
        if not rb.found or last.sentinel not in rb.sentinels:
            report.add("I1", _req(last), "acknowledged document revision not read back")


def _expected(
    ident: Ident, before: float, writes_by_ident: Mapping[Ident, list[Write]]
) -> Write | None:
    acks = [
        w
        for w in writes_by_ident.get(ident, ())
        if w.acknowledged() and w.stored_at_key() and w.answered < before
    ]
    return max(acks, key=lambda w: w.version, default=None)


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
        ref = f"request {r.id} ({r.op} {r.org})"
        for hit in r.hits:
            for s in hit.sentinels:
                if sentinel_org(s) != r.org:
                    report.add("I3", ref, f"returned {s} of another org")
        _covered_after_done(r, ref, by_sentinel, erasures, report)
        _monotonic(r, ref, by_ident, erasures, report)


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
            for s in hit.sentinels:
                w = by_sentinel.get(s)
                if w is not None and e.covers(w) and hit.org == e.org:
                    report.add("I2", ref, f"served {s} after erasure {e.id} completed")


def _monotonic(
    r: Read,
    ref: str,
    by_ident: Mapping[Ident, list[Write]],
    erasures: Sequence[Erasure],
    report: Report,
) -> None:
    def gone(w: Write) -> bool:
        return any(e.covers(w) or e.overlaps(w) for e in erasures) or w.op == "memory.delete"

    if r.op in ("memory.get", "memory.history") and r.asked is not None:
        w = _expected(r.asked, r.sent, by_ident)
        if w is None or gone(w):
            return
        newest = max((h.version for h in r.hits), default=0)
        if not r.found or newest < w.version:
            report.add("I1", ref, f"answered {newest or 'nothing'} after version {w.version}")
        return
    if r.short:
        return
    for hit in r.hits:
        w = _expected(hit.ident(), r.sent, by_ident)
        if w is not None and not gone(w) and hit.version and hit.version < w.version:
            report.add("I1", ref, f"hit {hit.key} at {hit.version} after version {w.version}")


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
    # A ClickHouse search document has no memory_id: its version, a nanosecond, names it.
    by_version.update({("", w.version): w for w in writes if w.version})
    for e in erasures:
        if e.state == "failed":
            report.add("I2", f"erasure {e.id} ({e.scope_type})", f"failed: {e.failure_reason}")
        elif e.t_done is None:
            report.add("I2", f"erasure {e.id} ({e.scope_type})", "never completed")
    for f in snapshot.finds:
        if f.row.get("org") in deleted or sentinel_org(f.sentinel) in deleted:
            report.add("I2", f"{f.store}:{f.table}", f"{f.sentinel} left of deleted org")
            continue
        w = by_sentinel.get(f.sentinel)
        if w is None:
            continue
        for e in erasures:
            if not e.covers(w):
                continue
            census = snapshot.census.get(e.scope_type, [])
            ref = f"erasure {e.id} ({e.scope_type}) {_req(w)}"
            if e.holds_row(f.row, f.table, census):
                report.add("I2", ref, f"covered sentinel in {f.store}:{f.table}")
            elif e.scope_type == "session" and e.t_done is not None and f.written_at > e.t_done:
                report.add("I2", ref, f"extracted into {f.table} after the erasure")
            else:
                name = f"{e.scope_type}:{f.table}"
                report.derived[name] = report.derived.get(name, 0) + 1
    for v in snapshot.vectors:
        w = by_version.get((v.memory_id, v.version))
        if w is None:
            continue
        for e in erasures:
            if e.covers(w) and e.holds_row(v.row, v.table, snapshot.census.get(e.scope_type, [])):
                report.add("I2", f"erasure {e.id} {_req(w)}", f"vector row left in {v.table}")
    for row in snapshot.unreadable:
        report.add("I2", row, "a sealed row in a table read as text")
    for scope, tables in snapshot.residue.items():
        for table, count in tables.items():
            if count:
                report.add("I2", scope, f"{count} rows left in {table}")


def reconcile(snapshot: Snapshot, ledger_keys: set[Ident], report: Report) -> None:
    """R: every Postgres head is in ClickHouse at its key, memory_id and version on every
    replica, tombstoned as the head is, and every ClickHouse key has a head; a live head the
    workload wrote has its search document at that version with a vector; every document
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
            doc = emb.get(ident)
            if doc is None or doc[0] != version or doc[1] <= 0:
                report.add("R", _key(ident), f"search document on replica {i + 1}: {doc}")
    for i, ch_docs in enumerate(snapshot.ch_docs):
        for doc, version in snapshot.pg_docs.items():
            if ch_docs.get(doc) != version:
                report.add("R", "/".join(doc), f"document on replica {i + 1}: {ch_docs.get(doc)}")
        for doc in ch_docs.keys() - snapshot.pg_docs.keys():
            report.add("R", "/".join(doc), f"replica {i + 1} holds a document with no head")
    for line in snapshot.mirror_mismatches:
        report.add("R", "mirror", line)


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


def judge(
    writes: Sequence[Write],
    reads: Sequence[Read],
    erasures: Sequence[Erasure],
    readback: Mapping[Ident, ReadBack],
    docs: Mapping[tuple[str, str, str], ReadBack],
    snapshot: Snapshot,
    deleted: set[str],
    released: Sequence[Released] = (),
) -> Report:
    report = Report()
    invariant_1(writes, readback, docs, snapshot.present, erasures, deleted, report)
    during_reads(reads, writes, erasures, report)
    invariant_2(writes, erasures, snapshot, deleted, report)
    keys = {w.ident() for w in writes if w.op in MEMORY_WRITES and w.org not in deleted}
    reconcile(snapshot, keys, report)
    stale_term_writes(released, report)
    return report
