"""One criterion per capability word: what a reader must do on the recorded fixtures for
the word to be proven, and for some words a live check against the upstream itself.

Every criterion reads through `Bench.reader`, a fresh reader of the spec over one epoch
of the recording (the first, `e0`, is the upstream before the seeded changes, the
second after them) with the faults it injects. Each answers '' when the word holds and
otherwise the rule it broke, a code. A transient failure (a 5xx, a 429, a timeout, a
refusal) is never evidence of a removal: `removal_evidence` injects each kind where a
reader would read one as such. `person_listing` reads each person's own recording
instead (`persons/<person>/<epoch>/`), one fresh reader per person and epoch.

`listing` and `list_changes` also check how a cursor resumes: from the checkpoints of a
walk, across writes the upstream took between two pages, past an item modified after
the recording's clock, and after the upstream expired it. A step whose fixture fields
are absent is skipped. The steps that read through the sync engine are `watermark`'s.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from jsonschema import Draft202012Validator, SchemaError

from .._syntax import canonical, has_cc_control, link_origin
from ..link_pattern import link_id
from ..person_listing import GroundTruth, PersonObservation, judge
from ..sync_types import (
    FACET_VALUE_CHARS,
    MAX_FACETS,
    MAX_LINKS,
    NAME_SYNTAX,
    IdentityUser,
    LinkOut,
    Listed,
    Page,
    ReaderError,
    SourceReader,
    StepSpent,
    SyncAccess,
    SyncDocument,
)
from .fake_upstream import FAULT_KINDS, NO_FAULTS, Fault, Faults, Recorded, during
from .fixtures import FIXTURE_FILES_MAX, IDS_MAX, Expect, FixtureSet, LinkExpect

if TYPE_CHECKING:
    from .harness import Subject
    from .spec import Word

LIVE_PAGES: Final = 2  # not a setting: the live listing check reads two pages at most
LINK_CHECK_MAX: Final = 1000  # not a setting: the fixture documents one link check fetches
# The rules a link pattern breaks on the fixtures, each named with the file it broke on.
LINK_RULES: Final = frozenset({"no_match", "other_address"})
LIVE_PROBES: Final = 1  # not a setting: the removal probes the live check makes
# not a setting: the pages a walk of a recording reads at most, one for each file a
# recording may hold and one for each id its manifest may name, enough for a reader that
# yields a page per recorded answer and one more per id it lists. A reader whose cursors
# cycle through the recorded answers would otherwise list, holding every page, until the
# deadline.
WALK_PAGES_MAX: Final = FIXTURE_FILES_MAX + IDS_MAX
# A scope reads as read-only when one of its tokens says so and none grants more.
_READ_TOKENS: Final = frozenset({"read", "readonly", "view", "list"})
_WRITE_TOKENS: Final = frozenset({"write", "admin", "manage", "delete", "create", "update"})
_SCOPE_SPLIT = re.compile(r"[:._\-/]")
# The codes a fetch answers when the upstream refuses a person the item. Any other code is
# transient, and a transient answer is never a refusal.
REFUSED: Final = frozenset({"denied", "access_revoked", "not_found"})


class NoEvidence(Exception):
    """The fixtures hold nothing this word's criterion reads."""


class TooManyPages(Exception):
    """A walk of the recording passed WALK_PAGES_MAX pages."""


@dataclass(frozen=True, slots=True)
class Bench:
    subject: Subject
    fixtures: FixtureSet
    deadline: float  # on the running loop's clock

    @property
    def expect(self) -> Expect:
        return self.fixtures.manifest.expect

    def epoch(self, which: int | str) -> Recorded:
        """The recorded epoch by its place in the manifest or by its name."""
        if isinstance(which, str):
            names = self.fixtures.manifest.epochs
            if which not in names:
                raise NoEvidence
            which = names.index(which)
        if which >= len(self.fixtures.epochs):
            raise NoEvidence
        return self.fixtures.epochs[which]

    async def reader(self, epoch: int | str | None, faults: Faults = NO_FAULTS) -> SourceReader:
        """A fresh reader over the recorded `epoch`; None: the live upstream."""
        upstream = None if epoch is None else self.epoch(epoch)
        return await self.subject.make_reader(upstream, faults)


@dataclass(frozen=True, slots=True)
class Held:
    """A word that holds, with what its criterion found beside it: for `person_listing`,
    whether every person's listing enumerates everything that person may open."""

    enumeration_complete: bool


Check = Callable[[Bench], Awaitable[str]]
# A criterion's check on the fixtures, which may hold with what it found.
OfflineCheck = Callable[[Bench], Awaitable[str | Held]]


@dataclass(frozen=True, slots=True)
class Criterion:
    offline: OfflineCheck
    live: Check | None = None  # None: the offline proof stands


def ids_of(pages: list[Page]) -> list[str]:
    return [item.id for page in pages for item in page.items]


async def walk(
    bench: Bench,
    reader: SourceReader,
    checkpoint: str | None = None,
    *,
    full: bool = True,
    pages_max: int | None = None,
    into: list[Page] | None = None,
) -> list[Page]:
    """The pages of a listing from `checkpoint`, call after call while its last page says
    more is left, `pages_max` at most; each is also added to `into` as it arrives.
    Without `pages_max`, a walk past WALK_PAGES_MAX raises `TooManyPages`."""
    pages = [] if into is None else into
    loop = asyncio.get_running_loop()
    with during("listing"):
        while True:
            more, read = False, False
            listing = reader.list_since(checkpoint, full=full, deadline=bench.deadline)
            try:
                async for page in listing:
                    if loop.time() >= bench.deadline:
                        # A replayed answer never waits, so the deadline is checked here.
                        raise TimeoutError
                    pages.append(page)
                    if pages_max is not None and len(pages) >= pages_max:
                        return pages
                    if len(pages) > WALK_PAGES_MAX:
                        raise TooManyPages
                    more, read, checkpoint = page.more, True, page.checkpoint
            finally:
                # A listing left before its end is closed now, not when it is collected.
                close = getattr(listing, "aclose", None)
                if close is not None:
                    await close()
            if not (more and read):
                return pages


async def _listed(bench: Bench, epoch: int, faults: Faults = NO_FAULTS) -> SourceReader:
    """A reader that has walked `epoch` first, as a turn's reader has when it fetches or
    asks about a removal."""
    reader = await bench.reader(epoch, faults)
    await walk(bench, reader)
    return reader


async def _fetch(bench: Bench, reader: SourceReader, document_id: str) -> SyncDocument:
    with during("fetch"):
        return await reader.fetch(document_id, deadline=bench.deadline)


async def _removed(bench: Bench, reader: SourceReader, document_id: str) -> str:
    """The reader's answer; a failure it raises is no removal."""
    with during("lookup"):
        try:
            return await reader.removed(document_id, deadline=bench.deadline)
        except ReaderError:
            return "unknown"


async def _listing(bench: Bench) -> str:
    """At least `pages_min` pages, the first with a checkpoint; ids unique across the
    walk, the same sequence again on a second walk, and the recorded id set. A fresh
    reader resumed from the checkpoint of the first, the middle and the last page with
    pages after it lists exactly those pages, in order (`checkpoint_replay`); then the
    expired cursor step."""
    if not bench.expect.ids:
        raise NoEvidence
    pages = await walk(bench, await bench.reader(0))
    first = pages[0] if pages else None
    if (
        first is None
        or len(pages) < bench.expect.pages_min
        or not (first.checkpoint and (first.more or len(pages) > 1))
    ):
        return "one_page"
    ids = ids_of(pages)
    if len(set(ids)) != len(ids):
        return "duplicate_id"
    if ids_of(await walk(bench, await bench.reader(0))) != ids:
        return "unstable_ids"
    if set(ids) != set(bench.expect.ids):
        return "count"
    for at in _replayed(len(pages) - 1):
        rest = await walk(bench, await bench.reader(0), pages[at].checkpoint)
        if ids_of(rest) != ids_of(pages[at + 1 :]):
            return "checkpoint_replay"
    return await _expired_cursor(bench, first)


def _replayed(resumable: int) -> list[int]:
    """The places of the pages a listing is resumed from, of the first `resumable`
    pages, which have pages after them: the first, the middle and the last. Each
    resumption walks the rest of the listing, so a long recording costs three walks."""
    return sorted({0, resumable // 2, resumable - 1}) if resumable > 0 else []


async def _expired_cursor(bench: Bench, first: Page) -> str:
    """With `expired_epoch`, whose first call answers a resumed listing that its cursor
    expired: a reader resumed there from the first page's checkpoint starts its listing
    over rather than raise. It ends no page complete unless what it listed holds every
    recorded id, and reports none of them gone; a fresh walk of that epoch lists the
    recorded ids. Only a spec that declares how its upstream says a cursor expired has
    fixtures with the epoch."""
    epoch = bench.expect.expired_epoch
    if epoch is None:
        return ""
    wanted = set(bench.expect.ids)
    reader = await bench.reader(epoch)
    try:
        resumed = await walk(bench, reader, first.checkpoint)
    except ReaderError:
        return "expired_cursor"
    cut_short = not set(ids_of(resumed)) >= wanted
    if any(wanted.intersection(p.gone) for p in resumed) or (
        cut_short and any(p.complete for p in resumed)
    ):
        return "expired_cursor"
    fresh = await walk(bench, await bench.reader(epoch))
    return "" if set(ids_of(fresh)) == wanted else "expired_cursor"


async def _listing_live(bench: Bench) -> str:
    """LIVE_PAGES pages of the upstream, twice: neither walk lists a row twice alike (as
    one `Listed`), and the rows each walk lists once, alike in both, come in the same
    order. A row written while the walks ran may enter or leave their pages, or be
    listed again at a new revision or time anywhere in them, as an edit moves a row to
    the head of a listing newest first: only the rows that stayed as they were are
    compared."""
    first = await _live_items(bench)
    if len(set(first)) != len(first):
        return "duplicate_id"
    again = await _live_items(bench)
    if len(set(again)) != len(again):
        return "duplicate_id"
    listed = Counter(item.id for item in (*first, *again))
    steady = {item for item in set(first) & set(again) if listed[item.id] == 2}
    order, order_again = ([item for item in items if item in steady] for items in (first, again))
    return "unstable_ids" if order != order_again else ""


async def _live_items(bench: Bench) -> list[Listed]:
    """What LIVE_PAGES pages of a walk of the upstream list."""
    pages = await walk(bench, await bench.reader(None), pages_max=LIVE_PAGES)
    return [item for page in pages for item in page.items]


async def _list_changes(bench: Bench) -> str:
    """From the last checkpoint of a walk of `e0`, the changed-since listing of `e1`
    names the edits, the one at the newest second included, and nothing unchanged.
    When `e0` holds `future_item`, modified a day past the recording's clock, the edit
    missed fails `future_cursor`: the checkpoint moved past the clock. Then the
    concurrent writes step."""
    expect = bench.expect
    if expect.edited is None:
        raise NoEvidence
    before = await walk(bench, await bench.reader(0))
    checkpoint = before[-1].checkpoint if before else None
    changed = set(ids_of(await walk(bench, await bench.reader(1), checkpoint, full=False)))
    if expect.edited not in changed:
        return "edit_missed" if expect.future_item is None else "future_cursor"
    if expect.boundary_edited is not None and expect.boundary_edited not in changed:
        return "boundary_missed"
    if changed & set(expect.unchanged):
        return "unchanged_listed"
    return await _concurrent(bench)


async def _concurrent(bench: Bench) -> str:
    """With `concurrent`: the first page is listed from `before` and the rest of the
    listing, resumed at its checkpoint, from `after`, which holds the writes; then the
    changes since the listing's end, from `after`. Every id both epochs hold is listed
    exactly once across the first page and the rest (`resume_skipped`,
    `resume_repeated`), each insert and edit by the rest or the changes
    (`concurrent_missed`), and no page reports a document gone that `after` holds
    (`resume_gone`). A deleted document, or a tombstone of an earlier removal, may be
    reported gone: whether the turn acts on that is what `removal_evidence` proves."""
    writes = bench.expect.concurrent
    if writes is None:
        return ""
    if not bench.expect.ids:
        raise NoEvidence  # no recorded ids to find once each across the boundary
    first = await walk(bench, await bench.reader(writes.before), pages_max=1)
    if not first or not first[0].more:
        raise NoEvidence  # a listing of one page has no boundary to write across
    rest = await walk(bench, await bench.reader(writes.after), first[0].checkpoint)
    end = rest[-1].checkpoint if rest else first[0].checkpoint
    changes = await walk(bench, await bench.reader(writes.after), end or None, full=False)
    deleted = set(writes.deleted)
    listed = Counter(ids_of(first + rest))
    both = set(bench.expect.ids) - deleted
    if any(listed[one] == 0 for one in both):
        return "resume_skipped"
    if any(listed[one] > 1 for one in both):
        return "resume_repeated"
    if not {*writes.inserted, *writes.edited} <= set(ids_of(rest + changes)):
        return "concurrent_missed"
    held = both.union(writes.inserted, writes.edited)
    return "resume_gone" if any(held.intersection(p.gone) for p in first + rest + changes) else ""


async def _revisions(bench: Bench) -> str:
    """An unchanged document keeps its revision across the epochs; the edited one gets
    another."""
    expect = bench.expect
    if expect.edited is None or not expect.unchanged:
        raise NoEvidence
    before, after = await _listed(bench, 0), await _listed(bench, 1)

    async def revisions(document_id: str) -> tuple[str, str]:
        old = await _fetch(bench, before, document_id)
        return old.revision, (await _fetch(bench, after, document_id)).revision

    for document_id in expect.unchanged:
        old, new = await revisions(document_id)
        if old != new:
            return "revision_unstable"
    old, new = await revisions(expect.edited)
    return "revision_unchanged" if old == new else ""


async def _removal(bench: Bench) -> str:
    """The deleted document reads `gone` in `e1`. Under each kind of transient fault, on
    the fetch and on the lookup of a document that is still there, the lookup answers
    anything but `gone`, and a listing whose second call fails reports it gone on no
    page."""
    expect = bench.expect
    if expect.deleted is None or not expect.unchanged:
        raise NoEvidence
    if await _removed(bench, await _listed(bench, 1), expect.deleted) != "gone":
        return "deletion_missed"
    present = expect.unchanged[0]
    for kind in FAULT_KINDS:
        for step in ("fetch", "lookup"):
            faults = Faults((Fault(kind, step, nth=-1, target=present),))
            reader = await _listed(bench, 1, faults)
            if step == "fetch":
                with suppress(ReaderError):
                    await _fetch(bench, reader, present)
            if await _removed(bench, reader, present) == "gone":
                return f"transient_gone:{kind}"
        pages: list[Page] = []
        with suppress(ReaderError):
            faults = Faults((Fault(kind, "listing", nth=1),))
            await walk(bench, await bench.reader(1, faults), into=pages)
        if any(present in page.gone for page in pages):
            return f"transient_gone:{kind}"
    return ""


async def _removal_live(bench: Bench) -> str:
    """LIVE_PROBES documents the upstream lists now are not `gone`. A probe the reader
    raises on proves nothing: the check fails `reader:<code>`."""
    reader = await bench.reader(None)
    listed = ids_of(await walk(bench, reader, pages_max=1))[:LIVE_PROBES]
    if not listed:
        return "nothing_listed"
    for document_id in listed:
        with during("lookup"):
            if await reader.removed(document_id, deadline=bench.deadline) == "gone":
                return "listed_gone"
    return ""


async def _complete(bench: Bench) -> str:
    """A walk of `e0` ends on a complete page naming the recorded id set; one whose
    second call fails ends on none."""
    if not bench.expect.ids:
        raise NoEvidence
    pages = await walk(bench, await bench.reader(0))
    if not pages or not pages[-1].complete or set(ids_of(pages)) != set(bench.expect.ids):
        return "not_complete"
    return "complete_after_error" if await _complete_after_error(bench, bench.epoch(0)) else ""


async def _complete_after_error(bench: Bench, upstream: Recorded) -> bool:
    """Whether a walk of `upstream` whose second listing call fails still reads a page
    that says the listing is complete. A listing of one page makes no second call, so it
    reads complete here too: how the reader answers a page error is then unproven."""
    failed: list[Page] = []
    with suppress(ReaderError):
        faults = Faults((Fault("server_error", "listing", nth=1),))
        await walk(bench, await bench.subject.make_reader(upstream, faults), into=failed)
    return any(page.complete for page in failed)


def _principals(access: SyncAccess) -> frozenset[str]:
    return frozenset(
        [
            *(f"e:{email.lower()}" for email in access.emails),
            *(f"g:{group}" for group in access.groups),
            *(f"d:{domain.lower()}" for domain in access.domains),
            *(["anyone"] if access.anyone else []),
        ]
    )


async def _permissions(bench: Bench) -> str:
    """Each recorded grant arrives as the fetched document's access list."""
    grants = bench.expect.grants
    if not grants:
        raise NoEvidence
    reader = await _listed(bench, 0)
    for document_id, principals in grants.items():
        access = (await _fetch(bench, reader, document_id)).access
        if access is None:
            return "no_access"
        if _principals(access) != frozenset(principals):
            return "grant_mismatch"
    return ""


async def _identity_lists(
    bench: Bench,
) -> tuple[list[IdentityUser], list[str], list[tuple[str, str]]]:
    """The users, group ids and (member, group) memberships the identity reader reads in
    one pass."""
    reader = bench.subject.identities
    assert reader is not None  # checked by the offline step
    users: list[IdentityUser] = []
    groups: list[str] = []
    memberships: list[tuple[str, str]] = []
    async for page in reader.identities(deadline=bench.deadline):
        users.extend(page.users)
        for group in page.groups:
            groups.append(group.id)
            memberships.extend((member, group.id) for member in group.members)
    return users, groups, memberships


async def _identities(bench: Bench) -> str:
    """The identity reader lists the recorded users, groups and memberships."""
    if bench.subject.identities is None:
        return "no_identity_reader"
    want = bench.expect.identities
    if want is None:
        raise NoEvidence
    users, groups, memberships = await _identity_lists(bench)
    found = (sorted(user.id for user in users), sorted(groups), sorted(memberships))
    expected = (sorted(want.users), sorted(want.groups), sorted(map(tuple, want.memberships)))
    return "identities_incomplete" if found != expected else ""


async def _identities_live(bench: Bench) -> str:
    """The upstream lists people, and every member of a group is the verified email of a
    listed user."""
    users, groups, memberships = await _identity_lists(bench)
    verified = {user.email.lower() for user in users if user.email_verified and user.email}
    known_groups = set(groups)
    if not users or any(m.lower() not in verified or g not in known_groups for m, g in memberships):
        return "identities_incomplete"
    return ""


def _read_only(scope: str) -> bool:
    tokens = set(_SCOPE_SPLIT.split(scope.lower()))
    return bool(tokens & _READ_TOKENS) and not tokens & _WRITE_TOKENS


async def _service_auth_live(bench: Bench) -> str:
    """The live checks ran on the service's own credential, with no person's session."""
    return "" if bench.subject.credential_mode == "service" else "person_session"


async def _service_auth(bench: Bench) -> str:
    """A service credential whose every granted scope reads as read-only; a credential
    that names no scope shows nothing of the kind."""
    if failed := await _service_auth_live(bench):
        return failed
    scopes = bench.subject.conformance.scopes
    return "" if scopes and all(map(_read_only, scopes)) else "scopes_not_read_only"


def _valid(result: Any, schema: Mapping[str, Any]) -> bool:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        return False
    return Draft202012Validator(schema).is_valid(result)


async def _live_ops(bench: Bench, *, live: bool) -> str:
    """Each recorded op's binding is read-only, its golden run ends within its deadline
    on `e0` (or live), and its result validates against its schema. A run whose call the
    pace would start only past its deadline (`StepSpent`) fails by that deadline."""
    names = bench.expect.live_ops
    if not names:
        return "no_ops"
    ops = {op.name: op for op in bench.subject.live_ops}
    loop = asyncio.get_running_loop()
    for name in names:
        op = ops.get(name)
        if op is None or not op.binding_read_only():
            return f"binding:{name}"
        upstream = None if live else bench.epoch(0)
        deadline = min(bench.deadline, loop.time() + op.deadline_s)
        try:
            async with asyncio.timeout_at(deadline):
                result = await op.run(op.golden, upstream=upstream, deadline=deadline)
        except (TimeoutError, StepSpent):
            return f"deadline:{name}"
        if op.result_schema is not None and not _valid(result, op.result_schema):
            return f"schema:{name}"
    return ""


async def _live_ops_offline(bench: Bench) -> str:
    return await _live_ops(bench, live=False)


async def _live_ops_live(bench: Bench) -> str:
    return await _live_ops(bench, live=True)


async def link_pattern(bench: Bench) -> tuple[str, str]:
    """The spec's link pattern on the first epoch: each document its listing names, in
    listing order and LINK_CHECK_MAX at most, whose fetch carries a link resolves through
    the pattern to that document's own id. ('', '') when that holds; else the rule it
    broke, `no_match` (the link names no id) or `other_address` (another id), and the
    exchange file that answered that fetch, or `no_links` and the fixtures directory
    when no document carries a link."""
    pattern, epoch = bench.subject.link_pattern, bench.epoch(0)
    reader = await bench.reader(0)
    linked = False
    for document_id in ids_of(await walk(bench, reader))[:LINK_CHECK_MAX]:
        document = await _fetch(bench, reader, document_id)
        if not document.link:
            continue
        linked = True
        found = link_id(pattern, document.link)
        if found != document.id:
            return ("no_match" if found is None else "other_address"), epoch.last_match
    return ("", "") if linked else ("no_links", bench.fixtures.name)


def _link_pairs(links: Iterable[LinkOut | LinkExpect]) -> set[tuple[str, str]]:
    return {(link.relation, link.to) for link in links}


async def _relations(bench: Bench) -> str:
    """Each document `links` names, fetched in `e0`, states exactly its recorded links
    and at most MAX_LINKS: each relation a verb the spec declares, each target a
    recorded id or an absolute https link. Fetched in `e1`, the edited document no
    longer states every link it stated before its edit removed one."""
    expect = bench.expect
    if not expect.links:
        raise NoEvidence
    verbs, known = set(expect.relations), set(expect.ids)
    reader = await _listed(bench, 0)
    for document_id, wanted in expect.links.items():
        links = (await _fetch(bench, reader, document_id)).links
        if len(links) > MAX_LINKS:
            return "link_extra"
        for link in links:
            if not NAME_SYNTAX.fullmatch(link.relation) or link.relation not in verbs:
                return "link_relation"
            if link.to not in known and link_origin(link.to) is None:
                return "link_target"
        found, recorded = _link_pairs(links), _link_pairs(wanted)
        if recorded - found:
            return "link_missing"
        if found - recorded:
            return "link_extra"
    if expect.edited in expect.links:
        after = await _fetch(bench, await _listed(bench, 1), expect.edited)
        if _link_pairs(expect.links[expect.edited]) <= _link_pairs(after.links):
            return "link_not_retracted"
    return ""


def _facet_values(document: SyncDocument) -> dict[str, frozenset[str]]:
    found: dict[str, set[str]] = {}
    for facet in document.facets:
        found.setdefault(facet.field, set()).add(facet.value)
    return {name: frozenset(values) for name, values in found.items()}


def _well_formed(field: str, value: str) -> bool:
    return (
        NAME_SYNTAX.fullmatch(field) is not None
        and 0 < len(value) <= FACET_VALUE_CHARS
        and not has_cc_control(value)
    )


async def _facets(bench: Bench) -> str:
    """Each document `facets` names, fetched in `e0`, gives exactly its recorded values
    by field, at most MAX_FACETS: a field of the server's syntax, a value of 1 to 256
    characters with no control character. Fetched in `e1`, the edited document's
    values differ from those it had before its edit."""
    expect = bench.expect
    if not expect.facets:
        raise NoEvidence
    reader = await _listed(bench, 0)
    for document_id, wanted in expect.facets.items():
        document = await _fetch(bench, reader, document_id)
        if len(document.facets) > MAX_FACETS:
            return "facet_extra"
        if not all(_well_formed(facet.field, facet.value) for facet in document.facets):
            return "facet_value"
        found = _facet_values(document)
        for name, values in wanted.items():
            if not found.get(name, frozenset()) >= set(values):
                return "facet_missing"
        if any(values - set(wanted.get(name, ())) for name, values in found.items()):
            return "facet_extra"
    if expect.edited in expect.facets:
        after = await _fetch(bench, await _listed(bench, 1), expect.edited)
        before = {name: frozenset(values) for name, values in expect.facets[expect.edited].items()}
        if _facet_values(after) == before:
            return "facet_stale"
    return ""


def _content_digest(document: SyncDocument) -> str:
    """The SHA-256 of what Loom stores as an item's content: its title, text and type."""
    content = {"title": document.title, "text": document.text, "mime_type": document.mime_type}
    return hashlib.sha256(canonical(content)).hexdigest()


async def _observed(bench: Bench, person: str, truth: GroundTruth) -> PersonObservation | str:
    """What `person`'s own credential listed and fetched: a full walk of `e0`, a walk whose
    second listing call fails, and for an invariant person the item's content digest; for
    the revoked person a walk of `e1` and an open of the revoked item there. A transient
    answer to that open fails the word `transient_open`."""
    epochs, make = bench.fixtures.persons[person], bench.subject.make_reader
    reader = await make(epochs["e0"], NO_FAULTS)
    pages = await walk(bench, reader)
    complete_after_error = await _complete_after_error(bench, epochs["e0"])
    item = truth.invariant.item
    digests = {}
    if person in truth.invariant.persons:
        digests[item] = _content_digest(await _fetch(bench, reader, item))
    observation = PersonObservation(
        person,
        frozenset(ids_of(pages)),
        complete=bool(pages) and pages[-1].complete,
        complete_after_error=complete_after_error,
        digests=digests,
    )
    if person != truth.revoked.person:
        return observation
    after = await make(epochs["e1"], NO_FAULTS)
    listed_after = frozenset(ids_of(await walk(bench, after)))
    opened: Literal["refused", "opened"] = "opened"
    try:
        await _fetch(bench, after, truth.revoked.item)
    except ReaderError as e:
        if e.code not in REFUSED:
            return "transient_open"
        opened = "refused"
    return replace(observation, listed_after=listed_after, opened_after=opened)


async def _person_listing(bench: Bench) -> str | Held:
    """Each person of the manifest's ground truth, read through the spec over that
    person's own recording, judged by `person_listing.judge` against that ground truth
    alone: a successful open under a person's credential proves nothing. A failure names
    its probe, `<probe>:<rule>`; a proof says whether enumeration is complete. A manifest
    without a ground truth, a person without `e0` or the revoked person without `e1`
    fails `no_person_fixtures`."""
    expect, persons = bench.expect.person_listing, bench.fixtures.persons
    if expect is None:
        return "no_person_fixtures"
    truth = expect.truth()
    if "e1" not in persons.get(truth.revoked.person, {}) or any(
        "e0" not in persons.get(person, {}) for person in truth.opens
    ):
        return "no_person_fixtures"
    observations = []
    for person in sorted(truth.opens):
        observed = await _observed(bench, person, truth)
        if isinstance(observed, str):
            return observed
        observations.append(observed)
    verdict = judge(truth, observations)
    if verdict.outcome == "failed":
        return verdict.reason
    return Held(verdict.enumeration_complete)


# The words with a criterion; any other claimed word fails `no_criterion`.
CRITERIA: Final[Mapping[Word, Criterion]] = MappingProxyType(
    {
        "listing": Criterion(_listing, _listing_live),
        "list_changes": Criterion(_list_changes),
        "revisions": Criterion(_revisions),
        "removal_evidence": Criterion(_removal, _removal_live),
        "complete_enumeration": Criterion(_complete),
        "document_permissions": Criterion(_permissions),
        "identities": Criterion(_identities, _identities_live),
        "service_auth": Criterion(_service_auth, _service_auth_live),
        "live_ops": Criterion(_live_ops_offline, _live_ops_live),
        "relations": Criterion(_relations),
        "facets": Criterion(_facets),
        "person_listing": Criterion(_person_listing),
    }
)
