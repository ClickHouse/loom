"""Person identities of turn-map participants
(docs/architecture/entity-identity.md#person-identities).

A participant's identity is the sorted person keys (`keyed_hash.person_key`) of its own
verified identifiers, held in its map's participant list and, as the union over the list,
in the row's `person_keys` column. A key is drawn from an email's person hash
(`person_hash(org, "email", e)`), the form a stored speaker scope holds, so a scope's
email hashes and a clear email give one key.

Pure: no I/O. `email_keys` hashes, so its caller loads the entity hash key first
(`server.memory.app.entity_key.ensure`).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from server.core import keyed_hash
from server.erasure.domain.person_hash import person_hash

# schemas/migrations/395_person_identities.sql: no participant's identity is written
# until every live replica runs it, and so finds the participants that hold the person's
# keys in a speaker preview. A preview finds such a participant by its own upstream id
# (`speaker_matches.IDENTIFIED_IDS`: a Slack item's member id, or a store id of an author
# id kind, `discussion.UID_KINDS`), so a writer stamps another participant's keys only
# when they come from its own email, which it also stores and an erasure matches it by.
PERSON_IDENTITY_MIGRATION: Final = 395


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


__all__ = ["PERSON_IDENTITY_MIGRATION", "email_keys"]
