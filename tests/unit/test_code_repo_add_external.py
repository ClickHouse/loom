"""code.repo.add with `indexer: external`: an org registers an entry another Loom instance
indexes and ships here. The add takes the namespace and indexing fields of the indexer's
own entry, reads no remote and asks no sandbox, and its row reads as an entry this
deployment starts no git for, whose shipments code.paths_ingest takes. A registry row of
another indexer value reads as external."""

from __future__ import annotations

import dataclasses
import json
import logging
import uuid
from typing import Any

import pytest

import server.code.app.index.repo_registry as reg
import server.code.app.repo_admin as admin
import server.code.domain.index.repos as repos
from server.auth.context import set_current_auth
from server.auth.sharing import PERSONAL_ALIAS
from server.code.api.models_repos import (
    CodeRepoAddBranchInput,
    CodeRepoAddInput,
    CodeRepoUpdateInput,
)
from server.code.app import paths_ingest
from server.code.app.index import erasing, ingest_pass, sandbox, tier_health
from server.code.domain.index import path_snapshot
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.principals import personal_name
from server.settings import settings
from tests.unit import code_paths_kit as kit
from tests.unit.claims_fake import FakeLockTable
from tests.unit.test_code_paths_ingest import _payloads
from tests.unit.test_code_paths_ingest import _Repo as _StagingRepo
from tests.unit.test_code_repo_self_service import (  # noqa: F401
    ORG,
    _add_refusal,
    _registered,
    _writing_to,
    plane,
)

pytestmark = pytest.mark.usefixtures("scalar_code_repo")

# The fields of the indexer's own entry the added one takes.
_FIELDS: dict[str, Any] = {
    "path_prefixes": ["src/"],
    "exclude": ["vendor/"],
    "exclude_generated": False,
    "embed_exclude": ["tests/**"],
    "include_contrib": True,
    "include_contrib_paths": ["contrib/weave"],
    "ignore_file": "",
}


def _external(**fields: Any) -> CodeRepoAddInput:
    named = {
        "org": ORG,
        "repo": "acme/widgets",
        "branch": "main",
        "indexer": "external",
        "index_namespace": "widgets-main",
    }
    return CodeRepoAddInput(**{**named, **_FIELDS, **fields})


@pytest.fixture
def receiving(plane: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """A deployment that applies shipments and has no sandbox; an external add that asks
    for the sandbox or the remote fails."""

    def no_probe() -> bool:
        raise AssertionError("an external add asks no sandbox")

    async def no_remote(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("an external add reads no remote")

    monkeypatch.setattr(settings, "code_paths_apply_enabled", True)
    monkeypatch.setattr(sandbox, "_available", False)
    monkeypatch.setattr(sandbox, "sandbox_available", no_probe)
    monkeypatch.setattr(reg, "remote_has_branch", no_remote)
    monkeypatch.setattr(reg, "remote_branches", no_remote)
    return plane


async def test_an_external_add_stores_the_indexers_entry_and_reads_no_remote(
    receiving: Any,
) -> None:
    out = await admin.handle_code_repo_add(_external(access_token=""))
    assert (out.namespace, out.branch, out.index_stage, out.remote_head) == (
        "widgets-main",
        "main",
        "",
        "",
    )
    (row,) = _registered(receiving)
    assert (row["indexer"], row["namespace"], row["github_token_enc"]) == (
        "external",
        "widgets-main",
        "",
    )
    for field, value in _FIELDS.items():
        assert row[field] == (int(value) if field == "include_contrib" else value), field
    # No stage row: nothing here builds the index.
    assert not any(key == "bootstrap_stage" for _o, _n, key, _v in receiving.states)
    assert receiving.grants and receiving.grants[0]["role"] == "admin"
    (cfg,) = [c for c in repos.configured_repos() if c.namespace == "widgets-main"]
    assert repos.externally_indexed(cfg) and cfg.source == "registry"
    assert (cfg.embed_exclude, cfg.include_contrib_paths, cfg.ignore_file) == (
        ("tests/**",),
        ("contrib/weave",),
        "",
    )


async def test_an_external_add_has_rows_of_its_own(receiving: Any) -> None:
    """A shipment writes its chunk rows under the entry's namespace, so the entry never reads
    its repository's shared store."""
    await admin.handle_code_repo_add(_external())
    (row,) = _registered(receiving)
    assert (row["content_store"], row["pinned"]) == ("", 0)


async def test_an_external_add_keeps_pinned_and_is_not_held_in_a_store(receiving: Any) -> None:
    """`pinned` is stored as asked, so the copy of an index into its repository's store, which
    skips a pinned index, never copies the rows a shipment wrote."""
    from server.code.app.index import store_fill

    await admin.handle_code_repo_add(_external(pinned=True))
    (row,) = _registered(receiving)
    assert (row["content_store"], row["pinned"]) == ("", 1)
    (cfg,) = [c for c in repos.configured_repos() if c.pinned]
    assert store_fill.store_of(cfg) == ""


async def test_a_blank_namespace_is_the_one_a_local_add_gets(receiving: Any) -> None:
    out = await admin.handle_code_repo_add(_external(index_namespace=" "))
    assert out.namespace == "code-widgets"


async def test_an_external_add_keeps_the_brackets_of_a_host_written_in_brackets(
    receiving: Any,
) -> None:
    """Fails when an external add, which reads no remote, stores a URL on an IPv6 address
    without the brackets of its host: the stored remote would parse as no remote, and the
    row would be keyed by its name and not by the key this build derives for the indexer's
    entry of the same URL, so no shipment built to that key would fit it."""
    url = "https://[2001:db8::1]:8443/acme/api.git"
    await admin.handle_code_repo_add(_external(repo=url, index_namespace="api-main"))
    (row,) = _registered(receiving)
    assert (row["repo"], row["git_remote"]) == ("[2001:db8::1]/acme/api", url)
    (cfg,) = [c for c in repos.configured_repos() if c.namespace == "api-main"]
    assert path_snapshot.shape_of(cfg)["repo"] == json.dumps("[2001:db8::1]:8443/acme/api")


async def test_an_external_add_derives_a_named_namespace_only_without_an_explicit_one(
    receiving: Any,
) -> None:
    with pytest.raises(ValidationError) as conflict:
        await admin.handle_code_repo_add(_external(name="parts"))
    assert conflict.value.to_detail()["code"] == "BAD_NAMESPACE"
    out = await admin.handle_code_repo_add(
        _external(name="parts", branch="dev", index_namespace="")
    )
    assert out.namespace == "code-parts-dev"
    (row,) = _registered(receiving)
    assert (row["indexer"], row["name_stem"]) == ("external", "parts")


async def test_the_ingest_pass_starts_no_git_for_the_added_entry(
    receiving: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_erased(*_a: Any, **_k: Any) -> bool:
        return False

    async def forgotten(*_a: Any, **_k: Any) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(erasing, "being_erased", not_erased)
    monkeypatch.setattr(tier_health, "forget", forgotten)
    await admin.handle_code_repo_add(_external())
    cfg = repos.repo_for_namespace(ORG, "widgets-main")
    assert await ingest_pass._without_indexed_elsewhere([cfg]) == []


@pytest.mark.parametrize(
    ("fields", "named"),
    [
        ({"access_token": "ghp_x"}, "access_token"),
        ({"git_proxy_identity": "acme.indexer"}, "git_proxy_identity"),
        ({"branches": ["dev"]}, "branches"),
    ],
)
async def test_an_external_add_takes_nothing_a_fetch_would_use(
    receiving: Any, fields: dict[str, Any], named: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(_external(**fields))
    assert refused.value.to_detail()["code"] == "INDEXED_ELSEWHERE"
    assert f"takes no {named}" in refused.value.message
    assert receiving.ch.inserted == [] and receiving.grants == []


async def test_an_update_of_an_external_entry_takes_no_token(
    receiving: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing fetches an external entry, so an update of its token would change nothing
    here: it is refused, as the add refuses the token, and the row stays as added."""
    await admin.handle_code_repo_add(_external())
    added = list(receiving.ch.inserted)

    async def maintainer(*_a: Any, **_k: Any) -> None:
        return None

    # The caller holds the admin right on the namespace that the add granted.
    monkeypatch.setattr(admin.authz, "check_authorized", maintainer)
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_update(
            CodeRepoUpdateInput(org=ORG, namespace="widgets-main", access_token="ghp_x")
        )
    assert refused.value.to_detail()["code"] == "INDEXED_ELSEWHERE"
    assert "takes no access_token" in refused.value.message
    assert receiving.ch.inserted == added


async def test_an_external_add_names_its_branch(receiving: Any) -> None:
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(_external(branch=""))
    assert refused.value.to_detail()["code"] == "BAD_BRANCH"
    assert receiving.ch.inserted == []


@pytest.mark.parametrize(
    "name",
    [
        "widgets.main",
        "acme/widgets",
        "*",
        "acl-" + "0" * 24,
        "crs-" + "a" * 24,
        "n" * 129,
        # Of another alphabet than a new name's.
        "Widgets_Main",
        "a b",
        "-lead",
        # A collection, a member's personal one and its alias.
        "col-team",
        personal_name(ORG, "user:alice"),
        PERSONAL_ALIAS,
    ],
)
async def test_a_name_namespace_register_would_refuse_is_refused(receiving: Any, name: str) -> None:
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(_external(index_namespace=name))
    assert refused.value.to_detail()["code"] == "BAD_NAMESPACE"
    assert receiving.ch.inserted == []


async def test_a_name_single_sign_on_gives_is_refused_where_it_gives_names(
    receiving: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(_external(index_namespace="u-ann-0123abcd"))
    assert refused.value.to_detail()["code"] == "BAD_NAMESPACE"


async def test_a_name_in_use_in_the_org_is_refused(receiving: Any) -> None:
    receiving.ch.taken.add("widgets-main")
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(_external())
    detail = refused.value.to_detail()
    assert detail["code"] == "REPO_EXISTS"
    # Another namespace here alone would fit no shipment: the sentence says the condition.
    assert detail["message"] == (
        "the namespace 'widgets-main' is taken in this org; a shipment fits an entry only "
        "under the namespace of the indexer's own entry, so give both entries the same "
        "other namespace"
    )
    assert _registered(receiving) == []


async def test_a_write_claim_adds_an_external_entry_only_under_a_name_it_names(
    receiving: Any,
) -> None:
    """As a local add: a name outside the token's write claim is refused before the
    taken-name check, so a free and a taken name answer alike."""
    receiving.ch.taken.add("widgets-dev")
    taken = _external(branch="dev", index_namespace="widgets-dev")
    assert (await _add_refusal(taken, "widgets-dev"))["code"] == "REPO_EXISTS"
    set_current_auth(_writing_to("other"))
    answers = [
        await _add_refusal(_external(), "widgets-main"),
        await _add_refusal(taken, "widgets-dev"),
    ]
    assert answers[0]["code"] == "AUTH_INSUFFICIENT"
    assert answers[0] == answers[1]
    assert receiving.ch.inserted == []
    set_current_auth(_writing_to("widgets-main"))
    assert (await admin.handle_code_repo_add(_external())).namespace == "widgets-main"


async def test_a_local_add_names_no_namespace(receiving: Any) -> None:
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", index_namespace="w")
        )
    assert refused.value.to_detail()["code"] == "BAD_NAMESPACE"
    assert receiving.ch.inserted == []


async def test_an_external_add_waits_for_a_deployment_that_applies_shipments(
    receiving: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_paths_apply_enabled", False)
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add(_external())
    assert refused.value.to_detail()["code"] == "SHIPMENTS_OFF"
    assert receiving.ch.inserted == []


async def test_only_a_platform_admin_adds_one_where_adding_is_theirs(
    receiving: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    with pytest.raises(AuthInsufficientError) as refused:
        await admin.handle_code_repo_add(_external())
    assert "LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY" in refused.value.message
    assert receiving.ch.inserted == []


async def test_a_local_add_writes_the_indexing_fields_it_names(
    plane: Any,  # noqa: F811
) -> None:
    await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG,
            repo="acme/widgets",
            branch="main",
            embed_exclude=["tests/**"],
            include_contrib_paths=["contrib/weave"],
        )
    )
    (row,) = _registered(plane)
    assert row["indexer"] == "local" and row["embed_exclude"] == ["tests/**"]
    assert row["include_contrib_paths"] == ["contrib/weave"] and "ignore_file" not in row
    cfg = repos.repo_for_namespace(ORG, "code-widgets")
    assert cfg is not None and not repos.externally_indexed(cfg)
    assert cfg.ignore_file == ".loomignore"


async def test_a_branch_of_an_external_entry_is_added_as_its_own_entry(receiving: Any) -> None:
    await admin.handle_code_repo_add(_external())
    with pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="widgets-main", branch="dev")
        )
    assert refused.value.to_detail()["code"] == "INDEXED_ELSEWHERE"
    assert "add the branch with code.repo.add and indexer external" in refused.value.message


async def test_the_clickhouse_registry_read_selects_the_indexer() -> None:
    from server.code.store.index.code_repos import CodeReposMixin

    seen: list[str] = []

    class _Recorder:
        async def query_all(self, sql: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            seen.append(sql)
            return []

    repo = CodeReposMixin.__new__(CodeReposMixin)
    repo._ch = _Recorder()  # type: ignore[attr-defined]
    await repo.registry_rows()
    assert " indexer," in seen[0].split("FROM", 1)[0]


def _row(namespace: str, **fields: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "repo": "acme/widgets",
        "git_branch": "main",
        "active": True,
        "row_kind": "page",
        **fields,
    }


def test_a_row_of_another_indexer_reads_as_external_and_is_named_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg.reset_for_tests()
    rows = [
        _row("code-local", indexer="local"),
        _row("code-shipped", indexer="external"),
        _row("code-odd", indexer="elsewhere"),
        # A maintainer's access row stored before its row_kind was: it reads ''.
        _row("code-op", indexer="elsewhere", row_kind="", classification="restricted"),
    ]
    with caplog.at_level(logging.WARNING, logger="loom.code_index.repo_registry"):
        entries, _page = reg._snapshot(rows)
        reg._snapshot(rows)
    assert [(c.namespace, c.indexer) for c in entries] == [
        ("code-local", "local"),
        ("code-shipped", "external"),
        ("code-odd", "external"),
        ("code-op", "external"),
    ]
    warned = sorted(r.getMessage() for r in caplog.records)
    assert len(warned) == 2 and "code-odd" in warned[0] and "elsewhere" in warned[0]
    # The access row still restricts the operator entry of its namespace.
    operator = dataclasses.replace(
        entries[0], namespace="code-op", source="config", classification="standard", public=True
    )
    monkeypatch.setattr(repos, "registry_repos", lambda: entries)
    monkeypatch.setattr(repos, "page_namespaces", frozenset)
    (served,) = [c for c in repos._with_registry([operator]) if c.namespace == "code-op"]
    assert (served.classification, served.source) == ("restricted", "config")
    # The access row's indexer does not reach the entry: it is still indexed here.
    assert served.indexer == "local" and not repos.externally_indexed(served)
    reg.reset_for_tests()


async def test_a_shipment_from_an_operator_entry_of_the_same_fields_is_taken(
    receiving: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The indexer lists the repository in LOOM_CODE_REPOS_JSON under a namespace that is
    not `namespace_for`'s, and its `embed_exclude` comes from the scalar setting. The
    receiving org registers the same namespace and fields, and code.paths_ingest takes
    the indexer's header as fitting."""
    monkeypatch.setattr(settings, "code_embed_exclude", "tests/**")
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {
                    "org": "indexing",
                    "namespace": "widgets-main",
                    "repo": "acme/widgets",
                    "git_branch": "main",
                    **{k: v for k, v in _FIELDS.items() if k != "embed_exclude"},
                }
            ]
        ),
    )
    await admin.handle_code_repo_add(_external())
    indexing = repos.repo_for_namespace("indexing", "widgets-main")
    assert indexing is not None and indexing.embed_exclude == ("tests/**",)
    header = kit.header(indexing, total_parts=2)
    serving = repos.repo_for_namespace(ORG, "widgets-main")
    assert serving is not None and repos.externally_indexed(serving)
    assert path_snapshot.shape_of(serving) == path_snapshot.shape_of(indexing)

    async def not_erased(*_a: Any, **_k: Any) -> bool:
        return False

    staging = _StagingRepo()
    monkeypatch.setattr("server.core.ch.get_client", FakeLockTable)
    monkeypatch.setattr(erasing, "being_erased", not_erased)
    monkeypatch.setattr(paths_ingest, "CodeRepo", lambda: staging)
    set_current_auth(None)
    out = await paths_ingest.handle_code_paths_ingest(
        paths_ingest.CodePathsIngestInput(
            org=ORG,
            namespace="widgets-main",
            batch_id=str(uuid.UUID(int=7)),
            seq=0,
            payload=_payloads()[0],
            header=header,
        )
    )
    assert out.parts_received == 1 and not out.complete
