"""The `base` of `code.repo.add_branch` is authorized or the call refuses.

A named base must be an index of the same repository that the caller can read, no
stricter than the new branch, and indexed with no first index under way; one the caller
cannot read is answered as one that does not exist. Without a name, the candidates are the repository's other
indexes the caller reads and that are no stricter.
"""

from __future__ import annotations

import dataclasses
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.code.app import branch_base
from server.core.errors import ValidationError
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_ORG = "o"


def _entry(ns: str, *, repo: str = "example/app", branch: str = "main") -> Any:
    return repo_config(
        org=_ORG,
        namespace=ns,
        repo=repo,
        git_remote=f"https://git.example.com/{repo}.git",
        git_branch=branch,
        path_prefixes=("src/",),
        source="registry",
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.auth import authz
    from server.code.app.index import seed
    from server.identity.app import namespace_classification

    entries = [
        _entry("code-app"),
        _entry("code-app-rel", branch="release"),
        _entry("code-app-secret", branch="secret"),
        _entry("code-app-hidden", branch="hidden"),
        _entry("code-other", repo="example/other"),
        dataclasses.replace(_entry("code-app-ext", branch="ext"), indexer="external"),
    ]
    state: dict[str, Any] = {
        "unreadable": {"code-app-hidden"},
        "restricted": {"code-app-secret"},
        "refusal": {},
    }

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return ns not in state["unreadable"]

    async def is_restricted(org: str, ns: str) -> bool:
        return ns in state["restricted"]

    async def base_refusal(repo: Any, base: Any, cfg: Any) -> str:
        return state["refusal"].get(base.namespace, "")

    async def registry_read(force: bool = False) -> None:
        return None

    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: entries)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_classification, "is_restricted", is_restricted)
    monkeypatch.setattr(seed, "base_refusal", base_refusal)
    monkeypatch.setattr(branch_base, "refresh_db_repos", registry_read)
    target = dataclasses.replace(entries[0], namespace="code-app-feat", git_branch="feat")
    return {"target": target, "state": state}


async def _refused(target: Any, base: str, *, restricted: bool = False) -> ValidationError:
    with pytest.raises(ValidationError) as e:
        await branch_base.seed_bases(target, base, restricted=restricted)
    return e.value


async def test_a_base_of_another_repository_is_refused(world) -> None:
    e = await _refused(world["target"], "code-other")
    assert e.extra["code"] == "BASE_OTHER_REPOSITORY"


async def test_a_base_stricter_than_the_branch_is_refused(world) -> None:
    e = await _refused(world["target"], "code-app-secret")
    assert e.extra["code"] == "BASE_STRICTER"
    # A restricted branch may be built from a restricted base.
    assert await branch_base.seed_bases(world["target"], "code-app-secret", restricted=True) == [
        "code-app-secret"
    ]


async def test_an_unreadable_base_is_refused_as_one_that_does_not_exist(world) -> None:
    hidden = await _refused(world["target"], "code-app-hidden")
    absent = await _refused(world["target"], "code-app-nowhere")
    assert hidden.extra["code"] == absent.extra["code"] == "BASE_UNKNOWN"
    assert hidden.message.replace("code-app-hidden", "X") == absent.message.replace(
        "code-app-nowhere", "X"
    )


async def test_a_base_that_is_not_ready_is_refused(world) -> None:
    world["state"]["refusal"]["code-app-rel"] = "its first index is not finished"
    e = await _refused(world["target"], "code-app-rel")
    assert e.extra["code"] == "BASE_NOT_READY"
    assert "its first index is not finished" in e.message


async def test_a_named_base_that_qualifies_is_the_one_candidate(world) -> None:
    assert await branch_base.seed_bases(world["target"], "code-app-rel", restricted=False) == [
        "code-app-rel"
    ]


async def test_the_default_candidates_are_the_readable_branches_no_stricter(world) -> None:
    assert await branch_base.seed_bases(world["target"], "", restricted=False) == [
        "code-app",
        "code-app-rel",
    ]
    assert await branch_base.seed_bases(world["target"], "", restricted=True) == [
        "code-app",
        "code-app-rel",
        "code-app-secret",
    ]


async def test_an_externally_indexed_sibling_is_no_candidate_and_no_named_base() -> None:
    """Another instance builds its index and this one holds no clone of it: it is skipped
    before any Git call, and the refusal of a base says why."""
    from server.code.app.index import seed

    base = dataclasses.replace(_entry("code-app-ext", branch="ext"), indexer="external")
    target = dataclasses.replace(_entry("code-app"), namespace="code-app-feat", git_branch="feat")
    assert await seed.base_refusal(None, base, target) == ("it is indexed by another Loom instance")


async def test_a_base_with_other_exclusion_rules_cannot_seed_the_branch() -> None:
    """A copied path the branch's own rules leave out would never be retired by the
    heal, so a base indexed under other rules is no base."""
    from server.code.app.index import seed

    base = _entry("code-app")
    target = dataclasses.replace(
        base, namespace="code-app-feat", git_branch="feat", exclude=("src/gen/",)
    )
    assert await seed.base_refusal(None, base, target) == (
        "its path prefixes or exclusion rules differ"
    )


async def test_a_base_that_is_behind_is_a_base_and_one_that_is_not_built_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live repository is always owed something: dependents queued or owed, files to heal,
    an extractor migration in progress. The copy carries those (`seed.carries`); a base with
    no index, one still being first built, or one whose backfill owes its second edge pass
    is refused."""
    import json

    from server.code.app.index import seed
    from server.code.app.index.dependents import OWED_KEY, PENDING_KEY

    base = _entry("code-app")
    target = dataclasses.replace(base, namespace="code-app-feat", git_branch="feat")
    state: dict[str, Any] = {}

    class _Repo:
        async def all_state(self, org: str, ns: str) -> dict[str, Any]:
            return state

    assert await seed.base_refusal(_Repo(), base, target) == "it has no index yet"
    state["git_head"] = {"value": "a" * 40}
    assert await seed.base_refusal(_Repo(), base, target) == ""
    state.update(
        {
            PENDING_KEY: {"value": "3", "detail": json.dumps({"paths": ["a", "b", "c"]})},
            OWED_KEY: {
                "value": "1",
                "detail": json.dumps({"paths": {"src/a.py": [["helper", "s1"]]}}),
            },
            "reconcile": {"value": "2", "detail": json.dumps({"missing": 1})},
            "extractor_stamp": {"value": "old", "detail": json.dumps({"target": "new"})},
        }
    )
    assert await seed.base_refusal(_Repo(), base, target) == ""
    state["backfill_edges_owed:index"] = {"value": "workers"}
    assert "edges" in await seed.base_refusal(_Repo(), base, target)
    state["bootstrap_stage"] = {"value": "indexing"}
    assert await seed.base_refusal(_Repo(), base, target) == "its first index is not finished"


async def test_the_copy_carries_what_the_base_owes_and_the_stamps_its_rows_are_at() -> None:
    from server.code.app.index import seed

    carried = [
        "dependents_pending",
        "dependents_owed",
        "extractor_stamp",
        "extractor_stamp_chunk",
        "extractor_stamp_lang_python",
    ]
    assert all(seed.carries(k) for k in carried)
    # The reconcile's record and the base's own position stay with the base.
    assert not any(
        seed.carries(k)
        for k in ("reconcile", "git_head", "bootstrap_stage", "backfill_edges_owed:index")
    )


async def test_no_prefix_and_the_empty_prefix_are_one_rule() -> None:
    """An operator entry names the whole tree `("",)`, a registry row holds no prefix: the
    same profile, in whichever order the prefixes are listed."""
    from server.code.app.index import seed

    base = dataclasses.replace(_entry("code-app"), path_prefixes=("",))
    target = dataclasses.replace(base, namespace="code-app-feat", path_prefixes=())
    assert seed._same_profile(base, target) and seed._same_profile(target, base)
    both = dataclasses.replace(base, path_prefixes=("src/", "lib/"))
    assert seed._same_profile(both, dataclasses.replace(both, path_prefixes=("lib/", "src/")))
    assert not seed._same_profile(both, target)
    assert not seed._same_profile(base, dataclasses.replace(target, path_prefixes=("src/",)))


async def test_a_base_embedding_other_files_is_another_profile() -> None:
    from server.code.app.index import seed

    base = dataclasses.replace(_entry("code-app"), embed_exclude=("bench/**",))
    target = dataclasses.replace(base, namespace="code-app-feat")
    assert seed._same_profile(base, target)
    assert not seed._same_profile(base, dataclasses.replace(target, embed_exclude=()))


# ---- the offer, inside the registration's claim --------------------------------------


async def test_an_offer_with_no_candidate_deletes_the_document_an_earlier_add_left(
    seed_control: Any,
) -> None:
    """A namespace name registered afresh starts its index in full. Candidates a failed
    add wrote must not answer for this one, or the branch copies from a base it never
    chose and the full build resumes the phase it left."""
    from server.code.app.index import seed

    await seed.offer(_ORG, "code-x", ["code-app"])
    assert seed_control.doc(_ORG, "code-x")["phase"] == seed.CHOOSE
    assert seed_control.doc(_ORG, "code-x")["candidates"] == ["code-app"]
    await seed.offer(_ORG, "code-x", ["code-other"])  # replaces what the name's last life left
    assert seed_control.doc(_ORG, "code-x")["candidates"] == ["code-other"]
    await seed.offer(_ORG, "code-x", ["code-other"], named=True)  # the same base, now named
    assert seed_control.doc(_ORG, "code-x")["named"] is True
    await seed.offer(_ORG, "code-x", ["code-other"])
    assert "named" not in seed_control.doc(_ORG, "code-x")
    await seed.offer(_ORG, "code-x", [])
    assert seed_control.doc(_ORG, "code-x") == {}


def _register_world(monkeypatch: pytest.MonkeyPatch, *, taken: bool) -> tuple[list[str], Any]:
    """`repo_admin._register`'s world: the claim, the existence check and the row
    insertion, each recorded in the order it runs."""
    from types import SimpleNamespace

    from server.code.app import repo_admin
    from server.code.app.index import bootstrap, registry

    events: list[str] = []

    @asynccontextmanager
    async def _account_change(org: str, namespace: str) -> Any:
        events.append("claim")
        yield
        events.append("release")

    async def _taken(org: str, namespace: str) -> bool:
        events.append("taken")
        return taken

    async def _offer(org: str, ns: str, candidates: list[str], *, named: bool) -> None:
        events.append(f"offer:{','.join(candidates)}")

    async def _insert(**_kw: Any) -> None:
        events.append("row")

    async def _stage(*_a: Any, **_kw: Any) -> None:
        return None

    cfg = SimpleNamespace(org="dev", namespace="code-x")
    monkeypatch.setattr(repo_admin, "account_change", _account_change)
    monkeypatch.setattr(repo_admin, "_namespace_taken", _taken)
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", _async_none)
    monkeypatch.setattr("server.code.app.index.erasing.refuse_erased", _async_none)
    monkeypatch.setattr(repo_admin.seed, "offer", _offer)
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr(repo_admin.reg, "insert_entry", _insert)
    monkeypatch.setattr(repo_admin.reg, "refresh_db_repos", _async_none)
    monkeypatch.setattr(repo_admin, "registry_repos", lambda: [cfg])
    monkeypatch.setattr(registry, "ensure_registered", _async_none)
    monkeypatch.setattr(registry, "sync_maintainers", _async_none)
    monkeypatch.setattr(bootstrap, "set_stage", _stage)
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", _async_none)
    # No namespace row of this name, as the claim reads it before the entry is stored.
    monkeypatch.setattr("server.identity.app.registration.namespace_row", _async_none)
    return events, repo_admin


async def _async_none(*_a: Any, **_kw: Any) -> None:
    return None


def _register_args(**over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "org": "dev",
        "namespace": "code-x",
        "repo": "o/x",
        "git_remote": "https://github.com/o/x",
        "provider": "github",
        "branch": "feat",
        "classification": "standard",
        "join_policy": "open",
        "github_token": "",
        "path_prefixes": [],
        "exclude": [],
        "remote_head": "abc",
    }
    args.update(over)
    return args


async def test_the_offer_is_written_inside_the_claim_before_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker reads the registry row and the branch's seed cursor in one pass, so the
    offer is written before the row is visible — and inside the claim that makes the name
    this caller's, where the last existence check holds."""
    events, repo_admin = _register_world(monkeypatch, taken=False)
    await repo_admin._register(**_register_args(bases=["code-app"]))
    assert events.index("taken") < events.index("offer:code-app") < events.index("row")
    assert events[0] == "claim"


async def test_a_losing_add_writes_no_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two adds of one name compute their bases before either claims it. The loser wrote
    its offer first: the namespace then failed registration and kept candidates for a
    later request, and the write moved the winner's seed cursor off its own build."""
    events, repo_admin = _register_world(monkeypatch, taken=True)
    with pytest.raises(ValidationError):
        await repo_admin._register(**_register_args(bases=["code-app"]))
    assert not [e for e in events if e.startswith("offer")]
    assert "row" not in events


async def test_a_plain_add_offers_no_bases_and_clears_a_stale_seed_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain add (`bases=None`) still writes the offer with no candidates, which
    deletes any seed document a failed add or a removed namespace left."""
    events, repo_admin = _register_world(monkeypatch, taken=False)
    await repo_admin._register(**_register_args(bases=None))
    assert events.index("taken") < events.index("offer:") < events.index("row")
