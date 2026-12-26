"""code.repo.add / code.repo.add_branch — a person adds a repository index.

The operator's LOOM_CODE_REPOS_JSON keeps working; these write the same entry as a row of
loom.code_repos, register the directory row (kind code, the join rule chosen, visibility
private), make the caller (a delegated token: the account that created it) the first
maintainer, and leave the ingest worker to clone and build the first index a slice per
pass (code/app/index/bootstrap.py).

Refusals are sentences a person can act on, never a 500: bad names, a Git remote that
will not answer with the credential given, a branch that does not exist, a namespace already
taken, an org past its quota.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, NotRequired, TypedDict

from server.auth import authz, machines, namespace_rows
from server.auth.context import current_auth, current_caller
from server.auth.directory import ClassificationUnavailable
from server.auth.grant_claims import (
    NotClaimed,
    account_change,
    accounts_change,
    admins_change,
    code_directories_change,
    to_its_end_within_claims,
)
from server.auth.jwt import AuthInfo
from server.auth.sharing import is_collection
from server.code.api.models_repos import (
    CodeRepoAddBranchInput,
    CodeRepoAddInput,
    CodeRepoAddOutput,
    CodeRepoRemoteBranchesOutput,
    CodeRepoRemoveAllInput,
    CodeRepoRemoveAllOutput,
    CodeRepoRemoveInput,
    CodeRepoRemoveOutput,
    CodeRepoRemoveRefused,
    CodeRepoSetAccessInput,
    CodeRepoSetAccessOutput,
    CodeRepoSetDocumentsInput,
    CodeRepoSetDocumentsOutput,
    CodeRepoSetPrDecisionsInput,
    CodeRepoSetPrDecisionsOutput,
    CodeRepoSetSourceOutput,
    CodeRepoUpdateInput,
    CodeRepoUpdateOutput,
    InheritancePreview,
    RepoAudienceCounts,
    RepoAudiencePreview,
)
from server.code.app import pr_decisions_state, repo_audience
from server.code.app.common import require_code_intel
from server.code.app.index import repo_registry as reg
from server.code.app.index.bootstrap import awaits_first_index, restrict_entry
from server.code.app.repo_scope import trunk_namespace_of
from server.code.domain import inheritance
from server.code.domain import pr_decisions as pd
from server.code.domain.anchor_globs import GlobSyntax, compile_glob
from server.code.domain.index import repo_documents as docs
from server.code.domain.index import repos as code_repos
from server.code.domain.index.compiler_tiers import TIER_PRODUCERS
from server.code.domain.index.remote import (
    CredentialInUrl,
    parse_remote,
    repo_key,
    require_local_file_url,
    server_path,
    written_as_path,
)
from server.code.domain.index.repos import registry_repos
from server.core import (
    governance_journal,
    leases,
    org_quota,
    pg_registry,
    request_work,
    write_deadline,
)
from server.core.ch import mark_write_in_flight, own_write_reads, sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    GovernanceOutboxUnavailable,
    GrantBusyError,
    LegalHoldError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    RepoQuotaError,
    RequestDeadlineError,
    ValidationError,
    caller_text,
)
from server.core.listed_names import quoted_name
from server.core.naming import (
    RESERVED_REFUSED,
    SSO_NAMESPACE_PREFIX,
    fits_rule,
    is_reserved_name,
    present,
    reserved_for_sso,
    sent_name_refusal,
)
from server.core.principals import EVERYONE, GROUP
from server.memory.app.provenance import writer_actor
from server.observability import audit, degradations
from server.operations.base import Role
from server.settings import settings

logger = logging.getLogger(__name__)


def _require_self_service() -> None:
    if not settings.code_self_service_enabled:
        raise ValidationError(
            "adding repositories from the page is off on this deployment "
            "(LOOM_CODE_SELF_SERVICE_ENABLED); ask the operator",
            code="SELF_SERVICE_OFF",
        )


def _is_platform_admin(auth: AuthInfo | None) -> bool:
    """Whether the caller is a platform admin, for the two rules below: a token that
    wields the role (`AuthorizationClaims.wielded_roles`). A call without a principal
    counts only where auth is off: no transport then asks for a token, so there is
    no caller to refuse. Where auth is on such a call is no platform admin's."""
    if auth is None:
        return not settings.auth_actually_required()
    return auth.has_role(Role.PLATFORM_ADMIN)


def _require_platform_admin() -> None:
    """With LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY, only a platform admin
    (`_is_platform_admin`) starts a remote job or adds an index."""
    if not settings.code_self_service_platform_admin_only:
        return
    auth = current_auth()
    if not _is_platform_admin(auth):
        message = (
            "only platform admins add repositories or branches on this deployment "
            "(LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY); ask the operator"
        )
        raise AuthInsufficientError(
            authz.unwielded_note(message, authz.wielding_admits(auth), auth)
        )


async def _require_sandbox() -> None:
    """A repository someone adds from the page gets compiler tiers that run its
    own build code, and its clone talks to a host they chose: both need the
    repository-job sandbox (code/app/index/sandbox.py), so without it the add
    is refused. LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED admits it instead: the
    entry's git jobs then run as plain processes, and `compiler_tier.unsandboxed_skip`
    says which tiers it gets: none with a network remote, and over a path on the
    server (a branch of an operator entry) the ones that run no build of the
    repository. The first call probes (runs a job), so off the event loop, with the
    setting on too: the remote job that follows asks the same probe on the loop."""
    from server.code.app.index.sandbox import sandbox_available

    if not await asyncio.to_thread(sandbox_available):
        if settings.code_self_service_git_unsandboxed:
            return
        message = (
            "adding repositories or branches from the page needs the repository-job "
            "sandbox, which this deployment cannot run (`loom doctor` says why); ask the "
            "operator"
        )
        # With the sandbox required, operator entries are skipped too.
        if not settings.code_sandbox_required:
            message += ", who can list the repository in LOOM_CODE_REPOS_JSON instead"
        raise ValidationError(message, code="SANDBOX_UNAVAILABLE")


def _require_reachable(git_remote: str) -> None:
    """Before any remote job: a remote this host's repository jobs cannot reach (an ssh
    remote under the macOS sandbox) is refused with the reason, not with git's words
    after ssh failed."""
    from server.code.app.index.sandbox import remote_refusal

    if refusal := remote_refusal(git_remote):
        raise ValidationError(refusal, code="REMOTE_REFUSED")


# What the one user of a single-user server is told beside the refusal of a path while no
# directory is listed. Every other caller gets the refusal alone.
_LIST_A_DIRECTORY = (
    "; to add a path on this machine, list its directory in LOOM_CODE_LOCAL_ROOTS and "
    "restart the server"
)


def _a_server_path(repo: str) -> bool:
    """Whether `repo` is written as a path `code.repo.add` takes once a directory is
    listed (`server_path`). Nothing is read from the disk."""
    try:
        server_path(repo)
    except ValueError:
        return False
    return True


async def _named_remote(
    repo: str, access_token: str, proxy_identity: str
) -> tuple[str, str, str, bool]:
    """(name, remote, provider, whether it was named by its path) of the repository a
    caller of `code.repo.add` or `code.repo.remote_branches` named, `BAD_REPO` for one
    neither op takes.

    A path on the server is taken from one caller alone: the one user of a single-user
    server that only this machine reaches (`single_user_person`), and only while
    LOOM_CODE_LOCAL_ROOTS lists a directory. Any process that reaches the HTTP port over
    loopback decides as that user, so the list is what bounds the paths it can name.
    Every other caller's value is parsed as a remote, which refuses every path in one
    sentence before anything is read from the disk: the answer tells no one whether a
    path exists, or that this server takes paths. With no directory listed the one user
    reads, beside that sentence, what to set, for a value written as a path the op would
    then take.

    A path then holds no credential and reaches no proxy, needs the sandbox whatever
    LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED says (a plain process would read any path,
    with no mount to confine it), and is admitted off the event loop
    (`local_paths.admit`). What is returned as its remote is the path as written, which
    the admission walked through no link."""
    from server.auth.single_user import single_user_person
    from server.code.app.index import local_paths
    from server.code.app.index.sandbox import sandbox_available

    the_user = bool(single_user_person()) and written_as_path(repo)
    if not (the_user and settings.code_local_root_dirs()):
        hint = _LIST_A_DIRECTORY if the_user and _a_server_path(repo) else ""
        return (*_remote_of(repo, hint), False)
    try:
        path = server_path(repo)
        if access_token or proxy_identity:
            raise ValidationError(
                "a repository added by path takes no access_token and no git_proxy_identity",
                code="BAD_REPO",
            )
        if not await asyncio.to_thread(sandbox_available):
            raise ValidationError(
                "adding a repository by path needs the repository-job sandbox, which this "
                "host cannot run (`loom doctor` says why)",
                code="SANDBOX_UNAVAILABLE",
            )
        name, stored = await asyncio.to_thread(local_paths.admit, path)
    except ValueError as e:
        # `server_path`'s or `admit`'s sentence: Loom's words, and of the disk only what
        # is under a listed directory.
        raise ValidationError(str(e), code="BAD_REPO") from None
    return name, stored, "git", True


# What `code.repo.add_branch` answers for an operator's entry over a path whose name
# has the form of an entry added by path. It holds no path.
_NAME_KEPT_FOR_A_PATH = (
    "the name form local/<10 hex>/<name> is kept for repositories added by path, so an "
    "operator entry named so takes no added branch; rename it in LOOM_CODE_REPOS_JSON"
)


async def _require_path_entry_read(src: Any) -> None:
    """Before any read of an entry added by path: a branch of it is read at the path a
    caller named, so it asks what the add asked. The caller first: for one that is not
    the one user (a call with a token, or one from another machine) the settings alone
    answer, so nothing of the disk is read for it and no answer tells it what a job
    mounts. For the one user, the entry's own rule (`local_paths.path_entry_skip`: the
    sandbox, a single-user server only this machine reaches, a listed directory a job
    mounts), asked off the event loop since it can probe the sandbox. `REMOTE_REFUSED`
    in a fixed sentence that holds no path: with sign-in on the caller is an admin of
    the namespace, who is not the one who named the path.

    The name form of such an entry is kept for it: an operator's entry over a path
    that is named so takes no added branch, since the branch's row would read as an
    entry added by path. Any other entry passes."""
    from server.auth.single_user import single_user_person
    from server.code.app.index import gitrepo, local_paths
    from server.code.domain.index.remote import is_path_repo

    if not gitrepo.is_path_entry(src):
        if is_path_repo(src.repo) and gitrepo.is_local_remote(src.git_remote):
            raise ValidationError(_NAME_KEPT_FOR_A_PATH, code="REMOTE_REFUSED")
        return
    if single_user_person():
        reason = await asyncio.to_thread(local_paths.path_entry_skip, src)
    elif local_paths.single_user_only():
        reason = local_paths.NOT_THE_USER
    else:
        reason = local_paths.SINGLE_USER_SKIP
    if reason:
        raise ValidationError(
            f"{reason}; add the repository by its remote to index another branch",
            code="REMOTE_REFUSED",
        )


# What an add by path, and a branch of an entry added by path, answers when another
# entry holds the name the path gets. It holds no path.
_NAME_HELD = "another entry already holds the name this checkout gets; rename the checkout's folder"


def _require_name_of_one_checkout(org: str, repo: str, git_remote: str) -> None:
    """An entry added by path is its name to all that keys on a repository: the mirror,
    the branches listed as indexed, the trunk whose readers a branch takes, the group of
    its maintainers. The name is ten hex digits of a digest of the stored path and the
    last folder's name (`path_repo_name`), so two stored paths can get one name. `BAD_REPO`
    where an entry of the org, an operator's included, holds the name or its key over
    another path or remote; the same path on another branch passes. The maintainers
    group by the name as written and the rest by the key, and an operator's entry of
    that name over a network remote has a key of its own, so both are asked."""
    from server.code.app.index.gitrepo import local_path

    want, path = repo_key(repo, git_remote), local_path(git_remote)
    for c in code_repos.configured_repos():
        if c.org == org and (c.repo == repo or repo_key(c.repo, c.git_remote) == want):
            if local_path(c.git_remote) != path:
                raise ValidationError(_NAME_HELD, code="BAD_REPO")


def _require_remote_a_row_holds(namespace: str, git_remote: str, *, of_registry: bool) -> None:
    """The last check before the remote job: a branch's row and its answer would copy
    the remote of the entry it is added from as written, so it is one the registry can
    hold: a path, a `file` URL with no authority (`require_local_file_url`), or a remote
    `parse_remote` takes, as `code.repo.add` asks of the one it stores, written with no
    character that does not print, at its ends either. The refusal names the entry, of
    which this call named no URL, says what its admin does and shows nothing of the URL
    or of the parse's words: for the operator's entry, whom to ask;
    for a row of the registry (`of_registry`), which the operator does not hold, to add
    it again where an add takes the repository back. A removal erases the row's
    namespace, so the sentence states that condition first, and for a repository no add
    takes (one whose path holds a square bracket) it names an entry of the operator's
    over a path on the server. The user info of a `file` URL, which can be a credential,
    has its own sentence; no entry is read or stored with an `https` or `ssh` URL
    `parse_remote` refuses for one."""
    from server.code.app.index.gitrepo import is_local_remote

    file_url = git_remote.startswith("file://")
    try:
        if file_url:
            require_local_file_url(git_remote)
        elif not is_local_remote(git_remote):
            parse_remote(git_remote)
            # A branch's row copies the text as the entry holds it, and the parse reads
            # it without the white space at its ends.
            if not git_remote.isprintable():
                raise ValueError
    except ValueError as refused:
        if file_url and isinstance(refused, CredentialInUrl):
            raise ValidationError(
                f"{quoted_name(namespace)} takes no branch: the file URL of the operator's "
                "entry holds user info that can be a credential, which a branch would store "
                "and show; ask the operator to rewrite it as a path on the server",
                code="REMOTE_REFUSED",
            ) from None
        if of_registry:
            raise ValidationError(
                f"{quoted_name(namespace)} takes no branch: the remote of this entry is one "
                "code.repo.add does not take, which a branch would copy; where the repository "
                "has a remote code.repo.add takes, remove the entry and add it by that remote, "
                "and where it has none ask the operator to list it over a path on the server",
                code="REMOTE_REFUSED",
            ) from None
        raise ValidationError(
            f"{quoted_name(namespace)} takes no branch: the remote of the operator's entry "
            "is one code.repo.add does not take, which a branch would copy; ask the operator "
            "to rewrite it as a path on the server or as a remote code.repo.add takes",
            code="REMOTE_REFUSED",
        ) from None


def _require_same_org(org: str) -> None:
    from server.auth.authz import may_act_in_org

    auth = current_auth()
    if auth is not None and not may_act_in_org(auth, org):
        raise AuthInsufficientError(f"principal cannot act in org {quoted_name(org)}")


def _require_git_proxy_admin(identity: str, refusal: str) -> None:
    """A git proxy identity decides whose credential the operator's proxy fetches a
    repository with, so only a platform admin (`_is_platform_admin`) attaches one to an
    index or reads a remote under one, whatever LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY
    says. Anyone else is refused with `refusal`, before any remote job."""
    auth = current_auth()
    if identity and not _is_platform_admin(auth):
        raise AuthInsufficientError(
            authz.unwielded_note(refusal, authz.wielding_admits(auth), auth)
        )


_NAMES_GIT_PROXY_IDENTITY = "git_proxy_identity is a platform admin's to set"


def _require_reach_admin(named: Mapping[str, Any]) -> None:
    """`org_readable`, `git_dir` and `scip_checkout_dir` are the deployment's to decide, as
    the operator's configuration treats them: only a platform admin (`_is_platform_admin`)
    names one, whatever LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY says. Anyone else is
    refused naming the fields, before any remote job. `named`: the fields by value; a
    value that is false, empty or None names nothing."""
    fields = [field for field, value in named.items() if value]
    auth = current_auth()
    if fields and not _is_platform_admin(auth):
        message = f"{', '.join(fields)}: a platform admin's to set"
        raise AuthInsufficientError(
            authz.unwielded_note(message, authz.wielding_admits(auth), auth)
        )


async def _named_directories(
    repo: str, git_remote: str, *, git_dir: str, scip_checkout_dir: str
) -> dict[str, str]:
    """The row columns of the directories an add names (`reg.named_directory`: resolved, a
    mirror's or a checkout's name directly in the repositories root), BAD_DIRECTORY for
    one that is not, or that another listed entry holds: a mirror another repository's
    entry fetches into, compared as the operator's entries are (`_clone_keys`: the resolved
    path, and the directory itself once it exists), one the repository's own entry spells
    otherwise, or another entry's checkout, among the entries as the registry reads now, in
    every org (the disk is the host's)."""
    out: dict[str, str] = {}
    for field, path in (("git_dir", git_dir), ("scip_checkout_dir", scip_checkout_dir)):
        if path:
            out[field] = reg.named_directory(field, path)
    if out:
        await reg.refresh_db_repos(force=True)
        _require_directories_free(repo, git_remote, out)
    return out


def _require_directories_free(repo: str, git_remote: str, named: Mapping[str, str]) -> None:
    """BAD_DIRECTORY for a directory of `named` (`_named_directories`) another listed
    entry holds, among the entries as the registry snapshot reads them. Entries of one
    repository share a mirror only under one spelling: its lock files, the fetch groups,
    `trunk_entry` and the readers of a mirror's branches compare `git_dir` as written. A
    checkout stands for its tiers' siblings too (`checkout_for`), any of which an operator's
    entry can name as its own."""
    want = repo_key(repo, git_remote)
    for field, path in named.items():
        paths = [path]
        if field == "scip_checkout_dir":
            paths += [code_repos.sibling_checkout(path, tier) for tier in TIER_PRODUCERS]
        keys = {key for p in paths for key in code_repos._clone_keys(p)}
        for c in code_repos.configured_repos():
            held = c.git_dir if field == "git_dir" else c.scip_checkout_dir
            if not held or not keys & set(code_repos._clone_keys(held)):
                continue
            if field == "scip_checkout_dir" or repo_key(c.repo, c.git_remote) != want:
                raise ValidationError(
                    f"{field}: another index here uses that directory", code="BAD_DIRECTORY"
                )
            if held != path:
                raise ValidationError(
                    f"{field}: an index of this repository spells that directory another way; "
                    f"name it {path} in that entry too",
                    code="BAD_DIRECTORY",
                )


@asynccontextmanager
async def _directories_held(
    repo: str, git_remote: str, named: Mapping[str, str]
) -> AsyncIterator[None]:
    """Hold the directories an add names (`code_directories_change`), with each found free
    under the claim (`_require_directories_free`): two adds checked apart can each find
    one free before either registers. Nothing is held when it names none."""
    if not named:
        yield
        return
    async with code_directories_change():
        # A failed refresh keeps the old snapshot, which can miss a competing add.
        if not await reg.read_registry():
            raise GrantBusyError("the self-service registry cannot be read; retry shortly")
        _require_directories_free(repo, git_remote, named)
        yield


async def _reuse_from(org: str, namespace: str) -> str:
    """The namespace an add names for `embed_reuse_from`, once the caller may read it:
    `authz.check_authorized` refuses one it may not, as any read of a namespace is
    refused. '' names none."""
    namespace = namespace.strip()
    if namespace:
        await authz.check_authorized(current_auth(), Role.VIEWER, org=org, namespace=namespace)
    return namespace


def _way_to_another_namespace(indexer: str = "local") -> str:
    """The clause that ends the refusal of a taken namespace with the way to another one:
    the `name` an add or a branch add gives. A shipment fits an entry another Loom
    instance indexes only when both have one namespace (`path_snapshot.shape_of`), so an
    external entry added under another name alone would never get an index."""
    if indexer == "external":
        return (
            "; a shipment fits an entry only under the namespace of the indexer's own "
            "entry, so give both entries the same other namespace"
        )
    return "; give the index another name"


async def _namespace_taken(org: str, namespace: str) -> bool:
    from server.code.domain.index.repos import repo_for_namespace
    from server.identity.app.registration import namespace_claimable

    if repo_for_namespace(org, namespace) is not None:
        return True
    return not await namespace_claimable(org, namespace, kinds=("code",))


def _indexed(org: str, repo: str, git_remote: str, branch: str) -> bool:
    """`repo` @ `branch` is already indexed in the org, under whatever namespace."""
    want = repo_key(repo, git_remote)
    return any(
        c.org == org and c.git_branch == branch and repo_key(c.repo, c.git_remote) == want
        for c in code_repos.configured_repos()
    )


async def _require_branch_claim_fleet(stem: str) -> None:
    """A name for the namespace, or a stem a branch inherits (`stem`, empty for none), is
    stored only once every live process takes the branch claim: an older build takes the
    namespace claim alone, so a plain add there and a named one here could register one
    branch twice. 503 `rollout_incomplete` until then, and nothing is written. No stem,
    no gate."""
    if not stem:
        return
    from server.core.ch import get_client

    await machines.require_fleet(get_client(), code_repos.CODE_REPO_NAME_STEM_MIGRATION)


# The columns `code_repos.CODE_REPO_SETTINGS_MIGRATION` adds, each with the value a row
# without them reads as.
_SETTINGS_DEFAULTS: Mapping[str, Any] = {
    "org_readable": 0,
    "git_dir": "",
    "scip_checkout_dir": "",
    "git_extra_branches": "",
    "git_fetch_pr_heads": 1,
    "trunk": 0,
}


async def _require_settings_fleet(columns: Mapping[str, Any]) -> None:
    """A value of `columns` other than its default (`_SETTINGS_DEFAULTS`) is stored only
    once every live process runs the migration that adds these columns: under the Postgres
    authority an older build's add over a removed entry leaves them as they are, so the new
    repository would keep the removed one's, `org_readable` among them. 503
    `rollout_incomplete` until then, and nothing is written. Defaults alone, no gate."""
    if all(columns.get(c, default) == default for c, default in _SETTINGS_DEFAULTS.items()):
        return
    from server.core.ch import get_client

    await machines.require_fleet(get_client(), code_repos.CODE_REPO_SETTINGS_MIGRATION)


async def _require_name_fleet(org: str, repo: str, git_remote: str) -> None:
    """A `repo` name that is not the remote's own, and an entry whose name another remote
    has here or whose remote has another name here, whichever came first, are stored only
    once every live process runs this build's migration: an older one keeps a name's
    documents at the namespace that sorts first, whatever its remote, and takes a
    collection for any name. 503 `rollout_incomplete` until then, and nothing is
    written."""
    want = repo_key(repo, git_remote)
    if not docs.another_name(repo, git_remote) and all(
        c.org != org or (c.repo == repo) == (repo_key(c.repo, c.git_remote) == want)
        for c in code_repos.configured_repos()
    ):
        return
    from server.core.ch import get_client

    await machines.require_fleet(get_client(), code_repos.CODE_REPO_SETTINGS_MIGRATION)


def _require_one_spelling(org: str, repo: str, git_remote: str) -> None:
    """BAD_REPO for a remote's own name spelled as no entry here spells it, while one
    spells it another way (`Acme/Widgets` and `acme/widgets`): the two would be two
    repositories with one document address."""
    rid = docs.repo_id(git_remote, repo)
    if not rid or docs.another_name(repo, git_remote):
        return
    held = {
        c.repo
        for c in code_repos.configured_repos()
        if c.org == org
        and docs.repo_id(c.git_remote, c.repo) == rid
        and not docs.another_name(c.repo, c.git_remote)
    }
    if held and repo not in held:
        raise ValidationError(
            f"this repository is written {quoted_name(min(held))} here: send that as `repo_name`",
            code="BAD_REPO",
        )


def _branch_claim_key(repo: str, git_remote: str, branch: str) -> str:
    """The account-claim name of one repository branch: the repository as `_indexed` reads
    it. A colon is no part of a namespace, so no namespace's claim is the same."""
    return "branch:" + json.dumps([repo_key(repo, git_remote), branch])


class IndexingRules(TypedDict):
    """How an entry is indexed, keywords of `_store_entry`: what `inherited_rules`
    answers."""

    path_prefixes: list[str]
    exclude: list[str]
    exclude_generated: NotRequired[bool]
    scip_producer: NotRequired[str]
    columns: NotRequired[Mapping[str, Any] | None]


class EntryKeywords(IndexingRules):
    """The keywords of `_store_entry` that `_register` passes on: an entry's indexing
    rules with its access and its token, which no registration does without, and the
    keywords that have a default there."""

    classification: str
    join_policy: str
    github_token: str
    git_proxy_identity: NotRequired[str]
    base_namespace: NotRequired[str]
    name_stem: NotRequired[str]
    inherits_trunk_access: NotRequired[int]


@dataclass(frozen=True)
class _AddedFrom:
    """The entry a branch is added from, for `_register`: its `namespace`, whose account
    claim the registration holds beside the branch's own, and `read`, called under both
    for the keywords of `_store_entry`: the entry's, but for those the call names."""

    namespace: str
    read: Callable[[], Awaitable[EntryKeywords]]


@asynccontextmanager
async def _branch_claimed(
    org: str, repo: str, git_remote: str, branch: str, by_path: bool, confirm: str | None = None
) -> AsyncIterator[None]:
    """Hold the claim of the repository's branch, with the branch found free under it.
    One add of a repository's branch at a time, whatever namespace each would get: the
    claim on the namespace alone lets two names for one branch both pass the duplicate
    check. Taken before the account claims in every add path, the namespace's own and
    that of the entry a branch is added from, so none waits on another. An entry added
    by path (`by_path`) first claims its name with no branch, which no branch's claim
    is: two paths can get one name, and of two such adds at once, on whatever branches,
    one finds the name free. So does an add that may give its remote a second name
    (`confirm` given), which is asked about once the branch is found free
    (`_require_name_confirmed`): of two at once, one finds the other's name."""
    named = (
        account_change(org, _branch_claim_key(repo, git_remote, ""))
        if by_path or confirm is not None
        else nullcontext()
    )
    async with named, account_change(org, _branch_claim_key(repo, git_remote, branch)):
        # A failed refresh keeps the old snapshot, which can miss a competing add.
        if not await reg.read_registry():
            raise GrantBusyError("the self-service registry cannot be read; retry shortly")
        if by_path:
            _require_name_of_one_checkout(org, repo, git_remote)
        if _indexed(org, repo, git_remote, branch):
            # The namespace that holds it may be restricted: it is not named.
            raise ValidationError(
                f"{quoted_name(repo)} @ {quoted_name(branch)} is already indexed here; "
                "join it instead",
                code="REPO_EXISTS",
            )
        _require_one_spelling(org, repo, git_remote)
        if confirm is not None:
            _require_name_confirmed(org, repo, git_remote, confirm)
        yield


def _require_name_confirmed(org: str, repo: str, git_remote: str, confirm: str) -> None:
    """CONFIRM_REQUIRED for an add, or a branch add from another remote, that gives a remote
    a second name in the org, until `confirm` is that name. An operator's configuration may
    give one too and is not asked. The other name and its namespace are not told: they may
    be restricted."""
    want = repo_key(repo, git_remote)
    listed = [c for c in code_repos.configured_repos() if c.org == org]
    names = {c.repo for c in listed if repo_key(c.repo, c.git_remote) == want}
    if not names or repo in names or confirm.strip() == repo:
        return
    if any(c.repo == repo for c in listed):  # a repository here, so far from other remotes
        raise ValidationError(
            "this remote is already indexed here under another name. The branch would join "
            f"{quoted_name(repo)} and not the repository the remote has here. Both go by the "
            "remote's id (repo:<id>): a memory tagged with it counts as about either, and a "
            "lookup by it answers only one of them. To add the branch to the remote's own "
            "repository, add it from an index of that one; to go on, send "
            f"{quoted_name(repo)} in `confirm`",
            code="CONFIRM_REQUIRED",
            repo_name=repo,
        )
    raise ValidationError(
        f"this remote is already indexed here under another name. {quoted_name(repo)} would "
        "be a repository of its own: its documents and decisions are kept in its own "
        "namespace, for that namespace's readers. What goes by the remote stays common to "
        "both: a memory tagged with the repository's id (repo:<id>) counts as about either, "
        "and a lookup by that id or by the remote answers only one of them, which may be "
        "the new one. Only the name the remote itself gives can have its documents in a "
        "collection. To add a branch to the repository already here, use "
        "code.repo.add_branch; to go on, send the new name in `confirm`",
        code="CONFIRM_REQUIRED",
        repo_name=repo,
    )


@pg_registry.landing()
async def _register(
    *,
    org: str,
    namespace: str,
    repo: str,
    git_remote: str,
    provider: str,
    branch: str,
    remote_head: str,
    entry: EntryKeywords | _AddedFrom,
    indexer: str = "local",
    by_path: bool = False,
    directories: Mapping[str, str] | None = None,
    confirm: str | None = None,
) -> CodeRepoAddOutput:
    """Register `repo` @ `branch` as `namespace`, under the repository branch's claim
    (`_branch_claimed`; `by_path` for an entry added by path) and the account claims.
    `entry`: the other keywords of `_store_entry`. A plain add gives them. A branch added
    from an entry gives where they are read (`_AddedFrom`): under that entry's account
    claim, held beside the branch's own. `directories`: those the add names, held before
    the account claims (`_directories_held`). `confirm`: what the call sent, for a second
    name of a remote (`_require_name_confirmed`); None asks nothing."""
    from server.auth.default_namespace import auth_off_subject
    from server.code.app.index.bootstrap import set_stage
    from server.code.app.index.registry import sync_maintainers
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    subject = current_caller()[0] or auth_off_subject()
    async with (
        _branch_claimed(org, repo, git_remote, branch, by_path, confirm),
        _directories_held(repo, git_remote, directories or {}),
    ):
        await _require_name_fleet(org, repo, git_remote)
        # A branch added from an entry holds that entry's account claim too, as each change
        # of the entry's access and its removal do. The two are taken by name
        # (`accounts_change`), as each holder of several account claims takes them, so no
        # two wait on each other.
        claim = (
            accounts_change(org, [namespace, entry.namespace])
            if isinstance(entry, _AddedFrom)
            else account_change(org, namespace)
        )
        async with claim:
            # The entry as it reads under its claim.
            keywords = await entry.read() if isinstance(entry, _AddedFrom) else entry
            cfg, classification, join_policy = await _store_entry(
                org=org,
                namespace=namespace,
                repo=repo,
                git_remote=git_remote,
                branch=branch,
                subject=subject,
                indexer=indexer,
                **keywords,
            )
    if cfg is not None:  # outside the account claim, as the fan-out's own claims wait
        await sync_maintainers(cfg, get_client())
    # Nothing here builds an external entry's index, so it has no stage to start at.
    stage = "" if indexer == "external" else "queued"
    if stage:
        await set_stage(CodeRepo(), org, namespace, stage, remote_head=remote_head[:12])
    return CodeRepoAddOutput(
        org=org,
        namespace=namespace,
        repo=repo,
        remote=git_remote,
        provider=provider,
        branch=branch,
        join_policy=join_policy,
        classification=classification,
        index_stage=stage,
        my_role="admin" if subject else "",
        remote_head=remote_head,
    )


async def register_local_checkout(
    org: str,
    namespace: str,
    *,
    repo: str,
    path: str,
    branch: str,
    head: str,
    scip_producer: str = "",
) -> CodeRepoAddOutput:
    """Register the checkout at `path` on this machine, its `branch` at the commit `head`, for
    a command that runs beside the server. It asks for no repository-job sandbox, so no op
    calls it: over the wire a path goes through `code.repo.add` (`_named_remote`)."""
    return await _register(
        org=org,
        namespace=namespace,
        repo=repo,
        git_remote=path,
        provider="local",
        branch=branch,
        remote_head=head,
        entry=EntryKeywords(
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[""],
            exclude=[],
            scip_producer=scip_producer,
            exclude_generated=False,
        ),
    )


async def _store_entry(
    *,
    org: str,
    namespace: str,
    repo: str,
    git_remote: str,
    branch: str,
    subject: str,
    classification: str,
    join_policy: str,
    github_token: str,
    path_prefixes: list[str],
    exclude: list[str],
    exclude_generated: bool = True,
    scip_producer: str = "",
    git_proxy_identity: str = "",
    base_namespace: str = "",
    indexer: str = "local",
    name_stem: str = "",
    inherits_trunk_access: int = inheritance.UNDECIDED,
    columns: Mapping[str, Any] | None = None,
) -> tuple[Any, str, str]:
    """`_register`'s checks and writes under its account claims: the name is free and not
    being erased, the caller's admin grant, the entry's row, and its directory row.
    Answers the entry as this process then lists it (None when it does not), with the
    classification and join policy registered: a name taken back restricted stays so,
    and a branch given yes for another access than the name keeps is stored undecided."""
    from server.code.app.index import erasing
    from server.code.app.index.registry import ensure_registered
    from server.core.ch import get_client
    from server.identity.app.registration import put_back
    from server.identity.domain.take_back import kept_join_rule, soft_deleted

    # Checked again under the account claim sign-up and register hold: the probe took time.
    if await _namespace_taken(org, namespace):
        raise ValidationError(
            f"{repo} @ {branch} is {namespace}, already in use here (join it if it is indexed)"
            + _way_to_another_namespace(indexer),
            code="REPO_EXISTS",
        )
    await _require_branch_claim_fleet(name_stem)
    await _require_settings_fleet(columns or {})
    await erasing.refuse_erased(org, namespace, "the add")
    row = await _directory_row(get_client(), org, namespace)
    if kept := kept_join_rule(row):  # widening is code.repo.set_access's, confirmed
        given = (classification, join_policy)
        classification = "restricted"
        join_policy = "closed" if "closed" in (kept, join_policy) else "approval"
        if given != (classification, join_policy) and inherits_trunk_access == inheritance.YES:
            # Yes was decided for the access given: the rule decides for the one kept.
            inherits_trunk_access = inheritance.UNDECIDED
    # Rows a removed namespace of this name left (N-1 clears none; the purge is
    # detached), emptied only once the name is this caller's.
    await _empty_tracker_links(org, namespace, detail="stale row of a removed namespace")
    # The grant first: a replica that has not loaded the entry yet sees the name in use.
    if subject:
        from server.identity.app.registration import grant_self_admin

        await grant_self_admin(org, namespace, subject)
    stored = False

    async def _store() -> None:
        nonlocal stored
        if soft_deleted(row):  # before the entry: no pass writes a soft-deleted row again
            from server.code.app.index.registry import describe, register_taken_back

            await register_taken_back(
                org,
                namespace,
                describe(repo, branch),
                row,
                restricted=classification == "restricted",
                join_policy=join_policy,
            )
        await reg.insert_entry(
            org=org,
            namespace=namespace,
            repo=repo,
            git_remote=git_remote,
            branch=branch,
            classification=classification,
            join_policy=join_policy,
            github_token=github_token,
            path_prefixes=path_prefixes,
            exclude=exclude,
            created_by=subject,
            exclude_generated=exclude_generated,
            scip_producer=scip_producer,
            git_proxy_identity=git_proxy_identity,
            base_namespace=base_namespace,
            indexer=indexer,
            name_stem=name_stem,
            inherits_trunk_access=inherits_trunk_access,
            columns=columns,
        )
        stored = True

    # To its end within the claims: a put-back is sent only once the take-back ended,
    # and an add cut short once its entry landed keeps the name.
    try:
        await to_its_end_within_claims(_store(), name=f"code.repo.add {namespace}")
    except BaseException:
        if not stored:  # deleted again, so the add can be retried
            await put_back([row])
        raise
    await reg.refresh_db_repos(force=True)
    cfg = next((c for c in registry_repos() if c.org == org and c.namespace == namespace), None)
    if cfg is not None:
        # Synced after the claim.
        await ensure_registered(cfg, sync=False, account_held=True)
    return cfg, classification, join_policy


async def _indexed_branches(org: str, repo: str, git_remote: str) -> list[dict[str, str]]:
    """The branches of the repository already indexed in `org` (config + registry). The
    namespace is named only where the caller may read it; elsewhere it is ''. One whose
    grant could not be read is '' too and noted (`identity: branch_namespace_unverified`)."""
    want = repo_key(repo, git_remote)
    out = []
    for c in code_repos.configured_repos():
        if c.org != org or repo_key(c.repo, c.git_remote) != want:
            continue
        readable = await authz.row_reach(org, c.namespace)
        if readable is None:
            degradations.partial("identity", "branch_namespace_unverified")
        out.append({"branch": c.git_branch, "namespace": c.namespace if readable else ""})
    return sorted(out, key=lambda x: x["branch"])


async def handle_code_repo_remote_branches(input: Any) -> Any:
    """The branches a Git remote shows for a repository with the
    token given (none for a public one), the default branch, which look like
    release branches, and which are indexed here already — so the add dialog
    can offer the choice instead of one text field."""
    require_code_intel()
    _require_self_service()
    _require_platform_admin()
    await _require_sandbox()
    _require_same_org(input.org)
    proxy_identity = str(getattr(input, "git_proxy_identity", "") or "")
    _require_git_proxy_admin(proxy_identity, _NAMES_GIT_PROXY_IDENTITY)
    token = input.access_token
    repo, git_remote, provider, by_path = await _named_remote(input.repo, token, proxy_identity)
    _require_reachable(git_remote)
    try:
        remote = await reg.remote_branches(
            repo, token, git_remote=git_remote, proxy_identity=proxy_identity, by_path=by_path
        )
    except ValueError as e:
        raise ValidationError(str(e), code="REMOTE_REFUSED") from None
    await reg.refresh_db_repos()
    if by_path:  # the branches listed as indexed below are another checkout's
        _require_name_of_one_checkout(input.org, repo, git_remote)
    indexed = await _indexed_branches(input.org, repo, git_remote)
    taken = {x["branch"] for x in indexed}
    ordered = remote["branches"]  # default, release newest-first, the rest
    q = str(getattr(input, "query", "") or "").strip().lower()
    limit = max(1, min(500, int(getattr(input, "limit", 60) or 60)))
    matching = [b for b in ordered if not q or q in b["name"].lower()]
    # the default and the indexed branches always ride, even past the limit
    # or outside the query, so the picker can show where the person stands
    keep = {remote["default_branch"], *taken}
    shown = [b for b in matching[:limit]]
    shown_names = {b["name"] for b in shown}
    shown += [b for b in ordered if b["name"] in keep and b["name"] not in shown_names]
    warnings = await _onboarding_warnings(provider)
    return CodeRepoRemoteBranchesOutput(
        org=input.org,
        repo=repo,
        remote=git_remote,
        provider=provider,
        warnings=warnings,
        default_branch=remote["default_branch"],
        branches=shown,
        suggested=[
            b["name"]
            for b in ordered
            if b["name"] != remote["default_branch"]
            and reg.RELEASE_BRANCH_RE.match(b["name"])
            and b["name"] not in taken
        ],
        indexed=indexed,
        cap=org_quota.limit(input.org, org_quota.CODE_REPOS) - await reg.active_count(input.org),
        total=len(ordered),
        matched=len(matching),
        truncated=len(matching) > len(shown),
        query=q,
    )


async def _onboarding_warnings(provider: str) -> list[str]:
    from server.code.app.index_status import _worker_passes_from_ledger

    try:
        passes = await _worker_passes_from_ledger()
    except Exception as exc:  # noqa: BLE001 — settings still provide a conservative answer
        degradations.partial("code_index", "worker_ledger_unread", exc)
        passes = {}
    warnings: list[str] = []
    if not settings.code_ingest_enabled and not (passes.get("code_ingest") or {}).get(
        "last_run_at"
    ):
        warnings.append(
            "No code_ingest worker is visible. The repository will stay queued until "
            "one is enabled or a CI job calls code.refresh for it."
        )
    if provider != "github":
        warnings.append(
            f"Source indexing works for {provider}; merged-PR history is currently GitHub-only."
        )
    return warnings


async def _add_extra_branches(
    input: CodeRepoAddInput,
    *,
    repo: str,
    git_remote: str,
    provider: str,
    primary: str,
    classification: str,
    join_policy: str,
    by_path: bool,
    git_dir: str = "",
    reuse_from: str = "",
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """The other branches chosen at add time, each its own
    index sharing the mirror (`git_dir`, the one the add named), stored under the name the
    first was (`_stored_repo`), copying vectors from `reuse_from`; each derives its own
    checkout and none is marked the trunk. Refusals are per branch and never undo the ones
    already registered."""
    from server.identity.app.namespace import reaches_new_name

    stored = _stored_repo(input, repo, by_path=by_path)
    also: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    for raw in input.branches:
        branch = raw.strip()
        if not branch or branch == primary or any(a["branch"] == branch for a in also):
            continue
        if not reg.valid_branch(branch):
            skipped.append({"branch": branch, "reason": "not a branch name git accepts"})
            continue
        if not await _repo_room(input.org):
            skipped.append({"branch": branch, "reason": "the org's repository quota is reached"})
            continue
        namespace = reg.namespace_for(stored, branch, input.name)
        # Before the remote job: the answer reads the token, not what is indexed.
        if not await reaches_new_name(input.org, namespace):
            skipped.append({"branch": branch, "reason": f"this token does not write {namespace}"})
            continue
        # The remote first: what is indexed here is told only to a caller who reads it.
        try:
            head = await reg.remote_has_branch(
                repo,
                branch,
                input.access_token,
                git_remote=git_remote,
                proxy_identity=input.git_proxy_identity,
                by_path=by_path,
            )
        except ValueError as e:
            skipped.append({"branch": branch, "reason": str(e)})
            continue
        if _indexed(input.org, repo, git_remote, branch):
            # The namespace that holds it may be restricted: it is not named.
            skipped.append({"branch": branch, "reason": "already indexed here"})
            continue
        if await _namespace_taken(input.org, namespace):
            skipped.append({"branch": branch, "reason": f"the namespace {namespace} is taken"})
            continue
        try:
            out = await _register(
                org=input.org,
                namespace=namespace,
                repo=stored,
                git_remote=git_remote,
                provider=provider,
                branch=branch,
                remote_head=head,
                entry=EntryKeywords(
                    classification=classification,
                    join_policy=join_policy,
                    github_token=input.access_token,
                    path_prefixes=_stripped(input.path_prefixes),
                    exclude=_stripped(input.exclude),
                    exclude_generated=bool(input.exclude_generated),
                    scip_producer=str(input.scip_producer or ""),
                    git_proxy_identity=input.git_proxy_identity,
                    base_namespace=reuse_from,
                    columns=_indexing_columns(input) | ({"git_dir": git_dir} if git_dir else {}),
                    name_stem=input.name,
                ),
                by_path=by_path,
                directories={"git_dir": git_dir} if git_dir else None,
                confirm=input.confirm,
            )
        except ValidationError as e:  # taken meanwhile, before any write: its own sentence
            skipped.append({"branch": branch, "reason": e.message})
            continue
        except (GrantBusyError, NotClaimed, ErasureRunningError) as e:  # nothing stored
            skipped.append({"branch": branch, "reason": caller_text(e)})
            continue
        except LoomServerError as e:  # failed or cut short under its claim
            if (
                isinstance(e, OverloadedError)
                and e.to_detail().get("reason") == "rollout_incomplete"
            ):
                skipped.append({"branch": branch, "reason": e.message})
                continue
            logger.warning("extra branch %s of %s not registered: %s", branch, repo, e)
            why = caller_text(e)
            reason = f"{namespace}: {why}; it may be partly set up, check it before adding again"
            skipped.append({"branch": branch, "reason": reason})
            continue
        also.append({"branch": branch, "namespace": out.namespace, "remote_head": out.remote_head})
    return also, skipped


async def _repo_room(org: str) -> bool:
    """Whether the org holds fewer repository indexes than its limit: its own
    (`/v1/admin/tenant_quota.set`, unit `code_repos`), else `code_self_service_max_repos`."""
    return await reg.active_count(org) < org_quota.limit(org, org_quota.CODE_REPOS)


async def _require_repo_room(org: str) -> None:
    if not await _repo_room(org):
        raise RepoQuotaError(org_quota.limit(org, org_quota.CODE_REPOS))


# What a blank `branch` answers when the read names no default: for a remote, and for a
# repository named by its path, whose HEAD can name a commit and no branch.
_NO_DEFAULT_BRANCH = "the remote did not advertise a default branch"
# A person reads the second as written, whatever sent the call: it names no argument.
_HEAD_NAMES_NO_BRANCH = "the repository's HEAD names no branch that has a commit; name a branch"


def _skipped_branches(out: CodeRepoAddOutput) -> bool:
    # A replay is refused before any write, so the answer is the only record of the
    # branches this add did not add, and why.
    return bool(out.skipped)


def _stripped(values: list[str]) -> list[str]:
    return [v.strip() for v in values if v.strip()]


def _indexing_columns(input: CodeRepoAddInput) -> dict[str, Any]:
    """The indexing fields an add names beyond its paths, as the row columns
    `repo_registry._indexing` reads: what the entry embeds, the `contrib/` paths it takes
    in, its ignore file, which the row leaves at its default when unset, where its pull
    requests are read from, the namespaces it depends on, its further compiler tiers,
    whether the whole org reads it, and the further branches and pull-request heads its
    mirror carries."""
    from server.code.app.index.gitrepo import branch_globs

    columns: dict[str, Any] = {
        "embed_exclude": _stripped(input.embed_exclude),
        "include_contrib": int(input.include_contrib),
        "include_contrib_paths": _stripped(input.include_contrib_paths),
        "forge": input.forge,
        "depends_on": _stripped(input.depends_on),
        "scip_extra_producers": list(input.scip_extra_producers),
        "scip_ts_projects": _stripped(input.scip_ts_projects),
        "org_readable": int(input.org_readable),
        "git_extra_branches": ",".join(branch_globs(input.git_extra_branches)),
        "git_fetch_pr_heads": int(input.git_fetch_pr_heads),
    }
    if input.ignore_file is not None:
        columns["ignore_file"] = input.ignore_file
    return columns


def _require_reach(input: CodeRepoAddInput) -> None:
    """What an add names of its reach and directories, before any remote job: a platform
    admin's (`_require_reach_admin`), never an org-readable restricted repository."""
    _require_reach_admin(
        {
            "org_readable": input.org_readable,
            "git_dir": input.git_dir,
            "scip_checkout_dir": input.scip_checkout_dir,
        }
    )
    if input.org_readable and input.classification == "restricted":
        raise ValidationError(
            "a restricted repository is never org-readable", code="RESTRICTED_NOT_ORG_READABLE"
        )


def _remote_of(repo: str, hint: str = "") -> tuple[str, str, str]:
    """The repository, remote and provider `repo` names, or BAD_REPO with the parse's
    sentence and then `hint`."""
    try:
        return reg.normalize_remote(repo)
    except ValueError as e:
        raise ValidationError(f"{e}{hint}", code="BAD_REPO") from None


def _stored_repo(input: CodeRepoAddInput, repo: str, *, by_path: bool = False) -> str:
    """The name an add stores its entry under: `repo_name` where the call gives one, as an
    operator's entry names its repository with `repo`, else `repo`, the name the remote
    gives. The remote still decides which branch is which (`repo_key`): a branch indexed
    under one name is not indexed again under another. `BAD_REPO` for a name an add by
    path is given, since such an entry is its name (`_require_name_of_one_checkout`), and
    for one of the form kept for those entries."""
    from server.code.domain.index.remote import is_path_repo

    name = input.repo_name.strip()
    if not name:
        return repo
    if by_path:
        raise ValidationError(
            "a repository added by path is named by its path and takes no repo_name",
            code="BAD_REPO",
        )
    if is_path_repo(name) or is_path_repo(repo_key(name, "")):
        raise ValidationError(
            "repo_name must not read as local/<10 hex>/<name>, the name of a repository "
            "added by path",
            code="BAD_REPO",
        )
    if not input.name and reg.namespace_for(name, "main") == "code":
        raise ValidationError(
            "repo_name gives no namespace stem; name the namespace with `name`",
            code="BAD_NAMESPACE",
        )
    return name


def _require_branch_name(branch: str) -> None:
    if not reg.valid_branch(branch):
        raise ValidationError(f"{branch!r} is not a branch name git accepts", code="BAD_BRANCH")


async def _require_unindexed(
    org: str, repo: str, git_remote: str, branch: str, *, by_path: bool = False
) -> None:
    """REPO_EXISTS when the org already indexes the branch of the repository. For a path
    (`by_path`), first `BAD_REPO` where another entry holds the name it gets: that entry's
    branch is no index of this checkout to join."""
    # Another replica's entry counts too: the duplicate check reads a fresh registry.
    await reg.refresh_db_repos(force=True)
    if by_path:
        _require_name_of_one_checkout(org, repo, git_remote)
    if _indexed(org, repo, git_remote, branch):
        # The namespace that holds it may be restricted: it is not named.
        raise ValidationError(
            f"{repo} @ {branch} is already indexed here; join it instead", code="REPO_EXISTS"
        )


def _refused_name(namespace: str) -> str:
    """Why an external entry may not take `namespace` ('' when it may). A member names it,
    so it takes the rules `namespace.register` holds a new name to: the length and the
    alphabet of a new name (`naming.fits_rule`, which keeps out '.', '/', '*' and `@me`), no
    collection's prefix, and none of the names kept for mirrors, code stores or single
    sign-on. A name in use is refused apart (`_namespace_taken`)."""
    if reason := sent_name_refusal("namespace", namespace):
        return reason
    if not fits_rule(namespace):
        return (
            "a new namespace takes a name of lowercase letters, digits and hyphens, "
            "starting with a letter or digit (e.g. code-widgets)"
        )
    if is_collection(namespace):
        return "a collection is reached through its grants only and holds no repository"
    if is_reserved_name(namespace):
        return RESERVED_REFUSED
    if reserved_for_sso(namespace):
        return f"'{SSO_NAMESPACE_PREFIX}' names are kept for the accounts single sign-on creates"
    return ""


async def _add_external(input: CodeRepoAddInput) -> CodeRepoAddOutput:
    """An entry another Loom instance indexes and ships here (code.paths_ingest). Nothing
    is cloned or fetched for it, so none of the checks of a clone runs: no sandbox, no
    reachability and no remote read. A shipment fits it only when its shape matches
    (`path_snapshot.shape_of`): the repository, the namespace, the branch and the
    indexing fields of the indexer's own entry, which the add takes as given."""
    _require_same_org(input.org)
    _require_reach(input)
    if not settings.code_paths_apply_enabled:
        raise ValidationError(
            "this deployment applies no shipped index (LOOM_CODE_PATHS_APPLY_ENABLED), so an "
            "entry another Loom instance indexes would never get one; ask the operator",
            code="SHIPMENTS_OFF",
        )
    if named := [
        field
        for field, value in (
            ("access_token", input.access_token),
            ("git_proxy_identity", input.git_proxy_identity),
            ("branches", input.branches),
            ("git_dir", input.git_dir),
            ("scip_checkout_dir", input.scip_checkout_dir),
            ("git_extra_branches", input.git_extra_branches.strip()),
        )
        if value
    ]:
        raise ValidationError(
            f"an entry another Loom instance indexes takes no {' or '.join(named)}: nothing "
            "is fetched for it here, and each other branch is its own entry, added the same way",
            code="INDEXED_ELSEWHERE",
        )
    repo, git_remote, provider = _remote_of(input.repo)
    branch = input.branch.strip()
    if not branch:
        raise ValidationError(
            "name the branch: no remote is read for an entry another Loom instance indexes",
            code="BAD_BRANCH",
        )
    _require_branch_name(branch)
    explicit = present(input.index_namespace)
    if explicit and input.name:
        raise ValidationError("give either name or index_namespace", code="BAD_NAMESPACE")
    await _require_branch_claim_fleet(input.name)
    stored = _stored_repo(input, repo)
    namespace = explicit or reg.namespace_for(stored, branch, input.name)
    if reason := _refused_name(namespace):
        raise ValidationError(f"index_namespace: {reason}", code="BAD_NAMESPACE")
    from server.identity.app.namespace import refuse_unreached_name

    await refuse_unreached_name(input.org, namespace, current_caller()[0])
    await _require_repo_room(input.org)
    await _require_unindexed(input.org, repo, git_remote, branch)
    if await _namespace_taken(input.org, namespace):
        raise ValidationError(
            f"the namespace {quoted_name(namespace)} is taken in this org"
            + _way_to_another_namespace("external"),
            code="REPO_EXISTS",
        )
    classification = input.classification
    return await _register(
        org=input.org,
        namespace=namespace,
        repo=stored,
        git_remote=git_remote,
        provider=provider,
        branch=branch,
        remote_head="",
        entry=EntryKeywords(
            classification=classification,
            join_policy="approval" if classification == "restricted" else input.join_policy,
            github_token="",
            path_prefixes=_stripped(input.path_prefixes),
            exclude=_stripped(input.exclude),
            exclude_generated=bool(input.exclude_generated),
            scip_producer=str(input.scip_producer or ""),
            name_stem=input.name,
            base_namespace=await _reuse_from(input.org, input.embed_reuse_from),
            columns=_indexing_columns(input) | {"trunk": int(input.trunk)},
        ),
        confirm=input.confirm,
        indexer="external",
    )


@pg_registry.landing_keeps(_skipped_branches)
async def handle_code_repo_add(input: CodeRepoAddInput) -> CodeRepoAddOutput:
    require_code_intel()
    _require_self_service()
    _require_platform_admin()
    if input.indexer == "external":
        return await _add_external(input)
    if present(input.index_namespace):
        raise ValidationError(
            "index_namespace is taken only with indexer external: a repository this "
            "deployment indexes gets the namespace its name and branch give",
            code="BAD_NAMESPACE",
        )
    await _require_sandbox()
    _require_same_org(input.org)
    _require_git_proxy_admin(input.git_proxy_identity, _NAMES_GIT_PROXY_IDENTITY)
    _require_reach(input)
    await _require_branch_claim_fleet(input.name)
    token, proxy_identity = input.access_token, input.git_proxy_identity
    repo, git_remote, provider, by_path = await _named_remote(input.repo, token, proxy_identity)
    stored = _stored_repo(input, repo, by_path=by_path)
    directories = await _named_directories(
        repo,
        git_remote,
        git_dir=input.git_dir,
        scip_checkout_dir=input.scip_checkout_dir,
    )
    reuse_from = await _reuse_from(input.org, input.embed_reuse_from)
    _require_reachable(git_remote)
    # Before any remote job: a full org spends none.
    await _require_repo_room(input.org)
    branch = input.branch.strip()
    if not branch:
        try:
            discovered = await reg.remote_branches(
                repo, token, git_remote=git_remote, proxy_identity=proxy_identity, by_path=by_path
            )
        except ValueError as e:
            raise ValidationError(str(e), code="REMOTE_REFUSED") from None
        branch = str(discovered.get("default_branch") or "")
        if not branch:
            raise ValidationError(
                _HEAD_NAMES_NO_BRANCH if by_path else _NO_DEFAULT_BRANCH, code="BAD_BRANCH"
            )
    _require_branch_name(branch)
    namespace = reg.namespace_for(stored, branch, input.name)
    from server.identity.app.namespace import refuse_unreached_name

    # Before the branch's remote read: a name outside the token's reach costs no job.
    await refuse_unreached_name(input.org, namespace, current_caller()[0])
    classification = input.classification
    # code.repo.add never registers a restricted repository open: a maintainer approves each
    # reader. Nor one added by path: an open namespace admits every member of the org at
    # once, and after sign-in is turned on they would read what the checkout held.
    restricted = classification == "restricted"
    join_policy = "approval" if restricted or by_path else input.join_policy
    # The remote first: what is indexed here is told only to a caller who reads it.
    try:
        head = await reg.remote_has_branch(
            repo,
            branch,
            token,
            git_remote=git_remote,
            proxy_identity=proxy_identity,
            by_path=by_path,
        )
    except ValueError as e:
        raise ValidationError(str(e), code="REMOTE_REFUSED") from None
    await _require_unindexed(input.org, repo, git_remote, branch, by_path=by_path)
    if await _namespace_taken(input.org, namespace):
        raise ValidationError(
            f"the namespace {namespace} that {stored} @ {branch} would get is taken in this org"
            + _way_to_another_namespace(),
            code="REPO_EXISTS",
        )
    # Again after the remote calls, the last step before the register: another add of
    # the org may have taken the room meanwhile.
    await _require_repo_room(input.org)
    out = await _register(
        org=input.org,
        namespace=namespace,
        repo=stored,
        git_remote=git_remote,
        provider=provider,
        branch=branch,
        remote_head=head,
        entry=EntryKeywords(
            classification=classification,
            join_policy=join_policy,
            github_token=token,
            path_prefixes=_stripped(input.path_prefixes),
            exclude=_stripped(input.exclude),
            exclude_generated=bool(input.exclude_generated),
            scip_producer=str(input.scip_producer or ""),
            git_proxy_identity=proxy_identity,
            base_namespace=reuse_from,
            columns=_indexing_columns(input) | directories | {"trunk": int(input.trunk)},
            name_stem=input.name,
        ),
        by_path=by_path,
        directories=directories,
        confirm=input.confirm,
    )
    if input.branches:
        out.also, out.skipped = await _add_extra_branches(
            input,
            repo=repo,
            git_remote=git_remote,
            provider=provider,
            primary=branch,
            git_dir=directories.get("git_dir", ""),
            reuse_from=reuse_from,
            # As registered: a name taken back restricted makes the others restricted too.
            classification=out.classification,
            join_policy=out.join_policy,
            by_path=by_path,
        )
    return out


def repo_remove_all_audit_subject(input: CodeRepoRemoveAllInput, response: Any) -> dict[str, Any]:
    """What a repository's retirement records: the request and the namespaces it retired,
    retired and did not erase, and refused, which the anchor alone does not name."""
    subject = input.model_dump(mode="json")
    subject["removed"] = [r["namespace"] for r in response["removed"]]
    refused = response["refused"]
    subject["retired_not_erased"] = [r["namespace"] for r in refused if r.get("retired")]
    subject["refused"] = [r["namespace"] for r in refused if not r.get("retired")]
    return subject


def repo_add_branch_audit_subject(input: CodeRepoAddBranchInput, response: Any) -> dict[str, Any]:
    """What a branch add's audit row records: the input as any op's is shaped
    (`audit.input_subject`) without the access token, and whether one was given
    (`authenticated`)."""
    from server.observability import audit

    subject = audit.input_subject(input.model_copy(update={"access_token": ""}))
    subject["authenticated"] = bool(input.access_token)
    return subject


def repo_add_audit_subject(input: CodeRepoAddInput, response: Any) -> dict[str, Any]:
    """What an add's audit row records: the request without the access token,
    whether one was given (`authenticated`), and what was registered (the branch
    a blank one resolved to, the effective join policy) with the namespaces the
    indexes got. `loom.audit_log` outlives the repository and must hold no secret."""
    subject = input.model_dump(mode="json", exclude={"access_token"})
    subject["authenticated"] = bool(input.access_token)
    for registered in ("repo", "branch", "join_policy", "classification", "namespace"):
        subject[registered] = response[registered]
    subject["also"] = [extra["namespace"] for extra in response["also"]]
    return subject


# What `code.repo.update` takes, with whether each applies at once (every process reads the
# entry per request, within `code_repos_refresh_seconds`) or at the next ingest pass or
# fetch; and what it refuses as deciding what is indexed.
_UPDATABLE = (
    "forge",
    "depends_on",
    "org_readable",
    "access_token",
)
_AT_ONCE = ("depends_on", "org_readable")
_DECIDES_WHAT_IS_INDEXED = (
    "repo",
    "branch",
    "scip_producer",
    "scip_extra_producers",
    "scip_ts_projects",
    "path_prefixes",
    "exclude",
    "exclude_generated",
    "embed_exclude",
    "include_contrib",
    "include_contrib_paths",
    "ignore_file",
)


def repo_update_audit_subject(input: CodeRepoUpdateInput, response: Any) -> dict[str, Any]:
    """What an update's audit row records: the request without the access token, whether one
    was given (`rotated`), and the fields it wrote. `loom.audit_log` outlives the repository
    and must hold no secret."""
    subject = input.model_dump(mode="json", exclude_none=True, exclude={"access_token"})
    subject["rotated"] = input.access_token is not None
    subject["changed"] = response["changed"]
    return subject


def _update_columns(input: CodeRepoUpdateInput) -> dict[str, Any]:
    """The columns `input` names, as `code.repo.update` writes them."""
    wanted: dict[str, Any] = {
        "forge": input.forge,
        "depends_on": None if input.depends_on is None else _stripped(input.depends_on),
        "org_readable": None if input.org_readable is None else int(input.org_readable),
        "github_token_enc": None
        if input.access_token is None
        else reg.encrypt_token(input.access_token),
    }
    return {column: value for column, value in wanted.items() if value is not None}


async def _require_updatable(input: CodeRepoUpdateInput) -> Any:
    """The entry `input` names, from the registry snapshot: a repository added from the
    page, with what the request alone refuses refused first. What the entry's row refuses
    is `_require_row_updatable`'s, under the claim. Refusals come before any change."""
    from server.code.domain.index.repos import repo_for_namespace

    if refused := [f for f in _DECIDES_WHAT_IS_INDEXED if getattr(input, f) is not None]:
        verb = "decides" if len(refused) == 1 else "decide"
        raise ValidationError(
            f"{', '.join(refused)} {verb} what is indexed, which an update does not change: "
            "remove the repository with code.repo.remove and add it again with code.repo.add",
            code="REMOVE_AND_ADD",
        )
    if not [f for f in _UPDATABLE if getattr(input, f) is not None]:
        raise ValidationError(
            f"send at least one of {', '.join(_UPDATABLE)}", reason="nothing_to_change"
        )
    _require_reach_admin({"org_readable": input.org_readable is not None})
    await reg.refresh_db_repos(force=True)
    cfg: Any = repo_for_namespace(input.org, input.namespace)
    if cfg is None:
        raise ValidationError(
            f"{quoted_name(input.namespace)} is not a repository index", code="NOT_A_REPO"
        )
    if cfg.source != "registry":
        raise ValidationError(
            f"{quoted_name(input.namespace)} is an entry of the deployment's configuration: "
            "it changes there",
            code="REPO_FROM_CONFIG",
        )
    return cfg


def _require_row_updatable(input: CodeRepoUpdateInput, cfg: Any, row: dict[str, Any]) -> Any:
    """The entry the update writes, built from `row`, its registry row read under the
    account claim: refused when it is not the entry `cfg` the call named (the namespace was
    retired and taken by another repository, branch or remote since), or when it refuses
    what `input` sets. Every check reads the row the write replaces, none the snapshot."""
    from server.code.app.index import gitrepo

    if row.get("row_kind") == "access":
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} is an entry of the deployment's configuration: "
            "it changes there",
            code="REPO_FROM_CONFIG",
        )
    entry = reg.row_to_config(row)
    identity = ("repo", "git_branch", "git_dir", "git_remote")
    if [getattr(entry, f) for f in identity] != [getattr(cfg, f) for f in identity]:
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} now indexes {quoted_name(entry.repo)} at "
            f"{quoted_name(entry.git_branch)} from its remote, not {quoted_name(cfg.repo)} "
            f"at {quoted_name(cfg.git_branch)} from the remote this update read: nothing "
            "was changed",
            code="NOT_A_REPO",
        )
    if code_repos.externally_indexed(entry) and input.access_token is not None:
        raise ValidationError(
            "an entry another Loom instance indexes takes no access_token: nothing is "
            "fetched for it here, as its add takes no token",
            code="INDEXED_ELSEWHERE",
        )
    if gitrepo.is_local_remote(entry.git_remote) and input.access_token is not None:
        raise ValidationError(
            "an entry read at a path on the server takes no access_token: git uses none there",
            code="BAD_REPO",
        )
    if input.org_readable and entry.classification == "restricted":
        raise ValidationError(
            "a restricted repository is never org-readable", code="RESTRICTED_NOT_ORG_READABLE"
        )
    return entry


async def _live_entry(input: CodeRepoUpdateInput, cfg: Any, ch: Any) -> tuple[dict[str, Any], Any]:
    """The registry row of `cfg` as it stands now, and the entry it reads as, or what
    refuses the update."""
    row = await reg.live_row(cfg, ch)
    if row is None:
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} is an entry of the deployment's configuration: "
            "it changes there",
            code="REPO_FROM_CONFIG",
        )
    return row, _require_row_updatable(input, cfg, row)


async def _branch_head(
    repo: str, branch: str, token: str, *, git_remote: str, proxy_identity: str, by_path: bool
) -> str:
    """`reg.remote_has_branch`, with its sentence as the REMOTE_REFUSED answer."""
    try:
        return await reg.remote_has_branch(
            repo,
            branch,
            token,
            git_remote=git_remote,
            proxy_identity=proxy_identity,
            by_path=by_path,
        )
    except ValueError as e:
        raise ValidationError(str(e), code="REMOTE_REFUSED") from None


async def _check_token(cfg: Any, token: str) -> None:
    """A rotated token opens the entry's remote, before it is stored: `git ls-remote` of
    its branch with the token, as an add checks it. An entry read at a path takes none
    (`_require_row_updatable`)."""
    await _branch_head(
        cfg.repo,
        cfg.git_branch,
        token,
        git_remote=cfg.git_remote,
        proxy_identity=cfg.git_proxy_identity,
        by_path=False,
    )


@pg_registry.landing()
async def handle_code_repo_update(input: CodeRepoUpdateInput) -> CodeRepoUpdateOutput:
    """The repository's maintainer (the transport's ADMIN gate on the namespace) changes
    what its registry entry says about itself without changing what is indexed
    (`CodeRepoUpdateInput`). The entry's row is read under the account claim every writer
    of the whole row holds (busy once the usual wait ends), with the caller's admin right on the
    namespace; what the entry refuses (`_require_row_updatable`) is decided on that row, and
    the write is refused when the row is not the one read: nothing is written on a refusal.
    A rotated token is checked before the claim, which a slow remote outlasts, against the
    row as it then reads; the row under the claim names the same remote, or is refused. Each
    process re-reads the entry within `code_repos_refresh_seconds`; this one at once."""
    require_code_intel()
    _require_self_service()
    _require_same_org(input.org)
    cfg = await _require_updatable(input)
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.operations.base import Role

    ch = get_client()
    asked = None
    if input.access_token is not None:
        _, asked = await _live_entry(input, cfg, ch)
        await _check_token(asked, input.access_token)
    async with account_change(cfg.org, cfg.namespace):
        # Under the claim: the caller's right, the row as it stands now, and every check of
        # the entry on that row.
        await authz.check_authorized(
            current_auth(), Role.ADMIN, org=cfg.org, namespace=cfg.namespace, allow_trunk_read=False
        )
        row, entry = await _live_entry(input, cfg, ch)
        # The repository, branch and remote are the call's in both reads.
        if asked is not None and entry.git_proxy_identity != asked.git_proxy_identity:
            raise GrantBusyError(
                f"{quoted_name(cfg.namespace)} changed while its remote was asked; retry"
            )
        changes = _update_columns(input)
        await _require_settings_fleet(changes)
        if not await CodeRepo(ch).change_code_repo_fields(row, changes):
            raise GrantBusyError(
                f"{quoted_name(cfg.namespace)} changed while this update was made; retry"
            )
    with sequential_reads():  # a lagging replica would leave the row before the write
        await reg.refresh_db_repos(force=True, ch=ch)
    changed = [f for f in _UPDATABLE if _column_of(f) in changes]
    return CodeRepoUpdateOutput(
        org=cfg.org,
        namespace=cfg.namespace,
        repo=cfg.repo,
        changed=changed,
        applies_at_once=[f for f in changed if f in _AT_ONCE],
        applies_next_pass=[f for f in changed if f not in _AT_ONCE],
        effective_within_s=int(settings.code_repos_refresh_seconds),
    )


def _column_of(field: str) -> str:
    return "github_token_enc" if field == "access_token" else field


@pg_registry.landing()
async def handle_code_repo_remove(input: CodeRepoRemoveInput) -> CodeRepoRemoveOutput:
    """A maintainer retires a repository index. The transport's ADMIN gate on the namespace is
    who may call. Needs `confirm` equal to the namespace, so a mis-clicked op cannot purge an
    index. An entry is retired whichever way it was added (`_deactivate_branch`), unless
    `_require_retirable` refuses it. A document set card left in a collection comes back
    first, to be erased with the namespace (`_take_back_card`)."""
    # Not behind the code switch: a retirement only deletes, so a maintainer can
    # remove an index on a deployment that has code intelligence off.
    from server.code.app.index import erasing, retire
    from server.code.domain.index.repos import repo_for_namespace
    from server.core.ch import get_client
    from server.erasure.app.namespace_purge import erase_namespaces_detached
    from server.erasure.domain.scopes import names_namespace

    _require_same_org(input.org)
    if input.confirm.strip() != input.namespace:
        raise ValidationError(
            f"type the namespace ({input.namespace}) in `confirm` to retire it",
            code="CONFIRM_REQUIRED",
        )
    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(input.org, input.namespace)
    if cfg is None:
        # Retired, its erasure not finished: repeating the removal names that erasure.
        rows = await erasing.reaching(input.org, input.namespace)
        if row := next(
            (
                r
                for r in rows
                if names_namespace(str(r["scope_type"]), str(r["scope_value"]), input.namespace)
            ),
            None,
        ):
            return CodeRepoRemoveOutput(
                org=input.org,
                namespace=input.namespace,
                repo="",
                branch="",
                registry_deactivated=False,
                directory_deactivated=False,
                purged_tables=0,
                erasure_id=str(row["erasure_id"]),
            )
        raise ValidationError(f"{input.namespace} is not a repository index", code="NOT_A_REPO")
    await _require_retirable(cfg)
    await _take_back_card(cfg)
    requester = current_caller()[0] or "code.repo.remove"
    tables = await retire.code_tables_keyed_by_namespace(get_client())
    async with AsyncExitStack() as recorded:
        registry_off, sources_off = await _deactivate_branch(
            cfg,
            requester=requester,
            removal=_removal("code.repo.remove", cfg),
            recorded=recorded,
        )
        try:
            out = await _finish_retirement(
                cfg, registry_off, sources_off, purged_tables=len(tables)
            )
            out.erasure_id = await erase_namespaces_detached(
                cfg.org, [cfg.namespace], requester=requester, external=False
            )
        except GovernanceOutboxUnavailable as e:
            # Its "nothing changed" is untrue here: the repository is retired, and a retry
            # would find none to erase.
            logger.warning("code.repo.remove: %s retired, not erased: %s", cfg.label, e)
            raise BackendUnavailableError(
                f"{quoted_name(cfg.namespace)} was {_RETIRED_NOT_ERASED}"
            ) from e
        out.mirror_removed = await _remove_mirror(cfg)
    return out


def _removal(path: str, cfg: Any) -> AbstractAsyncContextManager[list[str]]:
    """The governance removal of one branch index; the namespace delete and the erasure
    that purge it record their own."""
    return governance_journal.removal(
        path,
        org=cfg.org,
        namespace=cfg.namespace,
        body={"namespace": cfg.namespace, "repo": cfg.repo},
        actor=writer_actor(),
    )


def _retired_not_erased(out: CodeRepoRemoveAllOutput) -> bool:
    # No retry lists such a branch again, so the answer is the only record of it.
    return any(r.retired for r in out.refused)


@pg_registry.landing_keeps(_retired_not_erased)
async def handle_code_repo_remove_all(input: CodeRepoRemoveAllInput) -> CodeRepoRemoveAllOutput:
    """A maintainer retires the branches of a repository their confirmation named, in one
    call. The transport's ADMIN gate on `namespace` (any branch) is who may call, and
    `confirm` must equal the repository's name. Only the listed `namespaces` are retired,
    so the call erases no more than the confirmation showed. ADMIN is checked again on
    each listed branch: one the caller lacks it on is answered NOT_A_REPO, as a namespace
    that is no branch of the repository is, and an unverifiable check refuses the whole
    call before anything is retired. Every listed namespace ends in `removed` or
    `refused`. The named branch goes last, so a retry still has its anchor. One erasure
    saga purges every retired branch, so each table takes one mutation rather than one
    per branch; if the process dies before it starts, the branches already retired are
    erased with `erasure.request`."""
    from server.code.app.index import retire
    from server.code.domain.index.repos import repo_for_namespace, repo_members
    from server.core.ch import get_client

    _require_same_org(input.org)
    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(input.org, input.namespace)
    if cfg is None:
        raise ValidationError(f"{input.namespace} is not a repository index", code="NOT_A_REPO")
    if input.confirm.strip() != cfg.repo:
        raise ValidationError(
            f"type the repository ({cfg.repo}) in `confirm` to retire every branch of it",
            code="CONFIRM_REQUIRED",
        )
    requester = current_caller()[0] or "code.repo.remove_all"
    listed = set(input.namespaces)
    mine: list[Any] = []
    for branch in repo_members(input.org, cfg.repo):
        if branch.namespace not in listed:
            continue
        reach = await authz.row_reach(input.org, branch.namespace, Role.ADMIN)
        if reach is None:
            raise BackendUnavailableError("admin access to every branch could not be verified")
        if reach:
            mine.append(branch)
    mine.sort(key=lambda b: b.namespace == input.namespace)
    out = CodeRepoRemoveAllOutput(org=input.org, repo=cfg.repo)
    # A listed namespace the caller cannot administer reads as one that is no branch.
    for ns in sorted(listed - {b.namespace for b in mine}):
        out.refused.append(
            CodeRepoRemoveRefused(
                namespace=ns,
                branch="",
                code="NOT_A_REPO",
                message=f"{ns} is not a branch index of {cfg.repo}",
            )
        )
    if not mine:
        return out
    tables = await retire.code_tables_keyed_by_namespace(get_client())
    # Each branch records its own removal once its checks pass: a refused one writes none.
    async with AsyncExitStack() as recorded:
        for branch in mine:
            try:
                await _require_retirable(branch)
                await _take_back_card(branch)
                registry_off, sources_off = await _deactivate_branch(
                    branch,
                    requester=requester,
                    removal=_removal("code.repo.remove_all", branch),
                    recorded=recorded,
                )
            except Exception as e:  # noqa: BLE001 — one branch's failure must not hide the rest
                logger.warning("code.repo.remove_all: %s not retired: %s", branch.label, e)
                out.refused.append(_refusal(branch.namespace, branch.git_branch, e))
                continue
            try:
                done = await _finish_retirement(branch, registry_off, sources_off, len(tables))
            except Exception as e:  # noqa: BLE001 — a retired branch must be reported as one
                logger.warning("code.repo.remove_all: %s retired, not erased: %s", branch.label, e)
                out.refused.append(_refusal(branch.namespace, branch.git_branch, e, retired=True))
                continue
            out.removed.append(done)
        if out.removed:
            await _erase_retired(out, requester=requester)
        by_namespace = {b.namespace: b for b in mine}
        for r in out.removed:
            r.mirror_removed = await _remove_mirror(by_namespace[r.namespace])
    return out


async def _erase_retired(out: CodeRepoRemoveAllOutput, *, requester: str) -> None:
    """Start one erasure saga over every branch `out` retired and name it on each. When it
    cannot start, every one of them moves to `refused` as `retired`: retired, and not
    erased."""
    from server.erasure.app.namespace_purge import erase_namespaces_detached

    namespaces = [r.namespace for r in out.removed]
    try:
        erasure_id = await erase_namespaces_detached(
            out.org,
            namespaces,
            requester=requester,
            external=False,
        )
    except Exception as e:  # noqa: BLE001 — the branches retired so far must be reported
        logger.warning("code.repo.remove_all: erasure of %s not started: %s", namespaces, e)
        out.refused.extend(_refusal(r.namespace, r.branch, e, retired=True) for r in out.removed)
        out.removed = []
        return
    for r in out.removed:
        r.erasure_id = erasure_id


# A branch whose registry row is already retired: no longer listed, so a retry cannot
# reach it, and its rows wait for an erasure.
_RETIRED_NOT_ERASED = (
    "retired, and not erased: the server log names the step; a person erases the namespace "
    "with erasure.request and scope_type namespace over HTTP, with `loom erasure request "
    "--namespace <namespace>`, or with Erase data on the dashboard"
)


def _refusal(
    namespace: str, branch: str, e: Exception, *, retired: bool = False
) -> CodeRepoRemoveRefused:
    """A branch `code.repo.remove_all` did not wholly retire: the error's code, and a
    refusal's own message, else a generic one, so an internal error's text stays in the
    log. A `retired` branch is no longer listed: its message names erasure.request, never
    the error's own retry text. Otherwise the branch is still listed, to retry."""
    detail = e.to_detail() if isinstance(e, LoomServerError) else {}
    message = _RETIRED_NOT_ERASED if retired else detail.get("message")
    return CodeRepoRemoveRefused(
        namespace=namespace,
        branch=branch,
        code=str(detail.get("code") or "INTERNAL_ERROR"),
        message=str(
            message or "the retirement did not finish: the server log names the step; retry"
        ),
        retired=retired,
    )


async def _require_retirable(cfg: Any) -> None:
    """Refuse `cfg` when it cannot be retired. A retirement erases its whole namespace. A
    page entry's namespace is the one its add registered; an operator entry's is the one
    the configuration names, refused unless its directory row is a code namespace: the
    code plane writes that row only for a name with none, so a namespace that had another
    directory row first keeps it and is refused. An operator entry's retirement is a
    registry row (`reg.retire_operator_entry`): with self-service off no registry is read,
    so nothing would keep it retired. An entry whose documents are in a collection is
    refused last (`_require_no_placed_documents`): its steps lead to a removal only once
    nothing else refuses it."""
    from server.core.ch import get_client

    if cfg.source != "registry":
        if not settings.code_self_service_enabled:
            raise ValidationError(
                f"{cfg.namespace} comes from the deployment's configuration and self-service "
                "is off, so no retirement would hold; remove the entry from the configuration",
                code="REPO_FROM_CONFIG",
            )
        row = await _directory_row(get_client(), cfg.org, cfg.namespace)
        if row is None or row.get("kind") != "code":
            raise ValidationError(
                f"{cfg.namespace} is not a namespace of its own for the index: retiring it "
                "would erase what else it holds; remove the entry from the configuration",
                code="REPO_NAMESPACE_SHARED",
            )
    await _require_no_placed_documents(cfg)


async def _require_no_placed_documents(cfg: Any) -> None:
    """Refuse an entry whose Markdown documents are in a collection, or still leave one:
    a retirement erases the entry's own namespace alone, and once it is retired no pass
    is left to retire them there. Turning the documents off moves them out over the next
    passes; `code.repos` says when none is left (`documents.leaving`). Only the trunk's
    option places documents, and only on the trunk can it change, so the option counts
    there alone; the head row counts on every entry."""
    options, was = await _documents_state(cfg.org, cfg.namespace)
    trunk = trunk_namespace_of(cfg.org, cfg.namespace)
    placing = cfg.namespace == trunk and options.enabled and options.collection
    if placing or was.namespace or was.leaving:
        raise PreconditionFailedError(
            "this repository's documents are in a collection: turn them off with "
            "code.repo.set_documents (enabled false), then remove the repository once "
            "code.repos no longer shows them leaving (documents.leaving false)",
            code="DOCUMENTS_PLACED",
        )


async def _card_to_take_back(cfg: Any) -> docs.Options | None:
    """The entry's option when the collection it names holds the set's card, which a
    retirement of the entry takes back; None when it names none, when the entry's name
    places nothing in one (`docs.kept_apart`), or when the trunk's option, another
    entry's, names the same one: the card there is the trunk's set's."""
    options, _ = await _documents_state(cfg.org, cfg.namespace)
    if not options.collection or docs.kept_apart(cfg):
        return None
    trunk = trunk_namespace_of(cfg.org, cfg.namespace)
    if trunk and cfg.namespace != trunk:
        held, _ = await _documents_state(cfg.org, trunk)
        if held.collection == options.collection:
            return None
    return options


async def _documents_state(org: str, namespace: str) -> tuple[docs.Options, docs.Brought]:
    """An entry's documents option, the default for none, and its head row."""
    from server.code.store.index import CodeRepo

    with own_write_reads():  # an option turned off a moment ago on another replica counts
        options, was = docs.option_and_head(await CodeRepo().all_state(org, namespace))
    return options or docs.Options(), was


async def _take_back_card(cfg: Any) -> None:
    """Before a retirement, the set's card leaves the collection the entry's option names
    for the entry's namespace, which the retirement erases, and the option names that
    namespace again: a removal refused after this step leaves the card where the option
    says (`_card_to_take_back`)."""
    from server.code.store.index import CodeRepo
    from server.knowledge.app import catalog_admin  # it imports server.code.app modules

    rid = docs.repo_id(cfg.git_remote, cfg.repo)
    options = await _card_to_take_back(cfg) if rid else None
    if options is None:
        return
    key = catalog_admin.card_key_of_repository(rid)
    await catalog_admin.move_card(cfg.org, key, options.collection, cfg.namespace)
    await CodeRepo().set_state(
        cfg.org,
        cfg.namespace,
        docs.STATE_KEY,
        "on" if options.enabled else "off",
        detail=replace(options, collection="").detail(),
    )


async def _deactivate_branch(
    cfg: Any,
    *,
    requester: str,
    removal: AbstractAsyncContextManager[list[str]],
    recorded: AsyncExitStack,
) -> tuple[bool, list[str]]:
    """Stop listing one entry: its governance `removal` is entered on `recorded`, then its
    tracker links and sources go, then a page entry's registry row goes inactive and an
    operator entry gets a removed `page` row for its namespace, which every replica reads
    as an entry not to list. Answers whether a registry row changed and the sources
    retired. `requester` is the caller's principal, or the op with none. A failure before
    the registry write lands leaves the entry listed, to retry; one after it (the change's
    bound, the claims' release) is logged and the retirement goes on, as a retry would
    find no entry."""
    from server.code.app.index import retire
    from server.core.ch import get_client
    from server.knowledge.app.legal_holds import assert_namespace_not_held
    from server.knowledge.app.sources import deactivate_namespace_sources, sources_lease

    org, namespace = cfg.org, cfg.namespace
    ch = get_client()
    landed = registry_off = False  # whether the registry write landed, and changed a row

    async def _unlist() -> None:
        nonlocal landed, registry_off
        if cfg.source == "registry":
            registry_off = await retire.deactivate_registry_row(ch, org, namespace)
        else:
            await reg.retire_operator_entry(cfg, retired_by=requester, ch=ch)
            registry_off = True
        landed = True
        # Until the caller's saga is registered this line names the namespace for an
        # `erasure.request`, should the process die first.
        logger.info("code repo %s retired; awaiting its erasure", cfg.label)

    sources_off: list[str] = []
    try:
        # set_access's account claim: it cannot write the row back to life; busy refuses.
        async with sources_lease(org, namespace), account_change(org, namespace):
            # First, under the lock a placement writes under: a namespace under legal hold
            # keeps its links, sources and registry row, so a retry after the release
            # still finds the repository.
            await assert_namespace_not_held(org, namespace, removal="code.repo.remove")
            # Past the registry row a retry finds no repository to purge, so the namespace
            # delete and the purge's registration after it start with about a minute in
            # hand. Checked before the first write, so a refused branch keeps its links
            # and sources.
            left = write_deadline.left_s()
            if left is not None and left <= write_deadline.HANDOFF_BEFORE_DEADLINE_S:
                raise RequestDeadlineError(
                    "too close to the request's write deadline to retire the repository; retry it"
                )
            # Once neither refuses the branch, before its first write: a refused branch
            # writes no record, whose replay would erase a namespace the server kept.
            await recorded.enter_async_context(removal)
            # First, so a failed clear stops the removal while it can be retried.
            await _empty_tracker_links(org, namespace, detail="repository removed")
            # Sources before the registry row, so a failure in between leaves the
            # repository registered to retry.
            sources_off = await deactivate_namespace_sources(org, namespace)
            # To its end within the claims, as code.repo.add's write: whether one the
            # change's bound cuts landed is known.
            await to_its_end_within_claims(_unlist(), name=f"code.repo.remove {namespace}")
    except Exception as e:  # past the registry write, the retirement goes on
        if not landed:
            raise
        logger.warning("code repo %s retired, then: %s", cfg.label, e)
    if cfg.source != "registry":
        logger.warning(
            "code repo %s retired; the deployment configuration still lists it: "
            "remove the entry there",
            cfg.label,
        )
    return registry_off, sources_off


async def _finish_retirement(
    cfg: Any, registry_off: bool, sources_off: list[str], purged_tables: int
) -> CodeRepoRemoveOutput:
    """After `_deactivate_branch`: this replica's snapshot drops the entry and the directory
    row goes inactive, so readers are refused. The rows then leave through an erasure saga
    the caller starts over the namespaces it retired (`namespace_list`, loom-only,
    checkpointed, resumed by erasure_recovery if the process dies, and proven by the
    residue census), setting `erasure_id`; only then does it remove the mirror
    (`_remove_mirror`), so nothing slower stands between the directory delete and the
    saga's ledger row."""
    from server.identity.api.models import NamespaceDeleteInput
    from server.identity.app.namespace import handle_namespace_delete

    org, namespace = cfg.org, cfg.namespace
    await reg.refresh_db_repos(force=True)
    try:
        directory = await handle_namespace_delete(
            NamespaceDeleteInput(org=org, namespace=namespace)
        )
    except LegalHoldError:
        # A hold placed after the lock above was released: the namespace stays with its
        # held documents, and the erasure the caller starts skips them.
        logger.info("code repo %s retired; its namespace stays under legal hold", cfg.label)
        deleted, retired_since, held = False, [], True
    else:
        deleted, retired_since, held = bool(directory.deleted), directory.sources_retired, False
    return CodeRepoRemoveOutput(
        org=org,
        namespace=namespace,
        repo=cfg.repo,
        branch=cfg.git_branch,
        registry_deactivated=registry_off,
        directory_deactivated=deleted,
        purged_tables=purged_tables,
        erasure_id="",
        mirror_removed=False,
        # The namespace delete retires a source added after the lease above was released.
        sources_deactivated=sorted({*sources_off, *retired_since}),
        namespace_under_legal_hold=held,
    )


async def _remove_mirror(cfg: Any) -> bool:
    """Remove a retired entry's mirror when no listed entry uses it, after its erasure is
    registered. The directory claim an add takes (`_directories_held`) is held from the
    registry refresh to the delete, so an entry added over the mirror meanwhile is seen or
    waits; when the claim or the refresh fails the sweep removes it later."""
    from server.code.app.index import retire
    from server.code.domain.index.repos import configured_repos

    try:
        async with code_directories_change():
            if not await reg.read_registry():
                return False
            return await retire.remove_mirror_if_orphaned(cfg, configured_repos())
    except LoomServerError as e:
        if not _of_a_claim(e):
            raise
        return False


def inherited_rules(src: code_repos.RepoConfig) -> IndexingRules:
    """How a branch added from `src` is indexed, keywords of `_store_entry`: the path
    prefixes and exclusion rules of the index it is added from (`embed_exclude` among the
    `columns`), so the two index the same paths and embed the same chunks, its compiler
    tier (`scip_producer`; in `columns` the further tiers and the TypeScript projects: a
    tier switched off there is off here) and what it takes in beyond the path rules.
    `src` is the entry as resolved, an operator's or a row, and an operator entry spells
    the whole tree `("",)`, which a row holds as no prefix."""
    return {
        "path_prefixes": [p for p in src.path_prefixes if p],
        "exclude": list(src.exclude),
        "exclude_generated": src.exclude_generated,
        "scip_producer": src.scip_producer,
        "columns": reg.indexing_columns(src),
    }


def _branch_rules(
    src: code_repos.RepoConfig, input: CodeRepoAddBranchInput, directories: Mapping[str, str]
) -> IndexingRules:
    """`inherited_rules` of the index a branch is added from, with the fields the call names
    in place of the index's own, whether the whole org reads the branch and whether it is
    the trunk (neither of which a branch inherits), and its `directories`
    (`_named_directories`): a branch that names no mirror shares the one a platform admin
    named for a registry index it is added from, and none names the index's checkout."""
    rules = inherited_rules(src)
    columns = dict(rules.get("columns") or {})
    for field in ("forge", "depends_on", "scip_extra_producers", "scip_ts_projects"):
        if (value := getattr(input, field)) is not None:
            columns[field] = (
                _stripped(value) if field in ("depends_on", "scip_ts_projects") else value
            )
    columns["org_readable"] = int(input.org_readable)
    columns["trunk"] = int(input.trunk)
    # A branch from another remote has a mirror of its own.
    if (
        not input.git_remote.strip()
        and src.source == "registry"
        and src.git_dir != reg.git_dir_for(src.org, src.repo, src.git_remote)
    ):
        columns["git_dir"] = src.git_dir
    return {**rules, "columns": columns | dict(directories)}


async def _branch_source(
    input: CodeRepoAddBranchInput,
) -> tuple[Any, Any, dict[str, Any] | None, str]:
    """The entry a branch is added from, as this process lists it and as its row reads at
    the call (`reg.branch_base`: not as this process's snapshot holds it, and with that
    row), with the stem the branch inherits from it, once the entry can be added from at
    all: a repository index whose stored token opens, one this deployment fetches, the
    rule of an entry added by path (`_require_path_entry_read`, asked of the row as read;
    such an entry stores no token, so none is opened and none is missed), every build
    taking the branch claim when a stem is inherited, and a sandbox."""
    from server.code.domain.index.repos import repo_for_namespace

    await reg.refresh_db_repos(force=True)
    listed: Any = repo_for_namespace(input.org, input.namespace)
    if listed is None:
        raise ValidationError(f"{input.namespace} is not a repository index", code="NOT_A_REPO")
    src, current = await reg.branch_base(listed)
    # Before the sandbox is asked for: with it or without, no branch of this entry is
    # fetched here.
    if code_repos.externally_indexed(src):
        raise ValidationError(
            f"{input.namespace} {code_repos.INDEXED_ELSEWHERE}: this deployment cannot "
            "fetch a branch of it; add the branch with code.repo.add and indexer external",
            code="INDEXED_ELSEWHERE",
        )
    await _require_path_entry_read(src)
    stem = reg.inherited_stem(src)
    await _require_branch_claim_fleet(stem)
    await _require_sandbox()
    return listed, src, current, stem


def _asked_with(src: Any) -> tuple[Any, ...]:
    """What a branch add stands on before it holds its entry's claim: the repository,
    remote, token and git proxy identity its remote is asked with, whether another
    instance indexes the entry, and the stem the branch's namespace is named with.
    Whether the entry was added by path follows from its repository and remote
    (`gitrepo.is_path_entry`), so those two stand for it."""
    return (
        src.repo,
        src.git_remote,
        src.github_token,
        src.git_proxy_identity,
        code_repos.externally_indexed(src),
        reg.inherited_stem(src),
    )


async def _taken_from(
    input: CodeRepoAddBranchInput, src: Any, current: dict[str, Any] | None
) -> EntryKeywords:
    """What a branch added from the entry `src` takes from it, every keyword of
    `_store_entry` a registration gives: its token, git proxy identity, indexing rules
    (`inherited_rules`), namespace and name stem, whether it takes its trunk's readers,
    and the entry's access as it stands (`_standing`) by its directory row and its
    registry row `current`, which `reg.branch_base` read `src` from. The branch is
    restricted where either row says so, or the classification snapshot, which can only
    narrow it. It is open to join only where both rows are. It is closed where the
    directory row is, which holds the rule a join reads, or, with no directory row, where
    the registry row is: `src` says open or approval, as it keeps no `closed` of its
    registry row (`reg.row_to_config`). It is joined by approval otherwise. The directory
    row is read in order and as a decision statement (`_directory_row`): a lagging or a
    short answer would register the branch wider than its entry. Whether the branch takes
    its trunk's readers is decided for that access and the entry's own value
    (`_branch_inheritance`)."""
    from server.core.ch import get_client
    from server.identity.app.namespace_classification import is_restricted

    try:
        restricted = await is_restricted(input.org, input.namespace)
    except ClassificationUnavailable:
        raise BackendUnavailableError(
            f"the classification of {input.namespace} cannot be read; retry"
        ) from None
    # A failed read raises the client's own backend error: nothing is registered.
    with sequential_reads():
        row = await _directory_row(get_client(), input.org, input.namespace)
    by_rows = _standing(src, row, current)
    # The rows may be newer than the classification snapshot.
    restricted = restricted or by_rows[0] == "restricted"
    by_entry = "open" if src.public and not restricted else "approval"
    access = (
        "restricted" if restricted else str(src.classification),
        by_rows[1] if inheritance.stricter(by_rows[1], by_entry) else by_entry,
    )
    return {
        "classification": access[0],
        "join_policy": access[1],
        "github_token": src.github_token,
        "git_proxy_identity": src.git_proxy_identity,
        "base_namespace": src.namespace,
        "name_stem": reg.inherited_stem(src),
        "inherits_trunk_access": await _branch_inheritance(
            src, input.inherits_trunk_access, access, current, by_rows
        ),
        **inherited_rules(src),
    }


async def _branch_keywords(
    input: CodeRepoAddBranchInput,
    src: Any,
    current: dict[str, Any] | None,
    *,
    directories: Mapping[str, str],
    reuse_from: str,
    stem: str,
) -> EntryKeywords:
    """What a branch add registers its branch with: what the branch takes from the entry
    `src` (`_taken_from`), with what the call names in its place. For `git_remote` that is
    the call's own token and no proxy identity (`_branch_remote`), and yes to the trunk's
    readers is stored undecided: the branch's trunk is that remote's, not the one whose
    readers read `src` (`_branch_inheritance`). Then the namespace vectors are copied from
    (`reuse_from`), the name `stem` and the indexing rules (`_branch_rules`).
    RESTRICTED_NOT_ORG_READABLE where the call names `org_readable` and the access the
    branch takes is restricted."""
    taken = await _taken_from(input, src, current)
    if input.org_readable and taken["classification"] == "restricted":
        raise ValidationError(
            "a restricted repository is never org-readable", code="RESTRICTED_NOT_ORG_READABLE"
        )
    _, token, proxy_identity, _ = _branch_remote(src, input)
    inherits = taken["inherits_trunk_access"]
    if input.git_remote.strip() and inherits == inheritance.YES:
        inherits = inheritance.UNDECIDED
    return {
        "classification": taken["classification"],
        "join_policy": taken["join_policy"],
        "github_token": token,
        "git_proxy_identity": proxy_identity,
        "base_namespace": reuse_from,
        "name_stem": stem,
        "inherits_trunk_access": inherits,
        **_branch_rules(src, input, directories),
    }


def _branch_remote(
    src: code_repos.RepoConfig, input: CodeRepoAddBranchInput
) -> tuple[str, str, str, str]:
    """(remote, token, git proxy identity, provider) a branch is fetched with: its
    index's, or for `git_remote` that remote with the `access_token` given (none when
    none is) and no proxy identity, as an operator's entry under the same `repo` names
    its own. BAD_REPO for an `access_token` without `git_remote`, for a remote
    `code.repo.add` does not take as a URL or GitHub name, for the index's own remote,
    and for an index added by path, which is named by its path."""
    from server.code.app.index.gitrepo import is_path_entry

    given = input.git_remote.strip()
    if not given:
        if input.access_token:
            raise ValidationError(
                "access_token goes with git_remote: a branch of the index's own remote is "
                "fetched with the index's token",
                code="BAD_REPO",
            )
        return src.git_remote, src.github_token, src.git_proxy_identity, src.provider
    if is_path_entry(src):
        raise ValidationError(
            "a repository added by path is named by its path and takes no branch from "
            "another remote",
            code="BAD_REPO",
        )
    _, remote, provider = _remote_of(given)
    if repo_key(src.repo, remote) == repo_key(src.repo, src.git_remote):
        raise ValidationError("git_remote is the index's own remote: leave it out", code="BAD_REPO")
    return remote, input.access_token, "", provider


@pg_registry.landing()
async def handle_code_repo_add_branch(input: CodeRepoAddBranchInput) -> CodeRepoAddOutput:
    """An admin of an entry adds another branch of its repository, which takes the entry's
    remote, token, git proxy identity, access and indexing rules, but for those the call
    names (`_branch_keywords`). The entry is read
    twice: before the remote is asked, for what it is asked with, and under the entry's
    account claim, which each change of the entry's access and its removal hold, for what
    the branch is registered with (`_AddedFrom`). NOT_A_REPO where the entry was removed
    or retired while the remote answered; GRANT_BUSY, with nothing registered, where the
    remote was asked with another repository or credential than the entry holds under the
    claim."""
    require_code_intel()
    _require_self_service()
    _require_platform_admin()
    _require_same_org(input.org)
    from server.code.store.index import CodeRepo

    _require_reach_admin(
        {
            "org_readable": input.org_readable,
            "git_dir": input.git_dir,
            "scip_checkout_dir": input.scip_checkout_dir,
        }
    )
    listed, src, current, stem = await _branch_source(input)
    git_remote, token, proxy_identity, provider = _branch_remote(src, input)
    # A branch of the index's remote inherits its git proxy identity: as for naming one in
    # an add. A branch from another remote fetches under none.
    _require_git_proxy_admin(
        proxy_identity,
        f"{input.namespace} carries a git proxy identity: a platform admin adds its branches",
    )
    if input.name:
        await _require_branch_claim_fleet(input.name)
        stem = input.name
    directories = await _named_directories(
        src.repo,
        git_remote,
        git_dir=input.git_dir,
        scip_checkout_dir=input.scip_checkout_dir,
    )
    reuse_from = (
        input.namespace
        if input.embed_reuse_from is None
        else await _reuse_from(input.org, input.embed_reuse_from)
    )
    keywords = partial(
        _branch_keywords, input, directories=directories, reuse_from=reuse_from, stem=stem
    )
    _require_reachable(remote := git_remote or reg.remote_for(src.repo))
    branch = input.branch.strip()
    if not reg.valid_branch(branch):
        raise ValidationError(f"{branch!r} is not a branch name git accepts", code="BAD_BRANCH")
    if await awaits_first_index(src, CodeRepo()):
        # The operator may still restrict the entry before its backfill; a branch
        # added now would be a standard index of the same repository.
        raise ValidationError(
            f"{input.namespace} has no first index yet; add its branches after "
            "`loom code backfill`",
            code="REPO_NOT_INDEXED",
        )
    # Before any remote call, so an outage refuses with no traffic. The registration
    # takes none of this answer: it reads the entry again under its claim.
    await keywords(src, current)
    namespace = reg.namespace_for(src.repo, branch, stem)
    from server.code.app.index.gitrepo import is_path_entry
    from server.identity.app.namespace import refuse_unreached_name

    await refuse_unreached_name(input.org, namespace, current_caller()[0])

    if by_path := is_path_entry(src):
        # Before the answer that the branch is indexed, which would name the index of
        # another checkout that holds this entry's name.
        _require_name_of_one_checkout(input.org, src.repo, src.git_remote)
    if _indexed(input.org, src.repo, git_remote, branch):
        raise ValidationError(f"{src.repo} @ {branch} is already indexed here", code="REPO_EXISTS")
    if await _namespace_taken(input.org, namespace):
        raise ValidationError(
            f"the namespace {namespace} that {src.repo} @ {branch} would get is taken in this org"
            + _way_to_another_namespace(),
            code="REPO_EXISTS",
        )
    await _require_repo_room(input.org)
    _require_remote_a_row_holds(input.namespace, remote, of_registry=src.source == "registry")
    head = await _branch_head(
        src.repo,
        branch,
        token,
        git_remote=git_remote,
        proxy_identity=proxy_identity,
        by_path=by_path,
    )
    await _require_repo_room(input.org)  # again, after the remote call

    async def _under_claim() -> EntryKeywords:
        # NOT_A_REPO: removed or retired meanwhile
        entry, row = await reg.branch_base(listed)
        if _asked_with(entry) != _asked_with(src):
            # The remote answered for another repository or credential than the entry's.
            raise GrantBusyError(
                f"{quoted_name(input.namespace)} changed while its remote was asked, so the "
                "branch was not registered; send the call again"
            )
        return await keywords(entry, row)

    out = await _register(
        org=input.org,
        namespace=namespace,
        repo=src.repo,
        git_remote=git_remote,
        # The one the entry's index status gives: normalize_remote raises for most paths.
        provider=provider,
        branch=branch,
        remote_head=head,
        entry=_AddedFrom(input.namespace, _under_claim),
        by_path=by_path,
        directories=directories,
        # The index's own remote has the index's name.
        confirm=input.confirm if input.git_remote.strip() else None,
    )
    await _inherit_tracker_links(input.org, input.namespace, namespace)
    return out


async def _branch_inheritance(
    src: code_repos.RepoConfig,
    asked: bool,
    access: tuple[str, str],
    current: dict[str, Any] | None,
    stands: tuple[str, str],
) -> int:
    """The stored value of a branch added from `src`, whose registry row is `current`,
    with the classification and join policy `access`: as asked, except that true is
    undecided where the repository has no trunk yet; where `src` is another entry on
    `master` or `main` than the trunk, which is no branch of it and keeps its own readers
    whatever value it stores (`is_trunk`); where `src` is a branch registered before its
    trunk, whose readers it never takes (`newer_trunk`); where `src` is a branch whose
    own value as it applies (`_held_inheritance`) is not yes: off, undecided, or an
    operator entry that sets none; and where `access` sets the branch apart from its
    trunk: classified otherwise, or under a stricter join policy, than the trunk stands
    by its two rows. Those are `stands`, the rows `_taken_from` read, where `src` is the
    trunk, and are read here in order for a branch (`_trunk_standing`). A trunk removed
    since this process listed it counts as none.
    The refresher decides an undecided branch by the rule against the trunk: no on a
    restricted repository or under a stricter join policy. A branch stored yes takes the
    trunk's readers whenever it is classified as the trunk is under a join policy no
    stricter, so yes is stored only where the trunk's readers already read `src`."""
    from server.core.ch import get_client

    if not asked:
        return inheritance.NO
    trunk = code_repos.repository_trunk(src, code_repos.configured_repos())
    if trunk is None:
        return inheritance.UNDECIDED
    top: tuple[str, str] | None
    if trunk.namespace == src.namespace:
        top = stands
    elif (
        code_repos.is_trunk(src)
        or code_repos.registered_before(src, trunk)
        or _held_inheritance(src, current) != inheritance.YES
    ):
        return inheritance.UNDECIDED
    else:
        with sequential_reads():
            top = await _trunk_standing(get_client(), trunk)
    if top is None or access[0] != top[0] or inheritance.stricter(access[1], top[1]):
        return inheritance.UNDECIDED
    return inheritance.YES


async def _empty_tracker_links(org: str, namespace: str, *, detail: str) -> None:
    """Empty the link rows that hold a value and drop the name from this process's
    snapshot; an absent row stays absent, since an empty `qa_binding` reads as cleared."""
    from server.code.store.index import CodeRepo
    from server.tracker.app import binding

    repo = CodeRepo()
    with own_write_reads():  # a link written a moment ago on another replica counts
        for key in (binding.BRANCH_OF_KEY, binding.OVERRIDE_KEY):
            if await repo.get_state_or_none(org, namespace, key):
                await repo.set_state(org, namespace, key, "", detail=detail)
    binding.forget_links(org, namespace)


async def _inherit_tracker_links(org: str, source_ns: str, namespace: str) -> None:
    """Follow an operator root (`qa_branch_of`, written last) or copy the source's own
    row; see code-index-architecture.md."""
    from server.code.store.index import CodeRepo
    from server.tracker.app import binding

    repo = CodeRepo()
    try:
        operator = binding.operator_repositories()
        if (org, source_ns) in operator:
            # An operator entry is its own root, whatever row a removed namespace left there.
            root, own = source_ns, None
        else:
            # Read-your-writes: a link the source's maintainer cleared a moment ago must
            # not be copied from a lagging replica.
            with own_write_reads():
                root = await repo.get_state(org, source_ns, binding.BRANCH_OF_KEY) or source_ns
                # As it is, "" included: a source branch whose maintainer cleared it must
                # not hand its own branch back to the root's links.
                own = await repo.get_state_or_none(org, source_ns, binding.OVERRIDE_KEY)
        if own is not None:
            await repo.set_state(
                org,
                namespace,
                binding.OVERRIDE_KEY,
                binding.encode_binding(binding.parse_binding(own)),
                detail=f"tracker links of {source_ns}",
            )
        # Only an operator root: a self-service root's branch would start reading the map
        # if the operator later configured the root's name.
        if (org, root) in operator:
            await repo.set_state(
                org, namespace, binding.BRANCH_OF_KEY, root, detail=f"branch of {root}"
            )
    except Exception as e:  # noqa: BLE001 — the branch is registered; its links can be set by hand
        logger.warning(
            "code.repo.add_branch: tracker links of %s/%s not fully written: %s", org, namespace, e
        )
        return
    await binding.refresh_overrides(force=True)


# ---------------------------------------------------------------------------
# A maintainer sets a repository's access and its knowledge source
# ---------------------------------------------------------------------------

_CLASSIFICATIONS = ("standard", "restricted")
_JOIN_POLICIES = ("open", "approval", "closed")
# The most live grants a branch's inheritance preview reads on the trunk or the branch;
# past it the preview is refused rather than read whole.
# not a setting: it bounds one request's read, and a refusal names the way round it
_PREVIEW_MAX_GRANTS = 10_000


async def _directory_row(ch: Any, org: str, namespace: str) -> dict[str, Any] | None:
    """The directory row of (org, namespace), a decision statement: a registration, a
    branch add, an access change and a retirement decide by it, and a short answer would
    register or leave a namespace wider than its row says. The consistency is the
    caller's: one that decides access reads it in order, under its claims or its own
    `sequential_reads()`."""
    from server.core.ch import decision_reads
    from server.identity.app.registration import namespace_row

    with decision_reads():
        return await namespace_row(org, namespace, ch=ch)


async def _rows(ch: Any, cfg: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None] | None:
    """`cfg`'s directory row and its live registry row (`reg.live_row`), read in that
    order under the caller's claims or the caller's `sequential_reads()`, as `_standing`
    takes them; None for an entry removed since this process listed it, which
    `reg.live_row` refuses as NOT_A_REPO."""
    row = await _directory_row(ch, cfg.org, cfg.namespace)
    try:
        return row, await reg.live_row(cfg, ch)
    except ValidationError as e:
        if e.extra.get("code") != "NOT_A_REPO":
            raise
        return None


def _require_confirm(namespace: str, confirm: str) -> None:
    """Widening restricted → standard needs `confirm` = namespace."""
    if confirm.strip() != namespace:
        raise ValidationError(
            f"opening a restricted repository: type the namespace ({namespace}) in `confirm`",
            code="CONFIRM_REQUIRED",
        )


async def _require_widening(org: str, namespace: str, confirm: str, subject: str, ch: Any) -> None:
    """Widening a restricted branch, under the call's claims: `confirm` = namespace, and
    an admin grant of the caller's own there. A copy the next sync revokes, or one revoked
    since the gate passed, must not widen the branch and keep itself."""
    from server.code.app.index import maintainers

    _require_confirm(namespace, confirm)
    if current_auth() is None:
        return  # auth off: no principal to hold a grant
    if not await maintainers.holds_own_admin(ch, org, namespace, subject):
        raise AuthInsufficientError(
            f"{quoted_name(namespace)} is restricted and you hold no admin grant of "
            "your own there "
            "(a copy that does not come from one of the repository's operator entries does "
            "not count); ask one of its admins"
        )


async def _write_directory_access(
    ch: Any, cfg: Any, row: dict[str, Any], changes: dict[str, Any]
) -> None:
    """Write `changes` onto the repository's directory row `row` (under Postgres, onto
    the head row as it stands under its lock)."""
    await namespace_rows.write(
        cfg.org,
        [{**row, **changes}],
        edit=lambda held: held and {**held, **changes},
        ch=ch,
    )


def _requested(input: Any) -> tuple[str | None, str | None]:
    """The classification and join policy `input` sets, lower-cased (None keeps the
    current one), after the checks that need no read. Inheritance and the audience grants
    are each changed in a call of their own, so one call answers at most one dry run."""
    sets_access = input.classification is not None or input.join_policy is not None
    sets_audience = input.audience_grants is not None
    if input.inherits_trunk_access is None and not sets_access and not sets_audience:
        raise ValidationError(
            "send classification, join_policy, inherits_trunk_access or audience_grants",
            reason="nothing_to_change",
        )
    if input.inherits_trunk_access is not None and (sets_access or sets_audience):
        raise ValidationError(
            "change inherits_trunk_access in its own call, apart from the access change "
            "and the audience grants",
            reason="inherit_alone",
        )
    if sets_audience and sets_access:
        raise ValidationError(
            "change audience_grants in their own call, apart from the access change",
            reason="audience_alone",
        )
    if input.dry_run and input.inherits_trunk_access is not True and not sets_audience:
        raise ValidationError(
            "dry_run previews turning inherits_trunk_access on, or an audience grants "
            "change, and nothing else",
            reason="nothing_to_preview",
        )
    cls = None if input.classification is None else input.classification.strip().lower()
    pol = None if input.join_policy is None else input.join_policy.strip().lower()
    if cls is not None and cls not in _CLASSIFICATIONS:
        raise ValidationError(
            f"classification must be one of {_CLASSIFICATIONS}", code="BAD_CLASSIFICATION"
        )
    if pol is not None and pol not in _JOIN_POLICIES:
        raise ValidationError(
            f"join_policy must be one of {_JOIN_POLICIES}", code="BAD_JOIN_POLICY"
        )
    return cls, pol


def _require_not_restricted_open(cls: str, pol: str) -> None:
    if cls == "restricted" and pol == "open":
        raise ValidationError(
            "code.repo.set_access never sets a restricted repository open — "
            "choose approval or closed",
            code="RESTRICTED_NOT_OPEN",
        )


def _registered_access(cfg: Any, current: dict[str, Any] | None) -> tuple[str, str]:
    """`cfg`'s classification and join policy by its live registry row `current`, as a
    registry read builds an entry from it (`reg.row_to_config`), and `closed` where the
    row stores that, which an entry does not keep. `cfg` is this process's copy of an
    older read, so it counts only for an operator entry with no registry row, whose
    configuration then stands: its classification, and `open` where it is public, else
    `approval`."""
    if current is None:
        return str(cfg.classification), "open" if cfg.public else "approval"
    registered = str(current.get("classification") or "")
    unset = "approval" if registered == "restricted" else "open"
    joined = str(current.get("join_policy") or unset)
    return registered, joined if joined in _JOIN_POLICIES else "approval"


def _standing(
    cfg: Any, row: dict[str, Any] | None, current: dict[str, Any] | None
) -> tuple[str, str]:
    """`cfg`'s classification and join policy as they stand, by its rows: restricted where
    its directory row `row` or its live registry row `current` says so
    (`_registered_access`). The join policy is the directory row's effective one, and the
    registry row's with no directory row."""
    from server.identity.domain.join_policy import effective_join_policy

    registered, joined = _registered_access(cfg, current)
    restricted = "restricted" in ((row or {}).get("classification"), registered)
    policy = effective_join_policy(row) if row else joined
    return ("restricted" if restricted else "standard"), policy


def _kept_join(cfg: Any, stands: tuple[str, str], current: dict[str, Any] | None) -> str:
    """The join policy a change of the value stores in `cfg`'s registry row: the stricter
    of the one the branch stands with (`stands`) and the one its registry row `current`
    holds (`_registered_access`), so the write loosens neither row; and `approval` where
    that is `open` on a restricted branch, which no row is registered with."""
    held = _registered_access(cfg, current)[1]
    policy = held if inheritance.stricter(held, stands[1]) else stands[1]
    return "approval" if stands[0] == "restricted" and policy == "open" else policy


def _stored_access(
    row: dict[str, Any] | None, current: dict[str, Any] | None
) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    """The access a namespace's two rows store, as a trunk call compares it under its
    claims: the classification and effective join policy of its directory row `row`, and
    the classification and join policy of its registry row `current`; None for a row the
    namespace has none of."""
    from server.identity.domain.join_policy import effective_join_policy

    return (
        None if row is None else (str(row.get("classification") or ""), effective_join_policy(row)),
        None
        if current is None
        else (str(current.get("classification") or ""), str(current.get("join_policy") or "")),
    )


def _classification_unread() -> BackendUnavailableError:
    return BackendUnavailableError("the repository's classification could not be read; retry")


async def _snapshot(org: str) -> None:
    """The org's classification snapshot, read when it lapsed, for the branch rules."""
    from server.identity.app import namespace_classification as nc

    try:
        await nc.restricted_set(org)
    except ClassificationUnavailable as e:
        raise _classification_unread() from e


@pg_registry.landing()
async def handle_code_repo_set_access(input: Any) -> Any:
    """The repository's maintainer (the transport's ADMIN gate
    on the namespace) sets its classification and join policy, or whether a branch takes
    its trunk's readers (`_set_inheritance`). The decision
    lands as a registry row that wins over the deployment's entry
    (`repos._with_registry`) and as a new version of the directory row, so
    both authorization inputs agree; this process enforces at once (a restriction
    joins the classification snapshot, a widening drops it), and every other
    process re-reads the row
    within `code_repos_refresh_seconds`. Widening restricted → standard
    needs `confirm` = namespace; this op never sets a restricted index `open`. The change
    then syncs the repository's maintainers, quietly: a restriction's failed sync is
    finished by the ingest pass, a widening's by the next sync of the repository. A call
    on a trunk applies the same access to every branch that takes its readers
    (`_set_trunk_access`); one on a branch that sets it apart from its trunk stops it
    taking them. `audience_grants` is set in a call of its own (`_set_audience`), which
    changes nothing else of the access."""
    require_code_intel()
    from server.code.domain.index.repos import repo_for_namespace
    from server.identity.app.directory import branch_trunk

    _require_same_org(input.org)
    cls, pol = _requested(input)
    # A failed read keeps the old snapshot, which can name another trunk for the entry.
    if not await reg.read_registry():
        raise GrantBusyError("the self-service registry cannot be read; retry shortly")
    cfg: Any = repo_for_namespace(input.org, input.namespace)
    if cfg is None:
        raise ValidationError(f"{input.namespace} is not a repository index", code="NOT_A_REPO")
    trunk = branch_trunk(cfg.org, cfg.namespace)
    if input.inherits_trunk_access is not None:
        return await _set_inheritance(input, cfg, trunk)
    if input.audience_grants is not None:
        return await _set_audience(input, cfg)
    if trunk is None:
        return await _set_trunk_access(input, cfg, cls, pol)
    out = await _write_access(input, cfg, cls, pol, opened=False, trunk=trunk)
    await _settle([cfg])
    return out


@dataclass(frozen=True)
class _TrunkRead:
    """A trunk access change's read of its trunk, which each of its writes holds to under
    that write's claims (`_hold_to`), and the access the call writes to the trunk."""

    trunk: Any
    # The trunk's classification and join policy (`_standing`): they fill what the call
    # omits, and a branch is written only where the call reaches it by them (`_reaches`).
    access: tuple[str, str]
    # The trunk's directory row and registry row as the next write expects to find them
    # (`_stored_access`): as read before the trunk's own write, as that write left them
    # after.
    stored: tuple[tuple[str, str] | None, tuple[str, str] | None]
    # The trunk's branches the call found, those that take its readers and those that
    # keep their own: the trunk is written only while it has no other.
    listed: frozenset[str]
    # The access the call writes to the trunk, and whether that narrows it. A narrowing
    # writes the trunk only while no branch it reaches stands with another access than the
    # one it writes there (`_require_branches_narrowed`).
    writes: tuple[str, str]
    narrows: bool


class _LeftAlone(Exception):
    """A branch of a trunk call that the call does not reach by its rows once its claims
    are held (`_reaches`), or that was removed since the call found it: the call leaves
    it as it is."""


class _TrunkChanged(Exception):
    """The trunk's directory row or registry row is not as a trunk call expects it,
    whichever of the call's writes found it: the call is refused (`_set_trunk_access`)."""


def _branches_changed(trunk: str) -> GrantBusyError:
    """What a trunk call answers where `trunk`'s branches are not as the call found or
    left them. It names no branch. Sent again, the call finds them as they are."""
    return GrantBusyError(
        f"the branches of {quoted_name(trunk)} changed while this call ran; send it again"
    )


def _branch_entries(trunk: Any, namespaces: Iterable[str]) -> list[Any]:
    """The entries of `trunk`'s branches `namespaces` as this process lists them. The
    caller awaits nothing between listing the namespaces and this: another task's registry
    read can replace this process's snapshot at any await, and a namespace listed from one
    snapshot may not resolve in the next. One that does not resolve refuses the call
    (`_branches_changed`): passed over, that branch would be left as it is."""
    from server.code.domain.index.repos import repo_for_namespace

    entries = [repo_for_namespace(trunk.org, ns) for ns in namespaces]
    if None in entries:
        raise _branches_changed(trunk.namespace)
    return entries


async def _set_trunk_access(
    input: Any, cfg: Any, cls: str | None, pol: str | None
) -> CodeRepoSetAccessOutput:
    """A trunk's access, and the same access on every branch that takes its readers. A
    restriction also restricts each branch that is set to take them and stands with the
    trunk's classification under a stricter join rule, which that branch keeps
    (`_reaches`). No other branch is written (docs/architecture/branch-inheritance.md,
    "A trunk's access change"). The trunk's access is read here, before any claim, from
    its two rows (`_standing`): it fills what the call omits and decides the order. A
    widening writes the trunk first and then the branches the classification snapshot
    says take its readers. A narrowing writes the branches first, trying every branch of
    the trunk, and the trunk last. So a call cut short leaves a branch narrower than its
    trunk, never wider. Every write holds the trunk's account claim, a branch's with the
    branch's own, and holds to this read under it (`_hold_to`): the trunk's two rows are
    as the call expects them, else the call is refused (`GrantBusyError`); a branch is
    one the call reaches by its own rows, else it is left as it is; and the trunk has no
    branch the call did not find, nor, for a narrowing, one the call reaches that stands
    with another access than the one it writes there. The answer names the branches
    written and those left that `code.repos` lists to the caller; no refusal names a
    branch (`_write_branches`); the audit row of a call that succeeds names every branch
    it wrote (`repo_set_access_audit_subject`)."""
    from server.code.app.repos import listed
    from server.core.ch import get_client
    from server.identity.app.directory import trunk_branches

    try:
        taking, keeping = await trunk_branches(cfg.org, cfg.namespace)
    except ClassificationUnavailable as e:
        raise _classification_unread() from e
    # Nothing is awaited between the listing and this (`_branch_entries`).
    found = (*taking, *keeping)
    entries = dict(zip(found, _branch_entries(cfg, found), strict=True))
    ch = get_client()
    with sequential_reads():
        row = await _directory_row(ch, cfg.org, cfg.namespace)
    current = await reg.live_row(cfg, ch)  # read in order; NOT_A_REPO for a trunk removed
    access = _standing(cfg, row, current)
    was_class, was_policy = access
    cls, pol = cls or was_class, pol or was_policy
    _require_not_restricted_open(cls, pol)
    # The classification decides the order, then the join policy: an opening writes the
    # trunk first, whose own checks then refuse before any branch, and a restriction
    # writes the branches first whatever its join policy.
    opening = was_class == "restricted" and cls == "standard"
    if opening:
        _require_confirm(cfg.namespace, input.confirm)  # before any claim, by the rows
    widening = opening or (cls == was_class and inheritance.stricter(was_policy, pol))
    read = _TrunkRead(
        cfg, access, _stored_access(row, current), frozenset(entries), (cls, pol), not widening
    )
    # A narrowing leaves no branch to the snapshot: each is decided under its claims.
    branches = [entries[ns] for ns in (taking if widening else found)]
    before, after = ([], branches) if widening else (branches, [])
    try:
        first = await _write_branches(input, before, read, opened=False)
        out = await _write_access(input, cfg, cls, pol, opened=False, trunk_read=read)
        # The trunk's write leaves its registry row with this access, and its directory
        # row where it wrote one.
        left = ((cls, pol) if out.directory_updated else None, (cls, pol))
        written = replace(read, stored=left)
        last = await _write_branches(input, after, written, opened=opening)
    except _TrunkChanged:
        raise GrantBusyError(
            f"the access of {quoted_name(cfg.namespace)} changed while this call ran; send it again"
        ) from None
    await _settle([*first, cfg, *last])
    applied = [b.namespace for b in (*first, *last)]
    request_work.note_audit(applied_to=applied)
    kept = [ns for ns in (*keeping, *taking) if ns not in applied]
    shown = await listed(current_auth(), cfg.org, [*applied, *kept])
    return out.model_copy(
        update={
            "applied_to": [ns for ns in applied if ns in shown],
            "left_unchanged": [ns for ns in kept if ns in shown],
        }
    )


async def _write_branches(
    input: Any, branches: Sequence[Any], read: _TrunkRead, *, opened: bool
) -> list[Any]:
    """`branches` written in turn as the trunk call `read`'s, but those `_LeftAlone`. What
    a claim raises for a branch's write (`_of_a_claim`), which holds the trunk's account
    claim and the branch's, names the namespace it guards, and `code.repos` may hide the
    branch from the caller. The call refuses instead in the words of `_for_the_trunk`,
    with nothing of the claim's refusal chained to it."""
    written: list[Any] = []
    for branch in branches:
        try:
            await _write_access(input, branch, *read.writes, opened=opened, trunk_read=read)
        except _LeftAlone:
            continue
        except (GrantBusyError, BackendUnavailableError) as e:
            if not _of_a_claim(e):
                raise
            raise _for_the_trunk(e, read.trunk.namespace) from None
        written.append(branch)
    return written


def _of_a_claim(e: LoomServerError) -> bool:
    """Whether a claim raised `e` for what it guards (`grant_claims`): its wait, a claim
    that could not be taken, or the bound of the change under it."""
    return isinstance(e, GrantBusyError) or e.extra.get("operation") == "grant_change"


def _for_the_trunk(e: LoomServerError, trunk: str) -> LoomServerError:
    """What a claim raised for the write of a branch of `trunk` (`_of_a_claim`), with its
    kind and its marks and one text that names the trunk alone, the same for every
    branch. A busy claim stays a `GrantBusyError` with its retry hint: the branch was not
    changed. A claim that could not be taken, and a change that ran out of its bound,
    stay a `BackendUnavailableError` of `grant_change` with the hint and
    `outcome_unknown`: a change cut at a write may be in force."""
    text = (
        f"a branch of {quoted_name(trunk)} could not be claimed or changed in time; send it again"
    )
    refused = (
        GrantBusyError(text) if isinstance(e, GrantBusyError) else BackendUnavailableError(text)
    )
    refused.extra = dict(e.extra)
    return refused


def _access_claims(cfg: Any, trunk: Any) -> AbstractAsyncContextManager[None]:
    """The account claims a change of `cfg`'s access holds: its own, which every writer
    of its directory row and an add hold, and for a branch its trunk `trunk`'s with it.
    The two are taken by name within one wait (`accounts_change`), as each holder of
    several account claims takes them, so no two wait on each other. Every write of a
    trunk call holds the trunk's claim, so what a branch's change reads of its trunk
    stands until its own write, and no write of the trunk lands between the two."""
    if trunk is None or trunk.namespace == cfg.namespace:
        return account_change(cfg.org, cfg.namespace)
    return accounts_change(cfg.org, [trunk.namespace, cfg.namespace])


def _follows(
    read: _TrunkRead, cfg: Any, stands: tuple[str, str], current: dict[str, Any] | None
) -> bool:
    """Whether the branch `cfg`, with the access `stands` (`_standing`) and the value its
    registry row `current` holds, takes the trunk's readers as the trunk call `read` read
    them."""
    branch = inheritance.BranchAccess(
        field=inheritance.field_of(_held_inheritance(cfg, current)),
        classification=stands[0],
        join_policy=stands[1],
        configured=cfg.source == "config",
    )
    return inheritance.inherits(branch, inheritance.BranchAccess(None, *read.access, False))


def _reaches(
    read: _TrunkRead, cfg: Any, stands: tuple[str, str], current: dict[str, Any] | None
) -> tuple[str, str] | None:
    """The access the trunk call `read` writes to the trunk's branch `cfg`, which stands
    with the access `stands` (`_standing`) and holds the value of its registry row
    `current`; None for a branch the call leaves as it is. A branch that takes the
    trunk's readers as the call read them (`_follows`) gets the access the call writes to
    the trunk. A restriction also reaches a branch that holds the value yes and the
    trunk's classification as the call read it under a stricter join rule, as a
    tightening of the trunk's rule leaves one when it stops before the trunk's write:
    left standard, it would be set to take the readers of a restricted trunk. It is
    restricted, and keeps its own rule where that is stricter than the one written. An
    operator entry that sets no value holds no under a stricter rule
    (`inheritance.decided_value`)."""
    if _follows(read, cfg, stands, current):
        return read.writes
    restricts = (read.access[0], read.writes[0]) == ("standard", "restricted")
    held = _held_inheritance(cfg, current)
    if restricts and stands[0] == read.access[0] and held == inheritance.YES:
        own, written = stands[1], read.writes[1]
        return "restricted", own if inheritance.stricter(own, written) else written
    return None


async def _hold_to(
    read: _TrunkRead,
    ch: Any,
    cfg: Any,
    row: dict[str, Any] | None,
    current: dict[str, Any] | None,
) -> tuple[str, str]:
    """Under the claims of a write of the trunk call `read`, the trunk's account claim
    among them, that the write still holds to what the call read; answers the access it
    writes. The trunk's directory row and registry row must store the access the call
    expects (`row` and `current` on the trunk itself, else read here, in order), else
    `_TrunkChanged`: what the call filled in from them, and its order, are stale. The
    trunk must have no branch the call did not list (`_require_branches_listed`) and,
    where the call narrows it, none the call reaches that stands with another access
    than the one it writes there (`_require_branches_narrowed`). A branch, as it stands
    by its `row` and its registry row `current` (`_standing`), must be one the call
    reaches (`_reaches`), else `_LeftAlone`: one turned off or set apart keeps its own
    access, and the trunk's confirm never opens it."""
    top = read.trunk
    on_trunk = top.namespace == cfg.namespace
    if on_trunk:
        stored = _stored_access(row, current)
    else:
        # NOT_A_REPO for a trunk removed since the call read it, which names the trunk.
        stored = _stored_access(
            await _directory_row(ch, top.org, top.namespace), await reg.live_row(top, ch)
        )
    if stored != read.stored:
        raise _TrunkChanged
    if not on_trunk:
        reached = _reaches(read, cfg, _standing(cfg, row, current), current)
        if reached is None:
            raise _LeftAlone
        return reached
    branches = await _require_branches_listed(read, ch)
    if read.narrows:
        await _require_branches_narrowed(read, ch, branches)
    return read.writes


async def _require_branches_listed(read: _TrunkRead, ch: Any) -> list[Any]:
    """Under the trunk's claims, that the trunk has no branch the call `read` did not
    list, by the registry as it reads there, else GrantBusyError: the call wrote no such
    branch, and sent again it lists it. A branch is registered under the account claim of
    the entry it is added from. So this read holds each branch registered from the trunk,
    or from a branch this call wrote before the trunk, with the access that entry held
    before this call's write; one registered after that write is no wider than the access
    written. Answers the trunk's branches as that read lists them."""
    from server.identity.app.directory import branches_of

    top = read.trunk
    # A failed read keeps the old snapshot, which can miss a branch registered since.
    if not await reg.read_registry(ch):
        raise GrantBusyError("the self-service registry cannot be read; retry shortly")
    # Listed and resolved with no I/O after the read: another task's read may replace
    # the snapshot.
    found = branches_of(top.org, top.namespace)
    if not read.listed.issuperset(found):
        raise _branches_changed(top.namespace)
    return _branch_entries(top, sorted(found))


async def _require_branches_narrowed(read: _TrunkRead, ch: Any, branches: Sequence[Any]) -> None:
    """Under the trunk's claims, before the narrowing `read` writes the trunk: none of
    `branches` is one the call reaches (`_reaches`) that stands with another access than
    the one the call writes there, by its two rows read here in order, else
    GrantBusyError with the trunk not written. Every write that opens a branch, or has
    it take its trunk's readers, holds the trunk's account claim, but two that hold the
    branch's alone: `namespace.register`, and the registrar (`registry.ensure_registered`),
    which brings a directory row to a registry row newer than it, or with no registry
    row to the operator's entry. So one that landed since this call tried the branch is
    in these rows, none but those two lands before the trunk's write, and sent again the
    call narrows that branch. The registrar follows no registry row to undo a write of
    this call: the call writes a directory row before its registry row, so that row is
    older than the directory row or holds the narrowed access, and a change of the value
    writes it no wider than either row holds (`_write_inheritance`). With no
    registry row it sets a join rule back to open: an operator's public entry whose
    tightening stopped before its first registry row."""
    for branch in branches:
        rows = await _rows(ch, branch)
        if rows is None:
            continue  # removed since the registry read: no access is left to narrow
        stands = _standing(branch, *rows)
        if _reaches(read, branch, stands, rows[1]) not in (None, stands):
            raise _branches_changed(read.trunk.namespace)


async def _write_access(
    input: Any,
    cfg: Any,
    cls: str | None,
    pol: str | None,
    *,
    opened: bool,
    trunk: Any = None,
    trunk_read: _TrunkRead | None = None,
) -> CodeRepoSetAccessOutput:
    """Write `cls` and `pol` (None: as they stand) as `cfg`'s access under its claims
    (`_access_claims`), and this process's classification snapshot and mirror with it;
    `_settle` follows. `opened`: the trunk call this write follows checked the opening on
    the trunk, which a branch that takes the trunk's readers follows. `trunk`: the trunk
    of a branch addressed by name. A change that classifies that branch otherwise than
    its trunk, or gives it a stricter join policy, also stops it taking the trunk's
    readers, in the same row: taking them again is a call of its own. `trunk_read`: the
    trunk call this write is one of, whose read it holds to under its claims and which
    says what it writes (`_hold_to`). A branch of that call is asked for no confirm: the
    confirm is the trunk's, and a branch this write would open is left under its claims.
    One removed since the call found it is left too (`_LeftAlone`). The rows are written
    to their end within the claims (`_to_its_end`)."""
    from server.code.app.index import maintainers
    from server.core.ch import get_client
    from server.identity.app import namespace_classification as nc

    top = trunk if trunk_read is None else trunk_read.trunk
    of_trunk_call = trunk_read is not None and top.namespace != cfg.namespace
    if trunk_read is None and str(cfg.classification) == "restricted" and cls == "standard":
        # Before any claim, by this process's copy of the entry, which only asks sooner:
        # the rows under the claims decide. A trunk call asked by the trunk's rows.
        _require_confirm(cfg.namespace, input.confirm)
    ch = get_client()
    subject, _org = current_caller()
    turned_off = False
    # The account claims, then the admins claims a maintainer sync's copies hold, so a
    # copy lands before this change reads the classification or after its write;
    # `_settle` syncs once they are released.
    async with (
        _access_claims(cfg, top),
        admins_change(cfg.org, maintainers.repo_claim_key(str(cfg.repo))),
        admins_change(cfg.org, cfg.namespace),
    ):
        row = await _directory_row(ch, cfg.org, cfg.namespace)
        try:
            # A removed branch is refused before either row is written.
            current = await reg.live_row(cfg, ch)
        except ValidationError as e:
            # Removed since the trunk call found it: nothing to write.
            if of_trunk_call and e.extra.get("code") == "NOT_A_REPO":
                raise _LeftAlone from None
            raise
        if trunk_read is not None:
            cls, pol = await _hold_to(trunk_read, ch, cfg, row, current)
        was_class, was_policy = _standing(cfg, row, current)
        cls, pol = cls or was_class, pol or was_policy
        _require_not_restricted_open(cls, pol)
        # Never a branch of a trunk call: `_hold_to` left one this write would open.
        if was_class == "restricted" and cls == "standard" and not opened:
            await _require_widening(cfg.org, cfg.namespace, input.confirm, subject, ch)
        if trunk is not None and _held_inheritance(cfg, current) == inheritance.YES:
            turned_off = await _sets_apart(ch, trunk, cls, pol)
        directory_updated = await _to_its_end(
            _store_access(
                ch,
                cfg,
                row,
                current,
                (cls, pol),
                drops_public="restricted" in (was_class, cls),
                created_by=subject or "maintainer",
                turned_off=turned_off,
            ),
            cfg,
        )
    if cls == "restricted":
        # Joins this process's snapshot at once, with its join policy; a reset first
        # would leave it nothing to join, and the next request would wait on a directory
        # read instead.
        nc.note_restricted(cfg.org, cfg.namespace)
        nc.note_code_join(cfg.org, cfg.namespace, pol)
        # This host's mirror at once; every other host's at its next mirror round.
        await asyncio.to_thread(restrict_entry, cfg)
    else:
        nc.reset()  # a widening drops the stale restricted entry
    held = _held_inheritance(cfg, current)
    return CodeRepoSetAccessOutput(
        org=cfg.org,
        namespace=cfg.namespace,
        repo=str(cfg.repo),
        classification=cls,
        join_policy=pol,
        previous_classification=was_class,
        # The directory row's rule as stored, and with no such row the one that stood.
        previous_join_policy=str((row or {}).get("join_policy") or was_policy),
        directory_updated=directory_updated,
        effective_within_s=int(settings.code_repos_refresh_seconds),
        inherits_trunk_access=False if turned_off else inheritance.field_of(held),
        inheritance_turned_off=turned_off,
    )


async def _store_access(
    ch: Any,
    cfg: Any,
    row: dict[str, Any] | None,
    current: dict[str, Any] | None,
    access: tuple[str, str],
    *,
    drops_public: bool,
    created_by: str,
    turned_off: bool,
) -> bool:
    """The rows of a change of `cfg`'s access to `access`, over its directory row `row`
    and its registry row `current` as read under the claims; whether a directory row was
    written. A restricted repository is never served to public. So a change that leaves
    the repository restricted, or opens it (`drops_public`), first drops `public` from
    its stored audience grants, whoever restricted it (a previous build, an operator
    entry, a call cut short): an opening through this op serves `public` again only after
    a new confirmed dry run. Then the directory row, which every replica reads now: a
    restriction cut short after it still stops copies, and the registrar widens no row
    newer than the access row. Then the registry row, with the value off where the
    change sets a branch apart from its trunk (`turned_off`)."""
    cls, pol = access
    if drops_public:
        await repo_audience.drop_public(cfg.org, cfg.namespace)
    directory_updated = False
    if row is None and cfg.source == "registry":
        # Not registered yet: a copy onto it reads the directory row, so the
        # decision is written there now rather than waiting for the ingest pass.
        from server.code.app.index.registry import describe, insert_first_row

        await insert_first_row(
            ch,
            org=cfg.org,
            namespace=cfg.namespace,
            description=describe(cfg.repo, cfg.git_branch),
            restricted=cls == "restricted",
            join_policy=pol,
        )
        directory_updated = True
    elif row is not None:
        changes = {
            "classification": cls,
            "join_policy": pol,
            "visibility": "private",
            "updated_at": datetime.now(UTC).replace(microsecond=0, tzinfo=None),
        }
        await _write_directory_access(ch, cfg, row, changes)
        directory_updated = True
    await reg.upsert_access(
        cfg,
        classification=cls,
        join_policy=pol,
        created_by=created_by,
        current=current,
        inherits_trunk_access=inheritance.NO if turned_off else None,
        ch=ch,
    )
    return directory_updated


async def _to_its_end[T](write: Coroutine[Any, Any, T], cfg: Any) -> T:
    """`write`, the rows of a change of `cfg`'s access or of its value, run to its end
    within the change's claims (`to_its_end_within_claims`), as an add's and a removal's
    are. The change's bound does not cut it. Cut off at the claims' end, or by a stop that
    does not wait for it, it may still land, so the claims are left to expire: no other
    change of the repository's access reads or writes beside a statement that may land.
    A call whose bound ran out while `write` ran is refused once it ended, as a change
    cut off at a write (`outcome_unknown`): its rows may hold the new access."""
    try:
        return await to_its_end_within_claims(write, name=f"code.repo.set_access {cfg.namespace}")
    except asyncio.CancelledError as e:
        mark_write_in_flight(e)
        raise


async def _settle(cfgs: Sequence[Any]) -> None:
    """After an access change's writes, once for all of them: the registry snapshot, which
    the syncs read, then each changed namespace's maintainers, quietly: a restriction's
    failed sync is finished by the ingest pass, a widening's by the next sync of the
    repository."""
    from server.code.app.index import maintainers
    from server.core.ch import get_client

    ch = get_client()
    with sequential_reads():  # the syncs below read this snapshot
        await reg.refresh_db_repos(force=True, ch=ch)
    for cfg in cfgs:
        await maintainers.sync_quietly(cfg.org, cfg.namespace, ch=ch)


def _held_inheritance(cfg: Any, current: dict[str, Any] | None) -> int:
    """`cfg`'s inheritance value as it applies: its registry row's `current` where decided,
    else its operator entry's (undecided where it sets none)."""
    held = int((current or {}).get("inherits_trunk_access", inheritance.UNDECIDED))
    if held != inheritance.UNDECIDED or cfg.inherits_trunk_access is None:
        return held
    return int(cfg.inherits_trunk_access)


async def _trunk_standing(ch: Any, trunk: Any) -> tuple[str, str] | None:
    """`trunk`'s classification and join policy as they stand by its two rows
    (`_standing`), read in order: under its account claim for a change of a branch's
    access or value, which holds it, and as the rows read at that moment for a branch
    add, which holds its entry's claim alone. None for a trunk removed since this
    process listed it."""
    rows = await _rows(ch, trunk)
    return None if rows is None else _standing(trunk, *rows)


async def _sets_apart(ch: Any, trunk: Any, cls: str, pol: str) -> bool:
    """Whether `cls` and `pol` set a branch apart from `trunk`: classified otherwise, or a
    stricter join policy than the trunk's, as the trunk stands under its account claim
    (`_trunk_standing`), which the branch's change holds. A trunk removed since has no
    readers for the branch to take: nothing is set apart."""
    top = await _trunk_standing(ch, trunk)
    return top is not None and (cls != top[0] or inheritance.stricter(pol, top[1]))


def _not_a_branch(cfg: Any) -> ValidationError:
    return ValidationError(
        f"{quoted_name(cfg.namespace)} is not a branch of its repository's trunk: only "
        "such a branch takes the trunk's readers",
        reason="inherit_not_allowed",
        why="trunk",
    )


async def _set_inheritance(input: Any, cfg: Any, trunk: Any) -> CodeRepoSetAccessOutput:
    """Whether the branch `cfg` takes its trunk's readers. False is its admin's (the
    transport's ADMIN gate). True needs the branch classified as its trunk is with a join
    policy no stricter, and is a widening: on a standard repository the branch admin
    sets it, on a restricted one an org admin with an admin grant of their own on the
    branch, who confirms the `preview_sha256` of a dry run. The classification snapshot
    refuses here, before any claim, and says whether a preview is owed; the write decides
    again by both entries' rows under their account claims (`_write_inheritance`). A
    value already stored writes nothing. The journal records a restrictive change before
    the write and a widening after it (`upsert_access`). The answer carries the branch's
    access as the call read it, which it leaves as it stands."""
    from server.identity.app import namespace_classification as nc

    if trunk is None:
        raise _not_a_branch(cfg)
    if not input.inherits_trunk_access:
        # Off narrows whatever the branch's access is: it reads no classification snapshot.
        return await _write_inheritance(cfg, False)
    await _snapshot(cfg.org)
    access = _require_inheritable(cfg, trunk, nc.branch_access(cfg), nc.branch_access(trunk))
    if access[0] != "restricted":
        if input.dry_run:
            raise ValidationError(
                f"{quoted_name(cfg.namespace)} is a standard repository's branch: it takes "
                "its trunk's readers without a preview",
                reason="nothing_to_preview",
            )
    elif input.dry_run or not input.preview_sha256:
        return await _preview_answer(cfg, trunk, access)
    return await _write_inheritance(cfg, True, trunk=trunk, sent=input.preview_sha256)


async def _preview_answer(cfg: Any, trunk: Any, access: tuple[str, str]) -> CodeRepoSetAccessOutput:
    """What a restricted branch's call to take `trunk`'s readers answers with no
    confirmed preview: the preview, once the caller may turn them on. Nothing is
    written."""
    await _require_inheritance_widening(cfg.org, cfg.namespace)
    shown = await _inheritance_preview(cfg, trunk, access)
    return _inheritance_answer(cfg, access, field=cfg.inherits_trunk_access, preview=shown)


async def _write_inheritance(
    cfg: Any, want: bool, *, trunk: Any = None, sent: str = ""
) -> CodeRepoSetAccessOutput:
    """`want` as the branch `cfg`'s value, written under the account claim every writer
    of the whole registry row holds. Turning it on (`trunk`) holds the trunk's account
    claim with it (`_access_claims`) and decides under both, by the two entries' rows
    (`_inheritable`): no write of the trunk lands between that read and this write, so
    the branch takes no readers the trunk no longer has. A restricted branch is written
    once its preview, taken again there, is the one confirmed (`sent`), and with none
    sent the preview is answered. The registry row is written with the value, to the
    write's end within the claims (`_to_its_end`), and the branch's access as it stands
    by its two rows (`_standing`) is answered. The row is then the newer of the two,
    which the registrar brings the directory row to, so it is written restricted where
    either row is, under the stricter of the two rows' join rules (`_kept_join`): the
    write loosens neither row."""
    from server.core.ch import get_client

    value = inheritance.YES if want else inheritance.NO
    ch = get_client()
    subject, _org = current_caller()
    preview = None
    async with _access_claims(cfg, trunk):
        current = await reg.live_row(cfg, ch)
        access = _standing(cfg, await _directory_row(ch, cfg.org, cfg.namespace), current)
        if trunk is not None:
            await _inheritable(ch, cfg, trunk, access)
            if access[0] == "restricted" and not sent:
                return await _preview_answer(cfg, trunk, access)
            if access[0] == "restricted":
                preview = await _confirmed_preview(cfg, trunk, access, sent)
        written = _held_inheritance(cfg, current) != value
        if written:
            await _to_its_end(
                reg.upsert_access(
                    cfg,
                    classification=access[0],
                    join_policy=_kept_join(cfg, access, current),
                    created_by=subject or "maintainer",
                    current=current,
                    inherits_trunk_access=value,
                    ch=ch,
                ),
                cfg,
            )
    if written:
        with sequential_reads():
            await reg.refresh_db_repos(force=True, ch=ch)
    return _inheritance_answer(cfg, access, field=want, preview=preview)


async def _inheritable(ch: Any, cfg: Any, trunk: Any, stands: tuple[str, str]) -> None:
    """Under the account claims of the branch `cfg` and its `trunk`: that the branch,
    with the access `stands` it holds by its rows (`_standing`), may take the trunk's
    readers by the trunk's rows read there (`_require_inheritable`)."""
    top = await _trunk_standing(ch, trunk)
    if top is None:
        raise _not_a_branch(cfg)
    _require_inheritable(
        cfg,
        trunk,
        inheritance.BranchAccess(None, *stands, False),
        inheritance.BranchAccess(None, *top, False),
    )


async def _confirmed_preview(
    cfg: Any, trunk: Any, access: tuple[str, str], sent: str
) -> InheritancePreview:
    """A restricted widening's confirm: the caller's check and the preview again, refused
    unless `sent` is the new preview's hash."""
    await _require_inheritance_widening(cfg.org, cfg.namespace)
    preview = await _inheritance_preview(cfg, trunk, access)
    if not hmac.compare_digest(sent, preview.preview_sha256):
        raise PreconditionFailedError(
            "the trunk's readers changed since the preview; preview again and "
            "confirm the new preview_sha256",
            reason="preview_changed",
        )
    return preview


def _require_inheritable(cfg: Any, trunk: Any, branch: Any, top: Any) -> tuple[str, str]:
    """Refuse true for a branch the gate would not read through its trunk anyway; else
    the branch's classification and join policy, as the snapshot read them."""
    if branch.classification != top.classification:
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} is {branch.classification} and its trunk "
            f"{quoted_name(trunk.namespace)} is {top.classification}: change the branch's "
            "classification first",
            reason="inherit_not_allowed",
            why="classification",
        )
    if branch.join_policy is None or top.join_policy is None:
        raise BackendUnavailableError(
            f"the join policy of {quoted_name(cfg.namespace)} or its trunk could not be read; retry"
        )
    if inheritance.stricter(branch.join_policy, top.join_policy):
        raise ValidationError(
            f"{quoted_name(cfg.namespace)}'s join policy {branch.join_policy} is stricter "
            f"than its trunk's ({top.join_policy}): change the branch's join policy first",
            reason="inherit_not_allowed",
            why="join_policy",
        )
    return branch.classification, branch.join_policy


async def _require_inheritance_widening(org: str, namespace: str) -> None:
    """Turning a restricted branch's trunk readers on (`_inheritance_widening_refusal`)."""
    auth = current_auth()
    if auth is None:
        return  # auth off: no principal to hold a grant
    if (refused := await _inheritance_widening_refusal(auth, org, namespace)) is not None:
        raise refused


async def _inheritance_widening_refusal(
    auth: AuthInfo, org: str, namespace: str, *, hides_answer: bool = True
) -> AuthInsufficientError | None:
    """Why `auth` may not turn on the restricted branch `namespace`'s trunk readers, None
    where it may: an org admin with an admin grant of their own on the branch. A caller the
    restricted gate keeps out at admin is refused in its words, as for a name that does
    not exist; a platform admin with no grant there is refused as for any restricted
    write. `hides_answer=False` where the refusal decides nothing the caller asked for
    (`authz.restricted_refusal`)."""
    from server.code.app.index import maintainers
    from server.core.ch import get_client

    gate = await authz.restricted_refusal(
        auth, Role.ADMIN, org, namespace, hides_answer=hides_answer
    )
    if gate is not None:
        refused = AuthInsufficientError(str(gate))
        refused.__cause__ = gate
        return refused
    if not await maintainers.holds_own_admin(get_client(), org, namespace, auth.subject):
        return AuthInsufficientError(
            f"turning on the trunk's readers of {quoted_name(namespace)} needs an admin grant "
            "of your own there (a copy that does not come from one of the repository's "
            "operator entries does not count)"
        )
    if not authz.org_wide_admin(auth, org):
        return AuthInsufficientError(
            f"{quoted_name(namespace)} is restricted: an org admin who holds a direct admin "
            "grant on it turns on its trunk's readers"
        )
    return None


async def may_turn_on_inheritance(auth: AuthInfo | None, org: str, namespace: str) -> bool:
    """Whether `_inheritance_widening_refusal` admits `auth` on the restricted branch
    `namespace`, for the listing; a check that cannot run says no. The org admin check,
    which the rule makes too, comes first: it reads nothing."""
    if auth is None:
        return True  # auth off: no principal to hold a grant
    if not authz.org_wide_admin(auth, org):
        return False
    try:
        refused = await _inheritance_widening_refusal(auth, org, namespace, hides_answer=False)
    except LoomServerError:
        return False
    return refused is None


async def _inheritance_preview(cfg: Any, trunk: Any, access: tuple[str, str]) -> InheritancePreview:
    """Who reads the restricted branch `cfg` once it takes `trunk`'s readers: how many
    holders of a live direct grant on the trunk hold none on the branch, and the hash a
    confirm sends back, over the change (the branch's `access` among it) and every live
    grant on the trunk, never a count: ingestion leaves it alone, and any grant change on
    the trunk moves it."""
    from server.identity.domain import widening

    held, own = await asyncio.gather(
        _live_grants(cfg.org, trunk.namespace), _live_grants(cfg.org, cfg.namespace)
    )
    on_branch = {subject.lower() for subject, _ in own}
    holders = {
        subject for subject, _ in held if not subject.startswith(GROUP) and subject != EVERYONE
    }
    change = {
        "op": "code.repo.set_access",
        "org": cfg.org,
        "branch": cfg.namespace,
        "trunk": trunk.namespace,
        "inherits_trunk_access": True,
        "classification": access[0],
        "join_policy": access[1],
    }
    return InheritancePreview(
        trunk=trunk.namespace,
        direct_grant_holders=len({s.lower() for s in holders} - on_branch),
        preview_sha256=widening.decision_hash(change, grants=held),
    )


async def _live_grants(org: str, namespace: str) -> list[tuple[str, str]]:
    """(subject, role) of every live grant on `namespace`, which a preview's hash covers;
    refused past `_PREVIEW_MAX_GRANTS` rather than read whole."""
    from server.identity.app.direct_roles import namespace_grants

    held = await namespace_grants(org, namespace, limit=_PREVIEW_MAX_GRANTS + 1)
    if len(held) > _PREVIEW_MAX_GRANTS:
        raise ValidationError(
            f"{quoted_name(namespace)} has more than {_PREVIEW_MAX_GRANTS} live grants, more "
            "than a preview counts; ask a platform admin",
            reason="preview_too_large",
        )
    return held


async def _set_audience(input: Any, cfg: Any) -> CodeRepoSetAccessOutput:
    """The repository's audience grants (`repo_audience`), under the account claim of
    the namespace every writer of its access holds, read with its classification as it
    stands. Adding `public` answers the dry run unless the call confirms its
    `preview_sha256`; a `dry_run` answers it for any change, with the rows a change of
    `public` would withhold (`repo_audience.withheld`). Nothing else of the access
    changes, and the answer carries it as the call read it. The branches that take the
    trunk's readers read its grants; the others keep their own."""
    from server.code.app.index import maintainers
    from server.core.ch import get_client
    from server.identity.app.directory import trunk_branches

    ch = get_client()
    async with account_change(cfg.org, cfg.namespace):
        row = await _directory_row(ch, cfg.org, cfg.namespace)
        # By its two rows, read under the claim; a branch removed meanwhile is refused.
        access = _standing(cfg, row, await reg.live_row(cfg, ch))
        change = await repo_audience.validate_change(
            cfg,
            input.audience_grants,
            access[0],
            auth=current_auth(),
            holds_own_admin=partial(maintainers.holds_own_admin, ch, cfg.org, cfg.namespace),
        )
        try:
            branches = await trunk_branches(cfg.org, cfg.namespace)
        except ClassificationUnavailable as e:
            raise _classification_unread() from e
        counted = None
        if input.dry_run or change.widens_to_public:
            grants = await _live_grants(cfg.org, cfg.namespace)
            digest = repo_audience.preview_hash(cfg.org, cfg.namespace, change, grants)
            previews = input.dry_run or not input.preview_sha256
            if not previews:
                # a stale hash is refused before anything is counted
                repo_audience.require_confirmed(input.preview_sha256, digest)
            counted = await repo_audience.counts(cfg.org, cfg.namespace, branches[0])
            if previews:
                withheld, cut = await repo_audience.withheld(cfg.org, cfg.namespace, change)
                shown = RepoAudiencePreview(
                    **counted.model_dump(),
                    preview_sha256=digest,
                    withheld=withheld,
                    withheld_truncated=cut,
                )
                return await _audience_answer(
                    cfg, access, change, branches, preview=shown, stored=False
                )
        await repo_audience.apply(cfg, change)
    if change.new != change.old:
        request_work.note_audit(applied_to=list(branches[0]))
    return await _audience_answer(cfg, access, change, branches, applied=counted, stored=True)


async def _audience_answer(
    cfg: Any,
    access: tuple[str, str],
    change: repo_audience.Change,
    branches: tuple[Sequence[str], Sequence[str]],
    *,
    stored: bool,
    preview: RepoAudiencePreview | None = None,
    applied: RepoAudienceCounts | None = None,
) -> CodeRepoSetAccessOutput:
    """An audience grants call's answer: the access as the call read it, which it leaves
    as it stands, and the grants after the call (`stored`) or as they stay (a dry run).
    Of the trunk's `branches` (those that take its readers, those that keep their own)
    `code.repos` lists to the caller, a change names the first in `applied_to`, and every
    answer the others in `left_unchanged`. The counts name the trunk and those of the
    first, and their totals cover every branch that takes its readers."""
    from server.code.app.repos import listed

    classification, join_policy = access
    changed = stored and change.new != change.old
    taking, keeping = branches
    shown = await listed(current_auth(), cfg.org, [*taking, *keeping]) | {cfg.namespace}
    if preview is not None:
        preview = preview.model_copy(update={"namespaces": _named(preview.namespaces, shown)})
    if applied is not None:
        applied = applied.model_copy(update={"namespaces": _named(applied.namespaces, shown)})
    return CodeRepoSetAccessOutput(
        org=cfg.org,
        namespace=cfg.namespace,
        repo=str(cfg.repo),
        classification=classification,
        join_policy=join_policy,
        previous_classification=classification,
        previous_join_policy=join_policy,
        directory_updated=False,
        # every process drops the org's audience grants within the watermark poll
        effective_within_s=math.ceil(settings.acl_watermark_poll_seconds),
        audience_grants=list(change.new if stored else change.old),
        previous_audience_grants=list(change.old),
        audience_grants_source="op" if changed else change.source,
        audience_preview=preview,
        audience_applied=applied,
        applied_to=_named(taking, shown) if changed else [],
        left_unchanged=_named(keeping, shown),
    )


def _named(namespaces: Sequence[str], shown: Collection[str]) -> list[str]:
    """Those of `namespaces` an answer names: the ones `code.repos` lists to the caller."""
    return [ns for ns in namespaces if ns in shown]


def _inheritance_answer(
    cfg: Any,
    access: tuple[str, str],
    *,
    field: bool | None,
    preview: InheritancePreview | None,
) -> CodeRepoSetAccessOutput:
    """An inheritance call's answer: the branch's classification and join policy as the
    call read them (`access`), which it leaves as they stand."""
    classification, join_policy = access
    return CodeRepoSetAccessOutput(
        org=cfg.org,
        namespace=cfg.namespace,
        repo=str(cfg.repo),
        classification=classification,
        join_policy=join_policy,
        previous_classification=classification,
        previous_join_policy=join_policy,
        directory_updated=False,
        effective_within_s=int(settings.code_repos_refresh_seconds),
        inherits_trunk_access=field,
        preview=preview,
    )


def repo_set_access_audit_subject(input: CodeRepoSetAccessInput, response: Any) -> dict[str, Any]:
    """What an access change records: the request, the branches a trunk call changed too
    (every one, as the handler noted them, where the answer names only those `code.repos`
    lists to the caller; each reader of the row is named only those it lists to that
    reader, `caller_audit_subject`), whether a branch stopped taking its trunk's readers,
    and a preview's count."""
    # The preview's hash as its length alone, as `audit.input_subject` keeps one.
    subject: dict[str, Any] = audit.hashes_as_lengths(input.model_dump(mode="json"))
    subject["applied_to"] = list(
        request_work.audit_notes().get("applied_to", response["applied_to"])
    )
    subject["inheritance_turned_off"] = response["inheritance_turned_off"]
    preview = response.get("preview")
    if preview:
        subject["direct_grant_holders"] = preview["direct_grant_holders"]
    if input.audience_grants is not None:
        # `to` is the list stored after the call; `requested` the one sent, which a dry
        # run or an unconfirmed `public` addition previews without storing it.
        subject["audience_grants"] = {
            "requested": subject["audience_grants"],
            "from": response["previous_audience_grants"],
            "to": response["audience_grants"],
            "source": response["audience_grants_source"],
        }
        counts = response.get("audience_applied") or response.get("audience_preview")
        if counts:
            subject["counts"] = {k: counts[k] for k in ("chunks", "files", "rows")}
    return subject


async def handle_code_repo_set_source(input: Any) -> Any:
    """The maintainer sets the trackers this repository reads, primary first
    (`CodeRepoSetSourceInput`). The links are the `binding.OVERRIDE_KEY` state row of the code
    namespace (comma-joined); `tracker_namespaces_for` reads it before the deployment's map."""
    require_code_intel()
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo
    from server.tracker.app import binding

    _require_same_org(input.org)
    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(input.org, input.namespace)
    if cfg is None:
        raise ValidationError(f"{input.namespace} is not a repository index", code="NOT_A_REPO")
    await binding.refresh_overrides(force=True)
    previous = binding.tracker_namespaces_for(input.org, input.namespace)
    # This repository's own stored links, read for its org and raising when unread, with
    # read-your-writes: a link cleared a moment ago must count as new again.
    with own_write_reads():
        stored = binding.parse_binding(
            await CodeRepo().get_state(input.org, input.namespace, binding.OVERRIDE_KEY)
        )
    wanted = binding.parse_binding(input.tracker_namespaces)
    # A link the repository's stored links do not hold needs the tracker's admin; one only
    # the operator map holds counts as new.
    targets = [await _tracker_or_refuse(input.org, qa, new=qa not in stored) for qa in wanted]
    # A record reads only the repositories it names (`splitByChar('#', source_id)[1] IN
    # repos`), so a link to one that does not name this repository answers nothing — said, not
    # refused (a fork may mean to read its upstream's record)
    repo = cfg.repo
    missing = [
        (qa, t)
        for qa, t in zip(wanted, targets, strict=True)
        if repo not in tuple(getattr(t, "repos", ()) or ())
    ]
    subject, _org = current_caller()
    await CodeRepo().set_state(
        input.org,
        input.namespace,
        binding.OVERRIDE_KEY,
        binding.encode_binding(wanted),
        detail=f"tracker links set by {subject or 'maintainer'}",
    )
    await binding.refresh_overrides(force=True)
    following = binding.branches_following(input.org, input.namespace) if wanted else []
    return CodeRepoSetSourceOutput(
        org=input.org,
        namespace=input.namespace,
        tracker_namespaces=wanted,
        previous_tracker_namespaces=previous,
        effective_within_s=int(settings.code_repos_refresh_seconds),
        not_covering=[qa for qa, _ in missing],
        warning="; ".join(
            [
                f"{qa} names {', '.join(getattr(t, 'repos', ()) or ()) or 'no repository'}, "
                f"not {repo}: its reads will not return {repo}'s issues and PRs"
                for qa, t in missing
            ]
            + ([f"the readers of {', '.join(following)} read these links too"] if following else [])
        ),
    )


async def handle_code_repo_set_documents(
    input: CodeRepoSetDocumentsInput,
) -> CodeRepoSetDocumentsOutput:
    """The maintainer turns the repository's Markdown files into documents, or off, and
    sets the automatic anchors of the documents it scopes: the `repo_documents` state row
    of the repository's trunk code namespace (`repo_documents.Options`). The ingest pass
    reads it (`index.repo_documents`): it brings the files over at its next pass, and
    retires the documents it wrote once the option is off. A changed switch or exclusion
    has the anchor worker bring the documents in the repository's scope to it.

    A collection the call moves the documents to needs the caller's admin on it, and the
    stored one is kept unchecked; one the caller cannot administer, and one deleted,
    inactive or a person's own, reads as a namespace that does not exist. The set's card
    follows the documents to it. A collection, link rules, path facets or `{doc_path}`
    wait until every live process reads them."""
    require_code_intel()
    from server.code.domain.index.repos import repo_for_namespace
    from server.code.store.index import CodeRepo

    # the knowledge plane imports server.code.app modules
    from server.knowledge.app import anchor_reconcile, catalog_admin

    _require_same_org(input.org)
    await reg.refresh_db_repos(force=True)
    cfg = repo_for_namespace(input.org, input.namespace)
    if cfg is None:
        raise ValidationError(f"{input.namespace} is not a repository index", code="NOT_A_REPO")
    trunk = trunk_namespace_of(input.org, input.namespace)
    if trunk != input.namespace:
        raise ValidationError(
            f"{input.namespace} is a branch index of {cfg.repo}: a repository's documents "
            f"are set on its trunk code namespace, {trunk}"
        )
    repo_id = docs.repo_id(cfg.git_remote, cfg.repo)
    if not repo_id:
        raise ValidationError(
            "the entry names no host, owner and name, by its remote or, over a path on the "
            "machine, by its name, so its files have no document address"
        )
    paths = [p.strip() for p in input.paths] or list(docs.DEFAULT_PATHS)
    if problem := docs.glob_problem(paths):
        raise ValidationError(problem)
    template = input.link_template.strip()
    if template and not template.startswith("https://"):
        raise ValidationError("link_template is an https URL: a document stores no other link")
    exclude = _exclusions(input.auto_anchor_exclude)
    repo = CodeRepo()
    with own_write_reads():  # the option set a moment ago on another replica is the previous one
        state = await repo.all_state(input.org, input.namespace)
    previous = docs.option_and_head(state)[0] or docs.Options()
    if apart := docs.kept_apart(cfg):  # one a build before this stored places nothing
        previous = replace(previous, collection="")
    wanted = _anchor_switches(
        replace(previous, enabled=input.enabled, paths=tuple(paths), link_template=template),
        auto_anchors=input.auto_anchors,
        exclude=exclude,
        body_marks=input.body_marks,
    )
    wanted = _placement(wanted, input)
    if problem := docs.link_rules_problem(wanted.link_rules):
        raise ValidationError(problem, code="INVALID_LINK_RULES")
    if wanted.collection and (problem := docs.collection_problem(wanted.collection)):
        raise ValidationError(problem, code="INVALID_COLLECTION")
    if wanted.collection and apart:
        raise ValidationError(
            f"{quoted_name(cfg.repo)} is not the name its remote gives, and a document's "
            "address holds the remote's id, so in a collection its documents would be those "
            "of the repository under the remote's own name. Leave collection empty to keep "
            "them in the repository's own namespace, or add the remote under its own name "
            "and place that one's",
            code="INVALID_COLLECTION",
        )
    if wanted.collection and wanted.collection != previous.collection:
        # A collection the option already names stays without asking again, so a
        # maintainer who no longer administers it still saves the rest of the option.
        await _require_collection(input.org, wanted.collection)
    if wanted.gated():
        # An older build would drop the fields and leave `{doc_path}` in the links.
        from server.core.ch import get_client

        await machines.require_fleet(get_client(), docs.REPO_DOCUMENTS_COLLECTION_MIGRATION)
    await _judge_anchor_switches(input.org, input.namespace, previous, wanted)
    # After every refusal of the option and before its write: a refused call writes
    # neither the card nor the option. The card follows the documents in its own write,
    # before the option's, so a call sent again after one cut between them finds it where
    # it goes.
    card = await catalog_admin.repository_card(
        input.org,
        wanted.collection or input.namespace,
        repo_id,
        catalog_admin.card_fields_sent(input, catalog_admin.REPO_CARD_FIELDS),
        origins=catalog_admin.origins_for_repository(cfg.git_remote, template),
        moved_from=previous.collection or input.namespace,
    )
    await repo.set_state(
        input.org,
        input.namespace,
        docs.STATE_KEY,
        "on" if wanted.enabled else "off",
        detail=wanted.detail(),
    )
    if wanted.anchor_switches() != previous.anchor_switches():
        await anchor_reconcile.focus(input.org, repo_id=repo_id)
    return CodeRepoSetDocumentsOutput(
        org=input.org,
        namespace=input.namespace,
        enabled=wanted.enabled,
        paths=list(wanted.paths),
        link_template=wanted.link_template,
        previous_enabled=previous.enabled,
        previous_paths=list(previous.paths),
        previous_link_template=previous.link_template,
        auto_anchors=wanted.auto_anchors,
        previous_auto_anchors=previous.auto_anchors,
        auto_anchor_exclude=list(wanted.auto_anchor_exclude),
        previous_auto_anchor_exclude=list(previous.auto_anchor_exclude),
        body_marks=wanted.body_marks,
        previous_body_marks=previous.body_marks,
        collection=wanted.collection,
        previous_collection=previous.collection,
        link_strip_prefix=wanted.link_rules.strip_prefix,
        previous_link_strip_prefix=previous.link_rules.strip_prefix,
        link_extension=wanted.link_rules.extension,
        previous_link_extension=previous.link_rules.extension,
        link_index_names=list(wanted.link_rules.index_names),
        previous_link_index_names=list(previous.link_rules.index_names),
        path_tag_segments=wanted.path_tag_segments,
        previous_path_tag_segments=previous.path_tag_segments,
        card=card,
    )


def _placement(options: docs.Options, input: CodeRepoSetDocumentsInput) -> docs.Options:
    """`options` with the collection, link rules and path facet levels the call names,
    keeping each one it sends as None."""
    rules = options.link_rules
    return replace(
        options,
        collection=options.collection if input.collection is None else input.collection,
        link_rules=docs.LinkRules(
            strip_prefix=(
                rules.strip_prefix if input.link_strip_prefix is None else input.link_strip_prefix
            ),
            extension=rules.extension if input.link_extension is None else input.link_extension,
            index_names=(
                rules.index_names
                if input.link_index_names is None
                else tuple(input.link_index_names)
            ),
        ),
        path_tag_segments=(
            options.path_tag_segments
            if input.path_tag_segments is None
            else input.path_tag_segments
        ),
    )


async def _require_collection(org: str, collection: str) -> None:
    """Refuse a collection the caller does not administer, or that takes no documents
    (deleted, inactive, a person's own), with the answer for a namespace that does not
    exist: a caller learns nothing of a collection it cannot administer."""
    from server.knowledge.app.sources import place_refusal  # it imports server.code.app

    if await authz.row_in_scope(org, collection, Role.ADMIN):
        if await place_refusal(org, collection) is None:
            return
    raise NotFoundError(
        f"namespace {quoted_name(collection)} does not exist in org {quoted_name(org)}"
    )


async def handle_code_repo_set_pr_decisions(
    input: CodeRepoSetPrDecisionsInput,
) -> CodeRepoSetPrDecisionsOutput:
    """The maintainer turns the repository's decision offers or read-back on or off: the
    `pr_decisions` state row of its trunk code namespace. Offers off makes
    `decision.pr_block` answer no block; read-back on queues each PR merged from now on for
    the read-back worker. The same switches sent again write nothing. A save reads the row
    and writes it whole, so saves of one trunk take turns under a claim: two that overlap
    would otherwise keep only the later's switch. OverloadedError when another save holds
    the claim past the wait."""
    require_code_intel()
    _require_same_org(input.org)
    if input.offers is None and input.read_back is None:
        raise ValidationError(
            "Name a switch to set: an omitted switch keeps its stored value",
            code="NOTHING_TO_SET",
        )
    await reg.refresh_db_repos(force=True)
    cfg = code_repos.repo_for_namespace(input.org, input.namespace)
    if cfg is None:
        raise ValidationError(f"{input.namespace} is not a repository index", code="NOT_A_REPO")
    trunk = trunk_namespace_of(input.org, input.namespace)
    if trunk != input.namespace:
        raise ValidationError(
            f"{input.namespace} is a branch index of {cfg.repo}: a repository's PR decisions "
            f"are set on its trunk code namespace, {trunk}"
        )
    # The claim keeps the key until an insert the server has not answered can no longer
    # land, so the next save never reads a row that insert is about to change.
    async with leases.holding(
        f"pr_decisions:{input.org}:{trunk}", ttl_s=60, wait_s=5.0, settle_writes=True
    ) as held:
        if not held:
            raise OverloadedError(
                f"another save of {cfg.repo}'s PR decisions is running; retry shortly"
            )
        with own_write_reads():  # the save before this one, on any replica
            prev = await pr_decisions_state.read_state(input.org, trunk)
        wanted = pd.switched(prev, input.offers, input.read_back, now=naive_utc_now())
        if pd.same_switches(prev, wanted):
            wanted = prev  # nothing written: the stored times stay
        else:
            await pr_decisions_state.write_state(input.org, trunk, wanted)
    shown = await pr_decisions_state.view(
        cfg,
        trunk,
        wanted,
        has_head=await pr_decisions_state.head_indexed(input.org, trunk),
        undecided=None,
    )
    return CodeRepoSetPrDecisionsOutput(
        org=input.org,
        namespace=trunk,
        offers=wanted.offers,
        previous_offers=prev.offers,
        read_back=wanted.read_back,
        previous_read_back=prev.read_back,
        read_back_since=shown.read_back_since,
        effects=shown.effects,
        inactive_because=shown.inactive_because if wanted.read_back else [],
        inactive_lines=shown.inactive_lines if wanted.read_back else [],
        set_at=shown.set_at,
    )


async def _judge_anchor_switches(
    org: str, code_namespace: str, previous: docs.Options, wanted: docs.Options
) -> None:
    """Refuse, before it is stored, an agent's switch that would close marks on protected
    documents anchored in the repository (`document_rules.judge_scope_change`): automatic
    anchors turned off, or an exclusion glob added."""
    # the knowledge plane imports server.code.app modules
    from server.knowledge.app import document_rules

    actor = document_rules.review_actor()
    if previous.auto_anchors and not wanted.auto_anchors:
        await document_rules.judge_scope_change(
            org, act="auto_anchors_off", actor=actor, code_namespace=code_namespace
        )
    if set(wanted.auto_anchor_exclude) - set(previous.auto_anchor_exclude):
        await document_rules.judge_scope_change(
            org, act="auto_anchor_exclude", actor=actor, code_namespace=code_namespace
        )


def _exclusions(globs: list[str] | None) -> tuple[str, ...] | None:
    """The exclusion globs in their stored form, each once; None keeps the stored ones."""
    if globs is None:
        return None
    stored: dict[str, None] = {}
    for glob in globs:
        try:
            stored[compile_glob(glob).text] = None
        except GlobSyntax as e:
            raise ValidationError(
                f"auto_anchor_exclude: {glob!r} is not a glob Loom reads",
                reason=e.reason,
                field="auto_anchor_exclude",
            ) from None
    return tuple(stored)


def _anchor_switches(
    options: docs.Options,
    *,
    auto_anchors: bool | None,
    exclude: tuple[str, ...] | None,
    body_marks: docs.BodyMarks | None,
) -> docs.Options:
    """`options` with the switches the call names, keeping each one it passes as None; a
    changed switch or exclusion list records who changed it, when and through which
    client, as the closes it causes are theirs."""
    from server.knowledge.app import client_channel
    from server.knowledge.domain.marks import iso
    from server.memory.app.provenance import setter_actor

    wanted = replace(
        options,
        auto_anchors=options.auto_anchors if auto_anchors is None else auto_anchors,
        auto_anchor_exclude=options.auto_anchor_exclude if exclude is None else exclude,
        body_marks=body_marks or options.body_marks,
    )
    if wanted.anchor_switches() == options.anchor_switches():
        # the same exclusions in another order change nothing: the stored order stays
        return replace(wanted, auto_anchor_exclude=options.auto_anchor_exclude)
    actor = setter_actor()
    return replace(
        wanted,
        auto_anchors_set_by=actor,
        auto_anchors_set_at=iso(datetime.now(UTC)),
        auto_anchors_channel=client_channel.resolve(None, actor=actor),
    )


async def _tracker_or_refuse(org: str, qa: str, *, new: bool) -> Any:
    """The tracker namespace `qa` names, or NOT_A_TRACKER_NAMESPACE. A `new` link also
    needs the caller to administer it, restricted or not: a linked standard tracker is
    read by every reader of the repository. A reader of it gets 403; anyone else gets
    NOT_A_TRACKER_NAMESPACE."""
    from server.auth.authz import row_in_scope
    from server.tracker.domain.namespaces import tracker_namespace

    if tracker_namespace(org, qa) is None:
        # A source registered a moment ago on another process is in the registry before this
        # process's snapshot (refresh cadence tracker_sources_refresh_seconds) — read it before
        # refusing
        from server.tracker.app import registry_sources

        await registry_sources.refresh_db_sources(force=True)
    target = tracker_namespace(org, qa)
    not_a_tracker = ValidationError(
        f"{qa} is not a tracker namespace of {org} — register its source first "
        "(tracker.source.add)",
        code="NOT_A_TRACKER_NAMESPACE",
    )
    if target is None:
        raise not_a_tracker
    if not new or await row_in_scope(org, qa, Role.ADMIN):
        return target
    if await row_in_scope(org, qa, Role.VIEWER, hides_answer=False):
        raise AuthInsufficientError(
            f"linking {qa} needs an admin of it: it is not among this repository's stored "
            "links (a link from the deployment's map counts as new)"
        )
    raise not_a_tracker
