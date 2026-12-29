"""The native source kinds: each kind's spec (`SPECS`), the options a shared source of a
native kind keeps in `kind_options`, and what a native write stamps of an item (its
creation time, author and item type). Pure: no I/O.

A source takes `kind_options` only when it holds its own credential (`shared`), is not a
worker source and its kind has a spec (`takes_options`). The first option, `author_tags`,
applies to every kind and records whether the source's documents are to be tagged
`author:<name>`: set, it covers every document item type of the source; unset, each type
follows the kind's `author_tags_default` (`author_types`). A copy of a covered item type
carries the tag among its card's tags (`card_tags.managed`), which `author_tags` makes
from the stamped `source_author`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from server.core.errors import BadConfigError
from server.knowledge.domain import rolling, source_fields
from server.knowledge.domain.discussion import TurnMap, normalize_name
from server.knowledge.domain.kinds import gdrive, github, linear, notion, recording, slack
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    CAPABILITY_WORDS,
    EXPOSURE_ROOTS_MAX,
    FACET_PREFIXES,
    REMOVE,
    AuthorKind,
    Exposure,
    ExposureRoot,
    KindLag,
    KindSpec,
    ListedItem,
    NativeDocument,
    NumberedItems,
    OptionSpec,
    PathName,
    PathOffer,
    PermissionPaths,
    Status,
    Support,
    answer_attested,
    answer_withheld,
    exposure_of,
)
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import KnowledgeSource, is_worker_source

AUTHOR_TAG_PREFIX = "author:"
AUTHOR_TAG_MAX_CHARS = 128  # not a setting: wire contract, an author tag's length
# The options of a rolling source's window (`rolling.window_of`).
_WINDOW_KEYS = frozenset({rolling.DAYS_KEY, rolling.REDERIVE_KEY})

SPECS: Mapping[str, KindSpec] = MappingProxyType(
    {
        s.kind: s
        for s in (gdrive.SPEC, github.SPEC, linear.SPEC, notion.SPEC, recording.SPEC, slack.SPEC)
    }
)
# The kind options only a person sends: refused over MCP (`Operation.person_fields`).
PERSON_ONLY: frozenset[str] = frozenset(
    o.key for s in SPECS.values() for o in s.options if o.person_only
)


def spec(kind: str) -> KindSpec | None:
    return SPECS.get(kind)


def ceiling_of(src: KnowledgeSource) -> Terms:
    """The most the source's terms let Loom keep: its kind's ceiling, lifted to allow any
    copy by the attestation its kind is raised by (`KindSpec.raised_by`) once the source
    holds one (`answer_attested`); any copy for a kind without a spec."""
    found = SPECS.get(src.kind)
    if found is None:
        return Terms("allowed")
    if found.raised_by and answer_attested(src.kind_options.get(found.raised_by)) is True:
        return Terms("allowed")
    return found.ceiling


def created_date_kinds() -> tuple[str, ...]:
    """The kinds whose documents a search dates by their creation when the request names
    no date (`KindSpec.default_date`)."""
    return tuple(sorted(k for k, s in SPECS.items() if s.default_date == "created"))


def takes_options(kind: str, credential_mode: str, *, worker: bool = False) -> bool:
    """Whether a source takes `kind_options`: it holds its own credential, is not a worker
    source and its kind has a spec."""
    return credential_mode == "shared" and not worker and kind in SPECS


def _takes(src: KnowledgeSource) -> bool:
    return takes_options(src.kind, src.credential_mode, worker=is_worker_source(src))


def option_spec(kind: str, key: str) -> OptionSpec | None:
    """The kind's option `key`; None for a kind without a spec or a key it does not take."""
    found = SPECS.get(kind)
    return next((o for o in found.options if o.key == key), None) if found else None


def items_take(found: OptionSpec, items: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a source of `items` takes the option `found` (`OptionSpec.for_items`)."""
    return found.for_items is None or found.for_items(items)


def access_takes(found: OptionSpec, access: str) -> bool:
    """Whether a source of `access` takes the option `found` (`OptionSpec.for_access`)."""
    return found.for_access is None or access in found.for_access


def parse_kind_options(
    kind: str, raw: Mapping[str, Any], *, prior: Mapping[str, Any]
) -> dict[str, Any]:
    """`prior` with each key of `raw` whose value is not None parsed by its option, a key
    `prior` holds that this build does not know kept as stored; a key sent null keeps
    what is stored, and one its parse answers `REMOVE` for is dropped. BAD_CONFIG (reason
    `kind_options`) naming the first key sent with a value that the kind does not take or
    whose value its option refuses (`OptionSpec.expects`), or what the kind's `check`
    refuses of the result."""
    out = dict(prior)
    for key, value in raw.items():
        if value is None:
            continue
        found = option_spec(kind, key)
        if found is None:
            raise BadConfigError(
                f"kind_options.{key}: not an option of a {kind} source", reason="kind_options"
            )
        try:
            parsed = found.parse(value)
        except ValueError:
            raise BadConfigError(
                f"kind_options.{key}: {found.expects}", reason="kind_options"
            ) from None
        if parsed is REMOVE:
            out.pop(key, None)
        else:
            out[key] = parsed
    found_spec = SPECS.get(kind)
    refused = found_spec.check(out) if found_spec and found_spec.check else None
    if refused is not None:
        raise BadConfigError(f"kind_options.{refused}", reason="kind_options")
    return out


def option(src: KnowledgeSource, key: str) -> Any:
    """The source's value of one of its kind's options: as stored, else the default.
    KeyError for a key the kind does not take."""
    found = option_spec(src.kind, key)
    if found is None:
        raise KeyError(key)
    return src.kind_options.get(key, found.default)


def entry_options(src: KnowledgeSource) -> dict[str, Any] | None:
    """A source entry's `kind_options`: each option the kind declares that a source of
    its items takes (`items_take`), as its `answer` gives its value (`option`), never a
    stored key the kind does not declare; None for a source that takes none
    (`takes_options`). A source of a rolling kind that keeps no window (attested, with no
    `rolling_days` of its own: `rolling.rolling_of`) answers its window's options null,
    since their defaults would read as a window it does not keep."""
    found = SPECS.get(src.kind)
    if found is None or not _takes(src):
        return None
    windowless = rolling.rolling_kind(src.kind) and rolling.rolling_of(src) is None
    return {
        o.key: None if windowless and o.key in _WINDOW_KEYS else o.answer(option(src, o.key))
        for o in found.options
        if items_take(o, src.items) and access_takes(o, src.access)
    }


def author_tags_on(src: KnowledgeSource, item_type: str) -> bool:
    """Whether the source's documents of the document item type `item_type` (metadata
    `source_item_type`) are to be tagged `author:<name>`: its `author_tags` when set, else
    whether the kind covers the type by default; never for a source that takes no options."""
    if not _takes(src):
        return False
    stored = option(src, AUTHOR_TAGS.key)
    return stored if isinstance(stored, bool) else item_type in SPECS[src.kind].author_tags_default


def author_types(src: KnowledgeSource) -> frozenset[str]:
    """The source's document item types that are to be tagged `author:<name>`."""
    found = SPECS.get(src.kind)
    if found is None:
        return frozenset()
    return frozenset(t for t in found.document_item_types if author_tags_on(src, t))


def author_tags(author: str, *, on: bool) -> tuple[str, ...]:
    """The author tag of a document by `author`: `author:<name>`, cut to
    `AUTHOR_TAG_MAX_CHARS`, when `on` and the author is known; else none."""
    return ((AUTHOR_TAG_PREFIX + author)[:AUTHOR_TAG_MAX_CHARS],) if on and author else ()


def author_after(author: str, turn_map: TurnMap) -> str:
    """`author` while their name is still a turn's speaker or a participant of `turn_map`,
    else '': a person whose turns left the text leaves the metadata too."""
    name = normalize_name(author)
    if not name:
        return ""
    named = {normalize_name(t.speaker) for t in turn_map.turns}
    named.update(normalize_name(p.name) for p in turn_map.participants)
    return author if name in named else ""


def author_kept(
    metadata: Mapping[str, Any], tags: Sequence[str], turn_map: TurnMap
) -> tuple[dict[str, Any], list[str]]:
    """The metadata and tags of a stored meeting or chat rewritten to `turn_map`: as stored
    while their `source_author` is still in it (`author_after`), else without that key and
    without the author's tag. A rewrite never adds either."""
    author = str(metadata.get(source_fields.AUTHOR_KEY) or "")
    if not author or author_after(author, turn_map):
        return dict(metadata), list(tags)
    gone = author_tags(author, on=True)
    kept = {k: v for k, v in metadata.items() if k != source_fields.AUTHOR_KEY}
    return kept, [t for t in tags if t not in gone]


def stamp_metadata(
    doc: NativeDocument, *, terms: str = "", imported_from: str = ""
) -> dict[str, str]:
    """The metadata keys a native document's write stamps (`source_fields.stamped`)."""
    return source_fields.stamped(
        doc.created_at,
        doc.author,
        status=doc.status,
        item_type=doc.item_type,
        terms=terms,
        imported_from=imported_from,
    )


__all__ = [
    "AUTHOR_TAGS",
    "AUTHOR_TAG_MAX_CHARS",
    "AUTHOR_TAG_PREFIX",
    "CAPABILITY_WORDS",
    "EXPOSURE_ROOTS_MAX",
    "FACET_PREFIXES",
    "PERSON_ONLY",
    "REMOVE",
    "SPECS",
    "AuthorKind",
    "Exposure",
    "ExposureRoot",
    "KindLag",
    "KindSpec",
    "ListedItem",
    "NativeDocument",
    "NumberedItems",
    "OptionSpec",
    "PathName",
    "PathOffer",
    "PermissionPaths",
    "Status",
    "Support",
    "access_takes",
    "answer_attested",
    "answer_withheld",
    "author_after",
    "author_kept",
    "author_tags",
    "author_tags_on",
    "author_types",
    "ceiling_of",
    "created_date_kinds",
    "entry_options",
    "exposure_of",
    "items_take",
    "option",
    "option_spec",
    "parse_kind_options",
    "spec",
    "stamp_metadata",
    "takes_options",
]
