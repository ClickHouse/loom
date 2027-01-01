"""A repository entry's settings as `code.index_status` shows them, and when a change to
each applies, from what `code.repo.update` takes."""

from __future__ import annotations

from typing import Any

from server.auth import authz
from server.code.api.models_status import CodeRepoSettings, SettingApplies
from server.code.app.index import gitrepo
from server.code.app.index import repo_registry as reg
from server.code.domain.index.remote import forgejo_api_repo, public_provider, without_user_info
from server.code.domain.index.repos import RepoConfig, externally_indexed, silent_entry

# What `code.repo.update` takes, with whether each applies at once (every process reads the
# entry per request, within `code_repos_refresh_seconds`) or at the next ingest pass or
# fetch.
UPDATABLE = (
    "forge",
    "depends_on",
    "org_readable",
    "access_token",
)
AT_ONCE = ("depends_on", "org_readable")

# Answered as the entry holds them.
_HELD = (
    "forge",
    "org_readable",
    "trunk",
    "scip_producer",
    "scip_extra_producers",
    "scip_excluded_producers",
    "scip_ts_projects",
    "path_prefixes",
    "exclude",
    "exclude_generated",
    "embed_exclude",
    "include_contrib",
    "include_contrib_paths",
    "ignore_file",
    "git_extra_branches",
    "git_fetch_pr_heads",
    "indexer",
)
# Each names namespaces: only those the caller may read are answered.
_NAMING = ("depends_on", "embed_reuse_from")
# Read off the entry under another name, or as whether it is there.
_DERIVED = ("remote", "branch", "access_token_stored")


def _plain(value: Any) -> Any:
    return list(value) if isinstance(value, tuple) else value


def _remote(cfg: RepoConfig) -> str:
    """The remote without its user info, query and fragment; '' for a path on the server."""
    remote = without_user_info(cfg.git_remote).split("?", 1)[0].split("#", 1)[0]
    if gitrepo.is_local_remote(remote):
        return ""
    if "://" not in remote:
        # The checkout keeps the SSH login in user@host:path. The dashboard omits it.
        host, colon, path = remote.partition(":")
        return host.rpartition("@")[2] + colon + path
    return remote


def forge_overrides(git_remote: str, indexer: str) -> tuple[str, ...]:
    """The pull request sources this entry can select in place of the host default."""
    if public_provider(git_remote):
        return ()
    local = ("git",) if indexer == "local" else ()
    try:
        forgejo_api_repo(git_remote)
    except ValueError:
        return local
    return (*local, "forgejo")


def _applies(cfg: RepoConfig, field: str) -> SettingApplies:
    if externally_indexed(cfg) and field in (
        "access_token_stored",
        "git_extra_branches",
        "git_fetch_pr_heads",
    ):
        return "never"
    if field == "org_readable" and cfg.classification == "restricted":
        return "never"
    if cfg.source != "registry":
        return "configuration"
    if field == "scip_excluded_producers":
        return "never"  # no add takes the list; a branch keeps that of the index it came from
    if field == "forge" and not forge_overrides(cfg.git_remote, cfg.indexer):
        return "never"
    name = "access_token" if field == "access_token_stored" else field
    if name == "access_token" and gitrepo.is_local_remote(cfg.git_remote):
        return "never"
    if name not in UPDATABLE:
        return "remove_add"
    return "at_once" if name in AT_ONCE else "next_pass"


def _unsaid(cfg: RepoConfig) -> RepoConfig:
    """The entry of `cfg`'s kind that says nothing: for a registry entry what an add that
    names nothing stores, for a configured one what the reader fills in here."""
    if cfg.source != "registry":
        return silent_entry(cfg.org, cfg.classification)
    from server.code.app import repo_admin  # which reads UPDATABLE from this module

    return reg.row_to_config(repo_admin.unnamed_add_row())


def _at_default(cfg: RepoConfig, values: dict[str, Any]) -> list[str]:
    """The held settings whose value is the one an entry that says nothing has."""
    unsaid = _unsaid(cfg)
    return [name for name in _HELD if values[name] == _plain(getattr(unsaid, name))]


async def shown_settings(cfg: RepoConfig) -> CodeRepoSettings:
    """The settings of the entry `cfg` for the bound caller. No token, no path on the
    server and no git proxy identity; a namespace it names that the caller may not read
    is left out unnamed."""
    named = {*cfg.depends_on, cfg.embed_reuse_from} - {""}
    readable = set(await authz.readable_among(cfg.org, named, unverified="dependency_unverified"))
    values = {name: _plain(getattr(cfg, name)) for name in _HELD}
    values |= {
        "remote": _remote(cfg),
        "branch": cfg.git_branch,
        "depends_on": [ns for ns in cfg.depends_on if ns in readable],
        "embed_reuse_from": cfg.embed_reuse_from if cfg.embed_reuse_from in readable else "",
        "access_token_stored": bool(cfg.github_token) or cfg.github_token_unopened,
    }
    return CodeRepoSettings(
        source="registry" if cfg.source == "registry" else "config",
        applies={name: _applies(cfg, name) for name in (*_HELD, *_NAMING, *_DERIVED)},
        at_default=_at_default(cfg, values),
        **values,
    )
