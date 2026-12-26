"""Target checks of source-asserted links (docs/architecture/links.md#target-checks): an
address's scheme and container, a source's declared unresolvable schemes, how a target's
holders settle a check, the rows of `loom.link_target_checks`, and what the check
worker's cursor of a namespace says: whether a build without the check rows' label columns
wrote it last (`stale`), so its links are walked again (`rewalk`), and to a report of the
rows, whether the first walk of the namespace is done (`walked`) and when the recheck
rotation last ended a lap (`lapped_at`).

A link a source's item asserts gets one check row, keyed as the link is: whether its
target resolves to a stored document or entity, which ordinary namespaces hold it, and
whether a mirror holds it. A link to a scheme its source declares unresolvable is stored
`unresolvable` and never looked up. Links asserted by an agent or a person, and links to a
person entity, get no row: the checks cover what sources extract. A check row is derived
from its one link row, so it carries that row's removals (`reach_removed`), and it records
in `holder_removed` the removals of the rows that hold its target, which a report judges
per reader (docs/architecture/links.md#coverage-unresolved-references).

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from server.core.errors import ValidationError
from server.knowledge.domain.addresses import PERSON_KIND, parse_entity

# The migration that adds the table (schemas/migrations/381_link_target_checks.sql). No
# row is written until every live replica runs it: an older build's erasure has no step
# for the table.
LINK_CHECKS_MIGRATION: Final = 381
# The migration that adds the label columns and `holder_removed`
# (schemas/migrations/457_link_check_labels.sql). The worker writes nothing until every
# live replica runs it: an older build's rewrite of a check row drops them.
LINK_CHECK_LABELS_MIGRATION: Final = 457
TABLE: Final = "loom.link_target_checks"
# The state namespace of the worker's `loom.code_index_state` rows (org ''): a namespace's
# cursor (`cursor_key`) and the keys of a page's rows, written before its first insert,
# until the turn ends (`fence_key`). Both name the keys of rows the worker read, so they go
# with their namespace and their org.
CURSOR_NS: Final = "link_target_check"
# The key of a cursor state's digest (`stamp`), which each cursor write stores in it.
STAMP: Final = "stamp"
HOLDERS_MAX: Final = 16  # not a setting: the ordinary namespaces one row lists
UNRESOLVABLE_SCHEMES_MAX: Final = 64  # not a setting: the wire bound of the declared schemes
# not a setting: the groups (relation, scheme, container) one source's unresolved-reference
# report lists, those with the most unresolved links first
REPORT_GROUPS: Final = 50
# not a setting: seconds a namespace's report is reused for one readable set, and its
# candidate holder namespaces for every caller
REPORT_CACHE_S: Final = 60
CheckState = Literal["resolved", "unresolved", "unresolvable"]
# The rows a pass writes, by outcome: a link's first check `resolved` or `unresolved`, a
# declared scheme's row stored with no lookup, a recheck, and a retracted link's tombstone.
LINK_CHECK_OUTCOMES: Final = (
    "resolved",
    "unresolved",
    "unresolvable_skipped",
    "rechecked",
    "retracted",
)
# (source_name, owner_uri, asserter, relation, to_key, from_key): a check row's key after
# its namespace.
CheckKey = tuple[str, str, str, str, int, int]
# (owner_uri, asserter, relation, to_key, from_key): a link's key after its namespace.
LinkKey = tuple[str, str, str, int, int]
# (version, owner_uri, asserter, relation, to_key, from_key): the new-links tail's cursor.
TailKey = tuple[int, str, str, str, int, int]
CHECK_KEY_ZERO: Final[CheckKey] = ("", "", "", "", 0, 0)
LINK_KEY_ZERO: Final[LinkKey] = ("", "", "", 0, 0)

_SCHEME: Final = re.compile(r"[a-z][a-z0-9+.\-]{0,31}")
# A scheme and its `:` at an address's start, the address holding no `://` (`legacy:42`)
_SCHEME_PREFIX: Final = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]{0,31}):")
_HOST: Final = re.compile(
    r"[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?)*"
)
_WEB: Final = frozenset({"http", "https"})
# The asserter prefixes whose links get no check row: an agent's and a person's.
SKIPPED_ASSERTERS: Final = ("agent:", "person:")


@dataclass(frozen=True, slots=True)
class LinkEnd:
    """One `item_links` row version, as a new-links page reads it."""

    org: str
    namespace: str
    owner_uri: str
    asserter: str
    relation: str
    to_key: int
    from_key: int
    to_address: str
    link_version: int
    removed: bool
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()

    def link_key(self) -> LinkKey:
        return (self.owner_uri, self.asserter, self.relation, self.to_key, self.from_key)

    def cursor(self) -> TailKey:
        return (self.link_version, *self.link_key())


@dataclass(frozen=True, slots=True)
class Holder:
    """A namespace that holds a link's target, whether it is a mirror or another reserved
    namespace, which a row never names, and the removals of the row that holds it there."""

    namespace: str
    mirror: bool
    reach_removed: tuple[str, ...] = ()


def cursor_key(org: str, namespace: str) -> str:
    """The state key of a namespace's cursor: the pair as JSON, which no other pair
    shares whatever its names hold."""
    return json.dumps([org, namespace])


def fence_key(org: str, namespace: str) -> str:
    """The state key of the keys of a page's rows, which a namespace's turn writes before
    the page's first insert."""
    return json.dumps([org, namespace, "fence"])


def fence_value(keys: Iterable[CheckKey]) -> list[list[Any]]:
    """`keys` as the fence row keeps them: each (source_name, owner_uri, asserter,
    relation) once, with the [to_key, from_key] of its keys, so an item's further links
    on a page add two numbers each."""
    ends: dict[tuple[str, str, str, str], list[list[int]]] = {}
    for source_name, owner_uri, asserter, relation, to_key, from_key in keys:
        ends.setdefault((source_name, owner_uri, asserter, relation), []).append([to_key, from_key])
    return [[*head, pairs] for head, pairs in ends.items()]


def fence_keys(value: Sequence[Sequence[Any]]) -> list[CheckKey]:
    """The check keys of a fence row (`fence_value`)."""
    return [stored_check_key((*head, to, frm)) for *head, pairs in value for to, frm in pairs]


def stored_check_key(raw: Sequence[Any]) -> CheckKey:
    """A check key as a state row keeps it, a JSON list."""
    return (str(raw[0]), str(raw[1]), str(raw[2]), str(raw[3]), int(raw[4]), int(raw[5]))


def stored_link_key(raw: Sequence[Any]) -> LinkKey:
    """A link key as the cursor keeps it, a JSON list."""
    return (str(raw[0]), str(raw[1]), str(raw[2]), int(raw[3]), int(raw[4]))


def stored_tail_key(raw: Sequence[Any]) -> TailKey:
    """The tail's position as the cursor keeps it, a JSON list."""
    return (int(raw[0]), str(raw[1]), str(raw[2]), str(raw[3]), int(raw[4]), int(raw[5]))


def org_prefix(org: str) -> str:
    """The start of every state key of an org's namespaces, and of no other org's."""
    return json.dumps([org, ""]).removesuffix('""]')


def checked_target(to_address: str) -> bool:
    """Whether a link to `to_address` gets a check row: any target but a person entity."""
    ref = parse_entity(to_address)
    return ref is None or ref.kind != PERSON_KIND


def address_parts(address: str) -> tuple[str, str]:
    """(scheme, container) of a canonical address, its query and fragment dropped: an
    entity address gives `entity` and `entity:<kind>`; a web address gives
    `https://<host>` (lower-cased, without user info and port), so one site can be
    declared; any other address its lower-cased scheme, `<scheme>://` and `<scheme>:`
    alike (`legacy:42` gives `legacy`, as a declared `Legacy:` is stored), and an address
    that starts with none ''. The container is the address up to its last `/`, or the
    address itself when its only `/` are those of `://`."""
    if (ref := parse_entity(address)) is not None:
        return "entity", f"entity:{ref.kind}"
    a = address.split("#", 1)[0].split("?", 1)[0]
    scheme, sep, rest = a.partition("://")
    if not sep:
        m = _SCHEME_PREFIX.match(a)
        return (m[1].lower() if m else ""), _parent(a)
    s = scheme.lower()
    if s not in _WEB:
        return s, f"{scheme}://{_parent(rest)}"
    authority, slash, path = rest.partition("/")
    try:
        host = urlsplit(a).hostname or ""
    except ValueError:  # a malformed bracketed host
        host = ""
    return f"https://{host}", f"{s}://{_parent(authority.lower() + slash + path)}"


def _parent(path: str) -> str:
    """`path` up to its last `/`, or `path` itself when it holds none."""
    cut = path.rfind("/")
    return path[:cut] if cut >= 0 else path


def parse_schemes(values: Sequence[str]) -> tuple[str, ...]:
    """The declared unresolvable schemes in their stored form, sorted and each once: a
    value stripped and lower-cased, one trailing `://` or `:` dropped (`Legacy:` and
    `legacy://` store `legacy`); a web site as `https://<host>`, whichever of `http` and
    `https` it names. ValidationError `bad_scheme` naming the value's path for anything
    else, a bare `http` or `https` among them: web links are declared per site."""
    out: set[str] = set()
    for i, raw in enumerate(values):
        value = raw.strip().lower()
        value = value.removesuffix("://") if value.endswith("://") else value.removesuffix(":")
        scheme, sep, host = value.partition("://")
        if sep and scheme in _WEB and _HOST.fullmatch(host):
            out.add(f"https://{host}")
        elif not sep and _SCHEME.fullmatch(value) and value not in _WEB:
            out.add(value)
        else:
            field = f"profile.unresolvable_schemes[{i}]"
            raise ValidationError(
                f"{field}: {raw!r} is not a scheme (letters, digits, +, . or -, starting "
                "with a letter) or https://<host>.",
                reason="bad_scheme",
                field=field,
            )
    return tuple(sorted(out))


def settle(
    holders: Sequence[Holder],
) -> tuple[CheckState, tuple[str, ...], bool, tuple[str, ...]]:
    """(state, the ordinary holders sorted and HOLDERS_MAX at most, whether a mirror holds
    the target, the holders' removals): `resolved` when any namespace holds it, else
    `unresolved`. The removals are the sorted union, over the ordinary holders kept, of
    each one's: none when any of its holding rows carries none, so a target a plain row
    holds resolves for every reader of the namespace, else the union of its rows'. A mirror
    adds none: a target only a mirror holds counts as unresolved."""
    carried: dict[str, frozenset[str] | None] = {}  # None: a row of it carries none
    for h in holders:
        if not h.mirror:
            held = carried.get(h.namespace, frozenset())
            carried[h.namespace] = (
                held | set(h.reach_removed) if held is not None and h.reach_removed else None
            )
    ordinary = tuple(sorted(carried)[:HOLDERS_MAX])
    removed = sorted({e for ns in ordinary for e in carried[ns] or ()})
    state: CheckState = "resolved" if holders else "unresolved"
    return state, ordinary, any(h.mirror for h in holders), tuple(removed)


def check_row(
    end: LinkEnd,
    *,
    source_name: str,
    state: CheckState,
    holders: Sequence[str],
    mirrored: bool,
    at: datetime,
    holder_removed: Sequence[str] = (),
) -> dict[str, Any]:
    """The check row of `end`, every column: the link's identity tuple, actor, source
    class and removals copied from it, the removals of its target's holders
    (`holder_removed`, from `settle`), and its `version` the link's, so the rows of a
    link's versions stand in the link's own order whatever the clocks of the replicas
    their inserts reach, a retraction's tombstone above the row of the version it
    retracts. Its label set is 0: a derivation reads no link row that carries one
    (`labels.derivable`)."""
    scheme, container = address_parts(end.to_address)
    return {
        "org": end.org,
        "namespace": end.namespace,
        "source_name": source_name,
        "owner_uri": end.owner_uri,
        "asserter": end.asserter,
        "relation": end.relation,
        "to_key": end.to_key,
        "from_key": end.from_key,
        "to_address": end.to_address,
        "scheme": scheme,
        "container": container,
        "state": state,
        "holders": list(holders),
        "mirrored": int(mirrored),
        "link_version": end.link_version,
        "checked_at": at,
        "removed": 0,
        "agent": end.agent,
        "user_id": end.user_id,
        "session_id": end.session_id,
        "actor": end.actor,
        "source_class": end.source_class,
        "label_set_id": 0,
        "reach_removed": sorted(end.reach_removed),
        "holder_removed": sorted(holder_removed),
        "version": end.link_version,
    }


def tombstone_row(end: LinkEnd, *, source_name: str, at: datetime) -> dict[str, Any]:
    """The check row of a retracted link: `unresolved`, no holders and no holders'
    removals, `removed` 1, with the link's own removals."""
    row = check_row(
        end, source_name=source_name, state="unresolved", holders=(), mirrored=False, at=at
    )
    return row | {"removed": 1}


def stamp(state: Mapping[str, Any]) -> str:
    """The digest of a namespace's cursor state that each cursor write of the check worker
    stores in it (`STAMP`). A build without the check rows' label columns rewrites the
    state and keeps the digest it found, so the state reads `stale` here after."""
    body = json.dumps({k: v for k, v in state.items() if k != STAMP}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def stale(state: Mapping[str, Any]) -> bool:
    """Whether a build without the check rows' label columns wrote a namespace's cursor
    state last, so the rows it wrote lack their link's removals: the state holds a walk
    position but not its digest (`stamp`). An empty state is a first visit."""
    return bool(state.get("after") or state.get("backfill")) and state.get(STAMP) != stamp(state)


def rewalk(state: dict[str, Any], settled: int) -> bool:
    """Restart the walk of a namespace's links when its cursor state is `stale`: the
    backfill again from the zero key below `settled`, then the tail from where the older
    build left it (`resume_after`: its tail position, or its unfinished backfill's bound),
    not from the backfill's bound, since the backfill reads live links alone and a link
    retracted since must still be tombstoned. An earlier re-walk's resume point is older
    and is kept, as are the rotation's and the reconcile walk's. True when it restarted
    the walk."""
    if not stale(state):
        return False
    old = state.pop("after", None) or [int(state["backfill"]["to"]), "", "", "", 0, 0]
    state.setdefault("resume_after", old)
    state["backfill"] = {"to": settled, "key": list(LINK_KEY_ZERO)}
    return True


def walked(state: Mapping[str, Any]) -> bool:
    """Whether the check worker's cursor state of a namespace says its first walk of the
    namespace's links is done: the version tail runs (`after`), no backfill is under way,
    and no build without the check rows' label columns wrote the state last (`stale`),
    whose rows the walk rebuilds. Empty before the worker's first visit."""
    return bool(state.get("after")) and not state.get("backfill") and not stale(state)


def lapped_at(state: Mapping[str, Any]) -> datetime | None:
    """When the check worker's recheck rotation of a namespace last ended a lap, from its
    cursor state; None before the first lap ended. The same for every caller: the time of
    a row's own check moves only for a target no namespace holds."""
    at = state.get("lap_at")
    return datetime.fromtimestamp(int(at), UTC) if at else None


def check_key(row: Mapping[str, Any]) -> CheckKey:
    """A check row's key after its namespace."""
    return (
        str(row["source_name"]),
        str(row["owner_uri"]),
        str(row["asserter"]),
        str(row["relation"]),
        int(row["to_key"]),
        int(row["from_key"]),
    )
