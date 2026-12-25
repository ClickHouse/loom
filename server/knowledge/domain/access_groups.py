"""Access groups on a content shard (docs/architecture/content-shards.md#access-groups).

The namespace's writer interns each distinct (source, access list) as an access group. Its
id is the first 16 bytes of the SHA-256 of (ns_id, source id, the list's stored form less
the time it was read, `stored_form`), so every bucket, process and batch that interns one
list makes one id and one set of member rows, however often the list is read again. The
copy's head keeps that time (`access_checked_at`), which admission puts back
(`copy_list`). Each writer bucket also gives the group a dense 32-bit index from the
bucket's own range, `(bucket % 64) << 26` plus a sequence: the bucket's code rows carry it
and the principals' bitmaps hold it. A shard holds at most 64 consecutive buckets of a
namespace, so two buckets of one slice never share a range.

A group's members are the principals its list names, each the first 16 bytes of the
SHA-256 of a key: an email or a domain as main's keys spell it; an upstream group twice,
with its own source and with the org identity source, so either source of group evidence
the source declares at read time proves it; the list's owner by its spelling, or
`owner_unicode` for one with a non-ASCII character; `anyone`; and main's Unicode buckets for
a list's non-ASCII addresses. A caller carries its own principals the same way. Members only
narrow: every row a list admits passes the join of its members and the caller's
principals, and for a mirrored copy main's `allows` over the copy's list, with main's
evidence, decides.

An ordinary namespace's direct writes and uploads are group 0, and each of its connector
sources interns a namespace-wide group of its own; both have no member rows and pass for
every reader of the namespace. A mirror namespace has none: a mirrored head with no group,
or with an unread list, admits nobody.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, NamedTuple
from uuid import UUID

from server.knowledge.domain.access_list import (
    UNDISCOVERABLE_CLASSES,
    AccessList,
    effective_discoverability,
    from_json,
    key_spelling,
    to_json,
)
from server.knowledge.domain.org_identity import ORG_SOURCE_ID

# The source of direct writes and uploads, and the bitmaps' source of a principal's own row.
NIL_SOURCE: Final = UUID(int=0)
# Group 0: every reader of an ordinary namespace reads its direct writes and uploads.
GROUP_ZERO: Final = bytes(16)
# The bitmap rows' principals that are no reader's: a source's namespace-wide groups, and
# every group a source interned, which withholding subtracts.
PRINCIPAL_NAMESPACE: Final = bytes(16)
PRINCIPAL_ALL: Final = b"\xff" * 16
# A shard holds at most this many consecutive buckets of a namespace (design §3.3), and
# each bucket draws its indexes from a range of its own.
BUCKET_RANGES: Final = 64
INDEXES_PER_BUCKET: Final = 1 << 26
# The stored form a connector source's namespace-wide group is interned under: no list
# stores as it (`to_json` gives '' or a JSON object).
_NAMESPACE_WIDE: Final = "*"


class IndexesExhausted(ValueError):
    """A batch's new groups would pass its writer bucket's indexes. Nothing is interned."""


@dataclass(frozen=True)
class SourceTraits:
    """What a source's registration says about its lists when the writer interns them:
    search and listing show its org-wide and link-shared copies (`discover_org_wide`), and
    its writer classes its lists (`classified`, a worker's)."""

    discover_org_wide: bool = False
    classified: bool = False


class Member(NamedTuple):
    """One principal a group's list names. `fetch_only`: an org-wide or link-shared list's
    row that names no one, which search and listing skip and a fetch by address counts."""

    principal: bytes
    fetch_only: bool = False


@dataclass(frozen=True)
class Group:
    """An access group as the writer inserts it: its id, source and stored list ('' for a
    namespace-wide group), and its members."""

    id: bytes
    source_id: UUID
    access_json: str = ""
    namespace_wide: bool = False
    members: tuple[Member, ...] = ()


class BitmapEntry(NamedTuple):
    """An index one `access_principal_groups` row of a batch holds: under (principal,
    source)."""

    principal: bytes
    source: UUID
    group_index: int


@dataclass(frozen=True)
class Interned:
    """A batch's groups, each once, with the writer bucket's index for each, and the
    bucket's largest index after the batch, which its next batch continues above."""

    groups: tuple[Group, ...]
    indexes: Mapping[bytes, int]
    largest: int | None

    def entries(self) -> list[BitmapEntry]:
        """The bitmap entries the batch writes for its groups (`bitmap_entries`)."""
        return [e for g in self.groups for e in bitmap_entries(g, self.indexes[g.id])]


class MirroredCopy(NamedTuple):
    """A mirrored head the head check passed: its access group, and when its source read
    its list (the head's `access_checked_at`, '' for none)."""

    group: bytes
    checked_at: str = ""


def principal_id(key: str) -> bytes:
    """A principal as `access_members` and the bitmaps hold it."""
    return hashlib.sha256(key.encode()).digest()[:16]


def group_key(source: str, group: str) -> str:
    """The key of upstream group `group` as the memberships of `source` prove it: a group
    name seen in one source never matches another source's."""
    return f"g:{source}:{key_spelling(group)}"


def group_id(ns_id: int, source_id: UUID, form: str) -> bytes:
    """The id of the group of `source_id`'s list stored as `form` in namespace `ns_id`: 128
    bits, so a collision at 10^9 groups of a namespace is below 10^-20."""
    return hashlib.sha256(f"{ns_id}\x1f{source_id}\x1f{form}".encode()).digest()[:16]


def namespace_group(ns_id: int, source_id: UUID) -> Group:
    """The namespace-wide group of `source_id` in ordinary namespace `ns_id`: group 0 for
    direct writes and uploads (`NIL_SOURCE`), else the source's own."""
    gid = GROUP_ZERO if source_id == NIL_SOURCE else group_id(ns_id, source_id, _NAMESPACE_WIDE)
    return Group(gid, source_id, namespace_wide=True)


def stored_form(access: AccessList) -> str:
    """The list a group stores: `to_json` of `access` less `checked_at`, so a list read
    again names the same group (main compares lists so too, `source_worker_turns._entries`).
    The time stays on each copy's head."""
    return to_json(replace(access, checked_at=""))


def copy_list(form: str, checked_at: str) -> str:
    """A copy's list as main stores it: its group's stored `form` with the time its source
    read it, the head's `access_checked_at`. A time with no offset, or one on an unread
    list, gives an unread list, which admits nobody."""
    try:
        return to_json(replace(from_json(form), checked_at=checked_at))
    except ValueError:
        return ""


def list_group(ns_id: int, source_id: UUID, access: AccessList, traits: SourceTraits) -> Group:
    """The group of `source_id`'s list `access` in mirror namespace `ns_id`. An unread list
    is a group with no members, which admits nobody."""
    form = stored_form(access)
    return Group(
        group_id(ns_id, source_id, form),
        source_id,
        form,
        members=members(access, source_id, traits),
    )


def owner_key(subject: str) -> str:
    """The key of a list's owner, or of a person's subject or address that may be one."""
    return f"owner:{key_spelling(subject)}"


def members(access: AccessList, source_id: UUID, traits: SourceTraits) -> tuple[Member, ...]:
    """The principals `access` names, each once. Each group entry is keyed under both
    sources of group evidence, the list's source and the org identity source, since a
    namespace admin may switch the source's `group_evidence` after the list is interned.
    Its domains and `anyone` are fetch only when the list is shared org-wide or by link
    and the source does not show such copies in search and listing (main's
    `discoverable`): only its owner, emails and groups name a reader there."""
    if access.unread:
        return ()
    unnamed = (
        not traits.discover_org_wide
        and effective_discoverability(access, classified=traits.classified)
        in UNDISCOVERABLE_CLASSES
    )
    named = [f"e:{key_spelling(e)}" for e in access.emails]
    named += ["email_unicode"] * any(not e.isascii() for e in access.emails)
    named += [group_key(s, g) for g in access.groups for s in (str(source_id), ORG_SOURCE_ID)]
    if access.owner:
        # main matches the owner to a person in its directory, which may lower-case a
        # non-ASCII spelling otherwise than Python does
        named.append("owner_unicode" if not access.owner.isascii() else owner_key(access.owner))
    other = [f"d:{key_spelling(d)}" for d in access.domains]
    other += ["domain_unicode"] * any(not d.isascii() for d in access.domains)
    other += ["anyone"] * access.anyone
    found = {principal_id(k): Member(principal_id(k), unnamed) for k in other}
    found |= {principal_id(k): Member(principal_id(k)) for k in named}
    return tuple(found[p] for p in sorted(found))


def principals(
    *,
    subject: str = "",
    emails: Iterable[str] = (),
    domains: Iterable[str] = (),
    groups: Iterable[tuple[str, str]] = (),
) -> frozenset[bytes]:
    """A caller's principals: `anyone`; for a person (`subject`), the owner keys of their
    subject and of each address, which are every spelling main's canonical owner names
    them by, and `owner_unicode`; each email and domain with the Unicode bucket of each
    kind it holds, which every list with a non-ASCII entry of that kind holds; and each
    (source, group) whose memberships name the caller."""
    keys = {"anyone"}
    addresses = {key_spelling(e) for e in emails}
    if subject:
        keys |= {owner_key(subject), "owner_unicode"} | {owner_key(e) for e in addresses}
    keys |= {f"e:{e}" for e in addresses} | ({"email_unicode"} if addresses else set())
    names = {key_spelling(d) for d in domains}
    keys |= {f"d:{d}" for d in names} | ({"domain_unicode"} if names else set())
    keys |= {group_key(source, group) for source, group in groups}
    return frozenset(principal_id(k) for k in keys)


def index_range(bucket: int) -> range:
    """The indexes writer bucket `bucket` issues: they depend on its number alone, so a
    split that moves a range of buckets to another shard keeps every index."""
    start = (bucket % BUCKET_RANGES) * INDEXES_PER_BUCKET
    return range(start, start + INDEXES_PER_BUCKET)


def intern(
    groups: Sequence[Group],
    *,
    bucket: int,
    stored: Mapping[bytes, int],
    largest: int | None,
) -> Interned:
    """Every group of `groups` once, with writer bucket `bucket`'s index for it: the one
    `stored` holds for a group the bucket already interned, else the next above `largest`,
    the bucket's largest index (`access_groups.largest_index` read at the lease's take,
    then each batch's `Interned.largest`). Raises IndexesExhausted, interning nothing, when
    the new groups would pass the bucket's range."""
    span = index_range(bucket)
    if largest is not None and largest not in span:
        raise ValueError(f"index {largest} is not of bucket {bucket}")
    unique = list({g.id: g for g in groups}.values())
    fresh = [g.id for g in unique if g.id not in stored]
    start = span.start if largest is None else largest + 1
    if start + len(fresh) > span.stop:
        raise IndexesExhausted(f"bucket {bucket} has no index left for {len(fresh)} groups")
    indexes = {g.id: stored[g.id] for g in unique if g.id in stored}
    indexes |= {gid: start + n for n, gid in enumerate(fresh)}
    return Interned(tuple(unique), indexes, start + len(fresh) - 1 if fresh else largest)


def bitmap_entries(group: Group, index: int) -> list[BitmapEntry]:
    """The bitmap entries a batch writes for `group` at `index`: each member principal
    under source 0, a fetch-only one under the group's source instead, which search counts
    only while the source sets `discover_org_wide`; principal 0 under the group's source
    for a namespace-wide group; and `ALL` under the group's source."""
    if group.namespace_wide:
        found = [BitmapEntry(PRINCIPAL_NAMESPACE, group.source_id, index)]
    else:
        found = [
            BitmapEntry(m.principal, group.source_id if m.fetch_only else NIL_SOURCE, index)
            for m in group.members
        ]
    return [*found, BitmapEntry(PRINCIPAL_ALL, group.source_id, index)]


@dataclass(frozen=True)
class StoredList:
    """A group as `access_groups` stores it: what a mirrored copy's admission reads. Never
    changes once interned."""

    source_id: UUID
    access_json: str
    namespace_wide: bool


@dataclass(frozen=True)
class HeadTerms:
    """What a namespace's head check leaves out, main's withholding on the head's own
    address and tags: the copies of each of `copy_sources` (the source id a copy address
    names), every copy address (`copies`, stamps unread), each head carrying one of `tags`,
    and every head with a `source:` tag (`any_source_tag`, withhold cards unread)."""

    copy_sources: frozenset[str] = frozenset()
    copies: bool = False
    tags: frozenset[str] = frozenset()
    any_source_tag: bool = False


@dataclass(frozen=True)
class AccessScope:
    """What one request's statements check access by: the caller's principals, never its
    groups; each namespace asked, less those its audience cut, with its head terms, by
    ns_id; and of those the ordinary namespaces, whose namespace-wide groups pass. A mirror
    namespace's rows pass only through a group that names a principal."""

    principals: frozenset[bytes]
    terms: Mapping[int, HeadTerms] = field(default_factory=dict)
    ordinary: frozenset[int] = frozenset()

    def withheld_sources(self, ns_id: int) -> frozenset[UUID]:
        """The `source` keys of the `ALL` rows the vector leg subtracts in `ns_id`: the
        sources whose copies the head terms leave out. Subtracting them only saves reads,
        since the terms decide."""
        terms = self.terms.get(ns_id)
        return frozenset(UUID(s) for s in (terms.copy_sources if terms else ()) if _is_uuid(s))


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


__all__ = [
    "BUCKET_RANGES",
    "GROUP_ZERO",
    "INDEXES_PER_BUCKET",
    "NIL_SOURCE",
    "PRINCIPAL_ALL",
    "PRINCIPAL_NAMESPACE",
    "AccessScope",
    "BitmapEntry",
    "Group",
    "HeadTerms",
    "IndexesExhausted",
    "Interned",
    "Member",
    "MirroredCopy",
    "SourceTraits",
    "StoredList",
    "bitmap_entries",
    "copy_list",
    "group_id",
    "group_key",
    "index_range",
    "intern",
    "list_group",
    "members",
    "namespace_group",
    "owner_key",
    "principal_id",
    "principals",
    "stored_form",
]
