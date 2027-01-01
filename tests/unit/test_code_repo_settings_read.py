"""code.index_status's `settings`: what a repository entry says about itself, for a
configured and for a registry entry, with no secret and no path on the server."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from server.auth import authz
from server.code.api.models_repos import CodeRepoAddInput
from server.code.api.models_status import CodeIndexStatusInput
from server.code.app import index_status, repo_admin, repo_settings
from server.code.app.index import repo_registry as reg
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.settings import settings
from tests.unit.principals import acting_as
from tests.unit.test_code_repo_self_service import (  # noqa: F401
    ORG,
    _platform_admin,
    _registered,
    plane,
)
from tests.unit.test_code_status_ops import _enable, _fakes  # noqa: F401

_SECRET = "s3cr3t-token-value"


def _entry(**over: Any) -> RepoConfig:
    fields: dict[str, Any] = {
        "org": "clickhouse",
        "namespace": "code-clickhouse",
        "repo": "acme/app",
        "git_dir": "/srv/loom/mirrors/app.git",
        "git_remote": "https://git.example/acme/app.git",
        "git_branch": "release",
        "path_prefixes": ("",),
        "github_token": "",
        "scip_checkout_dir": "/srv/loom/checkouts/app",
        "git_proxy_identity": "proxy-user",
    }
    return RepoConfig(**{**fields, **over})


@pytest.fixture
def status(monkeypatch: pytest.MonkeyPatch):
    async def _read(
        cfg: RepoConfig, *, readable: tuple[str, ...] = (), brief: bool | None = None
    ) -> Any:
        async def _reach(org: str, ns: str, role: Any = None) -> bool:
            return ns in readable

        monkeypatch.setattr(authz, "row_reach", _reach)
        monkeypatch.setattr(
            "server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg
        )
        index_status.reset_repo_status_cache()
        return await index_status.handle_code_index_status(CodeIndexStatusInput(brief=brief))

    return _read


@pytest.mark.asyncio
async def test_a_configured_entry_answers_its_settings(status: Any) -> None:
    left_out = {"scip_producer": "go", "scip_excluded_producers": ("python",)}
    out = await status(_entry(exclude=("vendor/",), trunk=True, **left_out))
    got = out.settings
    assert got.source == "config"
    assert got.remote == "https://git.example/acme/app.git"
    assert got.branch == "release"
    assert got.exclude == ["vendor/"] and got.scip_producer == "go" and got.trunk
    assert got.scip_excluded_producers == ["python"]
    assert got.access_token_stored is False
    assert set(got.applies.values()) == {"configuration"}
    assert "exclude_generated" in got.at_default and "path_prefixes" in got.at_default
    assert not {"exclude", "trunk", "scip_excluded_producers"} & set(got.at_default)


@pytest.mark.asyncio
async def test_a_registry_entry_says_when_each_change_applies(status: Any) -> None:
    out = await status(_entry(source="registry", github_token=_SECRET))
    got = out.settings
    assert got.source == "registry" and got.access_token_stored is True
    assert got.applies["depends_on"] == got.applies["org_readable"] == "at_once"
    assert got.applies["forge"] == got.applies["access_token_stored"] == "next_pass"
    for field in ("remote", "branch", "path_prefixes", "exclude", "trunk", "git_extra_branches"):
        assert got.applies[field] == "remove_add", field
    # one declaration: what code.repo.update writes is what is said to change in place
    changed = {f for f, when in got.applies.items() if when in ("at_once", "next_pass")}
    assert changed == {
        f.replace("access_token", "access_token_stored") for f in repo_admin._UPDATABLE
    }
    assert repo_admin._UPDATABLE is repo_settings.UPDATABLE


@pytest.mark.asyncio
@pytest.mark.parametrize("indexer", ["local", "external"])
@pytest.mark.parametrize("excluded", [(), ("python",)], ids=["added", "a-branch-that-inherits"])
async def test_no_registry_entry_is_told_to_be_added_again_for_its_excluded_tiers(
    status: Any, excluded: tuple[str, ...], indexer: str
) -> None:
    """Neither add takes `scip_excluded_producers` and removing the entry erases its
    namespace, so adding it again loses the memories and documents and sets nothing."""
    cfg = _entry(source="registry", scip_excluded_producers=excluded, indexer=indexer)
    got = (await status(cfg)).settings
    assert got.scip_excluded_producers == list(excluded)
    assert got.applies["scip_excluded_producers"] == "never"


@pytest.mark.asyncio
async def test_what_an_add_must_change_is_what_an_add_takes(plane: Any) -> None:  # noqa: F811
    """`remove_add` for the entry `code.repo.add` stores names only fields its call has."""
    got = await repo_settings.shown_settings(await _added(plane))
    named = {f for f, when in got.applies.items() if when == "remove_add"}
    assert named - {"remote"} <= set(CodeRepoAddInput.model_fields)  # `repo` gives the remote


@pytest.mark.asyncio
async def test_a_restricted_entry_cannot_become_org_readable(status: Any) -> None:
    cfg = _entry(source="registry", classification="restricted")
    shown = (await status(cfg)).settings
    assert not shown.org_readable
    assert shown.applies["org_readable"] == "never"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("remote", "shown"),
    [
        ("builder@git.example:acme/app.git", "git.example:acme/app.git"),
        ("ssh://builder@git.example:2222/acme/app.git", "ssh://git.example:2222/acme/app.git"),
        ("builder@git.example:acme/app@v2.git", "git.example:acme/app@v2.git"),
    ],
)
async def test_a_remote_never_shows_the_ssh_login(status: Any, remote: str, shown: str) -> None:
    assert (await status(_entry(git_remote=remote))).settings.remote == shown


@pytest.mark.asyncio
async def test_a_shipped_index_has_no_local_fetch_settings(status: Any) -> None:
    out = await status(_entry(source="registry", indexer="external", git_dir=""))
    for field in ("access_token_stored", "git_extra_branches", "git_fetch_pr_heads"):
        assert out.settings.applies[field] == "never"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("indexer", "path", "when"),
    [
        ("external", "owner/project", "next_pass"),
        ("external", "group/subgroup/project", "never"),
        ("local", "group/subgroup/project", "next_pass"),
    ],
)
async def test_a_forge_change_needs_a_supported_source(
    status: Any, indexer: str, path: str, when: str
) -> None:
    cfg = _entry(source="registry", indexer=indexer, git_remote=f"https://git.example/{path}.git")
    assert (await status(cfg)).settings.applies["forge"] == when


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["github.com", "altssh.gitlab.com", "bitbucket.org"])
async def test_a_public_host_decides_the_forge(status: Any, host: str) -> None:
    cfg = _entry(source="registry", git_remote=f"https://{host}/acme/app.git")
    assert (await status(cfg)).settings.applies["forge"] == "never"


@pytest.mark.asyncio
async def test_no_secret_and_no_server_path_is_answered(status: Any) -> None:
    cfg = _entry(
        github_token=_SECRET,
        git_remote=f"https://ci:{_SECRET}@git.example/acme/app.git?token={_SECRET}",
    )
    out = await status(cfg)
    assert out.settings.remote == "https://git.example/acme/app.git"
    text = out.model_dump_json(include={"settings"})
    for hidden in (_SECRET, "/srv/loom", "proxy-user"):
        assert hidden not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["/srv/repos/app", "file:///srv/repos/app", "repos/app.git"])
async def test_a_remote_that_is_a_path_on_the_server_is_not_answered(
    status: Any, remote: str
) -> None:
    out = await status(_entry(source="registry", git_remote=remote))
    assert out.settings.remote == ""
    assert out.settings.applies["access_token_stored"] == "never"


@pytest.mark.asyncio
async def test_a_namespace_the_caller_cannot_read_is_left_out_unnamed(status: Any) -> None:
    cfg = _entry(depends_on=("code-open", "code-hidden"), embed_reuse_from="code-private")
    out = await status(cfg, readable=("code-open",))
    assert out.settings.depends_on == ["code-open"]
    assert out.settings.embed_reuse_from == ""
    text = out.model_dump_json(include={"settings"})
    assert "code-hidden" not in text and "code-private" not in text


@pytest.mark.asyncio
async def test_the_brief_answer_leaves_the_settings_out(status: Any) -> None:
    assert (await status(_entry(), brief=True)).settings is None


def test_a_published_snapshot_from_before_the_field_still_reads() -> None:
    from server.code.api.models_status import CodeIndexStatusOutput

    old = CodeIndexStatusOutput(repo="a/b", branch="main", namespace="code-b")
    data = old.model_dump(mode="json", exclude={"settings"})
    assert CodeIndexStatusOutput.model_validate(data).settings is None
    assert "settings" not in index_status.slim_status_snapshot_json(old)


# What a deployment may say for an entry that leaves the key out, none of it RepoConfig's own.
_DEPLOYMENT: dict[str, Any] = {
    "code_org_readable": True,
    "code_git_fetch_pr_heads": False,
    "code_git_extra_branches": "release/*",
    "code_ingest_exclude": "vendor/",
    "code_embed_exclude": "tests/**",
    "code_ingest_ignore_file": ".indexignore",
}


@pytest.fixture
def deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _DEPLOYMENT.items():
        monkeypatch.setattr(settings, name, value)


async def _added(plane: Any, **named: Any) -> RepoConfig:  # noqa: F811
    """The entry `code.repo.add` stores, read back as its row is."""
    with acting_as(_platform_admin()):
        await repo_admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", **named)
        )
    (row,) = _registered(plane)
    return reg.row_to_config({**row, "active": True})


def _configured(monkeypatch: pytest.MonkeyPatch, **named: Any) -> RepoConfig:
    """The entry the configuration reader makes of an array entry with the keys `named`."""
    entry = {"namespace": "code-widgets", "org": ORG, "repo": "acme/widgets", **named}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    (cfg,) = repos._configured_from_env(settings, {})
    return cfg


def _other(value: Any) -> Any:
    """A value of the same kind as `value` that is not it."""
    if isinstance(value, bool):
        return not value
    return (*value, "other") if isinstance(value, tuple) else f"{value}other"


async def _marked(cfg: RepoConfig) -> set[str]:
    return set((await repo_settings.shown_settings(cfg)).at_default)


async def _assert_every_field_follows(unsaid: RepoConfig) -> None:
    assert await _marked(unsaid) == set(repo_settings._HELD)
    for name in repo_settings._HELD:
        changed = replace(unsaid, **{name: _other(getattr(unsaid, name))})
        assert await _marked(changed) == set(repo_settings._HELD) - {name}, name


@pytest.mark.asyncio
@pytest.mark.parametrize(("named", "default"), [({}, True), ({"exclude_generated": False}, False)])
async def test_a_registry_default_is_what_an_add_stores(
    plane: Any,  # noqa: F811
    named: dict[str, Any],
    default: bool,
) -> None:
    cfg = await _added(plane, **named)
    assert ("exclude_generated" in await _marked(cfg)) is default


@pytest.mark.asyncio
@pytest.mark.parametrize(("named", "default"), [({}, True), ({"exclude_generated": True}, False)])
async def test_a_configured_default_is_what_the_reader_fills_in(
    monkeypatch: pytest.MonkeyPatch, named: dict[str, Any], default: bool
) -> None:
    cfg = _configured(monkeypatch, **named)
    assert ("exclude_generated" in await _marked(cfg)) is default


@pytest.mark.asyncio
async def test_every_held_field_of_an_add_that_names_nothing_is_its_default(
    plane: Any,  # noqa: F811
    deployment: None,
) -> None:
    await _assert_every_field_follows(await _added(plane))


@pytest.mark.asyncio
@pytest.mark.parametrize("classification", ["standard", "restricted"])
async def test_every_held_field_of_a_silent_configured_entry_is_its_default(
    monkeypatch: pytest.MonkeyPatch, deployment: None, classification: str
) -> None:
    await _assert_every_field_follows(_configured(monkeypatch, classification=classification))
