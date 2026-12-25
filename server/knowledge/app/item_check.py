"""The per-item check a label's items are read through (docs/architecture/labels.md,
"Per-item entries"): whether each item's current list admits the request, as a read of
the item's mirror judges its copy.

An item names a mirror and a source URI. Each live mirror maps to the namespace it mirrors
(`mirrors.owners_of`); the request must reach that namespace (`authz.row_reach`), and
one read plan over the namespaces left then checks every item as a fetch of a copy by its
address checks it (`source_access.ReadPlan.check`): its document still serves it, its
source's listing is current, and its list admits the reader. A copy shared with the whole
org or by link is admitted to every reader its entry admits, though search and listing
show it only to a reader its list names (`ReadPlan.discoverable`): a row derived from it
is read by whoever may fetch it. An audience-narrowed request gets a plain plan, which
admits no item. The check is installed by `server.wiring` and run by
`namespace_labels.items_admitted`, once per distinct item per request.

A write drawn from per-item reads asks which of its target's readers every item's list
admits (`check_for_readers`): the evidence that does not depend on the reader is read once
and each reader's own identity is judged against it, so the statements do not grow with
the readers checked.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.auth import authz, reader_identity
from server.auth.aliases import canonical_subject
from server.auth.reader_identity import ReaderIdentity
from server.core import ch, pg
from server.core.diagnostics import private_work
from server.core.label_scope import ItemRef
from server.knowledge.app import source_access
from server.knowledge.domain.access_list import AccessList, allows, from_json
from server.knowledge.domain.document_access import fresh, source_id
from server.knowledge.store import mirrors as mirrors_repo
from server.knowledge.store import source_access as store
from server.settings import settings

# The items one plan check reads, as a mirror read's bounded batch.
# not a setting: the statement size of one plan check, the same on every deployment
CHECK_BATCH: Final = 500


async def check(org: str, items: Sequence[ItemRef]) -> frozenset[ItemRef] | None:
    """The items of `items` whose current list admits the current request; None when an
    answer could not be verified (a namespace's reach unverified, a plan unread or a
    failed read), which admits none."""
    by_mirror: dict[str, list[ItemRef]] = defaultdict(list)
    for item in dict.fromkeys(items):
        by_mirror[item.mirror].append(item)
    if not by_mirror:
        return frozenset()
    # Which namespace's reach an item is checked against decides access: a decision read.
    with ch.decision_reads(), ch.sequential_reads():
        named = await mirrors_repo.owners_of([(org, m) for m in by_mirror], live_only=True)
    owners = {mirror: namespace for (_, mirror), namespace in named.items()}
    readable: set[str] = set()
    for namespace in sorted(set(owners.values())):
        reach = await authz.row_reach(org, namespace)
        if reach is None:
            return None
        if reach:
            readable.add(namespace)
    wanted = [i for m, held in sorted(by_mirror.items()) if owners.get(m) in readable for i in held]
    if not wanted:
        return frozenset()
    plan = await source_access.prepare(org, sorted(readable))
    admitted: set[ItemRef] = set()
    for start in range(0, len(wanted), CHECK_BATCH):
        batch = wanted[start : start + CHECK_BATCH]
        found = await plan.check(
            [{"namespace": i.mirror, "source_uri": i.source_uri, "revision": 0} for i in batch],
            chunks=False,
        )
        if plan.failed or plan.unread:
            return None
        admitted.update(ItemRef(a.document["namespace"], a.document["source_uri"]) for a in found)
    return frozenset(admitted)


# One item's list and the (mirror, source id) whose group evidence it reads.
_Evidence = tuple[AccessList, tuple[str, str]]


async def check_for_readers(
    org: str, items: Sequence[ItemRef], people: Iterable[str], *, stop_at_refusal: bool = False
) -> frozenset[str] | None:
    """The people of `people` (subjects) whom every item's current list admits, as a
    fetch of the item by its address admits a reader: its document still serves it, its
    source's listing is current, and its list admits the reader's own verified identity
    (owner, email, domain, or a group read within `knowledge_source_acl_stale_seconds`).
    An item of a source that is not a shared-credential mirrored one, or whose listing is
    stale, admits nobody. The evidence that does not depend on the reader is read once,
    every reader is resolved in one batch (`reader_identity.resolve_readers`) and the lists'
    groups in one read, so the statements do not grow with the people checked. With
    `stop_at_refusal`, the answer stops at the first person an item refuses. It decides an
    outcome only: nothing is served or recorded. None when the evidence could not be read."""
    wanted = list(dict.fromkeys(people))
    distinct = list(dict.fromkeys(items))
    if not distinct or not wanted:
        return frozenset(wanted)
    try:
        # Decision statements: a wrong read stores a row for a reader its items refuse.
        with ch.decision_reads(), ch.sequential_reads(), private_work():
            evidence = await _evidence(org, distinct)
            if evidence is None:
                return frozenset()
            readers = await reader_identity.resolve_readers(org, wanted)
            groups = await _group_rows(org, evidence)
            named = sorted({a.owner for a, _ in evidence if a.owner})
            canonical = await asyncio.gather(*(canonical_subject(org, o) for o in named))
    except Exception:  # noqa: BLE001 — unreadable evidence admits nobody: the write is kept
        return None
    owners = dict(zip(named, canonical, strict=True))
    memberships = _memberships(groups, source_access.now())
    admitted: set[str] = set()
    for person in wanted:
        if _admits_all(evidence, readers.get(person), memberships, owners):
            admitted.add(person)
        elif stop_at_refusal:
            break
    return frozenset(admitted)


async def _evidence(org: str, items: Sequence[ItemRef]) -> list[_Evidence] | None:
    """Each item's list with the (mirror, source id) it is read under, or None when some
    item admits nobody: its mirror is not live, its source is not a shared-credential
    mirrored source, its listing is stale, or its document no longer serves it."""
    mirrors = sorted({i.mirror for i in items})
    named = await mirrors_repo.owners_of([(org, m) for m in mirrors], live_only=True)
    owner_of = {mirror: namespace for (_, mirror), namespace in named.items()}
    if set(owner_of) != set(mirrors):
        return None
    sources = await store.active_sources(org, sorted(set(owner_of.values())))
    shared = {
        (row["namespace"], row["source_id"])
        for row in sources
        if row.get("credential_mode", "shared") == "shared"
    }
    pairs = sorted({(m, sid) for m, ns in owner_of.items() for held, sid in shared if held == ns})
    at = source_access.now()
    bound = settings.knowledge_source_acl_stale_seconds
    current = {
        key
        for r in await store.listings(org, pairs)
        if (key := (r["namespace"], r["source_id"])) in pairs and fresh(r["started_at"], at, bound)
    }
    docs = await _documents(org, sorted({(i.mirror, i.source_uri) for i in items}))
    out: list[_Evidence] = []
    for item in items:
        doc = docs.get((item.mirror, item.source_uri))
        if doc is None:
            return None
        key = (item.mirror, source_id(doc["source_uri"], doc["tags"]))
        if key not in current:
            return None
        out.append((from_json(doc.get("access_json") or ""), key))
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


async def _group_rows(org: str, evidence: Sequence[_Evidence]) -> list[dict[str, Any]]:
    """The membership rows of every group the lists name, under each item's source."""
    wanted = sorted({(m, sid, g) for access, (m, sid) in evidence for g in access.groups})
    return await store.group_members(org, wanted) if wanted else []


# A group of an item's source, as its membership rows name it: (mirror, source id, group).
_Group = tuple[str, str, str]


def _memberships(groups: Iterable[Mapping[str, Any]], at: datetime) -> dict[str, set[_Group]]:
    """The groups each lower-cased email is a member of, by the membership rows that prove
    it (`source_access.member_evidence`: not deleted and read within
    `knowledge_source_acl_stale_seconds` of `at`). Indexed once for every reader, so a
    reader costs a lookup per email, never a scan of the rows."""
    out: dict[str, set[_Group]] = defaultdict(set)
    for row in groups:
        group: _Group = (str(row["namespace"]), str(row["source_id"]), str(row["group"]))
        members = frozenset(str(e).strip().lower() for e in row["members"])
        if source_access.member_evidence(dict(row), {group}, members, at):
            for email in members:
                out[email].add(group)
    return out


def _admits_all(
    evidence: Sequence[_Evidence],
    reader: ReaderIdentity | None,
    memberships: Mapping[str, set[_Group]],
    owners: Mapping[str, str],
) -> bool:
    """Whether every item's list admits `reader` (None: a person not resolved, whom only a
    list open to anyone admits), each group counted on fresh membership evidence of the
    reader's emails under the item's own source (`_memberships`)."""
    if reader is None:
        return all(allows(access, subject="") for access, _ in evidence)
    member_of = set().union(*(memberships.get(e, ()) for e in reader.emails))
    for access, (mirror, sid) in evidence:
        held = frozenset(g for g in access.groups if (mirror, sid, g) in member_of)
        if not allows(
            access,
            subject=reader.subject,
            canonical_owner=owners.get(access.owner, ""),
            emails=reader.emails,
            domains=reader.domains,
            groups=held,
        ):
            return False
    return True
