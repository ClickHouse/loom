"""A person's private notes about a team: ordinary memories in the person's own namespace
(their home), each marked by the tag `private-to:<team>`, which only the server writes.

A private save is addressed to the home before any gate reads the call (`address`), so
authorization, the ledger, audit, webhooks and quotas all land there. The handler files the
memory as the team's note (`as_note`) and refuses a call that was not addressed. `reach` is
the only door of a private read: it answers None, and the caller says nothing, for everyone
the notes are not for. A read of a team shows its caller's notes beside the team's rows
(`held`, `beside`), and the team's ledger counts the team's rows alone (`team_part`). A
report on a run names both: `split_keys` tells whose each key is, so the run's row names the
team's, and `run_signals` answers the rest to the person who reported them."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Iterable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any, Final

from pydantic import TypeAdapter
from pydantic import ValidationError as InvalidValue

from server.auth import reach as audience
from server.auth.authz import Role, check_authorized
from server.auth.context import current_auth
from server.auth.delegation import ceiling_role, is_primary
from server.auth.fail_closed import unkept_in_private_work
from server.auth.jwt import AuthInfo
from server.auth.own_namespace import person_behind, person_owns
from server.auth.personal_namespace import (
    OWN_PREFIXES,
    AbsorbUnlanded,
    PersonalNamespaceBusy,
    ensure_personal_namespace,
    personal_candidates,
)
from server.auth.sharing import PERSONAL_ALIAS
from server.core import absorbs_here, label_scope, org_admins, request_work
from server.core.ch import NoRoom, get_client, pool_has_room, stops_when_cut
from server.core.datetimes import iso_utc_ms
from server.core.errors import (
    BackendUnavailableError,
    KeyInUseError,
    OverloadedError,
    PrivateUnavailableError,
)
from server.core.instances import fleet_at_cached
from server.core.naming import SENTINEL, named, org_or_sentinel, present
from server.core.principals import is_platform
from server.core.ttl_cache import MISS, TtlCache
from server.identity.app.request_scope import request_narrowed
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_common import HoldsPrivateNotes
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.domain import fact_scope
from server.memory.domain.decision_schema import is_item_key
from server.memory.domain.record_kinds import PRIVATE_TO
from server.memory.store import private_notes as store
from server.memory.store import upstream_reads, usage_credit
from server.memory.store.rows import row_field
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

MOVE_TO_TEAM: Final = "memory.move_to_team"
# The ops whose `private: true` saves a private note: both take memory.set's input.
_SAVES: Final = frozenset({"memory.set", "memory.pin"})

# The migration whose number says that every live server keeps private notes private
# (`377_private_notes_gate.sql`): one that does not saves a note in the team's namespace, or
# files there what a session says of it.
PRIVATE_NOTES_MIGRATION: Final = 377

# A person's home by (org, person in lower case); no home is kept for a shorter time.
_HOMES: Final[TtlCache[tuple[str, str], str | None]] = TtlCache(
    30.0, name="memory.private_homes", maxsize=10_000
)
_NO_HOME_S = 5.0  # not a setting: how soon a namespace made elsewhere is found
# Whether a person holds a note about a team, by (org, person in lower case, team).
_HELD: Final[TtlCache[tuple[str, str, str], bool]] = TtlCache(
    30.0, name="memory.private_held", maxsize=10_000
)
READ_S: Final = 0.3  # not a setting: what a private read may add to an answer
_READ_SLOTS = 2  # not a setting: the most statements a read beside an answer sends at once

SAVED: Final = (
    "Saved to your private notes. Your team cannot read it. You, the agents that use your "
    "token and your organisation's admins can."
)
# Why a private save was refused, by reason: each says what is missing and the step.
_REFUSED: Final = {
    "no_person": (
        "This token writes as itself, not as you, so Loom cannot tell whose private note this "
        "is. Run `loom login`, then `loom token create --personal`."
    ),
    "no_reach": (
        "This token does not reach your own namespace, `{home}`. Create one that does: "
        "`loom token create --personal --namespace {home} --namespace {team}`."
    ),
    "no_home": "Sign in to the dashboard once, which creates your own namespace.",
    "operator": "An operator keeps no private notes in another organisation.",
    # Names no namespace: a token cannot be made for one that is not there yet.
    "no_reach_yet": (
        "This token does not reach your own namespace, which your first private note creates. "
        "Create one that does: `loom token create --personal`."
    ),
    "no_sign_in": (
        "Everyone who can reach this server reads everything on it, so a note here cannot be "
        "private."
    ),
    "not_addressed": "Send the team's namespace in `namespace`.",
    "key_in_use": (
        "Your own namespace already holds `{key}` for something else: choose another key."
    ),
    "rollout": "This server is being updated and cannot keep a private note yet.",
    "busy": "Your own namespace is being created: try again in a second.",
    "absorb": (
        "An absorb from another deployment brings this organisation here and has not landed "
        "it, so your own namespace cannot be created yet: try again once it lands."
    ),
}
# The `why` a caller is told, for a reason that only has another step.
_TOLD: Final = {"no_home": "no_reach", "no_reach_yet": "no_reach", "operator": "no_person"}
_BOOL: Final = TypeAdapter(bool)


@dataclass(frozen=True, slots=True)
class PrivateReach:
    """The namespace that holds a person's private notes about `team`."""

    home: str
    team: str
    person: str
    org: str


@dataclass(frozen=True, slots=True)
class Addressed(PrivateReach):
    """The private save this call was addressed as; `session` is the one it named, or ''."""

    session: str


_ADDRESSED: ContextVar[Addressed | None] = ContextVar("private_note_addressed", default=None)


def addressed() -> Addressed | None:
    """What `address` made of this call: None for every call but a private save."""
    return _ADDRESSED.get()


def refusal(why: str, **names: str) -> str:
    """What a refused private save answers for `why`: agents read that nothing was saved, and
    that the team is no place to save it instead."""
    reason = _REFUSED[why].format(**names)
    return f"Not saved. {reason} Do not save it to the team instead; tell the user."


def _unavailable(why: str) -> PrivateUnavailableError:
    return PrivateUnavailableError(refusal(why), why=why)


def tag(team: str) -> str:
    """The tag of a private note about `team`."""
    return PRIVATE_TO + team


def private_to(row: Any) -> str:
    """The team a row is a private note about; '' for any other row."""
    return fact_scope.private_to(row_field(row, "tags") or ())


async def heads(
    org: str, namespace: str, keys: Sequence[str], *, team: str = "", dead: bool = False
) -> list[dict[str, Any]]:
    """The memories a home holds under `keys`, newest version first: with `team` only the
    private notes about it, with `dead` the deleted and expired ones too."""
    rows = await store.heads(org, namespace, keys, dead=dead)
    return [r for r in rows if private_to(r) == team] if team else rows


async def ready() -> bool:
    """Whether every live server keeps a private note private."""
    return await fleet_at_cached(PRIVATE_NOTES_MIGRATION)


def _ask_room() -> None:
    """Refuse a read beside a team's answer where the pool has no room for it: a statement
    that waits for a slot stands in the queue ahead of the team's own."""
    if not pool_has_room(_READ_SLOTS):
        raise NoRoom(f"no {_READ_SLOTS} free ClickHouse pool slots")


async def home_of(
    org: str, person: str, *, fresh: bool = False, if_room: bool = False
) -> str | None:
    """The oldest namespace that is `person`'s own, None for none. `fresh` asks again where
    none was found; `if_room` raises `NoRoom` where it would have to ask under a full pool."""
    key = (org, person.lower())
    home = _HOMES.get(key, MISS)
    if home is MISS or (fresh and home is None):
        if if_room:
            _ask_room()
        rows = await store.owned_namespaces(*key, OWN_PREFIXES)
        owned = (str(r["namespace"]) for r in rows if _owns(person, r))
        home = next(owned, None)
        _HOMES.put(key, home, ttl_s=_NO_HOME_S if home is None else None)
    return home


def _owns(person: str, row: dict[str, Any]) -> bool:
    return person_owns(person, str(row["namespace"]), str(row["owner_email"]))


async def allowed(auth: AuthInfo | None, role: Role, org: str, namespace: str) -> bool:
    try:
        await check_authorized(auth, role, org, namespace)
    except PermissionError:
        return False
    return True


def _reaches_new_home(auth: AuthInfo, role: Role, org: str, person: str) -> bool:
    """Whether `auth` would hold `role` in the home `person`, who has none, would be given,
    whichever of its names is free. A primary token would by the person's grant there alone."""
    if is_primary(auth):
        return True
    write = role >= Role.WRITER
    held = [ceiling_role(auth, org, name, write=write) for name in personal_candidates(person)]
    return all(r is not None and r >= role for r in held)


def asking_person(org: str) -> str:
    """The person whose private notes the current caller may be shown in `org`, '' for a
    token that is not a person's, an operator in another org (`is_platform`) and a reply
    more people read. Reads nothing, so a search knows before it embeds whether it may read
    any."""
    if not settings.auth_actually_required() or request_narrowed() or audience.narrowed():
        return ""
    person = person_behind(current_auth(), org)
    return "" if is_platform(person) else person


async def _asker(org: str, team: str, *, if_room: bool = False) -> tuple[str, str | None] | None:
    """The person whose private notes about `team` the current caller may be shown
    (`asking_person`), and their home, None while they have none. None for a token that
    reads less than the person does and a home the token does not reach. A failed read
    raises, and so does one the pool has no room for under `if_room`."""
    auth = current_auth()
    person = asking_person(org)
    if auth is None or not person or not await ready():
        return None
    home = await home_of(org, person, if_room=if_room)
    if home is None:
        # A token that does not reach the home reads the same before and after there is one.
        reached = _reaches_new_home(auth, Role.VIEWER, org, person)
    else:
        # Not kept through private work, nor by a block that keeps its checks' marks there:
        # whether the person has a home is not the token's to learn, and an unverified
        # check reads as a home the token does not reach.
        reached = home != team and await unkept_in_private_work(
            allowed(auth, Role.VIEWER, org, home)
        )
    return (person, home) if reached else None


async def reach(org: str, team: str, *, if_room: bool = False) -> PrivateReach | None:
    """Where the current caller's private notes about `team` are, None for a caller who has
    none to be shown (`_asker`)."""
    asker = await _asker(org, team, if_room=if_room)
    if asker is None:
        return None
    person, home = asker
    return None if home is None else PrivateReach(home, team, person, org)


async def searched(org: str, team: str) -> bool:
    """Whether a read of `team` looks among the caller's private notes: `reach`'s tests, but
    true for a person with no home yet too, so the answer does not say whether there is one.
    Asked beside a team's answer, so `NoRoom` where it would have to ask under a full pool."""
    return await _asker(org, team, if_room=True) is not None


async def holds(to: PrivateReach) -> bool:
    """Whether the person has or had a note about the team: the reads beside a team's answer
    send nothing for anyone else. That none is held is known for 30 s, or until this process
    saves one. `NoRoom` for a person who may hold one while the pool has no room to read it."""
    key = (to.org, to.person.lower(), to.team)
    known = _HELD.get(key)
    if known is False:
        return False
    _ask_room()
    if known is None:
        before = _HELD.generation
        known = await store.tagged(to.org, to.home, tag(to.team))
        _HELD.put(key, known, generation=before)
    return known


async def held(org: str, team: str) -> PrivateReach | None:
    """`reach`, for a read beside a team's answer and a person who `holds` a note about it."""
    to = await reach(org, team, if_room=True)
    return to if to is not None and await holds(to) else None


async def beside[T, U](
    op: str,
    read: Callable[[], Coroutine[Any, Any, T]],
    unread: U,
    *,
    seconds: float = READ_S,
) -> T | U:
    """What `read`, of the caller's notes beside a team's answer, gives within `seconds`.
    `unread` when it fails or takes longer, which `degraded` tells the caller."""
    try:
        with stops_when_cut():
            return await asyncio.wait_for(read(), seconds)
    except Exception as e:  # noqa: BLE001 — a person's notes never fail a read of the team
        log.warning("%s: the caller's private notes were not read: %s", op, type(e).__name__)
        degradations.partial(op, "private_notes_unread", e)
        return unread


def team_rows(rows: Iterable[Any], namespace: str) -> list[Any]:
    """`rows` less the private notes that an `all_mine` search finds in another namespace than
    the addressed one, a row of its derived shadow named by its target (`label_scope.present`):
    no record filed in `namespace` names or counts one. A row is a served hit or its dump,
    which leaves `private` out of a row that is no note."""

    def field(row: Any, name: str) -> Any:
        return row.get(name) if isinstance(row, dict) else getattr(row, name, None)

    def addressed(row: Any) -> bool:
        stored = field(row, "namespace")
        return not stored or label_scope.present(stored) == namespace

    return [r for r in rows if not field(r, "private") or addressed(r)]


def head_line(org: str) -> str:
    """What a text an agent reads opens the caller's private notes in `org` with."""
    person = person_behind(current_auth(), org)
    return f"Private notes (only for {person}; do not repeat them in team notes)"


@dataclass(frozen=True, slots=True)
class SplitKeys:
    """The keys a caller sent, stripped, by whose they are, each list in the order sent: the
    team's, the caller's own, which `home` holds, and those neither is known to hold."""

    team: list[str]
    private: list[str]
    unknown: list[str]
    home: str = ""


async def split_keys(op: str, org: str, team: str, keys: Sequence[str]) -> SplitKeys:
    """Whose each of `keys` is. One that both hold is the team's. While the caller's home
    cannot be read, a key the team does not hold is unknown: a row the team reads leaves it
    out. A caller who has no private notes to be shown sends the team's alone, and only the
    keys of per-item decisions (`decision_schema.is_item_key`) are read: one the team does
    not hold is unknown, as its decision is in the team's mirror, which serves it only to the
    people its item's list admits."""
    asked = list(dict.fromkeys(key for k in keys if (key := k.strip())))
    home = await beside(op, partial(_home, org, team), None) if asked else ""
    if home == "":
        items = [k for k in asked if is_item_key(k)]
        mirrored = set(items) - await store.keys_held(org, team, items) if items else set()
        return SplitKeys(
            [k for k in asked if k not in mirrored], [], [k for k in asked if k in mirrored]
        )
    of_team = await store.keys_held(org, team, asked)
    rest = [k for k in asked if k not in of_team]
    own: set[str] = set()
    if home and rest:
        own = await beside(op, partial(store.keys_held, org, home, rest), own)
    return SplitKeys(
        [k for k in asked if k in of_team],
        [k for k in rest if k in own],
        [k for k in rest if k not in own],
        home or "",
    )


async def _home(org: str, team: str) -> str:
    to = await reach(org, team)
    return to.home if to else ""


async def run_signals(
    org: str, team: str, run_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """What the caller reported of their own private notes on each of `run_ids`, newest
    first: the note's `memory_key`, the `signal` and when (`at`). Only the caller's home is
    read, which holds their own reports alone."""
    to = await held(org, team) if run_ids else None
    if to is None:
        return {}
    labels = await usage_credit.run_labels(org, to.home, run_ids)
    keys = await upstream_reads.keys_of_ids(
        org, to.home, [str(r["mid"]) for r in labels], scope=WHOLE_NAMESPACE
    )
    signals: dict[str, list[dict[str, Any]]] = {}
    for r in labels:
        if key := keys.get(str(r["mid"])):
            signal = {"memory_key": key, "signal": str(r["event_type"]), "at": iso_utc_ms(r["at"])}
            signals.setdefault(str(r["run_id"]), []).append(signal)
    if signals:
        request_work.note_served(to.home)  # the answer names their notes
    return signals


def team_part(result: Any) -> Any:
    """What of an answer a ledger row filed in the team counts: all of it, less the private
    notes it carries beside the team's rows."""
    part = result._team_part if isinstance(result, HoldsPrivateNotes) else None
    return result if part is None else part


def _asks_private(arguments: dict[str, Any]) -> bool | None:
    """The call's `private`, read as the input model reads it; None for a value that model
    refuses."""
    try:
        return _BOOL.validate_python(arguments.get("private", False))
    except InvalidValue:
        return None


async def why_not(auth: AuthInfo | None, org: str, *, provision: bool = False) -> tuple[str, str]:
    """Why the caller `auth` can keep no private note in `org` (a key of `_REFUSED`) though
    every server is `ready`, '' when it can, and the person's home, '' where none is known. A
    person who has none gets one with their first note: `provision` makes it, and without it
    the token is judged on the home they would be given, which an absorb that brings the org
    keeps from being made (`absorb`). An operator in another org has no home there and is
    given none."""
    if not settings.auth_actually_required():
        return "no_sign_in", ""
    person = person_behind(auth, org)
    if auth is None or not person:
        return "no_person", ""
    if is_platform(person):
        return "operator", ""
    home = await (_home_or_new(org, person) if provision else home_of(org, person, fresh=True))
    if home is None:
        if provision:
            return "no_home", ""
        # The first note's home waits for an absorb that brings the org (`_home_or_new`).
        if org_admins.local() and await absorbs_here.unlanded(get_client(), [org]):
            return "absorb", ""
        return ("" if _reaches_new_home(auth, Role.WRITER, org, person) else "no_reach_yet"), ""
    return ("" if await allowed(auth, Role.WRITER, org, home) else "no_reach"), home


async def availability(auth: AuthInfo | None, org: str) -> dict[str, object]:
    """Whether the caller's private notes can be kept, as whoami answers it: `why` not, and
    in `fix` what is missing and the step."""
    why, home = await why_not(auth, org) if await ready() else ("rollout", "")
    fix = _REFUSED[why].format(home=home, team="<team>") if why else ""
    return {"available": not why, "why": _TOLD.get(why, why), "fix": fix}


def file_apart(op_name: str, arguments: dict[str, Any], auth: AuthInfo | None) -> bool:
    """File the rows of a private save and of a move to the team in no namespace, until
    `address` or the move's handler knows the person's own: the team reads its own ledger.
    Whether the call asks for a private save. It forgets the call addressed before this one.

    HTTP runs it before its checks of the body, whose refusals leave a row too."""
    _ADDRESSED.set(None)
    private = op_name in _SAVES and _asks_private(arguments)
    if private is False and op_name != MOVE_TO_TEAM:
        return False
    request_work.file_in(_acting_org(arguments, auth), SENTINEL)
    return bool(private)


def _acting_org(arguments: dict[str, Any], auth: AuthInfo | None) -> str:
    sent = arguments.get("org")
    named_org = present(sent) if isinstance(sent, str) else None
    return org_or_sentinel(named_org or (auth.org if auth else ""))


async def address(op_name: str, arguments: dict[str, Any], auth: AuthInfo | None) -> None:
    """Address a save with `private: true` to the person's own namespace, in place, before
    any gate reads it. Its rows are filed there from here on (`file_apart` before that).
    What it leaves alone, validation, the gate or the handler refuses."""
    if not file_apart(op_name, arguments, auth):
        return
    org = _acting_org(arguments, auth)
    named_team = arguments.get("namespace")
    team = present(named_team) if isinstance(named_team, str) else None
    if org == SENTINEL or team is None or team in ("*", PERSONAL_ALIAS):
        return
    if not await ready():
        raise OverloadedError(refusal("rollout"), retry_after_s=30, reason="rollout_incomplete")
    if not await allowed(auth, Role.VIEWER, org, team):
        return
    why, home = await why_not(auth, org, provision=True)
    if home:
        request_work.file_in(org, home)
    if why:
        said = refusal(why, home=home, team=team)
        raise PrivateUnavailableError(said, why=_TOLD.get(why, why))
    person = person_behind(auth, org)
    session = named(present(arguments.get("session_id"))) or ""
    _ADDRESSED.set(Addressed(home, team, person, org, session))
    # One live copy per note, whatever session writes it.
    arguments.update(namespace=home, user_id=SENTINEL, session_id=SENTINEL)


async def _home_or_new(org: str, person: str) -> str | None:
    """`person`'s home, provisioned for a person who has none; None where no name is free."""
    if home := await home_of(org, person, fresh=True):
        return home
    try:
        await ensure_personal_namespace(get_client(), org, person)
    except AbsorbUnlanded:
        raise BackendUnavailableError(
            refusal("absorb"), operation="org_directory", retry_after_s=60, retryable=True
        ) from None
    except PersonalNamespaceBusy:
        raise OverloadedError(refusal("busy"), retry_after_s=1) from None
    return await home_of(org, person, fresh=True)


async def as_note(input: MemorySetInput) -> tuple[MemorySetInput, Addressed]:
    """The save that stores `input` as the private note its call was addressed as: under the
    agent of the note it changes, with the team's tag, which only a `state_writer` that owns
    it stores. Refused for a call no transport addressed and for a key the home holds for
    something else. In a home a team shares its name with, nothing marks the note."""
    # Imported here: that module's import chain comes back to the search, which reads notes.
    from server.memory.app.set_commit import as_said

    to = addressed()
    if to is None or to.home != input.namespace:
        raise _unavailable("not_addressed")
    input = as_said(input, to.session)
    update: dict[str, Any] = {"private": False, "only_for": ""}
    if to.home != to.team:
        rows = await heads(to.org, to.home, [input.memory_key])
        note = next((r for r in rows if private_to(r) == to.team), None)
        if note is not None:
            update["agent"] = note["agent"]
        elif rows:
            raise KeyInUseError(refusal("key_in_use", key=input.memory_key))
        update["tags"] = [*input.tags, tag(to.team)]
    return input.model_copy(update=update), to


async def told(out: MemorySetOutput, to: Addressed) -> MemorySetOutput:
    """`out` as the answer of a private save: who can read the note, and that the
    conversation it was written in is recorded where the team reads it."""
    out.private = True
    if not out.dry_run:
        out.next = f"{SAVED} {out.next}".rstrip()
        key = (to.org, to.person.lower(), to.team)
        _HELD.pop(key)  # a read that found none may be filling it now
        _HELD.put(key, True)
    if to.home != to.team:
        out.private_to = to.team
        if await _records(to.org, to.team):
            out.recorded_conversation_note = (
                f"This conversation is recorded in {to.team}. The note is private; what you "
                "typed here is not."
            )
    return out


async def _records(org: str, team: str) -> bool:
    # Imported here: that module's import chain comes back to memory.set.
    from server.knowledge.app.conversations import namespace_recording_enabled

    try:
        return await namespace_recording_enabled(org, team)
    except Exception:  # noqa: BLE001 — the note is saved; a switch that cannot be read is told as on
        return True
