"""Namespace classification — the narrowing axis.

`loom.namespaces.visibility` only ever widens access (`public` = every
principal of the org). `classification = 'restricted'` says the opposite:
no default applies, and a read needs BOTH a token that names the namespace
explicitly AND a live direct grant (server/auth/authz.py, `_check_restricted`).

Two inputs, restricted wins:

* the code-plane repo config (`RepoConfig.classification`, no I/O) — so the
  private repository's index is restricted even if its directory row is lost
  or reset;
* the directory row (`loom.namespaces.classification`) — so any namespace of
  any kind (a tracker mirror, a memory namespace) can be
  restricted by the operator.

**This IS an authorization input**, unlike `namespace_visibility`, and it
fails CLOSED: one decision statement per org (`ch.decision_reads`), cached for
`_TTL_S`; on a ClickHouse error the last good snapshot for that org is served while
the read that filled it began under `jwt_revocation_max_stale_seconds` ago (the bound
a token check lives with); with no such snapshot the lookup raises
`ClassificationUnavailable`, whose text is `caller_text` of the failure (a Loom error's
code and message, any other error's kind), and the authorization gate denies.
A read that spans orgs fills the snapshots of all of them from one statement
(`restricted_sets`), under the same rule.
A *new* restriction is enforced in this process within `_TTL_S` while ClickHouse is
readable, and within `jwt_revocation_max_stale_seconds` while it is not. A stale
snapshot can never widen access on a namespace already restricted, and the config
input is never stale. The same read keeps each code namespace's effective join rule
(`code_join_policy`), which decides whether a repository branch takes its trunk's
readers (`branch_access`). Under either authority, once the read that filled the snapshot
began `jwt_revocation_max_stale_seconds` ago, `may_be_closed` takes every namespace of the
org as maybe closed, as with no snapshot. Under Postgres a namespace a notice named since
the read is maybe closed too, and every namespace while the head holds no snapshot of the
org, until its row is read again.

Under the Postgres authority the org's restricted, closed and code rows are read from the
head (the partial indexes `namespaces_restricted` and `namespaces_code`, one per arm of the
filter), kept for `_TTL_S` and patched by name from the registry's
notices (`server.core.registry_snapshots`). A failed read serves the last snapshot only
for a namespace no notice named since, while no registry move of the org was heard since
that read began, and while it began under `jwt_revocation_max_stale_seconds` ago; else it
raises `ClassificationUnavailable`. A restriction is then enforced in every process
within the listener's delay while Postgres is readable, and within
`jwt_revocation_max_stale_seconds` in one that cannot read it.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from server.auth.directory import ClassificationUnavailable
from server.code.domain.inheritance import BranchAccess
from server.core import pg, pg_registry
from server.core.background import bounded_gather
from server.core.ch_params import one_of
from server.core.errors import caller_text
from server.core.logging_config import log_value
from server.core.registry_snapshots import OrgSnapshots, Snapshot
from server.identity.domain.join_policy import CODE_KIND, effective_join_policy
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.code.domain.index.repos import RepoConfig

log = logging.getLogger(__name__)

RESTRICTED = "restricted"
STANDARD = "standard"
CLASSIFICATIONS = (STANDARD, RESTRICTED)

# Shorter than the visibility cache: a newly restricted namespace should be
# enforced within half a minute on every process.
_TTL_S = 30.0

# org -> (expires_at_monotonic, frozenset of restricted namespaces)
_cache: dict[str, tuple[float, frozenset[str]]] = {}
# org -> when the read that filled `_cache` began (monotonic), under either authority: how
# old the snapshot is (`_past_limit`).
_read_began: dict[str, float] = {}
# org -> namespaces whose directory row's rule is `closed`, from the read that fills `_cache`
# and kept as long (`may_be_closed`).
_closed: dict[str, frozenset[str]] = {}
# org -> each code namespace's effective join rule, from the same read (`code_join_policy`).
_code_join: dict[str, dict[str, str]] = {}
# org -> one set per ClickHouse read of the org under way: the names `note_restricted`
# noted while it ran, which `_keep` adds to what it read (`_noting`).
_noted: dict[str, list[set[str]]] = {}

# The orgs whose head snapshot `restricted_sets` reads at once under Postgres.
# not a setting: one request's fan-out; the Postgres pool bounds the total
_HEADS_AT_ONCE = 8


# The head's rows of each org's restricted or closed namespaces and of its code namespaces:
# (restricted, closed, a code namespace's effective join rule or None). Each arm of the
# filter is a partial index's predicate (schemas/pg_migrations/095_namespaces.sql and
# 146_namespaces_code.sql), so the read is a scan of those indexes, not of the org's rows.
_Rule = tuple[bool, bool, str | None]
_RULES = ("namespace", "classification", "join_policy", "kind", "visibility", "requires_approval")
_SNAPSHOT_ROWS = (
    "org = $1 AND (classification = 'restricted' OR join_policy = 'closed' OR kind = 'code')"
)


async def _head_rules(org: str) -> dict[str, _Rule]:
    rows = await pg_registry.select(_RULES, _SNAPSHOT_ROWS, org)
    return {str(r["namespace"]): _rule(r) for r in rows}


async def _head_rules_of(org: str, names: list[str]) -> dict[str, _Rule]:
    where = f"{_SNAPSHOT_ROWS} AND namespace = ANY($2::text[])"
    rows = await pg_registry.select(_RULES, where, org, names)
    return {str(r["namespace"]): _rule(r) for r in rows}


def _rule(row: Mapping[str, Any]) -> _Rule:
    """A directory row's (restricted, closed, code join rule): a ClickHouse row names the
    first two `restricted` and `closed`, a head row has its columns."""
    restricted = row.get("restricted", row.get("classification") == RESTRICTED)
    closed = row.get("closed", row.get("join_policy") == "closed")
    policy = effective_join_policy(dict(row)) if row.get("kind") == CODE_KIND else None
    return bool(restricted), bool(closed), policy


_head: OrgSnapshots[_Rule] = OrgSnapshots(_head_rules, _head_rules_of, lambda: _TTL_S)


def reset() -> None:
    """Drop every entry. For tests and an operator-facing cache flush."""
    _cache.clear()
    _read_began.clear()
    _closed.clear()
    _code_join.clear()
    _head.clear()


def note_restricted(org: str, namespace: str) -> None:
    """Add `namespace` to the org's snapshot right away, and to the snapshot each
    ClickHouse read of the org under way keeps — called by the writers that classify a
    row so this process enforces without waiting out the TTL."""
    if pg.enabled():
        _head.heard(org, namespace)  # read again at its next use, before the notice lands
    for names in _noted.get(org, ()):
        names.add(namespace)  # that read may return the rows from before the write
    hit = _cache.get(org)
    if hit is None:
        return
    _cache[org] = (hit[0], hit[1] | {namespace})


def note_code_join(org: str, namespace: str, policy: str) -> None:
    """Set a code namespace's join rule in the org's snapshot right away — called by the
    writer that changes it beside `note_restricted`, so this process's branch rules read
    the new rule without waiting out the TTL. Under Postgres `note_restricted` has the
    snapshot read again at its next use."""
    held = _code_join.get(org)
    if held is not None:
        held[namespace] = policy


def config_classification(org: str, namespace: str) -> str:
    """Classification from the code-plane repo config, `standard` when the
    namespace is not a configured code entry. No I/O."""
    from server.code.domain.index.repos import config_entry

    cfg = config_entry(org, namespace)
    if cfg is None:
        return STANDARD
    return str(getattr(cfg, "classification", STANDARD) or STANDARD)


async def restricted_set(org: str) -> frozenset[str]:
    """Namespaces of `org` whose directory row says `restricted`. The same read notes the
    rows whose rule is `closed` (`may_be_closed`)."""
    if pg.enabled():
        return await _restricted_in_head(org, None)
    now = time.monotonic()
    hit = _cache.get(org)
    if hit is not None and hit[0] > now:
        return hit[1]

    from server.core.ch import decision_reads, get_client

    client = get_client()
    if getattr(client, "_client", "absent") is None:
        # A process that never connected (a unit test, an offline CLI) has no
        # directory and therefore no directory-restricted (or closed) namespaces. Only a
        # connection that FAILS is an outage; see the module docstring.
        _closed[org] = frozenset()
        _code_join[org] = {}
        return frozenset()
    try:
        # A decision statement: its answer decides who reads a restricted namespace.
        with _noting((org,)) as noted, decision_reads():
            rows = await client.query_all(
                f"""
                SELECT namespace, {_RULE_COLUMNS}
                FROM loom.namespaces FINAL
                WHERE org = {{org:String}} AND {_RULE_ROWS}
                """,
                params={"org": org},
            )
    except Exception as e:
        stale = _stand_in(org)
        if stale is not None:
            log.warning(
                "namespace classification lookup failed for org %s; serving the "
                "last good snapshot (%d restricted): %s",
                log_value(org),
                len(stale),
                log_value(e),
            )
            return stale
        log.error(
            "namespace classification lookup failed for org %s and no snapshot may stand in: %s",
            log_value(org),
            log_value(e),
        )
        raise ClassificationUnavailable(caller_text(e)) from e

    return _keep(org, rows, now, noted[org])


# The ClickHouse statements' columns and rows beside `namespace`: what `_rule` reads.
_RULE_COLUMNS = (
    "classification = 'restricted' AS restricted, join_policy = 'closed' AS closed, "
    "kind, join_policy, visibility, requires_approval"
)
_RULE_ROWS = "(classification = 'restricted' OR join_policy = 'closed' OR kind = 'code')"


def _keep(
    org: str, rows: Iterable[Mapping[str, Any]], began: float, noted: Iterable[str]
) -> frozenset[str]:
    """The restricted names among `rows`, the restricted, closed or code directory rows
    of `org` read by the ClickHouse statement that began at `began`, and `noted`, the
    names `note_restricted` noted while it ran, kept as its snapshot for `_TTL_S` with its
    closed names and code join rules. A restriction is never undone, so a noted name is
    restricted whatever the rows, which may predate its write, say."""
    rules = {str(r["namespace"]): _rule(r) for r in rows if r.get("namespace")}
    for ns in noted:
        _, closed, policy = rules.get(ns, (False, False, None))
        rules[ns] = (True, closed, policy)
    return _kept(org, rules, None, began)


@contextlib.contextmanager
def _noting(orgs: Iterable[str]) -> Iterator[dict[str, set[str]]]:
    """The names `note_restricted` notes for each of `orgs` while the block reads them."""
    noted: dict[str, set[str]] = {org: set() for org in orgs}
    for org, names in noted.items():
        _noted.setdefault(org, []).append(names)
    try:
        yield noted
    finally:
        for org, names in noted.items():
            others = [held for held in _noted.get(org, ()) if held is not names]
            if others:
                _noted[org] = others
            else:
                _noted.pop(org, None)


def _stand_in(org: str) -> frozenset[str] | None:
    """The org's last good restricted set, for a ClickHouse read that failed: None with no
    snapshot, or once the read that filled it began `jwt_revocation_max_stale_seconds` or
    longer ago, so that the caller refuses rather than serve a set that may lack a
    restriction stored since."""
    hit = _cache.get(org)
    if hit is None or org not in _read_began or _past_limit(org):
        return None
    return hit[1]


def _past_limit(org: str) -> bool:
    """Whether the read that filled the org's snapshot began
    `jwt_revocation_max_stale_seconds` or longer ago; False with no read behind it (a
    process that never connected, an org Postgres stores no row of)."""
    began = _read_began.get(org)
    return (
        began is not None and time.monotonic() - began >= settings.jwt_revocation_max_stale_seconds
    )


def _kept(
    org: str, rules: Mapping[str, _Rule], expires: float | None, began: float
) -> frozenset[str]:
    """The restricted names of `rules`, from the read that began at `began`, kept with the
    closed names and code join rules until `expires` (`_TTL_S` from now for None)."""
    _read_began[org] = began
    names = frozenset(ns for ns, (restricted, _, _) in rules.items() if restricted)
    _closed[org] = frozenset(ns for ns, (_, closed, _) in rules.items() if closed)
    _code_join[org] = {ns: policy for ns, (_, _, policy) in rules.items() if policy is not None}
    _cache[org] = (time.monotonic() + _TTL_S if expires is None else expires, names)
    return names


async def restricted_sets(orgs: Sequence[str]) -> dict[str, frozenset[str]]:
    """`restricted_set` of each of `orgs`, for a read that spans orgs. The orgs whose
    snapshot is absent or lapsed are read in one statement, which fills the snapshot of
    each, one with no restricted or closed row included; an org whose snapshot is fresh
    is not read. When the statement fails each org it named is answered from its last
    good snapshot, and `ClassificationUnavailable` is raised if one of them has none
    that may stand in (`_stand_in`).
    Under Postgres each org's head snapshot answers, `_HEADS_AT_ONCE` read at once."""
    orgs = list(dict.fromkeys(orgs))
    if pg.enabled():
        heads = await bounded_gather(
            _HEADS_AT_ONCE, (_restricted_in_head(org, None) for org in orgs)
        )
        return dict(zip(orgs, heads, strict=True))
    now = time.monotonic()
    out: dict[str, frozenset[str]] = {}
    cold: list[str] = []
    for org in orgs:
        hit = _cache.get(org)
        if hit is not None and hit[0] > now:
            out[org] = hit[1]
        else:
            cold.append(org)
    if not cold:
        return out

    from server.core.ch import decision_reads, get_client

    client = get_client()
    if getattr(client, "_client", "absent") is None:
        # No directory, so no restricted or closed namespace: see `restricted_set`.
        for org in cold:
            _closed[org] = frozenset()
            _code_join[org] = {}
            out[org] = frozenset()
        return out
    in_orgs, params = one_of("org", cold, "orgs")
    try:
        # a decision statement, as in `restricted_set`
        with _noting(cold) as noted, decision_reads():
            rows = await client.query_all(
                f"""
                SELECT org, namespace, {_RULE_COLUMNS}
                FROM loom.namespaces FINAL
                WHERE {in_orgs} AND {_RULE_ROWS}
                """,
                params=params,
            )
    except Exception as e:  # whatever failed: the last snapshots answer, or the read refuses
        stale = {org: names for org in cold if (names := _stand_in(org)) is not None}
        if len(stale) < len(cold):
            log.error(
                "namespace classification lookup failed for %d orgs, %d of them with no "
                "snapshot that may stand in: %s",
                len(cold),
                len(cold) - len(stale),
                log_value(e),
            )
            raise ClassificationUnavailable(caller_text(e)) from e
        log.warning(
            "namespace classification lookup failed for %d orgs; serving the last good "
            "snapshot of each: %s",
            len(cold),
            log_value(e),
        )
        return out | stale
    by_org: dict[str, list[Mapping[str, Any]]] = {org: [] for org in cold}
    for row in rows:
        by_org[str(row["org"])].append(row)
    return out | {org: _keep(org, found, now, noted[org]) for org, found in by_org.items()}


async def _restricted_in_head(org: str, namespace: str | None) -> frozenset[str]:
    """`restricted_set` under Postgres. `namespace` is the one name the caller asks of,
    which a failed read may answer for (the module docstring)."""
    if pg.unstorable(org):
        _closed[org] = frozenset()
        _code_join[org] = {}
        return frozenset()  # Postgres stores no row of such an org
    try:
        snapshot = await _head.snapshot(org)
    except Exception as e:
        hit = _head.kept(org)
        if hit is None or not hit.may_stand_in(
            org, namespace, settings.jwt_revocation_max_stale_seconds
        ):
            log.error(
                "namespace classification lookup failed for org %s and no snapshot may "
                "stand in: %s",
                log_value(org),
                log_value(e),
            )
            raise ClassificationUnavailable(caller_text(e)) from e
        log.warning(
            "namespace classification lookup failed for org %s; serving the last good snapshot: %s",
            log_value(org),
            log_value(e),
        )
        snapshot = hit
    return _served(org, snapshot)


def _served(org: str, snapshot: Snapshot[_Rule]) -> frozenset[str]:
    """The restricted names of `snapshot`, kept for the readers that do no I/O."""
    return _kept(org, snapshot.rows, snapshot.expires, snapshot.began)


def may_be_closed(org: str, namespace: str) -> bool:
    """Whether (org, namespace)'s directory row may say `closed`: the org's snapshot
    (`restricted_set`, stale or not) lists it, or the rule is unknown: there is no
    snapshot, the read that filled it began `jwt_revocation_max_stale_seconds` or longer
    ago (`_past_limit`), or under Postgres a notice named the namespace since (pending in
    the head's snapshot until its next use reads the row again) or the head holds no
    snapshot of the org (a move that names no row dropped it, so the closed rows kept here
    may predate any change). No I/O. For a refusal's join hint, which on a closed
    repository would tell a caller with no grant or request there that the name exists,
    where `namespace.join` and `code.repos` answer it as absent, and for the names an MCP
    refusal suggests (`namespace_resolve.suggestable`)."""
    closed = _closed.get(org)
    heard = pg.enabled() and ((head := _head.kept(org)) is None or namespace in head.pending)
    return closed is None or namespace in closed or heard or _past_limit(org)


def code_join_policy(org: str, namespace: str) -> str | None:
    """The effective join rule of a code namespace's directory row, from the org's
    snapshot (`restricted_set`, stale or not); None with no snapshot, and for a namespace
    with no code row. No I/O."""
    return _code_join.get(org, {}).get(namespace)


def branch_access(cfg: RepoConfig) -> BranchAccess:
    """What decides whether a repository entry takes its trunk's readers, or gives its
    own, from the entry and the org's snapshot. No I/O: a caller that must not read an
    old snapshot awaits `restricted_set` first."""
    restricted = cfg.classification == RESTRICTED or _snapshot_restricted(cfg.org, cfg.namespace)
    return BranchAccess(
        field=cfg.inherits_trunk_access,
        classification=RESTRICTED if restricted else STANDARD,
        join_policy=code_join_policy(cfg.org, cfg.namespace),
        configured=cfg.source == "config",
    )


def _snapshot_restricted(org: str, namespace: str) -> bool:
    hit = _cache.get(org)
    return hit is not None and namespace in hit[1]


def is_restricted_cached(org: str, namespace: str) -> bool:
    """Synchronous, no I/O: the config input plus the org's cached snapshot
    (stale or not). For the writers that run AFTER the authorization gate in
    the same request — the trace row, the argument projection, the repo
    listing — the gate has already populated the snapshot, so this answers
    what the gate answered. With no snapshot it says False: those writers
    only reduce what is recorded and never widen a read."""
    if config_classification(org, namespace) == RESTRICTED:
        return True
    return _snapshot_restricted(org, namespace)


async def is_restricted(org: str, namespace: str) -> bool:
    """True when either input classifies (org, namespace) as restricted.
    Raises `ClassificationUnavailable` when the directory cannot be read
    and no snapshot may stand in (the module docstring) — the caller denies."""
    if config_classification(org, namespace) == RESTRICTED:
        return True
    if pg.enabled():
        return namespace in await _restricted_in_head(org, namespace)
    return namespace in await restricted_set(org)


async def may_administer(
    info: AuthInfo, org: str, namespace: str, *, row: dict[str, Any] | None
) -> bool:
    """Whether `info` may make or unmake admins of a namespace (claim release,
    adoption): for a restricted one, only as the restricted gate admits it at
    admin. `row`, the directory row the caller read, restricts too, since it may
    be newer than the classification snapshot. An unreadable classification
    refuses. These routes take no delegated token (no org role is delegated)."""
    from server.auth.authz import Role, restricted_allows

    try:
        restricted = await is_restricted(org, namespace)
    except ClassificationUnavailable:
        return False
    if not restricted:
        if row is None or row.get("classification") != RESTRICTED:
            return True
        note_restricted(org, namespace)  # the row is newer: the audit row reads the snapshot
    return await restricted_allows(info, Role.ADMIN, org, namespace)


__all__ = [
    "CLASSIFICATIONS",
    "RESTRICTED",
    "STANDARD",
    "branch_access",
    "code_join_policy",
    "config_classification",
    "is_restricted",
    "is_restricted_cached",
    "may_administer",
    "may_be_closed",
    "note_code_join",
    "note_restricted",
    "reset",
    "restricted_set",
    "restricted_sets",
]
