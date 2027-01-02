"""Explicit checked mirror legs; ordinary stores do not widen their reads.

A copy past its source's recheck age is asked of its source before any read serves it
(`ReadPlan.confirm`), and an item another source holds is then served from that copy, so
search, fetch and listing agree. A bot's read under a group audience reads only the
sources that bind the bot to that audience, each copy admitted for every person its
bindings name (`audience_admission`), never for one reader."""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from server.auth import audience_label, reach
from server.auth.aliases import canonical_subject
from server.auth.answer_tokens import is_answer_token
from server.auth.authz import check_authorized
from server.auth.context import current_auth
from server.auth.fail_closed import keeping_unverified
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import (
    BotReader,
    ReaderIdentity,
    bot_reader,
    live_accounts_subject,
    persons_among,
    reader_in,
    reader_subject,
    resolve_reader,
)
from server.auth.sessions import is_primary_session
from server.core import per_item_scope, pg, request_work
from server.core.ch import decision_reads, query_tag, sequential_reads
from server.core.diagnostics import private_work
from server.core.fresh import RecheckOutcome
from server.core.naming import is_mirror_name, is_reserved_name
from server.core.principals import SERVICE_ACCOUNT
from server.identity.app import per_item_limits
from server.knowledge.app import coverage_tally, permission_recheck
from server.knowledge.domain import access_list, group_cap, observed, permission_feeds
from server.knowledge.domain.access_list import (
    UNREAD,
    AccessList,
    allows,
    candidate_keys,
    from_json,
)
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_bound_s,
    decode_assigned_source,
)
from server.knowledge.domain.document_access import fresh, source_id
from server.knowledge.domain.org_identity import (
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
    as_declared,
    evidence_routes,
)
from server.knowledge.domain.permission_feeds import FeedRow, declares_feed
from server.knowledge.domain.serving import Serving, serves_copy
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    OBSERVED_ACCESS,
    GroupEvidence,
    KnowledgeSource,
    group_evidence_value,
    is_assigned,
    is_worker_source,
    json_object,
    mapped_groups,
    mapped_users,
    source_id_tag,
    stored_reads_as,
)
from server.knowledge.store import documents
from server.knowledge.store import mirrors as mirrors_repo
from server.knowledge.store import org_identity as org_store
from server.knowledge.store import permission_feeds as feed_store
from server.knowledge.store import presenters as presenter_store
from server.knowledge.store import source_access as store
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.audience_admission import AudienceRead, Bound, ListKey


def now() -> datetime:
    return datetime.now(UTC)


def listing_counts(listing: Mapping[str, Any], generation: str | None) -> bool:
    """Whether a source's listing counts for its copies: a crawl's (`generation`, its
    current one) only of that generation, any other source's always."""
    return generation is None or listing.get("crawl_generation") == generation


def copy_bound(src: KnowledgeSource) -> int:
    """The seconds a copy of `src`, a source assigned to a worker subject, stays current
    after its own list's `checked_at`. AssignedSourceRefused for a registration that does
    not decode."""
    config, _items = decode_assigned_source(src)
    return assigned_bound_s(config)


def copy_current(
    access: AccessList, *, listing_started: datetime | None, bound_s: int | None, at: datetime
) -> bool:
    """Whether a copy's evidence is within its source's bound at `at`: a copy of a source
    assigned to a worker subject (`bound_s`) while its own list was read within that
    bound, any other while its source's counted listing started within the permission
    bound."""
    if bound_s is not None:
        return access_list.fresh(access, bound_s=bound_s, now=at)
    return fresh(listing_started, at, settings.knowledge_source_acl_stale_seconds)


async def evidence_rows(
    org: str, pairs: Sequence[tuple[str, str]]
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], store.ReadHead]]:
    """The stored rows a copy's access evidence is read from, for its `(namespace,
    source_uri)`: each head's row under the Postgres authority, with the heads, and each
    copy's newest row otherwise, with no heads."""
    if pg.enabled():
        heads = await store.heads(org, list(pairs))
        return [h.row for h in heads.values()], heads
    return await store.metadata(org, list(pairs)), {}


# One access list of a mirrored source's copies: (mirror, source id, the stored list).
AccessSet = tuple[str, str, str]


@dataclass(frozen=True)
class RecheckAge:
    """A source's recheck age, with the kind and connected owner that decide whether a
    live recheck can answer."""

    seconds: int
    kind: str
    owner: str | None = None  # None for a shared source, which answers every reader


@dataclass(frozen=True)
class Mapped:
    """Who a bot reads a source's copies as: the principals the source's `reads_as` maps
    the bot's labels to, its users by email and its groups by name."""

    emails: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()

    def without(self, persons: frozenset[str]) -> Mapped:
        """These principals but the users whose email is one of `persons`."""
        return replace(self, emails=self.emails - persons) if self.emails & persons else self


NO_MAPPING: Final = Mapped()


def principals_mapped(mapping: Mapping[str, Sequence[str]], labels: Sequence[str]) -> Mapped:
    """What a source's `reads_as` `mapping` maps `labels` to, the union over the labels;
    NO_MAPPING when it maps none of them."""
    picked = {label: mapping.get(label, ()) for label in labels}
    return Mapped(mapped_users(picked), mapped_groups(picked))


def row_principals(row: dict[str, Any], labels: Sequence[str]) -> Mapped:
    """What an `active_sources` row read with its options maps `labels` to
    (`principals_mapped`); NO_MAPPING too for a row whose mapping does not read."""
    mapping = stored_reads_as(json_object(str(row.get("options_json") or ""))) or {}
    return principals_mapped(mapping, labels)


@dataclass(frozen=True)
class Admitted:
    namespace: str
    candidate: dict[str, Any]
    document: dict[str, Any]
    access: AccessList = UNREAD
    canonical_owner: str = ""
    groups: tuple[tuple[str, datetime], ...] = ()
    reader_emails: frozenset[str] = frozenset()
    serving: Serving | None = None
    # Whether the presenter set an observed copy's list names holds the reader, as read
    # for the plan's reader (`ReadPlan._named_sets`); False for any other copy.
    presented: bool = False


@dataclass(frozen=True)
class AccessEvidence:
    namespace: str
    source_id: str
    access: AccessList
    canonical_owner: str
    groups: tuple[tuple[str, datetime], ...]
    reader_emails: frozenset[str]
    presented: bool = False

    @classmethod
    def from_admitted(cls, item: Admitted) -> AccessEvidence:
        doc = item.document
        return cls(
            doc["namespace"],
            source_id(doc["source_uri"], doc["tags"]),
            item.access,
            item.canonical_owner,
            item.groups,
            item.reader_emails,
            item.presented,
        )


@dataclass(frozen=True)
class ObservedSource:
    """An observed source a plan binds: its collection, name and kind, which a caller who
    could present to it and does not is told to connect (`ReadPlan.unpresented`)."""

    namespace: str
    name: str
    kind: str


@dataclass
class ReadPlan:
    org: str
    # The (mirror, source id) of each source a listing names, that a worker assigned
    # mirrored uploads to, or that is observed and the reader presents to with a fresh
    # listing (`observed`), to its namespace; when that listing started.
    sources: dict[tuple[str, str], str] = field(default_factory=dict)
    listing_starts: dict[tuple[str, str], datetime] = field(default_factory=dict)
    # The (mirror, source id) of each source assigned to a worker subject the plan admits,
    # to the seconds a copy's list is trusted after its `checked_at`: each copy is judged
    # by its own list's age, and no listing is read.
    document_bounds: dict[tuple[str, str], int] = field(default_factory=dict)
    # Of those, the sources whose identity stream is on. Only that stream writes an
    # assigned source's memberships: any other assigned source's groups admit nobody,
    # and none of its memberships is read.
    identity_streams: frozenset[tuple[str, str]] = frozenset()
    # The (mirror, source id) of each source in a content namespace whose kind keeps its
    # permission evidence in a feed (`permission_feeds.declares_feed`), to its feed row
    # (None for none), read uncached beside the listings: its copies are judged by that row
    # alone (`feed_holds`), and no listing is read for it.
    feeds: dict[tuple[str, str], FeedRow | None] = field(default_factory=dict)
    # The (mirror, source id) of each bound source that declares `group_evidence: org`,
    # whose group entries read the org identity source's memberships instead of its own.
    org_evidence: dict[tuple[str, str], GroupEvidence] = field(default_factory=dict)
    reader: ReaderIdentity | None = None
    # A bot reading on its own token, which reads as no person (`reader` is None): a copy
    # whose list names a principal its labels are mapped to on the copy's source is read
    # as that principal. `mappings` holds those principals by (mirror, source id), for the
    # sources that map any.
    bot: BotReader | None = None
    mappings: dict[tuple[str, str], Mapped] = field(default_factory=dict)
    # For a read that counts the copies a stale list holds back (`acl_stale`): a group
    # read past the bound is kept with its time, and a source whose listing is past it
    # goes to `stale_sources`. `current` refuses their copies, and the reader is told of
    # those its access list admits. Off, both are left out when read.
    keeps_stale: bool = False
    # Under `keeps_stale`, the sources whose listing is past the bound, as `sources`: for an
    # observed source, the reader's own last complete listing (`_presenter_fresh`). Out
    # of the discovery scope: their copies are served to no one, and `count_stale`
    # counts them from one bounded read beside each discovery statement.
    stale_sources: dict[tuple[str, str], str] = field(default_factory=dict)
    # For a read that counts what the request's per-item scope leaves out (`prepare`'s
    # `counts_left_out`): when the scope serves no item, the sources the plan would serve,
    # as `sources`; under a scope a collection limit clamps, the sources of each
    # collection whose limit refuses the caller (`_clamp`). Out of the discovery scope:
    # their copies are served to no one, and `source_search.count_left_out` counts those
    # the reader's access admits (`check_left_out`) as a search that served them would
    # gather them.
    left_out_sources: dict[tuple[str, str], str] = field(default_factory=dict)
    # Prepared for a read that counts what the request's per-item scope leaves out
    # (`prepare`'s `counts_left_out`): only its reads mark the request counted (`counting`).
    counts_left_out: bool = False
    # The (mirror, source id) of each bound source that sets `discover_org_wide`, whose
    # admitted copies search and listing show whatever their class (`discoverable`).
    opted_in: frozenset[tuple[str, str]] = frozenset()
    # The (mirror, source id) of each bound source whose writer classes its lists, a
    # worker's: an `anyone` entry stored with no class is read as shared by link.
    classified: frozenset[tuple[str, str]] = frozenset()
    # The recheck age of each bound or left-out source that sets one, by (mirror, source id):
    # `confirm` asks a served copy's source live, and a count's `past_age` admits no copy
    # past it.
    recheck_ages: dict[tuple[str, str], RecheckAge] = field(default_factory=dict)
    # Each observed source the plan binds, by (mirror, source id), whether or not the
    # reader presents to it. Its copies' lists name a presenter set, which admits the
    # reader only while the set names them and their own presenter row on the source is
    # presenting with a complete listing within the bound (`_presents`); only those
    # sources join `sources`.
    observed: dict[tuple[str, str], ObservedSource] = field(default_factory=dict)
    # For a bot's read under a group audience (`audience_admission.audience_read`), the
    # bindings of each source the plan reads, by (mirror, source id): it reads as no
    # reader, and a copy is admitted only while its source's bindings hold and its list
    # admits every person they name (`audience_admission.admit`). None for any other read.
    admission: dict[tuple[str, str], Bound] | None = None
    # What `audience_admission.admit` answered of each list the plan judged, and the
    # people resolved for them: the accountable people when the plan is bound, whose
    # coarse keys find every copy it may admit (`discovery_keys`), then those it judged.
    audience_lists: dict[ListKey, bool] = field(default_factory=dict, repr=False)
    audience_identities: dict[str, ReaderIdentity | None] = field(default_factory=dict, repr=False)
    marked: bool = False
    unread: bool = False
    failed: bool = False
    _bindings: tuple[tuple[str, str, str], ...] = field(default=(), repr=False)
    _reader_subject: str = field(default="", repr=False)
    discovery_reader: ReaderIdentity | None = field(default=None, repr=False)
    _checking: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _auth: AuthInfo | None = field(default=None, repr=False)
    _scope_frozen: bool = field(default=False, repr=False)
    # Prepared for a read at once (`prepare`'s `read_at_once`): the first refresh would read
    # again what `prepare` just read, so it reads nothing.
    _just_prepared: bool = field(default=False, repr=False)
    _connected_pins: dict[tuple[str, str], KnowledgeSource] = field(
        default_factory=dict, repr=False
    )

    _crawl_pins: dict[tuple[str, str], KnowledgeSource] = field(default_factory=dict, repr=False)
    _worker_pins: dict[tuple[str, str], KnowledgeSource] = field(default_factory=dict, repr=False)
    _assigned_pins: dict[tuple[str, str], KnowledgeSource] = field(default_factory=dict, repr=False)
    # The reader's own sign-in subject for its worker rows, read once by `prepare` and once
    # by each `check` batch's plan; "" when the reader has none, so it owns no worker source.
    _own_subject: str | None = field(default=None, repr=False)
    # The creator a personal agent token with `live_accounts` reads connected accounts
    # live as, read once for the copies past their recheck age; "" when it reads none.
    # Any other reader reads them as `_own_subject`.
    _reading_subject: str | None = field(default=None, repr=False)
    # A leak probe's synthetic reader (`probe_plan`): `_prepare` takes it in place of the
    # directory's answer, and `_refresh_scope` keeps it, so every `check` reads as it.
    # None for every plan `prepare` builds.
    _fixed_reader: ReaderIdentity | None = field(default=None, repr=False)
    # What each copy's source answered `confirm`, by the copy's address: a later check of
    # the same request reads no row and asks no source for it again.
    _rechecks: dict[coverage_tally.Address, RecheckOutcome] = field(
        default_factory=dict, repr=False
    )
    # How long the plan's asks have waited so far: together they wait at most
    # `knowledge_live_search_timeout_s` (`confirm`).
    _asked_s: float = field(default=0.0, repr=False)
    # The reader's own presenter row on each observed source the plan binds, by source id,
    # read once a request (`_presenter_rows`); None until read.
    _presenting: dict[str, presenter_store.PresenterRow] | None = field(default=None, repr=False)

    @property
    def discovery_sources(self) -> dict[tuple[str, str], str]:
        """The request's fixed discovery scope, unaffected by conditional checks."""
        return {(mirror, source): original for mirror, source, original in self._bindings}

    @property
    def searched_sources(self) -> dict[tuple[str, str], str]:
        """The sources whose mirror the request reads: the discovery scope, and the
        sources whose copies it counts for a stale listing (`stale_sources`)."""
        return self.discovery_sources | self.stale_sources

    def discovery_keys(self) -> list[str]:
        """The coarse `access_keys` a discovery statement keeps: those the reader's
        identity matches (`candidate_keys`); for a bot reading through mappings,
        `anyone`, any list with a group when a source maps a group, and each mapped email
        with the Unicode bucket; under a bound group audience, those of each accountable
        person of a source whose bindings hold, whom every copy it admits admits; else
        `anyone` alone. The strict check per source still decides, so an email one source
        maps never admits a copy of another."""
        if self.admission is not None:
            return self._audience_keys()
        reader = self.discovery_reader
        if reader is not None or not self.mappings:
            return candidate_keys(
                subject=reader.subject if reader else "",
                emails=reader.emails if reader else frozenset(),
                domains=reader.domains if reader else frozenset(),
            )
        keys = ["anyone"]
        if any(m.groups for m in self.mappings.values()):
            keys.append("group")
        emails = sorted({e for m in self.mappings.values() for e in m.emails})
        return keys + (["email_unicode", *("e:" + e for e in emails)] if emails else [])

    def _audience_keys(self) -> list[str]:
        """`discovery_keys` under a bound group audience: `audience_admission.admit`
        serves a copy only when its list admits each accountable person of its source, so
        the keys their identities match (`candidate_keys`, resolved when the plan was
        bound) find every copy it may serve."""
        keys = dict.fromkeys(["anyone"])
        people = {
            p for b in (self.admission or {}).values() if b.code is None for p in b.accountable
        }
        for person in sorted(people):
            if (r := self.audience_identities.get(person)) is not None:
                found = candidate_keys(subject=r.subject, emails=r.emails, domains=r.domains)
                keys.update(dict.fromkeys(found))
        return list(keys)

    def discovery_tags(self) -> list[str]:
        """The copy tags a discovery statement keeps beside `discovery_keys`: those of the
        observed sources whose copies the plan reads or counts, which a source joins only
        for a reader who presents to it. An observed copy's list stores no key, so the
        strict check (`_presents`) alone decides each of their copies."""
        read = (*self.searched_sources, *self.left_out_sources)
        return sorted({source_id_tag(key[1]) for key in read if key in self.observed})

    def unpresented(self) -> list[ObservedSource]:
        """The observed sources the plan binds that the caller is told to connect to and
        present to read: none unless the plan read its sources and the caller is a person
        who could present in the plan's org (`could_present`); then each whose presenter
        row of theirs is not presenting or waiting. Never an item or a count of a source's
        items."""
        if not self.marked or self.unread or self.failed or not could_present(self._auth, self.org):
            return []
        rows = self._presenting or {}
        return [
            src
            for (_mirror, sid), src in sorted(self.observed.items())
            if not ((row := rows.get(sid)) and observed.joined(row.state))
        ]

    def serves(self, namespace: str, source: str) -> bool:
        """Whether the plan holds a current listing for the source registered on
        `namespace`: the namespace a caller names, never its mirror."""
        return any(
            held == source and original == namespace
            for (_mirror, held), original in self.sources.items()
        )

    def listing_current(self, namespace: str, source: str, *, at: datetime | None = None) -> bool:
        if (namespace, source) in self.document_bounds:
            return True  # each copy's own list is judged (`current_evidence`)
        if (namespace, source) in self.feeds:
            return self.feed_holds(namespace, source, at=at)
        if (namespace, source) in self.observed:
            return self._presenter_fresh(source, at or now())  # the reader's own listing
        return fresh(
            self.listing_starts.get((namespace, source)),
            at or now(),
            settings.knowledge_source_acl_stale_seconds,
        )

    def feed_holds(self, namespace: str, source: str, *, at: datetime | None = None) -> bool:
        """Whether the feed row of the feed source registered as (`namespace`, `source`)
        holds its permission evidence at `at` (now by default, `permission_feeds.holds`);
        False with no row."""
        row = self.feeds.get((namespace, source))
        if row is None:
            return False
        bound = int(settings.knowledge_source_acl_stale_seconds)
        max_age = int(settings.knowledge_source_feed_listing_max_age_seconds)
        return permission_feeds.holds(row, at or now(), bound_s=bound, max_age_s=max_age)

    def current(self, item: Admitted) -> bool:
        """Recheck retained time bounds without discarding independent permission arms."""
        return self.current_evidence(AccessEvidence.from_admitted(item))

    def current_evidence(self, item: AccessEvidence, *, at: datetime | None = None) -> bool:
        """Evaluate retained permission evidence against the latest shared reader view, as
        of `at` (now by default). A copy a worker uploaded is current while its own list
        was read within its source's bound."""
        at = at or now()
        key = (item.namespace, item.source_id)
        if key in self.feeds:
            if not self.feed_holds(*key, at=at):
                return False
        # An observed copy is current while the reader's own listing is (`_presents`).
        elif key not in self.observed and not copy_current(
            item.access,
            listing_started=self.listing_starts.get(key),
            bound_s=self.document_bounds.get(key),
            at=at,
        ):
            return False
        return self._admits(item, at=at)

    def discoverable(self, item: Admitted) -> bool:
        """Whether search and listing may show `item`, a copy `check` admitted
        (`access_list.discoverable`): unless its source opts in, an org-wide or link-shared
        copy is shown only to a reader its list names by owner, email or group. A fetch by
        address does not ask, so it serves the copy to every reader the list admits."""
        return self._discoverable(AccessEvidence.from_admitted(item), at=now())

    def _discoverable(self, item: AccessEvidence, *, at: datetime | None) -> bool:
        """`discoverable` of a copy's evidence, counting the groups read within the bound
        at `at`, or every group read with `at` None, as `_admits` does."""
        key = (item.namespace, item.source_id)
        return access_list.discoverable(
            item.access,
            opted_in=key in self.opted_in,
            classified=key in self.classified,
            admits=lambda named: self._admits(replace(item, access=named), at=at),
        )

    def stale_counted(self, item: Admitted) -> bool:
        """Whether a copy `current` refuses is counted withheld for a stale list
        (`acl_stale`): its list admits the reader with no time bound, its listing and its
        group reads taken as current however old, and search and listing would show it
        (`discoverable`), so a count discloses no copy the reader cannot read and none
        that search leaves out."""
        evidence = AccessEvidence.from_admitted(item)
        return self._admits(evidence, at=None) and self._discoverable(evidence, at=None)

    def trusts_memberships(self, key: tuple[str, str]) -> bool:
        """Whether the memberships of the source `key` (mirror, source id) count: an
        assigned source's only while its identity stream or the org's evidence writes
        them, any other's always."""
        return (
            key not in self.document_bounds
            or key in self.identity_streams
            or key in self.org_evidence
        )

    def group_bound_s(self, key: tuple[str, str]) -> int:
        """Seconds a membership of the source `key` (mirror, source id) is trusted after it
        was read: an assigned source's own bound, any other's the deployment's."""
        return self.document_bounds.get(key) or int(settings.knowledge_source_acl_stale_seconds)

    def _admits(self, item: AccessEvidence, *, at: datetime | None) -> bool:
        """Whether `item`'s access list admits the reader, counting the groups read
        within its source's bound at `at`, or every group read with `at` None. A bot
        reading through its mappings is admitted as the principals its copy's source maps
        it to: never as the list's owner, a domain or a group its source does not map. A
        copy of an observed source is admitted only by its presenter set (`_presents`). Under
        a bound group audience every copy is admitted for the people its source's bindings
        name (`_audience_admits`)."""
        if self.admission is not None:
            return self._audience_admits(item, at=at)
        if (item.namespace, item.source_id) in self.observed or item.access.presenters:
            return self._presents(item, at=at)
        reader = self.reader
        bound = self.group_bound_s((item.namespace, item.source_id))
        bot, mapping = self.bot, self.mappings.get((item.namespace, item.source_id))
        if reader is None and bot is not None and mapping is not None:
            return allows(
                item.access,
                subject=bot.subject,
                emails=mapping.emails,
                groups=frozenset(
                    name
                    for name, read_at in item.groups
                    if name in mapping.groups and (at is None or fresh(read_at, at, bound))
                ),
            )
        return allows(
            item.access,
            subject=reader.subject if reader else "",
            canonical_owner=item.canonical_owner,
            emails=reader.emails if reader else frozenset(),
            domains=reader.domains if reader else frozenset(),
            groups=frozenset(
                name
                for name, read_at in item.groups
                if reader
                and item.reader_emails == reader.emails
                and (at is None or fresh(read_at, at, bound))
            ),
        )

    def _audience_admits(self, item: AccessEvidence, *, at: datetime | None) -> bool:
        """Whether a copy read under a bound group audience is admitted at `at`: its
        source's bindings hold then (`Bound.current`) and its list admits every person
        they name, as `audience_admission.admit` judged it. Never with `at` None: no copy
        is counted for an audience whatever the age of its evidence."""
        key = (item.namespace, item.source_id)
        bound = (self.admission or {}).get(key)
        return (
            at is not None
            and bound is not None
            and bound.current(at)
            and self.audience_lists.get((*key, item.access), False)
        )

    async def _admit(self, evidence: Iterable[AccessEvidence]) -> None:
        """Judge the lists of `evidence` under the plan's bound group audience
        (`audience_admission.admit`), each list once a plan."""
        from server.knowledge.app import audience_admission

        self.audience_lists.update(await audience_admission.admit(self, evidence))

    def _note_admitted(self, items: Sequence[Admitted]) -> None:
        """Note each copy admitted under a bound group audience with the digest of its
        group's member set, which the copy's read receipt records, and for a caller that
        checks the reply's labels (`audience_label.watch_admitted_items`)."""
        from server.memory.app import read_receipts

        for item in items:
            evidence = AccessEvidence.from_admitted(item)
            bound = (self.admission or {}).get((evidence.namespace, evidence.source_id))
            if bound is not None:
                read_receipts.note_admitted(*_address(item), bound.digest)
                audience_label.note_admitted_copy(_address(item))

    def _presents(self, item: AccessEvidence, *, at: datetime | None) -> bool:
        """Whether an observed copy admits the plan's reader: a person, never a bot on its
        own token, whom the presenter set its list names holds (`presented`), while their
        own presenter row on the copy's source is presenting with a complete listing that
        started within the bound at `at`, or at any time with `at` None. A list that names no
        set, on a source the plan does not bind as observed, admits nobody."""
        return (
            (item.namespace, item.source_id) in self.observed
            and bool(item.access.presenters)
            and item.presented
            and self.reader is not None
            and self._presenter_fresh(item.source_id, at)
        )

    def _presenter_fresh(self, source: str, at: datetime | None) -> bool:
        """Whether the reader's own presenter row on the observed source `source` admits
        them at `at` (`observed.fresh`, within `knowledge_source_acl_stale_seconds` read as
        `observed.LISTING_BOUND_MAX_S` at most, the bound the listing pass keeps), or with
        `at` None whenever it is presenting with a complete listing however old: the row a
        stale count judges."""
        row = (self._presenting or {}).get(source)
        if row is None:
            return False
        if at is None:
            return row.state == observed.PresenterState.PRESENTING and bool(row.complete_pass)
        return observed.fresh(row, int(settings.knowledge_source_acl_stale_seconds), at)

    async def _named_sets(self, wanted: Iterable[tuple[str, str, str]]) -> set[tuple[str, str]]:
        """Of the `wanted` (mirror, source id, set id) of observed copies, the (mirror, set
        id) of the sets that name the plan's reader, read in one statement
        (`presenter_store.sets_naming`): asked only of a source whose reader's own row is
        presenting with a complete listing, however old, and of none for a plan with no
        reader. A set that does not read raises, and the plan fails."""
        reader = self.reader
        if reader is None:
            return set()
        asked = {w for w in wanted if self._presenter_fresh(w[1], None)}
        if not asked:
            return set()
        return await presenter_store.sets_naming(
            self.org,
            {mirror for mirror, _sid, _set in asked},
            {set_id for _mirror, _sid, set_id in asked},
            person_spellings(reader.subject),
        )

    async def check(
        self, candidates: list[dict[str, Any]], *, chunks: bool = False, live: bool = True
    ) -> list[Admitted]:
        """Check a bounded batch; any candidate read failure invalidates the whole plan.
        `live` confirms the admitted copies once the lock is released; a read that holds a
        stream or filters what it shows passes False and confirms the copies it keeps."""
        async with self._checking:
            # Serialize shared evidence so an older refresh cannot overwrite a newer check.
            if self.failed or self.unread or not self.sources or not candidates:
                return []
            try:
                # Decision statements: a wrong read admits a row to a reader. The tag is
                # the check's alone: the caller's later statements keep their own. A
                # check that could not verify marks the answer whatever private work the
                # caller runs this in (`keeping_unverified`).
                with keeping_unverified(
                    query_tag("knowledge.mirror.check"),
                    sequential_reads(),
                    private_work(),
                    decision_reads(),
                ):
                    admitted = await self._check(candidates, chunks=chunks)
            except Exception:  # noqa: BLE001 — a failed candidate read must disclose no partial leg
                self.failed = True
                return []
        return await self.confirm(admitted) if live else admitted

    def follow(self, earlier: Sequence[ReadPlan]) -> None:
        """Continue `earlier`, the plans of reads of the same request whose result this
        plan's read is filtered by (a search's link filters). Where one of them failed or
        could not be read, a plan that reads mirrors is failed as after a failed candidate
        read, with no marker of its own: it serves and counts no mirrored copy, and a
        count of what the request's per-item scope leaves out names no number where the
        scope leaves a source out. A plan that reads no mirror keeps the failed state it
        was prepared with. The plan's asks wait what the earlier ones left of
        `knowledge_live_search_timeout_s`: its waited time starts at the sum of theirs. A
        second call under the same plans changes nothing."""
        if self.marked and any(plan.failed or plan.unread for plan in earlier):
            self.failed = True
            if self.left_out_sources:
                # A plan failed before its first pass counts nothing.
                per_item_scope.note_uncounted()
        self._asked_s = max(self._asked_s, sum(plan._asked_s for plan in earlier))

    async def admits(
        self, sets: Sequence[AccessSet], *, shown: bool = True
    ) -> frozenset[AccessSet]:
        """The access sets whose list admits the plan's reader now: a set of a source the
        plan binds with a current listing, its list's owner as their canonical subject and
        its groups read fresh for the reader, judged as `current_evidence` judges a copy,
        and, when `shown` (search and listing, not a fetch by address), that they would
        show the reader (`discoverable`), so no count moves with a copy they leave out. Every
        copy a set stands for carries its one list from its one source, so admission to
        the set, and its class, is each copy's. A failed read fails the whole plan and
        admits nothing, as one of `check` does. It names no copy, so it notes none
        (`_note_admitted`): a read that served copies on it alone would have to."""
        async with self._checking:
            if self.failed or self.unread or not self.sources or not sets:
                return frozenset()
            try:
                # Decision statements: a wrong read admits a row or a count to a reader.
                # A check that could not verify marks the answer, as in `check`.
                with keeping_unverified(
                    query_tag("knowledge.mirror.check"),
                    sequential_reads(),
                    private_work(),
                    decision_reads(),
                ):
                    await self._refresh_scope()
                    return await self._admitted_sets(sets, shown=shown)
            except Exception:  # noqa: BLE001 — a failed evidence read must disclose no partial answer
                self.failed = True
                return frozenset()

    async def _admitted_sets(
        self, sets: Sequence[AccessSet], *, shown: bool = True
    ) -> frozenset[AccessSet]:
        reader = self.reader
        bound = [s for s in dict.fromkeys(sets) if (s[0], s[1]) in self.sources]
        lists = {s: from_json(s[2]) for s in bound}
        wanted = sorted({(ns, sid, g) for (ns, sid, _), a in lists.items() for g in a.groups})
        groups = await self._fresh_groups(wanted)
        named = await self._named_sets(
            (ns, sid, a.presenters)
            for (ns, sid, _), a in lists.items()
            if a.presenters and (ns, sid) in self.observed
        )
        if self.admission is not None:
            await self._admit(
                AccessEvidence(ns, sid, access, "", (), frozenset())
                for (ns, sid, _), access in lists.items()
            )
        owners: dict[str, str] = {}
        out: set[AccessSet] = set()
        for (ns, sid, raw), access in lists.items():
            evidence = AccessEvidence(
                ns,
                sid,
                access,
                await self._owner_subject(access, owners),
                tuple(groups.get((ns, sid), {}).items()),
                reader.emails if reader else frozenset(),
                (ns, access.presenters) in named,
            )
            if self.current_evidence(evidence) and (
                not shown or self._discoverable(evidence, at=now())
            ):
                out.add((ns, sid, raw))
        return frozenset(out)

    @contextmanager
    def counting(self) -> Iterator[None]:
        """Around a read under the plan, from when the read starts. A plan prepared to
        count what the request's per-item scope leaves out counts from there
        (`per_item_scope.counting`). Any other plan marks nothing counted, and under a
        scope that serves no item, whose left-out copies it does not count, the answer
        names no count (`per_item_scope.note_uncounted`)."""
        if self.counts_left_out:
            with per_item_scope.counting():
                yield
            return
        if per_item_scope.current().items is per_item_scope.Items.NONE:
            per_item_scope.note_uncounted()
        yield

    async def count_stale(self, candidates: list[dict[str, Any]], *, chunks: bool = False) -> None:
        """Count as `acl_stale` the copies among a bounded batch, read from the mirrors of
        `stale_sources`, that `stale_counted` counts. None is served. A failed read
        invalidates the whole plan, as one of `check` does."""
        try:
            items = await self._counted(
                candidates, "stale_sources", "knowledge.mirror.count_stale", chunks=chunks
            )
        except Exception:  # noqa: BLE001 — a failed candidate read must disclose no partial count
            self.failed = True
            return
        coverage_tally.add_withheld(
            "acl_stale", [_address(i) for i in items if self.stale_counted(i)]
        )

    async def check_left_out(
        self, candidates: list[dict[str, Any]], *, chunks: bool = False
    ) -> list[Admitted]:
        """`check` for a count of what the request's per-item scope leaves out: the copies
        among a bounded batch, read from the mirrors of `left_out_sources`, whose access
        admits the reader now (`current`), with the evidence a served copy is checked on.
        None is served. A failed read raises and leaves the plan as it was: the count it
        feeds decides what the failure costs (`source_search.count_left_out`)."""
        items = await self._counted(
            candidates, "left_out_sources", "knowledge.mirror.count_left_out", chunks=chunks
        )
        return [item for item in items if self.current(item)]

    async def _counted(
        self,
        candidates: list[dict[str, Any]],
        held: Literal["stale_sources", "left_out_sources"],
        tag: str,
        *,
        chunks: bool,
    ) -> list[Admitted]:
        """The items among a bounded batch of candidates of the sources the plan's `held`
        mapping names once the scope is refreshed, for a count that serves none of them;
        none when the plan failed or holds no such source. A failed read raises, so no
        partial count is taken from it."""
        async with self._checking:
            if self.failed or self.unread or not getattr(self, held) or not candidates:
                return []
            # Decision statements: a wrong read discloses a copy in a count. A check that
            # could not verify marks the answer, as in `check`.
            with keeping_unverified(
                query_tag(tag), sequential_reads(), private_work(), decision_reads()
            ):
                await self._refresh_scope()
                # Read by name: the refresh replaces the mapping.
                return await self._items(candidates, getattr(self, held), chunks=chunks)

    async def _refresh_scope(self) -> None:
        """Refresh conditional evidence without adding a discovery leg to this request:
        a source leaves the scope it was first read in, and never joins it. The
        collections of the observed sources the plan binds are read too, so one the
        reader does not present to stays bound for `unpresented` whether or not another
        source of the read holds a copy. The first refresh of a plan prepared for a read
        at once reads nothing."""
        if self._just_prepared:
            self._just_prepared = False
            return
        initial = self.discovery_sources
        sources = await store.active_sources(
            self.org,
            sorted(
                {
                    *initial.values(),
                    *self.stale_sources.values(),
                    *self.left_out_sources.values(),
                    *(src.namespace for src in self.observed.values()),
                }
            ),
            workers=_worker_copies(),
            mappings=self.bot is not None,
            observed=True,
        )
        snapshot = ReadPlan(
            self.org, keeps_stale=self.keeps_stale, bot=self.bot, admission=self.admission
        )
        snapshot._auth = self._auth
        snapshot._fixed_reader = self._fixed_reader
        snapshot._scope_frozen = True
        snapshot._connected_pins = self._connected_pins
        snapshot._crawl_pins = self._crawl_pins
        snapshot._worker_pins = self._worker_pins
        snapshot._assigned_pins = self._assigned_pins
        snapshot._presenting = self._presenting
        await _prepare(snapshot, sources, self._reader_subject)
        self.sources = {
            key: original
            for key, original in snapshot.sources.items()
            if initial.get(key) == original
        }
        self.left_out_sources = {
            key: original
            for key, original in snapshot.sources.items()
            if self.left_out_sources.get(key) == original
        }
        held = self.sources.keys() | self.left_out_sources.keys()
        self.listing_starts = {
            key: started for key, started in snapshot.listing_starts.items() if key in held
        }
        self.document_bounds = {
            key: bound for key, bound in snapshot.document_bounds.items() if key in held
        }
        self.feeds = {key: row for key, row in snapshot.feeds.items() if key in held}
        self.identity_streams = snapshot.identity_streams
        self.org_evidence = snapshot.org_evidence
        self.stale_sources = {
            key: original
            for key, original in snapshot.stale_sources.items()
            if self.stale_sources.get(key) == original
        }
        self.opted_in, self.classified = snapshot.opted_in, snapshot.classified
        self.observed = {
            key: src for key, src in snapshot.observed.items() if self.observed.get(key) == src
        }
        self.recheck_ages = {key: age for key, age in snapshot.recheck_ages.items() if key in held}
        self.reader, self.mappings = snapshot.reader, snapshot.mappings

    async def _check(self, candidates: list[dict[str, Any]], *, chunks: bool) -> list[Admitted]:
        await self._refresh_scope()
        items = await self._items(candidates, self.sources, chunks=chunks)
        if self.admission is not None:
            await self._admit(AccessEvidence.from_admitted(item) for item in items)
        out = []
        for item in items:
            if self.current(item):
                out.append(item)
            elif self.keeps_stale and self.stale_counted(item):
                # Refused only for a group read's age, its listing's or its own list's.
                coverage_tally.add_withheld("acl_stale", [_address(item)])
        if self.admission is not None:
            self._note_admitted(out)
        return out

    def _due(self, item: Admitted, at: datetime) -> RecheckAge | None:
        """The recheck age of the copy's source when the copy is past it at `at`; None
        while it is within it, or for a source that sets none. A synced copy's list carries
        no time of its own, so its age is its source's last listing start, or for a feed
        source how far its feed is drained."""
        evidence = AccessEvidence.from_admitted(item)
        key = (evidence.namespace, evidence.source_id)
        age = self.recheck_ages.get(key)
        if key in self.feeds:
            row = self.feeds[key]
            checked = None if row is None else row.drained_to
        else:
            checked = self.listing_starts.get(key)
        if age is None or fresh(checked, at, age.seconds):
            return None
        return age

    def past_age(self, item: Admitted, *, at: datetime | None = None) -> bool:
        """Whether an admitted copy is past its source's recheck age at `at` (now by
        default): only a live recheck (`confirm`) serves it, so a read that asks no source
        treats it as not admitted."""
        return self._due(item, at or now()) is not None

    async def _past_age(
        self, items: list[Admitted]
    ) -> tuple[dict[coverage_tally.Address, Admitted], set[coverage_tally.Address]]:
        """Of `items`, the copies past their source's recheck age (`_due`): those its source
        can be asked about, by address, and the addresses of the rest."""
        at, asks = now(), permission_recheck.asks(self._auth)
        askable: dict[coverage_tally.Address, Admitted] = {}
        unaskable: set[coverage_tally.Address] = set()
        for item in items:
            age = self._due(item, at)
            if age is None:
                continue
            if asks and await self._answers(age, _address(item)[1]):
                askable[_address(item)] = item
            else:
                unaskable.add(_address(item))
        return askable, unaskable

    async def _answers(self, age: RecheckAge, uri: str) -> bool:
        """Whether `fresh.verify` can answer for the copy at `uri` for the plan's caller:
        its kind's reader re-reads the address, a shared source's reader reads the item's
        access list, and a connected account's copy is asked by its owner alone, from
        their sign-in or their personal agent token with `live_accounts`
        (`connected_accounts.reading_subject`, as `fresh.verify` asks it)."""
        from server.knowledge.app import read_item

        entry = read_item.reader_for(age.kind)
        if entry is None or not entry.binds(uri):
            return False
        if age.owner is None:
            return entry.reads_access
        reader = await _reader_reading_subject(self, self._auth) if self._auth else ""
        return bool(reader) and reader == age.owner

    async def settle(self, items: list[Admitted]) -> list[Admitted]:
        """`items` less the copies past their age that `confirm` leaves out with no ask:
        those no source can answer for now, withheld and counted `recheck_unavailable` with
        no row read, and those whose source already dropped them for this plan."""
        if not self.recheck_ages:
            return items
        askable, unaskable = await self._past_age(items)
        if unaskable:
            coverage_tally.add_withheld("recheck_unavailable", unaskable)
        dropped = unaskable | {
            a for a in askable if self._rechecks.get(a) in ("denies", "unavailable")
        }
        return [item for item in items if _address(item) not in dropped]

    def serves_unasked(self, item: Admitted) -> bool:
        """Whether `confirm` keeps `item`, a copy `settle` kept, with no ask: it is within
        its source's recheck age, or its source already admitted it for this plan."""
        return self._due(item, now()) is None or self._rechecks.get(_address(item)) == "admits"

    async def confirm(self, admitted: list[Admitted]) -> list[Admitted]:
        """`admitted` less the copies past their age the source does not admit now: a
        denied one is left out uncounted, one with no answer withheld as
        `recheck_unavailable`. Each address is asked once per plan, the addresses due in
        one call, and the plan's asks wait at most `knowledge_live_search_timeout_s`
        together."""
        if self.failed or self.unread:
            return []
        if not self.recheck_ages:
            return admitted
        askable, unaskable = await self._past_age(admitted)
        if ask := [address for address in askable if address not in self._rechecks]:
            try:
                # Decision statements, as `check`'s: a wrong read serves a copy.
                with sequential_reads(), private_work(), decision_reads():
                    rows = {
                        (row["namespace"], row["source_uri"]): row
                        for row in await documents.page_documents(self.org, ask)
                    }
            except Exception:  # noqa: BLE001 — a failed row read must serve no copy past its age
                self.failed = True
                return []
            found = [address for address in ask if address in rows]
            # A copy whose row is gone since it was admitted has no answer.
            gone: RecheckOutcome = "unavailable"
            self._rechecks |= dict.fromkeys(set(ask) - rows.keys(), gone)
            if found:
                # Private work: no metric counts a copy's recheck. The request's budget
                # does not bound it: the upstream's wait is a provider wait.
                by = permission_recheck.deadline(waited=self._asked_s)
                started = time.monotonic()
                with private_work():
                    answers = await permission_recheck.recheck(
                        self.org,
                        [(askable[address].namespace, rows[address]) for address in found],
                        auth=self._auth,
                        deadline=by,
                    )
                self._asked_s += time.monotonic() - started
                self._rechecks.update(zip(found, answers, strict=True))
        held = unaskable | {a for a in askable if self._rechecks[a] == "unavailable"}
        if held:
            coverage_tally.add_withheld("recheck_unavailable", held)
        return [
            item
            for item in admitted
            if (address := _address(item)) not in unaskable
            and (address not in askable or self._rechecks[address] == "admits")
        ]

    async def _items(
        self, candidates: list[dict[str, Any]], sources: dict[tuple[str, str], str], *, chunks: bool
    ) -> list[Admitted]:
        """The candidates of `sources` whose document still serves them, each with the
        evidence `current` and `stale_counted` judge: its access list, its owner, and the
        reader's groups that list names with when each was read."""
        if not sources:
            return []
        reader = self.reader
        pairs = sorted({(r["namespace"], r["source_uri"]) for r in candidates})
        rows, heads = await evidence_rows(self.org, pairs)
        docs = {
            (r["namespace"], r["source_uri"]): r
            for r in rows
            if r.get("org") == self.org and (r["namespace"], r["source_uri"]) in pairs
        }
        permissions = {p: from_json(r.get("access_json") or "") for p, r in docs.items()}
        groups = await self._groups(docs, permissions, sources)
        presented: list[tuple[str, str, str]] = []
        for (ns, uri), access in permissions.items():
            key = (ns, source_id(uri, docs[(ns, uri)]["tags"]))
            if access.presenters and key in sources and key in self.observed:
                presented.append((*key, access.presenters))
        named = await self._named_sets(presented)
        out = []
        owners: dict[str, str] = {}
        for candidate in candidates:
            pair = (candidate["namespace"], candidate["source_uri"])
            doc = docs.get(pair)
            if doc is None or doc.get("superseded_at") is not None:
                continue
            sid = source_id(doc["source_uri"], doc["tags"])
            key = (doc["namespace"], sid)
            original = sources.get(key)
            if not original or (pg.enabled() and not _head_serves(heads[pair], candidate, chunks)):
                continue
            if chunks and not pg.enabled() and int(candidate["revision"]) != doc["revision"]:
                continue
            access = permissions[pair]
            out.append(
                Admitted(
                    original,
                    candidate,
                    doc,
                    access,
                    await self._owner_subject(access, owners),
                    tuple(groups.get(key, {}).items()),
                    reader.emails if reader else frozenset(),
                    heads[pair].serving if pg.enabled() else None,
                    (doc["namespace"], access.presenters) in named,
                )
            )
        return out

    async def _owner_subject(self, access: AccessList, owners: dict[str, str]) -> str:
        """The canonical subject of the list's owner, read once per owner into `owners`;
        '' for a list with no owner or a plan with no reader."""
        if not access.owner or not self.reader:
            return ""
        if access.owner not in owners:
            owners[access.owner] = await canonical_subject(self.org, access.owner)
        return owners[access.owner]

    async def _groups(
        self,
        docs: dict[tuple[str, str], dict[str, Any]],
        permissions: dict[tuple[str, str], AccessList],
        sources: dict[tuple[str, str], str],
    ) -> dict[tuple[str, str], dict[str, datetime]]:
        # No group admits a person with no verified email, nor a bot no source maps.
        if not (self.reader.emails if self.reader else self.mappings):
            return {}
        wanted: list[tuple[str, str, str]] = []
        for (ns, uri), access in permissions.items():
            key = (ns, source_id(uri, docs[(ns, uri)]["tags"]))
            if key in sources:
                wanted.extend((*key, group) for group in access.groups)
        return await self._fresh_groups(wanted)

    async def _fresh_groups(
        self, wanted: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str], dict[str, datetime]]:
        """Of the `wanted` (mirror, source id, group) triples, the groups that admit the
        plan's reader, by (mirror, source id), each with when it was read: for a person, a
        group that holds one of the reader's emails; for a bot reading through its
        mappings, a group its source maps the bot to, whoever its members: the mapping
        says the bot reads as the group, and a current row proves the group still exists
        upstream. Only a read within its source's bound counts, or under `keeps_stale` any
        read, and never a deleted row. An assigned source's are read only while its
        identity stream is on (`identity_streams`), and a source that declares
        `group_evidence: org` reads the org identity source's instead (`org_groups`). A
        person's are read in one statement with each source's over-cap row, which ages them
        when it is older, and a source whose over-cap row names the reader, or every
        reader, admits them by none of its groups."""
        reader = self.reader
        wanted = [w for w in wanted if self.trusts_memberships(w[:2])]
        if reader is None:
            wanted = [w for w in wanted if w[2] in self.mappings.get(w[:2], NO_MAPPING).groups]
        elif not reader.emails:
            return {}
        if not wanted:
            return {}
        emails = reader.emails if reader else frozenset()
        rows, asked = await org_groups(
            self.org, wanted, self.org_evidence, emails, capped=reader is not None
        )
        # A group read past the bound, or judged with an over-cap row read past it, is
        # kept with that time under `keeps_stale`: `current` leaves it out and
        # `stale_counted` counts it.
        if reader is None:
            requested, at = set(wanted), now()
            found: dict[tuple[str, str], dict[str, datetime]] = {}
            for row in rows:
                key = (row["namespace"], row["source_id"])
                bound = self.group_bound_s(key)
                if group_current(row, requested, at, bound_s=bound, keep_stale=self.keeps_stale):
                    found.setdefault(key, {})[row["group"]] = row["read_at"]
            return found
        return group_cap.admission(
            rows,
            requested=asked,
            bound_s=self.group_bound_s,
            now=now(),
            keep_stale=self.keeps_stale,
        ).admitting()


def _address(item: Admitted) -> coverage_tally.Address:
    """The copy's own address: its mirror and its source URI."""
    return item.candidate["namespace"], item.candidate["source_uri"]


def group_current(
    row: dict[str, Any],
    requested: set[tuple[str, str, str]],
    at: datetime,
    *,
    bound_s: int,
    keep_stale: bool = False,
) -> bool:
    """Whether a `group_members` row proves its group still exists upstream: a
    (namespace, source_id, group) asked for, not deleted, and read within `bound_s` of
    `at` (or at any time with `keep_stale`)."""
    return (
        (row["namespace"], row["source_id"], row["group"]) in requested
        and not row["deleted"]
        and (keep_stale or fresh(row["read_at"], at, bound_s))
    )


def group_rows(wanted: Iterable[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """The membership rows a read of the `wanted` (mirror, source id, group) triples asks
    for: those, and the over-cap row of each source they name."""
    asked = set(wanted)
    return sorted(asked | {(mirror, source, group_cap.CAP_GROUP) for mirror, source, _ in asked})


async def org_groups(
    org: str,
    wanted: Sequence[tuple[str, str, str]],
    declared: dict[tuple[str, str], GroupEvidence],
    emails: frozenset[str],
    *,
    capped: bool = True,
    named: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
    """The membership rows of the `wanted` (mirror, source id, group) triples, read in one
    statement with each source's over-cap row unless not `capped` (a bot's read, which no
    cap names), and the rows `group_cap.admission` judges them as; with `named`, each row
    says which of `emails` it names (`store.named_group_members`). A source that
    `declared` holds as declaring `group_evidence: org` reads the org identity source's
    rows instead of its own (`as_declared`): a group entry matches the directory group of
    its stable id, or, where the directory is declared authoritative, one of the groups it
    is an address of (one more statement). A group the directory knows only by its
    display name matches nothing."""

    triples, routes = await evidence_asked(org, wanted, declared)
    asked = group_rows(triples) if capped else sorted(set(triples))
    read = store.named_group_members if named else store.group_members
    rows = await read(org, asked, emails)
    declaring = {(t[0], t[1]) for t in wanted if (t[0], t[1]) in declared}
    return as_declared(rows, routes, declaring), group_rows(wanted)


async def evidence_asked(
    org: str,
    wanted: Sequence[tuple[str, str, str]],
    declared: Mapping[tuple[str, str], GroupEvidence],
) -> tuple[list[tuple[str, str, str]], dict[str, set[tuple[str, str, str]]]]:
    """The (mirror, source id, group) triples a membership read of `wanted` asks for, and
    the routes `as_declared` re-keys the org identity source's rows by. A source that
    `declared` holds as declaring `group_evidence: org` asks for the org identity source's
    group of each entry's stable id, and, where its directory is declared authoritative,
    for each group the entry is an address of (one more statement); any other source for
    its own."""
    own = [t for t in wanted if (t[0], t[1]) not in declared]
    by_org = [t for t in wanted if (t[0], t[1]) in declared]
    if not by_org:
        return own, {}
    authoritative = {k for k, e in declared.items() if e.authoritative_directory}
    addresses = {t[2] for t in by_org if (t[0], t[1]) in authoritative and "@" in t[2]}
    by_email = await org_store.groups_by_email(org, addresses) if addresses else {}
    routes = evidence_routes(by_org, authoritative, by_email)
    return [*own, *((ORG_NAMESPACE, ORG_SOURCE_ID, g) for g in routes)], routes


def membership_bound_s(src: KnowledgeSource) -> int:
    """Seconds a membership of `src` is trusted after it was read: an assigned source's
    registration's bound, any other source's the deployment's. An assigned source whose
    identity stream, the only writer of its memberships, is off trusts none, as does a
    registration this build does not read."""
    if not is_assigned(src):
        return int(settings.knowledge_source_acl_stale_seconds)
    if not src.identity_stream and not src.group_evidence.org:
        return 0
    try:
        config, _items = decode_assigned_source(src)
    except AssignedSourceRefused:
        return 0
    return assigned_bound_s(config)


async def current_access_admits(
    org: str,
    copy_namespace: str,
    source_id: str,
    access: AccessList,
    *,
    reader: str,
    bound_s: int,
    bot: str = "",
    reads_as: Mapping[str, Sequence[str]] | None = None,
    evidence: GroupEvidence | None = None,
) -> bool | None:
    """Whether `reader` passes `access`, an item's list as its upstream reads it now, as a
    mirror read admits a copy: by the reader's verified identity, the list's canonical
    owner and the source's group evidence (`evidence`, the source's declaration: the org
    identity source's with `org`) read within `bound_s` (the source's,
    `membership_bound_s`; 0 trusts and reads none) and not capped for the reader. With
    no reader, `bot`, the name of a bot reading on its own token
    (`reader_identity.bot_name`), passes as the principals the source's `reads_as` maps
    the labels its row declares to, as a read plan admits it (`_bot_admits`). Anyone else
    passes only a list open to anyone. An unread list, or any failure to read the
    evidence, answers None: the reader is neither admitted nor shown to be left out."""
    if access.unread:
        return None
    try:
        # Decision statements: a wrong read admits an item to a reader. A check that could
        # not verify marks the answer whatever private work the caller runs this in.
        with keeping_unverified(sequential_reads(), private_work(), decision_reads()):
            identity = await resolve_reader(org, reader) if reader else None
            key = (copy_namespace, source_id)
            declared = {key: evidence} if evidence is not None and evidence.org else {}
            if identity is None and bot and reads_as:
                return await _bot_admits(
                    org, key, access, bot, reads_as, bound_s=bound_s, declared=declared
                )
            if identity is None:
                return allows(access, subject="")
            owner = await canonical_subject(org, access.owner) if access.owner else ""
            groups: frozenset[str] = frozenset()
            if access.groups and identity.emails and bound_s > 0:
                rows, asked = await org_groups(
                    org, [(*key, group) for group in access.groups], declared, identity.emails
                )
                judged = group_cap.admission(
                    rows,
                    requested=asked,
                    bound_s=lambda _key: bound_s,
                    now=now(),
                )
                groups = frozenset(judged.admitting().get((copy_namespace, source_id), {}))
    except Exception:  # noqa: BLE001 — unreadable access evidence admits nobody
        return None
    return allows(
        access,
        subject=identity.subject,
        canonical_owner=owner,
        emails=identity.emails,
        domains=identity.domains,
        groups=groups,
    )


async def _bot_admits(
    org: str,
    key: tuple[str, str],
    access: AccessList,
    bot: str,
    reads_as: Mapping[str, Sequence[str]],
    *,
    bound_s: int,
    declared: dict[tuple[str, str], GroupEvidence],
) -> bool:
    """Whether bot `bot` passes `access`, an item's list of the (mirror, source id) `key`,
    through the source's `reads_as` mapping of the labels its row declares: by a mapped
    email the list names that names no person, or a mapped group the list names whose
    members row of the source, the org identity source's where `declared` holds it
    (`org_groups`), is current by `bound_s` and not deleted, whoever its members; never as
    the list's owner or through a domain. A `bound_s` of 0 trusts and reads no
    membership."""
    from server.auth import bot_flags

    mapped = principals_mapped(reads_as, (await bot_flags.for_subject(org, bot)).reads_as)
    # Only a mapped email the list names can admit, but every mapped email is looked up,
    # as a plan's are (`_prepare`): a lookup that fails marks the answer by the mapping
    # alone, never by what the list names.
    named = mapped.emails.intersection(access.emails)
    emails = named - await persons_among(org, mapped.emails)
    wanted = {(*key, g) for g in access.groups if g in mapped.groups and bound_s > 0}
    rows = (
        (await org_groups(org, sorted(wanted), declared, frozenset(), capped=False))[0]
        if wanted
        else []
    )
    at = now()
    groups = frozenset(
        row["group"] for row in rows if group_current(row, wanted, at, bound_s=bound_s)
    )
    return allows(access, subject=SERVICE_ACCOUNT + bot, emails=emails, groups=groups)


def _head_serves(head: store.ReadHead, candidate: dict[str, Any], chunks: bool) -> bool:
    state = head.serving
    if state.deleted or head.row.get("revision") != state.revision:
        return False
    return not chunks or serves_copy(
        state, int(candidate["revision"]), int(candidate["doc_version"])
    )


def opts_in(row: Mapping[str, Any]) -> bool:
    """Whether an `active_sources` row sets `discover_org_wide`: search and listing show
    its admitted copies whatever their class."""
    return bool(row.get("discover_org_wide"))


def recheck_age(row: dict[str, Any]) -> RecheckAge | None:
    """An `active_sources` row's recheck age; None when off, and for a worker's row or an
    observed source's, whatever its options hold: an observed copy is read by its
    presenters' own listings, and no credential of the source answers a reader's recheck.
    Its kind is `source_kind`, else the legacy `kind`."""
    mode = row.get("credential_mode")
    seconds = int(row.get("recheck_after_s") or 0)
    if mode == "worker" or row.get("access") == OBSERVED_ACCESS or seconds <= 0:
        return None
    kind = str(row.get("source_kind") or row.get("kind") or "")
    owner = str(row.get("owner_subject") or "") if mode == "connected" else None
    return RecheckAge(seconds, kind, owner)


def classifies(row: Mapping[str, Any]) -> bool:
    """Whether an `active_sources` row's writer classes its lists, a source worker's: an
    `anyone` entry it stored with no class was shared by link."""
    return row.get("credential_mode") == "worker"


def _worker_copies() -> bool:
    """Whether worker rows join the mirror's registrations: only while copies are on."""
    return settings.knowledge_source_worker_copies_enabled


def could_present(auth: AuthInfo | None, org: str) -> bool:
    """Whether the person behind `auth` could present to an observed source of `org`
    themselves: in the token's own org alone, where `presenter_set` takes its person, and
    there a person's own primary sign-in session (`sessions.is_primary_session`) or a token
    that reads as its creator (`reader_subject`), held by no bot and acting for nobody."""
    if auth is None or auth.org != org:
        return False
    if is_primary_session(auth):
        return True
    return (
        auth.reads_as_creator
        and bool(reader_subject(auth))
        and not (auth.act or auth.delegation_id or auth.delegation_group or auth.reads_as_bot)
    )


def person_spellings(subject: str) -> list[str]:
    """The spellings a person's presenter rows and presenter sets name them by: their
    login handle as the directory gives it, and lower-cased."""
    return sorted({subject, subject.lower()} - {""})


def admin_reads_listing(auth: AuthInfo | None, src: KnowledgeSource) -> bool:
    """Whether an administrator of `src`'s namespace may be shown what its mirror's listing
    says of it (docs/architecture/document-sources.md, exception 3): only on a deployment
    that requires sign-in and on a call that carries a principal, since with sign-in off
    the grant check passes any role, and never for a worker source. The caller checks the
    admin grant itself."""
    return settings.auth_actually_required() and auth is not None and not is_worker_source(src)


def listing_state(plan: ReadPlan | None, src: KnowledgeSource) -> str:
    """A source's listing state, from the plan the request prepared: `unknown` when the
    plan was not read, failed or bound no mirror; `fresh` when it holds a current listing
    for the source; else `stale`, one code for any cause, since a plan that dropped the
    source admits nobody to its copies."""
    if plan is None or not plan.marked or plan.unread or plan.failed:
        return "unknown"
    return "fresh" if plan.serves(src.namespace, src.source_id) else "stale"


async def has_active_per_item_sources(org: str, namespaces: Sequence[str]) -> bool:
    """Whether any of `namespaces` has an active source whose copies are read per item, a
    mirrored or an observed one, in one read of public registration presence, after the
    caller authorizes them."""
    return bool(
        await store.active_sources(org, list(namespaces), workers=_worker_copies(), observed=True)
    )


def _reads_mirrors(auth: AuthInfo | None, namespaces: Sequence[str]) -> bool:
    """Whether a read of `namespaces` by `auth` may read mirrored copies, an audience and
    the per-item scope aside: only a signed-in caller's, of no reserved namespace, and an
    answer token's only when it answers from mirrors under session protection."""
    return not (
        auth is None
        or not settings.auth_actually_required()
        or any(is_reserved_name(ns) for ns in namespaces)
        or (is_answer_token(auth) and not (auth.session_protection and auth.answer_mirrors))
    )


def serves_copies(namespaces: Sequence[str]) -> bool:
    """Whether the caller's own read of `namespaces`, under no audience, may be served a
    mirrored copy at all, decided before any read: a per-item scope that admits items and
    a read that may plan mirrors (`_plans_mirrors`). `prepare` serves such a read, and
    one other: a bot's read under a group audience (`audience_admission.audience_read`),
    for which this is false, is served copies through the bot's bindings alone, and a
    per-item decision, which a read folds in only where this holds, never."""
    return per_item_scope.current().items is per_item_scope.Items.ADMITTED and _plans_mirrors(
        namespaces
    )


def _plans_mirrors(namespaces: Sequence[str]) -> bool:
    """Whether this request's read of `namespaces` may plan mirrored copies, its per-item
    scope aside: no audience, and a caller whose own read reads mirrors
    (`_reads_mirrors`)."""
    return not reach.narrowed() and _reads_mirrors(current_auth(), namespaces)


def audience_mirrors_unasked(namespaces: Sequence[str]) -> list[str]:
    """Of `namespaces`, those a read under the request's audience asks about
    (`note_audience_mirrors`), each once under the open tally (`mirrors_unasked`): none
    without an audience or an open tally, or for a caller whose own read of `namespaces`
    would serve no mirrored copy (`_reads_mirrors`, or a per-item scope that serves none)."""
    if not (
        reach.narrowed()
        and coverage_tally.counting()
        and per_item_scope.current().items is per_item_scope.Items.ADMITTED
        and _reads_mirrors(current_auth(), namespaces)
    ):
        return []
    return coverage_tally.mirrors_unasked(namespaces)


async def note_audience_mirrors(org: str, namespaces: Sequence[str]) -> None:
    """Mark the open tally when `namespaces` hold an active mirrored source the caller's
    own read would search: `prepare` reads a mirrored copy for an audience only through
    the bindings of a bot's group audience, and counts none it leaves out, so a read of
    them lost copies that no count covers. The namespaces are the caller's, those
    the audience cut included, and the read answers only whether such a source exists. A
    read that fails raises: its caller notes it and marks the tally
    (`coverage_tally.count_beside`)."""
    if await store.holds_active_sources(
        org, list(namespaces), workers=_worker_copies(), observed=True
    ):
        coverage_tally.note_audience_uncounted()


async def prepare(
    org: str,
    namespaces: list[str],
    *,
    keeps_stale: bool = False,
    counts_left_out: bool = False,
    clamps: bool = True,
    read_at_once: bool = False,
) -> ReadPlan:
    """Read public registrations first, then bind one marked, fail-closed mirror plan.
    `keeps_stale` for a read that counts what it holds back (`ReadPlan.keeps_stale`),
    `counts_left_out` for one that counts what the request's per-item scope leaves out (a
    search, a pack's knowledge), which the plan's reads then mark (`ReadPlan.counting`).
    `clamps` false for the check of a row's items, which applies the collection limits
    itself (`item_check.check`), since a row the reader wrote is read past them.
    `read_at_once` for a caller that reads under the plan as soon as it is prepared
    (`item_check.check`): its first read takes the evidence read here, with no refresh.

    The plan follows the items of the request's per-item scope (`per_item_scope.current`).
    Under `Items.NONE` it serves no mirrored copy: it reads nothing, or, for a read that
    counts when the scope counts, binds the sources it would serve to `left_out_sources`
    without marking the request, which it serves nothing from. A failed read then binds
    none, and the answer names no count. Under a scope a collection limit clamps, the
    sources of each collection whose limit refuses the caller are served to no one: a
    read that counts binds them to `left_out_sources` the same way, and a failed read
    serves no copy and names no count; any other read drops them (`_clamp`). A scope
    bound only to check the items of rows (`PerItemScope.checks_rows`) binds the sources
    as one that serves them, and its checks read the copies' lists alone, so it does not
    mark the request; a read that fails marks it, as any does. A request
    cut to an audience gets the plain plan: a mirrored copy is checked for one reader,
    never for an audience, so none is read (`note_audience_mirrors`), and the per-item
    scope leaves none out. The one exception is a bot's read under a group audience
    (`audience_admission.audience_read`): its plan binds only the sources whose bindings
    name the bot and that group and hold (`_bind_audience`), reads as no reader, and
    neither counts a stale copy nor what the scope leaves out."""
    from server.knowledge.app import audience_admission

    scope = per_item_scope.current()
    serves = scope.items is per_item_scope.Items.ADMITTED
    read = audience_admission.audience_read() if serves else None
    keeps = keeps_stale and serves and read is None
    plan = ReadPlan(org, keeps_stale=keeps, counts_left_out=counts_left_out and read is None)
    auth = current_auth()
    plan._auth = auth
    # The caller's own read (`serves_copies`), or a bot's under a group audience through
    # its bindings (`read`); a read that counts what the scope leaves out plans the same
    # mirrors under a scope that counts.
    if auth is None or not (
        serves_copies(namespaces)
        or (read is not None and _reads_mirrors(auth, namespaces))
        or (counts_left_out and scope.counts and _plans_mirrors(namespaces))
    ):
        return plan
    # The request's query tag stays: a tag set here would outlive this step and take the
    # request id off every later read of the request.
    try:
        # A check that could not verify, the gate's or one the plan's sources take, marks
        # the answer whatever private work the caller prepares the plan in.
        with keeping_unverified(sequential_reads()):
            for namespace in sorted(set(namespaces)):
                await check_authorized(auth, Role.VIEWER, org, namespace)
            # Only an `sa:` token on its own reads a bot row (`bot_name`), and the registry's
            # options are read only for a bot whose row declares a label, or for a read
            # under a group audience, which reads the sources' bindings.
            if read is None:
                plan.bot = await bot_reader(auth, org)
            sources = await store.active_sources(
                org,
                namespaces,
                workers=_worker_copies(),
                mappings=plan.bot is not None or read is not None,
                observed=True,
            )
            if read is not None:
                plan.admission = {}
                sources = [r for r in sources if audience_admission.row_binds(r, read)]
            if not sources:
                return plan
            if serves and not scope.checks_rows:
                if not request_work.mark_mirrored():
                    plan.failed = True  # an unbound direct helper cannot serve a mirror
                    return plan
                plan.marked = True
            with private_work():
                plan._reader_subject = reader_in(auth, org) if read is None else ""
                await _prepare(plan, sources, plan._reader_subject)
                if read is not None:
                    await _bind_audience(plan, sources, read)
                if not serves:
                    plan.left_out_sources, plan.sources = plan.sources, {}
                elif clamps and scope.clamp:
                    await _clamp(plan)
                _bind(plan)
                plan._just_prepared = read_at_once
    except Exception:  # noqa: BLE001 — unreadable unconditional evidence must fail closed uniformly
        if not serves:
            # Nothing was to be served, so the plan binds no source and no mirror goes
            # unread; the answer names no count of what the scope left out.
            per_item_scope.note_uncounted()
            return ReadPlan(org, counts_left_out=counts_left_out)
        degradations.partial("knowledge", "mirror_unread")
        plan.marked = plan.unread = True
        request_work.mark_mirrored()
        if clamps and scope.clamp and counts_left_out:
            # The read never learned which collections a limit refuses, so a count it
            # took would read as exact.
            per_item_scope.note_uncounted()
    return plan


async def _clamp(plan: ReadPlan) -> None:
    """Take out of `plan` each source whose collection, the namespace that registers it,
    sets a limit that refuses the caller (`refused_collections`): its copies are served to
    no one, and such a source whose listing is stale is dropped from `stale_sources`,
    since no sync would serve its copies. A plan prepared to count what the scope leaves
    out (`counts_left_out`) binds those sources to `left_out_sources`, to count the copies
    the caller's check admits, and names the limit in the answer (`note_clamped`); any
    other plan drops them and names nothing, as its read counts nothing. Decided by the
    sources the plan binds, never by a copy, so the answer is the same whether or not a
    copy matched. A failed read of the limits raises, and `prepare` then serves no copy
    and the answer names no count."""
    collections = sorted(
        {
            *plan.sources.values(),
            *plan.stale_sources.values(),
            *(src.namespace for src in plan.observed.values()),
        }
    )
    refused = await refused_collections(plan.org, collections)
    if not refused:
        return
    if plan.counts_left_out:
        for limit in refused.values():
            per_item_scope.note_clamped(limit)
        plan.left_out_sources |= {k: ns for k, ns in plan.sources.items() if ns in refused}
    plan.sources = {k: ns for k, ns in plan.sources.items() if ns not in refused}
    plan.stale_sources = {k: ns for k, ns in plan.stale_sources.items() if ns not in refused}
    # Presenting would serve the caller nothing there either, so no note names a refused
    # collection's observed source; one bound to `left_out_sources` stays observed, so the
    # count judges its copies by their presenter sets.
    plan.observed = {
        k: o
        for k, o in plan.observed.items()
        if o.namespace not in refused or k in plan.left_out_sources
    }


async def refused_collections(org: str, collections: Sequence[str]) -> dict[str, str]:
    """{collection: the limit that refuses the caller} for each of `collections` whose
    limit, its own or the deployment default, the request's clamp names and refuses the
    caller (`per_item_scope.refusing`), the recall limit before the bulk one. Reads
    nothing under a scope no limit clamps; a failed read of the limits raises."""
    scope = per_item_scope.current()
    if not scope.clamp or not collections:
        return {}
    limits = await per_item_limits.limits_for(org, collections)
    return {
        ns: limit
        for ns in collections
        if (limit := per_item_scope.refusing(scope, limits[ns])) is not None
    }


async def _bind_audience(plan: ReadPlan, rows: list[dict[str, Any]], read: AudienceRead) -> None:
    """Bind the bindings of each source `_prepare` mapped for a bot's read under a group
    audience (`audience_admission.bind`), each read from the source's latest registration,
    the conversations and accountable people its sources share read once, and keep in the
    plan only the sources whose bindings hold: no copy of another is read. The identities
    the bindings read of their accountable people go to the plan's discovery keys. A read
    that fails raises, and `prepare` serves no copy."""
    from server.knowledge.app import audience_admission

    names = {(r["namespace"], r["source_id"]): str(r["name"]) for r in rows}
    held = plan.sources | {key: o.namespace for key, o in plan.observed.items()}
    bound: dict[tuple[str, str], Bound] = {}
    reads = audience_admission.BindReads()
    # Decision statements: each binding's evidence decides what the audience reads.
    with decision_reads():
        for (mirror, source_id), original in sorted(held.items()):
            name = names[(original, source_id)]
            src = await audience_admission.bound_source(plan.org, original, name, source_id)
            bound[(mirror, source_id)] = (
                audience_admission.Bound(code="audience_unbound")
                if src is None
                else await audience_admission.bind(src, mirror, read, reads)
            )
    accountable = {p for b in bound.values() if b.code is None for p in b.accountable}
    plan.audience_identities.update({p: reads.people.get(p) for p in accountable})
    plan.admission = bound
    plan.sources = {key: ns for key, ns in plan.sources.items() if bound[key].code is None}


def _bind(plan: ReadPlan) -> None:
    """Bind the sources `_prepare` mapped, and the reader it resolved, to `plan`: what
    each `check` refreshes from."""
    plan.discovery_reader = plan.reader
    plan._bindings = tuple(
        sorted((mirror, source, original) for (mirror, source), original in plan.sources.items())
    )


async def registration(src: KnowledgeSource) -> list[dict[str, Any]]:
    """The source's own active registration in its namespace, as `prepare` reads the
    registrations of the namespaces it is asked: what `probe_plan` starts from."""
    with sequential_reads():
        rows = await store.active_sources(
            src.org, [src.namespace], workers=_worker_copies(), observed=True
        )
    return [r for r in rows if r["source_id"] == src.source_id]


async def probe_plan(
    src: KnowledgeSource, reader: ReaderIdentity, rows: list[dict[str, Any]]
) -> ReadPlan:
    """The plan a search of `src.namespace` binds for `src` alone, read as `reader`: a leak
    probe's synthetic identity, never one a request names. It starts from `rows`, the
    source's own registration in its namespace (`registration`), as `prepare` starts from
    the registrations of the namespaces it is asked, and `_prepare` maps it to the
    mirror. The calling request's auth is the plan's: a worker's commit, whose writer role
    on the namespace admits the source as it admits a reader there."""
    plan = ReadPlan(src.org)
    plan._auth = current_auth()
    plan._fixed_reader = reader
    with sequential_reads(), private_work():
        await _prepare(plan, rows, "")
    _bind(plan)
    return plan


async def _eligible_sources(
    plan: ReadPlan,
    sources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str], dict[tuple[str, str], int]]:
    """The rows whose copies the plan may read, each crawl's generation, and the bound of
    each source assigned to a worker subject, all by (namespace, source id)."""
    from server.knowledge.app import crawl_authority, mirror_readiness

    eligible = []
    crawl_generations: dict[tuple[str, str], str] = {}
    bounds: dict[tuple[str, str], int] = {}
    for row in sources:
        key = row["namespace"], row["source_id"]
        mode = row.get("credential_mode", "shared")
        if row.get("access") == OBSERVED_ACCESS:
            # A per-item path: read only while this replica serves them.
            if mode == "shared" and await mirror_readiness.serving():
                eligible.append(row)
            continue
        if mode == "shared":
            if (
                key not in plan._connected_pins
                and key not in plan._crawl_pins
                and key not in plan._worker_pins
                and key not in plan._assigned_pins
            ):
                eligible.append(row)
            continue
        if mode == "worker":
            # An assignment names its worker; a copied worker registration names none.
            if row.get("worker_subject"):
                if await _assigned_mirror_eligible(plan, row, bounds):
                    eligible.append(row)
            elif await _worker_copy_eligible(plan, row):
                eligible.append(row)
            continue
        if mode == "crawl":
            if plan._scope_frozen and key not in plan._crawl_pins:
                continue
            if plan._auth is None or current_auth() is not plan._auth:
                continue
            try:
                await check_authorized(plan._auth, Role.VIEWER, plan.org, row["namespace"])
                source = await indexed_crawl(plan.org, row)
                pinned = plan._crawl_pins.get(key)
                if source is None or (
                    pinned is not None
                    and (
                        crawl_authority.scope(source) != crawl_authority.scope(pinned)
                        or source.approval_enc != pinned.approval_enc
                        or source.registrant_subject != pinned.registrant_subject
                        or source.secret_enc != pinned.secret_enc
                    )
                ):
                    continue
                crawl_generations[key] = source.crawl_generation
                eligible.append(row)
                if not plan._scope_frozen:
                    plan._crawl_pins[key] = copy.deepcopy(source)
            except Exception:  # noqa: BLE001 — unverifiable crawl authority admits no mirror leg
                continue
            continue
        if mode == "connected" and await _connected_eligible(plan, row):
            eligible.append(row)
    return eligible, crawl_generations, bounds


async def indexed_crawl(org: str, row: Mapping[str, Any]) -> KnowledgeSource | None:
    """The registration of the crawl-credential source `row` names (a row of
    `store.active_sources`), while it is still the one registered under its name and its
    approval lets a read serve its indexed copies (`crawl_authority.validate_indexed`);
    None when another registration replaced it. No caller's own authorization is judged:
    a read plan checks its caller's, and a judgement of other people's reads
    (`item_check.readers_by_item`) checks none. Raises what a read raises, and when the
    approval does not hold."""
    from server.knowledge.app import crawl_authority
    from server.knowledge.store import sources as source_store

    source = await source_store.latest_source(org, row["namespace"], row["name"])
    if source is None or source.source_id != row["source_id"]:
        return None
    await crawl_authority.validate_indexed(source)
    return source


async def _connected_eligible(plan: ReadPlan, row: dict[str, Any]) -> bool:
    """A connected source admits its mirror copies while its connection, owner, kind,
    items and config are those this request first read, and its index is valid for the
    caller."""
    from server.knowledge.app.connected_accounts import validate_indexed
    from server.knowledge.store import sources as source_store

    key = row["namespace"], row["source_id"]
    if plan._scope_frozen and key not in plan._connected_pins:
        return False
    try:
        source = await source_store.latest_source(plan.org, row["namespace"], row["name"])
        if source is None or source.source_id != row["source_id"]:
            return False
        pinned = plan._connected_pins.get(key)
        if pinned is not None and (
            source.connection_id != pinned.connection_id
            or source.owner_subject != pinned.owner_subject
            or source.kind != pinned.kind
            or source.items != pinned.items
            or source.config != pinned.config
        ):
            return False
        await validate_indexed(source, plan._auth)
        if not plan._scope_frozen:
            plan._connected_pins[key] = copy.deepcopy(source)
        return True
    except Exception:  # noqa: BLE001 — one unverifiable connection admits no private leg
        return False


async def _assigned_mirror_eligible(
    plan: ReadPlan, row: dict[str, Any], bounds: dict[tuple[str, str], int]
) -> bool:
    """A source assigned to a worker subject admits its mirror copies while the
    registration this request first read is still the latest, mirrored and decodes, and
    the caller reads its namespace. Its bound goes to `bounds`."""
    from server.knowledge.store import sources as source_store

    key = row["namespace"], row["source_id"]
    if plan._scope_frozen and key not in plan._assigned_pins:
        return False
    try:
        auth = plan._auth
        if auth is None or current_auth() is not auth:
            return False
        source = await source_store.latest_source(plan.org, row["namespace"], row["name"])
        if (
            source is None
            or source.source_id != row["source_id"]
            or source.access != MIRRORED_ACCESS
        ):
            return False
        bound = copy_bound(source)
        pinned = plan._assigned_pins.get(key)
        if pinned is not None and pinned.version != source.version:
            return False
        await check_authorized(auth, Role.VIEWER, plan.org, row["namespace"])
        bounds[key] = bound
        if not plan._scope_frozen:
            plan._assigned_pins[key] = copy.deepcopy(source)
        return True
    except Exception:  # noqa: BLE001 — an unverifiable assignment admits no mirror leg
        return False


async def _reader_own_subject(plan: ReadPlan, auth: AuthInfo) -> str:
    """The reader's own sign-in subject in the plan's org, read once for this plan."""
    from server.knowledge.app import connected_accounts

    if plan._own_subject is None:
        try:
            owner_org, subject = await connected_accounts.own_subject(auth)
        except Exception:  # noqa: BLE001 — a reader without standing owns no worker source
            owner_org, subject = "", ""
        plan._own_subject = subject if owner_org == plan.org else ""
    return plan._own_subject


async def _reader_reading_subject(plan: ReadPlan, auth: AuthInfo) -> str:
    """The person whose connected accounts the reader reads live in the plan's org
    (`connected_accounts.reading_subject`), read once for this plan: the reader's own
    sign-in subject for any token but a personal agent token with `live_accounts`."""
    from server.knowledge.app import connected_accounts

    if not live_accounts_subject(auth):
        return await _reader_own_subject(plan, auth)
    if plan._reading_subject is None:
        try:
            reader_org, subject = await connected_accounts.reading_subject(auth)
        except Exception:  # noqa: BLE001 — a reader without standing reads no connected copy live
            reader_org, subject = "", ""
        plan._reading_subject = subject if reader_org == plan.org else ""
    return plan._reading_subject


async def _worker_copy_eligible(plan: ReadPlan, row: dict[str, Any]) -> bool:
    """A worker row's copies are read only by their owner, while the registration this
    request first read stays the latest, keeps copies, and its approval and the owner's
    worker account are current."""
    from server.knowledge.app import source_sync_worker
    from server.knowledge.app.mcp_worker_runtime import current_directory
    from server.knowledge.domain.mcp_worker_source import worker_copied
    from server.knowledge.store import sources as source_store

    key = row["namespace"], row["source_id"]
    if plan._scope_frozen and key not in plan._worker_pins:
        return False
    try:
        auth, directory = plan._auth, current_directory()
        if auth is None or current_auth() is not auth or directory is None:
            return False
        # A row the reader does not own costs no registry read.
        subject = await _reader_own_subject(plan, auth)
        if not subject or row.get("owner_subject") != subject:
            return False
        source = await source_store.latest_source(plan.org, row["namespace"], row["name"])
        if source is None or source.source_id != row["source_id"] or not worker_copied(source):
            return False
        pinned = plan._worker_pins.get(key)
        if pinned is not None and (
            source.connection_id != pinned.connection_id
            or source.owner_subject != pinned.owner_subject
            or source.worker_history != pinned.worker_history
        ):
            return False
        await check_authorized(auth, Role.VIEWER, plan.org, row["namespace"])
        # The pre-filter read the listed row; the registration read since must name the
        # same owner, so a listed row that disagrees with it admits nothing.
        if (plan.org, subject) != (source.org, source.owner_subject):
            return False
        if not await source_sync_worker.account_current(source, directory):
            return False
        if current_auth() is not auth:
            return False
        if not plan._scope_frozen:
            plan._worker_pins[key] = copy.deepcopy(source)
        return True
    except Exception:  # noqa: BLE001 — unverifiable worker authority admits no mirror leg
        return False


async def _presenter_rows(plan: ReadPlan, source_ids: set[str]) -> None:
    """Read the reader's own presenter row on each observed source of `source_ids` into
    the plan, each (org, source) once a request (`request_work.memo`), in one statement
    for those no plan of the request read yet: a plan that holds them already, or one
    `_refresh_scope` built from it, reads none. A plan with no reader, or no observed
    source, holds none."""
    if plan._presenting is not None:
        return
    reader = plan.reader
    if reader is None or not source_ids:
        plan._presenting = {}
        return
    spellings = person_spellings(reader.subject)
    # By (org, the reader's spellings, source id); None for a source they hold no row on.
    memo: dict[tuple[str, tuple[str, ...], str], presenter_store.PresenterRow | None] = (
        request_work.memo("knowledge.presenter_rows")
    )
    who = (plan.org, tuple(spellings))
    if missing := sorted(s for s in source_ids if (*who, s) not in memo):
        found = await presenter_store.own_rows(plan.org, missing, spellings)
        memo.update(((*who, s), found.get(s)) for s in missing)
    plan._presenting = {s: row for s in source_ids if (row := memo[(*who, s)]) is not None}


async def _feeds(
    org: str, rows_of: Mapping[tuple[str, str], Mapping[str, Any]]
) -> dict[tuple[str, str], FeedRow | None]:
    """The feed row of each of `rows_of`'s (mirror, source id) whose source keeps its
    permission evidence in a feed and whose mirror is a content namespace, read now in one
    Postgres statement (`permission_feeds.evidence`); none, with no statement, under the
    ClickHouse authority or with no such source. A mode left empty is `shared`, as the
    source registry reads it. A read that fails raises, and the plan admits nobody, as
    after a failed listing read."""
    if not pg.enabled():
        return {}
    wanted = [
        pair
        for pair, s in rows_of.items()
        if declares_feed(
            str(s.get("source_kind") or s.get("kind") or ""),
            str(s.get("credential_mode") or "shared"),
        )
    ]
    if not wanted:
        return {}
    return await feed_store.evidence(org, wanted)


async def _prepare(plan: ReadPlan, sources: list[dict[str, Any]], subject: str) -> None:
    sources, crawl_generations, bounds = await _eligible_sources(plan, sources)
    names = sorted({s["namespace"] for s in sources})
    mirrors = await mirrors_repo.mirrors_of(plan.org, names, live_only=True)
    by_original: dict[str, list[str]] = {}
    for mirror, original in mirrors.items():
        if is_mirror_name(mirror):
            by_original.setdefault(original, []).append(mirror)
    rows_of = {
        (by_original[s["namespace"]][0], s["source_id"]): s
        for s in sources
        if len(by_original.get(s["namespace"], [])) == 1
    }
    pairs = {pair: s["namespace"] for pair, s in rows_of.items()}
    if plan.bot is not None:
        principals = {pair: row_principals(s, plan.bot.labels) for pair, s in rows_of.items()}
        # A mapping reads as no person, whom their own delegation reads as: a stored user
        # Loom now knows as a person admits nothing.
        persons = await persons_among(plan.org, (e for m in principals.values() for e in m.emails))
        kept = {pair: m.without(persons) for pair, m in principals.items()}
        plan.mappings = {pair: m for pair, m in kept.items() if m != NO_MAPPING}
    plan.opted_in = frozenset(pair for pair, s in rows_of.items() if opts_in(s))
    plan.classified = frozenset(pair for pair, s in rows_of.items() if classifies(s))
    plan.recheck_ages = {pair: age for pair, s in rows_of.items() if (age := recheck_age(s))}
    plan.org_evidence = {
        pair: evidence
        for pair, s in rows_of.items()
        if (evidence := group_evidence_value(str(s.get("group_evidence") or ""))).org
    }
    # An assigned source's copies carry their own list's time, and an observed source's
    # are judged by the reader's own listing: no listing is read for either.
    assigned = {pair for pair, original in pairs.items() if (original, pair[1]) in bounds}
    observed_rows = {pair: s for pair, s in rows_of.items() if s.get("access") == OBSERVED_ACCESS}
    listed_pairs = [pair for pair in pairs if pair not in assigned and pair not in observed_rows]
    plan.feeds = await _feeds(plan.org, {pair: rows_of[pair] for pair in listed_pairs})
    rows = await store.listings(plan.org, [pair for pair in listed_pairs if pair not in plan.feeds])
    if plan._fixed_reader is not None:
        plan.reader = plan._fixed_reader
    else:
        plan.reader = await resolve_reader(plan.org, subject) if subject else None
    await _presenter_rows(plan, {pair[1] for pair in observed_rows})
    plan.observed = {
        pair: ObservedSource(
            pairs[pair], str(s["name"]), str(s.get("source_kind") or s.get("kind") or "")
        )
        for pair, s in observed_rows.items()
    }

    def admits_listing(r: dict[str, Any]) -> bool:
        # A listing of a paired source, one that counts for it (`listing_counts`).
        key = (r["namespace"], r["source_id"])
        return key in pairs and listing_counts(
            r, crawl_generations.get((pairs[key], r["source_id"]))
        )

    listed = {(r["namespace"], r["source_id"]): r["started_at"] for r in rows if admits_listing(r)}
    at = now()
    plan.listing_starts = {
        key: started
        for key, started in listed.items()
        if fresh(started, at, settings.knowledge_source_acl_stale_seconds)
    }
    held = {pair for pair in plan.feeds if plan.feed_holds(*pair, at=at)}
    plan.document_bounds = {pair: bounds[(pairs[pair], pair[1])] for pair in assigned}
    # Each assigned source's registration was pinned when it was found eligible.
    plan.identity_streams = frozenset(
        pair for pair in assigned if plan._assigned_pins[(pairs[pair], pair[1])].identity_stream
    )
    # An observed source joins the scope only for a reader whose own listing admits them
    # now; under `keeps_stale`, one whose last complete listing is past the bound joins
    # the sources whose copies are counted for it.
    # Under a bound group audience each person's own listing is judged per copy
    # (`audience_admission.admit`), so every observed source joins.
    presented = {
        pair
        for pair in observed_rows
        if plan.admission is not None or plan._presenter_fresh(pair[1], at)
    }
    plan.sources = {
        key: pairs[key] for key in (*plan.listing_starts, *held, *plan.document_bounds, *presented)
    }
    if plan.keeps_stale:
        plan.stale_sources = {key: pairs[key] for key in listed.keys() - plan.listing_starts.keys()}
        plan.stale_sources |= {pair: pairs[pair] for pair in plan.feeds.keys() - held}
        plan.stale_sources |= {
            pair: pairs[pair]
            for pair in observed_rows.keys() - presented
            if plan._presenter_fresh(pair[1], None)
        }
