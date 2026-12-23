"""Person identities of turn-map participants
(docs/architecture/entity-identity.md#person-identities).

A participant's identity is the sorted person keys (`keyed_hash.person_key`) of its own
identifiers: its verified email, and the contact keys of the person record its own
upstream account id names in the writing source's identity stream. It is held in its
map's participant list and, as the union over the list, in the row's `person_keys`
column. A key is drawn from the email's person hash (`person_hash(org, "email", e)`), the
form a stored speaker scope holds, so a scope's email hashes and a clear email give one
key.

Pure: no I/O. `email_keys` hashes, so its caller loads the entity hash key first
(`server.memory.app.entity_key.ensure`).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from server.core import keyed_hash
from server.erasure.domain.person_hash import person_hash
from server.knowledge.domain.discussion import UID_KINDS

# schemas/migrations/395_person_identities.sql: no participant's identity is written
# until every live replica runs it, and so finds the participants that hold the person's
# keys in a speaker preview. A preview finds such a participant by its own upstream id
# (`speaker_matches.IDENTIFIED_IDS`: a Slack item's member id, or a store id of an author
# id kind, `discussion.UID_KINDS`), so a writer stamps another participant's keys only
# when they come from its own email, which it also stores and an erasure matches it by.
PERSON_IDENTITY_MIGRATION: Final = 395
# not a setting: the keys one identity holds; a record's keys past it are cut and counted
PERSON_KEYS_MAX: Final = 16
# not a setting: the participants one identification takes; its callers batch
IDENTITIES_MAX: Final = 500


@dataclass(frozen=True, slots=True)
class ParticipantRef:
    """One participant as identification reads it: its own identifiers."""

    name: str  # the quoted name; never read to identify
    email: str = ""  # lower-cased; '' when none
    # The composer's word that the upstream attests the address (a member directory, an
    # account the store authenticated), never what a file or a header claims.
    email_verified: bool = False
    store_id: str = ""  # the upstream account id; '' when none
    store_kind: str = ""  # the source kind `store_id` is an upstream author id of

    @property
    def linkable(self) -> bool:
        """Whether the store id may link the participant to a person record: an upstream
        author id (its kind one of UID_KINDS), by which the speaker erasure matches the
        participant, so every key it links goes with the participant."""
        return bool(self.store_id) and self.store_kind in UID_KINDS


@dataclass(frozen=True, slots=True)
class IdentityScope:
    """Where a participant's store id means an account: the writing source's identity
    stream, whose records live in the source's registration namespace, a mirrored
    source's too."""

    namespace: str
    source_name: str

    @property
    def origin(self) -> str:
        """The origin the source's identity stream writes its records under."""
        return f"stream:{self.source_name}"


@dataclass(frozen=True, slots=True)
class PersonIdentity:
    keys: tuple[str, ...] = ()  # sorted person keys; () leaves the quoted name unresolved
    basis: frozenset[str] = frozenset()  # email, alias, upstream_id: for counters, never stored


def identity_keys(own: Sequence[str], linked: Sequence[str]) -> tuple[tuple[str, ...], bool]:
    """A participant's keys: its own email's, then those its store id links, each once,
    the first PERSON_KEYS_MAX of them, sorted; and whether any were cut."""
    ordered = list(dict.fromkeys([*own, *linked]))
    return tuple(sorted(ordered[:PERSON_KEYS_MAX])), len(ordered) > PERSON_KEYS_MAX


def email_keys(org: str, emails: Iterable[str]) -> tuple[str, ...]:
    """The person keys of `emails`, sorted and distinct, as a participant holds them; a
    blank email is skipped. EntityKeyUnavailable for any other email before the entity
    hash key is loaded."""
    hashes: list[str] = []
    for email in emails:
        try:
            hashes.append(person_hash(org, "email", email))
        except ValueError:
            continue
    return tuple(keyed_hash.contact_keys(hashes))


__all__ = [
    "IDENTITIES_MAX",
    "PERSON_IDENTITY_MIGRATION",
    "PERSON_KEYS_MAX",
    "IdentityScope",
    "ParticipantRef",
    "PersonIdentity",
    "email_keys",
    "identity_keys",
]
