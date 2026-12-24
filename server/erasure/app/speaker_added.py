"""The rows a person erasure's requester adds from the identifier search
(docs/architecture/speaker-erasure.md#rows-added-from-the-identifier-search).

**Preview.** The first call writes the record's person row (`PersonRecord`): a digest of
the identifiers as given, the person's keyed hashes (with the chat member ids the preview
resolved), the hashes of the forms the search reads with how each writes the person, and
each namespace the preview answered with its part of the hash. Each page of keys the
requester adds (`Resolver`) is read again: a key the caller cannot read or that does not
exist answers `missing`, one whose current text names the person on no line `no_match`;
every other one is labelled (`added_rows.label_for`) and recorded as a `preview_added`
row under its own namespace, with the keyed hashes of its matched lines, never their
text. A call with `preview_id` adds pages to that record without previewing again, and
every answer lists the record's added rows a page at a time, each one the current caller
reads, with its current text read again (`listing`).

**Confirmation.** `plan` checks the record's added rows for `prepare` in one pass: the
leave-outs name recorded rows, the confirming caller is shown every row the erasure
changes, each one still writes each line the preview showed, and each namespace the
preview did not search that needs an entry has room for one; the hash of the rows the
erasure changes is kept in the stored scope. The confirming caller must itself be
allowed to erase there (`check_reach`): a preview's labels are its previewer's.
`speaker.suppress` copies the record's added rows once, while the rows it changes still
hash as confirmed (`copy_rows`): a call with `preview_id` may add rows after the
confirmation. It writes the entries' added addresses, forms and units (`entry_parts`).
`step` (`speaker.added`, after `speaker.derived`) erases each kept row by its label and
kind, each recorded as an `added` item before its write, and a resume keeps each
recorded outcome: a memory with every version, an upload or synced document whole, a
repository document's versions below its head, the person's item in a namespace the
preview did not search by the rewrite of their units. A document a hold covers is
recorded `held` with what its release does (`released`) and waits for its hold: the
person's item through the rewrite's own wait row, a repository's document through a
`speaker_added_below` wait row and any other one through a `speaker_added` wait row, run
by the release runners registered at the end of this module.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal, cast

from server.auth import authz, machines
from server.code.domain.index.repo_documents import ADDRESS_ROOT
from server.core import ch, label_scope
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import AuthInsufficientError, PreconditionFailedError, ValidationError
from server.core.hashing import sha256_value
from server.core.naming import is_reserved_name
from server.core.read_envelope import NextCall
from server.erasure.api.models_speaker import (
    AddedRowsPage,
    SpeakerAddedLine,
    SpeakerAddedRow,
    SpeakerAddedUnrecorded,
)
from server.erasure.app import hold_waits
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import added_rows as ar
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.added_rows import Outcome
from server.erasure.domain.keep_out import FormKind
from server.erasure.domain.person_hash import key_prefix, person_hash
from server.erasure.domain.scopes import (
    PERSON_ADDED_MIGRATION,
    DecisionReach,
    SpeakerScope,
    parse_speaker_scope,
)
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store.speaker_items import Item, dumps, key_text
from server.knowledge.app import document_state, legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.legal_holds import HeldSet, source_name_of
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.memory.app import derived_erasure, id_namespace
from server.memory.domain.lineage import MemoryKey
from server.operations.base import Role

ITEM: Final = "added"  # the saga's item of each kept added row, with its outcome
WAIT: Final = "speaker_added"  # the wait row of a held added document its release erases
# The wait row of a held repository document whose release purges below its head: the
# action is the row's own, since the saga's items expire before a hold may end.
WAIT_BELOW: Final = "speaker_added_below"
PAGE: Final = 20  # not a setting: documents one read loads, as the saga's pages
BATCH: Final = 500  # not a setting: recorded added rows one read of the record takes
# The outcomes of a row the step erased, counted by kind on the receipt.
_ERASED: Final = frozenset({"erased", "already_removed"})
# The labels whose recorded lines a confirmation reads again: the others are left, or
# are a repository's document, whose head its repository writes whatever it reads.
_STALE_CHECKED: Final = frozenset({"erased_whole", "matched_item"})


# ============================================================
# The person row
# ============================================================


def identifiers_digest(
    org: str,
    emails: Iterable[str],
    slack_ids: Iterable[str],
    names: Iterable[str],
    upstream_ids: Iterable[str],
) -> str:
    """The identifiers a preview was asked for, keyed by the org as `person_hash` is: a
    call adding rows to its record must send the same ones."""
    given = [
        sorted({e.strip().lower() for e in emails}),
        sorted({s.strip() for s in slack_ids}),
        sorted({n.strip() for n in names}),
        sorted({u.strip() for u in upstream_ids}),
    ]
    return hashlib.sha256(f"{key_prefix(org)}ids:{json.dumps(given)}".encode()).hexdigest()


def _hashes(org: str, kind: str, values: Iterable[str]) -> frozenset[str]:
    out: set[str] = set()
    for v in values:
        try:
            out.add(person_hash(org, kind, v))  # type: ignore[arg-type]
        except ValueError:
            continue
    return frozenset(out)


def hashed_person(org: str, person: sm.ClearPerson) -> sm.HashedPerson:
    """`person` as the record keeps it: `person_hash` of each identifier."""
    return sm.HashedPerson(
        org,
        _hashes(org, "email", person.emails),
        _hashes(org, "slack_id", person.slack_ids),
        _hashes(org, "name", person.names),
        uids=_hashes(org, "uid", person.uids),
    )


@dataclass(frozen=True, slots=True)
class PersonRecord:
    """The preview record's person row: what a call adding rows reads instead of
    previewing again."""

    at: datetime
    digest: str
    person: sm.HashedPerson
    forms: Mapping[str, FormKind]  # keep_out.form_kinds of the forms the search reads
    parts: Mapping[str, str]  # each namespace the preview answered -> its part of the hash

    def item(self) -> Item:
        p = self.person
        value = {
            "at": self.at.isoformat(),
            "digest": self.digest,
            "emails": sorted(p.emails),
            "slack_ids": sorted(p.slack_ids),
            "names": sorted(p.names),
            "uids": sorted(p.uids),
            "forms": dict(sorted(self.forms.items())),
            "parts": dict(sorted(self.parts.items())),
        }
        return (speaker_items.PREVIEW_PERSON, "", "", dumps(value))

    @classmethod
    def of_value(cls, org: str, v: Mapping[str, Any]) -> PersonRecord:
        def hashes(name: str) -> frozenset[str]:
            return frozenset(str(h) for h in v.get(name) or ())

        return cls(
            at=datetime.fromisoformat(str(v["at"])),
            digest=str(v.get("digest") or ""),
            person=sm.HashedPerson(
                org, hashes("emails"), hashes("slack_ids"), hashes("names"), uids=hashes("uids")
            ),
            forms={str(h): cast(FormKind, k) for h, k in (v.get("forms") or {}).items()},
            parts={str(k): str(h) for k, h in (v.get("parts") or {}).items()},
        )


async def person_record(
    org: str, preview_id: str, *, younger_than: timedelta = speaker_items.PREVIEW_CONFIRMABLE
) -> PersonRecord | None:
    """The record's person row written less than `younger_than` ago, by default while it
    may still be confirmed; None for a record an earlier build wrote, or one older."""
    value = await speaker_items.preview_person(org, preview_id, younger_than=younger_than)
    return None if value is None else PersonRecord.of_value(org, value)


# ============================================================
# Resolving the added keys
# ============================================================


async def _readable(org: str, ns: str) -> bool:
    """Whether the current caller reads the rows of `ns` itself: never a mirror, a code
    store or a derived shadow, whose rows a caller reads through its target alone."""
    return not is_reserved_name(ns) and await authz.row_reach(org, ns, Role.VIEWER) is True


async def _reads(org: str, namespaces: Iterable[str]) -> dict[str, bool]:
    """namespace -> `_readable`, asked once a namespace: what the resolver reads, and
    what a listing or a receipt shows of a row."""
    return {ns: await _readable(org, ns) for ns in sorted(set(namespaces))}


Row = tuple[str, str, Mapping[str, Any]]  # a recorded row: namespace, key, value


async def _named(org: str, rows: Sequence[Row]) -> set[tuple[str, str]]:
    """Of recorded rows in namespaces the caller reads, those the caller's label scope
    admits by the removals each row's head carried when it was recorded
    (`label_scope.admits`, as a read of the row asks it): a row deleted since is judged
    as it was added, and a row a read withholds from the caller is not named, as a key it
    sends to a preview answers `missing`."""
    if not rows:
        return set()
    label = await label_scope.scope(org, {ns for ns, _key, _v in rows})
    return {
        (ns, key)
        for ns, key, v in rows
        if label_scope.admits({"namespace": ns, "reach_removed": v.get("reach_removed")}, label)
    }


async def _shown(org: str, rows: Sequence[Row]) -> list[Row]:
    """Of recorded rows, those the caller may be shown: in a namespace it reads
    (`_reads`), carrying no removal its label scope leaves out (`_named`). What the
    listing, the confirmation and the receipt name."""
    readable = await _reads(org, (ns for ns, _key, _v in rows))
    named = await _named(org, [r for r in rows if readable[r[0]]])
    return [r for r in rows if (r[0], r[1]) in named]


def _match(person: sm.HashedPerson, d: docs.LoadedDoc | None) -> Literal["item", "name_only", ""]:
    """How the person's matching takes a discussion document: their item by a strong key,
    by a name alone, or not at all (no turn map: not a discussion)."""
    if d is None:
        return ""
    basis = sm.match_turn_map(person, d.turn_map, d.text, selected=None).basis
    return "item" if basis in sm.STRONG_BASES else "name_only" if basis == "name_only" else ""


@dataclass(frozen=True, slots=True)
class _Memory:
    """The live head an added memory id names, as the memory authority holds it."""

    key: MemoryKey
    version: int
    text: str  # what it is matched by: its value, or for a high-sensitivity row its key alone
    value: str  # its value, which only an export serves of a high-sensitivity row
    high: bool
    reach_removed: tuple[str, ...]  # the removals it carries (labels.md)
    withheld: bool  # the caller's label scope leaves it out: no text is served

    def served(self) -> str:
        """The text a read serves the caller: the one it is matched by, since a memory
        hides no passage."""
        return self.text


async def _memory_heads(
    org: str, pairs: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], _Memory]:
    """(namespace, memory id) -> the live head of each pair's id in its namespace, read
    current from the memory authority (`id_namespace.heads_with_admission`), `withheld`
    when the request's label scope leaves it out; a pair whose id no head carries now,
    deleted or redacted, is absent."""
    by_ns: dict[str, list[str]] = defaultdict(list)
    for ns, memory_id in pairs:
        by_ns[ns].append(memory_id)
    out: dict[tuple[str, str], _Memory] = {}
    n = ar.ADDED_PAGE_KEYS
    for ns, ids in sorted(by_ns.items()):
        for i in range(0, len(ids), n):
            heads = await id_namespace.heads_with_admission(org, ns, ids[i : i + n])
            for given, (h, admitted) in heads.items():
                if h.redacted_at is not None or h.status == "tombstoned":
                    continue
                high = h.sensitivity == "high"
                value = h.value_text or json.dumps(h.value)
                out[(ns, given)] = _Memory(
                    key=(h.namespace, h.agent, h.user_id, h.session_id, h.memory_key),
                    version=h.version,
                    text=h.memory_key if high else value,
                    value=value,
                    high=high,
                    reach_removed=tuple(h.reach_removed),
                    withheld=not admitted,
                )
    return out


@dataclass(frozen=True, slots=True)
class _Matched:
    """What an added document's record keeps of its head, never its text."""

    revision: int
    line_sha256: list[str]
    synced: bool
    match: Literal["item", "name_only", ""]
    reach_removed: list[str]  # the removals the head carries, which a receipt's reader must hold


@dataclass
class Resolver:
    """One call's added pages, each key read and recorded or answered unrecorded."""

    org: str
    preview_id: str
    record: PersonRecord
    writer: speaker_items.PreviewWriter
    may_erase: Callable[[str], Awaitable[bool]]
    unrecorded: list[SpeakerAddedUnrecorded] = field(default_factory=list)
    recorded: int = 0  # rows this call recorded
    # (namespace, key) of each key this call's own pages sent, a memory id sent with no
    # namespace under '' and under the namespace it resolves to: the only keys answered
    # unrecorded.
    sent: set[tuple[str, str]] = field(default_factory=set)

    def _unrecorded(self, ns: str, keys: Iterable[str], reason: ar.Unrecorded) -> None:
        """Answer each of `keys` in `ns` that this call's own pages sent as unrecorded."""
        words = ar.UNRECORDED_WORDS[reason]
        self.unrecorded += [
            SpeakerAddedUnrecorded(namespace=ns, key=k, reason=reason, words=words)
            for k in sorted(keys)
            if (ns, k) in self.sent
        ]

    async def add(
        self, pages: Sequence[AddedRowsPage], carried: Sequence[AddedRowsPage] = ()
    ) -> None:
        """Read and record the keys of `pages` and of the pages a completed erasure
        carries (`carried`), then close the record. Only a key `pages` sent is answered
        unrecorded: a carried one the caller cannot read, or gone since, is left out
        unnamed, as the erasure's receipt leaves out a row the caller does not read."""
        self.sent |= {(p.namespace or "", k) for p in pages for k in (*p.documents, *p.memories)}
        documents: dict[str, set[str]] = defaultdict(set)
        pairs: set[tuple[str, str]] = set()
        loose: set[str] = set()
        for p in (*pages, *carried):
            if p.namespace is None:
                loose.update(p.memories)
                continue
            documents[p.namespace].update(p.documents)
            pairs.update((p.namespace, m) for m in p.memories)
        readable = await _reads(self.org, [*documents, *(ns for ns, _m in pairs)])
        for ns, uris in sorted(documents.items()):
            if readable[ns]:
                await self._documents(ns, sorted(uris))
            else:
                self._unrecorded(ns, uris, "missing")
        for ns in sorted({ns for ns, _m in pairs if not readable[ns]}):
            self._unrecorded(ns, (m for n, m in pairs if n == ns), "missing")
        pairs = {(ns, m) for ns, m in pairs if readable[ns]}
        ids, n = sorted(loose), ar.ADDED_PAGE_KEYS
        for i in range(0, len(ids), n):
            page = ids[i : i + n]
            # A mirror, a code store or a derived shadow holds no row of the requester's
            # own: such an id is answered as one no namespace holds.
            found = {
                m: ns
                for m, ns in (await id_namespace.namespaces_for_ids(self.org, page)).items()
                if not is_reserved_name(ns)
            }
            self._unrecorded("", set(page) - found.keys(), "missing")
            self.sent |= {(ns, m) for m, ns in found.items()}
            pairs.update((ns, m) for m, ns in found.items())
        await self._memories(sorted(pairs))
        await self.writer.close()

    async def _documents(self, ns: str, uris: Sequence[str]) -> None:
        """Each document of `uris` read a PAGE at a time, so a call holds one page's
        texts: its head as a read serves it to the caller, kept as its line hashes and
        facts, then labelled and recorded. A head the read withholds (a copy whose source
        is unverified, a row the caller's label scope leaves out) answers as a missing
        one. The stored text is matched, a passage its original hid with it: the erasure
        removes that too."""
        found: dict[str, _Matched] = {}
        missing: list[str] = []
        no_match: list[str] = []
        for i in range(0, len(uris), PAGE):
            page = uris[i : i + PAGE]
            served = await docs.served_heads(self.org, ns, page)
            heads = {u: h.row for u, h in served.items() if not h.withheld}
            missing += [u for u in page if u not in heads]
            lines = {
                u: ar.matched_lines(self.org, h.content, self.record.forms)
                for u, h in heads.items()
            }
            no_match += [u for u in page if u in lines and not lines[u]]
            kept = [u for u in page if lines.get(u)]
            # The turn maps of the heads just read: one revision is matched and recorded.
            loaded = await docs.loaded(self.org, ns, [heads[u] for u in kept])
            for u in kept:
                found[u] = _Matched(
                    revision=heads[u].revision,
                    line_sha256=sorted({ar.line_sha256(self.org, m.text) for m in lines[u]}),
                    synced=source_name_of(heads[u].tags) is not None,
                    match=_match(self.record.person, loaded.get(u)),
                    reach_removed=sorted(heads[u].reach_removed),
                )
        self._unrecorded(ns, missing, "missing")
        self._unrecorded(ns, no_match, "no_match")
        if found:
            await self._record_documents(ns, found)

    async def _record_documents(self, ns: str, found: Mapping[str, _Matched]) -> None:
        """Each matched document of `ns` labelled and recorded."""
        kept = sorted(found)
        _held, on_hold = await legal_holds.held_now(self.org, ns, kept)
        listed = await speaker_items.values(
            self.org, self.preview_id, speaker_items.PREVIEW_DOC, ns, kept
        )
        derived = await speaker_items.preview_keys(
            self.org,
            self.preview_id,
            speaker_items.PREVIEW_DERIVED,
            [derived_rows.document_key(ns, u) for u in kept],
        )
        erasable = await self.may_erase(ns)
        searched = ns in self.record.parts
        rows: list[Item] = []
        for uri in kept:
            m = found[uri]
            facts = ar.AddedFacts(
                covered=uri in listed
                or derived_rows.document_key(ns, uri) in derived
                or (searched and m.match == "item"),
                erasable=erasable,
                match=m.match,
                repo_file=uri.startswith(ADDRESS_ROOT),
            )
            value = {
                "kind": "document",
                "label": ar.label_for(facts),
                "revision": m.revision,
                "line_sha256": m.line_sha256,
                "synced": m.synced,
                "held": uri in on_hold,
                "repo_file": facts.repo_file,
                "searched": searched,
                "reach_removed": m.reach_removed,
            }
            rows.append((speaker_items.PREVIEW_ADDED, ns, uri, dumps(value)))
        await self._write(rows)

    async def _memories(self, pairs: Sequence[tuple[str, str]]) -> None:
        """Each memory head of `pairs` matched, labelled and recorded; one the caller's
        label scope leaves out answers as a missing one."""
        heads = {p: h for p, h in (await _memory_heads(self.org, pairs)).items() if not h.withheld}
        for ns, memory_id in pairs:
            if (ns, memory_id) not in heads:
                self._unrecorded(ns, [memory_id], "missing")
        lines = {p: ar.matched_lines(self.org, h.text, self.record.forms) for p, h in heads.items()}
        for (ns, memory_id), found in sorted(lines.items()):
            if not found:
                self._unrecorded(ns, [memory_id], "no_match")
        live = sorted(p for p, found in lines.items() if found)
        derived = await speaker_items.preview_keys(
            self.org,
            self.preview_id,
            speaker_items.PREVIEW_DERIVED,
            [k for p in live for k in _derived_keys(heads[p].key)],
        )
        rows: list[Item] = []
        for ns, memory_id in live:
            h = heads[(ns, memory_id)]
            facts = ar.AddedFacts(
                covered=any(k in derived for k in _derived_keys(h.key)),
                erasable=await self.may_erase(ns),
                match="",
                repo_file=False,
            )
            value = {
                "kind": "memory",
                "label": ar.label_for(facts),
                "revision": h.version,
                "line_sha256": sorted(
                    {ar.line_sha256(self.org, m.text) for m in lines[(ns, memory_id)]}
                ),
                "mkey": list(h.key[1:]),
                "high": h.high,
                "searched": ns in self.record.parts,
                "reach_removed": sorted(h.reach_removed),
            }
            rows.append((speaker_items.PREVIEW_ADDED, ns, memory_id, dumps(value)))
        await self._write(rows)

    async def _write(self, rows: Sequence[Item]) -> None:
        await self.writer.add(rows)
        self.recorded += len(rows)


def _derived_keys(key: MemoryKey) -> list[str]:
    """The keys a preview record holds a memory under when it found it: as a decision or
    as a derived memory."""
    return [key_text(key), derived_rows.memory_key_text("memory", key)]


def _mkey(ns: str, v: Mapping[str, Any]) -> MemoryKey:
    agent, user_id, session_id, memory_key = (str(p) for p in v.get("mkey") or ("", "", "", ""))
    return (ns, agent, user_id, session_id, memory_key)


async def _added_pages(
    org: str, record_id: str, *, saga_run: saga.SpeakerRun | None = None
) -> AsyncIterator[list[tuple[str, str, dict[str, Any]]]]:
    """The recorded added rows, (namespace, key, value) a page at a time: a preview
    record's or a completed saga's copy of one, or with `saga_run` that running saga's."""
    if saga_run is not None:
        async for rows in saga_run.recorded(speaker_items.PREVIEW_ADDED, None, limit=BATCH):
            yield [(ns, key, json.loads(v or "{}")) for _k, ns, key, v in rows]
        return
    after: speaker_items.After = None
    while rows := await speaker_items.items_page(
        org, record_id, speaker_items.PREVIEW_ADDED, after, BATCH
    ):
        yield [(ns, key, json.loads(v or "{}")) for _k, ns, key, v in rows]
        if len(rows) < BATCH:
            return
        after = (rows[-1][1], rows[-1][2])


def _hashed(ns: str, key: str, v: Mapping[str, Any]) -> list[Any]:
    """A recorded row as the added rows' part of `preview_sha256` covers it: its key,
    label and line hashes."""
    return [ns, key, v.get("label"), sorted(v.get("line_sha256") or ())]


async def added_part(org: str, preview_id: str) -> tuple[str | None, int]:
    """(the added rows' part of `preview_sha256`, how many rows the record holds as
    added), from one read of the record; the part is None when it holds none, so a
    preview with no added row hashes as an earlier build's."""
    entries: list[list[Any]] = []
    async for rows in _added_pages(org, preview_id):
        entries += [_hashed(ns, k, v) for ns, k, v in rows]
    return (sha256_value(entries) if entries else None), len(entries)


_NOT_CARRIED: Final = (
    "from_erasure names no completed person erasure requested less than 89 days ago whose "
    "namespaces you administer; preview without it"
)


@dataclass(frozen=True, slots=True)
class Carried:
    """What Preview again carries from a completed erasure: its added rows' keys as
    pages, and the ones it left out."""

    pages: list[AddedRowsPage]
    left_out: tuple[str, ...]


async def carried(org: str, erasure_id: str) -> Carried:
    """The added rows of a completed person erasure of `org`, requested less than 89
    days ago, whose every namespace the caller administers; ValidationError otherwise,
    one answer for each case, so an id never shows whether it exists."""
    row = await erasure_ledger.fetch_request_status(erasure_id)
    if (
        row is None
        or str(row["org"]) != org
        or str(row["scope_type"]) != "speaker"
        or str(row["status"]) != "completed"
        or naive_utc_now() - to_naive_utc(row["requested_at"]) >= speaker_items.PREVIEW_CONFIRMABLE
    ):
        raise ValidationError(_NOT_CARRIED, reason="erasure_not_found")
    scope = parse_speaker_scope(str(row["scope_value"]))
    for ns in scope.namespaces:
        if not await authz.row_in_scope(org, ns, Role.ADMIN, hides_answer=False):
            raise ValidationError(_NOT_CARRIED, reason="erasure_not_found")
    documents: dict[str, list[str]] = defaultdict(list)
    memories: dict[str, list[str]] = defaultdict(list)
    async for rows in _added_pages(org, erasure_id):
        for ns, key, v in rows:
            (documents if v.get("kind") == "document" else memories)[ns].append(key)
    return Carried(pages=_pages_of(documents, memories), left_out=scope.added_left_out)


def _pages_of(
    documents: Mapping[str, Sequence[str]], memories: Mapping[str, Sequence[str]]
) -> list[AddedRowsPage]:
    """The keys as `added_rows` pages, ADDED_PAGE_KEYS of a kind a page: documents by
    namespace, then memory ids with theirs."""
    n = ar.ADDED_PAGE_KEYS
    pages = [
        AddedRowsPage(namespace=ns, documents=list(keys[i : i + n]))
        for ns, keys in sorted(documents.items())
        for i in range(0, len(keys), n)
    ]
    return pages + [
        AddedRowsPage(namespace=ns, memories=list(keys[i : i + n]))
        for ns, keys in sorted(memories.items())
        for i in range(0, len(keys), n)
    ]


# ============================================================
# The listing
# ============================================================


@dataclass(frozen=True, slots=True)
class Listing:
    rows: list[SpeakerAddedRow]
    next_cursor: str | None


def _cursor_scope(org: str, preview_id: str) -> list[str]:
    return ["erasure.speaker_preview.added", org, preview_id]


def next_call(arguments: Mapping[str, Any], cursor: str | None) -> NextCall | None:
    """The call that lists the next page of added rows: this call's identifiers and
    preview, from `cursor`."""
    if cursor is None:
        return None
    return NextCall(op="erasure.speaker_preview", arguments={**arguments, "added_cursor": cursor})


async def listing(org: str, preview_id: str, record: PersonRecord, cursor: str | None) -> Listing:
    """One page of the record's added rows from `cursor` (ADDED_LISTED at most), each one
    the current caller reads, with the lines of its current text whose hash the record
    holds, as a read serves that text to the caller (numbered as `knowledge.get` numbers
    them, never from a passage the original hid), and how many it holds that are no
    longer there. Whoever added it, a continuation answers only what its own caller may
    read: a row `_shown` leaves out (its namespace no longer read, or a removal recorded
    with it that the caller does not hold, a row deleted since too) is left out, its text
    never read, and so is one a read withholds from the caller now (a copy whose source
    is unverified, or one the caller's label scope leaves out), as a key sent now would
    answer `missing`. The hash still covers every recorded row."""
    after: speaker_items.After = None
    if cursor:
        ns, key = json.loads(decode_bound_key(cursor, _cursor_scope(org, preview_id)))
        after = (str(ns), str(key))
    page = await speaker_items.items_page(
        org, preview_id, speaker_items.PREVIEW_ADDED, after, ar.ADDED_LISTED + 1
    )
    more = len(page) > ar.ADDED_LISTED
    page = page[: ar.ADDED_LISTED]
    rows = await _shown(org, [(ns, key, json.loads(v or "{}")) for _t, ns, key, v in page])
    current: dict[tuple[str, str], _Current] = {}
    withheld: set[tuple[str, str]] = set()
    async for ns, key, v, h in _heads(org, rows):
        if h.served is None:
            withheld.add((ns, key))
        else:
            current[(ns, key)] = _still(org, v, h.stored, h.served(), record.forms)
    out: list[SpeakerAddedRow] = []
    for ns, key, v in rows:
        if (ns, key) in withheld:
            continue
        # A row gone since shows no line and counts every recorded one gone.
        now = current.get((ns, key)) or _Current(gone=len(_recorded(v)))
        label = cast(ar.Label, v.get("label"))
        kind = cast(ar.AddedKind, v.get("kind"))
        out.append(
            SpeakerAddedRow(
                namespace=ns,
                key=key,
                kind=kind,
                label=label,
                words=ar.words_of(label, kind, synced=bool(v.get("synced"))),
                synced=bool(v.get("synced")),
                held=bool(v.get("held")),
                repo_file=bool(v.get("repo_file")),
                not_searched=not v.get("searched"),
                lines=[
                    SpeakerAddedLine(line=m.number, text=m.shown, kind=m.kind) for m in now.shown
                ],
                lines_gone=now.gone,
                value_withheld=bool(v.get("high")),
            )
        )
    last = page[-1] if more else None
    nxt = (
        encode_bound_key(_cursor_scope(org, preview_id), json.dumps([last[1], last[2]]))
        if last is not None
        else None
    )
    return Listing(rows=out, next_cursor=nxt)


async def recorded_page(
    org: str, preview_id: str, after: speaker_items.After, limit: int
) -> list[Row]:
    """One page of a preview record's added rows, every namespace, in (namespace, key)
    order after `after`."""
    page = await speaker_items.items_page(
        org, preview_id, speaker_items.PREVIEW_ADDED, after, limit
    )
    return [(ns, key, json.loads(v or "{}")) for _t, ns, key, v in page]


async def exported(
    org: str, rows: Sequence[Row], forms: Mapping[str, FormKind]
) -> list[dict[str, Any]]:
    """The export's rows of the recorded added rows `rows`: each one the caller is shown
    (`_shown`) that a read serves the caller now, marked `added`, with its current text
    and the lines of it that matched, as the listing numbers them. A high-sensitivity
    memory comes with its value, its key, id and version beside `sensitivity: high`, so
    the export audits it as a read by key does. A row gone since, or one a read
    withholds from the caller, is left out with no count."""
    # person-only: an admin's export of a person serves the added rows' text whole
    shown = await _shown(org, rows)
    documents = [(ns, key, v) for ns, key, v in shown if v.get("kind") == "document"]
    out: list[dict[str, Any]] = []
    async for ns, key, v, h in _heads(org, documents):
        if h.served is not None:
            text = h.served()
            out.append(_exported_row(ns, key, v, _still(org, v, h.stored, text, forms), text))
    memories = [(ns, key, v) for ns, key, v in shown if v.get("kind") != "document"]
    heads = await _memory_heads(org, [(ns, key) for ns, key, _v in memories])
    for ns, key, v in memories:
        m = heads.get((ns, key))
        if m is None or m.withheld:
            continue
        row = _exported_row(ns, key, v, _still(org, v, m.text, m.served(), forms), m.value)
        if m.high:
            row |= {
                "sensitivity": "high",
                "memory_key": m.key[4],
                "memory_id": key,
                "version": m.version,
            }
        out.append(row)
    order = {(ns, key): i for i, (ns, key, _v) in enumerate(shown)}
    return sorted(out, key=lambda r: order[(r["namespace"], r["key"])])


def _exported_row(
    ns: str, key: str, v: Mapping[str, Any], now: _Current, text: str
) -> dict[str, Any]:
    return {
        "namespace": ns,
        "key": key,
        "kind": str(v.get("kind") or ""),
        "label": str(v.get("label") or ""),
        "added": True,
        "lines": [{"line": m.number, "text": m.text} for m in now.shown],
        "text": text,
    }


def _recorded(v: Mapping[str, Any]) -> frozenset[str]:
    """A recorded row's line hashes."""
    return frozenset(v.get("line_sha256") or ())


@dataclass(frozen=True, slots=True)
class _Current:
    """What a recorded row's current text still holds of its recorded lines, never the
    text itself."""

    gone: int  # recorded lines no longer in the stored text
    shown: tuple[ar.MatchedLine, ...] = ()  # recorded lines as a read serves the text


def _still(
    org: str, v: Mapping[str, Any], stored: str, served: str, forms: Mapping[str, FormKind]
) -> _Current:
    """What `stored` (the text the person is matched in) and `served` (the text a read
    serves the caller) still hold of the recorded row `v`'s lines."""
    recorded = _recorded(v)
    shown = tuple(
        m for m in ar.matched_lines(org, served, forms) if ar.line_sha256(org, m.text) in recorded
    )
    return _Current(gone=len(recorded - ar.line_hashes(org, stored)), shown=shown)


@dataclass(frozen=True, slots=True)
class _Head:
    """A recorded row's live head: the text the person is matched in, and the text a read
    serves the caller, built only when called; None when a read withholds the head from
    the caller (a copy whose source is unverified, or a row the caller's label scope
    leaves out)."""

    stored: str
    served: Callable[[], str] | None


async def _heads(
    org: str, rows: Sequence[Row]
) -> AsyncIterator[tuple[str, str, Mapping[str, Any], _Head]]:
    """Each recorded row of `rows` that has a live head, (namespace, key, value, head):
    a document's head as a read serves it to the caller
    (`speaker_documents.served_heads`), read a PAGE at a time so the consumer reduces
    each text before the next page is read; a memory's value (its key for a
    high-sensitivity one) as the memory authority holds it. A row gone since is
    skipped."""
    values: dict[tuple[str, str], Mapping[str, Any]] = {}
    by_ns: dict[str, list[str]] = defaultdict(list)
    pairs: list[tuple[str, str]] = []
    for ns, key, v in rows:
        values[(ns, key)] = v
        if v.get("kind") == "document":
            by_ns[ns].append(key)
        else:
            pairs.append((ns, key))
    for ns, uris in sorted(by_ns.items()):
        for i in range(0, len(uris), PAGE):
            for u, h in (await docs.served_heads(org, ns, uris[i : i + PAGE])).items():
                yield ns, u, values[(ns, u)], _Head(h.row.content, None if h.withheld else h.served)
    for (ns, key), m in (await _memory_heads(org, pairs)).items():
        yield ns, key, values[(ns, key)], _Head(m.text, None if m.withheld else m.served)


# ============================================================
# The confirmation's checks
# ============================================================


@dataclass
class AddedPlan:
    """What `prepare` learns from the record's added rows."""

    part: str | None = None  # their part of preview_sha256
    kept: int = 0  # rows the erasure changes
    kept_sha256: str = ""  # their hash (`_kept_sha256`), which the stored scope keeps
    namespaces: set[str] = field(default_factory=set)  # unsearched ones with a kept row
    entries: set[str] = field(default_factory=set)  # those of them that need an entry
    stale: list[dict[str, str]] = field(default_factory=list)  # named in the refusal
    # Kept rows the confirming caller's listing leaves out: they refuse, never named.
    withheld: int = 0


async def plan(org: str, scope: SpeakerScope) -> AddedPlan:
    """The record's added rows checked for a confirmation, in one read of the record:
    the hash part; how many rows the erasure changes, and their hash; each namespace the
    preview did not search where a kept row is erased, and those of them that need a
    keep-out entry; each kept row the confirming caller is not shown, as `listing` leaves
    it out (`_shown`, or a head a read withholds from the caller now), counted unnamed in
    `withheld`: a confirmation erases no row its caller cannot see, and the caller
    previews again from its own view; and each other kept row the erasure would erase
    whose lines the preview showed are no longer all in its stored text, named in
    `stale`. A shown row gone since refuses nothing. ValidationError `preview_mismatch`
    for a leave-out of no recorded row."""
    out = AddedPlan()
    left = set(scope.added_left_out)
    if await person_record(org, scope.preview_id) is None:
        if left:
            raise _unknown_left_out()
        return out
    entries: list[list[Any]] = []
    kept: list[list[Any]] = []
    seen: set[str] = set()
    async for rows in _added_pages(org, scope.preview_id):
        changed: list[Row] = []
        for ns, key, v in rows:
            hashed = _hashed(ns, key, v)
            entries.append(hashed)
            seen.add(ar.token(ns, key))
            if not _changes(ns, key, v, left):
                continue
            kept.append(hashed)
            changed.append((ns, key, v))
            if not v.get("searched"):
                out.namespaces.add(ns)
                if ar.needs_entry(str(v["label"]), synced=bool(v.get("synced"))):
                    out.entries.add(ns)
        shown = await _shown(org, changed)
        out.withheld += len(changed) - len(shown)
        async for ns, key, row, head in _heads(org, shown):
            checked = row["label"] in _STALE_CHECKED
            if head.served is None:
                out.withheld += 1
            elif checked and not _recorded(row) <= ar.line_hashes(org, head.stored):
                out.stale.append({"namespace": ns, "key": key})
    if left - seen:
        raise _unknown_left_out()
    out.stale.sort(key=lambda r: (r["namespace"], r["key"]))
    out.part = sha256_value(entries) if entries else None
    out.kept, out.kept_sha256 = len(kept), _kept_sha256(kept)
    return out


def _changes(ns: str, key: str, v: Mapping[str, Any], left: Collection[str]) -> bool:
    """Whether the erasure changes a recorded added row: its label erases, and the
    request does not leave it out."""
    return v.get("label") in ar.ERASING and ar.token(ns, key) not in left


def _kept_sha256(kept: Sequence[list[Any]]) -> str:
    """The hash of the added rows an erasure changes (`_hashed`, in record order), as its
    stored scope keeps it: '' for none, so a scope with none reads as before."""
    return sha256_value(list(kept)) if kept else ""


async def require_rollout(kept: int, left_out: Sequence[str]) -> None:
    """A confirmation that keeps an added row the erasure changes, or leaves one out, is
    accepted only once every live replica runs `speaker.added`, writes an entry's added
    addresses, forms and units, and reads the stored scope's added keys
    (`PERSON_ADDED_MIGRATION`): a build before it would resume the saga without the step
    and pass its census with the rows left, or refuse the stored scope. Until then a
    retryable 503 `rollout_incomplete`, nothing erased; the preview is served meanwhile."""
    if kept or left_out:
        await machines.require_fleet(ch.get_client(), PERSON_ADDED_MIGRATION)


async def may_erase_outside(org: str, namespace: str, *, org_wide: bool) -> bool:
    """Whether a request may erase an added row of a namespace its preview did not
    search: only an org-wide caller may, in a namespace it administers, a restricted one
    only with its grant."""
    return org_wide and await authz.row_in_scope(org, namespace, Role.ADMIN, hides_answer=False)


_NOT_YOURS: Final = (
    "This preview erases rows added from the identifier search in a namespace you do not "
    "administer. Preview again: your own preview leaves them as they are."
)


async def check_reach(org: str, namespaces: Iterable[str], decisions_reach: DecisionReach) -> None:
    """403 when the confirming caller may not erase the kept added rows of a namespace
    the preview did not search (`may_erase_outside`, asked again of this caller: the
    record's labels are its previewer's, who may reach further, or did before a role
    was withdrawn). The namespace is not named: the caller may not see it."""
    for ns in sorted(namespaces):
        if not await may_erase_outside(org, ns, org_wide=decisions_reach == "org"):
            raise AuthInsufficientError(_NOT_YOURS)


def _unknown_left_out() -> ValidationError:
    return ValidationError(
        "added_left_out names a row the preview did not add; build the request from the "
        "preview answer",
        reason="preview_mismatch",
    )


# ============================================================
# speaker.suppress
# ============================================================


_CHANGED_SINCE: Final = (
    "The rows added to the preview this erasure confirmed changed after the confirmation; "
    "preview again and request a new erasure."
)


async def copy_rows(run: saga.SpeakerRun, batch: speaker_items.ItemBatch) -> None:
    """The record's person row and added rows into the saga's copy, once, while the
    record is young enough to hold them whole. The person row goes last, so a resume or a
    replay that finds it copies nothing again: a call with `preview_id` may add rows to
    the record after the confirmation, which no confirmation covered. The rows the
    erasure changes must hash as `prepare` checked them (`SpeakerScope.added_sha256`),
    else PreconditionFailedError `preview_stale` before the person row is copied."""
    if await run.values(speaker_items.PREVIEW_PERSON, "", [""]):
        return
    preview_id = run.scope.preview_id
    person = await speaker_items.preview_person(
        run.org, preview_id, younger_than=speaker_items.PREVIEW_COPYABLE
    )
    if person is None:
        return
    left = set(run.scope.added_left_out)
    kept: list[list[Any]] = []
    after: speaker_items.After = None
    while rows := await speaker_items.items_page(
        run.org, preview_id, speaker_items.PREVIEW_ADDED, after, BATCH
    ):
        await batch.add(rows)
        for _kind, ns, key, raw in rows:
            v = json.loads(raw or "{}")
            if _changes(ns, key, v, left):
                kept.append(_hashed(ns, key, v))
        if len(rows) < BATCH:
            break
        after = (rows[-1][1], rows[-1][2])
    if _kept_sha256(kept) != run.scope.added_sha256:
        raise PreconditionFailedError(_CHANGED_SINCE, reason="preview_stale")
    await batch.add([(speaker_items.PREVIEW_PERSON, "", "", dumps(person))])


@dataclass
class EntryPart:
    """What a kept added row adds to its namespace's entry."""

    added: set[str] = field(default_factory=set)  # synced documents erased whole
    units: set[str] = field(default_factory=set)  # the person's items in an unsearched one


async def entry_parts(run: saga.SpeakerRun) -> tuple[dict[str, EntryPart], frozenset[str]]:
    """(namespace -> the address hashes its entry adds, the person's form hashes) from
    the saga's copy of the record's kept added rows."""
    left = set(run.scope.added_left_out)
    parts: dict[str, EntryPart] = defaultdict(EntryPart)
    async for rows in _added_pages(run.org, run.erasure_id, saga_run=run):
        for ns, key, v in rows:
            label = str(v.get("label") or "")
            if ar.token(ns, key) in left or not ar.needs_entry(label, synced=bool(v.get("synced"))):
                continue
            target = parts[ns].units if label == "matched_item" else parts[ns].added
            target.add(address_sha256(key))
    return dict(parts), frozenset(await _forms(run))


async def _forms(run: saga.SpeakerRun) -> Mapping[str, FormKind]:
    """The person's form hashes with their kinds, from the saga's copy of the record's
    person row."""
    values = await run.values(speaker_items.PREVIEW_PERSON, "", [""])
    return PersonRecord.of_value(run.org, json.loads(values[""])).forms if values else {}


# ============================================================
# speaker.added
# ============================================================


async def step(run: saga.SpeakerRun) -> int:
    """`speaker.added`: each kept added row erased by its label and kind, a namespace's
    page at a time. A row the saga recorded keeps its outcome and only has its writes
    done again, so a resume never judges it twice; any other one is recorded with its
    outcome before its write. Counts read from the record. Answers the rows erased."""
    left = set(run.scope.added_left_out)
    touched: set[str] = set()
    async for rows in _added_pages(run.org, run.erasure_id, saga_run=run):
        by_ns: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for ns, key, v in rows:
            if _changes(ns, key, v, left):
                by_ns[ns].append((key, v))
        for ns, items in sorted(by_ns.items()):
            recorded = {
                k: json.loads(v or "{}")
                for k, v in (await run.values(ITEM, ns, [k for k, _v in items])).items()
            }
            documents = [(k, v) for k, v in items if v.get("kind") == "document"]
            memories = [(k, v) for k, v in items if v.get("kind") != "document"]
            if documents:
                await _documents(run, ns, documents, recorded)
            if memories:
                await _memories(run, ns, memories, recorded)
                touched.add(ns)
    await saga._drop_answer_caches(run.org, touched)
    counts = await _counts(run)
    if not run.replay:
        run.counts.update(counts)
    await run.save()
    return sum(n for k, n in counts.items() if k.startswith("added_erased_"))


def _applied(label: str, *, deleted: bool) -> Outcome:
    """What the step does with a live or deleted document by its label: the person's item
    loses their units and a repository's document keeps its head; any other one, and one
    deleted since, is erased with every version."""
    if deleted or label == "erased_whole":
        return "erased"
    return "units_removed" if label == "matched_item" else "head_kept"


Plan = tuple[Outcome, Mapping[str, Any]]  # a document's outcome, and its item


def _judged(v: Mapping[str, Any], f: HeadFacts | None, *, held: bool) -> Plan:
    """A kept document's outcome by its label and its head now: gone, `already_removed`;
    one a hold covers, `held` with what its release does (`released`); else what the
    step applies (`_applied`). An erased one names its doc_id and source; each one keeps
    the removals its head carried, which the receipt's reader must hold."""
    value: dict[str, Any] = {
        "kind": "document",
        "label": str(v["label"]),
        "synced": bool(v.get("synced")),
        "repo_file": bool(v.get("repo_file")),
        "reach_removed": list(v.get("reach_removed") or ()),
    }
    if f is None:
        return "already_removed", value
    applied = _applied(value["label"], deleted=f.deleted)
    if applied == "erased":
        value |= {"doc_id": f.doc_id, "source": source_name_of(f.tags)}
    return ("held", {**value, "released": applied}) if held else (applied, value)


# The outcomes a hold placed since leaves as recorded: one waiting for a hold already,
# and one with nothing left to write.
_SETTLED: Final = frozenset({"held", "already_removed"})


def _rejudged(
    v: Mapping[str, Any], f: HeadFacts | None, prior: Mapping[str, Any], *, held: bool
) -> Plan | None:
    """A recorded document's outcome to record again, or None to keep the recorded one.
    One a hold covers now waits for it, `held` with its recorded outcome as `released`,
    whatever it was judged before the hold. One recorded `held` that no hold covers any
    longer, and still there, is judged again: its hold was released before its wait row
    was written. A new record takes the next `rev`, so it wins over the earlier one in
    both stores."""
    outcome = str(prior.get("outcome") or "")
    if held and outcome not in _SETTLED:
        plan: Plan = ("held", {**prior, "released": outcome})
    elif outcome == "held" and not held and f is not None:
        plan = _judged(v, f, held=False)
    else:
        return None
    return plan[0], {**plan[1], "rev": int(prior.get("rev") or 0) + 1}


async def _documents(
    run: saga.SpeakerRun,
    ns: str,
    items: Sequence[tuple[str, dict[str, Any]]],
    recorded: Mapping[str, Mapping[str, Any]],
) -> None:
    """Each kept document by its label (`_judged`), or by its recorded outcome and the
    holds now (`_rejudged`), every new outcome recorded before the writes. Then the writes
    of every outcome, each one idempotent: a held one's wait row (the person's item
    through the rewrite's own); the person's item rewritten without their units; one
    erased whole or deleted since erased with every version; a repository's document
    purged below its head. A held one is never written: a removal defers it and a purge
    below its head reads no hold."""
    facts = await document_state.head_facts(run.org, ns, [k for k, _v in items])
    held, on_hold = await legal_holds.held_now(run.org, ns, sorted(facts))
    plans: dict[str, Plan] = {}
    judged: list[str] = []
    for uri, v in items:
        f, prior = facts.get(uri), recorded.get(uri)
        if prior is None:
            plan = _judged(v, f, held=uri in on_hold)
        elif (again := _rejudged(v, f, prior, held=uri in on_hold)) is not None:
            plan = again
        else:
            plans[uri] = (cast(Outcome, prior["outcome"]), prior)
            continue
        plans[uri] = plan
        judged.append(uri)
    await run.record(
        [(ITEM, ns, u, dumps({**plans[u][1], "outcome": plans[u][0]})) for u in sorted(judged)]
    )
    # The person's held items wait through the rewrite's own wait row; any other held
    # document through the wait row of what its release does.
    held_items = {
        u for u, (o, v) in plans.items() if o == "held" and v.get("released") == "units_removed"
    }
    waits: dict[str, dict[str, tuple[int, ...]]] = {WAIT: {}, WAIT_BELOW: {}}
    for u, (outcome, value) in plans.items():
        if outcome == "held" and u in on_hold and u not in held_items:
            waits[WAIT_BELOW if _keeps_head(value) else WAIT][u] = on_hold[u]
    for scope_type, docs_ in waits.items():
        if docs_:
            await hold_waits.record_waits(
                run.org, ns, run.erasure_id, scope_type, docs_, reference=run.reference
            )
    erase = sorted(
        u for u, (o, v) in plans.items() if o == "erased" and v.get("label") != "head_clear"
    )
    await _erase(run.org, ns, erase, run.erasure_id, held)
    # The person's items, a held one too, which the rewrite leaves to its hold. In a
    # namespace the preview searched, `speaker.rewrite` finds the person's items and
    # `speaker.purge_versions` purges below them.
    rewrite: list[str] = []
    if ns not in run.scope.namespaces:
        rewrite = sorted(
            u for u, (o, _v) in plans.items() if o == "units_removed" or u in held_items
        )
    for i in range(0, len(rewrite), PAGE):
        await saga._rewrite_page(run, ns, {}, rewrite[i : i + PAGE], held)
    kept = sorted(u for u, (o, _v) in plans.items() if o == "head_kept")
    clear = [u for u, (o, v) in plans.items() if o == "erased" and v.get("label") == "head_clear"]
    await _purge_below(run, ns, [*kept, *clear, *(u for u in rewrite if u not in held_items)])
    await _settle_heads(run, ns, kept, plans)


async def _erase(org: str, ns: str, uris: Sequence[str], erasure_id: str, held: HeldSet) -> None:
    """Every version and copy of each document of `uris`, each removal naming the source
    its head names, so later syncs are judged by the entry."""
    for i in range(0, len(uris), PAGE):
        res = await docs.erase_derived(
            org, ns, uris[i : i + PAGE], erasure_id=erasure_id, held=held
        )
        if res.left:
            raise saga.SpeakerPurgeIncomplete(
                f"{len(res.left)} added documents wait for a purge to finish"
            )


async def _purge_below(run: saga.SpeakerRun, ns: str, uris: Sequence[str]) -> None:
    """Every version below each head of `uris`: the head stays."""
    heads = await docs.version_heads(run.org, ns, sorted(uris))
    if not heads:
        return
    res = await docs.purge_older_versions(
        run.org, ns, heads, pass_id=run.erasure_id, actor=run.actor
    )
    if res.left:
        raise saga.SpeakerPurgeIncomplete(f"{len(res.left)} documents wait for a purge to finish")


async def _settle_heads(
    run: saga.SpeakerRun, ns: str, uris: Sequence[str], plans: Mapping[str, Plan]
) -> None:
    """A repository document whose head no longer names the person: its outcome
    `erased` (the label `head_clear`), recorded after the purge below it. The heads are
    read a PAGE at a time, each page reduced to its clear addresses before the next."""
    if not uris:
        return
    forms = await _forms(run)
    clear: list[str] = []
    for i in range(0, len(uris), PAGE):
        page = uris[i : i + PAGE]
        heads = await docs.derived_heads(run.org, ns, page)
        clear += [
            u for u in page if u in heads and not ar.matched_lines(run.org, heads[u].content, forms)
        ]
    await run.record(
        [
            (
                ITEM,
                ns,
                u,
                dumps(
                    {
                        **plans[u][1],
                        "label": "head_clear",
                        "outcome": "erased",
                        "rev": int(plans[u][1].get("rev") or 0) + 1,
                    }
                ),
            )
            for u in clear
        ]
    )


async def _memories(
    run: saga.SpeakerRun,
    ns: str,
    items: Sequence[tuple[str, dict[str, Any]]],
    recorded: Mapping[str, Mapping[str, Any]],
) -> None:
    """Each memory with every version, as `speaker.derived` erases one: its head
    tombstoned from the memory authority's read (`derived_erasure.tombstone`), then every
    version redacted. One not recorded yet is recorded `erased` before the writes, and
    again `already_removed` when it had no live head and no version left to redact; a
    recorded one keeps its outcome. The versions to redact are read for the page's keys
    at once, after the tombstones."""
    reason = f"person erasure {run.erasure_id}"
    keys = {key: _mkey(ns, v) for key, v in items}
    values = {
        key: {
            "kind": "memory",
            "label": v["label"],
            "mkey": list(keys[key][1:]),
            "reach_removed": list(v.get("reach_removed") or ()),
        }
        for key, v in items
    }
    new = sorted(key for key in keys if key not in recorded)
    await run.record([(ITEM, ns, key, dumps({**values[key], "outcome": "erased"})) for key in new])
    live = {
        key: await derived_erasure.tombstone(run.org, mkey, trace=reason)
        for key, mkey in keys.items()
    }
    with ch.decision_reads():
        versions = await derived_rows.memory_versions_by_keys(run.org, list(keys.values()))
    gone: list[str] = []
    for key, mkey in sorted(keys.items()):
        pairs = [(x.memory_id, x.version) for x in versions.get(mkey, ()) if not x.redacted]
        redacted = await derived_erasure.redact(
            run.org, pairs, reason=reason, redacted_by=SPEAKER_ERASURE_ACTOR
        )
        if key not in recorded and not live[key] and not redacted:
            gone.append(key)
    await run.record(
        [(ITEM, ns, key, dumps({**values[key], "outcome": "already_removed"})) for key in gone]
    )


async def _items(run: saga.SpeakerRun) -> AsyncIterator[list[tuple[str, str, dict[str, Any]]]]:
    async for rows in run.recorded(ITEM, None, limit=BATCH):
        yield [(ns, key, json.loads(v or "{}")) for _k, ns, key, v in rows]


async def _counts(run: saga.SpeakerRun) -> dict[str, int]:
    """The step's counts, read from its record: rows erased by kind (a held document only
    at its release, `status_fields`), the person's items whose units it removed, and
    repository documents whose current text it kept."""
    out: dict[str, int] = defaultdict(int)
    async for rows in _items(run):
        for _ns, _key, v in rows:
            outcome = str(v.get("outcome") or "")
            if outcome in _ERASED:
                out[f"added_erased_{v.get('kind')}"] += 1
            elif outcome in ("units_removed", "head_kept"):
                out[f"added_{outcome}"] += 1
    return {k: out.get(k, 0) for k in COUNT_KEYS}


COUNT_KEYS: Final = (
    "added_erased_document",
    "added_erased_memory",
    "added_units_removed",
    "added_head_kept",
)


# ============================================================
# The census
# ============================================================


async def residue(run: saga.SpeakerRun) -> dict[str, int]:
    """What the recorded outcomes left, per census key `added:<table>`: an erased
    document's rows (`deleted_residue`), the versions holding text and the live head of a
    memory erased or found already removed, the versions below a head the step kept (a
    repository's document, its head clear or not, and the person's item), and the
    person's units still in an item whose units it removed. A held document waits for its
    hold and is left out."""
    out: dict[str, int] = defaultdict(int)
    async for rows in _items(run):
        erased: dict[str, dict[str, str]] = defaultdict(dict)
        below: dict[str, list[str]] = defaultdict(list)
        units: dict[str, list[str]] = defaultdict(list)
        memories: list[MemoryKey] = []
        for ns, key, v in rows:
            outcome, label = v.get("outcome"), v.get("label")
            if v.get("kind") != "document":
                if outcome in _ERASED:
                    memories.append(_mkey(ns, v))
            elif outcome in ("head_kept", "units_removed") or (
                outcome == "erased" and label == "head_clear"
            ):
                below[ns].append(key)
                if outcome == "units_removed" and ns not in run.scope.namespaces:
                    units[ns].append(key)
            elif outcome == "erased":
                erased[ns][key] = str(v.get("doc_id") or "")
        out["added:loom.memory"] += await _memories_left(run.org, memories)
        for ns, by_uri in sorted(erased.items()):
            for table, n in (await docs.deleted_residue(run.org, ns, by_uri)).items():
                out[f"added:{table.removeprefix('versions:')}"] += n
        for ns, uris in sorted(below.items()):
            heads = await docs.version_heads(run.org, ns, uris)
            for table, n in (await docs.version_residue(run.org, ns, heads)).items():
                out[f"added:{table}"] += n
        for ns, uris in sorted(units.items()):
            out["added:loom.discussion_turns"] += await _units_left(run, ns, uris)
    return {k: n for k, n in out.items() if n}


async def _memories_left(org: str, keys: Sequence[MemoryKey]) -> int:
    """The versions of the erased memories at `keys` still holding text, and each key's
    head that is no tombstone, in one statement for every key."""
    if not keys:
        return 0
    left = await derived_rows.memory_left_by_keys(org, keys)
    return sum(m.versions + int(m.live_head) for m in left.values())


async def _units_left(run: saga.SpeakerRun, ns: str, uris: Sequence[str]) -> int:
    n = 0
    for i in range(0, len(uris), PAGE):
        for d in (await docs.load_current(run.org, ns, uris[i : i + PAGE])).values():
            p = saga.plan_document(run, ns, d, {})
            n += len(p.m.turn_ids) + len(p.m.participants) if p is not None else 0
    return n


# ============================================================
# The receipt
# ============================================================


@dataclass(frozen=True, slots=True)
class AddedFields:
    rows: list[dict[str, Any]]  # each readable row: namespace, key, kind, label, outcome
    total: int  # every kept row, readable or not
    erased: dict[str, int]


async def status_fields(org: str, erasure_id: str, counts: Mapping[str, int]) -> AddedFields:
    """The receipt's added rows: each one the step recorded that the caller is shown
    (`_shown`, by the removals the preview recorded; ADDED_LISTED at most) with its
    outcome's fixed words (`outcome_words`), a held one with the outcome its hold's
    release applied once it ran; and the rows erased by kind, a released one counted when
    its release erased it."""
    erased = {k: int(counts.get(f"added_erased_{k}", 0)) for k in ("document", "memory")}
    rows: list[dict[str, Any]] = []
    total = 0
    after: speaker_items.After = None
    while page := await speaker_items.items_page(org, erasure_id, ITEM, after, BATCH):
        after = (page[-1][1], page[-1][2])
        total += len(page)
        items = [(ns, key, json.loads(v or "{}")) for _k, ns, key, v in page]
        released = await _released(
            org, erasure_id, [(ns, key) for ns, key, v in items if v.get("outcome") == "held"]
        )
        named = (
            {(ns, key) for ns, key, _v in await _shown(org, items)}
            if len(rows) < ar.ADDED_LISTED
            else set()
        )
        for ns, key, v in items:
            outcome = str(v.get("outcome") or "")
            if (ns, key) in released:
                outcome = str(v.get("released") or "")
                erased["document"] += int(outcome == "erased")
            if (ns, key) not in named or len(rows) >= ar.ADDED_LISTED:
                continue
            label = str(v.get("label") or "")
            row = {
                "namespace": ns,
                "key": key,
                "kind": v.get("kind"),
                "label": label,
                "outcome": outcome,
                "words": ar.outcome_words(cast(Outcome, outcome), label),
            }
            if v.get("repo_file"):
                row["repo_file"] = True
                row["follow_up"] = ar.FOLLOW_UP_LINE if outcome == "head_kept" else ""
            if v.get("source"):
                row["source"] = str(v["source"])
            rows.append(row)
        if len(page) < BATCH:
            break
    return AddedFields(rows=rows, total=total, erased=erased)


async def _released(
    org: str, erasure_id: str, held: Sequence[tuple[str, str]]
) -> set[tuple[str, str]]:
    """Of the held added documents, those whose hold's release ran."""
    by_ns: dict[str, list[str]] = defaultdict(list)
    for ns, uri in held:
        by_ns[ns].append(uri)
    out: set[tuple[str, str]] = set()
    for ns, uris in sorted(by_ns.items()):
        stored = await waits_store.stored_rows(org, ns, erasure_id, uris)
        out |= {(ns, u) for u, r in stored.items() if r.get("state") == hold_waits.DONE}
    return out


# ============================================================
# The release of a held added document
# ============================================================


def _keeps_head(v: Mapping[str, Any]) -> bool:
    """Whether a held document's release purges only below its head: a repository's
    document, its head naming the person or clear of them when the step recorded it."""
    return v.get("released") == "head_kept" or v.get("label") == "head_clear"


async def release_erase(
    org: str,
    namespace: str,
    docs_: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's added documents of a `speaker_added` wait row: each one no hold
    covers now erased with every version, its removal naming its source. ReleaseLeft for
    those still held or left by the purge."""
    held, on_hold = await legal_holds.held_now(org, namespace, docs_)
    free = sorted(u for u in docs_ if u not in on_hold)
    try:
        await _erase(org, namespace, free, erasure_id, held)
    except saga.SpeakerPurgeIncomplete:
        raise hold_waits.ReleaseLeft(sorted({*on_hold, *free})) from None
    _release_end(namespace, free, set(on_hold))


async def release_below(
    org: str,
    namespace: str,
    docs_: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's repository documents of a `speaker_added_below` wait row: each
    one no hold covers now purged below its head, which its repository writes. ReleaseLeft
    for those still held or left by the purge."""
    _held, on_hold = await legal_holds.held_now(org, namespace, docs_)
    free = sorted(u for u in docs_ if u not in on_hold)
    left = set(on_hold)
    heads = await docs.version_heads(org, namespace, free)
    if heads:
        res = await docs.purge_older_versions(
            org, namespace, heads, pass_id=erasure_id, actor=SPEAKER_ERASURE_ACTOR
        )
        left |= set(res.left)
    _release_end(namespace, free, left)


def _release_end(namespace: str, free: Sequence[str], left: set[str]) -> None:
    """A release's end: the namespace's index rebuilt once it changed a document, and
    ReleaseLeft for the documents still held or left by the purge."""
    if free:
        hold_waits.note_index_due(namespace)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


hold_waits.RELEASE_RUNNERS[WAIT] = hold_waits.ReleaseRunner(run=release_erase)
hold_waits.RELEASE_RUNNERS[WAIT_BELOW] = hold_waits.ReleaseRunner(run=release_below)


__all__ = [
    "COUNT_KEYS",
    "ITEM",
    "WAIT",
    "WAIT_BELOW",
    "AddedFields",
    "AddedPlan",
    "Carried",
    "EntryPart",
    "Listing",
    "PersonRecord",
    "Resolver",
    "added_part",
    "carried",
    "check_reach",
    "copy_rows",
    "entry_parts",
    "hashed_person",
    "identifiers_digest",
    "listing",
    "may_erase_outside",
    "next_call",
    "person_record",
    "plan",
    "release_below",
    "release_erase",
    "require_rollout",
    "residue",
    "status_fields",
    "step",
]
