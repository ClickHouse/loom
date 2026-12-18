from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server.code.domain.index.remote import parse_remote, repo_key, written_ref

SERVER = Path(__file__).resolve().parents[2] / "server"
REMOTE = "server.code.domain.index.remote"
# What reduces and hashes the remote of a registry entry.
OF_AN_ENTRY = {"repo_tag", "host_owner_name"}
# The functions that take an entry's remote as their `git_remote` parameter and pass it.
PASSES_ITS_PARAMETER = {
    ("server/code/domain/index/repo_documents.py", "repo_id"),
    ("server/code/domain/draft_doc.py", "repo_ref"),
}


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


class _Sources:
    """The modules under `root`/server whose text holds a name a function of OF_AN_ENTRY
    goes by, each parsed once, with the names it binds to one of the two by an import."""

    def __init__(self, root: Path) -> None:
        self.root = root
        texts = {p: p.read_text(encoding="utf-8") for p in sorted((root / "server").rglob("*.py"))}
        known = set(OF_AN_ENTRY)
        while True:  # a module can import one of the two under another name
            self.paths = {
                self._module(p): p
                for p, text in texts.items()
                if "import *" in text or any(name in text for name in known)
            }
            self.trees = {m: ast.parse(texts[p]) for m, p in self.paths.items()}
            self.bound: dict[str, set[str]] = {REMOTE: set(OF_AN_ENTRY)}
            names = set().union(*(self.names(m) for m in self.paths))
            if names <= known:
                break
            known |= names

    def _module(self, path: Path) -> str:
        parts = path.relative_to(self.root).with_suffix("").parts
        return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)

    def source(self, module: str, node: ast.ImportFrom) -> str:
        """The module a `from ... import` of `module` names, a relative one resolved."""
        if not node.level:
            return node.module or ""
        package = module.split(".")
        if self.paths[module].name != "__init__.py":
            package = package[:-1]
        base = package[: len(package) - node.level + 1]
        return ".".join([*base, *([node.module] if node.module else [])])

    def names(self, module: str) -> set[str]:
        """The names `module` binds to a function of OF_AN_ENTRY: the two in REMOTE, and
        in another module each one an import statement takes, under the name it gives
        it, from a module that binds it."""
        if module in self.bound or module not in self.trees:
            return self.bound.get(module, set())
        found = self.bound.setdefault(module, set())
        for node in ast.walk(self.trees[module]):
            if not isinstance(node, ast.ImportFrom):
                continue
            there = self.names(self.source(module, node))
            for a in node.names:
                if a.name == "*":
                    found |= there
                elif a.name in there:
                    found.add(a.asname or a.name)
        return found

    def holders(self, module: str) -> dict[str, str]:
        """The expressions of `module` that name a module binding one of the two: a
        dotted `import`, the name an `import ... as` or a `from ... import` gives it."""
        held: dict[str, str] = {}
        for node in ast.walk(self.trees[module]):
            if isinstance(node, ast.Import):
                held |= {a.asname or a.name: a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                source = self.source(module, node)
                held |= {a.asname or a.name: f"{source}.{a.name}" for a in node.names}
        return {text: named for text, named in held.items() if self.names(named)}


def _first_argument(call: ast.Call) -> ast.expr | None:
    return call.args[0] if call.args else call.keywords[0].value if call.keywords else None


def _of_an_entry(arg: ast.expr | None, passes_parameter: bool) -> bool:
    """Whether a call's first argument is the remote of a registry entry: its
    `git_remote` field, alone or before an `or`, or the `git_remote` parameter of one of
    PASSES_ITS_PARAMETER."""
    if isinstance(arg, ast.BoolOp) and isinstance(arg.op, ast.Or):
        arg = arg.values[0]
    if isinstance(arg, ast.Attribute):
        return arg.attr == "git_remote"
    return passes_parameter and isinstance(arg, ast.Name) and arg.id == "git_remote"


def _entry_loads(root: Path) -> tuple[int, list[str]]:
    """Every load of a function of OF_AN_ENTRY in the modules under `root`/server other
    than REMOTE, by whatever import it is reached: (how many are a call whose first
    argument, positional or keyword, is the remote of a registry entry, each other one
    as `file:line`)."""
    sources = _Sources(root)
    calls, other = 0, []
    for module, path in sources.paths.items():
        if module == REMOTE:
            continue
        tree, names, holders = sources.trees[module], sources.names(module), sources.holders(module)
        held = set().union(*(sources.names(named) for named in holders.values()))
        called = {id(n.func): n for n in ast.walk(tree) if isinstance(n, ast.Call)}
        inside = {
            id(n): f.name
            for f in ast.walk(tree)
            if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)
            for n in ast.walk(f)
            if isinstance(n, ast.Call)
        }
        where = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            by_name = isinstance(node, ast.Name) and node.id in names
            by_module = (
                isinstance(node, ast.Attribute)
                and node.attr in held
                and node.attr in sources.names(holders.get(ast.unparse(node.value), ""))
            )
            if not (by_name or by_module) or not isinstance(node.ctx, ast.Load):
                continue
            call = called.get(id(node))
            passes = (where, inside.get(id(call), "")) in PASSES_ITS_PARAMETER
            if call is not None and _of_an_entry(_first_argument(call), passes):
                calls += 1
            else:
                other.append(f"{where}:{node.lineno}")
    return calls, sorted(other)


def test_the_registry_reduction_is_called_with_the_remote_of_an_entry_alone() -> None:
    """Fails when a module of server/ other than remote.py reads `repo_tag` or
    `host_owner_name`, by whatever import it reaches it, otherwise than to call it with
    the `git_remote` of a registry entry as its first argument: the two reduce and hash
    the remote of an entry, whose id they keep whatever its path holds. A reference a
    request, a document, a command or a checkout names is reduced by `identity_parts`
    and hashed by `reference_tag`. The count is every call site: a new one is a new
    reader of an entry's remote, and is added here."""
    assert _entry_loads(SERVER.parent) == (13, [])


# A module of a source tree and the lines of it the walk names; none for a module that
# calls one of the two with the remote of an entry.
PLANTED: dict[str, tuple[str, list[int]]] = {
    "server/code/app/memory_links.py": (
        "from server.code.domain.index.remote import repo_tag\n\n"
        "def tags(entries):\n    return [repo_tag(c.git_remote or c.repo) for c in entries]\n",
        [],
    ),
    # through another module that imports it
    "server/memory/app/event_refs.py": (
        "from server.code.app import memory_links as code\n\n"
        "def tag(found):\n    return code.repo_tag(found.url_repo)\n",
        [4],
    ),
    # a bare reference
    "server/memory/app/mapped.py": (
        "from server.code.domain.index.remote import repo_tag\n\n"
        "def tags(urls):\n    return list(map(repo_tag, urls))\n",
        [4],
    ),
    # a keyword call
    "server/memory/app/keyword.py": (
        "from server.code.domain.index import remote\n\n"
        "def tag(url):\n    return remote.repo_tag(remote=url)\n",
        [4],
    ),
    # a dotted import with no alias, a relative import, a star import and another name
    "server/cli/dotted.py": (
        "import server.code.domain.index.remote\n\n"
        "def tag(url):\n    return server.code.domain.index.remote.host_owner_name(url)\n",
        [4],
    ),
    "server/code/domain/index/beside.py": (
        "from . import remote\nfrom .remote import host_owner_name\n\n"
        "def names(url):\n    return host_owner_name(url), remote.repo_tag(url)\n",
        [5, 5],
    ),
    "server/cli/starred.py": (
        "from server.code.domain.index.remote import *\n\n"
        "def tag(url):\n    return repo_tag(url)\n",
        [4],
    ),
    "server/cli/renamed.py": (
        "from server.code.domain.index.remote import repo_tag as tag_of\n\n"
        "def tag(url):\n    git_remote = url\n    return tag_of(git_remote)\n",
        [5],
    ),
    # a function of the same name that another module defines is not the registry's
    "server/memory/domain/user_corrections.py": (
        "def repo_tag(tags):\n    return next(iter(tags), '')\n",
        [],
    ),
    "server/memory/app/user_corrections.py": (
        "from server.memory.domain import user_corrections as uc\n\n"
        "def tag(state):\n    return uc.repo_tag(state.extra_tags), state.repo_tag\n",
        [],
    ),
}


def test_the_walk_names_each_other_way_to_reach_the_registry_reduction(tmp_path: Path) -> None:
    """Fails when the walk passes a load of `repo_tag` or `host_owner_name` that is no
    call with the remote of an entry: one reached through another module that imports
    it, a bare reference passed on, a keyword call with another value, a dotted, a
    relative or a star import, another name given at the import, or a local variable
    named `git_remote`; or when it names a function of the same name that another
    module defines, or a field of that name."""
    (tmp_path / "server/code/domain/index").mkdir(parents=True)
    (tmp_path / "server/code/domain/index/remote.py").write_text("def repo_tag(remote): ...\n")
    for name, (text, _) in PLANTED.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    named = sorted(f"{name}:{line}" for name, (_, lines) in PLANTED.items() for line in lines)
    assert _entry_loads(tmp_path) == (1, named)
