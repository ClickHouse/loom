"""CLI and op input guards.

1. A `loom code` command for a namespace no entry holds, passed or the default,
   fails hard. When a shell `source` of .env mangles LOOM_CODE_REPOS_JSON,
   configured_repos() degrades to the scalar entry, and `loom code backfill
   --namespace <ns>` would otherwise index the default branch under that namespace.
2. `code.context_pack` with a negative pr_number is a validation error, not a
   UInt32 bind failure that surfaces as a 500.
3. `otel.shutdown()` must detach the root-logger handler so records logged
   at interpreter teardown cannot hit a shut-down provider.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.settings import settings

# The scalar code repository these tests model (none is configured by default).
pytestmark = pytest.mark.usefixtures("scalar_code_repo")


def _args(ns: str | None) -> argparse.Namespace:
    return argparse.Namespace(org=None, namespace=ns)


def test_repo_cfg_refuses_an_unconfigured_explicit_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import code_run

    monkeypatch.setattr(settings, "code_namespace", "code-clickhouse")
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([{"namespace": "code-clickhouse"}]))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args("code-clickhouse-26-1"))
    assert "not a configured code repo entry" in str(ex.value)


def test_repo_cfg_names_why_an_entry_was_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli import code_run

    entries = [{"namespace": "code-a"}, {"namespace": "code-a.python"}]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args("code-a.python"))
    assert "code-a.python skipped: a namespace may not contain '.' or '/'" in str(ex.value)

    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args("code-typo"))
    assert str(ex.value) == (
        "clickhouse/code-typo is not a configured code repo entry: pass --namespace "
        "code-a, or configure clickhouse/code-typo"
    )


@pytest.mark.parametrize("namespace", [None, "code-clickhouse"], ids=["default", "passed"])
def test_repo_cfg_takes_no_other_entry_of_the_org_for_a_namespace_it_has_none_for(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Fails when a command for a namespace the org has no entry for, passed or the
    default, runs the org's first entry: the command writes under the addressed name, so
    that entry's checkout would be indexed as another repository."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [
        {"namespace": "code-a", "repo": "acme/a"},
        {"namespace": "code-b", "repo": "acme/b"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args(namespace))
    assert str(ex.value) == (
        "clickhouse/code-clickhouse is not a configured code repo entry: pass --namespace "
        "code-a or --namespace code-b, or configure clickhouse/code-clickhouse"
    )


@pytest.mark.parametrize("namespace", [None, "code-clickhouse"], ids=["default", "passed"])
def test_repo_cfg_names_the_org_whose_entry_holds_the_namespace(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Fails when the exit for a namespace another org's entry holds, at any place in
    the array, leaves out the org to pass: beside the org's own entries, that entry is
    the other one the command can mean."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [
        {"namespace": "code-a", "repo": "acme/a"},
        {"org": "beta", "namespace": "code-clickhouse", "repo": "beta/widgets"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args(namespace))
    assert str(ex.value) == (
        "clickhouse/code-clickhouse is not a configured code repo entry: pass --namespace "
        "code-a or --org beta --namespace code-clickhouse, or configure "
        "clickhouse/code-clickhouse"
    )


def _page_added(monkeypatch: pytest.MonkeyPatch, *names: tuple[str, str]) -> None:
    """The registry holds one entry a member added from the page for each `(org,
    namespace)`, for this test only."""
    from server.code.domain.index import repos
    from tests.unit.code_fixtures import repo_config

    for name in ("_registry_repos", "_registry_namespaces", "_page_namespaces"):
        monkeypatch.setattr(repos, name, getattr(repos, name))
    rows = [repo_config(org=o, namespace=n, source="registry", row_kind="page") for o, n in names]
    repos.set_registry_repos(rows, frozenset(names))


def test_repo_cfg_names_the_namespace_beside_the_org_of_an_entry_added_from_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the exit for the default namespace names only the org of the entries
    that hold it: for one a member added from the page the default namespace is refused,
    so the command the exit names passes the namespace too. Two orgs hold it here, named
    in order."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [{"namespace": "code-a", "repo": "acme/a"}]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    _page_added(monkeypatch, ("gamma", "code-clickhouse"), ("beta", "code-clickhouse"))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args(None))
    assert str(ex.value) == (
        "clickhouse/code-clickhouse is not a configured code repo entry: pass --namespace "
        "code-a or --org beta --namespace code-clickhouse or --org gamma --namespace "
        "code-clickhouse, or configure clickhouse/code-clickhouse"
    )
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(argparse.Namespace(org="beta", namespace=None))
    assert str(ex.value) == (
        "the default code namespace beta/code-clickhouse was added or retired on the "
        "Repositories page: pass --namespace"
    )
    held = code_run._repo_cfg(argparse.Namespace(org="beta", namespace="code-clickhouse"))
    assert (held.org, held.namespace) == ("beta", "code-clickhouse")


def test_repo_cfg_names_every_entry_for_a_name_no_entry_shares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the exit for an org with no entry, under a namespace no entry holds,
    names no flags, or joins the entries so that one's flags read as another's."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [
        {"namespace": "code-a", "repo": "acme/a"},
        {"org": "beta", "namespace": "code-b", "repo": "beta/b"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(argparse.Namespace(org="gamma", namespace="code-typo"))
    assert str(ex.value) == (
        "gamma/code-typo is not a configured code repo entry: pass --org clickhouse "
        "--namespace code-a or --org beta --namespace code-b, or configure gamma/code-typo"
    )


def test_repo_cfg_names_the_entries_command_past_the_entries_one_line_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the exit of a deployment with many entries lists them all on its line:
    past `_NAMED_ENTRIES` it names the command that lists them."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [{"namespace": f"code-{i}", "repo": f"acme/r{i}"} for i in range(5)]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args("code-typo"))
    assert str(ex.value) == (
        "clickhouse/code-typo is not a configured code repo entry: pass the --org and "
        "--namespace of an entry `loom code entries` lists, or configure clickhouse/code-typo"
    )
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries[:4]))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args("code-typo"))
    assert str(ex.value) == (
        "clickhouse/code-typo is not a configured code repo entry: pass --namespace code-0 "
        "or --namespace code-1 or --namespace code-2 or --namespace code-3, or configure "
        "clickhouse/code-typo"
    )


def test_repo_cfg_names_an_array_the_loader_could_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the exit for a namespace of an array that is no JSON array leaves out
    that the array was not read: the scalar entry is then the only one configured."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    monkeypatch.setattr(settings, "code_repos_json", '[{"namespace": "code-a"')
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args("code-a"))
    assert str(ex.value) == (
        "namespace clickhouse/code-a is not a configured code repo entry (configured: "
        "code-clickhouse). LOOM_CODE_REPOS_JSON is not a JSON array — falling back to the "
        "scalar single-repo config; in .env, write the value between single quotes."
    )
    assert code_run._repo_cfg(_args(None)).namespace == "code-clickhouse"
    # A value that parses is not one a reader unquoted: no quoting remedy.
    monkeypatch.setattr(settings, "code_repos_json", '{"namespace": "code-a"}')
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args("code-a"))
    assert str(ex.value) == (
        "namespace clickhouse/code-a is not a configured code repo entry (configured: "
        "code-clickhouse). LOOM_CODE_REPOS_JSON is not a JSON array — falling back to the "
        "scalar single-repo config."
    )


# A value no service issued, standing where a token would.
_CREDENTIAL_REMOTE = "https://ci-login:EXAMPLE-NOT-A-SECRET@git.example/acme/widgets.git"
_HOLDS_A_CREDENTIAL = (
    "holds user info that can be a credential (a user name under https, a password under "
    "https or ssh); remove it from the URL (an HTTPS token goes in "
)


def _no_config_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """No configuration error recorded yet in this process, and none left after."""
    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())


@pytest.mark.parametrize("namespace", [None, "code-clickhouse"], ids=["default", "passed"])
def test_repo_cfg_refuses_a_namespace_whose_entry_was_skipped(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Fails when a command run for a namespace whose entry the loader skipped takes the
    first entry in its place, with `--namespace` or by default: that entry is another
    repository's, which the command would clone, index or ship under this namespace.
    It exits with the entry's error and no part of its URL."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [
        {"namespace": "code-clickhouse", "git_remote": _CREDENTIAL_REMOTE},
        {"namespace": "code-other", "repo": "acme/other"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args(namespace))
    assert str(ex.value) == (
        "namespace clickhouse/code-clickhouse is not a configured code repo entry "
        "(configured: code-other). code repo code-clickhouse skipped: git_remote "
        f"{_HOLDS_A_CREDENTIAL}the entry's github_token)."
    )


@pytest.mark.parametrize("namespace", [None, "code-clickhouse"], ids=["default", "passed"])
def test_repo_cfg_names_why_the_scalar_entry_was_skipped(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Fails when a command run for the scalar namespace, whose remote holds a
    credential, prints the hint about a value that does not parse, or says no repository
    is configured: the error of the scalar entry is found by its namespace."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    monkeypatch.setattr(settings, "code_git_remote", _CREDENTIAL_REMOTE)
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args(namespace))
    assert str(ex.value) == (
        "namespace clickhouse/code-clickhouse is not a configured code repo entry "
        "(configured: none). code repo code-clickhouse skipped: LOOM_CODE_GIT_REMOTE "
        f"{_HOLDS_A_CREDENTIAL}LOOM_CODE_GITHUB_TOKEN)."
    )


@pytest.mark.parametrize("namespace", [None, "code-clickhouse"], ids=["default", "passed"])
def test_repo_cfg_keeps_the_org_remedy_for_an_entry_read_with_an_error(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Fails when a command run under a mistyped `--org`, for a namespace whose entry the
    loader read, exits with that entry's configuration error: the entry is configured
    under another org, so the exit names the org to pass. The error is recorded and is
    no reason the entry is missing."""
    from server.cli import code_run
    from server.code.domain.index import repos

    _no_config_errors(monkeypatch)
    entry = {"namespace": "code-clickhouse", "classification": "restricted", "org_readable": True}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(argparse.Namespace(org="clickhousee", namespace=namespace))
    assert repos._config_errors == {
        "restricted_org_readable:code-clickhouse": (
            "code repo code-clickhouse: classification=restricted overrides org_readable=true"
        )
    }
    assert str(ex.value) == (
        "clickhousee/code-clickhouse is not a configured code repo entry: pass --org "
        "clickhouse --namespace code-clickhouse, or configure clickhousee/code-clickhouse"
    )


@pytest.mark.parametrize("namespace", [None, "code-clickhouse"], ids=["default", "passed"])
def test_repo_cfg_refuses_a_skipped_namespace_another_org_s_entry_holds(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Fails when a command run for a namespace whose entry the loader skipped takes the
    first entry in its place because an entry of another org holds the same name: a
    configuration error names no org, and the skipped entry is the addressed org's."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [
        {"namespace": "code-other", "repo": "acme/other"},
        {"org": "beta", "namespace": "code-clickhouse", "repo": "beta/widgets"},
        {"namespace": "code-clickhouse"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args(namespace))
    assert str(ex.value) == (
        "namespace clickhouse/code-clickhouse is not a configured code repo entry "
        "(configured: code-other, code-clickhouse). duplicate code repo namespace "
        "code-clickhouse skipped."
    )


def test_repo_cfg_refuses_the_default_namespace_whose_entry_another_check_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a command run with no `--namespace` takes the first entry in place of
    the default namespace's, which the loader skipped for a reason other than a
    credential: the exit holds for every reason an entry is skipped."""
    from server.cli import code_run

    _no_config_errors(monkeypatch)
    entries = [
        {"namespace": "code-clickhouse", "indexer": "remote"},
        {"namespace": "code-other", "repo": "acme/other"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with pytest.raises(SystemExit) as ex:
        code_run._repo_cfg(_args(None))
    assert str(ex.value) == (
        "namespace clickhouse/code-clickhouse is not a configured code repo entry "
        "(configured: code-other). code repo code-clickhouse skipped: indexer 'remote' is "
        "not local|external."
    )


def test_an_entry_index_is_not_read_as_a_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.domain.index import repos

    monkeypatch.setattr(
        settings, "code_repos_json", json.dumps([{"repo": "a/b"}, {"namespace": "x"}])
    )
    repos.configured_repos()
    assert repos.config_errors_for("0") == []


def test_no_default_code_namespace_is_a_clear_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no scalar default the CLI and every code.* handler name what is missing
    instead of reading namespace ''."""
    from server.cli import code_run
    from server.code.app.common import resolve_code_identity
    from server.core.errors import ValidationError

    monkeypatch.setattr(settings, "code_org", "")
    monkeypatch.setattr(settings, "code_namespace", "")
    with pytest.raises(SystemExit, match="--namespace"):
        code_run._identity(argparse.Namespace(org="acme", namespace=None))
    with pytest.raises(ValidationError, match="namespace"):
        resolve_code_identity("acme", "")
    with pytest.raises(ValidationError, match="org"):
        resolve_code_identity("", "code-widgets")
    assert resolve_code_identity("acme", "code-widgets") == ("acme", "code-widgets")


def test_repo_cfg_with_no_configured_repo_says_how_to_add_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import code_run

    monkeypatch.setattr(settings, "code_repo", "")
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    with pytest.raises(SystemExit, match="LOOM_CODE_REPO"):
        code_run._repo_cfg(argparse.Namespace(org="acme", namespace="code-widgets"))


def test_repo_cfg_resolves_configured_and_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli import code_run

    monkeypatch.setattr(settings, "code_namespace", "code-clickhouse")
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {"namespace": "code-clickhouse"},
                {"namespace": "code-clickhouse-26-1", "git_branch": "26.1"},
            ]
        ),
    )
    assert code_run._repo_cfg(_args("code-clickhouse-26-1")).git_branch == "26.1"
    assert code_run._repo_cfg(_args(None)).namespace == "code-clickhouse"


def test_context_pack_rejects_negative_pr_number() -> None:
    from server.code.api.models_context import CodeContextPackInput

    with pytest.raises(ValidationError):
        CodeContextPackInput(pr_number=-5)
    assert CodeContextPackInput(pr_number=0).pr_number == 0


def test_otel_shutdown_detaches_the_root_log_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import otel

    class _Provider:
        def shutdown(self) -> None:
            pass

    handler = logging.NullHandler()
    logging.getLogger().addHandler(handler)
    monkeypatch.setattr(otel, "_logger_provider", _Provider())
    monkeypatch.setattr(otel, "_log_handler", handler)
    monkeypatch.setattr(otel, "_tracer_provider", None)
    monkeypatch.setattr(otel, "_meter_provider", None)
    otel.shutdown()
    assert handler not in logging.getLogger().handlers
    assert otel._log_handler is None


def test_repack_merge_diff_is_none_when_git_fails(tmp_path: Path) -> None:
    import asyncio

    from server.cli.code_maintenance import _merge_diff

    # Not a git dir: git exits non-zero — no diff, not an empty one.
    assert asyncio.run(_merge_diff(str(tmp_path), "0" * 40)) is None


def test_repack_merge_diff_reads_the_merge_diff_with_paths_verbatim(tmp_path: Path) -> None:
    """The diff comes back whole, and a non-ASCII path is named as it is, not
    C-quoted (a quoted `+++` line never matches an indexed path)."""
    import asyncio
    import subprocess

    from server.cli.code_maintenance import _merge_diff

    work = tmp_path / "w"
    work.mkdir()

    def git(*a: str) -> str:
        return subprocess.run(
            ["git", "-C", str(work), *a], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (work / "café.py").write_text("a = 1\n")
    git("add", ".")
    git("commit", "-qm", "one")
    (work / "café.py").write_text("a = 2\n")
    git("commit", "-qam", "two")
    diff = asyncio.run(_merge_diff(str(work / ".git"), git("rev-parse", "HEAD")))
    assert diff is not None
    assert "+++ b/café.py" in diff
    assert "+a = 2" in diff


def test_repack_merge_diff_refuses_a_sha_git_would_read_as_an_option(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    from server.cli.code_maintenance import _merge_diff
    from server.code.app.index import gitrepo

    async def _no_git(*a, **k):
        raise AssertionError("git must not run for a non-hex sha")

    monkeypatch.setattr(gitrepo, "run", _no_git)
    for bad in ("--output=/tmp/x", "HEAD", "", "0" * 40 + ";x"):
        assert asyncio.run(_merge_diff(str(tmp_path), bad)) is None
