"""Where Loom stands on a link or a stored address (`knowledge.source.locate`): the
documents an entry may name, read from the entry and the namespace's sources alone, and
the state each answers. Pure: no I/O (docs/architecture/document-sources.md, Check a link).

A web link names the documents its kind's native link forms read: a page or file store's
forms (`source_links.document_addresses`), a code host's issue or pull request
(`github.link_addresses`), and a chat message link's thread and day addresses in each
workspace a chat source reads, with its channel's prefix, under which a listing records a
channel it did not read. Each source of the kind that keeps a copy per source
(`SourceForms.suffixed`) gets the forms as it stores them (`mirror_uri`); the plain forms
stay, owned by no one source, for a kind with any other source or none. A link a source's
approved link pattern reads names that source's copy of the id the pattern takes from it
(`source_contract.link_id`). A call about one source reads that source's forms and
pattern alone, so a link of a kind it does not read names nothing of it. Any other entry
is a stored address, owned by the source whose address form it is; in a call about one
source, an address in another source's form (its copy address, or a copy stored under its
suffix) is that source's. The documents whose stored `source_link` equals the link are
found by the store, not here.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, cast

from server.knowledge.domain import slack, source_fields, source_links
from server.knowledge.domain.assigned_source import assigned_uri, copy_source_id
from server.knowledge.domain.kinds import github
from server.knowledge.domain.source_contract import ClockName, link_id
from server.knowledge.domain.source_unread import Reason
from server.knowledge.domain.sources import mirror_uri, mirror_uri_suffix

LocateState = Literal["indexed", "excluded", "retired", "pending", "withheld", "not_seen"]
# The state a listing's unread reason answers; the reason itself says why.
LOCATE_STATE: Final[Mapping[Reason, LocateState]] = MappingProxyType(
    {
        "excluded": "excluded",
        "ignored_label": "excluded",
        "creator_excluded": "excluded",
        "shared_channel": "excluded",
        "pending_notice": "pending",
        "acl_stale": "withheld",
        "not_member": "not_seen",
        "over_cap": "not_seen",
        "too_large": "not_seen",
        "over_budget": "not_seen",
    }
)


def unread_state(reason: str) -> LocateState:
    """The state a listing's unread `reason` answers; `not_seen` for a reason this build
    does not know."""
    return LOCATE_STATE.get(cast(Reason, reason), "not_seen")


# The reason of a match no head, listing row or keep-out entry places.
NOT_LISTED: Final = "not_listed"
# The rule id of a match its source's exclusion list keeps out.
EXCLUDE_LIST_RULE: Final = "exclude_list"
# The reason of a live document reads leave out while its source's deletion clock is past
# its bound: the clock's name.
DELETION_CLOCK: Final[ClockName] = "deletion"

LOCATE_MAX_ENTRIES: Final = 20  # not a setting: bounds one call's point reads
ENTRY_MAX_CHARS: Final = 2048  # not a setting: a link longer than this names nothing
MATCHES_MAX: Final = 16  # not a setting: distinct addresses one entry answers
CHECK_BATCH: Final = 64  # not a setting: mirror rows one access check takes, as mirror search
UNRECOGNISED_WORDS: Final = (
    "link not recognised: no link form or link pattern here reads it, and no document "
    "stores it as its link; give the document's address, from a person erasure's receipt "
    "or its copy filed with the request, or add a link pattern to the source's spec"
)
# What an entry answers when a call about one source dropped every document it names as
# another source's.
OTHER_SOURCE_WORDS: Final = (
    "not this source's: every document this names belongs to another source of the "
    "namespace; ask without a source to see where it stands"
)
# What an entry answers when a call about one source found nothing: no other source's
# documents were read, so whether one names it is not said.
NOT_IN_SOURCE_WORDS: Final = (
    "not found in this source: no link form or link pattern of this source reads it, and "
    "none of its documents stores it as its link; ask without a source to see where it "
    "stands in the namespace"
)


@dataclass(frozen=True, slots=True)
class SourceForms:
    """What `resolve` reads of one active source of the namespace."""

    source_id: str
    name: str
    kind: str
    # A chat source's workspaces.
    team_ids: tuple[str, ...] = ()
    # It stores each copy at `mirror_uri(address, source_id)`.
    suffixed: bool = False
    # The link pattern of the spec it runs, once that spec's fixture check of it passed
    # (`conformance.link_pattern_for`); '' for none.
    pattern: str = ""
    # It runs a spec, which may declare a link pattern: a source assigned to a worker
    # subject.
    spec: bool = False


@dataclass(frozen=True, slots=True)
class Placed:
    """One document a link form, a link pattern or an address names: `addresses` are its
    lookup forms, most specific first; `source_id` is '' for a kind's plain forms, which no
    one source owns."""

    source_id: str
    addresses: tuple[str, ...]
    kind: str = ""


@dataclass(frozen=True, slots=True)
class Resolution:
    """An entry resolved: `link` is its web link as a document stores it ('' for an
    address or a link no document may store), `placed` the documents its forms name, and
    `kinds_not_reading` the native kind whose host the link is on when that kind's forms
    name nothing."""

    link: str
    placed: tuple[Placed, ...]
    kinds_not_reading: tuple[str, ...]
    # In a call about one source: an address in another source's form, which names
    # nothing of this one.
    other_source: bool = False


def resolve(
    entry: str,
    sources: Sequence[SourceForms],
    *,
    narrowed: bool = False,
    others: Collection[str] = (),
) -> Resolution:
    """`entry` resolved against `sources`, with no I/O: the namespace's, or for a call about
    one source (`narrowed`) that source alone, which places no other kind's plain forms and
    says nothing of that kind. Anything but a web link (`source_links.web_link`) is read as
    a stored address; one none of `sources` owns that names one of `others`, the ids of
    the namespace's other sources in such a call, is theirs (`other_source`)."""
    link = source_links.web_link(entry)
    if not link:
        stored = _address(entry, sources)
        if not stored.source_id and _names_source(entry, others):
            return Resolution("", (), (), other_source=True)
        return Resolution("", (stored,), ())
    kind = source_links.link_kind(link)
    of_kind = [s for s in sources if s.kind == kind]
    reads = bool(kind) and (bool(of_kind) or not narrowed)
    native = tuple(dict.fromkeys(_native(link, kind, of_kind))) if reads else ()
    return Resolution(
        link=source_fields.stored_link(link) or "",
        placed=native + tuple(_patterned(link, sources)),
        kinds_not_reading=(kind,) if reads and not native else (),
    )


def sources_without_pattern(sources: Sequence[SourceForms]) -> tuple[str, ...]:
    """The names of `sources` that run a spec and read no link pattern from it, sorted: a
    spec that declares none, or one whose fixture check of it has not passed."""
    return tuple(sorted(s.name for s in sources if s.spec and not s.pattern))


def _native(link: str, kind: str, sources: Sequence[SourceForms]) -> Iterator[Placed]:
    if kind == "slack":
        yield from _chat(link, sources)
    elif kind == github.SPEC.kind:
        yield from _stored_as(github.link_addresses(link), kind, sources)
    else:
        yield from _stored_as(tuple(source_links.document_addresses(link)), kind, sources)


def _patterned(link: str, sources: Sequence[SourceForms]) -> Iterator[Placed]:
    """The copy each source whose approved link pattern reads `link` keeps of the id the
    pattern takes from it (`source_contract.link_id`), at the address it stores that copy
    at: `assigned_source.copy_uri`'s, with its suffix for a source that keeps its copies in
    the mirror."""
    for src in sources:
        if src.pattern and (document_id := link_id(src.pattern, link)) is not None:
            uri = assigned_uri(src.source_id, document_id)
            yield Placed(
                src.source_id, (mirror_uri(uri, src.source_id) if src.suffixed else uri,), src.kind
            )


def _chat(link: str, sources: Sequence[SourceForms]) -> Iterator[Placed]:
    """A chat link's documents in each workspace a chat source reads: a message's thread
    and day, then its channel's prefix, which names no document and stays plain."""
    parsed = slack.parse_link(link)
    if isinstance(parsed, str):
        return
    for src in sources:
        for team in src.team_ids:
            if parsed.team_id and parsed.team_id != team:
                continue
            documents = source_links.slack_link_addresses(link, team)
            channel = (slack.channel_prefix(team, parsed.channel_id),)
            yield from _stored_as(documents, "slack", [src], tail=channel)


def _stored_as(
    forms: tuple[str, ...], kind: str, sources: Sequence[SourceForms], tail: tuple[str, ...] = ()
) -> Iterator[Placed]:
    """`forms` as each of `sources` stores them: a suffixed source's own, and the plain
    forms once for any other source or for none."""
    plain = not sources
    for src in sources:
        if src.suffixed:
            own = tuple(mirror_uri(f, src.source_id) for f in forms)
            yield Placed(src.source_id, own + tail, kind)
        else:
            plain = True
    if plain and forms + tail:
        yield Placed("", forms + tail, kind)


def _address(entry: str, sources: Sequence[SourceForms]) -> Placed:
    """A stored address, owned by the one source whose address form it is: a worker
    source's copy address, a suffixed source's copy, or a chat address of the one chat
    source reading its workspace."""
    owners = list(_owners(entry, sources))
    owner = owners[0] if len(owners) == 1 else None
    if owner is not None:
        return Placed(owner.source_id, (entry,), owner.kind)
    return Placed("", (entry,), "slack" if slack.parse_address(entry) else "")


def _names_source(entry: str, source_ids: Collection[str]) -> bool:
    """Whether the address `entry` names one of `source_ids`: a worker copy's address, or a
    copy stored under a source's suffix (the text after its last `#`)."""
    _, mark, suffix = entry.rpartition("#")
    return copy_source_id(entry) in source_ids or (bool(mark) and suffix in source_ids)


def _owners(entry: str, sources: Sequence[SourceForms]) -> Iterator[SourceForms]:
    if sid := copy_source_id(entry):
        yield from (s for s in sources if s.source_id == sid)
        return
    suffixed = [s for s in sources if s.suffixed and entry.endswith(mirror_uri_suffix(s.source_id))]
    if suffixed:
        yield from suffixed
        return
    if (chat := slack.parse_address(entry)) is not None:
        yield from (s for s in sources if s.kind == "slack" and chat.team_id in s.team_ids)
