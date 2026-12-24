"""Person identities, drawn at write (docs/architecture/entity-identity.md#person-identities).

`identify` gives each turn-map participant the person keys of its own identifiers alone:
its email when the composer says the upstream attests it, and, inside the writing
source's scope, the contact keys of the person record its own upstream account id names
in that source's identity stream. A name, a turn label, an unverified email and a
directory alias are never read, so the speaker erasure, which matches a participant by
its own identifiers, takes every key with the participant. A turn map is never refused or
deferred for its identities: what cannot be read is counted and left out, and the
item's next write stamps it again.

`identify_principal` gives an account the keys of its verified spellings and verified
aliases: the one place an alias applies, since no participant stores a key from it.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping, Sequence

from server.auth import aliases, machines
from server.core import keyed_hash
from server.core.error_summary import error_summary
from server.identity.app.namespace_ontology import load_entity_kinds
from server.memory.app import entity_key
from server.memory.domain.person_identity import (
    IDENTITIES_MAX,
    PERSON_IDENTITY_MIGRATION,
    IdentityScope,
    ParticipantRef,
    PersonIdentity,
    email_keys,
    identity_keys,
)
from server.memory.store import entity_records
from server.observability.metrics import record_person_identified
from server.settings import settings

log = logging.getLogger(__name__)


async def identities_open() -> bool:
    """True once every live replica runs PERSON_IDENTITY_MIGRATION, and so finds the
    participants that hold a person's keys in a speaker preview; read at most once per
    `machines.FLEET_CACHE_S` per process, False on any read error."""
    return await machines.fleet_at_cached(PERSON_IDENTITY_MIGRATION)


async def identify(
    org: str,
    refs: Sequence[ParticipantRef],
    *,
    scope: IdentityScope | None,
    linked: dict[str, tuple[str, ...]] | None = None,
) -> list[PersonIdentity]:
    """Each participant's person identity, in order: the key of its email when
    `email_verified`, then, with a `scope`, the keys of the record its own upstream id
    names in the scope's identity stream, at most PERSON_KEYS_MAX. A participant with
    neither is `()` and reads nothing. Every identity is `()` until the fleet runs
    PERSON_IDENTITY_MIGRATION, or while the entity key cannot load; a failed record read
    leaves the emails' keys. `linked` is the store id -> record keys of the scope its
    caller keeps across calls (a sync turn's): an id it holds is not read again, and each
    id read is added, () for one no record links. ValueError past IDENTITIES_MAX refs:
    callers batch."""
    if len(refs) > IDENTITIES_MAX:
        raise ValueError(f"identify takes at most {IDENTITIES_MAX} participants, not {len(refs)}")
    asked = [
        i
        for i, r in enumerate(refs)
        if (r.email_verified and r.email) or (scope is not None and r.linkable)
    ]
    out = [PersonIdentity()] * len(refs)
    counts: Counter[str] = Counter(none=len(refs) - len(asked))
    held = await _held_back() if asked else ""
    if held:
        counts[held] += len(asked)
    elif asked:
        linked = {} if linked is None else linked
        unread: set[str] = set()
        if scope is not None:
            ids = {refs[i].store_id for i in asked if refs[i].linkable}
            unread = await _link(org, scope, ids, linked)
        for i in asked:
            r = refs[i]
            links = r.linkable and scope is not None
            own = email_keys(org, [r.email]) if r.email_verified else ()
            found = linked.get(r.store_id, ()) if links else ()
            keys, cut = identity_keys(own, found)
            basis = frozenset(b for b, by in (("email", own), ("upstream_id", found)) if by)
            out[i] = PersonIdentity(keys, basis)
            counts.update(basis)
            counts["keys_cut"] += cut
            if links and r.store_id in unread:
                counts["unavailable"] += 1
            elif not basis:
                counts["none"] += 1
    for name in ("email", "upstream_id", "none", "fleet_wait", "unavailable"):
        if counts[name]:
            record_person_identified(basis=name, n=counts[name])
    # The metric counts the bases; a call logs its counts only when it cut keys, which only
    # this line shows, or could not read, so a sync of many items logs no line per item.
    if counts["keys_cut"] or counts["unavailable"]:
        figures = ", ".join(f"{k}={n}" for k, n in sorted(counts.items()) if n)
        log.info("person identities of %d participants in %s: %s", len(refs), org, figures)
    return out


async def _held_back() -> str:
    """Why no participant is identified, '' when they are: `fleet_wait` until every live
    replica runs PERSON_IDENTITY_MIGRATION or while their heartbeats cannot be read,
    `unavailable` while the entity key cannot load."""
    if not await identities_open():
        return "fleet_wait"
    try:
        await entity_key.ensure()
    except Exception as e:  # noqa: BLE001 — an unloaded entity key must not fail a turn-map write
        log.warning("person identities: the entity hash key is not loaded: %s", error_summary(e))
        return "unavailable"
    return ""


async def _link(
    org: str, scope: IdentityScope, store_ids: set[str], linked: dict[str, tuple[str, ...]]
) -> set[str]:
    """Reads into `linked` the keys of the person record the scope's identity stream keyed
    by each of `store_ids` it lacks, () for one no record links; the ids whose read
    failed, which it leaves out. A namespace with no person kind reads no record."""
    wanted = sorted(store_ids - linked.keys())
    if not wanted:
        return set()
    found: Mapping[str, tuple[str, ...]] = {}
    try:
        kinds = await load_entity_kinds(org, scope.namespace)
        if people := sorted(name for name, spec in kinds.items() if spec.person):
            found = await entity_records.store_id_records(
                org,
                scope.namespace,
                people,
                wanted,
                origin=scope.origin,
                history_days=settings.knowledge_entity_catalog_history_days,
            )
    except Exception as e:  # noqa: BLE001 — a record read must not fail a turn-map write
        log.warning(
            "person identities: the records of %s/%s unread: %s",
            org,
            scope.namespace,
            error_summary(e),
        )
        return set(wanted)
    linked.update((i, found.get(i, ())) for i in wanted)
    return set()


async def identify_principal(
    org: str, subject: str, *, include_inactive: bool = False
) -> PersonIdentity:
    """The person keys of the account `subject` names by its handle, a verified email or a
    verified alias: the keys of every email-shaped spelling the directory ties to it
    (`aliases.verified_tie`), with no basis, since nothing counts them. `()` when no
    account holds `subject` verified, since a sent email is only a claim; links no
    upstream id. `include_inactive` keys a deactivated account too. Raises when the
    directory cannot be read or the entity key cannot load: a caller that admits by the
    keys refuses."""
    spellings, known = await aliases.verified_tie(org, subject, include_inactive=include_inactive)
    if not known:
        return PersonIdentity()
    await entity_key.ensure()
    return PersonIdentity(email_keys(org, [s for s in spellings if keyed_hash.contains_contact(s)]))


__all__ = ["identify", "identify_principal", "identities_open"]
