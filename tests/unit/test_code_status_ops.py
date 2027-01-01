"""code.index_status freshness fields, code.repos per-entry authz, and the
code-namespace directory registration — the backend of the dashboard's Repositories page."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.code.app import context as ctx_mod
from server.code.app import index_status, repos
from server.code.app import ingest as refresh_mod
from server.code.app.index import packs, risk_fit
from server.code.app.index import registry as reg_mod
from server.code.domain.index.repos import RepoConfig
from server.code.store import index as cr
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings


@pytest.fixture(autouse=True)
def _enable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "clickhouse")
    monkeypatch.setattr(settings, "code_namespace", "code-clickhouse")
    monkeypatch.setattr(settings, "code_repo", "ClickHouse/ClickHouse")
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/clickhouse.git")
    monkeypatch.setattr(settings, "code_git_branch", "master")
    monkeypatch.setattr(settings, "code_path_prefixes", "src/,base/")
    monkeypatch.setattr(settings, "code_github_token", "")
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"},'
        ' {"namespace": "code-clickhouse-25-8", "git_branch": "25.8"}]',
    )


_STATE = {
    "git_head": {"value": "a" * 40, "detail": "base 1234", "updated_at": "2026-09-08 10:00:00"},
    "scip_commit": {"value": "b" * 40, "detail": "", "updated_at": "2026-09-08 09:00:00"},
    "last_refresh_at": {
        "value": "2026-09-08T09:30:00+00:00",
        "detail": "agent=ci",
        "updated_at": "x",
    },
}


def _scope(org: str, ns: str) -> str:
    """The `tree_scope` of the registry entry `(org, ns)`."""
    from server.code.app.index.producer_inference import tree_scope
    from server.code.domain.index.repos import repo_for_namespace

    cfg = repo_for_namespace(org, ns)
    assert cfg is not None
    return tree_scope(cfg)


def _with_tree(
    org: str, ns: str, state: dict[str, dict[str, Any]], tree: set[str]
) -> dict[str, dict[str, Any]]:
    """`state` with the build files of `tree` as the ingest pass published them with its
    `git_head`, under the scope of the entry `(org, ns)`."""
    from server.code.app.index.producer_inference import TREE_KEY, infer_producers

    head = state["git_head"]["value"]
    published = f"{head}:{_scope(org, ns)}:{','.join(infer_producers(tree))}"
    return {**state, TREE_KEY: {"value": published}}


class _FakeRepo:
    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        return dict(_STATE)

    async def table_counts(self, org: str, ns: str, **_: Any) -> dict[str, int]:
        return {"code_files": 3, "code_chunks": 10}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "a" * 40 if key == "git_head" else ""

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        pass

    # the real method, bound to this fake
    refresh_coverage = cr.CodeRepo.refresh_coverage

    async def coverage_gaps(self, org: str, ns: str) -> dict[str, int]:
        return {
            "functions_scanned": 122579,
            "functions_uncalled": 66788,
            "source_files": 8900,
            "source_files_untested": 4859,
            "code_files": 12636,
            "code_files_no_symbols": 1624,
        }

    async def coverage(self, org: str, ns: str) -> dict[str, Any]:
        return {
            "files": [
                {
                    "lang": "cpp",
                    "files": 9983,
                    "errored": 0,
                    "first_at": "2026-09-08 05:36:38",
                    "last_at": "2026-09-08 22:52:48",
                },
                {
                    "lang": "python",
                    "files": 2620,
                    "errored": 1,
                    "first_at": "2026-09-08 05:37:33",
                    "last_at": "2026-09-08 22:52:55",
                },
            ],
            "text_exts": [],
            "chunks": [
                {
                    "lang": "cpp",
                    "chunks": 155919,
                    "embedded": 155913,
                    "described": 6587,
                    "last_at": "2026-09-08 22:52:43",
                },
                {
                    "lang": "",
                    "chunks": 66,
                    "embedded": 66,
                    "described": 0,
                    "last_at": "2026-08-23 08:49:15",
                },
            ],
            "symbols": [
                {
                    "lang": "cpp",
                    "tier": "treesitter",
                    "symbols": 103718,
                    "last_at": "2026-09-08 21:17:10",
                },
                {
                    "lang": "cpp",
                    "tier": "scip",
                    "symbols": 207238,
                    "last_at": "2026-09-08 21:31:14",
                },
                {
                    "lang": "python",
                    "tier": "scip",
                    "symbols": 19127,
                    "last_at": "2026-09-08 23:03:12",
                },
            ],
            "edges": [
                {"tier": "treesitter", "edges": 206365, "last_at": "2026-09-08 22:52:54"},
                {"tier": "scip", "edges": 1226159, "last_at": "2026-09-08 23:03:12"},
            ],
            "misc": {
                "pr_from": "2026-05-14 00:15:11",
                "pr_to": "2026-08-24 06:37:26",
                "pr_last_at": "2026-08-24 10:50:06",
                "pack_last_at": "2026-09-08 22:52:55",
                "summary_last_at": "1970-01-01 00:00:00",
            },
        }

    async def list_context_packs(self, org, ns, *, limit, offset, pr_number=0):
        rows = [
            {
                "pr_number": 7,
                "merge_commit_sha": b"c" * 40,
                "pack_tokens": 900,
                "created_at": "2026-09-08 08:00:00",
                "title": "Fix",
                "author": "u",
                "merged_at": "2026-09-08 07:00:00",
            },
        ]
        return rows[offset : offset + limit], 1


class _FakeGit:
    tip = "c" * 40

    @staticmethod
    async def head_sha(git_dir: str, branch: str) -> str:
        return _FakeGit.tip

    @staticmethod
    async def commit_count_between(git_dir: str, since: str, until: str) -> int:
        if since == "a" * 40:
            return 2
        if since == "b" * 40:
            raise RuntimeError("not an ancestor")
        return 0


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch):
    index_status.reset_repo_status_cache()  # statuses are cached per (org, ns)
    monkeypatch.setattr(index_status, "CodeRepo", _FakeRepo)
    monkeypatch.setattr(ctx_mod, "CodeRepo", _FakeRepo)
    monkeypatch.setattr(repos, "CodeRepo", _FakeRepo)
    import server.code.app.index.gitrepo as gitrepo

    monkeypatch.setattr(gitrepo, "head_sha", _FakeGit.head_sha)
    monkeypatch.setattr(gitrepo, "commit_count_between", _FakeGit.commit_count_between)
    from server.code.app.index import mirrors

    monkeypatch.setattr(mirrors, "_present", lambda cfg: True)  # the fake git's


@pytest.mark.asyncio
async def test_index_status_reports_lag_and_refresh_breadcrumb() -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.namespace == "code-clickhouse" and out.branch == "master"
    assert out.clone_head == "c" * 40
    assert out.fast_tier_lag == 2  # two merges behind the fetched tip
    assert out.scip_lag == -1  # unknown: watermark not an ancestor
    assert out.scip_py_lag == -1  # unset watermark
    assert out.last_refresh_at.startswith("2026-09-08T09:30")
    assert out.last_refresh_detail == "agent=ci"
    assert out.state["git_head"]["detail"] == "base 1234"
    # An entry that names no prefixes covers its whole tree
    assert out.path_prefixes == [""]


@pytest.mark.asyncio
async def test_index_status_reads_the_namespace_state_once_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call reads the namespace's state for its own fields and hands that read to the
    status computation: with no kept status it sends one state statement, not two, and
    with one kept its own read alone."""
    from server.code.api.models_status import CodeIndexStatusInput

    reads: list[str] = []

    class Counted(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            reads.append(ns)
            return await super().all_state(org, ns)

    monkeypatch.setattr(index_status, "CodeRepo", Counted)
    cold = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert cold.git_head == "a" * 40 and reads == ["code-clickhouse"]
    await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert reads == ["code-clickhouse"] * 2


# A stored risk fit's state row: the fit counts 40 merged changes of the author `u1`.
_FIT_ROW = {
    "value": json.dumps({"authors": {"u1": [40, 4]}, "coef": {"churn": 0.1}, "n": 400}),
    "detail": "n=400 positives=16 base_rate=0.04",
    "updated_at": "2026-09-08 08:00:00",
}


class _FitRepo(_FakeRepo):
    """A namespace whose state holds a stored risk fit beside the rows of `_STATE`."""

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        return {**_STATE, risk_fit.STATE_KEY: dict(_FIT_ROW)}


class _StoreCheck:
    """In place of `packs.tracker_on_loom_store`: it answers `on_loom`, or raises `error`
    when one is set; `asked` keeps the `(org, ns)` of each call."""

    def __init__(self) -> None:
        self.on_loom = True
        self.error: Exception | None = None
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, org: str, ns: str) -> bool:
        self.asked.append((org, ns))
        if self.error is not None:
            raise self.error
        return self.on_loom


def _store_check(monkeypatch: pytest.MonkeyPatch) -> _StoreCheck:
    check = _StoreCheck()
    monkeypatch.setattr(packs, "tracker_on_loom_store", check)
    return check


@pytest.mark.asyncio
async def test_index_status_answers_no_risk_fit_row_over_a_tracker_on_loom_s_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over a tracker binding on Loom's store the `state` map holds every row but the risk
    fit's, and the store check is asked once a call. The kept status holds the row: once
    the check answers an external binding, a call served from the same kept status answers
    it as stored."""
    from types import SimpleNamespace

    from server.code.api.models_status import CodeIndexStatusInput
    from server.core import ttl_cache
    from tests.unit.clock_fake import ManualClock

    seam = SimpleNamespace(monotonic=ManualClock(t=1000.0).monotonic)  # one instant: one status
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    computed: list[str] = []
    compute = index_status._repo_status

    async def counted(cfg: Any, **read: Any) -> Any:
        computed.append(cfg.namespace)
        return await compute(cfg, **read)

    monkeypatch.setattr(index_status, "CodeRepo", _FitRepo)
    monkeypatch.setattr(index_status, "_repo_status", counted)
    check = _store_check(monkeypatch)
    ask = CodeIndexStatusInput()
    for calls in (1, 2):
        out = await index_status.handle_code_index_status(ask)
        assert risk_fit.STATE_KEY not in out.state
        assert out.state["git_head"] == _STATE["git_head"]
        assert check.asked == [("clickhouse", "code-clickhouse")] * calls
    check.on_loom = False
    out = await index_status.handle_code_index_status(ask)
    assert out.state[risk_fit.STATE_KEY] == _FIT_ROW
    assert check.asked == [("clickhouse", "code-clickhouse")] * 3
    assert computed == ["code-clickhouse"]


@pytest.mark.asyncio
async def test_index_status_answers_no_risk_fit_row_for_an_entry_another_instance_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status of an entry another Loom instance indexes is built from the call's own
    state read, not from the kept status: over a tracker binding on Loom's store its
    `state` map holds every row but the risk fit's, and the store check is asked once."""
    from server.code.api.models_status import CodeIndexStatusInput

    async def kept(*_: Any, **__: Any) -> Any:
        raise AssertionError("the kept status was asked for an entry indexed elsewhere")

    monkeypatch.setattr(
        settings, "code_repos_json", '[{"namespace": "code-clickhouse", "indexer": "external"}]'
    )
    monkeypatch.setattr(index_status, "CodeRepo", _FitRepo)
    monkeypatch.setattr(index_status, "_repo_status_cached", kept)
    check = _store_check(monkeypatch)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert risk_fit.STATE_KEY not in out.state
    assert out.state["git_head"] == _STATE["git_head"]
    assert check.asked == [("clickhouse", "code-clickhouse")]


@pytest.mark.asyncio
async def test_a_store_check_that_fails_leaves_the_risk_fit_row_out_of_the_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store check that raises is answered as a binding on Loom's store: the `state` map
    holds no risk fit row and the call carries the note of the failed check."""
    from server.code.api.models_status import CodeIndexStatusInput

    monkeypatch.setattr(index_status, "CodeRepo", _FitRepo)
    check = _store_check(monkeypatch)
    check.error = RuntimeError("the binding was not read")
    with degradations.unit():
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
        notes = degradations.current()
    assert risk_fit.STATE_KEY not in out.state
    assert out.state["git_head"] == _STATE["git_head"]
    assert "tracker: store_unread (RuntimeError)" in notes
    assert check.asked == [("clickhouse", "code-clickhouse")]


@pytest.mark.asyncio
async def test_a_brief_status_and_a_status_with_no_risk_fit_row_ask_no_store_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store check is asked only for a `state` map that holds the risk fit's row: a
    brief answer, whose map is empty, and the full answer of a namespace with no stored
    fit ask none."""
    from server.code.api.models_status import CodeIndexStatusInput

    check = _store_check(monkeypatch)
    monkeypatch.setattr(index_status, "CodeRepo", _FitRepo)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput(brief=True))
    assert out.state == {} and check.asked == []
    index_status.reset_repo_status_cache()  # the next status is computed over the other state
    monkeypatch.setattr(index_status, "CodeRepo", _FakeRepo)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.state["git_head"] == _STATE["git_head"]
    assert risk_fit.STATE_KEY not in out.state and check.asked == []


@pytest.mark.asyncio
async def test_index_status_dates_its_status_before_its_state_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call takes its status's date before it reads the state the status is built on.
    After a state read that took 10 s of a 30 s TTL the status answers for the 20 s left,
    and the call after that computes: a date taken after the read would serve that head
    at 40 s of age."""
    from types import SimpleNamespace

    from server.code.api.models_status import CodeIndexStatusInput
    from server.core import ttl_cache
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    latency = [10.0]  # of the first state read
    computed: list[str] = []

    class Slow(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            if latency:
                clock.advance(latency.pop())
            return await super().all_state(org, ns)

    compute = index_status._repo_status

    async def counted(cfg: Any, **read: Any) -> Any:
        computed.append(cfg.namespace)
        return await compute(cfg, **read)

    monkeypatch.setattr(index_status, "CodeRepo", Slow)
    monkeypatch.setattr(index_status, "_repo_status", counted)
    ask = CodeIndexStatusInput()
    await index_status.handle_code_index_status(ask)
    clock.advance(19)
    await index_status.handle_code_index_status(ask)
    assert len(computed) == 1
    clock.advance(1)
    await index_status.handle_code_index_status(ask)
    assert len(computed) == 2


@pytest.mark.asyncio
async def test_a_status_is_the_repository_org_s_work_whoever_starts_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every caller of the repository shares its status, so the computation sends the
    repository's org's quota key and counts under that org's key in the pools' tenant
    reserve, also when a caller of another org starts it, and the caller keeps its own
    keys. Fails when the computation keeps the starting caller's tenant key: the
    repository's org's reads would then count against the caller's org in the tenant
    reserve."""
    import asyncio

    from server.code.api.models_status import CodeIndexStatusInput
    from server.core import ch, tenant_pool

    seen: list[tuple[str, str]] = []
    compute = index_status._repo_status

    async def noted(cfg: Any, **read: Any) -> Any:
        seen.append((ch.quota_key_var.get(), tenant_pool.current_key()))
        return await compute(cfg, **read)

    monkeypatch.setattr(index_status, "_repo_status", noted)

    async def call() -> tuple[str, str]:
        ch.set_quota_key("other-org:alice")
        tenant_pool.set_key("other-org")  # as the caller's tenant slot sets it
        await index_status.handle_code_index_status(CodeIndexStatusInput())
        return ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(call()) == ("other-org:alice", "other-org")
    assert seen == [("clickhouse:", "clickhouse")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary", "extra", "excluded", "go_warning"),
    [
        (
            "typescript",
            [],
            ["go"],
            "scip-go is detected for this tree but not selected; removing go from "
            "scip_excluded_producers selects it.",
        ),
        (
            "typescript",
            ["go"],
            ["go"],
            "scip-go is available for this tree but has not run (code_scip_go_delta).",
        ),
        (
            "typescript",
            [],
            [],
            "scip-go is available for this tree but has not run (code_scip_go_delta).",
        ),
        ("", [], [], "scip-go is available for this tree but has not run (code_scip_go_delta)."),
    ],
    ids=["excluded", "extra-producer", "tree", "inferred"],
)
async def test_index_status_reports_whether_a_detected_tier_is_selected(
    monkeypatch: pytest.MonkeyPatch,
    primary: str,
    extra: list[str],
    excluded: list[str],
    go_warning: str,
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    class MixedTree(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return _with_tree(org, ns, dict(_STATE), {"package.json", "tools/go.mod"})

    monkeypatch.setattr(index_status, "CodeRepo", MixedTree)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {
                    "namespace": "code-clickhouse",
                    "scip_producer": primary,
                    "scip_extra_producers": extra,
                    "scip_excluded_producers": excluded,
                }
            ]
        ),
    )

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["go", "typescript"]
    assert [warning for warning in out.quality_warnings if warning.startswith("scip-go")] == [
        go_warning
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("storage", "watermark", "apply", "go_warnings"),
    [
        (
            "chdb",
            False,
            False,
            [
                "scip-go is switched off here (LOOM_CODE_SCIP_GO_DELTA_ENABLED); "
                "set it to true where scip-go is installed."
            ],
        ),
        (
            "chdb",
            True,
            False,
            [
                "scip-go is switched off here (LOOM_CODE_SCIP_GO_DELTA_ENABLED); "
                "set it to true where scip-go is installed."
            ],
        ),
        # An upload code_scip_apply applies moves the tier's watermark: it is current.
        ("chdb", True, True, []),
        # With no watermark, no upload has been applied: the note names the upload path.
        (
            "chdb",
            False,
            True,
            [
                "scip-go is switched off here (LOOM_CODE_SCIP_GO_DELTA_ENABLED) and no "
                "scip-go index uploaded through code.scip_ingest has been applied yet; "
                "upload one (code.scip_status shows a batch already sent) or set the switch "
                "to true where scip-go is installed."
            ],
        ),
        # A web pod with the tier off cannot tell whether a workers pod runs it.
        (
            "clickhouse",
            False,
            False,
            ["scip-go is available for this tree but has not run (code_scip_go_delta)."],
        ),
        (
            "clickhouse",
            False,
            True,
            ["scip-go is available for this tree but has not run (code_scip_go_delta)."],
        ),
    ],
    ids=[
        "lite",
        "lite-upgraded",
        "lite-uploads",
        "lite-uploads-pending",
        "server",
        "server-uploads",
    ],
)
async def test_lite_names_the_switch_of_a_go_tier_it_does_not_run(
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    watermark: bool,
    apply: bool,
    go_warnings: list[str],
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    class GoTree(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            go = {"scip_commit_go": {"value": "d" * 40, "detail": "", "updated_at": "x"}}
            return _with_tree(org, ns, {**_STATE, **(go if watermark else {})}, {"go.mod"})

    monkeypatch.setattr(index_status, "CodeRepo", GoTree)
    monkeypatch.setattr(settings, "storage", storage)
    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", False)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", apply)
    monkeypatch.setattr(settings, "code_repos_json", '[{"namespace": "code-clickhouse"}]')

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["go"]
    assert [w for w in out.quality_warnings if w.startswith("scip-go")] == go_warnings


class _MavenTree(_FakeRepo):
    """A tree with a root pom.xml, which calls for the jvm tier, published with the head as
    the ingest pass does."""

    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        return _with_tree(org, ns, dict(_STATE), {"pom.xml"})

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return {"pom.xml"}

    async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
        return []


_JVM_NOT_RUN = (
    "scip-java is available for this tree but has not run (code_scip_jvm_delta, code_scip_apply)."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("storage", ["clickhouse", "chdb"])
@pytest.mark.parametrize("named", ["scip_producer", "scip_extra_producers"])
async def test_a_named_tier_that_has_not_run_is_warned_about_without_a_root_build_file(
    monkeypatch: pytest.MonkeyPatch, storage: str, named: str
) -> None:
    """The one build file is `module/pom.xml`, so the tree does not call for the jvm tier.
    The entry names it, its card shows, and the status says why it holds nothing."""
    from server.code.api.models_status import CodeIndexStatusInput

    class NestedPom(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            # the ingest pass looks for a pom.xml at the root alone
            return _with_tree(org, ns, dict(_STATE), {"README.md"})

    monkeypatch.setattr(index_status, "CodeRepo", NestedPom)
    monkeypatch.setattr(settings, "storage", storage)
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", False)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", False)
    entry = {"namespace": "code-clickhouse", named: "jvm" if named == "scip_producer" else ["jvm"]}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == [] and out.compiler_tier_rules == {"jvm": named}
    assert "jvm" in {t.producer for t in out.compiler_tiers}
    [warning] = [w for w in out.quality_warnings if w.startswith("scip-java")]
    assert ("has not run" if storage == "clickhouse" else "is switched off here") in warning


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
async def test_the_jvm_card_names_both_workers_that_move_its_watermark(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """An entry naming jvm gets the jvm card: the worker's per-merge delta and the
    uploads code_scip_apply applies both move scip_commit_jvm. A web pod cannot tell
    whether a workers pod runs the tier, so with no watermark the warning says it has
    not run, whatever this pod's switch says."""
    from server.code.api.models_status import CodeIndexStatusInput

    monkeypatch.setattr(index_status, "CodeRepo", _MavenTree)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", enabled)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", True)
    monkeypatch.setattr(
        settings, "code_repos_json", '[{"namespace": "code-clickhouse", "scip_producer": "jvm"}]'
    )

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    [card] = [t for t in out.compiler_tiers if t.producer == "jvm"]
    assert card.primary and card.watermark_key == "scip_commit_jvm"
    assert card.workers == ["code_scip_jvm_delta", "code_scip_apply"]
    assert card.label == "Java / Kotlin / Scala"
    assert card.note == (
        "Per-merge delta in the tier's working tree, one build per Maven, Gradle or sbt root "
        "the window touches; a first run indexes the tree. Uploads through code.scip_ingest "
        "move it too."
    )
    assert [w for w in out.quality_warnings if w.startswith("scip-java")] == [_JVM_NOT_RUN]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("apply", "note"),
    [
        (
            False,
            "scip-java is switched off here (LOOM_CODE_SCIP_JVM_DELTA_ENABLED); "
            "set it to true where scip-java is installed.",
        ),
        (
            True,
            "scip-java is switched off here (LOOM_CODE_SCIP_JVM_DELTA_ENABLED) and no "
            "scip-java index uploaded through code.scip_ingest has been applied yet; "
            "upload one (code.scip_status shows a batch already sent) or set the switch "
            "to true where scip-java is installed.",
        ),
    ],
    ids=["lite", "lite-uploads"],
)
async def test_lite_names_the_switch_of_a_jvm_tier_it_does_not_run(
    monkeypatch: pytest.MonkeyPatch, apply: bool, note: str
) -> None:
    """A root pom.xml calls for the jvm tier, whose worker Lite keeps off: the note
    names its switch as every other tier's does, and the upload path where
    code_scip_apply runs."""
    from server.code.api.models_status import CodeIndexStatusInput

    monkeypatch.setattr(index_status, "CodeRepo", _MavenTree)
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", False)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", apply)
    monkeypatch.setattr(settings, "code_repos_json", '[{"namespace": "code-clickhouse"}]')

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["jvm"]
    assert [w for w in out.quality_warnings if w.startswith("scip-java")] == [note]


@pytest.mark.asyncio
async def test_jvm_status_during_a_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker cleared the watermark to rebuild every root after the root rules rose:
    until that pass ends the entry reads as before its first pass, the watermark's
    detail says why, and the note it rebuilds for still stands."""
    from datetime import UTC, datetime

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.domain.index import tier_health

    note = tier_health.unavailable(
        None,
        "jvm",
        "g (gradle: not built by this Loom version)",
        datetime(2026, 9, 8, 9, tzinfo=UTC),
        kind="jvm_not_built",
    )
    monkeypatch.setitem(
        _STATE, "tier_health:jvm", {"value": note.to_json(), "detail": "", "updated_at": "x"}
    )
    monkeypatch.setitem(
        _STATE,
        "scip_commit_jvm",
        {"value": "", "detail": "note inputs changed", "updated_at": "2026-09-08 09:00:00"},
    )
    monkeypatch.setattr(index_status, "CodeRepo", _MavenTree)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "code_scip_apply_enabled", True)
    monkeypatch.setattr(
        settings, "code_repos_json", '[{"namespace": "code-clickhouse", "scip_producer": "jvm"}]'
    )

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert _JVM_NOT_RUN in out.quality_warnings
    assert out.state["scip_commit_jvm"]["detail"] == "note inputs changed"
    [held] = [t for t in out.tier_health if t.tier == "jvm"]
    assert (held.state, held.kind) == ("unavailable", "jvm_not_built")


def test_lite_names_both_switches_of_the_cpp_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(settings, "code_scip_delta_enabled", False)
    monkeypatch.setattr(settings, "code_scip_full_enabled", False)
    assert index_status._switched_off_notes(applies_uploads=False)["clang"] == (
        "scip-clang is switched off here (LOOM_CODE_SCIP_DELTA_ENABLED and "
        "LOOM_CODE_SCIP_FULL_ENABLED); set them to true where scip-clang is installed."
    )
    assert index_status._switched_off_notes(applies_uploads=True)["clang"] == (
        "scip-clang is switched off here (LOOM_CODE_SCIP_DELTA_ENABLED and "
        "LOOM_CODE_SCIP_FULL_ENABLED) and no scip-clang index uploaded through "
        "code.scip_ingest has been applied yet; upload one (code.scip_status shows a batch "
        "already sent) or set the switches to true where scip-clang is installed."
    )


@pytest.mark.asyncio
async def test_index_status_names_the_rule_behind_each_compiler_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from server.code.api.models_status import CodeIndexStatusInput

    class MixedTree(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return _with_tree(
                org, ns, dict(_STATE), {"package.json", "pyproject.toml", "tools/go.mod"}
            )

    entry = {
        "namespace": "code-clickhouse",
        "scip_producer": "clang",
        "scip_extra_producers": ["typescript"],
        "scip_excluded_producers": ["python"],
    }
    monkeypatch.setattr(index_status, "CodeRepo", MixedTree)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["go", "typescript", "python"]
    assert out.compiler_tier_rules == {
        "clang": "scip_producer",
        "typescript": "scip_extra_producers",
        "go": "tree",
        "python": "scip_excluded_producers",
    }
    # the excluded tier is no readiness gap, only a note on how to select it
    assert [w for w in out.quality_warnings if w.startswith("scip-")] == [
        "scip-go is available for this tree but has not run (code_scip_go_delta).",
        "scip-typescript is available for this tree but has not run (code_scip_ts_delta).",
        "scip-python is detected for this tree but not selected; removing python from "
        "scip_excluded_producers selects it.",
    ]


@pytest.mark.asyncio
async def test_a_producer_that_names_no_tier_is_not_reported_as_an_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`scip_producer: none` turns the tree's tiers off, so no exclusion list names them and
    no warning tells the operator to edit one."""
    from server.code.api.models_status import CodeIndexStatusInput

    class PythonTree(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return _with_tree(org, ns, dict(_STATE), {"pyproject.toml"})

    entry = {"namespace": "code-clickhouse", "scip_producer": "none"}
    monkeypatch.setattr(index_status, "CodeRepo", PythonTree)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["python"]
    assert not [w for w in out.quality_warnings if "scip_excluded_producers" in w]
    assert "scip_excluded_producers" not in out.compiler_tier_rules.values()
    assert out.compiler_tier_rules == {"none": "scip_producer", "python": "scip_producer_none"}
    assert not [w for w in out.quality_warnings if w.startswith("scip-python")]


@pytest.mark.asyncio
async def test_a_tier_excluded_after_it_ran_holds_back_no_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Go indexed up to A before the entry excluded it. Its watermark stays at A and
    never moves, so a commit the fast and Python tiers hold at B is ready."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors

    a, b = "a" * 40, "b" * 40

    class GoLeftBehind(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            state = {
                "git_head": {"value": b},
                "scip_commit_py": {"value": b},
                "scip_commit_go": {"value": a},
            }
            return _with_tree(org, ns, state, {"go.mod", "pyproject.toml"})

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    entry = {
        "namespace": "code-clickhouse",
        "scip_producer": "python",
        "scip_excluded_producers": ["go"],
    }
    monkeypatch.setattr(index_status, "CodeRepo", GoLeftBehind)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=b))

    assert out.compiler_tier_rules["go"] == "scip_excluded_producers"
    assert out.commit_coverage is not None
    assert (out.commit_coverage.ready, out.commit_coverage.waiting_on) == (True, [])
    assert [t.producer for t in out.compiler_tiers] == ["python"]


@pytest.mark.asyncio
@pytest.mark.parametrize("go_worker", [False, True], ids=["go-off", "go-on"])
async def test_a_tier_the_entry_excludes_gets_no_worker_advice_with_a_watermark_left(
    monkeypatch: pytest.MonkeyPatch, go_worker: bool
) -> None:
    """Loom Lite with uploads off. The entry names Python and excludes Go, and Go's watermark
    is left from a run before the exclusion. No warning asks for the Go worker's switch,
    which would run no Go for this entry, in the cached status or a commit answer."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.settings import LITE_DEFAULTS

    a = "a" * 40

    class GoLeft(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            state = {
                "git_head": {"value": a},
                "scip_commit_py": {"value": a},
                "scip_commit_go": {"value": a},
            }
            return _with_tree(org, ns, state, {"go.mod", "pyproject.toml"})

    entry = {
        "namespace": "code-clickhouse",
        "scip_producer": "python",
        "scip_excluded_producers": ["go"],
    }
    monkeypatch.setattr(index_status, "CodeRepo", GoLeft)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(settings, "storage", "chdb")
    for name, value in LITE_DEFAULTS.items():
        if name.startswith("code_scip_") and name.endswith("_enabled"):
            monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", False)
    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", go_worker)
    index_status.reset_repo_status_cache()
    for commit in ("", a):
        out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=commit))
        assert out.compiler_tier_rules["go"] == "scip_excluded_producers"
        assert not [w for w in out.quality_warnings if "scip-go" in w], out.quality_warnings


@pytest.mark.asyncio
async def test_a_tier_whose_last_build_file_went_holds_back_no_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clang entry's tree called for Go at A, and B removed its last go.mod. The Go
    worker stops with its watermark at A, so a commit the fast and C++ tiers hold at B
    is ready."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors
    from server.code.app.index.producer_inference import worker_owns
    from server.code.domain.index.repos import repo_for_namespace

    a, b = "a" * 40, "b" * 40

    class GoModGone(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            state = {
                "git_head": {"value": b},
                "scip_commit": {"value": b},
                "scip_commit_go": {"value": a},
            }
            return _with_tree(org, ns, state, {"CMakeLists.txt"})

        async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
            state = await self.all_state(org, ns)
            return {k: str(state[k]["value"]) for k in keys if k in state}

        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            return {"CMakeLists.txt"}

        async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
            return []

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    entry = {"namespace": "code-clickhouse", "scip_producer": "clang"}
    monkeypatch.setattr(index_status, "CodeRepo", GoModGone)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=b))

    cfg = repo_for_namespace(out.org, out.namespace)
    monkeypatch.setattr(_FakeGit, "tip", b)  # the branch tip is the head: no tip tree to read
    assert cfg is not None and not await worker_owns(GoModGone(), cfg, "go")
    assert out.commit_coverage is not None
    assert (out.commit_coverage.ready, out.commit_coverage.waiting_on) == (True, [])
    assert [t.producer for t in out.compiler_tiers] == ["clang"]


@pytest.mark.asyncio
async def test_a_previous_build_ingesting_the_next_commit_does_not_make_the_head_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A has a go.mod and Go has indexed only up to the commit before it. A previous build
    ingests B, which deletes the go.mod, and writes B's file rows before it publishes
    anything. The commit at A waits for Go on the tree published with A."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors

    before, a = "9" * 40, "a" * 40

    class NextCommitLanding(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            state = {
                "git_head": {"value": a},
                "scip_commit": {"value": a},
                "scip_commit_go": {"value": before},
            }
            return _with_tree(org, ns, state, {"CMakeLists.txt", "go.mod"})

        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            return {"CMakeLists.txt"}  # B's rows: the go.mod is tombstoned

        async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
            return []

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    entry = {"namespace": "code-clickhouse", "scip_producer": "clang"}
    monkeypatch.setattr(index_status, "CodeRepo", NextCommitLanding)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=a))

    assert out.commit_coverage is not None and not out.commit_coverage.ready
    assert out.commit_coverage.waiting_on == ["Go"]
    assert [t.producer for t in out.compiler_tiers] == ["clang", "go"]


@pytest.mark.asyncio
async def test_a_head_with_no_published_tree_keeps_every_tier_the_entry_may_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer that publishes no tree (a previous build, a reset) moved the head. Without
    the head's tree the status cannot tell that Go stopped or that a build file for a tier
    that never ran came, so the commit waits on every tier rather than answering ready
    early."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors

    a, b = "a" * 40, "b" * 40

    class TreeUnread(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return {
                "git_head": {"value": b},
                "scip_commit": {"value": b},
                "scip_commit_go": {"value": a},
                "tree_producers": {"value": f"{a}:{_scope(org, ns)}:clang"},
            }

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    entry = {"namespace": "code-clickhouse", "scip_producer": "clang"}
    monkeypatch.setattr(index_status, "CodeRepo", TreeUnread)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=b))

    assert out.compiler_candidates == []
    assert [t.producer for t in out.compiler_tiers] == [
        "clang",
        "typescript",
        "go",
        "python",
        "jvm",
    ]
    assert out.commit_coverage is not None
    assert out.commit_coverage.waiting_on == [
        "TypeScript / JavaScript",
        "Go",
        "Python",
        "Java / Kotlin / Scala",
    ]


@pytest.mark.asyncio
async def test_a_commit_is_judged_on_the_tiers_the_tree_calls_for_now_not_the_cached_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A head that drops the go.mod, then one that brings it back, changes whether its
    commit waits on Go at the next call, while the status at the head before is still
    cached."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors

    a = "a" * 40
    head = "b" * 40
    tree = {"CMakeLists.txt", "go.mod"}

    class GoModComesAndGoes(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            state = {
                "git_head": {"value": head},
                "scip_commit": {"value": head},
                "scip_commit_go": {"value": a},
            }
            return _with_tree(org, ns, state, tree)

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    entry = {"namespace": "code-clickhouse", "scip_producer": "clang"}
    monkeypatch.setattr(index_status, "CodeRepo", GoModComesAndGoes)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    async def answer() -> Any:
        out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=head))
        assert out.commit_coverage is not None
        return out

    # the selection fields and the warnings follow the same tree as the coverage
    out = await answer()
    assert out.commit_coverage.waiting_on == ["Go"]
    assert out.compiler_candidates == ["go", "clang"]
    assert out.compiler_tier_rules == {"clang": "scip_producer", "go": "tree"}
    tree.discard("go.mod")
    head = "c" * 40
    out = await answer()
    assert out.commit_coverage.waiting_on == []
    assert out.compiler_candidates == ["clang"]
    assert out.compiler_tier_rules == {"clang": "scip_producer"}
    tree.add("go.mod")  # Go resumes from its watermark at A
    head = "d" * 40
    assert (await answer()).commit_coverage.waiting_on == ["Go"]


@pytest.mark.asyncio
async def test_a_full_commit_answer_shows_the_state_it_was_judged_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status at B is cached when C lands and drops the last go.mod. The full answer for
    C names one head and one tree throughout, and so does the cached status after it."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors
    from server.code.app.index.producer_inference import TREE_KEY

    b, c = "b" * 40, "c" * 40
    tree = {"CMakeLists.txt", "go.mod"}
    rows: dict[str, dict[str, Any]] = {
        "git_head": {"value": b},
        "scip_commit": {"value": b},
        "pr_cursor": {"value": "7"},
        "last_refresh_at": {"value": "t1", "detail": "one"},
        "dependents_pending": {"value": "3"},
        index_status.STATUS_SNAPSHOT_KEY: {"value": "{}"},
    }

    class Moves(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            if not rows:
                raise RuntimeError("no replica answers")
            return _with_tree(org, ns, dict(rows), tree)

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    entry = {"namespace": "code-clickhouse", "scip_producer": "clang"}
    monkeypatch.setattr(index_status, "CodeRepo", Moves)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    async def full(commit: str = "") -> Any:
        return await index_status.handle_code_index_status(
            CodeIndexStatusInput(commit=commit, brief=False)
        )

    def says(out: Any, head: str, tiers: str) -> None:
        assert out.git_head == out.state["git_head"]["value"] == head
        published = out.state[TREE_KEY]["value"]
        assert published.startswith(f"{head}:") and published.endswith(f":{tiers}")
        assert out.compiler_candidates == tiers.split(",")
        assert out.state["scip_commit"]["value"] == out.scip_commit
        assert index_status.STATUS_SNAPSHOT_KEY not in out.state

    says(await full(), b, "go,clang")
    tree.discard("go.mod")
    rows["git_head"] = rows["scip_commit"] = {"value": c}
    rows["last_refresh_at"] = {"value": "t2", "detail": "two"}
    rows["pr_cursor"] = {"value": "8"}
    del rows["dependents_pending"]
    out = await full(c)
    says(out, c, "clang")
    assert (out.pr_cursor, out.state["pr_cursor"]["value"]) == ("8", "8")
    assert (out.last_refresh_at, out.last_refresh_detail) == ("t2", "two")
    says(await full(), b, "go,clang")  # the kept status is another call's, and stays whole
    rows.clear()  # a failed read: every part of the answer is the kept one's
    says(await full(b), b, "go,clang")


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", [[], ["go"]], ids=["runs", "excluded"])
async def test_a_warning_about_a_tier_the_tree_no_longer_calls_for_goes_with_it(
    monkeypatch: pytest.MonkeyPatch, excluded: list[str]
) -> None:
    """Go has never run. The cached status warns about it, or notes it when the entry
    excludes it, while the tree has a go.mod. A commit asked after the last go.mod went is
    answered without either."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors

    tree = {"CMakeLists.txt", "go.mod"}

    class GoModGoes(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return _with_tree(
                org, ns, {"git_head": {"value": head}, "scip_commit": {"value": head}}, tree
            )

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    head = "b" * 40
    entry = {
        "namespace": "code-clickhouse",
        "scip_producer": "clang",
        "scip_excluded_producers": excluded,
    }
    monkeypatch.setattr(index_status, "CodeRepo", GoModGoes)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=head))
    assert [w for w in out.quality_warnings if w.startswith("scip-go")]
    tree.discard("go.mod")
    head = "c" * 40
    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=head))
    assert out.compiler_candidates == ["clang"]
    assert not [w for w in out.quality_warnings if w.startswith("scip-go")]


@pytest.mark.asyncio
async def test_a_poller_reads_the_published_tree_not_the_live_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit poll and the status take the tree from the row published with the head and
    never read the live paths, which a writer of the next commit may have changed."""
    import json

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import mirrors

    reads: list[str] = []

    class CountedTree(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return _with_tree(org, ns, dict(_STATE), {"CMakeLists.txt", "go.mod"})

        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            reads.append(ns)
            return {"CMakeLists.txt"}

        async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
            reads.append(ns)
            return []

    async def no_mirror(cfg: Any, **_: Any) -> tuple[str, str]:
        return "", "no mirror here"

    entry = {"namespace": "code-clickhouse", "scip_producer": "clang"}
    monkeypatch.setattr(index_status, "CodeRepo", CountedTree)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(mirrors, "history_dir", no_mirror)

    for _ in range(3):
        out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit="a" * 40))
        assert out.compiler_candidates == ["go", "clang"]
    assert reads == []


@pytest.mark.asyncio
async def test_index_status_uses_repo_entry_branch_not_scalar() -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    out = await index_status.handle_code_index_status(
        CodeIndexStatusInput(org="clickhouse", namespace="code-clickhouse-25-8")
    )
    assert out.branch == "25.8"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org", "ns"),
    [("other-org", "code-clickhouse"), ("clickhouse", "code-unlisted")],
    ids=["other_org", "same_org"],
)
async def test_index_status_of_a_namespace_no_entry_indexes_names_no_repository(
    org: str, ns: str
) -> None:
    """The scalar entry's repository and branch (`LOOM_CODE_*`) belong to its own
    namespace, not to one no entry indexes, and a commit check of one names why it reads
    no mirror."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index.mirrors import NO_ENTRY_MIRROR

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(org=org, namespace=ns))
    assert (out.org, out.namespace, out.repo, out.branch) == (org, ns, "", "")
    out = await index_status.handle_code_index_status(
        CodeIndexStatusInput(org=org, namespace=ns, commit="b" * 40)
    )
    assert out.commit_coverage is not None
    assert out.commit_coverage.waiting_on == [f"commit not checked: {NO_ENTRY_MIRROR}"]


@pytest.mark.asyncio
async def test_index_status_survives_missing_clone(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.code.app.index.gitrepo as gitrepo
    from server.code.api.models_status import CodeIndexStatusInput

    async def _boom(git_dir: str, branch: str) -> str:
        raise RuntimeError("no such dir")

    monkeypatch.setattr(gitrepo, "head_sha", _boom)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.clone_head == "" and out.fast_tier_lag == -1
    assert out.git_head == "a" * 40  # watermarks still render


class _Auth:
    """Minimal AuthInfo stand-in: readable set drives check_authorized."""

    def __init__(self, readable: set[str], admin: bool = False, org: str = "clickhouse"):
        self.readable = readable
        self.admin = admin
        self.org = org

    def has_role(self, required: Role) -> bool:
        return self.admin and required.value <= Role.ADMIN.value


async def _directory_state(auth: Any) -> Any:
    """The listing's one directory read, giving each entry its rule; one with none read
    is not listed to a caller who may not read it."""
    rules = {("clickhouse", ns): "approval" for ns in ("code-clickhouse", "code-clickhouse-25-8")}
    return repos._DirectoryState(rules, dict.fromkeys(rules, "code"), {}, {}, None)


@pytest.mark.asyncio
async def test_code_repos_filters_to_readable_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.auth.authz as authz
    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput

    async def _check(auth, required_role, org=None, namespace=None, **_kw):
        if namespace not in auth.readable:
            raise PermissionError("nope")

    monkeypatch.setattr(authz, "check_authorized", _check)
    monkeypatch.setattr(repos, "_repo_directory_state", _directory_state)
    monkeypatch.setattr(actx, "current_auth", lambda: _Auth({"code-clickhouse-25-8"}))
    out = await repos.handle_code_repos(CodeReposInput())
    # The entry this caller may read carries its index data;
    # the one it may still ask to join is listed request-only — name and
    # branch, nothing from the index.
    by_ns = {r.namespace: r for r in out.repos}
    assert set(by_ns) == {"code-clickhouse", "code-clickhouse-25-8"}
    ok = by_ns["code-clickhouse-25-8"]
    assert ok.readable and ok.branch == "25.8" and ok.fast_tier_lag == 2
    assert ok.indexed_at == "2026-09-08 10:00:00"
    ask = by_ns["code-clickhouse"]
    assert ask.readable is False and ask.git_head == "" and ask.counts == {}


@pytest.mark.asyncio
async def test_code_repos_refuses_the_whole_listing_before_it_builds_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing with a status that is refused its slot answers 503 OVERLOADED (`reason`
    `status_busy`) once its warm-ups have ended, before it builds a row: the entry listed
    before the refused one has a kept status, and gets no row either. With the slots free
    again the same call builds a row for each entry."""
    import asyncio
    from types import SimpleNamespace

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput
    from server.core import ttl_cache
    from server.core.errors import OverloadedError
    from server.core.tenant_pool import TenantPool
    from tests.unit.clock_fake import ManualClock, idle_time

    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    rows: list[str] = []

    class Counted(repos.CodeRepoSummary):
        def __init__(self, **fields: Any) -> None:
            rows.append(fields["namespace"])
            super().__init__(**fields)

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(repos, "CodeRepoSummary", Counted)
    monkeypatch.setattr(repos, "_default_branches", _no_branches)
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    # the first entry's status is kept, so only the second one's is computed
    await index_status.handle_code_index_status(CodeIndexStatusInput())
    busy = TenantPool(lambda: 1)
    assert busy.take("held")  # no free slot
    monkeypatch.setattr(index_status, "_status_slots", busy)
    ask = CodeReposInput(org="clickhouse")
    with idle_time(asyncio.get_running_loop(), clock):
        with pytest.raises(OverloadedError) as refused:
            await repos.handle_code_repos(ask)
    assert refused.value.status_code == 503
    assert refused.value.extra == {"retry_after_s": 1, "reason": "status_busy"}
    assert rows == []
    monkeypatch.setattr(index_status, "_status_slots", TenantPool(lambda: 2))
    await repos.handle_code_repos(ask)
    assert rows == ["code-clickhouse", "code-clickhouse-25-8"]
    index_status.reset_repo_status_cache()  # statuses dated on this test's clock


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("fatal: unable to access 'https://other-org.example/x.git/'", "git clone failed"),
        ("clone failed: PermissionError: [Errno 13] /srv/loom/x.git", "git clone failed"),
        ("bwrap: Can't mount proc on /srv/loom/sandbox/newroot/proc", "git clone failed"),
        ("git clone failed (exit 128)", "git clone failed (exit 128)"),
        ("clone failed: PermissionError", "clone failed: PermissionError"),
        ("clone timed out; retrying next pass", "clone timed out; retrying next pass"),
        ("RuntimeError", "git clone failed"),  # a raised job's kind is never a stage reason
        ("cancelled", "git clone failed"),
        ("ERROR: Repository not found.", "git clone failed"),
        ("FATAL: remote rejected ssh://git@10.0.0.7/acme.git", "git clone failed"),
        (
            "repository job refused: LOOM_CODE_SANDBOX_REQUIRED is set and the sandbox "
            "cannot run here (the 'sandbox probe failed' warning says why)",
            "repository job refused: LOOM_CODE_SANDBOX_REQUIRED is set and the sandbox "
            "cannot run here (the 'sandbox probe failed' warning says why)",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_stored_clone_reason_is_shown_only_in_a_shape_this_build_writes(
    monkeypatch: pytest.MonkeyPatch, stored: str, shown: str
) -> None:
    """`code.repos` and `code.index_status` return the bootstrap stage's JSON detail;
    a reason an older build wrote (git's stderr, a path) reads as the fixed reason."""
    import json

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput

    detail = json.dumps({"reason": stored})
    monkeypatch.setitem(
        _STATE, "bootstrap_stage", {"value": "error", "detail": detail, "updated_at": "x"}
    )
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    listed = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert json.loads(listed.repos[0].stage_detail) == {"reason": shown}
    index_status.reset_repo_status_cache()
    status = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert json.loads(status.state["bootstrap_stage"]["detail"]) == {"reason": shown}


# A value no service issued, standing where a token would.
_FAKE_TOKEN = "EXAMPLE-NOT-A-SECRET"


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            f"https://ci-login:{_FAKE_TOKEN}@git.example/acme/x.git",
            "https://git.example/acme/x.git",
        ),
        (f"https://{_FAKE_TOKEN}@git.example/acme/x.git", "https://git.example/acme/x.git"),
        (f"ssh://ci-login:{_FAKE_TOKEN}@git.example/acme/x.git", "ssh://git.example/acme/x.git"),
        ("ssh://ci-login@git.example/acme/x.git", "ssh://git.example/acme/x.git"),
        ("https://git.example/acme/x.git", "https://git.example/acme/x.git"),
        ("git@github.com:acme/x.git", "git@github.com:acme/x.git"),
        ("/srv/mirrors/x.git", "/srv/mirrors/x.git"),
        ("local/0123456789/x", "local/0123456789/x"),  # the name of an entry added by path
    ],
)
@pytest.mark.asyncio
async def test_a_stored_remote_is_shown_without_the_user_info_of_its_url(
    monkeypatch: pytest.MonkeyPatch, stored: str, shown: str
) -> None:
    """`code.index_status` returns the `repo_remote` state, and it and `code.repos` the
    detail of the `cloning` stage. A URL an older build stored with user info, which can
    be a credential, reads without it in both; any other remote reads as stored."""
    import json

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput

    detail = json.dumps({"remote": stored})
    monkeypatch.setitem(_STATE, "repo_remote", {"value": stored, "detail": "", "updated_at": "x"})
    monkeypatch.setitem(
        _STATE, "bootstrap_stage", {"value": "cloning", "detail": detail, "updated_at": "x"}
    )
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    listed = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert json.loads(listed.repos[0].stage_detail) == {"remote": shown}
    index_status.reset_repo_status_cache()
    status = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert status.state["repo_remote"]["value"] == shown
    assert json.loads(status.state["bootstrap_stage"]["detail"]) == {"remote": shown}
    answered = listed.model_dump_json() + status.model_dump_json()
    assert _FAKE_TOKEN not in answered and "ci-login" not in answered


@pytest.mark.asyncio
async def test_loom_code_stats_prints_a_stored_remote_without_the_user_info_of_its_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom code stats` prints the stored `repo_remote` with the user info of
    its URL, or another state value in another text than the stored one: the command
    reads the rows `code.index_status` returns, and its output is copied from a
    terminal."""
    import argparse

    import server.core.ch as ch_mod
    from server.cli import code_maintenance

    async def _connected(*_args: Any, **_kw: Any) -> None:
        return None

    stored = f"https://ci-login:{_FAKE_TOKEN}@git.example/acme/x.git"
    monkeypatch.setitem(_STATE, "repo_remote", {"value": stored, "detail": "", "updated_at": "x"})
    monkeypatch.setattr(code_maintenance, "connect_declared", _connected)
    monkeypatch.setattr(code_maintenance, "_identity", lambda args: ("clickhouse", "code-x"))
    monkeypatch.setattr(ch_mod, "get_client", lambda: None)
    monkeypatch.setattr(cr, "CodeRepo", _FakeRepo)
    assert await code_maintenance._stats(argparse.Namespace()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"  {'repo_remote':24} https://git.example/acme/x.git  (x)" in lines
    assert f"  {'git_head':24} {'a' * 40}  (2026-09-08 10:00:00)" in lines
    assert not [line for line in lines if _FAKE_TOKEN in line or "ci-login" in line]


@pytest.mark.asyncio
async def test_a_failing_tier_carries_its_error_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """`code.index_status` and `code.repos` give a failing record the line of its error
    that says why; an ok record and a note give none."""
    from datetime import UTC, datetime

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.domain.index import tier_health

    at = datetime(2026, 9, 8, 10, tzinfo=UTC)
    out = (
        "harness exit 1: [ERROR] BUILD FAILURE\n"
        ">> jvm build failed: app: [ERROR] app/src/main/java/App.java:[3,1] cannot find symbol\n"
        "jvm harness: a build failed — nothing written, the window retries\n"
    )
    records = {
        "jvm": tier_health.failed(None, "jvm", out, at),
        "go": tier_health.unavailable(None, "go", "m: go mod download failed", at),
        "fetch": tier_health.recovered("fetch", at),
    }
    for tier, record in records.items():
        monkeypatch.setitem(
            _STATE, f"tier_health:{tier}", {"value": record.to_json(), "updated_at": "x"}
        )
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    expected = {
        "jvm": "app: [ERROR] app/src/main/java/App.java:[3,1] cannot find symbol",
        "go": "",
        "fetch": "",
    }
    assert tier_health.error_line("jvm_build", records["jvm"].error) == expected["jvm"]
    status = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert {t.tier: t.error_line for t in status.tier_health} == expected
    listed = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert {t.tier: t.error_line for t in listed.repos[0].tier_health} == expected


@pytest.mark.asyncio
async def test_code_repos_shows_unreadable_entries_to_flat_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.auth.authz as authz
    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput

    async def _check(auth, required_role, org=None, namespace=None, **_kw):
        if namespace not in auth.readable:
            raise PermissionError("nope")

    monkeypatch.setattr(authz, "check_authorized", _check)
    monkeypatch.setattr(repos, "_repo_directory_state", _directory_state)
    monkeypatch.setattr(actx, "current_auth", lambda: _Auth({"code-clickhouse-25-8"}, admin=True))
    out = await repos.handle_code_repos(CodeReposInput())
    by_ns = {r.namespace: r for r in out.repos}
    assert (
        by_ns["code-clickhouse-25-8"].readable and by_ns["code-clickhouse-25-8"].fast_tier_lag == 2
    )
    # visible but flagged, with no index data leaked (bootstrap-only shape)
    ur = by_ns["code-clickhouse"]
    assert ur.readable is False and ur.repo == "ClickHouse/ClickHouse" and ur.branch == "master"
    assert ur.git_head == "" and ur.counts == {}


@pytest.mark.asyncio
async def test_code_repos_lists_all_when_auth_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput

    monkeypatch.setattr(actx, "current_auth", lambda: None)
    out = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert [r.namespace for r in out.repos] == ["code-clickhouse", "code-clickhouse-25-8"]
    # The caller's own org is authz identity, not a filter: dev mode's "dev"
    # user (or a federated login) still sees the entries it may read.
    out = await repos.handle_code_repos(CodeReposInput(org="dev"))
    assert len(out.repos) == 2 and out.repos[0].org == "clickhouse"


@pytest.mark.asyncio
async def test_code_repos_is_org_level_viewer_op() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["code.repos"]
    # The listing is authorized per entry by the handler; a transport gate on the
    # default code namespace would refuse the whole page to anyone who has not
    # joined that one entry.
    assert op.required_role == Role.VIEWER and op.idempotent and op.skip_namespace_authz
    assert OPERATIONS_BY_NAME["code.context_packs"].required_role == Role.VIEWER


@pytest.mark.asyncio
async def test_context_packs_decorates_with_pr_history() -> None:
    from server.code.api.models_context import CodeContextPacksInput

    out = await ctx_mod.handle_code_context_packs(CodeContextPacksInput(limit=10))
    assert out.total == 1
    row = out.rows[0]
    assert row.pr_number == 7 and row.title == "Fix" and row.merge_commit_sha == "c" * 40
    assert row.merged_at.startswith("2026-09-08")


@pytest.mark.asyncio
async def test_coverage_groups_by_language_and_tier_with_timestamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_status import CodeCoverageInput

    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    out = await index_status.handle_code_coverage(CodeCoverageInput())
    assert out.as_of_commit == "a" * 40
    by = {row.lang: row for row in out.languages}
    assert [row.lang for row in out.languages] == ["cpp", "python", ""]  # most files first
    cpp = by["cpp"]
    assert cpp.files == 9983 and cpp.files_last_at == "2026-09-08 22:52:48"
    assert cpp.chunks_embedded == 155913 and cpp.chunks_described == 6587
    assert cpp.symbols_treesitter == 103718 and cpp.symbols_scip == 207238
    assert cpp.symbols_scip_last_at == "2026-09-08 21:31:14"
    py = by["python"]
    assert py.files_errored == 1 and py.symbols_scip == 19127 and py.symbols_treesitter == 0
    assert by[""].chunks == 66  # rows whose file is outside code_files
    assert [row.tier for row in out.languages] == ["compiler", "compiler", ""]
    assert out.text_languages == []
    assert {t.tier: t.edges for t in out.tiers} == {"treesitter": 206365, "scip": 1226159}
    assert out.pr_history_to == "2026-08-24 06:37:26" and out.pr_history_enabled is False
    assert out.summaries_last_at == ""  # epoch == unknown
    # the honesty column: what the index does not know, as shares
    assert out.gaps is not None
    assert out.gaps.functions_uncalled == 66788 and out.gaps.uncalled_share == 0.5449
    assert out.gaps.untested_share == 0.546 and out.gaps.no_symbols_share == 0.1285


async def _coverage_with(monkeypatch: pytest.MonkeyPatch, **cov: Any) -> Any:
    """`code.coverage` of the fake namespace whose published lists `cov` replaces."""
    from server.code.api.models_status import CodeCoverageInput

    class _Tree(_FakeRepo):
        async def coverage(self, org: str, ns: str) -> dict[str, Any]:
            return {**await _FakeRepo.coverage(self, org, ns), **cov}

    monkeypatch.setattr(index_status, "CodeRepo", _Tree)
    index_status.reset_repo_status_cache()
    return await index_status.handle_code_coverage(CodeCoverageInput())


def _files(*langs: str) -> list[dict[str, Any]]:
    return [
        {"lang": lang, "files": 10 - i, "errored": 0, "first_at": "", "last_at": ""}
        for i, lang in enumerate(langs)
    ]


@pytest.mark.asyncio
async def test_coverage_names_each_language_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    lists = {
        "files": _files("cpp", "python", "sql", "config", "text"),
        "chunks": [{"lang": "", "chunks": 66, "embedded": 0, "described": 0, "last_at": ""}],
        "symbols": [
            {"lang": "cpp", "tier": "scip", "symbols": 9, "last_at": ""},
            {"lang": "python", "tier": "treesitter", "symbols": 5, "last_at": ""},
            # compiler-tier symbols of a generated header outside the prefixes
            {"lang": "", "tier": "scip", "symbols": 3, "last_at": ""},
        ],
    }
    monkeypatch.setattr(settings, "code_sql_statement_records", False)
    out = await _coverage_with(monkeypatch, **lists)
    assert {row.lang: row.tier for row in out.languages} == {
        "cpp": "compiler",  # compiler-tier symbols present
        "python": "fast",  # a parser reads it, no compiler tier
        "sql": "text_search_only",  # line windows while statement records are off
        "config": "text_search_only",  # chunked for search and grep only
        "text": "text_search_only",
        "": "",  # chunks and symbols outside code_files
    }
    # statement records on: `parse_sql` reads every SQL file. Host islands on: they read
    # only the host files among the config files, so config stays text search only
    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    monkeypatch.setattr(settings, "code_host_islands", True)
    host_jobs = {"lang": "config", "tier": "treesitter", "symbols": 4, "last_at": ""}
    out = await _coverage_with(monkeypatch, **{**lists, "symbols": [*lists["symbols"], host_jobs]})
    tiers = {row.lang: row.tier for row in out.languages}
    assert (tiers["sql"], tiers["config"]) == ("fast", "text_search_only")


@pytest.mark.asyncio
async def test_coverage_lists_text_languages_by_display_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _coverage_with(
        monkeypatch,
        text_exts=[
            {"ext": ".txt", "files": 9},  # no language: not listed
            {"ext": ".dart", "files": 4},
            {"ext": ".ex", "files": 3},
            {"ext": ".exs", "files": 2},
        ],
    )
    assert [t.model_dump() for t in out.text_languages] == [
        {
            "name": "Elixir",
            "extensions": [".ex", ".exs"],
            "files": 5,
            "tier": "text_search_only",
            "next_step": "",
        },
        {
            "name": "Dart",
            "extensions": [".dart"],
            "files": 4,
            "tier": "text_search_only",
            "next_step": "",
        },
    ]


@pytest.mark.asyncio
async def test_a_text_language_a_jvm_upload_read_is_at_tier_compiler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scala files indexed before the Scala lane are text rows in code_files; a JVM-tier
    # upload gives them compiler symbols, which join to the text row. Scala is then read by
    # a compiler tier, the text row itself is not, and the fast tier has not re-read it yet;
    # a language no upload read stays text search only
    out = await _coverage_with(
        monkeypatch,
        files=_files("java", "text"),
        symbols=[
            {"lang": "java", "tier": "scip", "symbols": 40, "last_at": "", "exts": []},
            {"lang": "text", "tier": "scip", "symbols": 12, "last_at": "", "exts": [".scala"]},
            # parser-tier symbols in a text file are no compiler tier
            {"lang": "text", "tier": "treesitter", "symbols": 2, "last_at": "", "exts": [".dart"]},
        ],
        text_exts=[{"ext": ".scala", "files": 5}, {"ext": ".dart", "files": 3}],
    )
    tiers = {row.lang: row.tier for row in out.languages}
    assert (tiers["java"], tiers["text"]) == ("compiler", "text_search_only")
    assert [(t.name, t.tier) for t in out.text_languages] == [
        ("Scala (not re-read yet)", "compiler"),
        ("Dart", "text_search_only"),
    ]


@pytest.mark.asyncio
async def test_a_lane_language_s_text_rows_are_named_not_re_read_yet_once_it_parses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text_exts = [
        {"ext": ".cs", "files": 7},
        {"ext": ".kt", "files": 3},
        {"ext": ".kts", "files": 1},
        {"ext": ".swift", "files": 3},
        {"ext": ".scala", "files": 1},
        {"ext": ".sc", "files": 1},
        {"ext": ".dart", "files": 2},
    ]
    # this build reads C#, Kotlin, Swift and Scala: their text rows predate the lanes, and
    # the step re-reads them; it has no Dart lane, so the Dart files are a text-only
    # language like any other
    out = await _coverage_with(monkeypatch, text_exts=text_exts)
    csharp, kotlin, swift, dart, scala = out.text_languages
    assert (csharp.name, csharp.extensions, csharp.files) == ("C# (not re-read yet)", [".cs"], 7)
    assert csharp.next_step == (
        "loom code backfill --org clickhouse --namespace code-clickhouse --languages csharp --embed"
    )
    assert (kotlin.name, kotlin.extensions, kotlin.files) == (
        "Kotlin (not re-read yet)",
        [".kt", ".kts"],
        4,
    )
    assert kotlin.next_step.endswith("--languages kotlin --embed")
    assert (swift.name, swift.files) == ("Swift (not re-read yet)", 3)
    assert swift.next_step.endswith("--languages swift --embed")
    assert (scala.name, scala.extensions, scala.files) == (
        "Scala (not re-read yet)",
        [".scala", ".sc"],
        2,
    )
    assert scala.next_step.endswith("--languages scala --embed")
    assert (dart.name, dart.files, dart.next_step) == ("Dart", 2, "")


@pytest.mark.asyncio
async def test_published_row_without_text_exts_is_recomputed() -> None:
    """A row an older build published lacks `text_exts`: it is stale, so the reader computes
    once and publishes a row that carries them."""
    published: list[str] = []

    class _Repo(_FakeRepo):
        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            published.append(value)

    repo = _Repo()
    state = dict(_STATE)
    fp = cr.counts_fingerprint(state)
    cov = await repo.coverage("o", "n")
    row = {"value": json.dumps({"cov": cov, "gaps": {}}), "detail": fp}
    assert cr.parse_shared_coverage(row, fp) is not None
    del cov["text_exts"]
    old = {"value": json.dumps({"cov": cov, "gaps": {}}), "detail": fp}
    assert cr.parse_shared_coverage(old, fp) is None
    state["coverage"] = old
    got, _ = await index_status._coverage_cached(repo, "o", "n", state)
    assert got["text_exts"] == [] and len(published) == 1
    assert cr.parse_shared_coverage({"value": published[0], "detail": fp}, fp) is not None


def test_gaps_from_counts_handles_empty_namespace() -> None:
    from server.code.api.models_status import CodeCoverageGaps

    g = index_status.gaps_from_counts(CodeCoverageGaps, {})
    assert g.functions_scanned == 0 and g.uncalled_share == 0.0 and g.no_symbols_share == 0.0


@pytest.mark.asyncio
async def test_refresh_writes_last_refresh_breadcrumb(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_ingest import CodeRefreshInput
    from server.code.app.index import ingest_pass as worker_mod
    from server.code.app.index.pass_budget import CodeIngestResult
    from tests.unit.claims_fake import held_leases

    written: list[tuple[str, str, str]] = []

    class _R:
        async def get_state(self, org, ns, key):
            return "h"

        async def set_state(self, org, ns, key, value, detail=""):
            written.append((ns, key, detail))

    async def _pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        return CodeIngestResult()

    async def _no_links(org: str, ns: str, by: float) -> None:
        return None

    monkeypatch.setattr(refresh_mod, "CodeRepo", _R)
    monkeypatch.setattr(refresh_mod, "_settle_links", _no_links)
    held_leases(monkeypatch)
    monkeypatch.setattr(worker_mod, "run_pass", _pass)
    out = await refresh_mod.handle_code_refresh(
        CodeRefreshInput(agent="ci-bot", expected_head="d" * 40, wait=True)
    )
    assert out.triggered
    assert written == [
        ("code-clickhouse", "last_refresh_at", f"agent=ci-bot expected_head={'d' * 12}")
    ]


class _FakeCH:
    def __init__(self, existing: bool):
        self.existing = existing
        self.inserted: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        return {"namespace": params["ns"]} if self.existing else None

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.extend(rows)


@pytest.mark.asyncio
async def test_registry_inserts_code_kind_row_once() -> None:
    reg_mod.reset_for_tests()
    cfg = RepoConfig(
        org="clickhouse",
        namespace="code-clickhouse",
        repo="ClickHouse/ClickHouse",
        git_dir="x",
        git_remote="r",
        git_branch="master",
        path_prefixes=("src/",),
        github_token="",
    )
    ch = _FakeCH(existing=False)
    assert await reg_mod.ensure_registered(cfg, ch=ch) is True
    row = ch.inserted[0]
    assert row["kind"] == "code" and row["visibility"] == "private"
    assert row["active"] is True and "ClickHouse/ClickHouse @ master" in row["description"]
    # second call is a no-op without touching CH
    assert await reg_mod.ensure_registered(cfg, ch=_FakeCH(existing=False)) is False


@pytest.mark.asyncio
async def test_registry_registers_public_when_org_readable() -> None:
    reg_mod.reset_for_tests()
    cfg = RepoConfig(
        org="clickhouse",
        namespace="code-clickhouse",
        repo="r",
        git_dir="x",
        git_remote="r",
        git_branch="master",
        path_prefixes=(),
        github_token="",
        org_readable=True,
    )
    ch = _FakeCH(existing=False)
    assert await reg_mod.ensure_registered(cfg, ch=ch) is True
    # The directory row never widens reads; org_readable is a
    # config rule authz applies on its own, and the row stays private.
    assert ch.inserted[0]["visibility"] == "private"


def test_repos_json_org_readable_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.domain.index.repos import configured_repos

    monkeypatch.setattr(settings, "code_org_readable", True)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"}, {"namespace": "code-secret", "org_readable": false}]',
    )
    by_ns = {c.namespace: c for c in configured_repos()}
    assert by_ns["code-clickhouse"].org_readable is True  # inherits the setting
    assert by_ns["code-secret"].org_readable is False  # explicit per-entry opt-out


@pytest.mark.asyncio
async def test_registry_never_rewrites_existing_row() -> None:
    reg_mod.reset_for_tests()
    cfg = RepoConfig(
        org="clickhouse",
        namespace="code-clickhouse",
        repo="r",
        git_dir="x",
        git_remote="r",
        git_branch="master",
        path_prefixes=(),
        github_token="",
    )
    ch = _FakeCH(existing=True)
    assert await reg_mod.ensure_registered(cfg, ch=ch) is False
    assert ch.inserted == []


def test_namespace_register_input_kind_defaults_to_preserve() -> None:
    from server.identity.api.models import NamespaceRegisterInput

    inp = NamespaceRegisterInput(org="o", namespace="n", owner_email="e")
    assert inp.kind is None  # handler keeps existing kind / 'memory' for fresh rows
    assert (
        NamespaceRegisterInput(org="o", namespace="n", owner_email="e", kind="code").kind == "code"
    )


@pytest.mark.asyncio
async def test_index_status_reads_worker_passes_from_the_ledger_not_this_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The web container never runs a worker, so its process-local registry
    says "never" for every code_* worker; the ledger (`loom.worker_status`)
    is what the workers container writes and is what the status reports."""
    from server.code.api.models_status import CodeIndexStatusInput

    async def _ledger(days: int = 14):
        return {
            "code_pr_history": {
                "last_run_at": "2026-09-18T06:27:52+00:00",
                "last_duration_ms": 4120,
                "consecutive_failures": 0,
                "total_runs": 99,
                "last_error_kind": "",
            }
        }

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _ledger)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    w = out.workers.get("code_pr_history")
    assert w is not None and w.last_run_at.startswith("2026-09-18T06:27") and w.total_runs == 99
    assert (
        w.last_duration_ms == 4120 and w.interval_seconds > 0
    )  # interval still from the registry meta


@pytest.mark.asyncio
async def test_a_failed_worker_pass_shows_a_viewer_its_kind_not_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code workers run for every org, so a viewer's status reads the ledger's error
    class (or this replica's `caller_text`), never the error's text."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.workers.status import get_registry, record_pass

    text = "Code: 210. Connection refused (ch-internal-7:9440) SELECT * FROM loom.memory"

    class _Ledger:
        """Answers the pass summary with what its columns select, the error's text too."""

        sql = ""

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            _Ledger.sql = sql
            row = {
                "worker": "code_pr_history",
                "last_error": f"RuntimeError: {text}",
                "last_error_class": "RuntimeError",
                "last_status": "failed",
                "consecutive_failures": 1,
                "total_runs": 2,
            }
            selected = {"worker", "last_status", "consecutive_failures", "total_runs"}
            selected |= {c for c in ("last_error", "last_error_class") if f"AS {c}," in sql}
            return [{k: v for k, v in row.items() if k in selected}]

    import server.core.ch as ch_mod

    index_status._ledger_passes_cache.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _Ledger())
    try:
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    finally:
        index_status._ledger_passes_cache.clear()
    assert out.workers["code_pr_history"].last_error == "RuntimeError"
    assert "AS last_error_class," in _Ledger.sql and "AS last_error," not in _Ledger.sql
    assert "Index workers reporting errors: code_pr_history." not in out.quality_warnings

    async def _none(days: int = 14):
        return {}

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _none)
    with pytest.raises(RuntimeError), record_pass("code_pr_history"):
        raise RuntimeError(text)
    try:
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    finally:
        get_registry().reset()
    assert out.workers["code_pr_history"].last_error == "RuntimeError"


@pytest.mark.asyncio
async def test_index_status_falls_back_to_the_registry_when_the_ledger_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    async def _ledger(days: int = 14):
        return {}

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _ledger)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert (
        "code_pr_history" in out.workers
    )  # rendered from the registry meta, last_run_at empty here


@pytest.mark.asyncio
async def test_a_worker_that_waits_for_an_llm_reads_off_under_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every pass of code_summary is LLM work: under none the supervisor runs none, and the
    # status says so as workers.status does.
    from server.code.api.models_status import CodeIndexStatusInput
    from server.settings import settings

    async def _ledger(days: int = 14):
        return {}

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _ledger)
    monkeypatch.setattr(settings, "code_summary_enabled", True)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    with_llm = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert with_llm.workers["code_summary"].enabled is True
    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    index_status.reset_repo_status_cache()  # a status is cached for its TTL
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.workers["code_summary"].enabled is False
    # The code workers with no LLM work read as they do with one.
    others = {n: w.enabled for n, w in out.workers.items() if n != "code_summary"}
    assert others == {n: w.enabled for n, w in with_llm.workers.items() if n != "code_summary"}


@pytest.mark.asyncio
async def test_a_commit_question_gets_the_compact_answer_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poller asking about one commit gets identity,
    watermarks, lags, tiers and commit_coverage — not the 99 KB `state` dump
    or the op catalogue. `brief=False` restores them; no `commit` = unchanged."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import commit_coverage as cc

    async def _cov(
        git_dir,
        commit,
        head,
        tiers,
        paths=None,
        gap="",
        cfg=None,
        unfinished=False,
        unread=False,
    ):
        assert not (unfinished or unread)  # an entry this deployment indexes ships nothing
        return {
            "commit": commit,
            "in_mirror": True,
            "fast": True,
            "tiers": [],
            "ready": True,
            "waiting_on": [],
        }

    monkeypatch.setattr(cc, "commit_coverage", _cov)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit="a" * 40))
    assert out.commit_coverage is not None and out.commit_coverage.ready
    assert out.state == {} and out.ops == [] and out.request_fields == {} and out.workers == {}
    assert out.namespace == "code-clickhouse" and out.fast_tier_lag == 2  # the watermark facts stay
    full = await index_status.handle_code_index_status(
        CodeIndexStatusInput(commit="a" * 40, brief=False)
    )
    assert full.state and full.ops
    plain = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert plain.commit_coverage is None and plain.state and plain.ops


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("storage", "switches", "build_file", "waiting"),
    [
        ("chdb", {}, "pyproject.toml", []),
        ("chdb", {"code_scip_py_delta_enabled": True}, "pyproject.toml", ["Python"]),
        ("chdb", {"code_scip_apply_enabled": True}, "pyproject.toml", ["Python"]),
        ("clickhouse", {"code_scip_py_delta_enabled": False}, "pyproject.toml", ["Python"]),
        ("clickhouse", {}, "pom.xml", ["Java / Kotlin / Scala"]),
        ("chdb", {"code_scip_delta_enabled": True}, "CMakeLists.txt", []),
        ("chdb", {"code_scip_full_enabled": True}, "CMakeLists.txt", ["C++"]),
        ("chdb", {"code_scip_go_delta_enabled": True}, "go.mod", ["Go"]),
    ],
    ids=[
        "lite",
        "lite-worker",
        "lite-uploads",
        "server",
        "server-jvm",
        "lite-clang-delta-only",
        "lite-clang-full",
        "lite-go-worker",
    ],
)
async def test_a_tier_before_its_first_run_holds_back_a_commit_only_while_it_can_run(
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    switches: dict[str, bool],
    build_file: str,
    waiting: list[str],
) -> None:
    """The fast tier is at the asked head and the tree's one build file calls for a tier with
    no watermark. Loom Lite switches every compiler worker off and code_scip_apply is off by
    default: then nothing here gives the tier a first run and the head is ready. A worker of the tier or code_scip_apply on keeps
    the wait, and so does a server's Python worker, which a workers pod may run. The clang
    delta worker only moves a watermark code_scip_full set, so alone it keeps no wait."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.settings import LITE_DEFAULTS

    head = _STATE["git_head"]["value"]

    class OneBuildFile(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return _with_tree(org, ns, {"git_head": _STATE["git_head"]}, {build_file})

    monkeypatch.setattr(index_status, "CodeRepo", OneBuildFile)
    monkeypatch.setattr(settings, "storage", storage)
    if storage == "chdb":
        for name, value in LITE_DEFAULTS.items():
            if name.startswith("code_scip_") and name.endswith("_enabled"):
                monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", False)
    for name, value in switches.items():
        monkeypatch.setattr(settings, name, value)
    index_status.reset_repo_status_cache()
    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=head))
    assert out.commit_coverage is not None
    assert out.commit_coverage.waiting_on == waiting
    assert out.commit_coverage.ready is (not waiting)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("storage", "switch", "remote", "build_file", "sandbox", "waiting"),
    [
        (
            "chdb",
            "code_scip_full_enabled",
            "/srv/mirrors/clickhouse.git",
            "CMakeLists.txt",
            False,
            [],
        ),
        (
            "chdb",
            "code_scip_full_enabled",
            "/srv/mirrors/clickhouse.git",
            "CMakeLists.txt",
            True,
            ["C++"],
        ),
        (
            "chdb",
            "code_scip_full_enabled",
            "/srv/mirrors/clickhouse.git",
            "CMakeLists.txt",
            None,
            ["C++"],
        ),
        (
            "chdb",
            "code_scip_go_delta_enabled",
            "/srv/mirrors/clickhouse.git",
            "go.mod",
            False,
            ["Go"],
        ),
        (
            "clickhouse",
            "code_scip_go_delta_enabled",
            "https://git.example/acme/clickhouse.git",
            "go.mod",
            False,
            [],
        ),
    ],
    ids=[
        "lite-no-sandbox",
        "lite-sandbox",
        "lite-not-probed",
        "lite-go-local-mirror",
        "server-network-remote",
    ],
)
async def test_a_first_run_no_worker_here_gives_the_entry_holds_back_no_commit(
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    switch: str,
    remote: str,
    build_file: str,
    sandbox: bool | None,
    waiting: list[str],
) -> None:
    """An entry added through `code.repo.add` whose tree's one build file calls for a tier with no
    watermark, uploads off and that tier's worker on. Without the sandbox the worker skips
    the entry (a build tier always, any tier for a network remote), so nothing here gives
    the tier its first run and the head the fast tier reached is ready. With the sandbox,
    before this process probed it, or for a static tier over a local mirror, it waits."""
    import dataclasses

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import sandbox as sandbox_mod
    from server.code.domain.index import repos as repos_mod
    from server.settings import LITE_DEFAULTS

    listed = repos_mod.repo_for_namespace

    def registry(org: str, ns: str) -> RepoConfig | None:
        cfg = listed(org, ns)
        return cfg and dataclasses.replace(cfg, source="registry", git_remote=remote)

    head = _STATE["git_head"]["value"]

    class OneBuildFile(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return _with_tree(org, ns, {"git_head": _STATE["git_head"]}, {build_file})

    monkeypatch.setattr(repos_mod, "repo_for_namespace", registry)
    monkeypatch.setattr(sandbox_mod, "_available", sandbox)
    monkeypatch.setattr(index_status, "CodeRepo", OneBuildFile)
    monkeypatch.setattr(settings, "storage", storage)
    if storage == "chdb":
        for name, value in LITE_DEFAULTS.items():
            if name.startswith("code_scip_") and name.endswith("_enabled"):
                monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", False)
    monkeypatch.setattr(settings, switch, True)
    index_status.reset_repo_status_cache()
    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit=head))
    assert out.commit_coverage is not None
    assert out.commit_coverage.waiting_on == waiting
    assert out.commit_coverage.ready is (not waiting)


def test_a_branch_is_told_it_keeps_the_exclusions_of_its_index() -> None:
    from tests.unit.code_fixtures import repo_config

    config = index_status._unselected_tier_note("scip-python", "python", repo_config())
    row = index_status._unselected_tier_note(
        "scip-python", "python", repo_config(source="registry")
    )
    assert config.endswith("removing python from scip_excluded_producers selects it.")
    assert "keeps the scip_excluded_producers of the index it was added from" in row
    assert "adding it again with python in scip_extra_producers" in row
    assert "erases all that Loom stores in its namespace, memories and documents too" in row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "cards", "waiting"),
    [({}, [], []), ({"scip_commit_py": {"value": "b" * 40}}, ["python"], ["Python"])],
    ids=["no-watermark", "python-watermark"],
)
async def test_rows_a_removed_entry_left_are_judged_by_the_watermarks_they_carry(
    monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any], cards: list[str], waiting: list[str]
) -> None:
    """code-gone has index rows and no entry: its indexed head, no tree row, and maybe a
    Python watermark behind the head. No worker here runs a tier for it, so the status
    shows and waits on only the tiers its rows carry a watermark for."""
    from server.code.api.models_status import CodeIndexStatusInput

    head = "a" * 40

    class Left(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            return {"git_head": {"value": head, "detail": "", "updated_at": "x"}, **extra}

    monkeypatch.setattr(index_status, "CodeRepo", Left)
    index_status.reset_repo_status_cache()
    status = await index_status.handle_code_index_status(
        CodeIndexStatusInput(namespace="code-gone")
    )
    assert [t.producer for t in status.compiler_tiers] == cards
    out = await index_status.handle_code_index_status(
        CodeIndexStatusInput(namespace="code-gone", commit=head)
    )
    assert [t.producer for t in out.compiler_tiers] == cards
    assert out.commit_coverage is not None and out.commit_coverage.waiting_on == waiting
    assert out.commit_coverage.ready is (not waiting)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["dependents_owed", "dependents_pending", "dependents_scans", "dependents_rederive"]
)
async def test_status_warns_until_dependent_repairs_finish(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    detail = json.dumps({"since": 12, "scans": [["imports", ["target"], "last.ts"]]})
    monkeypatch.setitem(_STATE, key, {"value": "1", "detail": detail})
    pending = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert any("Dependent files" in warning for warning in pending.quality_warnings)
    if key == "dependents_scans":
        assert json.loads(pending.state[key]["detail"]) == {"since": 12}
    index_status.reset_repo_status_cache()
    monkeypatch.setitem(_STATE, key, {"value": "0", "detail": ""})
    settled = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert not any("Dependent files" in warning for warning in settled.quality_warnings)


@pytest.mark.asyncio
async def test_status_names_a_full_repair_queue_the_commits_wait_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker of the previous version records a full scan record by its error's class,
    `ScanQueueFull`, which this version reads as `dependents_backlog`."""
    from datetime import UTC, datetime

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.domain.index import tier_health

    at = datetime(2026, 9, 8, 10, tzinfo=UTC)
    full = tier_health.failed(None, "ingest", f"commit {'c' * 12}: ScanQueueFull", at)
    key = tier_health.state_key("ingest")
    monkeypatch.setitem(_STATE, key, {"value": full.to_json(), "detail": full.kind})
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    (row,) = [t for t in out.tier_health if t.tier == "ingest"]
    assert row.kind == "dependents_backlog"
    assert row.error_line == f"commit {'c' * 12}: ScanQueueFull"
    assert "LOOM_CODE_INGEST_DEPENDENTS_DRAIN_PER_PASS" in row.fix
    assert "dependents_rederive" in row.fix
    assert any(
        w.startswith("A dependents step of the previous version found the repair queue full")
        for w in out.quality_warnings
    )

    index_status.reset_repo_status_cache()
    other = tier_health.failed(None, "ingest", f"commit {'c' * 12}: ValueError", at)
    monkeypatch.setitem(_STATE, key, {"value": other.to_json(), "detail": other.kind})
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert not any("repair queue full" in w for w in out.quality_warnings)


@pytest.mark.asyncio
async def test_status_says_where_a_lap_that_re_derives_every_file_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lap's warning names the step that started it and how far it has read: before it
    wraps, past it and to where it ends. A cleared row says nothing."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index.dependents import REDERIVE_KEY

    async def lap(**fields: Any) -> list[str]:
        detail = {"head": "a" * 40, "since": 12} | fields
        monkeypatch.setitem(_STATE, REDERIVE_KEY, {"value": "1", "detail": json.dumps(detail)})
        index_status.reset_repo_status_cache()
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
        return [w for w in out.quality_warnings if w.startswith("Every file's links")]

    (fresh,) = await lap()
    assert fresh == (
        f"Every file's links are being re-derived at the head, since a dependents step at "
        f"{'a' * 12} had more lookups than their record holds: the lap has read no path yet "
        "and reads on to the last path. The drain moves it on every pass, a page of live "
        "paths at a time, in turn with saved lookups."
    )
    (widened,) = await lap(after="src/m.cpp", until="src/m.cpp")
    assert (
        "the lap has read up to src/m.cpp and reads on to the last path, then from the first "
        "path to src/m.cpp." in widened
    )
    (wrapped,) = await lap(after="src/c.cpp", until="src/m.cpp", wrapped=True)
    assert (
        "the lap has started again from the first path and read up to src/c.cpp, and ends at "
        "src/m.cpp." in wrapped
    )
    monkeypatch.setitem(_STATE, REDERIVE_KEY, {"value": "", "detail": ""})
    index_status.reset_repo_status_cache()
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert not any(w.startswith("Every file's links") for w in out.quality_warnings)


@pytest.mark.asyncio
async def test_status_says_the_rechunk_waits_behind_an_owed_dependents_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the entry's rows are at a moved extractor stamp and a dependents step is owed,
    the status says the re-chunk is paused behind the step, whatever checkpoint a worker of
    the previous version left in the scan record. Once the step is done, or with the rows at
    this build's stamps, the status says nothing."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index.dependents import DEPENDENTS_SCANS_KEY, OWED_KEY
    from server.code.domain.extract.extractor_stamp import language_stamps, stage_stamps
    from server.code.domain.index.state import language_stamp_key, stage_stamp_key

    async def paused() -> list[str]:
        index_status.reset_repo_status_cache()
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
        return [w for w in out.quality_warnings if "re-chunk is paused" in w]

    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    paths = {"src/a.cpp": [["f", "id"]]}
    owed = {"value": "1", "detail": json.dumps({"paths": paths})}
    monkeypatch.setitem(_STATE, OWED_KEY, owed)
    note = (
        "The extractor re-chunk is paused behind the owed dependents step: files keep the "
        "previous extractor's rows until the step completes, and the re-chunk then goes on "
        "from where it stopped."
    )
    assert await paused() == [note]
    checkpoint = json.dumps({"since": 12, "scans": [], "resume": ["s" * 64, ["0" * 32], 47]})
    monkeypatch.setitem(_STATE, DEPENDENTS_SCANS_KEY, {"value": "1", "detail": checkpoint})
    assert await paused() == [note]
    monkeypatch.delitem(_STATE, OWED_KEY)
    assert await paused() == []
    monkeypatch.setitem(_STATE, OWED_KEY, owed)
    for stage, stamp in stage_stamps().items():
        monkeypatch.setitem(_STATE, stage_stamp_key(stage), {"value": stamp, "detail": ""})
    for family, stamp in language_stamps().items():
        monkeypatch.setitem(_STATE, language_stamp_key(family), {"value": stamp, "detail": ""})
    assert await paused() == []
