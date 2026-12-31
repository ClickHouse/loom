"""An org's embedding routes: its own OpenAI-compatible endpoints serving the deployment's
embedding models (`org.set_embedding_endpoint`). Which calls a route carries, how a call is
judged and what an unserved call does: docs/architecture/embedding-routes.md.

An org has one route per role: `served` stands in for the deployment's embedder, `content`
for the content namespaces' own endpoint under the Postgres authority. A call's scope is
the namespaces of the text it carries: what `storing` declares for stored text, a job's
attribution namespace, what `endpoint_posture.carrying` names, and for a search's query
the namespaces the search reads (`reading`). `choose` routes a call whose scope lies
inside the route's scope (`in_scope`, which a namespace's own admin widens with
`embedding_route_host`) when the route serves the embedder's space, leaves a call wholly
outside it to the deployment, and otherwise follows the route's fallback. A search's query
is never held: what the route does not carry or answer goes to the deployment.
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
from server.settings.catalog import url_host

log = logging.getLogger(__name__)

# The embedder a route stands in for: the deployment's (`served`), or the content
# namespaces' own endpoint (`content`).
Role = Literal["served", "content"]
ROLE: Role = "served"
ROLES: tuple[Role, ...] = ("served", "content")
# The provider a route's failure names inside a job's lane (`isolating`).
PROVIDER = "embed-route"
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

    @property
    def host(self) -> str:
        """The endpoint's host, which a namespace's opt-in names."""
        return url_host(self.base_url)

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


def spaces_json(spaces: Iterable[dict[str, object]]) -> str:
    """Verified spaces as a row stores them (`spaces_of` reads them back)."""
    return json.dumps(list(spaces))


def route_of_row(row: dict[str, Any]) -> Route:
    """The route a row names, its key opened (`Route.key_lost` when no root opens it)."""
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
        role="content" if row["role"] == "content" else "served",
    )


async def _read() -> dict[tuple[str, str], Route]:
    rows = await embedding_routes.all_rows()
    return {
        (str(r["org"]), str(r["role"])): route_of_row(r)
        for r in rows
        if r["role"] in ROLES and r["base_url"]
    }


# Every org's routes by (org, role), as this process last read them.
_routes: PolledCopy[dict[tuple[str, str], Route]] = PolledCopy("embedding routes", _read, log)


async def routes() -> dict[tuple[str, str], Route]:
    """Every route by (org, role). Raises SwitchUnread when this process's copy is too
    old."""
    found = await _routes.get(
        refresh_s=settings.model_calls_policy_refresh_seconds,
        max_stale_s=settings.model_calls_policy_max_stale_seconds,
    )
    if found is None:
        raise customer.SwitchUnread(
            "the embedding routes could not be read; embedding calls wait until they are"
        )
    return found


async def route_of(org: str, role: str = ROLE) -> Route | None:
    """`org`'s route of `role`; None when it has none. Raises SwitchUnread as `routes`."""
    return (await routes()).get((org, role))


def routes_in_hand() -> list[Route]:
    """Every route as the copy last read them, however old; none before the first read.
    What Health reads, with no read of its own."""
    return list((_routes.in_hand() or {}).values())


# The embedding space a queued or running model change moves to, as this process's
# configuration refresh last read it (`note_target`); '' for none.
_target = ""


def note_target(space: str) -> None:
    """The space a queued model change moves to ('' for none), from the configuration
    refresh: Health names the orgs whose route its rebuild waits on (`target_space`)."""
    global _target
    _target = space


def target_space() -> str:
    return _target


def note_change() -> None:
    """Make the next call read the routes again, for a change just made here."""
    _routes.note_change()


# --- what a call carries ----------------------------------------------------------------


@dataclass(frozen=True)
class Reads:
    """The namespaces of `org` a search reads with the vector of its query (`reading`).
    `unnamed` for a search that cannot name them before it embeds: its query goes to the
    deployment's embedder."""

    org: str
    namespaces: tuple[str, ...]

    @classmethod
    def of(cls, org: str, namespaces: Iterable[str]) -> Reads:
        return cls(org, tuple(dict.fromkeys(namespaces)))

    @classmethod
    def unnamed(cls, org: str) -> Reads:
        return cls(org, (UNNAMED,))


# What `Reads.unnamed` names: no single namespace, which no route's scope holds.
UNNAMED = "*"

# The org and namespaces of the stored text a call carries (`storing`); None: undeclared.
_stored: ContextVar[tuple[str, tuple[str, ...]] | None] = ContextVar(
    "loom_route_stored", default=None
)
# The namespaces the search whose query a call embeds reads (`reading`); None: none.
_reads: ContextVar[Reads | None] = ContextVar("loom_route_reads", default=None)
# The routes that answered calls made inside `noting`.
_answering: ContextVar[list[Route] | None] = ContextVar("loom_route_answering", default=None)
# Inside `deployment_own`: the call is the deployment's, never routed.
_own: ContextVar[bool] = ContextVar("loom_route_own", default=False)
# Inside `verifying`: every call goes to this route, uncached, with no fallback.
_verifying: ContextVar[Route | None] = ContextVar("loom_route_verifying", default=None)
# Inside `isolating`: a route's failure is raised as the provider's, for a job's lane to
# isolate the texts it fails (`server.embedding.routed.send`).
_isolating: ContextVar[bool] = ContextVar("loom_route_isolating", default=False)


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
def reading(reads: Reads) -> Iterator[None]:
    """Embedding calls made inside this block embed the query of a search reading
    `reads`: routed only when every namespace it reads is in the route's scope, and never
    held."""
    token = _reads.set(reads)
    try:
        yield
    finally:
        _reads.reset(token)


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


@contextlib.contextmanager
def isolating() -> Iterator[None]:
    """Inside this block a routed call the route does not answer, or refuses, with its
    fallback off raises ProviderUnavailableError as the deployment provider's outage would,
    rather than EmbeddingRouteHeld: a job's route lane then probes the route and isolates a
    text it fails (`server.embedding.outage`), and holds the route's work only once a probe
    goes unanswered. A route that is not served still raises EmbeddingRouteHeld."""
    token = _isolating.set(True)
    try:
        yield
    finally:
        _isolating.reset(token)


def is_isolating() -> bool:
    return _isolating.get()


def is_verifying() -> bool:
    """Whether the current call is a verification's (`verifying`): its vectors are cached
    nowhere."""
    return _verifying.get() is not None


def _call_org() -> str:
    """The org the current call is for: the one its stored text is declared in
    (`storing`), else the model call's (`customer.current`)."""
    stored = _stored.get()
    return stored[0] if stored is not None else customer.current()


def _searching(query: bool) -> Reads | None:
    """The reads of the search whose query the current call embeds; None when it is not
    one: an `embed` that declares no stored text, inside `reading`."""
    reads = _reads.get()
    return reads if query and reads is not None and _stored.get() is None else None


def _call_scope(org: str, reads: Reads | None) -> tuple[tuple[str, str], ...] | None:
    """The (org, namespace) pairs of the text the current call carries, or that the
    search whose query it embeds reads (`reads`); None for a request's call that declares
    none."""
    from server.llm import endpoint_posture  # it imports customer, which this module does

    stored = _stored.get()
    names: list[tuple[str, str]] = []
    if stored is not None:
        names = [(org, ns) for ns in stored[1]]
    elif reads is not None:
        names = [(reads.org, ns) for ns in reads.namespaces]
    elif customer.job_call():
        names = [(org, customer.attribution().namespace)]
    names += [(o or org, ns) for o, ns in endpoint_posture.carried()]
    return tuple(dict.fromkeys(names)) or None


# --- the route's scope ------------------------------------------------------------------


@dataclass
class _Registry:
    """The repositories and opted-in namespaces of the routed orgs this process embedded
    for, as it last read them."""

    names: dict[str, frozenset[str]] = field(default_factory=dict)
    # org -> namespace -> the host its own admin opted it in for (`embedding_route_host`)
    opted_in: dict[str, dict[str, str]] = field(default_factory=dict)
    read_at: float | None = None  # monotonic, when the read that brought them began
    next_read: float = 0.0
    reading: asyncio.Task[None] | None = None
    # Each org asked for, with when (monotonic): a read covers those asked since the last.
    asked: dict[str, float] = field(default_factory=dict)
    # The orgs the last read covered, brought or not: one it could not bring is read again
    # at `next_read`, not at each call.
    covered: frozenset[str] = frozenset()
    # Moves at each `drop_scope`: a read that began before it keeps nothing it read.
    drops: int = 0


_registry = _Registry()


async def _org_scope(org: str) -> tuple[frozenset[str], dict[str, str]] | None:
    """`org`'s repositories and opted-in namespaces from this process's copy, read for
    every org in it at most every `embedding_route_scope_refresh_s` and kept while a failed
    read leaves a copy under `jwt_revocation_max_stale_seconds` old; None when unread. An
    org new to the copy waits for a read that covers it; one that read failed to bring is
    read again at the next refresh."""
    held = _registry
    held.asked[org] = time.monotonic()
    for _ in range(2):  # a read already running may have begun before `org` was asked for
        if _due(org) and (held.reading is None or held.reading.done()):
            held.reading = detached_task(_read_registry(), name="route-repositories")
        if org in held.names or held.reading is None or held.reading.done():
            break
        await asyncio.wait({held.reading})
    if held.read_at is None or time.monotonic() - held.read_at > (
        settings.jwt_revocation_max_stale_seconds
    ):
        return None
    repositories = held.names.get(org)
    if repositories is None:
        return None
    return repositories, held.opted_in.get(org, {})


def _due(org: str) -> bool:
    """Whether a call for `org` starts a read: at the refresh, and at once for an org
    missing from the copy that the last read did not cover."""
    held = _registry
    missing = org not in held.names and org not in held.covered
    return missing or time.monotonic() >= held.next_read


async def _read_registry() -> None:
    """Two statements for every org asked for since the last read
    (`Directory.repositories_of`, `embedding_routes.opted_in_of`): the refresh interval
    bounds the copy's staleness, so it forces no consistency. A read that began before a
    `drop_scope` in this process changes nothing, so the next call reads again."""
    from server.auth.directory import directory  # it imports the op modules

    held = _registry
    started, drops = time.monotonic(), held.drops
    since = started - settings.embedding_route_scope_refresh_s
    held.asked = {org: at for org, at in held.asked.items() if at >= since}
    orgs = sorted(held.asked)
    found = None
    try:
        found = (
            await directory().repositories_of(orgs),
            await embedding_routes.opted_in_of(orgs),
        )
    except Exception as e:  # noqa: BLE001 — an unread registry leaves the copy's age to decide
        log.warning("embedding routes: the scope could not be read (%s)", e)
    if held.drops != drops:
        return
    if found is not None:
        held.names, held.opted_in = found
        held.read_at = started
    held.covered = frozenset(orgs)
    held.next_read = time.monotonic() + settings.embedding_route_scope_refresh_s


def drop_scope(org: str) -> None:
    """Read `org`'s scope again at its next call: a repository was registered in this
    process, or a namespace opted in or out."""
    held = _registry
    held.names.pop(org, None)
    held.opted_in.pop(org, None)
    held.covered -= {org}
    held.drops += 1


async def in_scope(org: str, namespace: str, host: str = "") -> bool | None:
    """Whether a route of `org` at `host` may carry `namespace`'s text: True for a
    namespace an org admin's org-wide view shows with no grant or label of its own, and
    for a collection, a restricted namespace, a repository or a namespace with a default
    label whose own admin opted it in for `host`; False for a reserved name and for the
    others; None when that cannot be told (no single namespace, or a classification that
    could not be read)."""
    from server.auth import namespace_labels, sharing
    from server.auth.directory import directory

    if namespace in NAMES_NONE:
        return None
    if naming.is_reserved_name(namespace):
        return False
    scope = await _org_scope(org)
    if scope is None:
        return None
    repositories, opted_in = scope
    opted = bool(host) and opted_in.get(namespace) == host
    if sharing.is_collection(namespace):
        return opted
    try:
        if namespace in await directory().restricted_set(org):
            return opted
        if namespace in await namespace_labels.labelled_names(org):
            return opted
    except Exception as e:  # noqa: BLE001 — an unread classification routes nothing
        log.debug("embedding routes: %s unclassified (%s)", namespace, type(e).__name__)
        return None
    return opted or namespace not in repositories


# --- the choice -------------------------------------------------------------------------


@dataclass
class _Breaker:
    failures: int = 0
    open_until: float = 0.0  # monotonic; 0 while closed
    logged_at: float = field(default=-_ERROR_EVERY_S)
    # This process stored a last error the route has not answered since.
    kept: bool = False
    cleared_at: float = field(default=-_ERROR_EVERY_S)
    # Searches' queries in a row the route did not answer in their short wait, and until
    # when (monotonic) this process's searches skip the route after that.
    late_queries: int = 0
    queries_skip_until: float = 0.0


_breakers: dict[tuple[str, str, int], _Breaker] = {}


def _breaker(route: Route) -> _Breaker:
    key = (route.org, route.role, route.generation)
    held = _breakers.get(key)
    if held is None:
        for old in [k for k in _breakers if k[:2] == key[:2]]:
            del _breakers[old]  # an earlier generation's
        held = _breakers[key] = _Breaker()
    return held


def open_for(route: Route) -> float:
    """Seconds `route`'s breaker stays open in this process; 0 when closed."""
    held = _breakers.get((route.org, route.role, route.generation))
    return max(0.0, held.open_until - time.monotonic()) if held is not None else 0.0


def went_down(route: Route, why: str) -> None:
    """A job's probe of `route` went unanswered: its breaker opens at once."""
    failed(route, why)
    _breaker(route).open_until = time.monotonic() + settings.embedding_route_breaker_open_s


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


def query_late(route: Route) -> None:
    """A search's query the route did not answer in its short wait: after
    `embedding_route_breaker_failures` in a row, this process's searches go to the
    deployment's embedder for `embedding_route_breaker_open_s`, and again after each late
    query past that until one is answered. The route's other calls still go to it, and
    nothing is stored: a slow query says nothing of them."""
    held = _breaker(route)
    held.late_queries += 1
    if held.late_queries >= settings.embedding_route_breaker_failures:
        held.queries_skip_until = time.monotonic() + settings.embedding_route_breaker_open_s


def _skips_queries(route: Route) -> bool:
    return time.monotonic() < _breaker(route).queries_skip_until


def answered(route: Route, *, query: bool = False) -> None:
    """The route answered a call (a search's `query`): its breaker closes, and its stored
    last error is cleared: at once when this process stored it, else at most once a minute
    while the routes' copy shows one (another process's, or one stored before a restart)."""
    if (answering := _answering.get()) is not None:
        answering.append(route)
    held = _breaker(route)
    held.failures = 0
    if query:
        held.late_queries = 0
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

    set_query_tag("embedding_route.last_error")
    try:
        async with embedding_route_change(route.org):
            row = await embedding_routes.get(route.org, route.role)
            if row is None or int(row["generation"]) != route.generation or not row["base_url"]:
                return
            if row["last_error"] == why:
                return  # another process's answer cleared it, or its failure kept the same
            await embedding_routes.write({**row, "last_error": why})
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


@dataclass(frozen=True)
class Choice:
    """The route an embedding call goes to. `searching`: the call embeds a search's query,
    which is never held: what the route does not answer goes to the deployment's embedder,
    within the search's bound."""

    route: Route
    searching: bool = False


async def choose(space: str, *, query: bool, role: str = ROLE) -> Choice | None:
    """The route of `role` that serves the current embedding call of the embedder of
    `space` (its `embedding_space` fingerprint, '' for an embedder no route serves); None
    when the deployment's embedder does. `query`: the call is `embed`'s, a query unless it
    carries stored text. Raises EmbeddingRouteHeld when the call carries stored text of the
    route's scope that the route does not serve and its fallback is off, and SwitchUnread
    when the routes are unread and the call is not a search's query."""
    if _own.get():
        return None
    if (forced := _verifying.get()) is not None:
        return Choice(forced)
    reads = _searching(query)
    org = reads.org if reads is not None else _call_org()
    if not org:
        return None
    scope = _call_scope(org, reads)
    searching = query and (reads is not None or scope is None)
    if searching and scope is None:
        return None  # a search's query that names no reads: the deployment's
    try:
        route = await route_of(org, role)
    except customer.SwitchUnread:
        if searching:
            return None
        raise
    if route is None:
        return None
    verdict = await _verdict(org, scope, route.host)
    if verdict == "outside":
        return None
    if verdict == "inside":
        if searching and _skips_queries(route):
            return None  # this process's searches skip a route that answers them too late
        why = _serves(route, space)
        if not why:
            return Choice(route, searching=searching)
    elif verdict == "mixed":
        why = "the call also carries text of a namespace outside its scope"
    else:
        why = "the call names no namespace its text is stored in, or one not classified"
    if route.fallback or searching:
        return None
    raise held(route, why)


async def _verdict(
    org: str, scope: tuple[tuple[str, str], ...] | None, host: str
) -> Literal["inside", "outside", "mixed", "unnamed"]:
    """Where the text of a call of `scope` lies against the scope of `org`'s route at
    `host`: wholly inside it, wholly outside it, on both sides, or unnamed (the call
    declares none, or one of its namespaces could not be classified)."""
    if scope is None:
        return "unnamed"
    found = {await in_scope(org, ns, host) if o == org else False for o, ns in scope}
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


async def lane_of(org: str, namespace: str, role: str = ROLE) -> Route | None:
    """The route a job's group of `org`'s `namespace` goes to, from the copy, for a job to
    give it a lane of its own beside the deployment's calls; None for the deployment's
    lane, and while the routes are unread (its calls are held as they are made). Each call
    still makes its own choice."""
    try:
        route = await route_of(org, role)
    except customer.SwitchUnread:
        return None
    if route is None or await in_scope(org, namespace, route.host) is not True:
        return None
    return route


async def holds_writes(org: str) -> bool:
    """Whether `org` has a route of the deployment's embedder whose fallback is off, or
    the routes are unread: its memory writes embed before they answer, so a held embed
    refuses the write."""
    try:
        route = await route_of(org)
    except customer.SwitchUnread:
        return True
    return route is not None and not route.fallback


async def routed_orgs() -> frozenset[str] | None:
    """The orgs with a route, whose jobs keep each namespace's rows apart; None when the
    routes are unread, so every org's are kept apart."""
    try:
        return frozenset(org for org, _ in await routes())
    except customer.SwitchUnread:
        return None
