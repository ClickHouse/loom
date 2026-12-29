"""Self-service repositories: loom.code_repos as a second source of ``RepoConfig``
beside LOOM_CODE_REPOS_JSON.

The environment variable is the operator's; this table is everyone's. A
person adds a repository (or a branch of one) from the Repositories page,
becomes its first maintainer (through a delegated token, the account that created
it does), and the ingest worker clones and indexes it.
``config_entries()`` (authorization) and ``configured_repos()`` (every other
reader) stay synchronous, so this module keeps an in-process snapshot refreshed by
``refresh_db_repos`` (boot and every ``code_repos_refresh_seconds`` on every process,
every ingest pass, every code.repos call, and at once after an add). Under the Postgres
authority each read after a process's first re-reads only the orgs whose entries changed.

A private remote's token is stored sealed (`server.core.secrets_at_rest`, with a
purpose of its own) and never returned over the wire.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

from server.code.domain import inheritance
from server.code.domain.index.remote import parse_remote, repo_key
from server.code.domain.index.repos import (
    INDEXER_VALUES,
    WHOLE_TREE,
    RepoConfig,
    config_entries,
    operator_routes,
    registry_repos,
    registry_unread,
    replace_registry_orgs,
    repo_for_namespace,
    set_operator_routes,
    set_registry_repos,
    under_access,
)
from server.code.domain.index.repos import reset_for_tests as reset_snapshot_for_tests
from server.core import governance_journal, pg, readiness
from server.core.diagnostics import public_diagnostics
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.secrets_at_rest import SealingUnavailable, root_names, seal, unseal
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger("loom.code_index.repo_registry")

_LOADED_AT: float = -1e12
_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,120}")
_NS_MAX = 63
# The length the readable part of a mirror's directory name is cut to.
# not a setting: a change renames every registry mirror, which each host then clones again.
_MIRROR_NAME_MAX = 40


def valid_repo(repo: str) -> bool:
    try:
        parse_remote(repo)
    except ValueError:
        return False
    return True


def normalize_remote(repo: str) -> tuple[str, str, str]:
    spec = parse_remote(repo)
    return spec.repo, spec.url, spec.provider


def valid_branch(branch: str) -> bool:
    b = branch or ""
    return bool(_BRANCH_RE.fullmatch(b)) and ".." not in b and not b.endswith(".lock")


def _slug(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")


def namespace_for(repo: str, branch: str, stem: str = "") -> str:
    """``code-<name>`` for the repository's main line, ``code-<name>-<branch>``
    otherwise — the shape the operator's entries already use
    (code-clickhouse, code-clickhouse-26-8). `stem`, when given, is the name in place of
    the repository's last path segment."""
    name = stem or _slug(repo.rsplit("/", 1)[-1])
    ns = f"code-{name}" if branch in ("master", "main") else f"code-{name}-{_slug(branch)}"
    return ns[:_NS_MAX].rstrip("-")


def inherited_stem(src: RepoConfig) -> str:
    """The stem a branch added from `src` takes: the entry's own when it gives the entry's
    own namespace, else none. An older build's upsert leaves the stem of a retired row on
    the entry that takes its place, and a stem that names another namespace is not this
    entry's."""
    own = namespace_for(src.repo, src.git_branch, src.name_stem) == src.namespace
    return src.name_stem if own else ""


def _named(readable: str, *identity: str) -> str:
    """`<readable>_<digest>`, the digest the first 32 hex characters of sha256 over the
    JSON list of `identity`. The digest decides the name; `readable` is for the person
    who lists the directory. A namespace and a slug of a repository's name hold no
    underscore, so neither `checkout-<namespace>` nor the slugs of a name spell it."""
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return f"{readable}_{digest[:32]}"


def git_dir_for(org: str, repo: str, git_remote: str) -> str:
    """One bare mirror per org and repository, shared by the repository's branches in
    that org: `<name>_<digest>.git`, the digest over the org and `repo_key` of the name
    and the remote the entry is fetched from, the name the key's last path part."""
    key = repo_key(repo, git_remote)
    name = _slug(key.rsplit("/", 1)[-1])[:_MIRROR_NAME_MAX].rstrip("-") or "repo"
    return os.path.join(settings.code_repos_root, f"{_named(name, org, key)}.git")


def _row_remote(r: Mapping[str, Any], repo: str) -> str:
    """The remote a registry row's entry is fetched from: the row's own, or the one its
    name gives for a row that holds none."""
    return str(r.get("git_remote") or remote_for(repo))


def row_git_dir(r: Mapping[str, Any]) -> str:
    """`git_dir_for` of a registry row, with the remote its entry is fetched from."""
    repo = str(r.get("repo") or "")
    return git_dir_for(str(r.get("org") or ""), repo, _row_remote(r, repo))


def checkout_dir_for(org: str, namespace: str) -> str:
    """The entry's own compiler-tier working tree, beside the mirrors, one per org and
    namespace: `checkout-<namespace>_<digest>`, the digest over the two. An entry
    without one would fall back to `code_scip_checkout_dir`, the operator entry's
    checkout, and a tier pass would check this repository out over it."""
    return os.path.join(settings.code_repos_root, _named(f"checkout-{namespace}", org, namespace))


def remote_for(repo: str) -> str:
    return parse_remote(repo).url


# --- token at rest -----------------------------------------------------------


_TOKEN_PURPOSE = "code_repos.token"


def encrypt_token(plain: str) -> str:
    return seal(_TOKEN_PURPOSE, plain)


def decrypt_token(enc: str) -> str:
    return unseal(_TOKEN_PURPOSE, enc)


# --- snapshot ---------------------------------------------------------------


def _strings(raw: Any) -> tuple[str, ...]:
    return tuple(str(p) for p in (raw or ()) if str(p))


def _indexing(r: dict[str, Any]) -> dict[str, Any]:
    """The fields of a row that decide how its namespace is indexed beyond its prefixes,
    `exclude` and the compiler tier (migrations 235 and 236): what it embeds, its further
    tiers and what it takes in, as `RepoConfig` keywords. A column that reads NULL, or is
    absent from a row an earlier build wrote, leaves the field at the default a row has
    always had."""
    out: dict[str, Any] = {
        "embed_exclude": _strings(r.get("embed_exclude")),
        "forge": str(r.get("forge") or ""),
        "depends_on": _strings(r.get("depends_on")),
        "scip_extra_producers": _strings(r.get("scip_extra_producers")),
        "scip_ts_projects": _strings(r.get("scip_ts_projects")),
        "include_contrib": bool(r.get("include_contrib")),
        "include_contrib_paths": _strings(r.get("include_contrib_paths")),
        "git_extra_branches": str(r.get("git_extra_branches") or ""),
        # A row without the column carries the PR heads, as every entry did before it.
        "git_fetch_pr_heads": r.get("git_fetch_pr_heads") is None or bool(r["git_fetch_pr_heads"]),
    }
    if r.get("ignore_file") is not None:
        out["ignore_file"] = str(r["ignore_file"])
    return out


def indexing_columns(cfg: RepoConfig) -> dict[str, Any]:
    """`cfg`'s indexing fields as row columns, the inverse of `_indexing`: every one is
    written, so the row says how the entry indexes and no later default moves it."""
    return {
        "embed_exclude": list(cfg.embed_exclude),
        "forge": cfg.forge,
        "depends_on": list(cfg.depends_on),
        "scip_extra_producers": list(cfg.scip_extra_producers),
        "scip_ts_projects": list(cfg.scip_ts_projects),
        "include_contrib": int(cfg.include_contrib),
        "include_contrib_paths": list(cfg.include_contrib_paths),
        "ignore_file": cfg.ignore_file,
        "git_extra_branches": cfg.git_extra_branches,
        "git_fetch_pr_heads": int(cfg.git_fetch_pr_heads),
    }


def row_to_config(r: dict[str, Any]) -> RepoConfig:
    """The snapshot entry of a row. A token under the sealing root while the key manager has
    not unwrapped it loads unopened: the registry is read again whole once it does
    (`server.boot.reopen_sealed_snapshots`)."""
    try:
        token, unopened = decrypt_token(str(r.get("github_token_enc") or "")), False
    except SealingUnavailable:
        token, unopened = "", True
    classification = str(r.get("classification") or "standard")
    restricted = classification == "restricted"
    policy = str(r.get("join_policy") or ("approval" if restricted else "open"))
    org = str(r.get("org") or "")
    repo = str(r.get("repo") or "")
    namespace = str(r.get("namespace") or "")
    return RepoConfig(
        org=org,
        namespace=namespace,
        repo=repo,
        git_dir=row_git_dir(r),
        git_remote=_row_remote(r, repo),
        git_branch=str(r.get("git_branch") or "master"),
        # A row with no prefixes (or only the empty one) is the whole tree, as an operator entry
        # is: `()` would keep no path where a consumer tests `startswith(prefixes)`.
        path_prefixes=_strings(r.get("path_prefixes")) or WHOLE_TREE,
        github_token=token,
        github_token_unopened=unopened,
        git_proxy_identity=str(r.get("git_proxy_identity") or ""),
        # A restricted entry is never org-readable, whatever its row says.
        org_readable=bool(r.get("org_readable")) and not restricted,
        scip_checkout_dir=checkout_dir_for(org, namespace),
        exclude=_strings(r.get("exclude")),
        classification=classification,
        public=(policy == "open") and not restricted,
        source="registry",
        # The two indexing knobs; '' producer = inferred
        exclude_generated=bool(r.get("exclude_generated", False)),
        scip_producer=str(r.get("scip_producer") or ""),
        row_kind=str(r.get("row_kind") or ""),
        # A branch added from the page copies the vectors of the namespace it came from.
        embed_reuse_from=str(r.get("base_namespace") or ""),
        content_store=str(r.get("content_store") or ""),
        pinned=bool(r.get("pinned")),
        indexer=_indexer_of(r),
        name_stem=str(r.get("name_stem") or ""),
        trunk=bool(r.get("trunk")),
        inherits_trunk_access=inheritance.field_of(
            int(r.get("inherits_trunk_access", inheritance.UNDECIDED))
        ),
        created_at=r.get("created_at"),
        **_indexing(r),
    )


async def settle_operator_routes(ch: Any | None = None) -> None:
    """Decide, once per process, where each operator entry reads its chunk content from, by
    the data (the rule for an existing index): an entry with chunk rows of its own keeps
    them, one with none reads the repository's store, from its first backfill on. A restricted
    entry, or one another instance indexes, keeps rows of its own. The answer is the same in
    every process (the server's, a worker's, `loom code backfill`'s): an index that exists has
    its rows, so a server that cannot read a store never meets an entry that holds one. Each
    entry is decided by its own read: one whose read fails stays undecided, and its writes
    wait, until the next registry read or its next writer decides it; the others are not held
    up. Nothing is decided before the registry's first read: its access rows may restrict
    an entry. With self-service off there is no registry to read, and a new entry has rows of
    its own."""
    if registry_unread():
        return
    try:
        await _decide_operator_routes(ch)
    except Exception:  # the next read decides again
        logger.warning(
            "code_repos: the routes of the operator entries are not decided", exc_info=True
        )


async def _decide_operator_routes(ch: Any | None) -> None:
    """Each entry by its data: rows of its own keep them; member rows share the store their
    chunks are in, whatever name the configuration gives the repository now; a new entry shares
    its repository's. A restricted entry, or one another instance indexes, has rows of its own.
    Two are refused: a restricted or external one that holds member rows and no rows of its own,
    which shared before its configuration changed, and one whose member rows name chunks of two
    stores. A refused one stays undecided, its writes wait, and its member rows keep the store's
    rows they name (`store_sweep`)."""
    from server.code.domain.index import content_stores

    decided = operator_routes()
    todo = [
        c for c in config_entries() if c.source == "config" and (c.org, c.namespace) not in decided
    ]
    if not todo:
        return
    routes: dict[tuple[str, str], str] = {}
    for c, (own, member, stores) in await _read_routes(ch, todo):
        if len(stores) > 1:
            _refused(c, f"its member rows name chunks of two stores ({', '.join(stores)})")
        elif not _keeps_own(c):
            shared = stores[0] if stores else content_stores.store_namespace(c.org, c.repo)
            routes[(c.org, c.namespace)] = "" if own else shared
        elif member and not own:
            _refused(
                c,
                "it reads its repository's store, and a restricted entry or one another"
                " instance indexes needs rows of its own",
            )
        else:
            routes[(c.org, c.namespace)] = ""
    set_operator_routes(routes)


def _keeps_own(c: RepoConfig) -> bool:
    """Whether the entry `c` has rows of its own whatever it holds: it is restricted, or
    another instance indexes it."""
    return c.classification == "restricted" or c.indexer == "external"


async def _read_routes(
    ch: Any | None, todo: list[RepoConfig]
) -> list[tuple[RepoConfig, tuple[bool, bool, list[str]]]]:
    """(entry, (rows of its own, member rows, the stores a sharing entry's member rows name))
    of each entry of `todo` whose read succeeded; one whose read failed stays undecided. A new
    entry that would share is read only once every live server reads the shared form, or none is
    live, as an add from the page waits for it; until then it is left out, and its writes wait.
    One that shares already (member rows) goes on sharing."""
    from server.code.store.index import content_store
    from server.core.ch import get_client, sequential_reads

    ch = ch or get_client()
    found: list[tuple[RepoConfig, tuple[bool, bool, list[str]]]] = []
    with sequential_reads():
        for c in todo:
            stores: list[str] = []
            try:
                if _keeps_own(c):  # rows of its own, unless it shared before (member rows)
                    member = await content_store.holds_member_rows(ch, c.org, c.namespace)
                    own = not member or await content_store.holds_own_rows(ch, c.org, c.namespace)
                    found.append((c, (own, member, stores)))
                    continue
                own = await content_store.holds_own_rows(ch, c.org, c.namespace)
                member = not own and await content_store.holds_member_rows(ch, c.org, c.namespace)
                if not own and not member and not settings.code_self_service_enabled:
                    # With self-service off a new entry has rows of its own, as before the
                    # store; one that shared goes on reading it.
                    found.append((c, (True, False, stores)))
                    continue
                if not own and not member and not await _fleet_reads_store(ch):
                    continue
                if member:
                    stores = await content_store.member_stores(ch, c.org, c.namespace)
            except Exception:  # this entry stays undecided; the rest are not
                logger.warning("code_repos: %s: its route is not decided", c.label, exc_info=True)
                continue
            found.append((c, (own, member, stores)))
    return found


async def _fleet_reads_store(ch: Any) -> bool:
    """Every live replica, in every deployment, reads the shared form (`machines.fleet_at`),
    or none is live (`loom code backfill` with no server up), so none is behind. Heartbeats
    that cannot be read raise, and the entry stays undecided."""
    from server.auth import machines
    from server.code.domain.index import content_stores
    from server.core import instances

    if await machines.fleet_at(ch, content_stores.CONTENT_STORE_MIGRATION):
        return True
    return not await instances.read_live(ch, all_deployments=True)


# The (org, namespace) of each configuration entry refused its route whose warning was logged.
_refused_logged: set[tuple[str, str]] = set()


def _refused(c: RepoConfig, why: str) -> None:
    """Log, once per process, that the configuration entry `c` is not indexed, and `why`. It
    stays undecided and its writes wait."""
    if (c.org, c.namespace) not in _refused_logged:
        _refused_logged.add((c.org, c.namespace))
        logger.warning(
            "code_repos: %s is not indexed: %s; list it as it was, or remove it and add it again",
            c.label,
            why,
        )


async def refresh_db_repos(
    *, force: bool = False, ch: Any | None = None, strict: bool = False
) -> list[RepoConfig]:
    """Re-read loom.code_repos when the snapshot is older than
    ``code_repos_refresh_seconds`` (or ``force``) into the domain's registry
    snapshot. Never raises: a directory that cannot be read keeps the last snapshot. With
    ``strict``, for a caller that routes writes by the snapshot, it raises, and it reads with
    sequential consistency (`read_registry`)."""
    if not settings.code_self_service_enabled:
        await settle_operator_routes(ch)  # no registry: the operator entries' routes alone
        return []
    if force or time.monotonic() - _LOADED_AT >= settings.code_repos_refresh_seconds:
        await read_registry(ch, strict=strict)
    return registry_repos()


# (org, namespace, indexer) of each row `_indexer_of` read as external whose warning was
# logged.
_unknown_indexer_logged: TtlCache[tuple[str, str, str], bool] = TtlCache(
    math.inf, name="code.unknown_indexer_logged", maxsize=10_000
)


def _indexer_of(r: dict[str, Any]) -> str:
    """`local` or `external` as stored. Any other value, which only a direct write can store,
    reads as `external`: nothing clones a remote no add checked, and an access row keeps
    restricting its operator entry. Logged at the first read of the row."""
    indexer = str(r.get("indexer", "local"))
    if indexer in INDEXER_VALUES:
        return indexer
    key = (str(r.get("org")), str(r.get("namespace")), indexer)
    # Where diagnostics are not public the line is dropped, and logged at a later read.
    if key not in _unknown_indexer_logged and public_diagnostics():
        _unknown_indexer_logged.put(key, True)
        logger.warning(
            "code repo %s/%s read as external: its registry row's indexer %s is not local|external",
            *map(log_value, key),
        )
    return "external"


def _snapshot(rows: list[dict[str, Any]]) -> tuple[list[RepoConfig], frozenset[tuple[str, str]]]:
    """The entries of the active rows, and the (org, namespace) of the page rows."""
    page = frozenset(
        (str(r["org"]), str(r["namespace"])) for r in rows if r.get("row_kind") == "page"
    )
    active = [r for r in rows if r.get("active") and r.get("namespace") and r.get("repo")]
    return [row_to_config(r) for r in active], page


# Under the Postgres authority: the largest change seq this process's snapshot holds, None
# before its first whole read (`_read_changes`).
_cursor: int | None = None
_reading: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None


def _one_read() -> asyncio.Lock:
    """One registry read at a time (per event loop: a lock binds to one), so a read applies
    only after the one that started before it, and an older read never replaces what a
    later one (a strict read under a claim) put in the snapshot."""
    global _reading
    loop = asyncio.get_running_loop()
    if _reading is None or _reading[0] is not loop:
        _reading = (loop, asyncio.Lock())
    return _reading[1]


async def _read_changes(*, whole: bool = False) -> None:
    """The registry under the Postgres authority: the whole head on the process's first
    read (or with `whole`), its cursor taken before it, then only the orgs whose rows
    changed past the cursor, whose entries and page namespaces replace theirs in the
    snapshot. Every write marks its org in its own transaction (`pg_code_repos.mark`), so a
    read after a write sees it as a whole read would."""
    global _cursor
    from server.core import pg_code_repos

    async with _one_read():
        if whole or _cursor is None:
            cursor = await pg_code_repos.change_cursor()
            set_registry_repos(*_snapshot(await pg_code_repos.registry_rows()))
            _cursor = cursor
            return
        changed = await pg_code_repos.changes_after(_cursor)
        if not changed:
            return
        orgs = [org for org, _ in changed]
        entries, page = _snapshot(await pg_code_repos.registry_rows(orgs))
        replace_registry_orgs(frozenset(orgs), entries, page)
        _cursor = changed[-1][1]


async def read_registry(
    ch: Any | None = None, *, strict: bool = False, whole: bool = False
) -> bool:
    """Read loom.code_repos into the snapshot now; under the Postgres authority every org's
    rows with `whole`, not only those changed since the last read (a token that did not
    open then may open now). False when that read failed and the last snapshot was kept,
    noted (with ``strict`` it raises instead, and under ClickHouse the read is sequential: a
    change made under an earlier claim may have gone through another replica);
    True with self-service off, where the routes of
    the operator entries are decided all the same: an entry that shared its repository's store
    keeps reading it."""
    global _LOADED_AT
    if not settings.code_self_service_enabled:
        await settle_operator_routes(ch)
        return True
    try:
        if pg.enabled():
            await _read_changes(whole=whole)
        else:
            from server.code.store.index import CodeRepo
            from server.core.ch import sequential_reads

            async with _one_read():
                with sequential_reads() if strict else contextlib.nullcontext():
                    rows = await CodeRepo(ch).registry_rows()
                set_registry_repos(*_snapshot(rows))
        _LOADED_AT = time.monotonic()
        # After the rows: a stored access row that restricts an entry decides its route.
        await settle_operator_routes(ch)
        return True
    except Exception as e:  # keep the last snapshot, which answers stale
        logger.warning(
            "code_repos: refresh failed, keeping %d entries: %s", len(registry_repos()), e
        )
        if strict:
            raise
        degradations.partial("code_index", "registry_unread", e)
        return False


# What a command says when it needs the registry and its read failed.
REGISTRY_UNREAD_MESSAGE = "the self-service repository registry could not be read; retry"


async def read_registry_or_exit(who: str) -> None:
    """For a process outside the server and the `loom code` CLI (a harness, a bench):
    read the registry once, or exit naming `who`, since `configured_repos` and
    `repo_for_namespace` refuse until it is read."""
    if not await read_registry():
        raise SystemExit(f"{who}: {REGISTRY_UNREAD_MESSAGE}")


def registry_read() -> bool:
    """The snapshot holds what loom.code_repos held at some read, or there is no registry
    (self-service off): False while every read since the process started failed. Reads
    `repos.registry_unread`, which owns the flag."""
    return not registry_unread()


def readiness_check() -> readiness.CheckResult:
    """Reported, not required: until the first read a code op answers 503 and an
    operator entry a page namespace skips is not known."""
    return readiness.result(registry_read(), "the self-service repository registry is not read")


async def start_refresher(ch: Any | None = None) -> asyncio.Task[None]:
    """Every process loads the registry before it serves and re-reads it every
    ``code_repos_refresh_seconds``, so an added repository or a new restriction
    reaches every replica within that time, whichever ops it serves. Each read, the
    first included, is followed by the fleet check that turns branch inheritance on
    (`inheritance_state`) and, until it is done, by the step that applies the operator
    entries' audience grants (`audience_config`). Only the step that decides undecided
    branches (`inheritance_decide`) waits for the reads after the first, so deciding them
    never delays the start.
    The same timer re-reads what the health problems report of the entries: the failing
    code-index tiers, how many entries nothing indexes, the repositories whose memory
    links or document anchors trail their index, and why out-of-date checks do not run
    for some. It also probes the sandbox once a repository job can be owed, so a replica
    that started with no repository reports on the sandbox after the first one is added
    through another."""
    from server.code.app.index import (
        audience_config,
        ingest_trigger,
        inheritance_decide,
        inheritance_state,
        sandbox,
        tier_health,
    )
    from server.knowledge.app import anchor_lag
    from server.memory.app import code_link_lag, event_coverage_gaps

    async def _decide() -> None:
        """Whether the fleet applies branch inheritance, then the undecided branches
        decided, read again when one was. Never raises."""
        await inheritance_state.refresh_fleet(ch)
        if await inheritance_decide.run(ch):
            await refresh_db_repos(force=True, ch=ch)

    await refresh_db_repos(force=True, ch=ch)
    await inheritance_state.refresh_fleet(ch)
    await audience_config.apply_once()
    await tier_health.refresh_failing(ch)
    await ingest_trigger.refresh(ch)
    await code_link_lag.refresh(ch)
    await anchor_lag.refresh(ch)
    await event_coverage_gaps.refresh(ch)
    await sandbox.probe_where_owed()

    async def _loop() -> None:
        from server.core.ch import set_query_tag

        set_query_tag("code.repos_refresh")
        while True:
            await asyncio.sleep(max(1.0, float(settings.code_repos_refresh_seconds)))
            await refresh_db_repos(force=True, ch=ch)  # never raises
            await _decide()  # never raises
            await audience_config.apply_once()  # never raises
            await tier_health.refresh_failing(ch)  # never raises
            await ingest_trigger.refresh(ch)  # never raises
            await code_link_lag.refresh(ch)  # never raises
            await anchor_lag.refresh(ch)  # never raises
            await event_coverage_gaps.refresh(ch)  # never raises
            await sandbox.probe_where_owed()  # never raises: the probe catches its own

    return asyncio.create_task(_loop(), name="loom-code-repos-refresh")


def reset_for_tests() -> None:
    global _LOADED_AT, _cursor, _reading
    reset_snapshot_for_tests()
    _LOADED_AT = -1e12
    _cursor, _reading = None, None
    _unknown_indexer_logged.clear()


async def active_count(org: str, ch: Any | None = None) -> int:
    """The org's active repositories. A decision statement: the repository cap admits or
    refuses an add on it."""
    from server.code.store.index import CodeRepo
    from server.core.ch import decision_reads

    with decision_reads():
        return await CodeRepo(ch).active_code_repo_count(org)


async def active_counts(orgs: Sequence[str], ch: Any | None = None) -> dict[str, int]:
    """`active_count` of each of `orgs`, in one statement; no read for no org. A report's
    read, which refuses nothing: no decision statement."""
    from server.code.store.index import CodeRepo

    return await CodeRepo(ch).active_code_repo_counts(orgs)


async def insert_entry(
    *,
    org: str,
    namespace: str,
    repo: str,
    branch: str,
    classification: str,
    join_policy: str,
    github_token: str,
    path_prefixes: list[str],
    exclude: list[str],
    created_by: str,
    git_remote: str = "",
    exclude_generated: bool = True,
    scip_producer: str = "",
    git_proxy_identity: str = "",
    base_namespace: str = "",
    indexer: str = "local",
    name_stem: str = "",
    inherits_trunk_access: int = inheritance.UNDECIDED,
    columns: Mapping[str, Any] | None = None,
    ch: Any | None = None,
) -> None:
    """Write a new version of the entry's row. `columns` are the row's other columns
    (`indexing_columns`), written over the defaults; a row written restricted is never
    org-readable, whatever `columns` says. `inherits_trunk_access`: whether a branch takes
    its trunk's readers; undecided leaves it to the refresher's rule."""
    from datetime import UTC, datetime

    from server.code.store.index import CodeRepo

    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    await CodeRepo(ch).insert_code_repo_row(
        {
            **(columns or {}),
            "org": org,
            "namespace": namespace,
            "repo": repo,
            "git_remote": git_remote or remote_for(repo),
            "git_branch": branch,
            "path_prefixes": list(path_prefixes),
            "exclude": list(exclude),
            "exclude_generated": bool(exclude_generated),
            "scip_producer": str(scip_producer or ""),
            "row_kind": "page",
            "classification": classification,
            "join_policy": join_policy,
            "github_token_enc": encrypt_token(github_token),
            "git_proxy_identity": git_proxy_identity,
            "base_namespace": base_namespace,
            "indexer": indexer,
            "name_stem": name_stem,
            "inherits_trunk_access": inherits_trunk_access,
            "org_readable": int(
                bool((columns or {}).get("org_readable")) and classification != "restricted"
            ),
            "created_by": created_by,
            "active": True,
            "created_at": now,
            "updated_at": now,
            "version": time.time_ns(),
        }
    )


async def retire_operator_entry(cfg: RepoConfig, *, retired_by: str, ch: Any | None = None) -> None:
    """Record that a maintainer retired the operator entry `cfg`: a removed `page` row for
    its namespace, which replaces an access row there. Every build reads that row as a
    namespace the page owns and lists no operator entry for it (`repos._with_registry`),
    so no replica indexes or serves the entry while the configuration still lists it. An
    add from the page whose derived namespace (`namespace_for`) is this one writes the row
    active again. The row keeps the access row's join policy, so the governance journal
    records the retirement alone, not a policy change."""
    from datetime import UTC, datetime

    from server.code.store.index import CodeRepo
    from server.core.ch import sequential_reads

    repo = CodeRepo(ch)
    with sequential_reads():
        access = await repo.code_repo_row(cfg.org, cfg.namespace)
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    await repo.insert_code_repo_row(
        {
            "org": cfg.org,
            "namespace": cfg.namespace,
            "repo": cfg.repo,
            "git_remote": cfg.git_remote or remote_for(cfg.repo),
            "git_branch": cfg.git_branch,
            "classification": cfg.classification,
            **({"join_policy": access["join_policy"]} if access else {}),
            "row_kind": "page",
            "created_by": retired_by,
            "active": False,
            "created_at": now,
            "updated_at": now,
            "version": time.time_ns(),
        }
    )


async def registered(org: str, namespace: str, *, self_service_off_too: bool = False) -> bool:
    """Whether (org, namespace) holds an active registry row that is not a maintainer's
    access row, read at the call: a repository another replica added is one before this
    process's snapshot reads it. False with self-service off, where the snapshot reads no
    registry either, unless `self_service_off_too`: an org admin's reach leaves out a
    namespace the registry holds whether or not self-service is on (`authz.org_reach`).
    A decision statement: the answer admits or refuses platform or org admin authority
    on the namespace, and decides whether a retired repository's rows are deleted."""
    if not (settings.code_self_service_enabled or self_service_off_too):
        return False
    from server.code.store.index import CodeRepo
    from server.core.ch import decision_reads, sequential_reads

    with sequential_reads(), decision_reads():
        return await CodeRepo().is_registered_repository(org, namespace)


async def registered_namespaces(org: str, *, self_service_off_too: bool = False) -> frozenset[str]:
    """The namespaces of `org` that `registered` answers True for, in one read at the
    call: for a check over many namespaces of one org. Empty with self-service off unless
    `self_service_off_too`, as `registered`, and, like it, a decision statement."""
    if not (settings.code_self_service_enabled or self_service_off_too):
        return frozenset()
    from server.code.store.index import CodeRepo
    from server.core.ch import decision_reads, sequential_reads

    with sequential_reads(), decision_reads():
        return await CodeRepo().registered_repository_namespaces(org)


REPLACED = "{} was removed and added again with another repository or branch; retry"


def names_another(cfg: Any, row: Mapping[str, Any]) -> bool:
    """Whether `row`, the active row of `cfg`'s namespace, names another repository, remote or
    branch than `cfg`: the namespace was removed and added again since `cfg` was read, and what
    was asked of the one is not done to the other. An empty field reads as `row_to_config`
    reads it: the remote the repository's name gives, and `master`. An access row names nothing:
    its operator entry's configuration does."""
    if not row or row.get("row_kind") == "access":
        return False
    repo, remote = str(row.get("repo") or ""), str(row.get("git_remote") or "")
    if (repo, row.get("git_branch") or "master") != (cfg.repo, cfg.git_branch or "master"):
        return True
    if remote == cfg.git_remote:
        return False
    try:
        return (remote or remote_for(repo)) != (cfg.git_remote or remote_for(repo))
    except ValueError:  # the name of a clone on the server gives no remote
        return True


def replaced(cfg: RepoConfig) -> bool:
    """Whether the snapshot lists another repository, remote or branch under the namespace of
    `cfg`, an entry read earlier (no I/O)."""
    now = repo_for_namespace(cfg.org, cfg.namespace)
    return now is not None and names_another(cfg, vars(now))


async def live_row(cfg: Any, ch: Any | None = None) -> dict[str, Any] | None:
    """`cfg`'s registry row read now, when active; None for an operator entry with no
    active row. NOT_A_REPO for a branch added from the page whose row is gone or
    inactive, and for an operator entry whose namespace holds a page row: a member's
    branch, or the entry's own retirement. A decision statement: the answer refuses the
    access change or is the row its write replaces, and refuses a branch add or is the
    row its entry and token are built from."""
    from server.code.store.index import CodeRepo
    from server.core.ch import decision_reads, sequential_reads
    from server.core.errors import ValidationError

    # Sequential: a lagging read must not replace a row with a new one, nor hand a
    # branch an access rule or a token the entry no longer stores.
    with sequential_reads(), decision_reads():
        current = await CodeRepo(ch).code_repo_row(cfg.org, cfg.namespace)
    if cfg.source == "config" and (current or {}).get("row_kind") == "page":
        raise ValidationError(
            f"{cfg.namespace} was added or retired on the Repositories page; remove the "
            "entry from the deployment configuration, or list it under another namespace",
            code="NOT_A_REPO",
        )
    if current and current.get("active"):
        return current
    if cfg.source != "config":
        raise ValidationError(f"{cfg.namespace} was removed", code="NOT_A_REPO")
    return None


async def branch_base(cfg: Any) -> tuple[Any, dict[str, Any] | None]:
    """The entry a branch of `cfg` is added from, built from its row read now (`live_row`:
    sequential, NOT_A_REPO for an entry removed or retired since) and not from this
    process's snapshot, which may lag a removal, a name added again or an access change.
    A registry entry is its row, as a registry read builds it: its remote, proxy identity,
    access rule, path rules and token are one row's. An operator entry is its
    configuration, token included, under its maintainer's access row when it has one.
    Answered with that row (None for an operator entry with none), which holds what an
    entry does not keep: a `closed` join rule.
    SealingUnavailable (503) while the row's token waits for the key manager, and
    CREDENTIAL_REFUSED where it stores a token no root of this process opens: the branch
    would be asked for and registered without one."""
    from server.core.errors import ValidationError

    row = await live_row(cfg)
    if row is None:
        return cfg, None
    entry = row_to_config(row)
    if cfg.source == "config":
        return under_access(cfg, entry), row
    if entry.github_token_unopened:
        raise SealingUnavailable()
    if row.get("github_token_enc") and not entry.github_token:
        raise ValidationError(
            f"the access token stored for {quoted_name(cfg.namespace)} does not open with "
            f"{root_names()}, so its branch would be registered without one; ask the "
            "operator to set the previous root to the one that sealed it and run "
            "`loom secrets reseal`, or add the branch with "
            "code.repo.add, giving the token and this entry's classification, join_policy "
            "and path filters, none of which that operation inherits (for a closed entry: "
            "approval, then code.repo.set_access)",
            code="CREDENTIAL_REFUSED",
        )
    return entry, row


async def upsert_access(
    cfg: Any,
    *,
    classification: str,
    join_policy: str,
    created_by: str,
    current: dict[str, Any] | None,
    inherits_trunk_access: int | None = None,
    ch: Any | None = None,
) -> None:
    """A maintainer's access row for `cfg`'s namespace: a new version of the registry
    row carrying the chosen classification and join policy, and `inherits_trunk_access`
    where given (None keeps the row's). A restriction turns `org_readable` off, so a later
    way back to standard does not bring it back. `current` is the row `live_row` read under the
    caller's account claim. It is copied whole (every column, including ones added by
    later migrations) with only these fields, `created_by` and the stamps changed, so a
    member's add stays one. An operator entry with no active row gets an access row built
    from the repository as configured, which `_with_registry` lets win over the entry.
    Under the Postgres authority a current row is changed in place, so a column written
    since `live_row` read it (a resealed token) stays."""
    from datetime import UTC, datetime

    from server.code.store.index import CodeRepo
    from server.core import pg_code_repos

    access: dict[str, Any] = {
        "classification": classification,
        "join_policy": join_policy,
        "created_by": created_by,
    }
    if inherits_trunk_access is not None:
        access["inherits_trunk_access"] = inherits_trunk_access
    # The Postgres statement of `change_access` turns it off itself.
    reach = {"org_readable": 0} if classification == "restricted" else {}
    if current and pg.enabled():
        # Before governed_write records a narrowing that never commits.
        pg_code_repos.refuse_access(
            cfg.org,
            cfg.namespace,
            classification=classification,
            join_policy=join_policy,
            created_by=created_by,
        )
        changed = await governance_journal.governed_write(
            "loom.code_repos",
            [current],
            lambda: pg_code_repos.change_access(cfg.org, cfg.namespace, **access),
            sets=access | reach,
        )
        if changed:
            return
    repo = CodeRepo(ch)
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    if current:
        row = dict(current)
    else:
        row = {
            "org": cfg.org,
            "namespace": cfg.namespace,
            "repo": cfg.repo,
            "git_remote": cfg.git_remote or remote_for(cfg.repo),
            "git_branch": cfg.git_branch,
            "path_prefixes": list(cfg.path_prefixes),
            "exclude": list(cfg.exclude),
            # The entry fetches with its own configured token; this row is never fetched with.
            "github_token_enc": "",
            "created_at": now,
            "row_kind": "access",
        }
    row.update({**access, **reach, "active": True, "updated_at": now, "version": time.time_ns()})
    await repo.insert_code_repo_row(row)


RELEASE_BRANCH_RE = re.compile(r"^(v?\d+\.\d+(\.\d+)?(\.x)?|(release|releases|stable|rel)[/-].+)$")


def version_key(name: str) -> tuple[int, ...]:
    """The numbers in a branch name, for a newest-first order of release
    branches (`26.8` > `26.7` > `19.10`; `release/1.2.3` by 1, 2, 3)."""
    return tuple(int(x) for x in re.findall(r"\d+", name))


def parse_ls_remote(text: str) -> dict[str, Any]:
    """`git ls-remote --symref <remote> HEAD 'refs/heads/*'` → the default branch (from
    the `ref: refs/heads/<b>\tHEAD` symref line) and every head as {name, sha}: default
    first, then release-shaped NEWEST first (by the numbers in the name — 26.8 before
    19.10), then the rest alphabetical (a large repository has thousands of heads)."""
    default = ""
    heads: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("ref: "):
            m = re.match(r"^ref: refs/heads/(\S+)\s+HEAD$", line)
            if m:
                default = m.group(1)
            continue
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("refs/heads/"):
            heads[parts[1][len("refs/heads/") :]] = parts[0]

    def rank(name: str) -> tuple[int, Any, str]:
        if name == default:
            return (0, (), name)
        if RELEASE_BRANCH_RE.match(name):
            # newest first: negate each number so the tuple sorts ascending
            return (1, tuple(-x for x in version_key(name)), name)
        return (2, (), name)

    branches = [{"name": n, "sha": heads[n]} for n in sorted(heads, key=rank)]
    return {"default_branch": default, "branches": branches}


def _path_unread(repo: str, remote: str, returncode: int, said: str, by_path: bool) -> ValueError:
    """A failed read of the repository at a path on this host. git's words name the path,
    so they go to the server log. The sentence says whom to ask, the operator who
    configured the entry, unless the read is of an entry added by path (`by_path`): the
    one user of a single-user server named that path and reads that log, so the
    sentence sends the reader to no one. No token and no proxy password reaches the
    read of a path, so the words hold neither."""
    logger.warning(
        "git ls-remote of %s at %s exited %s: %s", repo, remote, returncode, said.strip()[-600:]
    )
    unread = (
        f"could not read the repository {quoted_name(repo)} at its path (the server log "
        "has git's reason)"
    )
    return ValueError(unread if by_path else f"{unread}; ask the operator who configured it")


async def _ls_remote(
    repo: str,
    token: str,
    flag: str,
    *refs: str,
    timeout_s: float,
    by_path: bool,
    git_remote: str = "",
    proxy_identity: str = "",
) -> str:
    """`git ls-remote <flag> -- <remote> <refs>` against the repository's remote: its
    stdout, or ValueError with a sentence a person can act on. Authenticates through the
    environment (the token never reaches argv); the child never outlives the call.
    `proxy_identity` names the repository to an operator's git proxy: no row holds it yet.
    A remote that is a path on this host (an operator entry's, the copy of it a
    branch's row holds, or the stored path of an entry added by path) is named as the
    clone and the fetch name it (`job_remote`, `upload_pack_args`), so the three read
    one repository. `by_path` says the read is of an entry added by path, as the
    caller's own rule found it (`gitrepo.is_path_entry`, or the route `code.repo.add`
    took for a path): it mounts a listed directory or does not start
    (`gitrepo.remote_access`)."""
    from server.code.app.index.git_proxy import GitProxyRefused, refused_by_proxy
    from server.code.app.index.gitrepo import (
        PATH_NOT_MOUNTED,
        PathNotMounted,
        auth_env,
        is_local_remote,
        job_access,
        job_remote,
        upload_pack_args,
    )
    from server.code.app.index.sandbox import run_job

    remote = job_remote(git_remote or remote_for(repo))
    local = is_local_remote(remote)
    # A path has no provider to name. Any other remote is parsed here for the provider
    # the sentences below name. `code.repo.add_branch` asked this parse of the same text
    # before it called. `code.repo.add` and `code.repo.remote_branches` pass the path
    # they admitted, or the URL their own parse built, which this one reads as the same
    # entry: an IPv6 address keeps its brackets in the built URL.
    provider = "git" if local else parse_remote(remote).provider
    try:
        done = await run_job(
            ["git", "ls-remote", *upload_pack_args(remote), flag, "--", remote, *refs],
            env=auth_env(token, remote),
            timeout_s=timeout_s,
            keep_stdout=True,
            **await job_access(remote, proxy_identity, by_path=by_path),
        )
    except TimeoutError:
        raise ValueError(f"{provider} remote did not answer in time; try again") from None
    except PathNotMounted:
        raise ValueError(PATH_NOT_MOUNTED) from None
    except GitProxyRefused as e:
        raise ValueError(e.reason) from None
    out, err = done.stdout, done.stderr
    if done.returncode != 0:
        said = err.decode(errors="replace")
        if local:
            raise _path_unread(repo, remote, done.returncode, said, by_path)
        # An add's first contact with the remote: the operator's git proxy is named when
        # it is what refused.
        if refused := refused_by_proxy(said):
            raise ValueError(f"git ls-remote failed for {repo}: {refused}")
        text = said.lower()
        if "not found" in text or "authentication" in text or "could not read" in text:
            raise ValueError(
                f"{provider} remote refused {repo}: the repository does not exist, "
                "or it is private "
                "and the token has no access to it"
            )
        raise ValueError(f"git ls-remote failed for {repo}")
    return out.decode(errors="replace")


async def remote_branches(
    repo: str,
    token: str,
    *,
    by_path: bool,
    git_remote: str = "",
    proxy_identity: str = "",
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Every branch of the remote with its head sha, and the default branch (chosen at
    add time). Raises ValueError with a sentence a person can act on; the token never
    reaches argv. `by_path`: the read is of an entry added by path (`_ls_remote`)."""
    out = await _ls_remote(
        repo,
        token,
        "--symref",
        "HEAD",
        "refs/heads/*",
        timeout_s=timeout_s,
        git_remote=git_remote,
        proxy_identity=proxy_identity,
        by_path=by_path,
    )
    parsed = parse_ls_remote(out)
    if not parsed["branches"]:
        raise ValueError(f"{repo} has no branches")
    return parsed


async def remote_has_branch(
    repo: str,
    branch: str,
    token: str,
    *,
    by_path: bool,
    git_remote: str = "",
    proxy_identity: str = "",
    timeout_s: float = 25.0,
) -> str:
    """Return the branch's remote sha, or raise ValueError with a sentence a person can
    act on. Authenticates through the environment: the token never reaches argv.
    `by_path`: the read is of an entry added by path (`_ls_remote`)."""
    out = await _ls_remote(
        repo,
        token,
        "--heads",
        f"refs/heads/{branch}",
        timeout_s=timeout_s,
        git_remote=git_remote,
        proxy_identity=proxy_identity,
        by_path=by_path,
    )
    line = out.strip().splitlines()
    if not line:
        raise ValueError(f"{repo} has no branch named {branch!r}")
    return line[0].split()[0]
