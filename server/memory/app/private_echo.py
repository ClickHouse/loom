"""What a person's session leaves the team, without what it says of the person's private
notes: a session that saved or read one repeats it in its turns, its commands' output and
its reports. Extraction, observed steps and their replay, session briefs, working memory and
runs ask here (`unechoed`) before they store or queue such a text. Conversation records, an
agent's own `memory.set` and questions do not: they are stored as sent. The comparison is
`server.memory.domain.private_echo`.

The notes are all of the person's, about whatever team: one session reaches Loom through
MCP and through hooks under different ids, and nothing else ties a text to a note."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Coroutine, Sequence
from dataclasses import replace
from typing import Any, Final

from server.auth.context import current_auth
from server.auth.own_namespace import person_behind
from server.auth.service_accounts import PERSONAL_AGENT_KIND, writer_creator
from server.core import request_work
from server.core.ch import stops_when_cut
from server.core.errors import OverloadedError
from server.core.principals import HUMAN_PREFIX, is_platform
from server.core.ttl_cache import TtlCache
from server.memory.app import private_notes
from server.memory.app.provenance import session_owner
from server.memory.domain import private_echo as domain
from server.memory.domain.private_echo import Notes
from server.memory.store import private_notes as store

log = logging.getLogger(__name__)

NO_NOTES: Final = Notes()
# The notes of a home by (org, home), with its newest version when they were read.
_NOTES: Final[TtlCache[tuple[str, str], tuple[int, Notes]]] = TtlCache(
    600.0, name="memory.private_echo", maxsize=200
)
_READ_S: Final = 1.0  # not a setting: a session's hook waits for it


class PrivateNotesUnread(OverloadedError):
    """503 — the caller's private notes could not be read, so nothing tells what of the call
    is private: no memory was stored. An extraction may have kept its turns, cut before, as
    evidence."""

    def __init__(self) -> None:
        super().__init__(
            "Your private notes could not be read, so Loom cannot tell what of this is "
            "private. No memory was stored: try again in a few seconds.",
            retry_after_s=5,
            reason="private_notes_unread",
        )


def session_person(org: str) -> str:
    """The person whose session a call in `org` carries: the one behind its token, or, in a
    replay, the one its stored owner names. '' for a program's, and for an operator in
    another org, who keeps no private notes there."""
    auth = current_auth()
    if auth is not None:
        person = person_behind(auth, org)
        return "" if is_platform(person) else person
    owner = session_owner()
    return owner.removeprefix(HUMAN_PREFIX) if owner.startswith(HUMAN_PREFIX) else ""


async def person_of(org: str, subject: str) -> str:
    """The person whose session wrote a stored row, by the `subject` its actor names: a
    personal token's creator, though the token was revoked since; '' for any other service
    account's token; else the subject itself, which owns no home when it is a program."""
    if not subject.startswith("sa:"):
        return subject
    creator = await _read(writer_creator(org, subject))
    return creator.subject if creator and creator.kind == PERSONAL_AGENT_KIND else ""


async def session_notes(org: str, team: str, person: str) -> Notes:
    """Every private note of `person` that a text filed in `team` could repeat, read once a
    request. None for a person without a home, and in the home itself. The fleet is not
    asked: a note that exists is cut, whatever servers run."""
    if not person:
        return NO_NOTES
    # A pass that replays many calls has one bag for them all, and no token.
    bag = request_work.current() if current_auth() else None
    read = {} if bag is None else bag.private_notes
    key = (org, team, person)
    if key not in read:
        try:
            read[key] = await _notes_for(org, team, person)
        except PrivateNotesUnread:
            read[key] = None  # no later text of the call waits for it again
            raise
    notes: Notes | None = read[key]
    if notes is None:
        raise PrivateNotesUnread
    return notes


async def unechoed[T](org: str, team: str, value: T, person: str | None = None) -> T:
    """`value` as `team` may keep it: every string in it without the sentences that repeat a
    private note of `person`, by default the session's (`domain.cut`)."""
    notes = await _notes_beside(org, team, value, session_person(org) if person is None else person)
    return await asyncio.to_thread(domain.cut, value, notes) if notes else value


async def repeated(org: str, team: str, values: Sequence[Any]) -> list[bool]:
    """Of each of `values`, whether a string in it repeats a private note of the session's
    person."""
    notes = await _notes_beside(org, team, values, session_person(org)) if values else NO_NOTES
    if not notes:
        return [False] * len(values)
    return await asyncio.to_thread(lambda: [domain.restates(v, notes) for v in values])


async def _notes_beside(org: str, team: str, value: Any, person: str) -> Notes:
    """`session_notes`, less each key that `value` names and the team holds too: such a key
    is the team's. The team is asked about the named keys alone, so not on most calls."""
    notes = await session_notes(org, team, person)
    if not notes.keys:
        return notes
    named = await asyncio.to_thread(domain.named, value, notes)
    of_team = await _read(store.keys_held(org, team, list(named.values()))) if named else set()
    return replace(notes, keys={n: k for n, k in named.items() if k not in of_team})


async def _notes_for(org: str, team: str, person: str) -> Notes:
    home = await _read(private_notes.home_of(org, person, fresh=True))
    if home is None or home == team:
        return NO_NOTES
    version = await _read(store.newest_version(org, home))
    kept = _NOTES.get((org, home))
    if kept is None or kept[0] != version:
        private, moved = await _read(store.texts(org, home))
        kept = version, await asyncio.to_thread(_index, private, moved)
        _NOTES.put((org, home), kept)
    return kept[1]


async def _read[T](read: Coroutine[Any, Any, T]) -> T:
    """What `read` gives within `_READ_S`. Raises `PrivateNotesUnread` when it fails: the
    caller is told, and no text is stored unread."""
    try:
        with stops_when_cut():
            return await asyncio.wait_for(read, _READ_S)
    except Exception as e:
        log.warning("the private notes of a session were not read: %s", type(e).__name__)
        raise PrivateNotesUnread from e


def _index(private: list[tuple[str, Any]], moved: list[Any]) -> Notes:
    keys, values = [key for key, _ in private], [value for _, value in private]
    return domain.index(map(_text, values), keys, map(_text, moved))


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
