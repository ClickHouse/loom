"""The content tier's cutover copy of one document, pure
(docs/architecture/content-shards.md#the-cutover-copy): the source a document is sealed
under, the version its head serves and the state of each version main keeps, its segments
from its chunks, its vectors of record from the provider's vectors, its head's plain
columns, sealed metadata and access group, and the checksum the verify compares.

The copy reads the head's text whole, and every retained version's chunks. A head serves
the chunks of the last commit that wrote any (`served`): a delete, a metadata edit or a
list refresh commits a version that keeps an earlier one's, so the head, at its own
version, holds those. Its segments are cut from its text by those chunks' windows, as a
write cuts them, so its chunk boundaries and with them its vectors stay valid; the copy
refuses a head they do not hold the text of (`head_hash`). An earlier version is rebuilt
from its chunks: each one placed where it starts, or on a line of its own past the text
before it where it holds no start. A hidden chunk of a rebuilt version keeps its passage,
which then covers its whole window, so the copy never shows more than main showed.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from server.core.hashing import sha256_document_text
from server.core.vectors.prefix import project
from server.knowledge.domain import segments as seg
from server.knowledge.domain.access_groups import Group, list_group, namespace_group
from server.knowledge.domain.access_list import from_json
from server.knowledge.domain.content_seal import DIRECT
from server.knowledge.domain.content_vectors import Int8Vector, int8_of
from server.knowledge.domain.document_heads import TEXT_KEYS
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan
from server.knowledge.domain.section_split import blank_markers, marker_lines
from server.knowledge.domain.segments import ChunkWindow, Segment
from server.knowledge.domain.source_fields import CREATED_KEY, LINK_KEY
from server.knowledge.domain.sources import SOURCE_ID_TAG_PREFIX, SOURCE_TAG_PREFIX, json_object

# The head columns main's head row carries as they are, beside the identity the copy sets.
_CARRIED: Final = (
    "agent",
    "user_id",
    "session_id",
    "source_link",
    "title",
    "actor",
    "source_class",
    "author_kind",
    "published_by",
    "protected_by",
    "protected_channel",
    "hidden_visible_by",
    "derived_from_run",
)
_COUNTS: Final = ("retention_days", "org_retention_days", "warm_days", "label_set_id")
_LISTS: Final = ("tags", "input_namespaces", "reach_removed")
_TIMES: Final = ("hidden_visible_at", "protected_at")
_PASSAGES: Final = ("hidden_visible", "hidden_reviewed")
# The text fields no segment holds, which the head's sealed metadata keeps.
SEALED_TEXT: Final = ("description", "change_note")
# The keys of main's head row the copy writes to plain columns or leaves to the shard's own
# columns; the rest is the version's sealed metadata (`enc`).
_PLAIN: Final = frozenset(
    {
        *_CARRIED,
        *_COUNTS,
        *_LISTS,
        *_TIMES,
        *_PASSAGES,
        *(k for k in TEXT_KEYS if k not in SEALED_TEXT),
        "org",
        "namespace",
        "source_uri",
        "version",
        "revision",
        "deleted",
        "content_sha256",
        "hidden_checked",
        "access_json",
    }
)
# The head states whose content hash the verify compares with main's.
CHECKED_STATES: Final = ("live", "deleted")


@dataclass(frozen=True)
class Sources:
    """The sources whose documents a namespace can hold, each as (id, whether its writer
    classes its lists), inactive ones and ones being deleted among them: by name its own,
    which tag their documents `source:<name>`, and by id those of every namespace whose
    mirror it is, which tag theirs `source-id:<id>` and end their addresses `#<id>`."""

    by_name: Mapping[str, tuple[UUID, bool]] = field(default_factory=dict)
    by_id: Mapping[str, tuple[UUID, bool]] = field(default_factory=dict)


def source_of(tags: Iterable[object], source_uri: str, sources: Sources) -> tuple[UUID, bool]:
    """The source a document is sealed under, with whether its writer classes its lists: a
    mirrored copy's by its `source-id:` tag or its address's `#<id>` end, any other's by
    its `source:<name>` tag; a direct write's for none, or for a source the registry no
    longer holds."""
    names = [str(t) for t in tags]
    for tag in names:
        if tag.startswith(SOURCE_ID_TAG_PREFIX):
            if found := sources.by_id.get(tag.removeprefix(SOURCE_ID_TAG_PREFIX)):
                return found
    address, sep, source_id = source_uri.rpartition("#")
    if sep and address and (found := sources.by_id.get(source_id)):
        return found
    for tag in names:
        if tag.startswith(SOURCE_TAG_PREFIX):
            if found := sources.by_name.get(tag.removeprefix(SOURCE_TAG_PREFIX)):
                return found
    return DIRECT, False


def document_group(ns_id: int, source_id: UUID, row: Mapping[str, Any], classified: bool) -> Group:
    """The access group of a document whose main row is `row`: its source's list's for a
    mirrored copy, else its source's namespace-wide group. `classified`: the source's writer
    classes its lists."""
    access = str(row.get("access_json") or "")
    if not access:
        return namespace_group(ns_id, source_id)
    return list_group(ns_id, source_id, from_json(access), classified=classified)


def checked_at(group: Group, row: Mapping[str, Any]) -> str:
    """When the list of `group`, the access group of a document whose main row is `row`, was
    read, which its head keeps beside the group: '' for a namespace-wide group."""
    return from_json(str(row.get("access_json") or "")).checked_at if group.access_json else ""


@dataclass(frozen=True)
class OldChunk:
    """One chunk row main keeps of a version: its index, text and context, where its
    window starts in the version's text (None when the row holds no start), its heading
    path and speakers, its hidden mark, its embedding (empty when not embedded), its
    heading's level and index and noise label, as its metadata records them, and its exact
    lookup keys."""

    chunk: int
    text: str
    context: str = ""
    start: int | None = None
    path: tuple[str, ...] = ()
    speakers: tuple[str, ...] = ()
    mark: ChunkMark = ChunkMark()
    embedding: Sequence[float] = ()
    depth: int = 0
    section_idx: int = 0
    noise: bool = False
    keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class OldVersion:
    """A version main keeps: its number, when it was written, its revision, its chunks in
    chunk order and the head columns its chunk rows name (its writer and its class)."""

    version: int
    at: datetime
    revision: int
    chunks: tuple[OldChunk, ...]
    columns: Mapping[str, str] = field(default_factory=dict)


def served(versions: Iterable[int], head: int, recorded: int | None) -> int | None:
    """The version whose chunks a head at version `head` serves, of the `versions` main
    keeps chunks of: `recorded`, the head's `chunks_version` where its commit recorded them
    for its revision, else the newest at or below `head`. None where main keeps none of
    them: the head then has no chunks."""
    kept = set(versions)
    if recorded is not None:
        return recorded if recorded in kept else None
    return max((v for v in kept if v <= head), default=None)


def copied_versions(
    versions: Iterable[int], head: int, recorded: int | None, *, deleted: bool
) -> dict[int, tuple[str, int | None]]:
    """The head rows the copy writes of a document whose head is at version `head`, of the
    `versions` main keeps chunks of: each one's content version, its state and the version
    whose chunks it holds (None for none). The head's own version is live, or deleted for a
    deleted document, and holds the chunks it serves (`served`), so a metadata edit, a list
    refresh or a delete's tombstone, which commit no chunks, holds those of the version it
    kept; each version main keeps below that one is superseded and holds its own. A version
    between the two was never served and is left out."""
    kept = set(versions)
    serving = served(kept, head, recorded)
    below = head if serving is None else serving
    out: dict[int, tuple[str, int | None]] = {v: ("superseded", v) for v in kept if v < below}
    out[head] = ("deleted" if deleted else "live", serving)
    return out


def _starts(text: str, chunks: Sequence[OldChunk]) -> list[int] | None:
    """Where each chunk's window starts in `text`: its stored start when every chunk's text
    is the text at its start, the marker lines blanked as the text chunker blanks them,
    else each found from just past where the one before starts. None when a chunk is not
    in the text."""
    blanked = blank_markers(text)
    if all(
        c.start is not None and blanked[c.start : c.start + len(c.text)] == c.text for c in chunks
    ):
        return [int(c.start or 0) for c in chunks]
    found, after = [], 0
    for c in chunks:
        at = text.find(c.text, after)
        if at < 0:
            return None
        found.append(at)
        after = at + 1
    return found


def rebuilt(chunks: Sequence[OldChunk]) -> tuple[str, list[int]]:
    """A version's text rebuilt from its chunks, with where each one's window starts: a
    chunk with a stored start at or past the one before it at that start, a gap before it
    as spaces, and one without on a line of its own after the text before it, as main joins
    an extracted file's blocks."""
    text, starts = "", list[int]()
    for c in chunks:
        if c.start is not None and (not starts or c.start >= starts[-1]):
            at = c.start
            text = text[:at].ljust(at) + c.text + text[at + len(c.text) :]
        else:
            at = len(text) + 1 if text else 0
            text = f"{text}\n{c.text}" if text else c.text
        starts.append(at)
    return text, starts


def _windows(chunks: Sequence[OldChunk], starts: Sequence[int], text: str) -> list[ChunkWindow]:
    return [
        ChunkWindow(
            at,
            min(at + len(c.text), len(text)),
            c.path,
            c.speakers,
            c.mark,
            depth=c.depth,
            section_idx=c.section_idx,
            noise=c.noise,
            keys=c.keys,
        )
        for c, at in zip(chunks, starts, strict=True)
    ]


def _chunk_spans(chunks: Sequence[OldChunk], starts: Sequence[int], text: str) -> list[HiddenSpan]:
    """The hidden passage of each hidden chunk of a rebuilt version, over its whole window
    up to the next hidden chunk's, so the spans lie in order and apart."""
    hidden = [(at, c) for c, at in zip(chunks, starts, strict=True) if c.mark.passage]
    spans = []
    for i, (at, c) in enumerate(hidden):
        end = min(at + len(c.text), len(text))
        if i + 1 < len(hidden):
            end = min(end, hidden[i + 1][0])
        spans.append(HiddenSpan(c.mark.passage, c.mark.reason, "", at, max(end, at)))
    return spans


def version_segments(
    chunks: Sequence[OldChunk], text: str | None = None, hidden: Sequence[HiddenSpan] = ()
) -> list[Segment]:
    """A version's segments: cut from its text `text` with its hidden passages `hidden`
    when main holds it and its chunks lie in it, else from its chunks' rebuilt text."""
    if text is not None and (starts := _starts(text, chunks)) is not None:
        blanks = [(o, o + len(line)) for o, line in marker_lines(text)]
        try:
            return seg.split(text, _windows(chunks, starts, text), blanks, hidden)
        except ValueError:
            pass
    whole, starts = rebuilt(chunks)
    spans = _chunk_spans(chunks, starts, whole)
    return seg.split(whole, _windows(chunks, starts, whole), (), spans)


def vector_of_record(embedding: Sequence[float], dims: int) -> Int8Vector | None:
    """A chunk's vector of record: the first `dims` coordinates of its provider vector,
    renormalised, as int8. None for a chunk main has not embedded."""
    if not embedding:
        return None
    return int8_of(project(list(embedding), dims))


def _time(value: Any) -> datetime | None:
    """A stored time as a naive UTC datetime, None for none."""
    if value in (None, ""):
        return None
    at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


# Main's `dated_at` takes a source's last change only inside [1970, 2100); a creation time
# is kept where its `DateTime64` column holds it, as main's parse of it does.
_EPOCH: Final = datetime(1970, 1, 1)
_DATED_END: Final = datetime(2100, 1, 1)
_CREATED_START: Final = datetime(1900, 1, 1)
_CREATED_END: Final = datetime(2300, 1, 1)


def _source_time(value: Any) -> datetime | None:
    """A time a source wrote in a version's metadata, text (`JSONExtractString` reads a text
    value alone), as naive UTC to the second, read as main's
    `parseDateTime64BestEffortOrNull` reads it in its common forms, each to main's value:
    a date, or a date and a time of hours and minutes at least, that
    `datetime.fromisoformat` reads once the date's separators and its month, day and hour
    are written as ISO 8601 writes them and a trailing " UTC" or " GMT" is read as +00:00
    (`_iso_time`); an email date (RFC 2822); and Unix seconds of 9 or 10 digits, or
    milliseconds of 13. None for any other text, though main's parse reads more forms.
    There a head's `dated_at` is its write time and its `created_at` none, where main's row
    takes the source's time."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        if text.isdigit():
            if len(text) not in (9, 10, 13):
                return None
            seconds = int(text) / 1000 if len(text) == 13 else int(text)
            at = datetime.fromtimestamp(seconds, UTC)
        elif text[:3].isalpha():
            at = _email_time(text)
        else:
            at = _iso_time(text)
    except (ValueError, OverflowError):
        return None
    if at.tzinfo is not None:
        at = at.astimezone(UTC).replace(tzinfo=None)
    return at.replace(microsecond=0)


# A date, its parts apart by `-` or `/` and its month and day unpadded too, and the time
# after it, its hour unpadded too.
_ISO_DATE: Final = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T ](\d{1,2})(:.+))?")
# The zone names main's parse reads as UTC, written after the time.
_UTC_NAMES: Final = (" UTC", " GMT")


def _iso_time(text: str) -> datetime:
    """An ISO 8601 date and time as main's parse reads them: also with `/` between the
    date's parts, its month, day and hour unpadded, and UTC or GMT named after the time."""
    found = _ISO_DATE.fullmatch(text)
    if found is None:
        raise ValueError(f"no date: {text!r}")
    year, month, day, hour, rest = found.groups()
    iso = f"{year}-{int(month):02d}-{int(day):02d}"
    if hour is not None:
        for name in _UTC_NAMES:
            if rest.endswith(name):
                rest = rest.removesuffix(name) + "+00:00"
        iso += f"T{int(hour):02d}{rest}"
    return datetime.fromisoformat(iso)


# An email date (RFC 2822), its seconds optional; the knowledge plane imports no `email`.
_EMAIL_FORMS: Final = ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M %z")


def _email_time(text: str) -> datetime:
    rest, _, zone = text.rpartition(" ")
    if zone in ("GMT", "UT", "UTC"):
        text = f"{rest} +0000"
    for form in _EMAIL_FORMS:
        try:
            return datetime.strptime(text, form)
        except ValueError:
            continue
    raise ValueError(f"no email date: {text!r}")


def _metadata(row: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = row.get("metadata")
    return raw if isinstance(raw, Mapping) else json_object(str(raw or ""))


def head_dates(row: Mapping[str, Any]) -> dict[str, Any]:
    """The head's dates, source kind and format (`content_batch.HEAD_DATES`) from main's
    row `row`, as `loom.documents` derives them from it: its write time, to the second
    (`ingested_at`); its source's last change (`source_modified_at`) where that is a time
    inside [1970, 2100), else its write time, to the second (`dated_at`); its creation at
    its source (`source_created_at`), None when it records none or none the column holds;
    its `source_kind`; and its `format`."""
    meta = _metadata(row)
    ingested = (_time(row.get("ingested_at")) or _EPOCH).replace(microsecond=0)
    modified = _source_time(meta.get("source_modified_at"))
    dated = modified if modified is not None and _EPOCH <= modified < _DATED_END else ingested
    created = _source_time(meta.get(CREATED_KEY))
    if created is not None and not _CREATED_START <= created < _CREATED_END:
        created = None
    kind = meta.get("source_kind")
    return {
        "ingested_at": ingested,
        "dated_at": dated,
        "created_at": created,
        "source_kind": kind if isinstance(kind, str) else "",
        "format": str(row.get("format") or ""),
    }


def head_columns(row: Mapping[str, Any]) -> dict[str, Any]:
    """The plain head columns of main's head row `row`, typed as the shard's columns, its
    dates among them (`head_dates`)."""
    out: dict[str, Any] = {c: str(row[c]) for c in _CARRIED if row.get(c) is not None}
    out |= {c: int(row[c] or 0) for c in _COUNTS if c in row}
    out |= {c: [str(v) for v in row[c] or ()] for c in _LISTS if c in row}
    out |= {c: _time(row[c]) for c in _TIMES if c in row}
    out |= {
        c: [seg.passage_id(str(p)) for p in row[c] or ()]
        for c in _PASSAGES
        if isinstance(row.get(c), list)
    }
    if "hidden_checked" in row:
        out["hidden_checked"] = int(bool(row["hidden_checked"]))
    # Main's `source_link` column reads the version's metadata, as its list serves it.
    link = _metadata(row).get(LINK_KEY)
    out["source_link"] = link if isinstance(link, str) else ""
    return out | head_dates(row)


def sealed_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """What of main's head row `row` and its text fields no plain column or segment holds:
    the version's metadata, its description and its change note, which the copy seals into
    the head's `enc`, a time as its ISO text."""
    return {
        k: v.isoformat() if isinstance(v, datetime) else v
        for k, v in row.items()
        if k not in _PLAIN
    }


def text_hash(row: Mapping[str, Any], text: str) -> str:
    """The `content_sha256` main keeps of a document whose head row is `row` and whose text
    is `text`: the hash of its title and text (`documents.build_document_row`)."""
    return sha256_document_text(f"{row.get('title') or ''}\n{text}")


def head_hash(row: Mapping[str, Any], text: str, *, purged: bool) -> str | None:
    """The `content_sha256` of the head copied from main's head row `row` whose segments
    join to `text`: where they hold main's text, the hash of it, which the verify compares
    with main's stored one, or '' as stored for a row stored without one. A `purged` head,
    deleted with no chunks left (a tombstone whose versions the retired purge deleted),
    keeps main's stored hash. None for any other head, which would serve other text than
    main's."""
    stored = str(row.get("content_sha256") or "")
    if text == row.get("content"):
        return text_hash(row, text) if stored else ""
    return stored if purged else None


def checksum(rows: Iterable[tuple[bytes, int, str, str]]) -> int:
    """The verify's checksum of head rows, each (doc_key, content_version, state,
    content_sha256): the sum, modulo 2^64, of the first 8 bytes of each one's SHA-256 read
    little-endian, as `content_cutover.HEAD_SUMS` computes it on a shard."""
    total = 0
    for doc_key, version, state, sha in rows:
        digest = hashlib.sha256(doc_key + f"\x1f{version}\x1f{state}\x1f{sha}".encode()).digest()
        total += int.from_bytes(digest[:8], "little")
    return total % 2**64


# -- the per-document tables ---------------------------------------------------------------

# The cell columns of a per-document table that hold a document's text or a participant,
# which its shard table keeps sealed under the column's name with `_enc`
# (tests/unit/test_content_cutover.py checks them against both schemas).
SEALED_COLUMNS: Final[Mapping[str, tuple[str, ...]]] = {
    "discussion_turns": (
        "recording_link",
        "topic",
        "participants",
        "participant_emails",
        "turn_speaker",
        "turn_permalink",
    ),
    "document_anchors": ("section_path", "declared", "cited_names"),
    "document_facet_items": ("value", "explain"),
    "document_facets": ("value", "explain"),
    "document_marks": ("section_path", "parts"),
    "document_open_marks": ("section_path", "parts"),
    "document_parses": (
        "scope_ref",
        "sections",
        "properties",
        "properties_skipped",
        "fm_links",
        "anchor_warnings",
        "link_warnings",
        "md_links",
    ),
    "knowledge_held_items": ("preview",),
}
# The cell columns a shard's table leaves out: the label columns of the tables that carry
# removals on the cell, whose rows a shard serves through their head, which carries the label
# (docs/architecture/content-shards.md#the-tables). A mark episode keeps its own: it carries
# the label of the version it describes, which a later head at its address need not carry.
_LABEL: Final = frozenset({"label_set_id", "reach_removed"})
UNKEPT_COLUMNS: Final[Mapping[str, frozenset[str]]] = {
    "document_facets": _LABEL,
    "item_derivations": _LABEL,
}
# The facet types whose `value` a shard keeps as it is; any other value is text, which its
# `value` keeps as a keyed HMAC and its `value_enc` sealed.
TYPED_FACETS: Final = frozenset({"number", "version", "datetime", "duration", "boolean"})
_FACETS: Final = frozenset({"document_facets", "document_facet_items"})


def _json_safe(value: Any) -> Any:
    """`value` as a sealed column's JSON holds it: tuples as lists, times as ISO text."""
    if isinstance(value, tuple | list):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


def carried_row(
    table: str, row: Mapping[str, Any], hmacs: Callable[[Sequence[str]], list[str]]
) -> dict[str, Any]:
    """The cell row `row` of per-document table `table` as a carry hands it to its shard,
    less its namespace's ids and names and its version's columns: each sealed column plain
    under its `_enc` name (`content_batch.seal_carried` seals it), a turn's speaker keys and
    a text facet's value as keyed HMACs (`hmacs`, under the org's speaker key), and the
    columns its shard table leaves out (`UNKEPT_COLUMNS`) dropped."""
    unkept = UNKEPT_COLUMNS.get(table, frozenset()) | {"org", "namespace"}
    out = {c: v for c, v in row.items() if c not in unkept}
    for c in SEALED_COLUMNS.get(table, ()):
        out[f"{c}_enc"] = _json_safe(out.pop(c))
    if table in _FACETS:
        value = str(row["value"])
        text = str(row.get("value_type") or "") not in TYPED_FACETS
        out["value"] = hmacs([value])[0] if text else value
    if table == "discussion_turns":
        out["speaker_keys"] = hmacs([str(k) for k in row.get("speaker_keys") or ()])
    return out


def carried_version(row: Mapping[str, Any], heads: Sequence[tuple[int, int]]) -> int | None:
    """The version a cell row of a per-document table is carried under, of its document's
    copied heads `heads`, each (content_version, revision): the version it names
    (`doc_version`) where that was copied, else the newest version at its `revision`, else
    the newest. None for a document with no copied head, whose rows are left out."""
    if not heads:
        return None
    versions = {v for v, _ in heads}
    named = row.get("doc_version")
    if named is not None and int(named) in versions:
        return int(named)
    revision = row.get("revision")
    if revision is not None:
        at = [v for v, r in heads if r == int(revision)]
        if at:
            return max(at)
    return max(versions)
