"""The shapes a native source kind declares: its spec (`KindSpec`), its options
(`OptionSpec`), how stale its copies may get (`KindLag`), the document a kind's reader
composes (`NativeDocument`), the permission paths it offers a source (`PathOffer`), what a
source exposes to its collection (`Exposure`) and an item one person's own account lists
(`ListedItem`). Pure: no I/O. Each kind module builds its `SPEC` from these,
and `server.knowledge.domain.kinds` gathers them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

from server.core.datetimes import parse_iso_aware, utc_now
from server.core.hashing import sha256_text
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import ItemMeta, TurnMap
from server.knowledge.domain.item_links import Contribution, DeriveInput
from server.knowledge.domain.source_contract import WORDS, Terms, Word
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import OBSERVED_ACCESS, KnowledgeSource

AuthorKind = Literal["person", "bot", "agent"]
Status = Literal["current", "archived"]
# How a kind holds a capability word: supported, partly, not, or not needed (content
# meant for the whole namespace).
Support = Literal["Y", "P", "N", "-"]
# Where an admission rule is checked: on the listing, before the fetch, or on the fetched
# item, before the write.
Stage = Literal["listing", "fetch"]
# How many of a source's items key their authors by an upstream account id
# (`KindSpec.authors_keyed`): every one, some (the rest name theirs by a display name
# alone), or none.
Keyed = Literal["all", "some", "none"]
CAPABILITY_WORDS: tuple[Word, ...] = WORDS
# The facet tag prefixes every native kind's documents may carry: the month an item was
# created and its author.
FACET_PREFIXES = ("created:", "author:")


@dataclass(frozen=True, slots=True)
class KindLag:
    """How stale a kind's copies may get, in seconds. The deletion and permission bounds are
    the ones the kind declares for those clocks (`source_contract.LagBounds`; a deletion
    bound above the deployment's maximum is cut to it, `source_contract.clamp_deletion`).
    The freshness target is the p95 time from an upstream change to a searchable copy
    (`source_contract.FRESHNESS_TARGET_S`): a reporting target, not the content clock's
    bound, which `source_contract.default_bounds` sets."""

    freshness_target_s: int | None  # None where the source contract sets the kind none
    deletion_s: int
    permissions_s: int | None  # None where copies are shown to the whole namespace


def _same(stored: Any) -> Any:
    return stored


def _all_keyed(items: Sequence[Mapping[str, Any]]) -> Keyed:
    return "all"


# A parse's answer that drops the option's stored value, as a withdrawal does.
REMOVE: Final = object()


@dataclass(frozen=True, slots=True)
class OptionSpec:
    """One option of a kind, kept in a source's `kind_options`."""

    key: str
    default: Any
    # The value sent, as stored (`REMOVE`: the stored value dropped); ValueError for any
    # other.
    parse: Callable[[Any], Any]
    # What the option takes, as the refusal of any other value names it.
    expects: str
    # Refused over MCP: only a person sends it (`Operation.person_fields`).
    person_only: bool = False
    # The migration whose `fleet_at` admits it; 0 for none past the options' own.
    gate: int = 0
    # The stored value as a source's entry answers it.
    answer: Callable[[Any], Any] = _same
    # Whether a source of these items takes it; None for a source of any items.
    for_items: Callable[[Sequence[Mapping[str, Any]]], bool] | None = None
    # The `access` values of a source that takes it; None for a source of any access.
    for_access: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class NumberedItems:
    """How a kind addresses the items it numbers within a container (a repository's
    issues): each address starts with `root` and ends in the item's number, and spells the
    container lower-cased when `lower_cased`."""

    root: str
    lower_cased: bool = False


# Who reads a source's copies (`KnowledgeSource.access`): every reader of the collection,
# a reader the upstream lists on the item, or a person whose own account lists it.
PathName = Literal["namespace", "mirrored", "observed"]


@dataclass(frozen=True, slots=True)
class PathOffer:
    """A permission path a kind offers a source: its `access`, whether a person must first
    acknowledge what the source exposes (collection-wide reading of content the upstream
    could restrict per item), and the capability word the kind must have proven for it,
    '' for none."""

    access: PathName
    needs_ack: bool
    word: str = ""


class PermissionPaths(Protocol):
    """A kind's permission paths for one source, given whether per-item paths are on."""

    def __call__(self, src: KnowledgeSource, /, *, mirrors_on: bool) -> tuple[PathOffer, ...]: ...


@dataclass(frozen=True, slots=True)
class ExposureRoot:
    """An object at the top of what a source exposes, and the pages under it."""

    id: str
    title: str  # '' when no read gave it
    # `container`: a root of a kind with no page tree, as a source names it (a folder, a
    # repository, a container a worker lists); `mailbox`: a mail source's mailbox, its
    # threads as its items.
    kind: Literal["page", "database", "data_source", "container", "mailbox"]
    items: int | None  # None when not counted
    # The people the upstream lists as reading it (a mailbox's delegates or members);
    # None when not reported.
    members: int | None = None


# The roots one exposure names, the largest first; the rest are counted.
EXPOSURE_ROOTS_MAX: Final = 200  # not a setting: a wire bound of the acknowledgement panel


@dataclass(frozen=True, slots=True)
class Exposure:
    """What a source exposes to the readers of its collection: its roots with the pages
    under each, and the pages counted under none, whose parents were not read."""

    roots: tuple[ExposureRoot, ...]
    more_roots: int  # roots past EXPOSURE_ROOTS_MAX
    other: int  # pages under no root
    counted: int  # every page counted, roots included
    complete: bool  # False when the reading stopped short of everything
    # Of every root's id, named or past the cap; '' when the reading stopped short of some
    # roots, so the ones it reached follow the order it read in, not what is exposed.
    roots_digest: str
    # Whether the upstream reports which roots fewer people can open than the source's
    # credential: `not_reported` when it cannot tell.
    narrower: Literal["not_reported", "flagged"] = "not_reported"
    flagged: tuple[str, ...] = ()  # the roots it reports narrower, by id

    def hash_parts(self) -> tuple[str, ...]:
        """What an acknowledgement's confirmation must match: every root's id, named or
        past the cap (`roots_digest`), else that the roots are known in part, and the
        narrower flags. The page counts are shown, not hashed, and neither is which roots
        they name nor which roots a reading that stopped short reached, so a page added
        or edited between a dry run and its confirmation does not refuse it."""
        return (
            f"roots:{self.roots_digest or 'partial'}",
            f"narrower:{self.narrower}",
            *sorted(f"flagged:{i}" for i in self.flagged),
        )

    def titled(self, titles: Mapping[str, str]) -> Exposure:
        """This exposure with each root `titles` names titled so."""
        roots = tuple(replace(r, title=titles.get(r.id, r.title)) for r in self.roots)
        return replace(self, roots=roots)


def exposure_of(
    roots: Iterable[ExposureRoot],
    *,
    other: int,
    counted: int,
    complete: bool,
    every_root: bool,
) -> Exposure:
    """An exposure of `roots`, the largest first (ties by id), at most EXPOSURE_ROOTS_MAX
    of them, with no narrower root reported, and a digest of every root's id when
    `every_root` says the roots are all known."""
    ranked = sorted(roots, key=lambda r: (-(r.items or 0), r.id))
    digest = sha256_text("\n".join(sorted(r.id for r in ranked))) if every_root else ""
    return Exposure(
        roots=tuple(ranked[:EXPOSURE_ROOTS_MAX]),
        more_roots=max(0, len(ranked) - EXPOSURE_ROOTS_MAX),
        other=other,
        counted=counted,
        complete=complete,
        roots_digest=digest,
    )


@dataclass(frozen=True, slots=True)
class ListedItem:
    """One item a person's own account lists, as a kind's listing yields it: its address,
    as the kind's sync writes it, and its last edit, None when the upstream gives none."""

    address: str
    edited_at: datetime | None


@dataclass(frozen=True, slots=True)
class KindSpec:
    kind: str
    item_types: tuple[str, ...]  # the item types a source is configured with
    # The `source_item_type` values the kind's documents carry; '' for a document of none.
    document_item_types: frozenset[str]
    options: tuple[OptionSpec, ...]
    # The document item types tagged `author:<name>` while `author_tags` is unset.
    author_tags_default: frozenset[str]
    # The most the kind's terms let Loom keep (`modes.terms_ceiling` reads it as a rung).
    ceiling: Terms
    # Every word of CAPABILITY_WORDS; a word a kind other than `recording` holds (`Y`,
    # or `P` in part) is one `source_contract.NATIVE_WORDS` declares for it.
    capabilities: Mapping[Word, Support]
    lag: KindLag
    # The facet tag prefixes the kind's documents may carry.
    facet_prefixes: tuple[str, ...]
    # The kind's own tag prefixes, written by its turn alone.
    kind_tag_prefixes: tuple[str, ...]
    # A document's typed origin locator from its address and metadata; None when the
    # address is not the kind's.
    document_id: Callable[[str, Mapping[str, Any]], Mapping[str, str] | None]
    # When a copy at an address was last confirmed current, from the source's sync
    # state detail; None when the state does not say.
    synced_at: Callable[[Mapping[str, Any], str], datetime | None]
    # The admission rule kinds the kind takes, each with the stage it is checked at, and
    # the hook reading a listed record's item meta; empty for a kind that takes none.
    admission: Mapping[str, Stage] = field(default_factory=dict)
    admission_meta: Callable[[Mapping[str, Any]], ItemMeta] | None = None
    # The upstream id its items key their authors by (`uid:<kind>:<id>`), as a person
    # preview takes it (`github:id:<number>`): no email finds the person's items of the
    # kind, and a name only by labels its turns may carry (`names_authors`), so a source
    # the request gives no such id for is answered `no_author_ids`. '' for a kind whose
    # items the preview matches by email, chat member id or name.
    author_id_form: str = ""
    # Such an id after `<kind>:` as the kind's maps store it, the one form that can match
    # an author: what it starts with (GitHub's `id:`, which no login holds; '' when every
    # id of the kind is one), and what writes the rest, as a request gives it, in that
    # form (a UUID lower-cased and dashed), '' for a value that is no such id. Read only
    # for a kind with an `author_id_form`.
    author_id_prefix: str = ""
    author_id_of: Callable[[str], str] | None = None
    # Whether its items' turns carry their authors' names, so a name given finds them by
    # label; False for a kind whose turns name their authors by id alone (a wiki's blocks,
    # its meeting transcripts' labelled paragraphs aside).
    names_authors: bool = True
    # Given a source's items, how many of the items it syncs key their authors by that id;
    # read only for a kind with an `author_id_form`.
    authors_keyed: Callable[[Sequence[Mapping[str, Any]]], Keyed] = _all_keyed
    # A rule over a source's options as stored after a change, for one that bounds an
    # option by another: what it refuses, else None. None for a kind without one.
    check: Callable[[Mapping[str, Any]], str | None] | None = None
    # The date a search's `since` and `until` compare for the kind's documents when the
    # request names none: `modified`, the last change, or `created`, when the item began
    # at its source (a meeting's start).
    default_date: Literal["modified", "created"] = "modified"
    # The profile rules the kind ships, which a derive applies under each source's own
    # (`source_profile.with_defaults`); None for a kind that ships none.
    default_profile: SourceProfile | None = None
    # What a derive asserts of one of the kind's items past its profile's rules: the links
    # and aliases that take code rather than data, the derive built for a source's profile
    # with the kind's defaults applied. It is built on the event loop before a wave's
    # contributors run, since they read only their input: what the derive reads past it,
    # a setting or a compiled pattern, is read when it is built. None for a kind with none.
    derive_extra: Callable[[SourceProfile], Callable[[DeriveInput], Contribution]] | None = None
    # The migration every live replica runs before a derive applies the field rules,
    # trust entries, extractors and container rule of `default_profile` and runs
    # `derive_extra` (`machines.fleet_at`): two builds that derive one item under other
    # rules would each undo the other's links. 0 for none.
    links_gate: int = 0
    # How its addresses name numbered items, which a tracker binding on Loom's store reads
    # as its items; None for a kind whose item addresses carry no number.
    numbered: NumberedItems | None = None
    # The permission paths it offers a source; None for a kind that states none.
    permission_paths: PermissionPaths | None = None
    # The option whose stored value lifts a source's terms past `ceiling` (the content
    # owner's written permission, `kinds.ceiling_of`); '' for a kind none lifts.
    raised_by: str = ""


@dataclass(frozen=True, slots=True)
class NativeDocument:
    """One upstream item as a kind's reader composes it, before it is written."""

    source_uri: str
    item_id: str  # the upstream id, stored as metadata `ingested_from`
    title: str
    text: str
    link: str
    tags: tuple[str, ...]  # the kind's own tags, each under one of its kind_tag_prefixes
    revision: str  # the listing's revision key, byte for byte
    ingested_format: str
    modified_at: datetime | None
    created_at: datetime | None  # never the epoch
    author: str  # a display name; '' when unknown; never an email
    author_kind: AuthorKind
    status: Status
    item_type: str  # one of the kind's document_item_types
    turn_map: TurnMap | None
    access: AccessList | None  # None: shown to the whole namespace
    counts: Mapping[str, int]  # what the composition left out, by reason
    # The upstream's own facts of the item its write stores, each under a `source_` key: a
    # text, a count, or a list of texts stored as a JSON array.
    metadata: Mapping[str, Any] = field(default_factory=dict)


def capabilities(**held: Support) -> Mapping[Word, Support]:
    """Every capability word, each as `held` names it and `-` otherwise."""
    if unknown := held.keys() - set(CAPABILITY_WORDS):
        raise ValueError(f"not a capability word: {sorted(unknown)[0]}")
    return MappingProxyType({word: held.get(word, "-") for word in CAPABILITY_WORDS})


def by_item_id(key: str) -> Callable[[str, Mapping[str, Any]], Mapping[str, str] | None]:
    """The origin locator of a kind whose address is the store's link: `{key: <the item's
    upstream id>}`, read from metadata `ingested_from`; None without one."""

    def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
        item_id = metadata.get("ingested_from")
        return {key: item_id} if isinstance(item_id, str) and item_id else None

    return document_id


def last_complete(detail: Mapping[str, Any], source_uri: str) -> datetime | None:
    """`synced_at` of a kind without a finer clock: the end of the source's last turn that
    completed with no error (`last_complete_at`), whatever the address."""
    return parse_iso_aware(detail.get("last_complete_at"))


def answer_withheld(stored: Any) -> None:
    """A write-only option's answer: None whatever is stored."""
    return None


def answer_attested(stored: Any) -> bool | None:
    """An attestation's answer: true once one (`{at, sha256}`) is stored, else None. The
    time and the hash stay in the registry and the audit row."""
    return True if isinstance(stored, Mapping) and stored.get("at") else None


def attestation_parser(statement: str) -> Callable[[Any], dict[str, str]]:
    """The parse of a person's attestation of `statement`: true is stored as when it was
    given and the statement's SHA-256, so a later change of the words is told apart;
    ValueError for any other value."""

    def parse(value: Any) -> dict[str, str]:
        if value is not True:
            raise ValueError
        return {"at": utc_now().isoformat(), "sha256": sha256_text(statement)}

    return parse


def parse_bool(value: Any) -> bool:
    """An option's boolean as sent; ValueError for any other value."""
    if type(value) is not bool:
        raise ValueError
    return value


# Who reads the copies of a source's private containers (a chat source's channels, a
# tracker source's teams): each container's current members, or every reader of the
# namespace.
PRIVATE_ACCESS = ("members", "namespace")


def parse_private_access(value: Any) -> dict[str, str]:
    """`{"access": "members" | "namespace"}` as sent; ValueError for any other value."""
    if not isinstance(value, Mapping) or set(value) != {"access"}:
        raise ValueError
    if value["access"] not in PRIVATE_ACCESS:
        raise ValueError
    return {"access": str(value["access"])}


# Whether a source's documents are tagged `author:<name>`: every native kind takes it,
# and while it is unset each document item type follows the kind's default.
AUTHOR_TAGS = OptionSpec(key="author_tags", default=None, parse=parse_bool, expects="true or false")


# The options of observed access, which every kind that offers it lists, each taken and
# answered only by an observed source. The bounds of the listing cadence, in seconds: 15
# minutes to a day.
LISTING_CADENCE_MIN_S: Final = 900  # not a setting: the option's wire bounds
LISTING_CADENCE_MAX_S: Final = 86_400  # not a setting: the option's wire bounds


def _cadence(value: Any) -> int:
    if type(value) is not int or not LISTING_CADENCE_MIN_S <= value <= LISTING_CADENCE_MAX_S:
        raise ValueError
    return value


# How often an observed source lists each presenter's own account, in seconds. Refused
# below the smallest cadence its rate holds for its presenters
# (`observed.smallest_cadence_s`).
LISTING_CADENCE = OptionSpec(
    key="listing_cadence_s",
    default=1_800,
    parse=_cadence,
    expects=f"a whole number of seconds, {LISTING_CADENCE_MIN_S:,} to {LISTING_CADENCE_MAX_S:,}",
    for_access=frozenset({OBSERVED_ACCESS}),
)
# Whether an observed source offers its presenters the opt-in to storing the items only
# they open: while it does not, such an item is held back whatever a presenter chose.
SINGLE_PRESENTER_OFFER = OptionSpec(
    key="single_presenter_offer",
    default=True,
    parse=parse_bool,
    expects="true or false",
    for_access=frozenset({OBSERVED_ACCESS}),
)

__all__ = [
    "AUTHOR_TAGS",
    "CAPABILITY_WORDS",
    "EXPOSURE_ROOTS_MAX",
    "FACET_PREFIXES",
    "AuthorKind",
    "Exposure",
    "ExposureRoot",
    "Keyed",
    "KindLag",
    "KindSpec",
    "LISTING_CADENCE",
    "LISTING_CADENCE_MAX_S",
    "LISTING_CADENCE_MIN_S",
    "ListedItem",
    "NativeDocument",
    "NumberedItems",
    "OptionSpec",
    "PRIVATE_ACCESS",
    "PathName",
    "PathOffer",
    "PermissionPaths",
    "REMOVE",
    "SINGLE_PRESENTER_OFFER",
    "Stage",
    "Status",
    "Support",
    "answer_attested",
    "answer_withheld",
    "attestation_parser",
    "by_item_id",
    "capabilities",
    "exposure_of",
    "last_complete",
    "parse_bool",
    "parse_private_access",
]
