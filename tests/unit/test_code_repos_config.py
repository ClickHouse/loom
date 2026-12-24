"""Multi-repo configuration contract (code/domain/index/repos.py).

GATE: an invalid LOOM_CODE_REPOS_JSON must degrade loudly to the scalar
single-repo config — a typo in one env var must never silently stop all
indexing — and per-entry fields fall back to the scalars so repo #2 only
declares what differs.
"""

from __future__ import annotations

import pytest

from server.code.domain.index.repos import configured_repos, repo_for_namespace
from server.core.diagnostics import public_log
from server.settings import settings
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines


@pytest.fixture(autouse=True)
def _scalars(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_org", "clickhouse")
    monkeypatch.setattr(settings, "code_namespace", "code-clickhouse")
    monkeypatch.setattr(settings, "code_repo", "ClickHouse/ClickHouse")
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/clickhouse.git")
    monkeypatch.setattr(settings, "code_path_prefixes", "src/,base/")
    monkeypatch.setattr(settings, "code_github_token", "tok-scalar")
    monkeypatch.setattr(settings, "code_repos_json", "")


def test_empty_json_yields_scalar_repo() -> None:
    repos = configured_repos()
    assert len(repos) == 1
    assert repos[0].namespace == "code-clickhouse"
    assert repos[0].path_prefixes == ("src/", "base/")


def test_entries_fall_back_to_scalars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"},'
        ' {"namespace": "code-loom", "repo": "ClickHouse/loom",'
        '  "git_dir": "var/code_repos/loom.git", "path_prefixes": "server/,sdk/"}]',
    )
    repos = configured_repos()
    assert [r.namespace for r in repos] == ["code-clickhouse", "code-loom"]
    # entry 1 inherits every scalar — except the prefixes: an
    # entry that names none indexes its whole tree, the scalar default being
    # ClickHouse-shaped
    assert repos[0].repo == "ClickHouse/ClickHouse"
    assert repos[0].github_token == "tok-scalar"
    assert repos[0].path_prefixes == ("",)
    assert "src/Foo.cpp".startswith(repos[0].path_prefixes) and "docs/a.md".startswith(
        repos[0].path_prefixes
    )
    # entry 2 overrides what it declares, inherits the rest
    assert repos[1].repo == "ClickHouse/loom"
    assert repos[1].path_prefixes == ("server/", "sdk/")
    assert repos[1].github_token == "tok-scalar"
    assert repos[1].git_branch == repos[0].git_branch


def test_an_entry_takes_its_prefixes_as_a_json_list_or_a_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a", "git_dir": "var/code_repos/a.git",'
        '  "path_prefixes": ["server/", "sdk/"]},'
        ' {"namespace": "code-b", "git_dir": "var/code_repos/b.git", "path_prefixes": "server/"}]',
    )
    assert [r.path_prefixes for r in configured_repos()] == [("server/", "sdk/"), ("server/",)]


def test_an_entry_names_its_producer_or_leaves_it_to_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a"}, {"namespace": "code-b", "scip_producer": "clang"}]',
    )
    assert [r.scip_producer for r in configured_repos()] == ["", "clang"]


def test_an_entry_names_its_git_proxy_identity_and_a_malformed_one_skips_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry without one takes the deployment's default at fetch time; one that
    names something else is not fetched under a guess."""
    from server.code.domain.index import repos

    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a", "git_proxy_identity": "acme.widgets-indexer"},'
        ' {"namespace": "code-b"},'
        ' {"namespace": "code-c", "git_proxy_identity": "acme:widgets"},'
        ' {"namespace": "code-d", "git_proxy_identity": 7}]',
    )
    listed = {r.namespace: r.git_proxy_identity for r in configured_repos()}
    assert listed == {"code-a": "acme.widgets-indexer", "code-b": ""}
    for skipped in ("code-c", "code-d"):
        (reason,) = repos.config_errors_for(skipped)
        assert "git_proxy_identity" in reason and "skipped" in reason


def test_an_entry_names_its_indexer(monkeypatch: pytest.MonkeyPatch) -> None:
    """`indexer` says who builds the entry's index. The scalar entry and an entry that
    names none are this deployment's own. A value that is neither skips the entry:
    indexing it here would clone a repository the operator meant another instance to
    index."""
    from server.code.domain.index import repos

    assert [(r.namespace, r.indexer) for r in configured_repos()] == [("code-clickhouse", "local")]
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a", "indexer": "external"},'
        ' {"namespace": "code-b"},'
        ' {"namespace": "code-c", "indexer": " Local "},'
        ' {"namespace": "code-d", "indexer": "elsewhere"}]',
    )
    listed = configured_repos()
    assert [(r.namespace, r.indexer) for r in listed] == [
        ("code-a", "external"),
        ("code-b", "local"),
        ("code-c", "local"),
    ]
    assert [repos.externally_indexed(r) for r in listed] == [True, False, False]
    assert not repos.externally_indexed(None)
    assert [r.namespace for r in repos.local_repos()] == ["code-b", "code-c"]
    (reason,) = repos.config_errors_for("code-d")
    # The field and what it takes, never the value read: the reason is logged.
    assert reason == "code repo code-d skipped: indexer is not local|external"
    assert "elsewhere" not in reason
    assert repos.config_error_count() == 1


def test_an_externally_indexed_entry_shares_a_directory_only_with_its_own_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork and its upstream derive one clone directory, and the second of the two
    entries is skipped for it, whichever of them another instance indexes: entries on one
    `git_dir` are read as branches of one repository (`trunk_entry`), though an
    externally indexed one holds no clone. A release branch of the same repository
    shares the directory, whoever indexes it."""
    from server.code.domain.index import repos

    upstream = '{"namespace": "code-up", "repo": "acme/widgets"%s}'
    fork = '{"namespace": "code-fork", "repo": "other/widgets"%s}'
    release = '{"namespace": "code-rel", "repo": "acme/widgets", "git_branch": "release/1"%s}'
    external = ', "indexer": "external"'
    for first, second in (
        (upstream % "", fork % ""),
        (upstream % "", fork % external),
        (upstream % external, fork % ""),
        (upstream % external, fork % external),
    ):
        monkeypatch.setattr(settings, "code_repos_json", f"[{first}, {second}]")
        (held,) = configured_repos()
        assert held.namespace == "code-up"
        (reason,) = repos.config_errors_for("code-fork")
        # The two entries, and neither the directory nor a remote: the reason is logged.
        assert reason == (
            "code repo code-fork skipped: its clone directory is held by code-up with another "
            "git_remote; use one spelling of the remote, or set a separate git_dir"
        )
        assert held.git_dir and held.git_dir not in reason
    for first, second in (
        (upstream % "", release % external),
        (upstream % external, release % ""),
    ):
        monkeypatch.setattr(settings, "code_repos_json", f"[{first}, {second}]")
        up, rel = configured_repos()
        assert (up.namespace, rel.namespace) == ("code-up", "code-rel")
        assert up.git_dir == rel.git_dir and up.git_remote == rel.git_remote
        assert repos.trunk_entry(rel, [up, rel]) is up
        assert repos.config_error_count() == 0


def test_an_entry_whose_namespace_could_name_a_tier_tree_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tier's working tree is `<checkout>.<producer>`; a dot in a namespace could make
    it another entry's checkout. Other names are kept as they are."""
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-a"}, {"namespace": "code-a.python"}, {"namespace": "code_b"}]',
    )
    assert [r.namespace for r in configured_repos()] == ["code-a", "code_b"]


def test_invalid_json_degrades_to_scalar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_repos_json", "{not json")
    repos = configured_repos()
    assert len(repos) == 1 and repos[0].namespace == "code-clickhouse"


@pytest.mark.parametrize("raw", ['{"namespace": "code-loom"}', '"code-loom"'])
def test_json_that_is_not_an_array_degrades_to_scalar(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setattr(settings, "code_repos_json", raw)
    repos = configured_repos()
    assert len(repos) == 1 and repos[0].namespace == "code-clickhouse"


@pytest.mark.parametrize("raw", ["[]", " [ ] "])
def test_an_empty_array_configures_no_entries_and_is_no_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    """`LOOM_CODE_REPOS_JSON=[]` names no operator entry (the repositories all come
    from the registry), so nothing is configured and nothing is wrong: no scalar entry,
    no ERROR line and no count on the config-error gauge."""
    import logging

    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)
    monkeypatch.setattr(settings, "code_repos_json", raw)
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        assert configured_repos() == []
    assert repos.config_error_count() == 0
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


def test_malformed_json_and_a_non_array_keep_their_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The other side: unparseable JSON and a value that is not an array stay an
    ERROR with the scalar fallback, so a typo still degrades loudly."""
    import logging

    from server.code.domain.index import repos

    for raw in ("{not json", '{"namespace": "code-loom"}', "null"):
        monkeypatch.setattr(repos, "_config_errors", {})
        monkeypatch.setattr(repos, "_config_errors_logged", set())
        monkeypatch.setattr(repos, "_config_evaluated", False)
        monkeypatch.setattr(settings, "code_repos_json", raw)
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
            assert [r.namespace for r in configured_repos()] == ["code-clickhouse"]
        assert repos.config_error_count() == 1, raw
        assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1, raw


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_config_error_met_where_diagnostics_are_not_public_is_logged_later(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: NotPublic
) -> None:
    """A code search under private work, or later in a marked request, that first reads a
    malformed configuration writes no line and keeps no key, while the gauge counts the
    error: the next ordinary read logs it, once."""
    import logging

    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)
    monkeypatch.setattr(settings, "code_repos_json", "{not json")
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, repos.logger)  # what caplog's filter would hide
    with caplog.at_level(logging.ERROR, logger=repos.logger.name):
        with not_public(kind):
            configured_repos()
        assert lines == []
        assert repos.config_error_count() == 1
        configured_repos()
        configured_repos()
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def test_duplicate_and_nameless_entries_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "a"}, {"namespace": "a"}, {"repo": "x/y"}]',
    )
    repos = configured_repos()
    assert [r.namespace for r in repos] == ["a"]


def test_repo_for_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "a"}, {"namespace": "b", "org": "other"}]',
    )
    assert repo_for_namespace("clickhouse", "a") is not None
    assert repo_for_namespace("other", "b") is not None
    assert repo_for_namespace("clickhouse", "b") is None
    assert repo_for_namespace("clickhouse", "zzz") is None


def test_backfill_index_exit_code_tolerates_rate_not_perfection() -> None:
    from server.cli.code_backfill import backfill_index_exit_code

    # one pathological generated file in 10K must not exit 1 and abort a
    # `set -e` deploy before embeddings
    assert backfill_index_exit_code(10234, 1) == 0
    assert backfill_index_exit_code(10234, 102) == 0  # exactly 1%
    assert backfill_index_exit_code(10234, 103) == 1  # above the rate
    # small delta passes stay strict: one error IS the signal
    assert backfill_index_exit_code(3, 1) == 1
    assert backfill_index_exit_code(99, 1) == 1
    assert backfill_index_exit_code(100, 1) == 0
    assert backfill_index_exit_code(0, 0) == 0


def test_config_error_is_logged_once_then_read_as_a_gauge(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A config error would otherwise be logged once per worker pass and per
    metrics export. A condition is logged once per process; `config_error_count()` carries
    whether it still holds, for the `loom.code.repos_config_errors` gauge."""
    import logging

    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)
    assert repos.config_error_count() is None, "no observation before the first call"

    monkeypatch.setattr(settings, "code_repos_json", "{not json")
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        for _ in range(5):
            assert [r.namespace for r in configured_repos()] == ["code-clickhouse"]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "logged once per process" in errors[0].getMessage()
    assert repos.config_error_count() == 1

    # Per-entry conditions are states too, keyed so each logs once.
    caplog.clear()
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"}, {"repo": "x/y"}, {"namespace": "code-clickhouse"}]',
    )
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        configured_repos()
        configured_repos()
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 2
    assert repos.config_error_count() == 2

    # The condition clears: the gauge reads 0 and nothing more is logged.
    caplog.clear()
    monkeypatch.setattr(settings, "code_repos_json", '[{"namespace": "code-clickhouse"}]')
    with caplog.at_level(logging.ERROR, logger="loom.code_index.repos"):
        configured_repos()
    assert repos.config_error_count() == 0
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


# A value no service issued, standing where a token would: the cases below look for it,
# and for every other part of the URL, in what a refusal records and logs.
_FAKE_TOKEN = "EXAMPLE-NOT-A-SECRET"
# Remotes `parse_remote` refuses for the credential their user info can hold.
_CREDENTIAL_REMOTES = {
    "https-user": "https://ci-login@git.example/acme/widgets.git",
    "https-user-and-token": f"https://ci-login:{_FAKE_TOKEN}@git.example/acme/widgets.git",
    "https-token-as-user": f"https://{_FAKE_TOKEN}@git.example/acme/widgets.git",
    "ssh-password": f"ssh://ci-login:{_FAKE_TOKEN}@git.example/acme/widgets.git",
}
_URL_PARTS = ("ci-login", _FAKE_TOKEN, "git.example", "acme/widgets")
_HOLDS_A_CREDENTIAL = (
    "holds user info that can be a credential (a user name under https, a password under "
    "https or ssh); remove it from the URL (an HTTPS token goes in "
)
# Remotes an entry keeps as written: ones the parser takes, a path on the server, and one
# the parser refuses for another reason than a credential.
_KEPT_REMOTES = {
    "https": "https://git.example/acme/widgets.git",
    "scp-login": "git@github.com:acme/widgets.git",
    "ssh-login": "ssh://git@git.example/acme/widgets.git",
    "absolute-path": "/srv/mirrors/widgets.git",
    "relative-path": "./mirrors/widgets.git",
    "file-url": "file:///srv/mirrors/widgets.git",
    "another-scheme": "git+ssh://git@git.example/acme/widgets.git",
}


def _unlogged_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """No configuration error recorded or logged yet in this process."""
    from server.code.domain.index import repos

    monkeypatch.setattr(repos, "_config_errors", {})
    monkeypatch.setattr(repos, "_config_errors_logged", set())
    monkeypatch.setattr(repos, "_config_evaluated", False)


def _entries(monkeypatch: pytest.MonkeyPatch, *entries: dict[str, str]) -> None:
    import json

    monkeypatch.setattr(settings, "code_repos_json", json.dumps(list(entries)))


@pytest.mark.parametrize("remote", _CREDENTIAL_REMOTES.values(), ids=_CREDENTIAL_REMOTES)
def test_an_entry_whose_remote_holds_a_credential_is_skipped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, remote: str
) -> None:
    """Fails when an entry is read with a `git_remote` that holds a user name under https
    or a password, when its neighbour is not read, or when the configuration error or
    its log line holds a part of the URL: the remote is stored and shown to the
    namespace's viewers, and the token has its own field."""
    import logging

    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    _entries(
        monkeypatch,
        {"namespace": "code-kept", "repo": "acme/kept"},
        {"namespace": "code-refused", "repo": "acme/widgets", "git_remote": remote},
    )
    with caplog.at_level(logging.DEBUG, logger=repos.logger.name):
        assert [r.namespace for r in configured_repos()] == ["code-kept"]
    (logged,) = [r.getMessage() for r in caplog.records]
    assert logged.startswith("code repo code-refused skipped: ")
    assert not [part for part in _URL_PARTS if part in logged]
    assert repos.config_errors_for("code-refused") == [
        f"code repo code-refused skipped: git_remote {_HOLDS_A_CREDENTIAL}the entry's github_token)"
    ]
    assert repos.config_error_count() == 1
    assert repo_for_namespace("clickhouse", "code-refused") is None


@pytest.mark.parametrize("remote", _CREDENTIAL_REMOTES.values(), ids=_CREDENTIAL_REMOTES)
def test_the_scalar_entry_whose_remote_holds_a_credential_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, remote: str
) -> None:
    """Fails when the scalar entry is read with a `LOOM_CODE_GIT_REMOTE` that holds a
    credential, when the error or its log line holds a part of the URL, or when the
    error is not found by the scalar namespace, which a command run for that namespace
    prints it by. The error names the two settings the operator changes."""
    import logging

    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    monkeypatch.setattr(settings, "code_git_remote", remote)
    with caplog.at_level(logging.DEBUG, logger=repos.logger.name):
        assert configured_repos() == []
    refusal = (
        "code repo code-clickhouse skipped: LOOM_CODE_GIT_REMOTE "
        f"{_HOLDS_A_CREDENTIAL}LOOM_CODE_GITHUB_TOKEN)"
    )
    assert repos._config_errors == {"git_remote:code-clickhouse": refusal}
    assert repos.config_errors_for("code-clickhouse") == [refusal]
    assert repos.config_error_count() == 1
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "LOOM_CODE_GIT_REMOTE" in logged
    assert not [part for part in _URL_PARTS if part in logged]


def test_an_entry_that_inherits_the_scalar_remote_is_skipped_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry of the scalar repository that names no remote is read with a
    `LOOM_CODE_GIT_REMOTE` that holds a credential, when its error names the entry's own
    key, which it does not set, or when an entry with a remote of its own, named or
    derived from another repository, is skipped with it. With every entry skipped the
    scalar entry is not read in their place, and the one remote counts as one error."""
    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    inherited = (
        "skipped: LOOM_CODE_GIT_REMOTE, which the entry inherits, "
        f"{_HOLDS_A_CREDENTIAL}LOOM_CODE_GITHUB_TOKEN)"
    )
    monkeypatch.setattr(settings, "code_git_remote", _CREDENTIAL_REMOTES["https-user-and-token"])
    # A clone of its own: the scalar repository's is held by the skipped entries.
    own = {"git_remote": "https://github.com/ClickHouse/ClickHouse.git", "git_dir": "var/own.git"}
    _entries(
        monkeypatch,
        {"namespace": "code-clickhouse"},
        {"namespace": "code-clickhouse-26-1", "git_branch": "26.1"},
        {"namespace": "code-own", **own},
        {"namespace": "code-other", "repo": "acme/other"},
    )
    listed = {r.namespace: r.git_remote for r in configured_repos()}
    assert listed == {
        "code-own": "https://github.com/ClickHouse/ClickHouse.git",
        "code-other": "https://github.com/acme/other.git",
    }
    for skipped in ("code-clickhouse", "code-clickhouse-26-1"):
        assert repos.config_errors_for(skipped) == [f"code repo {skipped} {inherited}"]
    assert repos.config_error_count() == 2

    _entries(monkeypatch, {"namespace": "code-clickhouse"})
    assert configured_repos() == []
    assert repos._config_errors == {
        "git_remote:code-clickhouse": f"code repo code-clickhouse {inherited}"
    }
    assert repos.config_error_count() == 1


# Values no service issued, standing where an entry's remote and its token would.
_REMOTE_MARK = "REMOTE-MARK"
_TOKEN_MARK = "TOKEN-MARK"
_MARKED_URL = f"https://{_TOKEN_MARK}@git.example/{_REMOTE_MARK}.git"
# Array entries that name no namespace, each with what its configuration error says.
_UNNAMED: dict[str, tuple[object, str]] = {
    "object": (
        {"repo": "acme/x", "git_remote": _MARKED_URL, "github_token": _TOKEN_MARK},
        "its 'namespace' is missing or empty (its keys: ['git_remote', 'github_token', 'repo'])",
    ),
    "empty-namespace": (
        {"namespace": "", "git_remote": _MARKED_URL},
        "its 'namespace' is missing or empty (its keys: ['git_remote', 'namespace'])",
    ),
    "string": (_MARKED_URL, "it is a string, not an object"),
    "array": ([_MARKED_URL, _TOKEN_MARK], "it is an array, not an object"),
    "null": (None, "it is null, not an object"),
    "boolean": (True, "it is a boolean, not an object"),
    "number": (7, "it is a number, not an object"),
}


@pytest.mark.parametrize(("entry", "why"), _UNNAMED.values(), ids=_UNNAMED)
def test_the_error_of_an_entry_with_no_namespace_names_its_position_and_keys(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, entry: object, why: str
) -> None:
    """Fails when the configuration error of an array entry with no namespace, or its
    log line, holds a value of the entry: the entry can hold a remote and a token, and
    the error is logged. It names the entry's index and its keys, or what a value that
    is no object is; its neighbour is read, and no namespace finds the error."""
    import json
    import logging

    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    raw = json.dumps([{"namespace": "code-kept", "repo": "acme/kept"}, entry])
    monkeypatch.setattr(settings, "code_repos_json", raw)
    with caplog.at_level(logging.DEBUG, logger=repos.logger.name):
        assert [r.namespace for r in configured_repos()] == ["code-kept"]
    text = f"code repo entry at index 1 of LOOM_CODE_REPOS_JSON skipped: {why}"
    assert repos._config_errors == {"entry:1": text}
    (logged,) = [r.getMessage() for r in caplog.records]
    assert logged.startswith(text)
    assert not [mark for mark in (_REMOTE_MARK, _TOKEN_MARK) if mark in logged]
    assert repos.config_errors_for("1") == []


# What an entry holds for each error the loader reads it with, by the error's key.
_READ_WITH_AN_ERROR = {
    "classification": {"classification": "secret"},
    "restricted_org_readable": {"classification": "restricted", "org_readable": True},
    "audience_grants": {"audience_grants": "group:eng"},
    "audience_public_restricted": {"classification": "restricted", "audience_grants": ["public"]},
}


@pytest.mark.parametrize(("kind", "fields"), _READ_WITH_AN_ERROR.items(), ids=_READ_WITH_AN_ERROR)
def test_an_error_an_entry_is_read_with_is_no_reason_it_was_skipped(
    monkeypatch: pytest.MonkeyPatch, kind: str, fields: dict[str, object]
) -> None:
    """Fails when `config_errors_for` answers an error the loader read the entry with: a
    `loom code` command gives what it answers as the reason the namespace has no
    entry, and this entry is configured."""
    import json

    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    entry = {"namespace": "code-read", "repo": "acme/read", **fields}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    assert [r.namespace for r in configured_repos()] == ["code-read"]
    assert list(repos._config_errors) == [f"{kind}:code-read"]
    assert repos.config_errors_for("code-read") == []


# Entries of the scalar repository that name no remote, by where their token goes: the
# deployment's token is sent for an entry that names none of its own and no other
# server's forge.
_INHERITING = {
    "plain": ({}, "LOOM_CODE_GITHUB_TOKEN"),
    "forgejo": ({"forge": "forgejo"}, "the entry's github_token"),
    "git": ({"forge": "git"}, "the entry's github_token"),
    "own-token": ({"github_token": "tok-entry"}, "the entry's github_token"),
}


@pytest.mark.parametrize(("fields", "token"), _INHERITING.values(), ids=_INHERITING)
def test_the_refusal_of_an_inherited_remote_names_where_the_entry_s_token_goes(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, str], token: str
) -> None:
    """Fails when the error of an entry skipped for the scalar's remote sends the
    operator to `LOOM_CODE_GITHUB_TOKEN` for an entry git never sends that token for:
    one whose `forge` names another server, or one with a token of its own."""
    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    monkeypatch.setattr(settings, "code_git_remote", _CREDENTIAL_REMOTES["https-user-and-token"])
    _entries(monkeypatch, {"namespace": "code-branch", **fields})
    assert configured_repos() == []
    assert repos.config_errors_for("code-branch") == [
        "code repo code-branch skipped: LOOM_CODE_GIT_REMOTE, which the entry inherits, "
        f"{_HOLDS_A_CREDENTIAL}{token})"
    ]


@pytest.mark.parametrize("scalar_namespace", ["code-x", "code-y"])
def test_the_scalar_entry_does_not_stand_in_for_an_entry_skipped_for_a_credential(
    monkeypatch: pytest.MonkeyPatch, scalar_namespace: str
) -> None:
    """Fails when, with its one array entry skipped for a credential, the loader reads
    the scalar entry in its place: under the entry's own namespace that is another
    configuration of it, and under another namespace one the array never listed."""
    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    monkeypatch.setattr(settings, "code_org", "acme")
    monkeypatch.setattr(settings, "code_repo", "acme/x")
    monkeypatch.setattr(settings, "code_namespace", scalar_namespace)
    monkeypatch.setattr(settings, "code_git_remote", "")
    remote = f"https://{_FAKE_TOKEN}@github.com/acme/x.git"
    _entries(monkeypatch, {"namespace": "code-x", "git_remote": remote})
    assert configured_repos() == []
    assert set(repos._config_errors) == {"git_remote:code-x"}
    assert repos.config_error_count() == 1


def test_the_scalar_entry_stands_in_where_no_entry_is_skipped_for_a_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rule for a credential takes the scalar entry away where no entry
    was skipped for one: an array that does not parse, and an array whose every entry
    is skipped for another reason, are read as the scalar entry."""
    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    for raw in ('[{"namespace": "code-x"', '[{"namespace": "code.x"}]'):
        monkeypatch.setattr(settings, "code_repos_json", raw)
        assert [r.namespace for r in configured_repos()] == ["code-clickhouse"]
        assert repos.config_error_count() == 1


def test_a_credential_is_asked_about_after_every_other_reason_to_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an entry another check skips is recorded as skipped for a credential:
    the entries skipped for a credential are exactly the ones every other check takes,
    so they still claim their clone, and an entry another check skips leaves the scalar
    entry to stand in."""
    from server.code.domain.index import repos

    _unlogged_errors(monkeypatch)
    remote = _CREDENTIAL_REMOTES["https-user-and-token"]
    _entries(
        monkeypatch,
        {"namespace": "code-a", "repo": "acme/a", "git_remote": remote, "indexer": "remote"},
    )
    assert [r.namespace for r in configured_repos()] == ["code-clickhouse"]
    assert set(repos._config_errors) == {"indexer:code-a"}

    held = {"repo": "acme/a", "git_dir": "var/code_repos/a.git"}
    _entries(
        monkeypatch,
        {"namespace": "code-a", "git_remote": remote, **held},
        {"namespace": "code-b", "git_remote": "https://git.example/acme/widgets.git", **held},
    )
    assert configured_repos() == []
    assert set(repos._config_errors) == {"git_remote:code-a", "git_dir:code-b"}


@pytest.mark.parametrize("remote", _KEPT_REMOTES.values(), ids=_KEPT_REMOTES)
def test_an_entry_keeps_a_remote_that_holds_no_credential(
    monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    """Fails when the check for a credential skips or rewrites an entry whose remote
    holds none: a URL or `login@host:path` the parser takes, a path on the server, a
    `file` URL, and a remote the parser refuses for another reason, which the entry
    keeps as written. The scalar entry keeps each the same way."""
    from server.code.domain.index import repos

    _entries(monkeypatch, {"namespace": "code-w", "repo": "acme/widgets", "git_remote": remote})
    (entry,) = configured_repos()
    assert (entry.namespace, entry.git_remote) == ("code-w", remote)
    assert repos.config_error_count() == 0

    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(settings, "code_git_remote", remote)
    (scalar,) = configured_repos()
    assert (scalar.namespace, scalar.git_remote) == ("code-clickhouse", remote)
    assert repos.config_error_count() == 0
