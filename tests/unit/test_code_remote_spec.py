from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server.code.domain.index.remote import parse_remote, repo_key, written_ref

SERVER = Path(__file__).resolve().parents[2] / "server"
REMOTE = "server.code.domain.index.remote"
# What reduces and hashes the remote of a registry entry.
OF_AN_ENTRY = {"repo_tag", "host_owner_name"}


@pytest.mark.parametrize(
    ("value", "repo", "url", "provider"),
    [
        ("acme/widget", "acme/widget", "https://github.com/acme/widget.git", "github"),
        (
            "https://github.com/acme/widget.git",
            "acme/widget",
            "https://github.com/acme/widget.git",
            "github",
        ),
        (
            "https://gitlab.com/acme/platform/widget",
            "gitlab.com/acme/platform/widget",
            "https://gitlab.com/acme/platform/widget.git",
            "gitlab",
        ),
        (
            "git@bitbucket.org:acme/widget.git",
            "bitbucket.org/acme/widget",
            "git@bitbucket.org:acme/widget.git",
            "bitbucket",
        ),
        (
            "ssh://git@git.example.com:2222/team/widget",
            "git.example.com/team/widget",
            "ssh://git@git.example.com:2222/team/widget.git",
            "git",
        ),
    ],
)
def test_parse_remote(value: str, repo: str, url: str, provider: str) -> None:
    got = parse_remote(value)
    assert (got.repo, got.url, got.provider) == (repo, url, provider)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "./repo",
        "/srv/repo",
        "file:///srv/repo",
        "https://token@example.com/a/b",
        "https://x/a/../b",
        "acme/.git",
        "acme/.GIT",
        "https://github.com/acme/.GIT",
        "https://github.com/acme/./widget",
        "https://github.com/acme/%2e/widget",
        "https://github.com/acme/x/%2E%2E/widget",
        "https://github.com/acme//widget",
        "https://\uff47ithub.com/acme/widget",
        "git@\uff47ithub.com:acme/widget.git",
        "https://github%2ecom/acme/widget",
    ],
)
def test_parse_remote_refuses_unsafe_or_local_values(value: str) -> None:
    with pytest.raises(ValueError):
        parse_remote(value)


def test_an_absolute_scp_path_is_kept_as_given() -> None:
    got = parse_remote("git@git.example.com:/srv/team/widget.git")
    assert got.url == "git@git.example.com:/srv/team/widget.git"
    assert got.repo == "git.example.com/srv/team/widget"


def test_a_www_github_remote_parses_as_before() -> None:
    """Rows stored with this spelling keep their provider, slug and mirror."""
    from tests.unit.code_fixtures import repo_config

    got = parse_remote("https://www.github.com/acme/widget")
    assert (got.repo, got.url, got.provider) == (
        "www.github.com/acme/widget",
        "https://www.github.com/acme/widget.git",
        "git",
    )
    cfg = repo_config(repo=got.repo, git_remote=got.url)
    assert cfg.provider == "git"  # no GitHub API call with a www slug


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/acme/widget.git",
        "https://github.com/Acme/Widget",
        "https://www.github.com/acme/widget/",
        "https://github.com./acme/widget.GIT",
        "https://github.com:443/acme/widget",
        "ssh://git@ssh.github.com:443/acme/widget.git",
        "ssh://git@github.com:22/acme/widget",
        "git@github.com:acme/widget.git",
        "git@www.github.com:/acme/widget",
        "https://github.com/acme/wid%67et",
        "https://github.com/acme/./widget",
        "https://github.com/acme/%2e/widget",
        "https://github.com/acme/other/%2e%2e/widget",
        "https://github.com/acme//widget",
        "https://\uff47ithub.com/acme/widget",  # fullwidth g
        "https://\uff47ithub.com./acme/widget",  # and a trailing dot
    ],
)
def test_every_spelling_of_a_github_remote_has_one_key(remote: str) -> None:
    assert repo_key("", remote) == repo_key("acme/widget", "") == "github.com/acme/widget"


def test_keys_tell_repositories_and_hosts_apart() -> None:
    assert repo_key("acme/widget", "") != repo_key("other/widget", "")
    assert repo_key("group/tool", "https://gitlab.com/group/tool.git") == "gitlab.com/group/tool"
    assert repo_key("group/tool", "") != repo_key("", "https://gitlab.com/group/tool")
    # every host's path is compared without case
    assert repo_key("", "https://git.example.com/Team/Widget") == "git.example.com/team/widget"
    # a non-default port tells two servers on one host apart; 80, 443 and 22 do not
    assert repo_key("", "https://git.example.com:8443/t/w") == "git.example.com:8443/t/w"
    assert repo_key("", "http://git.example.com:80/t/w") == "git.example.com/t/w"
    # a local path or file:// mirror leaves the entry's repo to decide
    assert repo_key("acme/widget", "/srv/mirrors/widget.git") == "github.com/acme/widget"
    assert repo_key("acme/widget", "file:///srv/mirrors/widget.git") == "github.com/acme/widget"
    mirrored = repo_key("git.example.com/tool", "/srv/mirrors/tool.git")
    assert mirrored == repo_key("", "https://git.example.com/tool.git") == "git.example.com/tool"
    # a host taken from the entry's repo folds as a remote's host does
    assert repo_key("www.github.com/acme/widget", "/srv/m.git") == "github.com/acme/widget"
    assert repo_key("GitLab.example.com./g/t", "/srv/m.git") == "gitlab.example.com/g/t"
    assert repo_key("github.com:443/acme/widget", "/srv/m.git") == "github.com/acme/widget"
    assert repo_key("git.example.com:8443/t", "/srv/m.git") == "git.example.com:8443/t"
    # a port is ASCII decimal digits, as a URL's is: superscript two is a digit and none
    assert repo_key("git.example.com:²/t", "/srv/m.git") == "git.example.com/t"
    # the other hosts' ssh-over-443 names and any port
    assert repo_key("", "ssh://git@altssh.gitlab.com:443/g/t.git") == "gitlab.com/g/t"
    assert repo_key("", "ssh://git@altssh.bitbucket.org:443/a/w") == "bitbucket.org/a/w"
    assert repo_key("", "https://www.gitlab.com/g/t") == "gitlab.com/g/t"
    assert repo_key("", "https://www.bitbucket.org/a/w.git") == "bitbucket.org/a/w"
    assert repo_key("", "https://bitbucket.org:8443/a/w") == "bitbucket.org/a/w"


@pytest.mark.parametrize(
    ("ref", "shown"),
    [
        ("acme/billing", "acme/billing"),
        (" repo:0123456789 ", "repo:0123456789"),
        ("https://user:token@github.com/acme/billing.git", "github.com/acme/billing"),
        ("git@github.com:acme/billing.git", "github.com/acme/billing"),
        ("https://user:token@git.example.com:8443/acme", "git.example.com/acme"),
        ("user:token@git.example.com/acme", "git.example.com/acme"),
        ("https://user:token@git.example.com", "git.example.com"),
        (
            "https://ci@corp.example:made-up@git.example/acme/api.git",
            "git.example/acme/api",
        ),
        ("https://ci:made/up@git.example/acme/api.git", "git.example/acme/api"),
        ("helper::https://ci:made-up@git.example/acme/api", "helper/:https/git.example"),
        ("\ufeffhttps://ci:made-up@git.example/acme/api.git", "git.example/acme/api"),
        # a reduction with an `@` in any part names nothing: the text before it can be a
        # part of a user info the reader does not cut
        ("https:///ci:made-up@git.example/acme/api", ""),
        ("ci:made/up@git.example/acme/api", ""),
        ("ci:tok/en/more@git.example/acme/api", ""),
        ("https://proxy.example/https://ci:made-up@git.example/acme/api.git", ""),
        # the host part of three parts is read after its last `@`
        ("first.last@corp.example@git.example:acme/api.git", "git.example/acme/api"),
        # a value with a query or a fragment names nothing, with a scheme or without one
        ("https://git.example/acme/api.git?name=value", ""),
        ("https://git.example/acme/api.git#name=value", ""),
        ("acme/api?name=value", ""),
    ],
)
def test_a_written_ref_keeps_no_scheme_or_user_info(ref: str, shown: str) -> None:
    """Named in a refusal, a reference keeps no credentials, also when it names no
    owner/name, when its user info holds an `@` or a raw `/`, behind a remote-helper
    prefix, and after a character that renders as nothing; one whose reduction holds an
    `@`, in a part it shows or past them, is not named, nor is one that holds a `?` or
    a `#`. An `@` in the host part of three parts is read as the end of a login."""
    assert written_ref(ref) == shown


def _entry_reductions(tree: ast.Module) -> list[ast.Call]:
    """The calls in `tree` of a function of OF_AN_ENTRY: by a name the module imports
    from REMOTE, or through a name it imports that module under."""
    names: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == REMOTE:
            names |= {a.asname or a.name for a in node.names if a.name in OF_AN_ENTRY}
        elif isinstance(node, ast.ImportFrom) and f"{node.module}.remote" == REMOTE:
            modules |= {a.asname or a.name for a in node.names if a.name == "remote"}
        elif isinstance(node, ast.Import):
            modules |= {a.asname for a in node.names if a.name == REMOTE and a.asname}
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        by_name = isinstance(f, ast.Name) and f.id in names
        by_module = (
            isinstance(f, ast.Attribute)
            and f.attr in OF_AN_ENTRY
            and isinstance(f.value, ast.Name)
            and f.value.id in modules
        )
        if by_name or by_module:
            calls.append(node)
    return calls


def test_the_registry_reduction_is_called_with_the_remote_of_an_entry_alone() -> None:
    """Fails when a module of server/ other than remote.py calls `repo_tag` or
    `host_owner_name` with an argument that names no `git_remote`: the two reduce and
    hash the remote of a registry entry, whose id they keep whatever its path holds. A
    reference a request, a document, a command or a checkout names is reduced by
    `identity_parts` and hashed by `reference_tag`."""
    found = 0
    other: list[str] = []
    for path in sorted(SERVER.rglob("*.py")):
        if path == SERVER / "code" / "domain" / "index" / "remote.py":
            continue
        text = path.read_text(encoding="utf-8")
        if not any(name in text for name in OF_AN_ENTRY):
            continue
        for call in _entry_reductions(ast.parse(text)):
            found += 1
            if "git_remote" not in ast.unparse(call.args[0]):
                other.append(f"{path.relative_to(SERVER.parent)}:{call.lineno}")
    assert other == []
    assert found >= 10, "the walk reads the registry's own call sites"
