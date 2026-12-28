"""What a `namespace_scope=all_mine` search reads.

The namespace the call addressed, first, and up to a cap more of the caller's
own namespaces (`resolve_my_namespaces`, narrowed to the kinds a fan-out
sweeps). The cap and kinds default to `memory_search_fanout_max_namespaces`
and `memory_search_fanout_kinds`; a caller may pass its own, as knowledge.search
does with `knowledge_search_max_namespaces` and `knowledge_search_fanout_kinds`. The
transport authorized the addressed namespace, and a fan-out only widens a
search, so that namespace is read first and no earlier tier can end the search
before it. Code and QA indexes are readable namespaces too, but they are
reached by name or by their own tools, never swept for a personal fact.

A request that names its namespaces (`search.query`'s `namespaces`) reads those
instead: inside `named_scope` every fan-out of its org is the named set, already
checked readable, in its own order, and each search cuts it at its own cap.

Under an audience the fan-out also names the caller's namespaces of its kinds that the
audience cut, up to the cap (`Fanout.audience_cut`): a search that counts what it
withheld reads them beside the others and serves nothing of theirs. When more were cut
than the cap, the search cannot count what it lost past it, and says so
(`AudienceCut.uncounted`); so does a named set, whose cut names no search reads.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import NamedTuple

from server.auth import context, reach
from server.auth.default_namespace import auth_off_subject
from server.auth.directory import directory
from server.settings import settings


class Split(NamedTuple):
    """What a search addressed to one namespace reads, and what the cap cut."""

    read: list[str]
    skipped: list[str]


# The org and the readable namespaces a request named, while `named_scope` holds them.
_NAMED: ContextVar[tuple[str, tuple[str, ...]] | None] = ContextVar(
    "loom_named_namespaces", default=None
)


@contextmanager
def named_scope(org: str, names: Sequence[str] | None) -> Iterator[None]:
    """Within the block every fan-out of `org` (`resolve_fanout`, `namespaces_to_search`)
    is `names`, already checked readable, whatever scope a search asks for: no directory
    read, and each search cuts the set at its own cap. A task created inside the block
    keeps the set; one created after it does not. None, for a request that names no
    namespaces, leaves every fan-out as it is."""
    if names is None:
        yield
        return
    token = _NAMED.set((org, tuple(names)))
    try:
        yield
    finally:
        _NAMED.reset(token)


def _named(org: str) -> tuple[str, ...] | None:
    """The namespaces `named_scope` holds for `org`; None outside it or for another org."""
    held = _NAMED.get()
    return held[1] if held is not None and held[0] == org else None


class AudienceCut(NamedTuple):
    """The caller's namespaces of a search's scope that the request's audience cut, at
    most the search's cap of them, the most it reads, and whether it cut ones `names`
    leaves out, which are neither read nor counted: those past the cap, or every one
    where no read can count them (a named set, a search under a source filter)."""

    names: tuple[str, ...] = ()
    uncounted: bool = False

    @classmethod
    def of(cls, names: Sequence[str], cap: int) -> AudienceCut:
        """`names`, the cut namespaces of a search's scope, at most `cap` of them."""
        return cls(tuple(names[:cap]), len(names) > cap)


@dataclass(frozen=True)
class Fanout:
    """The caller's namespaces an all_mine search may read in `org`, before the cap."""

    org: str
    namespaces: tuple[str, ...]
    cap: int
    # The order is a priority (a scoped token's), read as strict tiers.
    ordered: bool = False
    # The public ones, which the cap drops before any private one, unless the
    # order is a priority. Not fetched when every namespace fits under the cap.
    public: frozenset[str] = frozenset()
    # The namespace kinds it spans when a search named them (knowledge.search).
    kinds: str | None = None
    # The set a request named (`named_scope`): no addressed namespace is put first.
    named: bool = False
    # The caller's namespaces of those kinds that the request's audience cut, up to `cap`.
    audience_cut: AudienceCut = AudienceCut()

    def split(self, namespace: str) -> Split:
        """A search addressed to `namespace` reads it first, then up to `cap`
        of the others in their own order. When the cap cuts, it drops public
        namespaces before private ones. A named set is read in its own order, the
        addressed namespace only when it is listed, and the cap counts the names
        besides the first."""
        if self.named:
            return Split(
                list(self.namespaces[: self.cap + 1]), list(self.namespaces[self.cap + 1 :])
            )
        others = [ns for ns in self.namespaces if ns != namespace]
        ranked = others
        if not self.ordered:
            ranked = [ns for ns in others if ns not in self.public]
            ranked += [ns for ns in others if ns in self.public]
        keep = set(ranked[: self.cap])
        read = [ns for ns in others if ns in keep]
        return Split([namespace, *read], [ns for ns in others if ns not in keep])


async def namespaces_to_search(
    org: str,
    namespace: str,
    namespace_scope: str | None,
    *,
    cap: int | None = None,
    kinds: str | None = None,
) -> Split:
    """What one search leg reads: the addressed `namespace`, and its fan-out besides
    (`fanout_to_search`), up to `cap` of them."""
    fanned = await fanout_to_search(org, namespace_scope, cap=cap, kinds=kinds)
    return Split([namespace], []) if fanned is None else fanned.split(namespace)


async def fanout_to_search(
    org: str, namespace_scope: str | None, *, cap: int | None = None, kinds: str | None = None
) -> Fanout | None:
    """The fan-out one search leg reads beside the addressed namespace: under `all_mine`
    the caller's, of `kinds` and cut at `cap` (the memory fan-out's settings by default),
    and inside `named_scope` the named set whatever `namespace_scope` says; None for a
    leg that reads the addressed namespace alone."""
    if namespace_scope != "all_mine" and _named(org) is None:
        return None
    return await resolve_fanout(org, cap, kinds)


async def resolve_fanout(org: str, cap: int | None = None, kinds: str | None = None) -> Fanout:
    """The caller's namespaces of the fan-out kinds, in their order, which is a
    priority only when `ordered` (a scoped token). `cap`: the most a search
    will read (the fan-out setting by default), so the public ones are fetched
    only when it would cut. `kinds`: the namespace kinds it spans (the memory
    fan-out's by default). Memoised for the request per org, cap, kinds and the
    audience that narrows it (`reach`): binding a principal clears the memo. Inside
    `named_scope` it is the named set, with no directory read and no memo: the set is
    the request's."""
    cap = settings.memory_search_fanout_max_namespaces if cap is None else cap
    if (named := _named(org)) is not None:
        return Fanout(
            org=org,
            namespaces=named,
            cap=cap,
            ordered=True,
            kinds=kinds,
            named=True,
            audience_cut=AudienceCut(uncounted=reach.audience_cut()),
        )
    # MCP resolves the fan-out that addresses a search before it binds the call's reach,
    # so a fan-out the audience narrows is never one resolved for the caller alone.
    bound = reach.current()
    key = (org, cap, kinds, bound.audience if bound is not None and bound.narrowed else None)
    memo = context.fanout_memo.get() or {}
    if (cached := memo.get(key)) is not None:
        return cached
    # With auth off there is no token, but the single user's grants still say
    # which namespaces are theirs. With auth on, no token means no namespaces.
    auth = context.current_auth()
    subject = auth_off_subject() if auth is None else None
    readable = await context.resolve_my_namespaces(org, subject)
    # A scoped or delegated claim may repeat a namespace; it is read once.
    mine = list(dict.fromkeys(await directory().fanout_namespaces(org, readable, kinds)))
    ordered = auth is not None and auth.has_ns_roles()
    public: set[str] = set()
    if len(mine) > cap and not ordered:
        # Only a scoped token's order is a priority. For anyone else the cut
        # keeps the private namespaces, the ones the search reads first. The
        # cap counts the namespaces besides the addressed one, so this may
        # fetch visibility when nothing ends up cut.
        public = await directory().public_namespaces(org, mine)
    fanout = Fanout(
        org=org,
        namespaces=tuple(mine),
        cap=cap,
        ordered=ordered,
        public=frozenset(public),
        kinds=kinds,
        audience_cut=await _audience_cut(org, readable, kinds, cap),
    )
    context.fanout_memo.set({**memo, key: fanout})
    return fanout


async def _audience_cut(
    org: str, readable: Sequence[str], kinds: str | None, cap: int
) -> AudienceCut:
    """The namespaces of `kinds` the request's audience cut, none of `readable`, sorted
    and at most `cap` of them: the gate noted each after the caller's own check passed,
    so the caller reads every one. An empty cut under no audience."""
    if not reach.narrowed():
        return AudienceCut()
    cut = sorted(reach.withheld_namespaces().difference(readable))
    return AudienceCut.of(await directory().fanout_namespaces(org, cut, kinds) if cut else [], cap)


def knowledge_search_reads_collections() -> bool:
    """Whether an all_mine knowledge search (and loom_search's knowledge leg) spans the
    caller's collections on this deployment: `knowledge_search_fanout_kinds` names
    `collection`, or is "" (every kind). The fan-out keeps a namespace with no kind row,
    but every collection has one (`collection.create` and the auto-registration write
    `collection`), so the setting alone decides. Parsed here, as
    `namespace_kinds.fanout_kinds` does, since this platform package imports no domain."""
    kinds = {k.strip() for k in str(settings.knowledge_search_fanout_kinds).split(",") if k.strip()}
    return not kinds or "collection" in kinds
