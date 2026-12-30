"""`loom decisions extract-pr` (server/cli/decisions.py): what it checks before it calls the
extractor over one merged PR's description; and the repository `loom decisions extract
--repo` names, read without the user info of a URL, refused before the command
connects when the wire type of a repository reference refuses it, and named in the
refusal for a repository that is not configured as an op's refusal names one."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.cli import decisions as cli
from server.clients.github import MergedPR
from server.code.app import repo_scope
from server.code.app.index import repo_registry
from server.code.app.run_links import repo_id_of_entry
from server.code.domain.index import repos
from server.code.store.index import pr_decision_reads
from server.code.store.index.pr_decision_reads import Head
from server.code.workers import pr_history
from server.memory.app import decision_extract, pr_decision_extract
from server.memory.domain import pr_block
from server.settings import settings
from tests.unit.code_fixtures import repo_config

ORG, TRUNK = "o", "code-shop"
# A description that is only the Loom decisions block, longer than the minimum.
BLOCK = pr_block.render(
    [
        pr_block.BlockEntry(
            key="decision:" + "a" * 16,
            stage="decided",
            outcome="Retry with backoff",
            scenario="Writes to the store fail under load",
            reasoning="A fixed delay overloaded the store when every client retried at once. " * 3,
            alternatives=("A fixed delay",),
        )
    ],
    [],
    more=0,
    private=0,
    run_ids=["r1"],
).text


def _args(*extra: str) -> Any:
    parser = argparse.ArgumentParser()
    cli.register_decisions_cli(parser.add_subparsers(dest="cmd"))
    return parser.parse_args(
        ["decisions", "extract-pr", "--org", ORG, "--namespace", TRUNK, "--pr", "7", *extra]
    )


def _merged(body: str) -> MergedPR:
    return MergedPR(
        number=7,
        title="Retry",
        author="ana",
        labels=[],
        merge_commit_sha="a" * 40,
        merged_at=datetime(2026, 9, 22, 12),
        updated_at=datetime(2026, 9, 22, 12),
        files=["src/a.py"],
        body=body,
        author_association="MEMBER",
    )


class _Cli:
    """The CLI's reads, stubbed: the registry, the trunk check, the forge, the read-back
    queue's bodies of the PR (none unless a test adds some) and the extractor, which
    records each call and raises unless a test lets it run."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        trunk: str = TRUNK,
        remote: str = "",
        forge: str = "",
    ) -> None:
        self.extracted: list[Any] = []
        self.forge_reads = 0
        self.body = BLOCK
        self.queued: list[Head] = []
        self.report: Any = None
        cfg = repo_config(
            org=ORG,
            namespace=TRUNK,
            repo="acme/shop",
            git_remote=remote,
            forge=forge,
            github_token="tok",
        )

        self.repo_id = repo_id_of_entry(cfg)

        async def refresh(**_: Any) -> list[Any]:
            return [cfg]

        async def merged_pr(_cfg: Any, number: int) -> MergedPR:
            self.forge_reads += 1
            return _merged(self.body)

        async def extract_pr(*a: Any, **kw: Any) -> Any:
            self.extracted.append((a, kw))
            if self.report is None:
                raise AssertionError("the extractor must not run")
            return self.report

        async def heads(ch: Any, org: str, ns: str, prs: list[int]) -> dict[int, list[Head]]:
            assert (org, ns, prs) == (ORG, TRUNK, [7])
            return {7: self.queued} if self.queued else {}

        monkeypatch.setattr(cli, "run_connected", lambda fn, **_: asyncio.run(fn(None)))
        monkeypatch.setattr(repo_registry, "refresh_db_repos", refresh)
        monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: cfg)
        monkeypatch.setattr(repo_scope, "trunk_namespace_of", lambda org, ns: trunk)
        monkeypatch.setattr(pr_history, "merged_pr", merged_pr)
        monkeypatch.setattr(pr_decision_extract, "extract_pr", extract_pr)
        monkeypatch.setattr(pr_decision_reads, "heads", heads)


@pytest.mark.parametrize(
    ("remote", "forge", "repo"),
    [
        ("", "", "github.com/acme/shop"),
        ("https://git.example.com/fork/shop.git", "forgejo", "git.example.com/fork/shop"),
    ],
)
def test_extract_pr_too_short_calls_no_model(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remote: str,
    forge: str,
    repo: str,
) -> None:
    """A description that is only its Loom decisions block is too short: read-back would
    call no model, and neither does the command."""
    stub = _Cli(monkeypatch, remote=remote, forge=forge)
    monkeypatch.setattr(settings, "code_pr_decisions_min_chars", 280)
    stub.queued = [Head("b" * 64, 0, datetime(2026, 9, 22, 12), 1, "elsewhere", False)]
    assert len(BLOCK) > 280 and isinstance(pr_block.find_block(BLOCK), pr_block.Found)
    assert cli._cmd_extract_pr(_args()) == 0
    out = capsys.readouterr().out
    assert f"pr:{repo}#7: too short" in out
    assert "read-back calls no model" in out
    assert stub.forge_reads == 1 and stub.extracted == []


def test_a_short_edit_after_read_back_read_the_pr_is_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command skips a description cut below the minimum after read-back
    read an earlier text of the PR: the worker reads it, so the dry run would not show
    what read-back retires."""
    from server.memory.app.decision_extract import ExtractReport

    stub = _Cli(monkeypatch)
    monkeypatch.setattr(settings, "code_pr_decisions_min_chars", 280)
    stub.queued = [Head("a" * 64, 0, datetime(2026, 9, 22, 12), 1, stub.repo_id, False)]
    stub.report = ExtractReport("pr:github.com/acme/shop#7", True)
    assert cli._cmd_extract_pr(_args()) == 0
    assert "too short" not in capsys.readouterr().out
    ((_a, kw),) = stub.extracted
    assert kw["dry_run"] is True


def test_extract_pr_branch_namespace_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A branch's code namespace is not where read-back writes: the command refuses before
    it reads the forge."""
    stub = _Cli(monkeypatch, trunk="code-shop-trunk")
    assert cli._cmd_extract_pr(_args("--apply")) == 1
    assert "is not a repository's trunk code namespace" in capsys.readouterr().err
    assert stub.forge_reads == 0 and stub.extracted == []


@pytest.mark.parametrize(
    ("remote", "forge"),
    [("https://gitlab.com/acme/shop.git", ""), ("https://git.example.org/acme/shop.git", "git")],
)
def test_extract_pr_off_github_and_forgejo_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], remote: str, forge: str
) -> None:
    """A GitLab trunk has no PR source: its `owner/name` would name another repository on
    GitHub. A `forge: git` trunk's PRs come from its mirror's history, which holds no
    description. The command refuses both before it reads any forge."""
    stub = _Cli(monkeypatch, remote=remote, forge=forge)
    assert cli._cmd_extract_pr(_args("--apply")) == 1
    assert "acme/shop's PRs are on neither GitHub nor a Forgejo host" in capsys.readouterr().err
    assert stub.forge_reads == 0 and stub.extracted == []


def _extract_unconfigured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], typed: str
) -> tuple[str, list[str], Any]:
    """`loom decisions extract --repo <typed>` in an org that configures no repository:
    the value the option's type read, the values the registry was asked for, and what
    the command printed."""
    parser = argparse.ArgumentParser()
    cli.register_decisions_cli(parser.add_subparsers(dest="cmd"))
    scope = ["--org", "made-up-org", "--namespace", "docs", "--source-uri", "handbook/a.md"]
    args = parser.parse_args(["decisions", "extract", *scope, "--repo", typed])

    async def may(org: str, namespace: str, role: Any) -> bool:
        return True

    asked: list[str] = []

    def no_trunk(org: str, repo: str) -> tuple[str, str]:
        asked.append(repo)
        return "", ""

    monkeypatch.setattr(decision_extract, "no_model_error", lambda: "")
    monkeypatch.setattr(decision_extract, "_may", may)
    monkeypatch.setattr(repo_scope, "repo_trunk", no_trunk)
    monkeypatch.setattr(cli, "run_connected", lambda run, **_: asyncio.run(run(None)))
    assert cli._cmd_extract(args) == 1
    return args.repo, asked, capsys.readouterr()


def test_extract_reads_a_repo_url_without_its_user_info_and_names_its_host_owner_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom decisions extract --repo` hands the extractor the user info of a
    URL, or when the refusal for a repository that is not configured names the URL by
    anything but its `host/owner/name`, as a quoted name."""
    read, asked, printed = _extract_unconfigured(
        monkeypatch, capsys, "https://ci:made-up@git.example/acme/api.git"
    )
    assert read == "https://git.example/acme/api.git"
    assert printed.err == (
        "error: no repository 'git.example/acme/api' you may read is configured in made-up-org\n"
    )
    assert asked == ["https://git.example/acme/api.git"] and "made-up@" not in printed.out


@pytest.mark.parametrize(
    ("typed", "named"),
    [
        ("ci@git.example:acme/api", "'git.example/acme/api'"),
        ("git@git.example:acme/api.git", "'git.example/acme/api'"),
        ("ssh://git@git.example:2222/acme/api.git", "'git.example/acme/api'"),
        ("https://git.example:8443/acme/api.git", "'git.example/acme/api'"),
        ("https://git.example/acme/api?x=made-up", "of that name"),
        ("/team/acme/api", "of that name"),
        ("acme/api", "'acme/api'"),
    ],
    ids=[
        "login-host-path",
        "login-host-path-dot-git",
        "ssh-url-with-a-port",
        "https-url-with-a-port",
        "query",
        "path-on-the-machine",
        "owner-name",
    ],
)
def test_extract_names_a_repo_that_is_not_configured_as_an_op_names_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], typed: str, named: str
) -> None:
    """Fails when the refusal of `loom decisions extract --repo` for a repository that is
    not configured names the value by anything but `written_ref`'s reading of it as a
    quoted name: a remote as its `host/owner/name`, an `owner/name` as given, and a value
    that reading names by no text (one with a query, a path on the machine) by none. The
    line is the whole of the error stream, and the registry is asked for the value the
    option's type read."""
    read, asked, printed = _extract_unconfigured(monkeypatch, capsys, typed)
    assert printed.err == (
        f"error: no repository {named} you may read is configured in made-up-org\n"
    )
    assert asked == [read] and printed.out == ""


# What the wire type of a repository reference answers for a value that, as read, may
# still hold user info.
USER_INFO_REFUSAL = (
    "a repository reference holds user info only right after the scheme of a URL, such as "
    "ssh://login@host/path; otherwise use repo:<id>, owner/name or a code namespace"
)


@pytest.mark.parametrize(
    ("typed", "refusal"),
    [
        ("ci:made-up@git.example/acme/api", USER_INFO_REFUSAL),
        ("https:///ci:made-up@git.example/acme/api", USER_INFO_REFUSAL),
        ("https:///made-up@git.example/acme/api", USER_INFO_REFUSAL),
        (
            "https://ci:" + "made-up" * 150 + "@git.example/acme/api",
            "a repository reference is at most 1024 characters",
        ),
    ],
    ids=[
        "user-info-with-no-scheme",
        "user-info-past-the-scheme",
        "login-after-an-empty-authority",
        "over-the-cap",
    ],
)
def test_extract_refuses_a_repo_that_may_hold_user_info(
    capsys: pytest.CaptureFixture[str], typed: str, refusal: str
) -> None:
    """Fails when `loom decisions extract --repo` takes a value the wire type of a
    repository reference refuses (one that, as read, may still hold user info, with no
    scheme at its start, past the scheme it starts with or after an empty authority, or
    one over the cap), or when what it prints holds a part of the value. The option's
    type refuses when the arguments are parsed, before any command function runs."""
    parser = argparse.ArgumentParser(prog="loom")
    cli.register_decisions_cli(parser.add_subparsers(dest="cmd"))
    scope = ["--org", "made-up-org", "--namespace", "docs", "--source-uri", "handbook/a.md"]
    with pytest.raises(SystemExit) as stopped:
        parser.parse_args(["decisions", "extract", *scope, "--repo", typed])
    assert stopped.value.code == 2
    printed = capsys.readouterr()
    assert printed.err.endswith(f"error: argument --repo: {refusal}\n")
    assert "made-up@" not in printed.err and "git.example" not in printed.err
    assert printed.out == ""


def test_extract_pr_parses_dry_run_by_default() -> None:
    assert _args().dry_run is True and _args().pr == 7
    assert _args("--apply").dry_run is False


def test_a_pr_report_names_its_own_repair(capsys: pytest.CaptureFixture[str]) -> None:
    """Only a later run on the PR writes an edge its run left missing: the lineage worker
    reads documents' citations alone."""
    from server.memory.app.decision_extract import ExtractReport

    report = ExtractReport(
        "pr:github.com/acme/shop#7",
        False,
        retired=["decision:b"],
        edges_unwritten=["decision:a: failed: TimeoutError"],
    )
    cli.print_report(report)
    out = capsys.readouterr().out
    assert "decision:a: failed: TimeoutError; a later run with --apply writes a missing one" in out
    assert "lineage worker" not in out
    assert "- deleted decision:b: the source no longer states it" in out


DRIVE_COPY = "https://docs.example.com/document/d/doc1/edit"


def _extract_copy(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metadata: dict[str, Any],
    *extra: str,
    source: Any = None,
    uri: str = DRIVE_COPY,
) -> tuple[int, str, list[str]]:
    """`loom decisions extract` of a stored copy at `uri` with `metadata`, `source` the
    source its `source_name` names: the exit code, what it printed to stderr, and the chunk
    reads. No model is called: a run that reads the chunks finds none, and its decisions
    would carry no label."""
    from types import SimpleNamespace

    from server.erasure.app import speaker_saga
    from server.knowledge.app import document_reads
    from server.knowledge.store import sources as source_store
    from server.memory.app import labels
    from server.memory.domain.labels import LabelSet

    parser = argparse.ArgumentParser()
    cli.register_decisions_cli(parser.add_subparsers(dest="cmd"))
    scope = ["--org", ORG, "--namespace", "docs", "--source-uri", uri]
    args = parser.parse_args(["decisions", "extract", *scope, *extra])
    chunk_reads: list[str] = []

    async def may(org: str, namespace: str, role: Any) -> bool:
        return True

    async def read(body: Any) -> tuple[Any, Any]:
        doc = SimpleNamespace(
            found=True, metadata=metadata, content="# Plan", title="Plan", tags=[], revision=1
        )
        head = SimpleNamespace(
            namespace="docs", input_namespaces=[], reach_removed=[], label_set_id=0, revision=1
        )
        return doc, head

    async def row(body: Any) -> Any:
        return (await read(body))[1]

    async def chunks(org: str, namespace: str, uri: str) -> list[Any]:
        chunk_reads.append(uri)
        return []

    async def get_source(org: str, namespace: str, name: str) -> Any:
        return source if source is not None and name == source.name else None

    async def latest_by_id(org: str, ids: Any) -> list[Any]:
        return [source] if source is not None and source.source_id in ids else []

    async def no_saga(*_: Any) -> None:
        return None

    async def unlabelled(*_: Any) -> LabelSet:
        return LabelSet((), (), "bot", "workload")

    monkeypatch.setattr(decision_extract, "no_model_error", lambda: "")
    monkeypatch.setattr(decision_extract, "_may", may)
    monkeypatch.setattr(repo_scope, "repo_trunk", lambda org, repo: (TRUNK, "repo:abc"))
    monkeypatch.setattr(document_reads, "ordinary_read", read)
    monkeypatch.setattr(document_reads, "ordinary_row", row)
    monkeypatch.setattr(document_reads, "document_chunks", chunks)
    monkeypatch.setattr(source_store, "get_source", get_source)
    monkeypatch.setattr(source_store, "latest_by_id", latest_by_id)
    monkeypatch.setattr(speaker_saga, "after_mined", no_saga)
    monkeypatch.setattr(labels, "derive_label", unlabelled)
    monkeypatch.setattr(cli, "run_connected", lambda run, **_: asyncio.run(run(None)))
    code = cli._cmd_extract(args)
    return code, capsys.readouterr().err, chunk_reads


@pytest.mark.parametrize(
    "extra", [(), ("--apply",), ("--repo", "acme/api", "--into", "repo")], ids=str
)
@pytest.mark.parametrize(
    "metadata",
    [
        {"source_kind": "gdrive", "source_name": "plans", "source_terms": "rolling"},
        {"source_kind": "gdrive", "source_name": "plans"},
    ],
    ids=["stamped", "unstamped"],
)
def test_extract_refuses_a_copy_of_a_rolling_source(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    metadata: dict[str, Any],
    extra: tuple[str, ...],
) -> None:
    """Fails when `loom decisions extract` mines a copy of a rolling source in a dry run,
    with --apply or into a repository: it records no revision the window can track, so a
    decision would outlive the copy; only the decision mining worker mines one. A copy
    written before the stamp existed is a Drive copy of a default source, refused the
    same. Nothing is read past the document's head."""
    from server.knowledge.domain.sources import KnowledgeSource

    plans = KnowledgeSource(ORG, "docs", "plans", "gdrive", "id-plans")
    code, err, chunk_reads = _extract_copy(monkeypatch, capsys, metadata, *extra, source=plans)
    assert code == 1 and chunk_reads == []
    assert "copy of the rolling source 'plans'" in err
    assert "mined only by the decision mining worker" in err


SLACK_COPY = "slack://T0ACME01/C0DESIGN1/1765700000.000100"


@pytest.mark.parametrize("extra", [(), ("--apply",)], ids=str)
@pytest.mark.parametrize(
    ("entry", "mines", "held"),
    [
        (None, True, True),
        ({"mining_notice": "pending"}, True, True),
        ({"mining_notice": "named"}, True, False),
        # An older build's entry reads as the source mines.
        ({}, True, False),
        ({}, False, True),
    ],
    ids=["no_entry", "pending", "named", "older_build_mining", "older_build_not_mining"],
)
def test_extract_refuses_a_copy_of_a_channel_whose_members_were_not_told(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry: dict[str, str] | None,
    mines: bool,
    held: bool,
    extra: tuple[str, ...],
) -> None:
    """Fails when `loom decisions extract` mines, in a dry run or with --apply, a copy of a
    Slack channel whose members were not told that a model reads it, which the sync's
    mining leg holds back, an older build's entry on a source that does not mine among
    them; or refuses one whose members were told. Nothing is read past the document's
    head."""
    from collections.abc import Sequence

    from server.knowledge.app import slack_sources
    from server.knowledge.domain.sources import KnowledgeSource

    chat = KnowledgeSource(ORG, "docs", "chat", "slack", "id-chat", mine_decisions=mines)
    read = {"read_from": "2026-12-01T00:00:00+00:00", "status": "ok"}
    channels = {} if entry is None else {"C0DESIGN1": read | entry}

    async def follow_states(
        org: str, namespace: str, sources: Sequence[KnowledgeSource]
    ) -> dict[str, dict[str, Any]]:
        assert (org, namespace, list(sources)) == (ORG, "docs", [chat])
        return {chat.source_id: {"slack_channels": channels, "mining_confirmed": {}}}

    monkeypatch.setattr(slack_sources, "follow_states", follow_states)
    metadata = {"source_kind": "slack", "source_name": "chat"}
    code, err, chunk_reads = _extract_copy(
        monkeypatch, capsys, metadata, *extra, source=chat, uri=SLACK_COPY
    )
    if held:
        assert code == 1 and chunk_reads == []
        assert "were not told that a model reads it" in err
    else:
        assert chunk_reads == [SLACK_COPY] and "no chunks" in err


def test_extract_reads_a_copy_of_a_drive_source_kept_as_any_source(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an unstamped copy of a Drive source that is not rolling (its terms
    attested, no `rolling_days`) is refused: it is mined as any document is."""
    from server.knowledge.domain.sources import KnowledgeSource

    attested = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}
    plans = KnowledgeSource(ORG, "docs", "plans", "gdrive", "id-plans", kind_options=attested)
    metadata = {"source_kind": "gdrive", "source_name": "plans"}
    code, err, chunk_reads = _extract_copy(monkeypatch, capsys, metadata, source=plans)
    assert chunk_reads == [DRIVE_COPY] and "rolling" not in err and "no chunks" in err


@pytest.mark.parametrize("stamped", [False, True], ids=["unstamped", "stamped"])
@pytest.mark.parametrize("bounded", [True, False], ids=["bounded", "unbounded"])
def test_extract_judges_a_worker_copy_by_its_sources_terms_whatever_its_stamp(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bounded: bool,
    stamped: bool,
) -> None:
    """Fails when `loom decisions extract` mines a copy at a worker-fed source's addresses
    while the source's terms bound its copies because the copy carries no rolling stamp, as
    one written before those terms bound them, or by an earlier build, does; or refuses
    such a copy of a source whose terms bound none, one stamped while they bound them
    too, as a suite pin of it is stored."""
    from collections.abc import Sequence

    from server.knowledge.app import source_windows
    from server.knowledge.domain import rolling
    from server.knowledge.domain.assigned_source import assigned_uri
    from server.knowledge.domain.sources import KnowledgeSource

    threads = KnowledgeSource(
        ORG,
        "docs",
        "threads",
        "mcp",
        "7d9c1b0e-4f3a-4c2d-9e8b-1a2b3c4d5e6f",
        credential_mode="worker",
        worker_subject="sa:mail",
    )
    window = rolling.Rolling(7, True, worker_fed=True) if bounded else None

    async def windows(srcs: Sequence[KnowledgeSource]) -> dict[str, rolling.Rolling | None]:
        return {s.source_id: window for s in srcs}

    monkeypatch.setattr(source_windows, "windows", windows)
    uri = assigned_uri(threads.source_id, "conv-1")
    metadata = {"source_kind": "mcp", "source_name": "threads"}
    if stamped:
        metadata["source_terms"] = "rolling"
    code, err, chunk_reads = _extract_copy(monkeypatch, capsys, metadata, source=threads, uri=uri)
    if bounded:
        assert code == 1 and chunk_reads == []
        assert "copy of the rolling source 'threads'" in err
    else:
        assert chunk_reads == [uri] and "rolling" not in err and "no chunks" in err
