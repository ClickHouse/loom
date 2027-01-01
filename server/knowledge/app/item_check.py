"""The per-item check a label's items are read through (docs/architecture/labels.md,
"Per-item entries"): whether each item's current list admits the request, as a read of
the item's mirror judges its copy.

An item names a mirror and a source URI. Each live mirror maps to the namespace it mirrors
(`mirrors.owners_of`); the request must reach that namespace (`authz.reach_among`, asked
for every namespace at once), and one read plan over the namespaces left then checks every
item as a fetch of a copy by its address checks it (`source_access.ReadPlan.check`): its
document still serves it, its source's listing is current, and its list admits the
reader. A copy shared with the whole org or by link is admitted to every reader its entry
admits, though search and listing show it only to a reader its list names
(`ReadPlan.discoverable`): a row derived from it is read by whoever may fetch it. An
audience-narrowed request gets a plain plan, which admits no item, unless a bot reads
under a group audience the item's source binds it to: then the item is admitted only when
its list admits every person the bindings name (`audience_admission`). The plan takes no
collection limit: of the items it admits, those whose collection sets a limit the
request's clamp refuses are answered apart with the limit's name
(`label_scope.ItemsChecked.clamped`), so the reader's own rows that carry them are still
read and the answer counts them and names the limit. For a count that serves no item
(`label_scope.counts_items`), the plan binds the sources it would serve without marking
the request as one that read a mirror, and checks the items as a read that counts what it
leaves out checks them (`ReadPlan.check_left_out`); it asks no source live, so a copy
past its source's recheck age, which only a live recheck serves, is not admitted
(`ReadPlan.past_age`). Either plan's first batch reads under the evidence it was just
prepared from (`source_access.prepare`'s `read_at_once`). The check is installed by
`server.wiring` and run by `namespace_labels.items_admitted`, once per distinct item per
request.

A write drawn from per-item reads asks which of its target's readers every item's list
admits (`check_for_readers`): the evidence that does not depend on the reader is read once
and each reader's own identity is judged against it, so the statements do not grow with
the readers checked. A decision's review asks the same of each of several items alone
(`readers_by_item`): who among some people each item's list admits, which item no list
check can judge, and nothing more. It also judges an item of a crawl-credential source
whose approval a read still honours, by its listing of the crawl's current generation, as
a read's plan admits that source's copies.

A disclosure reads more of each item (`collections_of`, `sources_of`, `disclosable`): the
collection its mirror mirrors, whose declassify role it needs, its document's title and
its source, and whether that source allows disclosure. Each is read once per request, and
a page of rows asks for all its items in one call, so it reads their documents together
and the controls of each distinct source once. A disclosure's preview and confirm read
them as decision statements with sequential consistency (`decision`), as the check reads
a mirror's collection; a row's facts and a list read them plainly, since the decision
reads them again, and a plain read never answers a decision's.

Which items left Loom (`gone`) depends on no reader: a mirror removed, a document deleted, or
a source removed. Both it and the evidence a check reads (`_evidence`) take these facts from
one read of the items (`_facts`), whose sources are the registrations a read's plan binds,
observed ones included. A check for readers also refuses an item whose listing is stale,
which the next sync may freshen, one whose source reads under a credential other than a
shared one, whose copies a read may still admit to some reader (its owner, its worker's
readers), and one of an observed source, which no source listing vouches for and which its
presenters read: none of them is gone. The label item upkeep lists the rows that carry a
gone item for the people who may delete them, and that delete asks again; neither decides
a read.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.auth import authz, reader_identity
from server.auth.reader_identity import ReaderIdentity
from server.core import ch, label_scope, per_item_scope, pg, request_work
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.label_scope import ItemRef, ItemsChecked
from server.core.logging_config import log_value
from server.knowledge.app import source_access
from server.knowledge.domain import group_cap
from server.knowledge.domain.access_list import AccessList, allows, from_json
from server.knowledge.domain.document_access import fresh, source_id
from server.knowledge.domain.group_cap import SourceKey
from server.knowledge.domain.source_controls import disclosure_of
from server.knowledge.domain.sources import GroupEvidence, group_evidence_value
from server.knowledge.store import mirrors as mirrors_repo
from server.knowledge.store import source_access as store
from server.knowledge.store import source_controls as controls_store
from server.settings import settings

log = logging.getLogger(__name__)

# The items one plan check reads, as a mirror read's bounded batch.
# not a setting: the statement size of one plan check, the same on every deployment
CHECK_BATCH: Final = 500
# The per-item scope a check for a count prepares its plan under: one that serves no item
# and counts, so the plan binds the sources it would serve and marks nothing.
_COUNTS: Final = per_item_scope.PerItemScope(
    per_item_scope.Items.NONE, per_item_scope.Rows.NONE, counts=True
)


async def check(org: str, items: Sequence[ItemRef]) -> ItemsChecked | None:
    """The items of `items` whose current list admits the current request, those of them
    whose collection, the namespace their mirror mirrors, sets a limit the request's
    clamp refuses answered as `clamped`, each with that limit's name
    (`source_access.refused_collections`); None when an answer could not be verified (a
    namespace's reach unverified, a plan unread or a failed read), which admits none. A
    failed read of the limits raises, which admits none too. The collections a platform
    grant admitted the caller on are noted for the call, and named by item in the answer
    (`ItemsChecked.platform`), so a caller that keeps the answer for the request notes them
    again wherever it uses it."""
    by_mirror: dict[str, list[ItemRef]] = defaultdict(list)
    for item in dict.fromkeys(items):
        by_mirror[item.mirror].append(item)
    if not by_mirror:
        return ItemsChecked(frozenset())
    owners = await collections_of(org, by_mirror)
    held: set[tuple[str, str]] = set()
    try:
        with request_work.platform_access_held() as held:
            readable = await authz.reach_among(org, owners.values())
            checked = (
                None if readable is None else await _admitted(org, by_mirror, owners, readable)
            )
    finally:
        for pair in sorted(held):
            request_work.note_platform_access(*pair)
    if checked is None or not held:
        return checked
    platform = {
        i: owners[m]
        for m, its in by_mirror.items()
        if (org, owners.get(m, "")) in held
        for i in its
    }
    return checked._replace(platform=platform)


async def _admitted(
    org: str, by_mirror: Mapping[str, list[ItemRef]], owners: Mapping[str, str], readable: set[str]
) -> ItemsChecked | None:
    """`check`'s answer for the items of each mirror of `by_mirror`, whose collections are
    `owners`, of which the request reaches `readable`."""
    wanted = [i for m, held in sorted(by_mirror.items()) if owners.get(m) in readable for i in held]
    if not wanted:
        return ItemsChecked(frozenset())
    counted = label_scope.counts_items()
    plan = await _plan(org, sorted(readable), counted=counted)
    if plan is None:
        return None
    check_batch = plan.check_left_out if counted else plan.check
    admitted: set[ItemRef] = set()
    for start in range(0, len(wanted), CHECK_BATCH):
        batch = wanted[start : start + CHECK_BATCH]
        found = await check_batch(
            [{"namespace": i.mirror, "source_uri": i.source_uri, "revision": 0} for i in batch],
            chunks=False,
        )
        if plan.failed or plan.unread:
            return None
        admitted.update(
            ItemRef(a.document["namespace"], a.document["source_uri"])
            for a in found
            if not (counted and plan.past_age(a))
        )
    refused = await source_access.refused_collections(
        org, sorted({owners[i.mirror] for i in admitted})
    )
    clamped = {i: limit for i in admitted if (limit := refused.get(owners[i.mirror]))}
    return ItemsChecked(frozenset(admitted.difference(clamped)), clamped)


async def _plan(org: str, namespaces: list[str], *, counted: bool) -> source_access.ReadPlan | None:
    """The plan the items are checked by: the request's own, or for a count one that serves
    no copy (`_COUNTS`), whose sources are `left_out_sources`; None when that one could not
    be read. The check reads under it at once, so its first batch takes the evidence read
    here (`read_at_once`)."""
    if not counted:
        return await source_access.prepare(org, namespaces, clamps=False, read_at_once=True)
    with per_item_scope.bound(_COUNTS):
        plan = await source_access.prepare(
            org, namespaces, counts_left_out=True, clamps=False, read_at_once=True
        )
        return None if per_item_scope.uncounted() else plan


async def collections_of(
    org: str, mirrors: Iterable[str], *, decision: bool = True
) -> dict[str, str]:
    """The namespace each live mirror of `mirrors` copies: the one an item of it is checked
    against, whose per-item limits bound a read of it, and whose declassify role a
    disclosure of it needs. A mirror no live registration names is left out. Each mirror
    is read once per request: as a decision statement with sequential consistency, since
    which namespace's reach an item is checked against decides access, or plainly without
    `decision` (a row's facts and a list, which a disclosure's decision reads again)."""
    wanted = set(mirrors)
    memo: dict[tuple[str, str], str] = _memo("knowledge.collections_of", decision)
    if missing := sorted(m for m in wanted if (org, m) not in memo):
        with _reads(decision):
            named = await mirrors_repo.owners_of([(org, m) for m in missing], live_only=True)
        memo.update(((org, m), named.get((org, m), "")) for m in missing)
    return {m: memo[(org, m)] for m in wanted if memo[(org, m)]}


@contextmanager
def _reads(decision: bool) -> Iterator[None]:
    """The scope of a read whose answer a `decision` stands on: decision statements with
    sequential consistency, plain reads otherwise."""
    if not decision:
        yield
        return
    with ch.decision_reads(), ch.sequential_reads():
        yield


def _memo(name: str, decision: bool) -> dict[Any, Any]:
    """The request's memo `name` of reads of one kind: a decision's never holds a plain
    read's answer."""
    return request_work.memo(f"{name}.decision" if decision else name)


async def refused_mirrors(org: str, mirrors: Collection[str]) -> dict[str, str]:
    """Each of `mirrors` whose collection's limit the request's clamp refuses the caller,
    with that limit's name (`source_access.refused_collections`). Reads no mirror's
    collection under a scope no limit clamps. A failed read raises."""
    if not per_item_scope.current().clamp or not mirrors:
        return {}
    owners = await collections_of(org, mirrors)
    refused = await source_access.refused_collections(org, sorted(set(owners.values())))
    return {m: refused[ns] for m, ns in owners.items() if ns in refused}


async def gone(org: str, items: Sequence[ItemRef]) -> frozenset[ItemRef]:
    """The items of `items` that left Loom, which no list admits again whoever reads: the
    retired marker of a set that loads short (an erasure or a privacy removal took an item
    of it), and each item `_Facts.key` holds no key for. An item whose listing is stale, or
    whose list admits nobody, is not gone: the next sync may admit readers again; nor is
    one whose source reads under a credential other than a shared one, or is observed,
    which a read may admit to some reader though a check for readers refuses it. Reads no
    reader and decides no read (`check` does); raises what a read raises."""
    left = {i for i in items if i == label_scope.RETIRED_ITEM}
    rest = [i for i in dict.fromkeys(items) if i not in left]
    if rest:
        facts = await _facts(org, rest)
        left.update(i for i in rest if facts.key(i) is None)
    return frozenset(left)


@dataclass(frozen=True, slots=True)
class _Facts:
    """What a read of some items found, whoever reads them: the namespace each live mirror
    copies, the active mirrored and observed registrations of those namespaces a read
    joins, by (namespace, source id), and the current document at each item's address that
    still serves it."""

    owner_of: Mapping[str, str]
    sources: Mapping[tuple[str, str], Mapping[str, Any]]
    docs: Mapping[tuple[str, str], Mapping[str, Any]]

    def key(self, item: ItemRef) -> SourceKey | None:
        """The (mirror, source id) `item` is read under; None when it left Loom: its mirror
        is not live, its document no longer serves it, or its source is no longer an active
        mirrored or observed registration of the namespace its mirror copies."""
        namespace = self.owner_of.get(item.mirror)
        doc = self.docs.get((item.mirror, item.source_uri))
        if namespace is None or doc is None:
            return None
        sid = source_id(doc["source_uri"], doc["tags"])
        return (item.mirror, sid) if (namespace, sid) in self.sources else None

    def source(self, key: SourceKey) -> Mapping[str, Any]:
        """The registration of the source of `key`, one `key` answered."""
        mirror, sid = key
        return self.sources[(self.owner_of[mirror], sid)]


async def _facts(org: str, items: Sequence[ItemRef]) -> _Facts:
    """The facts of `items` (`_Facts`): their live mirrors, then the sources of the
    namespaces those copy and the documents of the items in them; nothing more once no
    mirror is live."""
    named = await mirrors_repo.owners_of(
        [(org, m) for m in sorted({i.mirror for i in items})], live_only=True
    )
    owner_of = {mirror: namespace for (_, mirror), namespace in named.items()}
    live = sorted({(i.mirror, i.source_uri) for i in items if i.mirror in owner_of})
    if not live:
        return _Facts(owner_of, {}, {})
    # The registrations a read's plan joins (`source_access.prepare`), whatever their
    # credential mode, observed ones included: some reader may still read an item of any
    # of them.
    sources = await store.active_sources(
        org,
        sorted(set(owner_of.values())),
        workers=settings.knowledge_source_worker_copies_enabled,
        observed=True,
    )
    registered = {(r["namespace"], r["source_id"]): r for r in sources}
    return _Facts(owner_of, registered, await _documents(org, live))


# One item's list and the (mirror, source id) whose group evidence it reads.
_Evidence = tuple[AccessList, SourceKey]
# A group entry of an item's source, as its membership rows key it: (mirror, source id, group).
_Group = tuple[str, str, str]


async def check_for_readers(
    org: str,
    items: Sequence[ItemRef],
    people: Iterable[str],
    *,
    stop_at_refusal: bool = False,
    identities: dict[str, ReaderIdentity | None] | None = None,
) -> frozenset[str] | None:
    """The people of `people` (subjects) whom every item's current list admits, as a
    fetch of the item by its address admits a reader: its document still serves it, its
    source's listing is current, and its list admits the reader's own verified identity
    (owner, email, domain, or a group whose membership was read within
    `knowledge_source_acl_stale_seconds`, the org identity source's for a source that
    declares it, and that the source's over-cap row does not hold back from the reader).
    An item of a source that is not a shared-credential mirrored one, or whose listing is
    stale, admits nobody. The evidence that does not depend on the reader is read once,
    every reader and every list's owner is resolved in one batch
    (`reader_identity.resolve_readers`, two statements per form field's worth of their
    subjects, never one per person: an owner is matched by the handle it is read as) and
    the lists' groups in one read (`_group_rows`). `identities` holds the subjects a
    caller's earlier checks resolved, and takes those this one resolves, so a caller that
    checks several item sets against the same people resolves each once. Items that share
    a list under one source are judged once per reader. With `stop_at_refusal`, the
    answer stops at the first person an item refuses. It decides an outcome only: nothing
    is served or recorded. None when the evidence could not be read."""
    wanted = list(dict.fromkeys(people))
    distinct = list(dict.fromkeys(items))
    if not distinct or not wanted:
        return frozenset(wanted)
    judged = await _judged(org, distinct, wanted, identities, every=True)
    if judged is None:
        return None
    if None in judged.evidence:
        return frozenset()
    lists = list(dict.fromkeys(e for e in judged.evidence if e is not None))
    at = source_access.now()
    admitted: set[str] = set()
    for person in wanted:
        if judged.admits(lists, person, at):
            admitted.add(person)
        elif stop_at_refusal:
            break
    return frozenset(admitted)


class ItemReaders(NamedTuple):
    """Of the people asked about one item (`readers_by_item`), those its list admits, and
    those it refuses whose identity could not be resolved (`resolve_readers` answers None
    past its row bound, or for rows of several people): such a person is admitted only by
    a list open to anyone, so a refusal proves nothing of them."""

    admitted: frozenset[str]
    unresolved: frozenset[str] = frozenset()


async def readers_by_item(
    org: str,
    people: Mapping[ItemRef, Collection[str]],
    *,
    first_only: bool = False,
) -> dict[ItemRef, ItemReaders] | None:
    """For each item of `people`, those of its people (subjects or emails) its current
    list admits, and those it refuses whose identity could not be resolved, judged as
    `check_for_readers` judges one item, with the evidence of every item read once: the
    statements grow with neither the items nor the people. `first_only`: at most one
    admitted person an item, for a caller that asks whether the list admits anyone; the
    people after it are not judged. An item the check admits nobody to whatever their
    identity (it left Loom, its source reads under a credential other than a shared one or
    a crawl one whose approval a read honours, or its listing is stale) is left out, so
    its caller tells a list that refuses everyone from one it cannot judge. Items that
    share a list under one source judge each person once. None when the evidence could
    not be read."""
    distinct = list(people)
    if not distinct:
        return {}
    wanted = list(dict.fromkeys(p for item in distinct for p in people[item]))
    judged = await _judged(org, distinct, wanted, None, every=False)
    if judged is None:
        return None
    at = source_access.now()
    held: dict[str, Mapping[SourceKey, Mapping[str, datetime]]] = {}
    verdicts: dict[tuple[_Evidence, str], bool] = {}

    def admits(evidence: _Evidence, person: str) -> bool:
        if (evidence, person) not in verdicts:
            if person not in held:
                held[person] = judged.held(person, at)
            verdicts[(evidence, person)] = judged.admits([evidence], person, at, held=held[person])
        return verdicts[(evidence, person)]

    out: dict[ItemRef, ItemReaders] = {}
    for item, evidence in zip(distinct, judged.evidence, strict=True):
        if evidence is None:
            continue
        admitted: list[str] = []
        unresolved: list[str] = []
        for person in dict.fromkeys(people[item]):
            if admits(evidence, person):
                admitted.append(person)
                if first_only:
                    break
            elif judged.known.get(person) is None:
                unresolved.append(person)
        out[item] = ItemReaders(frozenset(admitted), frozenset(unresolved))
    return out


@dataclass(frozen=True)
class _Judged:
    """What a check for readers read once for every reader: each item's evidence (None for
    an item that admits nobody), the readers and the lists' owners resolved, and the group
    rows indexed (`_Membership`)."""

    evidence: list[_Evidence | None]
    known: Mapping[str, ReaderIdentity | None]
    owners: Mapping[str, str]
    members: _Membership

    def held(self, person: str, at: datetime) -> Mapping[SourceKey, Mapping[str, datetime]]:
        """The groups that admit `person`, by source (`_Membership.admitting`)."""
        reader = self.known.get(person)
        return self.members.admitting(reader, at) if reader is not None else {}

    def admits(
        self,
        lists: Sequence[_Evidence],
        person: str,
        at: datetime,
        *,
        held: Mapping[SourceKey, Mapping[str, datetime]] | None = None,
    ) -> bool:
        """Whether every list of `lists` admits `person` (`_admits_all`)."""
        groups = self.held(person, at) if held is None else held
        return _admits_all(lists, self.known.get(person), groups, self.owners)


async def _judged(
    org: str,
    items: Sequence[ItemRef],
    people: Sequence[str],
    identities: dict[str, ReaderIdentity | None] | None,
    *,
    every: bool,
) -> _Judged | None:
    """The evidence of `items` and what judging `people` against it reads; with `every`,
    nothing past the items' facts once one of them admits nobody, since every item must
    admit a reader (`check_for_readers`), and else an item of a crawl-credential source
    judged too (`readers_by_item`). None when a read failed."""
    known = {} if identities is None else identities
    try:
        # Decision statements: a wrong read stores a row for a reader its items refuse.
        with ch.decision_reads(), ch.sequential_reads(), private_work():
            found, declared = await _evidence(org, items, every=every)
            evidence = [e for e in found if e is not None]
            if not evidence or (every and len(evidence) < len(found)):
                return _Judged(found, known, {}, _Membership.of([], []))
            named = sorted({a.owner for a, _ in evidence if a.owner})
            if asked_for := [s for s in dict.fromkeys([*people, *named]) if s not in known]:
                known.update(await reader_identity.resolve_readers(org, asked_for))
            emails = frozenset(e for p in people if (r := known.get(p)) for e in r.emails)
            groups, asked = await _group_rows(org, evidence, declared, emails)
    except Exception as e:  # noqa: BLE001 — unreadable evidence admits nobody and judges no item: None
        log.warning("reader check of org %s unread: %s", log_value(org), error_summary(e))
        return None
    # An owner not resolved to one person matches no reader.
    owners = {o: r.subject for o in named if (r := known.get(o)) is not None}
    return _Judged(found, known, owners, _Membership.of(groups, asked))


async def _evidence(
    org: str, items: Sequence[ItemRef], *, every: bool
) -> tuple[list[_Evidence | None], dict[SourceKey, GroupEvidence]]:
    """Each item's list with the (mirror, source id) it is read under, None for an item
    that admits nobody: it left Loom (`_Facts.key`), its source reads under a credential
    other than a shared one (with `every`) or than a shared one or a crawl one whose
    approval a read honours (`_crawl_generations`), or its source's listing is stale, a
    crawl's of another generation (`source_access.listing_counts`) or, for an observed
    source, which its presenters' own listings list, absent; and the group evidence of each
    source those lists are read under that declares `group_evidence: org`. With `every`,
    every item is None once one of them is, and no listing is read."""
    facts = await _facts(org, items)
    keys = [facts.key(i) for i in items]
    crawls = {} if every else await _crawl_generations(org, facts, keys)
    judged = sorted(
        {k for k in keys if k is not None and (_credential(facts, k) == "shared" or k in crawls)}
    )
    if every and len(judged) < len(set(keys)):
        return [None] * len(items), {}
    at = source_access.now()
    bound = settings.knowledge_source_acl_stale_seconds
    current = {
        key
        for r in (await store.listings(org, judged) if judged else [])
        if (key := (r["namespace"], r["source_id"])) in judged
        and source_access.listing_counts(r, crawls.get(key))
        and fresh(r["started_at"], at, bound)
    }
    out: list[_Evidence | None] = [
        (from_json(facts.docs[(i.mirror, i.source_uri)].get("access_json") or ""), key)
        if key in current
        else None
        for i, key in zip(items, keys, strict=True)
    ]
    declared = {
        (m, sid): evidence
        for m, sid in sorted(current)
        if (
            evidence := group_evidence_value(
                str(facts.source((m, sid)).get("group_evidence") or "")
            )
        ).org
    }
    return out, declared


def _credential(facts: _Facts, key: SourceKey) -> str:
    """The credential mode the source of `key` reads under."""
    return str(facts.source(key).get("credential_mode", "shared"))


async def _crawl_generations(
    org: str, facts: _Facts, keys: Sequence[SourceKey | None]
) -> dict[SourceKey, str]:
    """The current crawl generation of each crawl-credential source among `keys` whose
    indexed copies its approval still lets a read serve (`source_access.indexed_crawl`, as
    a read's plan finds the source eligible); a source that fails the check, or whose
    registration changed since its row, is absent and judges no item."""
    out: dict[SourceKey, str] = {}
    for key in sorted({k for k in keys if k is not None and _credential(facts, k) == "crawl"}):
        try:
            source = await source_access.indexed_crawl(org, facts.source(key))
        except Exception:  # noqa: BLE001 — an unverifiable crawl authority judges no item
            continue
        if source is not None:
            out[key] = source.crawl_generation
    return out


async def _documents(
    org: str, addresses: list[tuple[str, str]]
) -> dict[tuple[str, str], Mapping[str, Any]]:
    """The current document at each address that still serves it, by address: the
    registry's heads under Postgres, the documents' rows otherwise."""
    if pg.enabled():
        heads = await store.heads(org, addresses)
        return {
            a: h.row
            for a, h in heads.items()
            if not h.serving.deleted and h.row.get("revision") == h.serving.revision
        }
    rows = await store.metadata(org, addresses)
    return {
        (r["namespace"], r["source_uri"]): r
        for r in rows
        if r.get("org") == org and r.get("superseded_at") is None
    }


async def _group_rows(
    org: str,
    evidence: Sequence[_Evidence],
    declared: dict[SourceKey, GroupEvidence],
    emails: frozenset[str],
) -> tuple[list[dict[str, Any]], list[_Group]]:
    """The membership rows of every group the lists name, under each item's source (the
    org identity source's for one that `declared` holds, `source_access.org_groups`), with
    each source's over-cap row, in one read for every reader: each row names which of the
    readers' `emails` it lists (`named`), and no other member leaves the store. Beside
    them, the rows the read asked for. Nothing for no group or no email."""
    wanted = sorted({(m, sid, g) for access, (m, sid) in evidence for g in access.groups})
    if not wanted or not emails:
        return [], []
    return await source_access.org_groups(org, wanted, declared, emails, named=True)


@dataclass(frozen=True)
class _Membership:
    """The group rows read once for every reader (`_group_rows`), indexed once: each row
    as `group_cap.admission` judges it for a reader it names (`holds` true), each over-cap
    row also as it judges it for one it does not, and the rows that name each email. A
    reader then costs a lookup per email: no statement, and no copy of a row."""

    held: tuple[Mapping[str, Any], ...]
    # The over-cap rows by index, `holds` false: such a row's read time bounds its
    # source's groups for every reader, named or not.
    unheld_caps: Mapping[int, Mapping[str, Any]]
    by_email: Mapping[str, tuple[int, ...]]
    asked: tuple[_Group, ...]

    @classmethod
    def of(cls, rows: Sequence[Mapping[str, Any]], asked: Iterable[_Group]) -> _Membership:
        by_email: defaultdict[str, list[int]] = defaultdict(list)
        for i, row in enumerate(rows):
            for email in row["named"]:
                by_email[email].append(i)
        return cls(
            held=tuple({**row, "holds": True} for row in rows),
            unheld_caps={
                i: {**row, "holds": False}
                for i, row in enumerate(rows)
                if row["group"] == group_cap.CAP_GROUP
            },
            by_email={email: tuple(found) for email, found in by_email.items()},
            asked=tuple(asked),
        )

    def admitting(
        self, reader: ReaderIdentity, at: datetime, bound_s: int | None = None
    ) -> dict[SourceKey, dict[str, datetime]]:
        """The groups that admit `reader`, by source: a group whose row names one of their
        emails and was read within `bound_s` (by default
        `knowledge_source_acl_stale_seconds`) of `at`, of a source whose over-cap row
        neither names them nor every reader (`group_cap.admission`). A row that names none
        of their emails and is no over-cap row admits nothing, so it is not judged; the
        rest keep their read order."""
        holding = {i for email in reader.emails for i in self.by_email.get(email, ())}
        mine = [
            self.held[i] if i in holding else self.unheld_caps[i]
            for i in sorted(holding.union(self.unheld_caps))
        ]
        bound = int(settings.knowledge_source_acl_stale_seconds) if bound_s is None else bound_s
        judged = group_cap.admission(mine, requested=self.asked, bound_s=lambda _key: bound, now=at)
        return judged.admitting()


async def lists_admitting(
    org: str,
    key: SourceKey,
    lists: Sequence[AccessList],
    people: Iterable[str],
    *,
    evidence: GroupEvidence,
    bound_s: int,
    most: int,
    identities: dict[str, ReaderIdentity | None] | None = None,
) -> list[frozenset[str]] | None:
    """For each of `lists`, access lists of one source's copies (`key`: its mirror and
    source id, `evidence` its group evidence declaration), which of `people` (subjects or
    verified addresses) it admits, as a fetch of a copy under it admits a reader: by
    owner, email, domain, or a group whose membership was read within `bound_s` (the
    source's, `source_access.membership_bound_s`; 0 trusts none) and that the source's
    over-cap row does not hold back. Every person and owner is resolved in one batch, and
    `identities`, when given, holds those a caller resolved and takes those this
    resolves; the groups are read once for every person (`_group_rows`); the judging,
    which grows as the people times the lists and the group rows, runs on a worker
    thread. It decides a dry run's counts and which copies a bot's read under a group
    audience serves (`audience_admission.people_admitted`, which runs it as decision
    reads), and records nothing. None when the evidence could not be read, or when the
    judging would pass `most` steps, which admits no one: a dry run counts nothing and a
    read refuses."""
    wanted = list(dict.fromkeys(people))
    if not lists or not wanted:
        return [frozenset() for _ in lists]
    evidence_of = [(access, key) for access in lists]
    named = sorted({a.owner for a in lists if a.owner})
    known = {} if identities is None else identities
    try:
        # A dry run's count, which no confirm reads, is no decision read.
        with ch.sequential_reads(), private_work():
            if asked_for := [s for s in dict.fromkeys([*wanted, *named]) if s not in known]:
                known.update(await reader_identity.resolve_readers(org, asked_for))
            emails = frozenset(e for p in wanted if (r := known.get(p)) for e in r.emails)
            declared = {key: evidence} if evidence.org else {}
            rows, asked = (
                await _group_rows(org, evidence_of, declared, emails) if bound_s > 0 else ([], [])
            )
    except Exception as e:  # noqa: BLE001 — unreadable evidence admits no one: None
        log.warning("list check of org %s unread: %s", log_value(org), error_summary(e))
        return None
    if len(wanted) * (len(lists) + len(rows)) > most:
        return None
    owners = {o: r.subject for o in named if (r := known.get(o)) is not None}
    at = source_access.now()
    return await asyncio.to_thread(
        _lists_judged, key, lists, wanted, known, (rows, asked, owners), at, bound_s
    )


def _lists_judged(
    key: SourceKey,
    lists: Sequence[AccessList],
    people: Sequence[str],
    identities: Mapping[str, ReaderIdentity | None],
    read: tuple[list[dict[str, Any]], list[_Group], Mapping[str, str]],
    at: datetime,
    bound_s: int,
) -> list[frozenset[str]]:
    """`lists_admitting`'s judging, pure: for each of `lists`, all under the one source
    `key`, which of `people` it admits, from the membership rows, the groups asked and
    the owners `read` holds. A person's groups are judged once, for every list."""
    rows, asked, owners = read
    members = _Membership.of(rows, asked)
    admitted: list[set[str]] = [set() for _ in lists]
    for person in people:
        reader = identities.get(person)
        groups = (
            frozenset(members.admitting(reader, at, bound_s).get(key, {}))
            if reader is not None
            else frozenset()
        )
        for i, access in enumerate(lists):
            if _admits(access, reader, groups, owners):
                admitted[i].add(person)
    return [frozenset(a) for a in admitted]


def _admits_all(
    evidence: Sequence[_Evidence],
    reader: ReaderIdentity | None,
    held: Mapping[SourceKey, Mapping[str, datetime]],
    owners: Mapping[str, str],
) -> bool:
    """Whether every item's list admits `reader`, each group counted when it admits the
    reader under the item's own source (`_Membership.admitting`)."""
    return all(
        _admits(access, reader, frozenset(held.get(key, {})), owners) for access, key in evidence
    )


def _admits(
    access: AccessList,
    reader: ReaderIdentity | None,
    groups: frozenset[str],
    owners: Mapping[str, str],
) -> bool:
    """Whether `access` admits `reader` (None: a person not resolved, whom only a list open
    to anyone admits) by subject, owner (`owners` maps a list's owner to its subject),
    email, domain, or one of the `groups` that admit them under the list's source."""
    if reader is None:
        return allows(access, subject="")
    return allows(
        access,
        subject=reader.subject,
        canonical_owner=owners.get(access.owner, ""),
        emails=reader.emails,
        domains=reader.domains,
        groups=groups,
    )


# --- What a disclosure reads of its items -------------------------------------------


@dataclass(frozen=True, slots=True)
class ItemSource:
    """What a disclosure reads of one item: its document's title, its source's name (''
    when the collection its mirror mirrors no longer registers the source) and whether
    that source allows disclosure."""

    title: str
    source: str
    discloses: bool


async def sources_of(
    org: str, items: Sequence[ItemRef], *, decision: bool = False
) -> dict[ItemRef, ItemSource]:
    """What a disclosure reads of each item (`ItemSource`); an item whose mirror is no
    longer live or whose document no longer serves it is left out. The documents are read
    once per item and each source's controls once, per request, as decision statements
    with `decision`. Raises what a read raises."""
    memo: dict[tuple[str, ItemRef], ItemSource | None] = _memo("knowledge.item_sources", decision)
    wanted = list(dict.fromkeys(items))
    if missing := [i for i in wanted if (org, i) not in memo]:
        owners = await collections_of(org, {i.mirror for i in missing}, decision=decision)
        collections = {i: owners[i.mirror] for i in missing if i.mirror in owners}
        with _reads(decision):
            docs = await _documents(org, sorted({(i.mirror, i.source_uri) for i in collections}))
        found: dict[ItemRef, tuple[str, str, str]] = {}
        for item, collection in collections.items():
            doc = docs.get((item.mirror, item.source_uri))
            if doc is not None:
                sid = source_id(doc["source_uri"], doc["tags"])
                found[item] = (collection, str(doc.get("title") or ""), sid)
        sources = await _sources(
            org, {(c, sid) for c, _, sid in found.values() if sid}, decision=decision
        )
        for item in missing:
            if (held := found.get(item)) is None:
                memo[(org, item)] = None
                continue
            collection, title, sid = held
            name, discloses = sources.get((collection, sid), ("", False))
            memo[(org, item)] = ItemSource(title, name, discloses)
    return {i: source for i in wanted if (source := memo[(org, i)]) is not None}


async def disclosable(
    org: str, items: Sequence[ItemRef], *, decision: bool = False
) -> frozenset[ItemRef]:
    """The items of `items` whose source allows disclosure (`sources_of`): a registered
    source whose `disclosure` control is not `off`. Raises what a read raises, so the
    rights check tells a source that cannot be read from one that allows no disclosure."""
    found = await sources_of(org, items, decision=decision)
    return frozenset(i for i, held in found.items() if held.discloses)


async def _sources(
    org: str, wanted: set[tuple[str, str]], *, decision: bool
) -> dict[tuple[str, str], tuple[str, bool]]:
    """Each (collection, source id)'s name and whether it allows disclosure, each read once
    per request: a source the collection no longer registers is named '' and allows none."""
    memo: dict[tuple[str, str, str], tuple[str, bool]] = _memo(
        "knowledge.source_disclosure", decision
    )
    if missing := sorted(s for s in wanted if (org, *s) not in memo):
        with _reads(decision):
            registered = await store.active_sources(org, sorted({n for n, _ in missing}))
            name_of = {
                (str(r["namespace"]), str(r["source_id"])): str(r["name"]) for r in registered
            }
            keys = [(n, name_of[(n, sid)]) for n, sid in missing if (n, sid) in name_of]
            rows = await controls_store.read_controls_across(org, keys)
        for namespace, sid in missing:
            name = name_of.get((namespace, sid), "")
            option = disclosure_of(rows.get((namespace, name)), sid) if name else "off"
            memo[(org, namespace, sid)] = (name, option != "off")
    return {s: memo[(org, *s)] for s in wanted}
