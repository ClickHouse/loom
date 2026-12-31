"""An org's embedding route: its own OpenAI-compatible endpoint serving the deployment's
embedding model (`org.set_embedding_endpoint`). Which calls a route carries, how a call is
judged and what an unserved call does: docs/architecture/embedding-routes.md.

A call's scope is the namespaces of the text it carries: what `storing` declares for
stored text, a job's attribution namespace, and what `endpoint_posture.carrying` names.
`choose` routes a call whose scope lies inside the route's scope (`in_scope`) when the
route serves the embedder's space, leaves a call wholly outside it to the deployment, and
otherwise follows the route's fallback. A search's query (an `embed` naming no scope)
always goes to the deployment.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import Iterable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal, NamedTuple
from urllib.parse import urlsplit, urlunsplit

from server.core import embedding_routes, label_scope, naming, secrets_at_rest
from server.core.background import detached_task
from server.core.errors import EmbeddingRouteHeld
from server.core.polled_copy import PolledCopy
from server.llm import customer
from server.llm.identity import NAMES_NONE
from server.settings import settings

log = logging.getLogger(__name__)

Role = Literal["served"]
ROLE: Role = "served"
# Words the read, the docs and the dashboard repeat: a route moves embedding calls alone.
EMBEDDING_ONLY = (
    "Embedding calls of these namespaces go to your endpoint. The deployment's language "
    "model still reads their content and your queries."
)
# not a setting: how long a job leaves work its route did not serve, other than for an
# open breaker (its time left); a setting change ends no hold sooner
HOLD_S = 300.0
# not a setting: how often one process writes a route's last error
_ERROR_EVERY_S = 60.0


@dataclass(frozen=True)
class Route:
    """One org's route as every process copies it, its key opened."""

    org: str
    base_url: str
    key: str
    # A key is stored that no sealing root opens: the route serves nothing.
    key_lost: bool
    fallback: bool
    concurrency: int
    # The fingerprints of the embedding spaces it was verified for.
    spaces: frozenset[str]
    generation: int
    held: bool
    admitted_host: str
    admitted_private: bool
    admitted_ranges: tuple[str, ...]
    # A last error is stored (`failed`), which an answer clears (`answered`).
    error_stored: bool = False
    role: Role = ROLE

    def cache_model(self, space: str) -> str:
        """The model the embedding caches keep this route's vectors of `space` under: never
        the deployment's, and none an earlier URL, key or verification of it wrote."""
        named = json.dumps(
            [self.org, self.role, endpoint_public(self.base_url), space, self.generation]
        )
        return "route:" + hashlib.sha256(named.encode()).hexdigest()


def endpoint_public(base_url: str) -> str:
    """An API root as the route compares and caches it: scheme and host lowercased, no
    trailing slash."""
    parts = urlsplit(base_url.strip())
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))


def spaces_of(raw: str) -> list[dict[str, object]]:
    """The verified spaces a row stores, as JSON: each `space`, `model`, `dims` and
    `verified_at`; [] for anything else."""
    try:
        found = json.loads(raw or "[]")
    except ValueError:
        return []
    return [s for s in found if isinstance(s, dict)] if isinstance(found, list) else []


def _route_of(row: dict[str, Any]) -> Route:
    enc = str(row["key_enc"] or "")
    key, lost = secrets_at_rest.unseal_or_lost(embedding_routes.KEY_PURPOSE, enc)
    return Route(
        org=str(row["org"]),
        base_url=str(row["base_url"]),
        key=key,
        key_lost=lost,
        fallback=bool(row["fallback"]),
        concurrency=max(1, int(row["concurrency"] or 1)),
        spaces=frozenset(str(s.get("space", "")) for s in spaces_of(str(row["spaces"]))),
        generation=int(row["generation"] or 0),
        held=bool(row["held"]),
        admitted_host=str(row["admitted_host"] or ""),
        admitted_private=bool(row["admitted_private"]),
        admitted_ranges=tuple(str(r) for r in row["admitted_ranges"] or ()),
        error_stored=bool(row["last_error"]),
    )


async def _read() -> dict[str, Route]:
    rows = await embedding_routes.all_rows()
    return {str(r["org"]): _route_of(r) for r in rows if r["role"] == ROLE and r["base_url"]}


# Every org's route, as this process last read them.
_routes: PolledCopy[dict[str, Route]] = PolledCopy("embedding routes", _read, log)


async def routes() -> dict[str, Route]:
    """Every org's route by org. Raises SwitchUnread when this process's copy is too old."""
    found = await _routes.get(
        refresh_s=settings.model_calls_policy_refresh_seconds,
        max_stale_s=settings.model_calls_policy_max_stale_seconds,
    )
    if found is None:
        raise customer.SwitchUnread(
            "the embedding routes could not be read; embedding calls wait until they are"
        )
    return found


async def route_of(org: str) -> Route | None:
    """`org`'s route; None when it has none. Raises SwitchUnread as `routes`."""
    return (await routes()).get(org)


def note_change() -> None:
    """Make the next call read the routes again, for a change just made here."""
    _routes.note_change()


# --- what a call carries ----------------------------------------------------------------

# The org and namespaces of the stored text a call carries (`storing`); None: undeclared.
_stored: ContextVar[tuple[str, tuple[str, ...]] | None] = ContextVar(
    "loom_route_stored", default=None
)
# The routes that answered calls made inside `noting`.
_answering: ContextVar[list[Route] | None] = ContextVar("loom_route_answering", default=None)
# Inside `deployment_own`: the call is the deployment's, never routed.
_own: ContextVar[bool] = ContextVar("loom_route_own", default=False)
# Inside `verifying`: every call goes to this route, uncached, with no fallback.
_verifying: ContextVar[Route | None] = ContextVar("loom_route_verifying", default=None)


class Stored(NamedTuple):
    """Where the text an embedding call carries is stored: `org`'s namespace `namespace`,
    under a label whose removal entries (`<ns>#<inc>:<rule>`, a row's `reach_removed`) are
    `removals`. The document helpers of `server.embedding.documents` take one, so every
    write path names it."""

    org: str
    namespace: str
    removals: Sequence[str] = ()


# Text of no org's namespace, such as a calibration's fixed corpus: the deployment's.
DEPLOYMENT_TEXT = Stored("", "")


@contextlib.contextmanager
def storing(org: str, stored_in: str, removals: Iterable[str] = ()) -> Iterator[None]:
    """Embedding calls made inside this block embed text stored in `org`'s namespace
    `stored_in`, under a label with the removal entries `removals`, whose namespaces every
    reader of `stored_in` reads and which join the call's scope. A row stored in a derived
    shadow is the shadow's text, whatever its label names."""
    names = [stored_in]
    if not naming.is_shadow(stored_in):
        names += [label_scope.removal_parts(entry)[0] for entry in removals]
    token = _stored.set((org, tuple(dict.fromkeys(names))))
    try:
        yield
    finally:
        _stored.reset(token)


@contextlib.contextmanager
def noting() -> Iterator[list[Route]]:
    """The routes that answer the embedding calls made inside this block, one entry a
    request: empty when the deployment's embedder answered them all."""
    answering: list[Route] = []
    token = _answering.set(answering)
    try:
        yield answering
    finally:
        _answering.reset(token)


@contextlib.contextmanager
def deployment_own() -> Iterator[None]:
    """Embedding calls made inside this block go to the deployment's embedder, whatever
    the org's route: the reference vectors a verification compares with."""
    token = _own.set(True)
    try:
        yield
    finally:
        _own.reset(token)


@contextlib.contextmanager
def verifying(route: Route) -> Iterator[None]:
    """Embedding calls made inside this block go to `route`, uncached and with no fallback:
    a verification's canaries."""
    token = _verifying.set(route)
    try:
        yield
    finally:
        _verifying.reset(token)


def is_verifying() -> bool:
    """Whether the current call is a verification's (`verifying`): its vectors are cached
    nowhere."""
    return _verifying.get() is not None


def _call_org() -> str:
    """The org the current call is for: the one its stored text is declared in
    (`storing`), else the model call's (`customer.current`)."""
    stored = _stored.get()
    return stored[0] if stored is not None else customer.current()


def _call_scope(org: str) -> tuple[tuple[str, str], ...] | None:
    """The (org, namespace) pairs of the text the current call carries; None for a
    request's call that declares none."""
    from server.llm import endpoint_posture  # it imports customer, which this module does

    stored = _stored.get()
    names: list[tuple[str, str]] = []
    if stored is not None:
        names = [(org, ns) for ns in stored[1]]
    elif customer.job_call():
        names = [(org, customer.attribution().namespace)]
    names += [(o or org, ns) for o, ns in endpoint_posture.carried()]
    return tuple(dict.fromkeys(names)) or None


# --- the route's scope ------------------------------------------------------------------


@dataclass
class _Registry:
    """The repositories of the routed orgs this process embedded for, as it last read them."""

    names: dict[str, frozenset[str]] = field(default_factory=dict)
    read_at: float | None = None  # monotonic, when the read that brought them began
    next_read: float = 0.0
    reading: asyncio.Task[None] | None = None
    # Each org asked for, with when (monotonic): a read covers those asked since the last.
    asked: dict[str, float] = field(default_factory=dict)


_registry = _Registry()


async def _org_repositories(org: str) -> frozenset[str] | None:
    """`org`'s repositories from this process's copy, read for every org in it at most
    every `embedding_route_scope_refresh_s` and kept while a failed read leaves a copy
    under `jwt_revocation_max_stale_seconds` old; None when unread. An org new to the copy
    waits for a read that covers it."""
    held = _registry
    held.asked[org] = time.monotonic()
    for _ in range(2):  # a read already running may have begun before `org` was asked for
        due = org not in held.names or time.monotonic() >= held.next_read
        if due and (held.reading is None or held.reading.done()):
            held.reading = detached_task(_read_registry(), name="route-repositories")
        if org in held.names or held.reading is None:
            break
        await asyncio.wait({held.reading})
    if held.read_at is None or time.monotonic() - held.read_at > (
        settings.jwt_revocation_max_stale_seconds
    ):
        return None
    return held.names.get(org)


async def _read_registry() -> None:
    """One statement for every org asked for since the last read (`Directory.repositories_of`):
    the refresh interval bounds the copy's staleness, so it forces no consistency."""
    from server.auth.directory import directory  # it imports the op modules

    held = _registry
    started = time.monotonic()
    since = started - settings.embedding_route_scope_refresh_s
    held.asked = {org: at for org, at in held.asked.items() if at >= since}
    try:
        held.names = await directory().repositories_of(sorted(held.asked))
        held.read_at = started
    except Exception as e:  # noqa: BLE001 — an unread registry leaves the copy's age to decide
        log.warning("embedding routes: the repositories could not be read (%s)", e)
    held.next_read = time.monotonic() + settings.embedding_route_scope_refresh_s


def drop_scope(org: str) -> None:
    """Read `org`'s repositories again at its next call: one was registered in this
    process."""
    _registry.names.pop(org, None)


async def in_scope(org: str, namespace: str) -> bool | None:
    """Whether a route of `org` may carry `namespace`'s text: True for a namespace an org
    admin's org-wide view shows with no grant or label of its own, False for a reserved
    name, a collection, a restricted namespace, a repository or a namespace with a default
    label, None when that cannot be told (no single namespace, or a classification that
    could not be read)."""
    from server.auth import namespace_labels, sharing
    from server.auth.directory import directory

    if namespace in NAMES_NONE:
        return None
    if naming.is_reserved_name(namespace) or sharing.is_collection(namespace):
        return False
    try:
        if namespace in await directory().restricted_set(org):
            return False
        if namespace in await namespace_labels.labelled_names(org):
            return False
    except Exception as e:  # noqa: BLE001 — an unread classification routes nothing
        log.debug("embedding routes: %s unclassified (%s)", namespace, type(e).__name__)
        return None
    repositories = await _org_repositories(org)
    if repositories is None:
        return None
    return namespace not in repositories


# --- the choice -------------------------------------------------------------------------


@dataclass
class _Breaker:
    failures: int = 0
    open_until: float = 0.0  # monotonic; 0 while closed
    logged_at: float = field(default=-_ERROR_EVERY_S)
    # This process stored a last error the route has not answered since.
    kept: bool = False
    cleared_at: float = field(default=-_ERROR_EVERY_S)


_breakers: dict[tuple[str, int], _Breaker] = {}


def _breaker(route: Route) -> _Breaker:
    key = (route.org, route.generation)
    held = _breakers.get(key)
    if held is None:
        for old in [k for k in _breakers if k[0] == route.org]:
            del _breakers[old]  # an earlier generation's
        held = _breakers[key] = _Breaker()
    return held


def open_for(route: Route) -> float:
    """Seconds `route`'s breaker stays open in this process; 0 when closed."""
    held = _breakers.get((route.org, route.generation))
    return max(0.0, held.open_until - time.monotonic()) if held is not None else 0.0


def _admits(route: Route) -> bool:
    """Whether the breaker lets a call through: closed, or open past its time, when one
    call tries the route and the next waits another period unless that one is answered."""
    held = _breaker(route)
    now = time.monotonic()
    if now < held.open_until:
        return False
    if held.open_until:
        held.open_until = now + settings.embedding_route_breaker_open_s
    return True


def answered(route: Route) -> None:
    """The route answered a call: its breaker closes, and its stored last error is
    cleared: at once when this process stored it, else at most once a minute while the
    routes' copy shows one (another process's, or one stored before a restart)."""
    if (answering := _answering.get()) is not None:
        answering.append(route)
    held = _breaker(route)
    held.failures = 0
    held.open_until = 0.0
    now = time.monotonic()
    if held.kept or (route.error_stored and now - held.cleared_at >= _ERROR_EVERY_S):
        held.kept = False
        held.cleared_at = now
        detached_task(_keep_error(route, ""), name="route-last-error", keep_keys=True)


def failed(route: Route, why: str) -> None:
    """The route did not answer a call, or refused it: after
    `embedding_route_breaker_failures` in a row its breaker opens. `why` is Loom's own
    wording, kept as the route's last error at most once a minute per process."""
    held = _breaker(route)
    held.failures += 1
    now = time.monotonic()
    if held.failures >= settings.embedding_route_breaker_failures:
        held.open_until = now + settings.embedding_route_breaker_open_s
    if now - held.logged_at >= _ERROR_EVERY_S:
        held.logged_at = now
        held.kept = True
        log.warning("embedding route of org %s failed: %s", route.org, why)
        detached_task(_keep_error(route, why), name="route-last-error", keep_keys=True)


async def _keep_error(route: Route, why: str) -> None:
    """Store `why` as the route's last error ("" clears it), unless the route changed
    since."""
    from server.auth.grant_claims import embedding_route_change
    from server.core.ch import set_query_tag
    from server.core.datetimes import naive_utc_now

    set_query_tag("embedding_route.last_error")
    try:
        async with embedding_route_change(route.org):
            row = await embedding_routes.get(route.org, route.role)
            if row is None or int(row["generation"]) != route.generation or not row["base_url"]:
                return
            if row["last_error"] == why:
                return  # another process's answer cleared it, or its failure kept the same
            await embedding_routes.write({**row, "last_error": why, "updated_at": naive_utc_now()})
    except Exception as e:  # noqa: BLE001 — a lost note leaves the log line, never a call
        log.warning("embedding routes: the last error was not kept (%s)", type(e).__name__)


def _serves(route: Route, space: str) -> str:
    """Why `route` does not serve a call of the embedder of `space` now; '' when it does."""
    if route.held:
        return "held by a platform admin"
    if settings.gateway_required():
        return "the deployment requires its inference gateway"
    if route.key_lost:
        return "its key opens under no sealing root"
    if not space or space not in route.spaces:
        return "not verified for the deployment's embedding model"
    if not _admits(route):
        return "failing"
    return ""


async def choose(space: str, *, query: bool) -> Route | None:
    """The route that serves the current embedding call of the embedder of `space` (its
    `embedding_space` fingerprint, '' for an embedder no route serves); None when the
    deployment's embedder does. `query`: the call is `embed`'s, a query unless it carries
    stored text. Raises EmbeddingRouteHeld when the call carries stored text of the
    route's scope that the route does not serve and its fallback is off, and SwitchUnread
    when the routes are unread and the call is not a search's query."""
    if _own.get():
        return None
    if (forced := _verifying.get()) is not None:
        return forced
    org = _call_org()
    if not org:
        return None
    scope = _call_scope(org)
    if query and scope is None:
        return None  # a search's query: the deployment's, and never held
    route = await route_of(org)
    if route is None:
        return None
    verdict = await _verdict(org, scope)
    if verdict == "outside":
        return None
    if verdict == "inside":
        why = _serves(route, space)
        if not why:
            return route
    elif verdict == "mixed":
        why = "the call also carries text of a namespace outside its scope"
    else:
        why = "the call names no namespace its text is stored in, or one not classified"
    if route.fallback:
        return None
    raise held(route, why)


async def _verdict(
    org: str, scope: tuple[tuple[str, str], ...] | None
) -> Literal["inside", "outside", "mixed", "unnamed"]:
    """Where the text of a call of `scope` lies against `org`'s route's scope: wholly inside
    it, wholly outside it, on both sides, or unnamed (the call declares none, or one of its
    namespaces could not be classified)."""
    if scope is None:
        return "unnamed"
    found = {await in_scope(org, ns) if o == org else False for o, ns in scope}
    if None in found:
        return "unnamed"
    if found == {True}:
        return "inside"
    return "outside" if found == {False} else "mixed"


def held(route: Route, why: str, *, wait_s: float = 0.0) -> EmbeddingRouteHeld:
    """The refusal of a call `route` did not serve, for `why`, with its fallback off:
    retried after `wait_s` when the route asked for a wait, else once its breaker closes,
    else after `HOLD_S`."""
    wait = wait_s or open_for(route) or HOLD_S
    return EmbeddingRouteHeld(
        f"The embedding route of this org did not serve this call ({why}), and its fallback "
        "to the deployment's embedding provider is off, so nothing was sent.",
        hold_s=wait,
    )


async def holds_writes(org: str) -> bool:
    """Whether `org` has a route whose fallback is off, or the routes are unread: its
    writes embed before they answer, so a held embed refuses the write."""
    try:
        route = await route_of(org)
    except customer.SwitchUnread:
        return True
    return route is not None and not route.fallback


async def routed_orgs() -> frozenset[str] | None:
    """The orgs with a route, whose jobs keep each namespace's rows apart; None when the
    routes are unread, so every org's are kept apart."""
    try:
        return frozenset(await routes())
    except customer.SwitchUnread:
        return None
