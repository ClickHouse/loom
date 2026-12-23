"""The rows a person erasure's requester adds from the identifier search
(docs/architecture/speaker-erasure.md#rows-added-from-the-identifier-search).

**Preview.** The first call writes the record's person row (`PersonRecord`): a digest of
the identifiers as given, the person's keyed hashes (with the chat member ids the preview
resolved), the hashes of the forms the search reads, and each namespace the preview
answered with its part of the hash. Each page of keys the requester adds (`Resolver`) is
read again: a key the caller cannot read or that does not exist answers `missing`, one
whose current text names the person on no line `no_match`; every other one is labelled
(`added_rows.label_for`) and recorded as a `preview_added` row under its own namespace,
with the keyed hashes of its matched lines, never their text. A call with `preview_id`
adds pages to that record without previewing again, and every answer lists the record's
added rows a page at a time, each read from its current text again (`listing`).

**Confirmation.** `plan` checks the record's added rows for `prepare`: the leave-outs name
recorded rows, a row the erasure changes still writes each line the preview showed, and
each namespace the preview did not search that needs an entry has room for one.
`speaker.suppress` writes the entries' added addresses, forms and units (`entry_parts`).
`step` (`speaker.added`, after `speaker.derived`) erases each kept row by its label and
kind, each recorded as an `added` item before its write: a memory with every version, an
upload or synced document whole, a repository document's versions below its head, the
person's item in a namespace the preview did not search by the rewrite of their units. A
held document waits for its hold (`speaker_added` wait rows), run by the release runner
registered at the end of this module.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal, cast

from server.auth import authz
from server.code.domain.index.repo_documents import ADDRESS_ROOT
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.hashing import sha256_value
from server.core.naming import is_reserved_name, is_shadow, target_of
from server.core.read_envelope import NextCall
from server.erasure.api.models_speaker import (
    AddedRowsPage,
    SpeakerAddedLine,
    SpeakerAddedRow,
    SpeakerAddedUnrecorded,
)
from server.erasure.app import hold_waits, speaker_entries
from server.erasure.app import speaker_saga as saga
from server.erasure.domain import added_rows as ar
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import key_prefix, person_hash
from server.erasure.domain.scopes import SpeakerScope, parse_speaker_scope
from server.erasure.store import added_rows as added_store
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store.speaker_items import Item, dumps, key_text
from server.knowledge.app import document_state, legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.legal_holds import HeldSet, source_name_of
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.memory.app import derived_erasure, id_namespace
from server.memory.domain.lineage import MemoryKey
from server.operations.base import Role
from server.settings import KEEP_OUT_MAX_SETTING, settings

ITEM: Final = "added"  # the saga's item of each kept added row, with its outcome
WAIT: Final = "speaker_added"  # the wait row of a held added document
PAGE: Final = 20  # not a setting: documents one read loads, as the saga's pages
BATCH: Final = 500  # not a setting: recorded added rows one read of the record takes
Outcome = Literal["erased", "units_removed", "head_kept", "held", "already_removed"]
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
    forms: frozenset[str]  # keep_out.form_sha256 of the forms the search reads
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
            "forms": sorted(self.forms),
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
            forms=hashes("forms"),
            parts={str(k): str(h) for k, h in (v.get("parts") or {}).items()},
        )


async def person_record(org: str, preview_id: str) -> PersonRecord | None:
    """The record's person row while it may still be confirmed; None for a record an
    earlier build wrote, or one past its 89 days."""
    value = await speaker_items.preview_person(
        org, preview_id, younger_than=speaker_items.PREVIEW_CONFIRMABLE
    )
    return None if value is None else PersonRecord.of_value(org, value)


# ============================================================
# Resolving the added keys
# ============================================================


def _match(person: sm.HashedPerson, d: docs.LoadedDoc | None) -> Literal["item", "name_only", ""]:
    """How the person's matching takes a discussion document: their item by a strong key,
    by a name alone, or not at all (no turn map: not a discussion)."""
    if d is None:
        return ""
    basis = sm.match_turn_map(person, d.turn_map, d.text, selected=None).basis
    return "item" if basis in sm.STRONG_BASES else "name_only" if basis == "name_only" else ""


def _memory_text(m: added_store.AddedMemory) -> str:
    """What an added memory is matched by: its value, or for a high-sensitivity row its
    key alone."""
    return m.memory_key if m.high else m.value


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

    def _not(self, ns: str, keys: Iterable[str], reason: ar.Unrecorded) -> None:
        words = ar.UNRECORDED_WORDS[reason]
        self.unrecorded += [
            SpeakerAddedUnrecorded(namespace=ns, key=k, reason=reason, words=words)
            for k in sorted(keys)
        ]

    async def _readable(self, ns: str) -> bool:
        """A namespace whose own rows the caller reads: never a mirror, a code store or
        a shadow namespace, whose rows no identifier search lists as their own."""
        if is_reserved_name(ns) or is_shadow(ns):
            return False
        return await authz.row_reach(self.org, ns, Role.VIEWER) is True

    async def add(self, pages: Sequence[AddedRowsPage]) -> None:
        documents: dict[str, set[str]] = defaultdict(set)
        pairs: set[tuple[str, str]] = set()
        loose: set[str] = set()
        for p in pages:
            if p.namespace is None:
                loose.update(p.memories)
                continue
            documents[p.namespace].update(p.documents)
            pairs.update((p.namespace, m) for m in p.memories)
        for ns, uris in sorted(documents.items()):
            if await self._readable(ns):
                await self._documents(ns, sorted(uris))
            else:
                self._not(ns, uris, "missing")
        named = {ns for ns, _m in pairs}
        unread = {ns for ns in named if not await self._readable(ns)}
        for ns in sorted(unread):
            self._not(ns, (m for n, m in pairs if n == ns), "missing")
        pairs = {(ns, m) for ns, m in pairs if ns not in unread}
        ids, n = sorted(loose), ar.ADDED_PAGE_KEYS
        for i in range(0, len(ids), n):
            found = await id_namespace.namespaces_for_ids(self.org, ids[i : i + n])
            self._not("", set(ids[i : i + n]) - found.keys(), "missing")
            pairs.update((ns, m) for m, ns in found.items() if not is_reserved_name(ns))
        await self._memories(sorted(pairs))
        await self.writer.close()

    async def _documents(self, ns: str, uris: Sequence[str]) -> None:
        heads = await docs.derived_heads(self.org, ns, uris)
        self._not(ns, (u for u in uris if u not in heads), "missing")
        lines = {
            u: ar.matched_lines(self.org, h.content, self.record.forms) for u, h in heads.items()
        }
        self._not(ns, (u for u, found in lines.items() if not found), "no_match")
        kept = sorted(u for u, found in lines.items() if found)
        if not kept:
            return
        held = await legal_holds.held_set(self.org, ns)
        on_hold = await legal_holds.held_documents(self.org, ns, kept, held=held)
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
        for i in range(0, len(kept), PAGE):
            loaded = await docs.load_current(self.org, ns, kept[i : i + PAGE])
            for uri in kept[i : i + PAGE]:
                head, match = heads[uri], _match(self.record.person, loaded.get(uri))
                facts = ar.AddedFacts(
                    covered=uri in listed
                    or derived_rows.document_key(ns, uri) in derived
                    or (searched and match == "item"),
                    erasable=erasable,
                    match=match,
                    repo_file=uri.startswith(ADDRESS_ROOT),
                )
                value = {
                    "kind": "document",
                    "label": ar.label_for(facts),
                    "revision": head.revision,
                    "line_sha256": sorted({ar.line_sha256(self.org, m.text) for m in lines[uri]}),
                    "synced": source_name_of(head.tags) is not None,
                    "held": bool(on_hold.get(uri)),
                    "repo_file": facts.repo_file,
                    "searched": searched,
                }
                rows.append((speaker_items.PREVIEW_ADDED, ns, uri, dumps(value)))
        await self._write(rows)

    async def _memories(self, pairs: Sequence[tuple[str, str]]) -> None:
        heads = await added_store.memory_heads(self.org, pairs)
        for ns, memory_id in pairs:
            h = heads.get((ns, memory_id))
            if h is None or h.gone:
                self._not(ns, [memory_id], "missing")
        live = [h for h in heads.values() if not h.gone]
        lines = {
            (h.namespace, h.memory_id): ar.matched_lines(
                self.org, _memory_text(h), self.record.forms
            )
            for h in live
        }
        for h in live:
            if not lines[(h.namespace, h.memory_id)]:
                self._not(h.namespace, [h.memory_id], "no_match")
        live = [h for h in live if lines[(h.namespace, h.memory_id)]]
        derived = await speaker_items.preview_keys(
            self.org,
            self.preview_id,
            speaker_items.PREVIEW_DERIVED,
            [k for h in live for k in _derived_keys(h.key)],
        )
        rows: list[Item] = []
        for h in sorted(live, key=lambda m: (m.namespace, m.memory_id)):
            facts = ar.AddedFacts(
                covered=any(k in derived for k in _derived_keys(h.key)),
                erasable=await self.may_erase(target_of(h.namespace)),
                match="",
                repo_file=False,
            )
            found = lines[(h.namespace, h.memory_id)]
            value = {
                "kind": "shadow" if is_shadow(h.namespace) else "memory",
                "label": ar.label_for(facts),
                "revision": h.version,
                "line_sha256": sorted({ar.line_sha256(self.org, m.text) for m in found}),
                "mkey": list(h.key[1:]),
                "high": h.high,
                "searched": h.namespace in self.record.parts,
            }
            rows.append((speaker_items.PREVIEW_ADDED, h.namespace, h.memory_id, dumps(value)))
        await self._write(rows)

    async def _write(self, rows: Sequence[Item]) -> None:
        await self.writer.add(rows)
        self.recorded += len(rows)


def _derived_keys(key: MemoryKey) -> list[str]:
    """The keys a preview record holds a memory under when it found it: as a decision, a
    derived memory or a shadow row."""
    return [
        key_text(key),
        derived_rows.memory_key_text("memory", key),
        derived_rows.memory_key_text("shadow", key),
    ]


def _mkey(ns: str, v: Mapping[str, Any]) -> MemoryKey:
    agent, user_id, session_id, memory_key = (str(p) for p in v.get("mkey") or ("", "", "", ""))
    return (ns, agent, user_id, session_id, memory_key)


async def _added_pages(
    org: str, record_id: str, *, saga_run: saga.SpeakerRun | None = None
) -> AsyncIterator[list[tuple[str, str, dict[str, Any]]]]:
    """The recorded added rows, (namespace, key, value) a page at a time: a preview
    record's, or with `saga_run` the saga's copy of it."""
    if saga_run is not None:
        async for rows in saga_run.recorded(speaker_items.PREVIEW_ADDED, None, limit=BATCH):
            yield [(ns, key, json.loads(v or "{}")) for _k, ns, key, v in rows]
        return
    after: speaker_items.After = None
    while rows := await speaker_items.preview_added_page(org, record_id, after, BATCH):
        yield [(ns, key, json.loads(v or "{}")) for _k, ns, key, v in rows]
        if len(rows) < BATCH:
            return
        after = (rows[-1][1], rows[-1][2])


async def added_part(org: str, preview_id: str) -> str | None:
    """The added rows' part of `preview_sha256`: each recorded row's key, label and line
    hashes; None when the record holds none, so a preview with no added row hashes as an
    earlier build's."""
    entries: list[list[Any]] = []
    async for rows in _added_pages(org, preview_id):
        entries += [
            [ns, k, v.get("label"), sorted(v.get("line_sha256") or ())] for ns, k, v in rows
        ]
    return sha256_value(entries) if entries else None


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
    after: speaker_items.After = None
    while rows := await speaker_items.items_page(
        org, erasure_id, speaker_items.PREVIEW_ADDED, after, BATCH
    ):
        for _k, ns, key, v in rows:
            kind = json.loads(v or "{}").get("kind")
            (documents if kind == "document" else memories)[ns].append(key)
        if len(rows) < BATCH:
            break
        after = (rows[-1][1], rows[-1][2])
    n = ar.ADDED_PAGE_KEYS
    pages = [
        AddedRowsPage(namespace=ns, documents=keys[i : i + n])
        for ns, keys in sorted(documents.items())
        for i in range(0, len(keys), n)
    ]
    pages += [
        AddedRowsPage(namespace=ns, memories=keys[i : i + n])
        for ns, keys in sorted(memories.items())
        for i in range(0, len(keys), n)
    ]
    return Carried(pages=pages, left_out=scope.added_left_out)


# ============================================================
# The listing
# ============================================================


@dataclass(frozen=True, slots=True)
class Listing:
    rows: list[SpeakerAddedRow]
    total: int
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
    """One page of the record's added rows from `cursor` (ADDED_LISTED at most), each with
    the lines of its current text whose hash the record holds, and how many it holds that
    are no longer there."""
    after: speaker_items.After = None
    if cursor:
        ns, key = json.loads(decode_bound_key(cursor, _cursor_scope(org, preview_id)))
        after = (str(ns), str(key))
    rows = await speaker_items.preview_added_page(org, preview_id, after, ar.ADDED_LISTED + 1)
    more = len(rows) > ar.ADDED_LISTED
    rows = rows[: ar.ADDED_LISTED]
    texts = await _current_texts(org, [(ns, k, json.loads(v or "{}")) for _t, ns, k, v in rows])
    out: list[SpeakerAddedRow] = []
    for _t, ns, key, raw in rows:
        v = json.loads(raw or "{}")
        recorded = set(v.get("line_sha256") or ())
        text = texts.get((ns, key))
        shown = [
            m
            for m in ar.matched_lines(org, text or "", record.forms)
            if ar.line_sha256(org, m.text) in recorded
        ]
        present = ar.line_hashes(org, text or "")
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
                lines=[SpeakerAddedLine(line=m.number, text=m.shown) for m in shown],
                lines_gone=len(recorded - present),
                value_withheld=bool(v.get("high")),
            )
        )
    total = await speaker_items.preview_count(org, preview_id, speaker_items.PREVIEW_ADDED)
    last = rows[-1] if more and rows else None
    nxt = (
        encode_bound_key(_cursor_scope(org, preview_id), json.dumps([last[1], last[2]]))
        if last is not None
        else None
    )
    return Listing(rows=out, total=total, next_cursor=nxt)


async def _current_texts(
    org: str, rows: Sequence[tuple[str, str, Mapping[str, Any]]]
) -> dict[tuple[str, str], str]:
    """(namespace, key) -> each recorded row's current text, as it is matched: a live
    document's head, a live memory's value (its key for a high-sensitivity one). A row
    gone since is absent."""
    by_ns: dict[str, list[str]] = defaultdict(list)
    pairs: list[tuple[str, str]] = []
    for ns, key, v in rows:
        if v.get("kind") == "document":
            by_ns[ns].append(key)
        else:
            pairs.append((ns, key))
    out: dict[tuple[str, str], str] = {}
    for ns, uris in sorted(by_ns.items()):
        out.update(
            ((ns, u), h.content) for u, h in (await docs.derived_heads(org, ns, uris)).items()
        )
    for pair, h in (await added_store.memory_heads(org, pairs)).items():
        if not h.gone:
            out[pair] = _memory_text(h)
    return out


# ============================================================
# The confirmation's checks
# ============================================================


@dataclass
class AddedPlan:
    """What `prepare` learns from the record's added rows."""

    part: str | None = None  # their part of preview_sha256
    kept: int = 0  # rows the erasure changes
    namespaces: set[str] = field(default_factory=set)  # unsearched ones with a kept row
    entries: set[str] = field(default_factory=set)  # those of them that need an entry
    stale: list[dict[str, str]] = field(default_factory=list)


async def keeps_rows(org: str, preview_id: str, left_out: Iterable[str]) -> bool:
    """Whether the record keeps an added row the erasure changes: one not left out whose
    label erases or rewrites it."""
    if await person_record(org, preview_id) is None:
        return False
    left = set(left_out)
    async for rows in _added_pages(org, preview_id):
        if any(v.get("label") in ar.ERASING and ar.token(ns, k) not in left for ns, k, v in rows):
            return True
    return False


async def plan(org: str, scope: SpeakerScope) -> AddedPlan:
    """The record's added rows checked for a confirmation: the hash part; each
    namespace the preview did not search where a kept row is erased, and those of them
    that need a keep-out entry; and each kept row the erasure would erase whose lines
    the preview showed are no longer all in its current text (a row gone since refuses
    nothing). ValidationError `preview_mismatch` for a leave-out of no recorded row."""
    out = AddedPlan()
    left = set(scope.added_left_out)
    if await person_record(org, scope.preview_id) is None:
        if left:
            raise _unknown_left_out()
        return out
    out.part = await added_part(org, scope.preview_id)
    seen: set[str] = set()
    async for rows in _added_pages(org, scope.preview_id):
        checked: list[tuple[str, str, dict[str, Any]]] = []
        for ns, key, v in rows:
            token = ar.token(ns, key)
            seen.add(token)
            label = str(v.get("label") or "")
            if token in left or label not in ar.ERASING:
                continue
            out.kept += 1
            if not v.get("searched"):
                out.namespaces.add(ns)
                if ar.needs_entry(label, synced=bool(v.get("synced"))):
                    out.entries.add(ns)
            if label in _STALE_CHECKED:
                checked.append((ns, key, v))
        texts = await _current_texts(org, checked)
        for ns, key, v in checked:
            text = texts.get((ns, key))
            if text is not None and not set(v.get("line_sha256") or ()) <= ar.line_hashes(
                org, text
            ):
                out.stale.append({"namespace": ns, "key": key})
    if left - seen:
        raise _unknown_left_out()
    return out


def _unknown_left_out() -> ValidationError:
    return ValidationError(
        "added_left_out names a row the preview did not add; build the request from the "
        "preview answer",
        reason="preview_mismatch",
    )


async def check_entries(org: str, namespaces: Iterable[str]) -> None:
    """409 `suppressions_full` for the first namespace the preview did not search where a
    kept added row needs an entry and `erasure_keep_out_max_entries` people are kept out
    already."""
    cap = settings.erasure_keep_out_max_entries
    for ns in sorted(namespaces):
        if await speaker_entries.active_count(org, ns) >= cap:
            raise PreconditionFailedError(
                saga._full_text(ns, cap),
                reason="suppressions_full",
                namespace=ns,
                setting=KEEP_OUT_MAX_SETTING,
            )


# ============================================================
# speaker.suppress
# ============================================================


async def copy_rows(run: saga.SpeakerRun, batch: speaker_items.ItemBatch) -> None:
    """The record's person row and added rows into the saga's copy, while the record is
    young enough to hold them whole (a resume finds the copy)."""
    preview_id = run.scope.preview_id
    person = await speaker_items.preview_person(
        run.org, preview_id, younger_than=speaker_items.PREVIEW_COPYABLE
    )
    if person is None:
        return
    after: speaker_items.After = None
    while rows := await speaker_items.preview_added_page(run.org, preview_id, after, BATCH):
        await batch.add(rows)
        if len(rows) < BATCH:
            break
        after = (rows[-1][1], rows[-1][2])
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
    return dict(parts), await _forms(run)


async def _forms(run: saga.SpeakerRun) -> frozenset[str]:
    """The person's form hashes, from the saga's copy of the record's person row."""
    values = await run.values(speaker_items.PREVIEW_PERSON, "", [""])
    return PersonRecord.of_value(run.org, json.loads(values[""])).forms if values else frozenset()


# ============================================================
# speaker.added
# ============================================================


async def step(run: saga.SpeakerRun) -> int:
    """`speaker.added`: each kept added row erased by its label and kind, a namespace's
    page at a time, each recorded with its outcome before the write; counts read from
    the record. Answers the rows erased."""
    left = set(run.scope.added_left_out)
    touched: set[str] = set()
    async for rows in _added_pages(run.org, run.erasure_id, saga_run=run):
        by_ns: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for ns, key, v in rows:
            if v.get("label") in ar.ERASING and ar.token(ns, key) not in left:
                by_ns[ns].append((key, v))
        for ns, items in sorted(by_ns.items()):
            documents = [(k, v) for k, v in items if v.get("kind") == "document"]
            memories = [(k, v) for k, v in items if v.get("kind") != "document"]
            if documents:
                await _documents(run, ns, documents)
            if memories:
                await _memories(run, ns, memories)
                touched.add(target_of(ns))
    await saga._drop_answer_caches(run.org, touched)
    counts = await _counts(run)
    if not run.replay:
        run.counts.update(counts)
    await run.save()
    return sum(n for k, n in counts.items() if k.startswith("added_erased_"))


async def _documents(
    run: saga.SpeakerRun, ns: str, items: Sequence[tuple[str, dict[str, Any]]]
) -> None:
    """Each kept document by its label: the person's item rewritten without their units
    (the rewrite leaves a held one to its hold), one held now left with a wait row, one
    erased whole or deleted since erased with every version, a repository's document
    purged below its head. Every outcome is recorded before the writes."""
    uris = [k for k, _v in items]
    facts = await document_state.head_facts(run.org, ns, uris)
    held = await legal_holds.held_set(run.org, ns)
    live = [u for u in uris if u in facts and not facts[u].deleted]
    on_hold = {
        u: ids
        for u, ids in (await legal_holds.held_documents(run.org, ns, live, held=held)).items()
        if ids
    }
    plans: dict[str, tuple[Outcome, dict[str, Any]]] = {}
    for uri, v in items:
        f, label = facts.get(uri), str(v["label"])
        base = {"kind": "document", "label": label, "synced": bool(v.get("synced"))}
        base["repo_file"] = bool(v.get("repo_file"))
        if f is None:
            plans[uri] = ("already_removed", base)
        elif label == "matched_item" and not f.deleted:
            plans[uri] = ("units_removed", base)
        elif uri in on_hold:
            plans[uri] = ("held", base)
        elif f.deleted or label == "erased_whole":
            plans[uri] = ("erased", {**base, "doc_id": f.doc_id, "source": source_name_of(f.tags)})
        else:
            plans[uri] = ("head_kept", base)
    await run.record(
        [(ITEM, ns, u, dumps({**value, "outcome": o})) for u, (o, value) in sorted(plans.items())]
    )
    if waits := {u: on_hold[u] for u, (o, _v) in plans.items() if o == "held"}:
        await hold_waits.record_waits(
            run.org, ns, run.erasure_id, WAIT, waits, reference=run.reference
        )
    erase = sorted(u for u, (o, _v) in plans.items() if o == "erased")
    await _erase(run.org, ns, erase, {u: plans[u][1] for u in erase}, run.erasure_id, held)
    # In a namespace the preview searched, `speaker.rewrite` finds the person's items and
    # `speaker.purge_versions` purges below them.
    unsearched = ns not in run.scope.namespaces
    rewrite = sorted(u for u, (o, _v) in plans.items() if o == "units_removed" and unsearched)
    for i in range(0, len(rewrite), PAGE):
        await saga._rewrite_page(run, ns, {}, rewrite[i : i + PAGE], held)
    kept = sorted(u for u, (o, _v) in plans.items() if o == "head_kept")
    await _purge_below(run, ns, [*kept, *(u for u in rewrite if u not in on_hold)])
    await _settle_heads(run, ns, kept, plans)


async def _erase(
    org: str,
    ns: str,
    uris: Sequence[str],
    values: Mapping[str, Mapping[str, Any]],
    erasure_id: str,
    held: HeldSet,
) -> None:
    """Every version and copy of each document of `uris`: a synced one's removal names
    its source, so later syncs are judged by the entry."""
    synced = [u for u in uris if values[u].get("synced")]
    for erase, group in (
        (docs.erase_synced, synced),
        (docs.erase_derived, [u for u in uris if u not in set(synced)]),
    ):
        for i in range(0, len(group), PAGE):
            res = await erase(org, ns, group[i : i + PAGE], erasure_id=erasure_id, held=held)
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
    run: saga.SpeakerRun,
    ns: str,
    uris: Sequence[str],
    plans: Mapping[str, tuple[Outcome, dict[str, Any]]],
) -> None:
    """A repository document whose head no longer names the person: its outcome
    `erased` (the label `head_clear`), recorded after the purge below it."""
    if not uris:
        return
    forms = await _forms(run)
    heads = await docs.derived_heads(run.org, ns, uris)
    clear = [
        u for u in uris if u in heads and not ar.matched_lines(run.org, heads[u].content, forms)
    ]
    await run.record(
        [
            (
                ITEM,
                ns,
                u,
                dumps({**plans[u][1], "label": "head_clear", "outcome": "erased", "rev": 1}),
            )
            for u in clear
        ]
    )


async def _memories(
    run: saga.SpeakerRun, ns: str, items: Sequence[tuple[str, dict[str, Any]]]
) -> None:
    """Each memory or shadow row with every version: its head tombstoned and every
    version redacted, as `speaker.derived` erases one."""
    reason = f"person erasure {run.erasure_id}"
    plans: list[tuple[str, MemoryKey, Outcome, dict[str, Any]]] = []
    for key, v in items:
        mkey = _mkey(ns, v)
        versions = await derived_rows.memory_versions(run.org, mkey)
        outcome: Outcome = "erased" if any(not x.redacted for x in versions) else "already_removed"
        plans.append((key, mkey, outcome, {"kind": v.get("kind"), "label": v["label"]}))
    await run.record(
        [
            (ITEM, ns, key, dumps({**value, "mkey": list(mkey[1:]), "outcome": o}))
            for key, mkey, o, value in plans
        ]
    )
    for _key, mkey, outcome, _value in plans:
        if outcome != "erased":
            continue
        await derived_erasure.tombstone(run.org, mkey, trace=reason)
        unredacted = [
            (x.memory_id, x.version)
            for x in await derived_rows.memory_versions(run.org, mkey)
            if not x.redacted
        ]
        await derived_erasure.redact(
            run.org, unredacted, reason=reason, redacted_by=SPEAKER_ERASURE_ACTOR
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
    "added_erased_shadow",
    "added_units_removed",
    "added_head_kept",
)


# ============================================================
# The census
# ============================================================


async def residue(run: saga.SpeakerRun) -> dict[str, int]:
    """What the recorded outcomes left, per census key `added:<table>`: an erased
    document's rows (`deleted_residue`), an erased memory's versions holding text and a
    live head, the versions below a kept head, and the person's units still in an item
    whose units it removed. A held document and a kept head are left out."""
    out: dict[str, int] = defaultdict(int)
    async for rows in _items(run):
        erased: dict[str, dict[str, str]] = defaultdict(dict)
        below: dict[str, list[str]] = defaultdict(list)
        units: dict[str, list[str]] = defaultdict(list)
        for ns, key, v in rows:
            outcome = v.get("outcome")
            if v.get("kind") != "document":
                if outcome == "erased":
                    mkey = _mkey(ns, v)
                    out["added:loom.memory"] += await derived_rows.memory_left(run.org, mkey)
                    versions = await derived_rows.memory_versions(run.org, mkey)
                    out["added:loom.memory"] += int(bool(versions) and not versions[-1].tombstoned)
            elif outcome == "erased":
                erased[ns][key] = str(v.get("doc_id") or "")
            elif outcome in ("head_kept", "units_removed"):
                below[ns].append(key)
                if outcome == "units_removed" and ns not in run.scope.namespaces:
                    units[ns].append(key)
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
    """The receipt's added rows: each one the step recorded in a namespace the caller
    reads (ADDED_LISTED at most), a held one `erased` once its hold's release erased it;
    and the rows erased by kind, a released one counted too."""
    erased = {k: int(counts.get(f"added_erased_{k}", 0)) for k in ("document", "memory", "shadow")}
    rows: list[dict[str, Any]] = []
    total = 0
    readable: dict[str, bool] = {}
    after: speaker_items.After = None
    while page := await speaker_items.items_page(org, erasure_id, ITEM, after, BATCH):
        after = (page[-1][1], page[-1][2])
        total += len(page)
        held = [
            (ns, key) for _k, ns, key, v in page if json.loads(v or "{}").get("outcome") == "held"
        ]
        released = await _released(org, erasure_id, held)
        erased["document"] += len(released)
        for _k, ns, key, raw in page:
            if ns not in readable:
                readable[ns] = await authz.row_reach(org, ns, Role.VIEWER) is True
            if not readable[ns] or len(rows) >= ar.ADDED_LISTED:
                continue
            v = json.loads(raw or "{}")
            outcome = "erased" if (ns, key) in released else str(v.get("outcome") or "")
            row = {"namespace": ns, "key": key, "kind": v.get("kind"), "label": v.get("label")}
            row["outcome"] = outcome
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
    """Of the held added documents, those whose hold's release erased them."""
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


async def release(
    org: str,
    namespace: str,
    docs_: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """A released hold's added documents, each one no hold covers now: one the erasure
    erases whole erased, a synced one's removal naming its source; a repository's
    document purged below its head. ReleaseLeft for those still held or left by the
    purge."""
    held = await legal_holds.held_set(org, namespace)
    found = (
        await legal_holds.held_documents(org, namespace, list(docs_), held=held)
        if not held.empty()
        else {}
    )
    left = {u for u, ids in found.items() if ids}
    free = sorted(u for u in docs_ if u not in left)
    values = {
        k: json.loads(v or "{}")
        for k, v in (await speaker_items.values(org, erasure_id, ITEM, namespace, free)).items()
    }
    below = [u for u in free if values.get(u, {}).get("label") == "head_kept"]
    erase = [u for u in free if u not in set(below)]
    try:
        await _erase(org, namespace, erase, {u: values.get(u, {}) for u in erase}, erasure_id, held)
        heads = await docs.version_heads(org, namespace, below)
        res = await docs.purge_older_versions(
            org, namespace, heads, pass_id=erasure_id, actor=SPEAKER_ERASURE_ACTOR
        )
    except saga.SpeakerPurgeIncomplete:
        raise hold_waits.ReleaseLeft(sorted({*left, *free})) from None
    left |= set(res.left)
    if free:
        hold_waits.note_index_due(namespace)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


hold_waits.RELEASE_RUNNERS[WAIT] = hold_waits.ReleaseRunner(run=release)


__all__ = [
    "COUNT_KEYS",
    "ITEM",
    "WAIT",
    "AddedFields",
    "AddedPlan",
    "Carried",
    "EntryPart",
    "Listing",
    "PersonRecord",
    "Resolver",
    "added_part",
    "carried",
    "check_entries",
    "copy_rows",
    "entry_parts",
    "hashed_person",
    "identifiers_digest",
    "keeps_rows",
    "listing",
    "next_call",
    "person_record",
    "plan",
    "release",
    "residue",
    "status_fields",
    "step",
]
