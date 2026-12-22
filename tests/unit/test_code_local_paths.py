"""A repository added by its path on the server (`server.code.app.index.local_paths`):
which directories LOOM_CODE_LOCAL_ROOTS lists, which paths `admit` takes and the
sentence for each it refuses, with no link followed, and the rule every later clone and
fetch of such an entry asks (`path_entry_skip`), which stops them once sign-in is on,
the server is opened to another machine, the sandbox is gone, the directory is taken off
the list or no job reads the path under it."""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import dataclasses
import errno
import inspect
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import (
    bootstrap,
    compiler_tier,
    gitrepo,
    ingest_pass,
    local_paths,
    mirrors,
    pass_fetch,
    repo_registry,
    sandbox,
)
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.domain.index.remote import path_repo_name, server_path
from server.core import paths
from server.settings import Settings, catalog, settings
from tests.unit import single_user
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git


@pytest.fixture(autouse=True)
def _directories_resolved_for_this_test() -> Any:
    """The listed directories are resolved once per value in a process; each test
    resolves its own, since its HOME and its links are its own."""
    catalog._local_roots.cache_clear()
    yield
    catalog._local_roots.cache_clear()


def _list(monkeypatch: pytest.MonkeyPatch, *directories: Path | str) -> None:
    """LOOM_CODE_LOCAL_ROOTS lists `directories`, resolved now as the load resolves
    them."""
    monkeypatch.setattr(settings, "code_local_roots", ",".join(map(str, directories)))
    settings.code_local_root_dirs()


@contextlib.contextmanager
def _no_disk(monkeypatch: pytest.MonkeyPatch, under: Path | str | None = "/") -> Iterator[None]:
    """Inside the block, every call that resolves, stats or opens `under` or a path
    beneath it fails the test: any absolute path, unless the test names one. With None
    every such call fails it, a name looked up in an open directory included. The block
    ends it: the report of a failure reads source files."""
    top = str(under).rstrip("/")

    def _guarded(real: Any) -> Any:
        def _read(*args: Any, **kwargs: Any) -> Any:
            first = args[0] if args else ""
            asked = os.fsdecode(first) if isinstance(first, str | bytes | os.PathLike) else ""
            if under is None or asked == top or asked.startswith(top + "/"):
                raise AssertionError(f"the disk was read: {args}")
            return real(*args, **kwargs)

        return _read

    with monkeypatch.context() as patched:
        patched.setattr(os.path, "realpath", _guarded(os.path.realpath))
        for name in ("stat", "lstat", "open", "readlink", "listdir", "scandir"):
            patched.setattr(os, name, _guarded(getattr(os, name)))
        yield


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """A server whose HOME is `<tmp>/home`, whose mirrors and checkouts sit under
    `<tmp>/data`, and which lists `~/src`: (HOME, the listed directory)."""
    base = Path(os.path.realpath(tmp_path))
    home, data = base / "home", base / "data"
    src = home / "src"
    src.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(settings, "code_repos_root", str(data / "repos"))
    monkeypatch.setattr(settings, "code_scip_checkout_dir", str(data / "checkouts"))
    _list(monkeypatch, "~/src")
    return home, src


def _checkout(path: Path) -> Path:
    """A directory with a `.git` directory, which is all `admit` reads of a checkout."""
    (path / ".git").mkdir(parents=True)
    return path


def _refusal(path: Path | str) -> str:
    with pytest.raises(ValueError) as refused:
        local_paths.admit(str(path))
    return str(refused.value)


# --- the setting ------------------------------------------------------------------------


def _load(**fields: str) -> Settings:
    return Settings(_env_file=None, **fields)  # type: ignore[arg-type]


def test_the_setting_lists_absolute_directories_and_ones_under_the_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an absolute entry or one that starts with `~/` does not load, when
    the accessor does not expand `~/` against the server's HOME or resolve a link in an
    entry, or when a directory listed twice, in two spellings, is answered twice."""
    base = Path(os.path.realpath(tmp_path))
    (base / "home" / "src").mkdir(parents=True)
    (base / "work").mkdir()
    (base / "link").symlink_to(base / "work")
    monkeypatch.setenv("HOME", str(base / "home"))
    loaded = _load(code_local_roots=f" ~/src , {base}/link,,{base}/work/ ,{base}/absent")
    assert loaded.code_local_root_dirs() == (
        str(base / "home" / "src"),
        str(base / "work"),
        str(base / "absent"),
    )


def test_of_two_listed_directories_one_under_the_other_the_outer_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a directory listed under another listed one stays on the list,
    written under it or leading under it through a link: a path under it would be
    walked from it and a job would mount it by its own path, which whoever writes under
    the outer directory can turn into a link. A directory whose name only starts as a
    listed one's stays, and `/` keeps no other."""
    base = Path(os.path.realpath(tmp_path))
    (base / "work" / "team" / "deep").mkdir(parents=True)
    (base / "work-old").mkdir()
    (base / "link").symlink_to(base / "work" / "team")
    monkeypatch.setenv("HOME", str(base))
    listed = f"~/work/team/deep,{base}/link,{base}/work-old,~/work,{base}/work/team"
    assert _load(code_local_roots=listed).code_local_root_dirs() == (
        str(base / "work-old"),
        str(base / "work"),
    )
    assert _load(code_local_roots=f"{base}/work,/,{base}").code_local_root_dirs() == ("/",)
    _list(monkeypatch, base / "work" / "team", base / "work")
    assert gitrepo.listed_root(str(base / "work" / "team" / "a")) == str(base / "work")


def test_an_empty_setting_lists_no_directory() -> None:
    """Fails when the default lists a directory: a path is refused until an operator
    lists one."""
    assert Settings.model_fields["code_local_roots"].default == ""
    assert _load().code_local_root_dirs() == ()
    assert _load(code_local_roots=" , ").code_local_root_dirs() == ()


@pytest.mark.parametrize(
    "entry",
    [
        "src", "./src", "../src", "~", "~other/src", "$HOME/src", "/srv/a\x00b", "/srv/a\x85b",
        "/srv/a\udc80b",  # a byte of the environment that is not UTF-8
    ],
)  # fmt: skip
def test_the_setting_refuses_an_entry_that_is_no_absolute_directory(entry: str) -> None:
    """Fails when an entry that is relative, names another user's home, or holds a
    control character or half of a surrogate pair loads: what it names would depend on
    where the server was started, or would not be text an operator reads or an answer
    can carry."""
    with pytest.raises(ValueError, match="LOOM_CODE_LOCAL_ROOTS entry .* must be an absolute"):
        _load(code_local_roots=f"/srv/src,{entry}")


# --- which listed directory holds a path ------------------------------------------------


def test_the_listed_directory_of_a_path_is_the_one_that_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a path under a listed directory is answered another one or none, when
    a sibling whose name starts as a listed directory's does, or a path that leaves
    through `..`, is answered one, or when the disk is read to answer."""
    _list(monkeypatch, "/work/src", "/work/src/team", "/srv")
    holds = {
        "/work/src/team/a": "/work/src",
        "/work/src/team": "/work/src",
        "/work/src/a/b": "/work/src",
        "/work/src//a/./b/": "/work/src",
        "/work/src": "/work/src",
        "/srv/a": "/srv",
        "/work/src-old/a": "",
        "/work": "",
        "/work/src/../etc": "",
        "/": "",
        "/srvx": "",
        "work/src/a": "",
    }
    with _no_disk(monkeypatch):
        answered = {path: gitrepo.listed_root(path) for path in holds}
    assert answered == holds


def test_no_path_is_under_a_listed_directory_while_none_is_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a path has a listed directory though the setting is empty."""
    _list(monkeypatch)
    assert gitrepo.listed_root("/work/src/a") == "" and gitrepo.listed_root("/") == ""


def test_a_root_directory_on_the_list_holds_every_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `/` on the list holds no path: the text test would then admit less
    than the operator listed, silently. `admit` refuses what `/` holds for another
    reason, with its sentence: it is above the server's home."""
    _list(monkeypatch, "/")
    assert gitrepo.listed_root("/work/src/a") == "/" and gitrepo.listed_root("/") == "/"


# --- what `admit` takes -----------------------------------------------------------------


def test_a_checkout_under_a_listed_directory_of_the_home_is_admitted(host: Any) -> None:
    """Fails when a checkout under `~/src` is refused though HOME itself is never
    mounted, or when its name and its stored path are not those of the path as written,
    with a repeated or trailing `/` dropped."""
    _home, src = host
    repo = _checkout(src / "Team Repo")
    expected = (path_repo_name(str(repo)), str(repo))
    assert expected[0].endswith("/team-repo")
    assert local_paths.admit(str(repo)) == expected
    assert local_paths.admit(f"{src}//Team Repo/") == expected
    # two `/` at the start are dropped where the path is read (`server_path`)
    assert local_paths.admit(server_path(f"/{src}/Team Repo")) == expected


def test_a_path_is_written_under_a_listed_directory_as_the_server_holds_it(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a directory listed with a trailing `/` holds no path, or when a path
    written through a link the operator listed is admitted: the list is resolved once,
    at load, a path is compared with it as written, and the sentence shows the
    directory to write."""
    home, src = host
    repo = _checkout(src / "repo")
    (home / "code").symlink_to(src)
    _list(monkeypatch, f"{home}/code/")
    assert settings.code_local_root_dirs() == (str(src),)
    assert local_paths.admit(str(repo)) == (path_repo_name(str(repo)), str(repo))
    with _no_disk(monkeypatch, under=None):
        refusal = _refusal(home / "code" / "repo")
    assert refusal == local_paths.not_listed() and refusal.endswith(f": {src}")


def test_a_bare_repository_and_the_listed_directory_itself_are_admitted(host: Any) -> None:
    """Fails when a bare repository (a `HEAD` file and an `objects` directory, no
    `.git`) is refused, or when the listed directory cannot itself be the repository."""
    _home, src = host
    bare = src / "widgets.git"
    (bare / "objects").mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    assert local_paths.admit(str(bare)) == (path_repo_name(str(bare)), str(bare))
    _checkout(src)
    assert local_paths.admit(str(src)) == (path_repo_name(str(src)), str(src))


def test_a_real_checkout_and_its_bare_clone_are_admitted(host: Any) -> None:
    """Fails when what git itself writes for a checkout or for a bare clone is not what
    `admit` takes for one."""
    _home, src = host
    repo = src / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "initial")
    git(src, "clone", "-q", "--bare", str(repo), "bare.git")
    assert local_paths.admit(str(repo))[1] == str(repo)
    assert local_paths.admit(str(src / "bare.git"))[1] == str(src / "bare.git")


# --- what `admit` refuses, each with its sentence ---------------------------------------


def test_a_path_under_no_listed_directory_is_refused_in_one_sentence(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a path outside the listed directories is admitted, or is answered
    another sentence for a checkout that is there than for a path that is not: the
    answer would say what is on the disk outside the list. The sentence shows the list,
    which is what the caller writes a path under."""
    home, src = host
    outside = _checkout(home / "elsewhere" / "repo")
    _checkout(home / "src-old" / "repo")
    for path in (
        outside,
        home / "elsewhere" / "absent",
        home / "src-old" / "repo",  # a sibling whose name starts as the listed one's
        f"{src}/../elsewhere/repo",
        "/",
    ):
        assert _refusal(path) == local_paths.not_listed(), path
    assert local_paths.not_listed() == (
        "the path is not under a directory LOOM_CODE_LOCAL_ROOTS lists; it is compared as "
        f"written, with no symlink followed, against the list as the server resolved it: {src}"
    )
    _list(monkeypatch, src, home / "work")
    assert local_paths.not_listed().endswith(f": {src}, {home}/work")
    _list(monkeypatch)
    assert _refusal(_checkout(src / "repo")) == local_paths.not_listed()
    assert local_paths.not_listed().endswith(": no directory")


def test_a_path_outside_the_list_is_refused_with_nothing_read(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `admit` asks anything of the disk for a path that is not, as written,
    under a listed directory: where it leads, whether it is a directory, what its
    `.git` is, what a job would mount."""
    home, _src = host
    outside = _checkout(home / "elsewhere" / "repo")

    def _asked(*args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"asked of a path outside the list: {args}")

    with monkeypatch.context() as patched:
        for name in ("mount_refusal", "in_data", "hidden_by"):
            patched.setattr(sandbox, name, _asked)
        with _no_disk(patched, under=None):
            refusal = _refusal(outside)
    assert refusal == local_paths.not_listed()


@pytest.mark.parametrize(
    "path",
    [
        "src/repo",
        "./repo",
        "~/src/repo",
        "",
        "/srv/a\nb",
        "{src}/a\nb",
        "{src}/./repo",
        "{src}/x/../repo",
        "{src}/repo/..",
    ],
)
def test_a_path_that_is_not_one_a_row_stores_is_refused_with_nothing_read(
    host: Any, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when `admit` reads the disk for a path that is relative (it would be read
    against the server's working directory), that holds a control character, or that
    has a `.` or `..` segment, under a listed directory too: `server_path` refuses each
    first, and `admit` does not depend on its caller for it."""
    _home, src = host
    _checkout(src / "repo")
    with _no_disk(monkeypatch, under=None):
        refusal = _refusal(path.format(src=src))
    assert refusal == local_paths.not_listed()


def test_a_missing_path_and_a_file_under_a_listed_directory_are_named(host: Any) -> None:
    """Fails when a path under a listed directory that is not there, or that is a
    file, is not told so: the one user asked about a directory they listed. A path
    below a missing directory, or below a file, is not there either."""
    _home, src = host
    (src / "notes.txt").write_text("x")
    assert _refusal(src / "absent") == f"{src}/absent does not exist"
    assert _refusal(src / "absent" / "repo") == f"{src}/absent/repo does not exist"
    assert _refusal(src / "notes.txt") == f"{src}/notes.txt is not a directory"
    assert _refusal(src / "notes.txt" / "repo") == f"{src}/notes.txt/repo does not exist"


def test_an_error_of_the_disk_refuses_the_path_without_its_text(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an error the disk answers during the walk ends the call as an error
    of the server, or when the refusal shows the path the error names: it need not be
    the one the caller sent."""
    _home, src = host
    repo = _checkout(src / "repo")

    def _failed(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(5, "Input/output error", "/elsewhere/private")

    with monkeypatch.context() as patched:
        patched.setattr(local_paths, "descend", _failed)
        assert _refusal(repo) == f"{repo} cannot be read by the server (OSError)"
    with monkeypatch.context() as patched:
        patched.setattr(local_paths, "_git_refusal", _failed)
        assert _refusal(repo) == f"{repo} cannot be read by the server (OSError)"


def test_a_directory_the_server_may_not_search_is_told_so(host: Any) -> None:
    """Fails when a path the server has no permission to look at is answered as a
    missing one or as no repository: a checkout under a directory it may not search,
    that directory itself, and a checkout whose own mode forbids the look at its
    `.git`. The answer shows the path as written and nothing of the error."""
    if os.geteuid() == 0:
        pytest.skip("root searches every directory, so no look is refused")
    _home, src = host
    locked = src / "locked"
    repo = _checkout(locked / "repo")
    closed = _checkout(src / "closed")
    locked.chmod(0)
    closed.chmod(0)
    try:
        refusals = [_refusal(repo), _refusal(locked), _refusal(closed)]
    finally:
        locked.chmod(0o755)
        closed.chmod(0o755)
    said = (
        "cannot be checked: the server has no permission to look at it or at a directory above it"
    )
    assert refusals == [f"{repo} {said}", f"{locked} {said}", f"{closed} {said}"]


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="a directory is opened to be listed here")
def test_a_directory_the_server_may_search_and_not_list_is_walked(host: Any) -> None:
    """Fails when a checkout below a directory the server may search and not list is
    refused: a job reads it, and the walk needs no more of a directory than a job
    does."""
    if os.geteuid() == 0:
        pytest.skip("root lists every directory")
    _home, src = host
    repo = _checkout(src / "team" / "repo")
    (src / "team").chmod(0o111)
    try:
        admitted = local_paths.admit(str(repo))
    finally:
        (src / "team").chmod(0o755)
    assert admitted == (path_repo_name(str(repo)), str(repo))


_THROUGH_A_LINK = (
    "is or passes through a symlink, which is not followed; write the path it leads to"
)


def test_a_path_through_a_link_is_refused_in_one_sentence(host: Any) -> None:
    """Fails when a path one of whose parts below the listed directory is a link is
    admitted, or is answered by where the link leads: to a repository under the listed
    directory or outside it, to nothing, back to itself, as the last part or as one
    before it. Each gets the same sentence, with the path as written."""
    home, src = host
    inside = _checkout(src / "team" / "repo")
    outside = _checkout(home / "elsewhere" / "repo")
    links = {
        "to-inside": inside,
        "team-link": src / "team",
        "out": outside,
        "up": home / "elsewhere",
        "dangling": src / "nowhere",
        "a": src / "b",
        "b": src / "a",
        "self": src / "self",
    }
    for name, target in links.items():
        (src / name).symlink_to(target)
    for path in (
        src / "to-inside",  # the last part, to a repository under the listed directory
        src / "team-link" / "repo",  # a part before the last, inside it too
        src / "out",  # a link that leaves the listed directory
        src / "up" / "repo",  # a folder of the path that leaves it
        src / "up" / "absent",
        src / "dangling",
        src / "a",  # two links that name each other
        src / "self",
        src / "self" / "repo",
    ):
        assert _refusal(path) == f"{path} {_THROUGH_A_LINK}", path
    assert local_paths.admit(str(inside)) == (path_repo_name(str(inside)), str(inside))


@pytest.mark.parametrize("outside_name", ["a-directory", "a-link", "missing", "not-searchable"])
def test_a_link_tells_nothing_of_a_path_outside_the_list(
    host: Any, monkeypatch: pytest.MonkeyPatch, outside_name: str
) -> None:
    """Fails when the answer for a link under a listed directory depends on what stands
    outside the list: a link through `<outside>/name/../..` back to a repository under
    the listed directory resolves only where `name` is a directory, so following it
    would tell a caller who writes under the list what `name` is. Fails when anything
    outside the list is resolved, statted or opened to answer."""
    if outside_name == "not-searchable" and os.geteuid() == 0:
        pytest.skip("root searches every directory")
    home, src = host
    _checkout(src / "w" / "real")
    outside = home.parent / "outside"
    outside.mkdir()
    if outside_name == "a-link":
        (outside / "name").symlink_to(home)
    elif outside_name != "missing":
        (outside / "name").mkdir()
    back = outside / "name" / ".." / ".." / "home" / "src" / "w"
    (src / "w" / "probe").symlink_to(back / "real")
    if outside_name == "not-searchable":
        outside.chmod(0)
    try:
        with _no_disk(monkeypatch, under=outside):
            refusal = _refusal(src / "w" / "probe")
            admitted = local_paths.admit(f"{src}/w/real")
            mounted = gitrepo.mounted_root(f"{src}/w/real")
    finally:
        outside.chmod(0o755)
    assert refusal == f"{src}/w/probe {_THROUGH_A_LINK}"
    assert admitted == (path_repo_name(f"{src}/w/real"), f"{src}/w/real")
    assert mounted == str(src)


# Where a link at a place every job hides leads: under the listed directory, nowhere,
# or back under it through `<outside>/name/../..`, which resolves only where `name` is
# a directory.
_LEADS = ("inside", "nowhere", "a-directory", "a-link", "missing", "not-searchable")


@pytest.mark.parametrize("leads", _LEADS)
@pytest.mark.parametrize("place", ["listed-var", "working-directory-var", "above-the-mirrors"])
def test_a_link_at_a_place_every_job_hides_stops_the_mount_wherever_it_leads(
    host: Any, monkeypatch: pytest.MonkeyPatch, place: str, leads: str
) -> None:
    """Fails when the answer for a path under a listed directory depends on where a
    link leads that stands at a place every job hides there, or above one: the
    directory's `var`, the `var` of a working directory under it, a directory above
    Loom's mirrors. A job resolves such a place when it hides it, so it would hide
    another directory than the answer names, and a caller who writes under the list
    would read from the answer what stands outside it. Wherever the link leads, the
    add is refused with the place named, an entry added by path is skipped and its job
    does not start, and an operator's entry is read with its own path mounted. Fails
    when anything outside the list is resolved, statted or opened to answer."""
    if leads == "not-searchable" and os.geteuid() == 0:
        pytest.skip("root searches every directory")
    home, src = host
    single_user.serve(monkeypatch)
    monkeypatch.setattr(sandbox, "_available", True)
    repo = _checkout(src / "w" / "real")
    (src / "team").mkdir()
    outside = home.parent / "outside"
    outside.mkdir()
    if leads == "a-link":
        (outside / "name").symlink_to(home)
    elif leads in ("a-directory", "not-searchable"):
        (outside / "name").mkdir()
    through = outside / "name" / ".." / ".." / "home" / "src" / "team"
    target = {"inside": src / "team", "nowhere": src / "absent"}.get(leads, through)
    if place == "listed-var":
        link = hidden = src / "var"
    elif place == "working-directory-var":
        (src / "server").mkdir()
        monkeypatch.chdir(src / "server")
        link = hidden = src / "server" / "var"
    else:
        link, hidden = src / "data", src / "data" / "repos"
        monkeypatch.setattr(settings, "code_repos_root", str(hidden))
    link.symlink_to(target)
    if leads == "not-searchable":
        outside.chmod(0)
    try:
        with _no_disk(monkeypatch, under=outside):
            answers = (
                gitrepo.mount_fault(str(repo), str(src)),
                gitrepo.mounted_root(str(repo)),
                local_paths.path_entry_skip(_path_entry(repo)),
                gitrepo.remote_access(str(repo)),
                _refusal(repo),
            )
            with pytest.raises(gitrepo.PathNotMounted) as not_started:
                gitrepo.remote_access(str(repo), by_path=True)
    finally:
        outside.chmod(0o755)
    assert answers == (
        ("link", str(hidden)),
        "",
        gitrepo.PATH_NOT_MOUNTED,
        {"readonly": [repo]},
        f"{hidden}, a place repository jobs hide, is a symlink or passes through one, so no "
        "repository job mounts the directory LOOM_CODE_LOCAL_ROOTS lists above it; remove "
        "the link or list another directory",
    )
    assert str(not_started.value) == gitrepo.PATH_NOT_MOUNTED


def test_a_long_chain_of_links_is_refused_without_being_followed(host: Any) -> None:
    """Fails when a link that leads through 1,100 others to a repository ends the call
    as an error of the server, or is answered by where the chain ends: no link of it is
    read."""
    _home, src = host
    _checkout(src / "real")
    last = "real"
    for n in range(1100):
        os.symlink(last, src / f"link-{n}")
        last = f"link-{n}"
    assert _refusal(src / last) == f"{src}/{last} {_THROUGH_A_LINK}"


@pytest.mark.parametrize("walked", ["a-repository", "no-repository"])
def test_the_answer_describes_the_directory_that_was_walked(
    host: Any, monkeypatch: pytest.MonkeyPatch, walked: str
) -> None:
    """Fails when the look at a directory's `.git` goes by its path again: a caller who
    writes under the listed directory swaps the directory for a link once the walk has
    passed it, and the answer would then describe a directory outside the list."""
    home, src = host
    outside = home / "elsewhere"
    outside.mkdir()
    place = src / "place"
    if walked == "a-repository":
        _checkout(place)
    else:
        place.mkdir()
        _checkout(outside)
    look = local_paths._git_refusal

    def _swapped_first(path: str, stored: str, fd: int) -> str:
        os.rename(stored, f"{stored}.walked")
        os.symlink(outside, stored)
        return look(path, stored, fd)

    monkeypatch.setattr(local_paths, "_git_refusal", _swapped_first)
    if walked == "a-repository":
        assert local_paths.admit(str(place)) == (path_repo_name(str(place)), str(place))
    else:
        assert _refusal(place) == f"{place} is not a git repository"
    assert place.is_symlink()


def test_a_listed_home_directory_or_one_above_it_admits_nothing(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a path is admitted under a listed directory that is the server's HOME
    or above it: no repository job mounts that directory, so the clone would fail later
    with no reason. A directory below it listed beside it, before it or after it,
    changes nothing, since the outer one is kept; listed in its place, it admits what
    it holds."""
    home, src = host
    repo = _checkout(src / "repo")
    lists: tuple[tuple[tuple[Any, ...], Any], ...] = (
        ((home,), home),
        ((home.parent,), home.parent),
        (("/",), "/"),
        ((home, "~/src"), home),
        (("~/src", home), home),
    )
    for listed, kept in lists:
        _list(monkeypatch, *listed)
        assert _refusal(repo) == (
            f"{kept} is the server's home directory or a directory above it, which no "
            "repository job mounts; replace it in LOOM_CODE_LOCAL_ROOTS with a directory below it"
        )
        # the directory's sentence comes first: a path that is not there gets it too
        assert _refusal(src / "absent").startswith(f"{kept} is the server's home directory")
    _list(monkeypatch, "~/src")
    assert local_paths.admit(str(repo)) == (path_repo_name(str(repo)), str(repo))


def test_a_listed_system_path_admits_nothing(host: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a path under a listed system path is admitted: every job sees the
    host's system paths as its own system, never as a repository's directory."""
    _list(monkeypatch, "/usr")
    assert _refusal("/usr/share") == (
        "/usr is a system path, which no repository job mounts as a repository's directory; "
        "list another directory in LOOM_CODE_LOCAL_ROOTS"
    )


def test_a_listed_directory_inside_loom_s_data_admits_nothing(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirror Loom keeps is admitted because the directory that holds the
    mirrors, or one inside it, is on the list: an entry would index Loom's own copy of
    another repository. A job that mounts such a directory hides nothing in it."""
    home, _src = host
    data = home.parent / "data"
    mirror = data / "repos" / "acme" / "widgets.git"
    (mirror / "objects").mkdir(parents=True)
    (mirror / "HEAD").write_text("ref: refs/heads/main\n")
    for listed in (data / "repos", data / "repos" / "acme"):
        _list(monkeypatch, listed)
        assert gitrepo.mount_fault(str(mirror), str(listed)) == ("data", str(listed))
        assert _refusal(mirror) == (
            f"{listed} is inside Loom's data directory, which no path is added from; list "
            "another directory in LOOM_CODE_LOCAL_ROOTS"
        )


# Each place a job hides under a directory it mounts read-only: where it is, under the
# listed directory `{src}`, and what puts it there.
_HIDDEN_PLACES = {
    "the-listed-directory-s-var": "{src}/var",
    "the-working-directory-s-var": "{src}/server/var",
    "the-install-root-s-var": "{src}/install/var",
    "the-mirrors": "{src}/data/repos",
    "the-checkouts": "{src}/data/checkouts",
}


def _hidden_place(monkeypatch: pytest.MonkeyPatch, src: Path, place: str) -> Path:
    """The directory of `_HIDDEN_PLACES[place]` under `src`, made, with the server set
    up so that every job hides it."""
    hidden = Path(_HIDDEN_PLACES[place].format(src=src))
    hidden.mkdir(parents=True)
    if place == "the-working-directory-s-var":
        monkeypatch.chdir(hidden.parent)
    elif place == "the-install-root-s-var":
        monkeypatch.setattr(paths, "REPO_ROOT", hidden.parent)
    elif place == "the-mirrors":
        monkeypatch.setattr(settings, "code_repos_root", str(hidden))
    elif place == "the-checkouts":
        monkeypatch.setattr(settings, "code_scip_checkout_dir", str(hidden))
    return hidden


@pytest.mark.parametrize("place", _HIDDEN_PLACES)
def test_a_path_in_a_place_every_job_hides_is_refused(
    host: Any, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """Fails when a repository in a place every job hides under the listed directory
    is admitted: the directory's own `var`, the `var` of the server's working directory
    or install root, Loom's mirrors and checkouts. Its clone would find an empty
    directory. A directory whose name only starts as the hidden one's is not hidden."""
    _home, src = host
    hidden = _hidden_place(monkeypatch, src, place)
    _checkout(hidden / "repo")
    for path in (hidden / "repo", hidden, hidden / "absent"):
        assert _refusal(path) == f"{path} is under {hidden}, which repository jobs cannot read"
    with _no_disk(monkeypatch, under=hidden / "repo"):  # the path is compared, never read
        assert _refusal(hidden / "repo").startswith(f"{hidden}/repo is under")
    shown = _checkout(Path(f"{hidden}-old") / "repo")
    assert local_paths.admit(str(shown))[1] == str(shown)


@pytest.mark.parametrize("place", _HIDDEN_PLACES)
def test_the_places_an_answer_knows_are_the_ones_a_job_hides(
    host: Any, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """Fails when the predicate that refuses a path and the job disagree on what the
    job hides under the listed directory it mounts: the job's own list (`_hidden`, over
    the read-only mounts a git job gets) covers, under that directory, the places
    `hidden_places` names and no other, and `hidden_by` answers the one the path is
    in."""
    _home, src = host
    hidden = _hidden_place(monkeypatch, src, place)
    readonly = sandbox._readonly_paths(gitrepo.auth_env(), [src])
    covered = {dest for dest, _args in sandbox._hidden([str(src)], readonly)}
    assert covered == {at for at in sandbox.hidden_places(src) if os.path.exists(at)}
    assert str(hidden) in covered
    assert sandbox.hidden_by(src, hidden / "repo") == str(hidden)
    assert sandbox.hidden_by(src, Path(f"{hidden}-old") / "repo") == ""


def test_the_hidden_places_no_answer_names_are_the_var_of_a_job_s_other_mounts_under_the_list(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the places a git job hides under a listed directory and the places
    an answer names differ by more than what the operations page states: the `var` of
    each of the job's other read-only mounts that sits under the listed directory, here
    a toolchain directory on the server's PATH and the prefix of the server's Python.
    The job mounts each and hides its `var`; an answer does not ask which directories
    a job mounts besides the listed one, so a path there is taken and its read finds
    an empty directory."""
    tool = local_server / "tools" / "node"
    python = local_server / "tools" / "python"
    (tool / "bin").mkdir(parents=True)
    for prefix in (tool, python):
        (prefix / "var").mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{tool}/bin:{os.environ['PATH']}")
    monkeypatch.setattr(sys, "prefix", str(python))
    readonly = sandbox._readonly_paths(gitrepo.auth_env(), [local_server])
    assert tool in readonly and python in readonly
    covered = {dest for dest, _args in sandbox._hidden([str(local_server)], readonly)}
    unnamed = {str(tool / "var"), str(python / "var")}
    assert covered - set(sandbox.hidden_places(local_server)) == unnamed
    for at in unnamed:
        assert gitrepo.mount_fault(f"{at}/repo", str(local_server)) == ("", "")


def test_a_directory_that_holds_no_repository_is_refused(host: Any) -> None:
    """Fails when a directory with no `.git` that is no bare repository either is
    admitted: an empty one, one with a `HEAD` and no `objects`, one whose `HEAD` is a
    directory, or one whose `.git` is neither a directory, a file nor a link."""
    _home, src = host
    plain = src / "plain"
    plain.mkdir()
    head_only = src / "head-only"
    head_only.mkdir()
    (head_only / "HEAD").write_text("ref: refs/heads/main\n")
    head_dir = src / "head-dir"
    (head_dir / "HEAD").mkdir(parents=True)
    (head_dir / "objects").mkdir()
    pipe = src / "pipe"
    pipe.mkdir()
    os.mkfifo(pipe / ".git")
    for path in (plain, head_only, head_dir, pipe):
        assert _refusal(path) == f"{path} is not a git repository"


def test_a_linked_worktree_is_told_its_main_repository(host: Any) -> None:
    """Fails when a linked worktree, as `git worktree add` writes one, is admitted (its
    objects are in the main repository, which a job may not see) or is refused without
    the main repository's path, which is what to add."""
    _home, src = host
    main = src / "main"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    git(main, "commit", "-q", "--allow-empty", "-m", "initial")
    git(main, "worktree", "add", "-q", "-b", "side", str(src / "side"))
    assert (src / "side" / ".git").is_file()
    assert _refusal(src / "side") == (
        f"{src}/side is a linked worktree; add its main repository {main} instead"
    )
    assert local_paths.admit(str(main))[1] == str(main)


def test_a_worktree_whose_gitdir_is_relative_names_its_main_repository_absolute(
    host: Any,
) -> None:
    """Fails when the main repository of a worktree whose `.git` file holds a relative
    `gitdir:` is named relative, or against another directory than the worktree."""
    _home, src = host
    side = src / "team" / "side"
    side.mkdir(parents=True)
    (side / ".git").write_text("gitdir: ../../main/.git/worktrees/side\n")
    assert _refusal(side) == (
        f"{side} is a linked worktree; add its main repository {src}/main instead"
    )


@pytest.mark.parametrize(
    "content",
    [
        "gitdir: ../.git/modules/sub\n",  # a submodule
        "gitdir: /elsewhere/repo.git\n",  # `git init --separate-git-dir`
        "not a gitdir line\n",
        "",
        "gitdir: /x\x1b[31m/.git/worktrees/side\n",  # a control character in the line
        "\ngitdir: /x/.git/worktrees/side\n",  # not on the first line
        b"\xff\xfe gitdir: /x/.git/worktrees/side\n",
    ],
)
def test_any_other_git_file_is_refused_without_its_content(host: Any, content: str | bytes) -> None:
    """Fails when a directory whose `.git` is a file that is no linked worktree's is
    admitted, or when the refusal shows any of the file's content: a submodule, a
    separate git directory, a line that is none, and a worktree line that holds a
    control character or is not the first."""
    _home, src = host
    sub = src / "sub"
    sub.mkdir()
    if isinstance(content, bytes):
        (sub / ".git").write_bytes(content)
    else:
        (sub / ".git").write_text(content)
    assert _refusal(sub) == (
        f"{sub} keeps its git directory elsewhere (its .git is a file), which is not read; "
        "add the repository that holds it"
    )


def test_a_git_file_is_read_up_to_its_first_bytes(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when more of a `.git` file is read than the bound: a file of any size is
    answered from its start."""
    _home, src = host
    sub = src / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: /x/.git/worktrees/side\n" + "x" * 1_000_000)
    read = os.read
    sizes: list[int] = []

    def _read(fd: int, size: int) -> bytes:
        sizes.append(size)
        return read(fd, size)

    monkeypatch.setattr(local_paths.os, "read", _read)
    assert _refusal(sub) == f"{sub} is a linked worktree; add its main repository /x instead"
    assert sizes == [4096]


def test_a_git_link_is_not_followed(host: Any) -> None:
    """Fails when a directory whose `.git` is a link is admitted, to a repository
    under the listed directory or to one outside it: the link is not read."""
    home, src = host
    inside = _checkout(src / "inside")
    outside = _checkout(home / "elsewhere" / "repo")
    for name, target in (("to-inside", inside), ("to-outside", outside), ("dangling", src / "x")):
        linked = src / name
        linked.mkdir()
        (linked / ".git").symlink_to(target / ".git")
        assert _refusal(linked) == (
            f"{linked}/.git is a link, which is not followed; add the repository it points to"
        )


# --- the rule every later clone and fetch asks ------------------------------------------


def _path_entry(path: Path | str, **fields: Any) -> Any:
    """The registry entry `code.repo.add` writes for the stored path `path`."""
    name = path_repo_name(str(path))
    fields.setdefault("git_branch", "main")
    return repo_config(
        org="acme", namespace="code-widgets", repo=name, git_remote=str(path),
        source="registry", **fields,
    )  # fmt: skip


@pytest.fixture
def local_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A single-user server only this machine reaches, with the sandbox, whose HOME is
    `<tmp>/home` and which lists the directory `<tmp>/work/src`: that directory. The
    entries of these cases sit under it and are not on the disk."""
    base = Path(os.path.realpath(tmp_path))
    src = base / "work" / "src"
    src.mkdir(parents=True)
    (base / "home").mkdir()
    monkeypatch.setenv("HOME", str(base / "home"))
    single_user.serve(monkeypatch)
    monkeypatch.setattr(sandbox, "_available", True)
    _list(monkeypatch, src)
    return src


def test_an_entry_added_by_path_is_read_where_its_rule_holds_and_its_path_is_never_read(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rule refuses an entry on a single-user server only this machine
    reaches, with the sandbox and its directory listed, or when answering it resolves,
    stats or opens the entry's path: the rule looks at the listed directory and the
    server's home, and the path may be anything by then."""
    cfg = _path_entry(local_server / "widgets")
    assert gitrepo.is_path_entry(cfg)
    with _no_disk(monkeypatch, under=cfg.git_remote):
        answers = (
            local_paths.path_entry_skip(cfg),
            compiler_tier.unsandboxed_skip(cfg, "code_ingest", git_only=True),
            bootstrap.network_refusal(cfg),
        )
    assert answers == ("", "", "")


def test_without_the_sandbox_an_entry_added_by_path_is_not_read(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a host without the sandbox clones or fetches an entry added by path,
    with LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED on too: a plain process is confined by
    no mount, so it would read wherever the path leads by then."""
    cfg = _path_entry(local_server / "widgets")
    monkeypatch.setattr(sandbox, "_available", False)
    for waived in (False, True):
        monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", waived)
        assert local_paths.path_entry_skip(cfg) == local_paths.SANDBOX_SKIP
        assert bootstrap.network_refusal(cfg) == local_paths.SANDBOX_SKIP
    assert local_paths.SANDBOX_SKIP == (
        "repository added by path, no clone or fetch without the sandbox"
    )


@pytest.mark.parametrize("posture", single_user.NOT_LOCAL)
def test_an_entry_added_by_path_is_not_read_once_the_server_is_not_one_user_s(
    local_server: Path, monkeypatch: pytest.MonkeyPatch, posture: str
) -> None:
    """Fails when an entry added by path is cloned or fetched after sign-in is turned
    on, or after the server is bound, published or proxied beyond this machine: the
    path was one user's to name, on a server only they reached."""
    cfg = _path_entry(local_server / "widgets")
    single_user.serve(monkeypatch, **single_user.NOT_LOCAL[posture])
    assert local_paths.path_entry_skip(cfg) == local_paths.SINGLE_USER_SKIP
    assert local_paths.SINGLE_USER_SKIP == (
        "repository added by path, no clone or fetch unless the server is single-user and "
        "only this machine reaches it"
    )


def test_an_entry_added_by_path_is_not_read_on_a_server_launched_on_every_address(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rule reads the settings alone: the launcher's listen address
    opens the server to other machines too."""
    monkeypatch.setenv("LOOM_LISTEN_HOST", "0.0.0.0")
    cfg = _path_entry(local_server / "widgets")
    assert local_paths.path_entry_skip(cfg) == local_paths.SINGLE_USER_SKIP


def test_an_entry_whose_directory_left_the_list_is_not_read(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry added by path is still cloned or fetched after its
    directory is taken off LOOM_CODE_LOCAL_ROOTS, or after the list is emptied: the
    list is what the operator allows to be read, at every read."""
    cfg = _path_entry(local_server / "widgets")
    work = local_server.parent
    (work / "other").mkdir()
    for listed in ((), (work / "other",), (local_server / "widgets" / "deeper",)):
        _list(monkeypatch, *listed)
        assert local_paths.path_entry_skip(cfg) == gitrepo.PATH_NOT_MOUNTED, listed
    assert gitrepo.PATH_NOT_MOUNTED == (
        "repository added by path, no clone or fetch: no repository job reads its path "
        "under a directory LOOM_CODE_LOCAL_ROOTS lists"
    )
    _list(monkeypatch, work)
    assert local_paths.path_entry_skip(cfg) == ""


def test_the_rule_names_its_first_reason(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the order of the reasons changes: the sandbox, then the server, then
    the list. An operator fixes them in that order."""
    cfg = _path_entry(local_server / "widgets")
    _list(monkeypatch)
    single_user.serve(monkeypatch, **single_user.NOT_LOCAL["sign-in on"])
    assert local_paths.path_entry_skip(cfg) == local_paths.SINGLE_USER_SKIP
    monkeypatch.setattr(sandbox, "_available", False)
    assert local_paths.path_entry_skip(cfg) == local_paths.SANDBOX_SKIP


def test_no_skip_sentence_holds_a_path(local_server: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a reason the rule answers shows the entry's path or its name: a reason
    reaches pass notes and health text, which other principals read once sign-in is
    on."""
    cfg = _path_entry(local_server / "private-name")
    reasons = []
    with monkeypatch.context() as stopped:
        stopped.setattr(sandbox, "_available", False)
        reasons.append(local_paths.path_entry_skip(cfg))
    with monkeypatch.context() as stopped:
        single_user.serve(stopped, **single_user.NOT_LOCAL["sign-in on"])
        reasons.append(local_paths.path_entry_skip(cfg))
    with monkeypatch.context() as stopped:
        _list(stopped, "/work/other")
        reasons.append(local_paths.path_entry_skip(cfg))
    with monkeypatch.context() as stopped:
        _list(stopped, "/")
        reasons.append(local_paths.path_entry_skip(cfg))
    assert len(set(reasons)) == 3 and all(reasons)
    for reason in reasons:
        assert "private-name" not in reason and "/work" not in reason and cfg.repo not in reason
        assert str(local_server.parent.parent) not in reason


# Registry entries with a local remote that no caller named a path for, and an operator's
# entry over a path: a branch `code.repo.add_branch` wrote from an operator entry keeps
# that entry's name, whatever it is.
_NOT_ADDED_BY_PATH = {
    "a-branch-of-an-operator-entry": {"repo": "acme/widgets", "source": "registry"},
    "named-by-host": {"repo": "git.example.com/team/widgets", "source": "registry"},
    "named-local-with-no-hash": {"repo": "local/widgets", "source": "registry"},
    "an-operator-entry": {"repo": "acme/widgets", "source": "config"},
    "an-operator-entry-named-as-a-path-entry": {
        "repo": path_repo_name("/work/src/widgets"),
        "source": "config",
    },
}


@pytest.mark.parametrize("fields", _NOT_ADDED_BY_PATH.values(), ids=_NOT_ADDED_BY_PATH)
def test_the_rule_of_an_entry_added_by_path_reaches_no_other_entry_over_a_path(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, str]
) -> None:
    """Fails when the rule of an entry added by path reaches another entry whose remote
    is a path: with sign-in on and no directory listed it is cloned and fetched with the
    sandbox, and without it as a plain process, a registry entry's build excepted. Its
    job mounts the path itself."""
    cfg = repo_config(
        org="acme", namespace="code-widgets", git_remote="/work/src/widgets", git_branch="main",
        **fields,
    )  # fmt: skip
    single_user.serve(monkeypatch, **single_user.NOT_LOCAL["sign-in on"])
    _list(monkeypatch)
    assert not gitrepo.is_path_entry(cfg)
    for available in (True, False):
        monkeypatch.setattr(sandbox, "_available", available)
        assert local_paths.path_entry_skip(cfg) == ""
        assert compiler_tier.unsandboxed_skip(cfg, "code_ingest", git_only=True) == ""
        assert compiler_tier.unsandboxed_skip(cfg, "code_scip_go_delta") == ""
        assert bootstrap.network_refusal(cfg) == ""
    build = compiler_tier.unsandboxed_skip(cfg, "code_scip_delta", runs_repo_code=True)
    assert build == (compiler_tier.UNSANDBOXED_SKIP if fields["source"] == "registry" else "")
    assert gitrepo.remote_access(cfg.git_remote) == {"readonly": [Path("/work/src/widgets")]}


def test_an_entry_named_as_one_added_by_path_over_a_network_remote_is_none() -> None:
    """Fails when the name alone makes an entry one added by path: the rule is for a
    remote that is a path on the server."""
    name = path_repo_name("/work/src/widgets")
    cfg = repo_config(
        repo=name, git_remote="https://git.example/acme/widgets.git", source="registry"
    )
    assert not gitrepo.is_path_entry(cfg)


_NOT_MOUNTED = ("home", "above-home", "every-path", "system", "not-there")


@pytest.mark.parametrize("listed", _NOT_MOUNTED)
def test_an_entry_under_a_listed_directory_no_job_mounts_is_not_read(
    host: Any, monkeypatch: pytest.MonkeyPatch, listed: str
) -> None:
    """Fails when an entry added by path is cloned or fetched while the listed
    directory that holds its path is one no job mounts: the server's home, a directory
    above it, `/`, a system path, a directory that is not there. Its job would mount
    the path itself, and nothing would confine the read once a link stands at the
    path. The entry's path is not looked at."""
    home, src = host
    single_user.serve(monkeypatch)
    monkeypatch.setattr(sandbox, "_available", True)
    assert local_paths.path_entry_skip(_path_entry(src / "widgets")) == ""
    gone = home.parent / "gone"
    directory, path = {
        "home": (home, src / "widgets"),
        "above-home": (home.parent, src / "widgets"),
        "every-path": (Path("/"), src / "widgets"),
        "system": (Path("/usr"), Path("/usr/share/widgets")),
        "not-there": (gone, gone / "widgets"),
    }[listed]
    cfg = _path_entry(path)
    _list(monkeypatch, directory)
    assert gitrepo.listed_root(cfg.git_remote) == str(directory)
    with _no_disk(monkeypatch, under=cfg.git_remote):
        answers = (
            gitrepo.mounted_root(cfg.git_remote),
            local_paths.path_entry_skip(cfg),
            compiler_tier.unsandboxed_skip(cfg, "code_ingest", git_only=True),
            bootstrap.network_refusal(cfg),
        )
    assert answers == ("", *[gitrepo.PATH_NOT_MOUNTED] * 3)
    why = {"above-home": "home", "every-path": "home", "not-there": "missing"}.get(listed, listed)
    assert gitrepo.mount_fault(cfg.git_remote, str(directory)) == (why, str(directory))
    if listed == "not-there":
        assert _refusal(path) == _MISSING.format(directory)


_MISSING = (
    "{}, which LOOM_CODE_LOCAL_ROOTS lists, is not there or is no directory, so no "
    "repository job mounts it"
)


def test_a_listed_directory_that_is_not_there_at_the_first_look_is_not_walked(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `admit` walks to a path whose listed directory was not there when it
    asked what a job mounts: a directory put there by the time of the walk was never
    asked whether it is the home, a system path, in Loom's data or holds a link at a
    place a job hides, so the path would be admitted without those answers. The answer
    is the sentence for a listed directory that is not there."""
    path = _checkout(local_server / "widgets")
    assert local_paths.admit(str(path)) == (path_repo_name(str(path)), str(path))

    def _walked(*args: Any, **_kwargs: Any) -> int:
        raise AssertionError(f"the path was walked: {args}")

    monkeypatch.setattr(local_paths, "mount_fault", lambda _path, root: ("missing", root))
    monkeypatch.setattr(local_paths, "descend", _walked)
    assert _refusal(path) == _MISSING.format(local_server)


def test_a_listed_entry_that_is_a_file_is_a_listed_directory_that_is_not_there(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a regular file listed in LOOM_CODE_LOCAL_ROOTS has no fault: an add
    of a path written under it would say that the caller's path is not a directory,
    which is true of the listed entry and names the wrong one, and the rule after an
    add would give a job the file as its mount. The fault is that of a listed directory
    that is not there, whose sentence says it is no directory."""
    listed = local_server.parent / "notes.txt"
    listed.write_text("no directory\n")
    _list(monkeypatch, listed)
    path = listed / "widgets"
    assert gitrepo.listed_root(str(path)) == str(listed)
    assert gitrepo.mount_fault(str(path), str(listed)) == ("missing", str(listed))
    assert gitrepo.mounted_root(str(path)) == ""
    assert local_paths.path_entry_skip(_path_entry(path)) == gitrepo.PATH_NOT_MOUNTED
    for written in (path, listed):
        assert _refusal(written) == _MISSING.format(listed)


def _answers(function: Any, named: dict[str, set[str]]) -> set[str]:
    """What `function` returns as its answer, read from its source: a text constant,
    alone or first of a pair, on either side of a conditional. A name in `named` stands
    for the texts given for it. Fails for a return it cannot read so."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(function)))):
        values = [node.value] if isinstance(node, ast.Return) and node.value else []
        while values:
            value = values.pop()
            if isinstance(value, ast.IfExp):
                values += [value.body, value.orelse]
            elif isinstance(value, ast.Tuple):
                values.append(value.elts[0])
            elif isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.add(value.value)
            elif isinstance(value, ast.Name) and value.id in named:
                found |= named[value.id]
            else:
                raise AssertionError(f"{function.__name__} returns {ast.unparse(value)}")
    return found


def test_every_fault_of_a_listed_directory_has_a_sentence(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `gitrepo.mount_fault` can return a fault `admit` has no sentence for,
    or when `admit` reads a fault it does not know as no fault and walks under a
    directory nothing was answered about. The faults are read from the source of
    `mount_fault` and of `sandbox.mount_refusal`, whose answer it passes on."""
    refusals = _answers(sandbox.mount_refusal, {})
    assert refusals == {"", "home", "system", "missing"}
    faults = _answers(gitrepo.mount_fault, {"why": refusals})
    assert faults - {""} == set(local_paths._NO_MOUNT)

    def _walked(*args: Any, **_kwargs: Any) -> int:
        raise AssertionError(f"the path was walked: {args}")

    monkeypatch.setattr(local_paths, "mount_fault", lambda _path, root: ("unnamed", root))
    monkeypatch.setattr(local_paths, "descend", _walked)
    with pytest.raises(KeyError):
        local_paths.admit(str(_checkout(local_server / "widgets")))


def test_a_file_url_of_an_entry_added_by_path_is_one_path_to_the_rule_and_the_job(
    local_server: Path,
) -> None:
    """Fails when the rule asked after an add, the job's mount and the text of a failed
    read spell the path of an entry added by path differently: a row whose remote is
    the `file` URL of the path is read where its path is, the listed directory is its
    mount, and its failed read holds no path."""
    path = str(local_server / "widgets")
    cfg = _path_entry(path)
    url = dataclasses.replace(cfg, git_remote=f"file://{path}")
    assert gitrepo.is_path_entry(url) and gitrepo.local_path(url.git_remote) == path
    for entry in (cfg, url):
        assert local_paths.path_entry_skip(entry) == ""
        assert gitrepo.remote_access(entry.git_remote, by_path=True) == {"readonly": [local_server]}
        failed = gitrepo.GitError(f"fatal: '{path}' is no repository")
        assert gitrepo.failed_read(entry, failed) == (
            entry.repo,
            f"fatal: '{entry.repo}' is no repository",
        )


@pytest.mark.parametrize("listed", ["home", "every-path", "system"])
def test_an_operator_entry_under_a_listed_directory_no_job_mounts_is_read_at_its_path(
    host: Any, monkeypatch: pytest.MonkeyPatch, listed: str
) -> None:
    """Fails when listing a directory no job mounts stops the read of an operator's
    entry under it: its job mounts the path itself, as with no directory listed, in
    both spellings of the remote, and the rule of an entry added by path is not asked
    of it. Under a listed directory a job mounts, its job mounts that directory."""
    home, src = host
    single_user.serve(monkeypatch)
    monkeypatch.setattr(sandbox, "_available", True)
    directory, remote = {
        "home": (home, f"{home}/mirrors/widgets.git"),
        "every-path": (Path("/"), f"{home.parent}/srv/widgets.git"),
        "system": (Path("/usr"), "/usr/share/widgets.git"),
    }[listed]
    cfg = repo_config(
        org="acme", namespace="code-widgets", repo="acme/widgets", git_remote=remote,
        git_branch="main", source="config",
    )  # fmt: skip
    _list(monkeypatch, directory)
    assert gitrepo.listed_root(remote) == str(directory)
    for spelling in (remote, f"file://{remote}"):
        assert gitrepo.remote_access(spelling) == {"readonly": [Path(remote)]}
    assert local_paths.path_entry_skip(cfg) == ""
    assert compiler_tier.unsandboxed_skip(cfg, "code_ingest", git_only=True) == ""
    _list(monkeypatch, src)
    assert gitrepo.remote_access(f"{src}/mirror.git") == {"readonly": [src]}


@pytest.mark.parametrize("place", _HIDDEN_PLACES)
def test_in_a_place_every_job_hides_an_entry_added_by_path_is_skipped_and_an_operator_s_is_read(
    host: Any, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    """Fails when a job mounts the listed directory to read a path that the job hides
    under that mount. An entry added by path there is not cloned or fetched: its job
    would mount the path itself. An operator's entry there is read at its path, in both
    spellings of the remote, as with no directory listed: mounted itself, a job hides
    nothing at or above it."""
    _home, src = host
    single_user.serve(monkeypatch)
    monkeypatch.setattr(sandbox, "_available", True)
    hidden = _hidden_place(monkeypatch, src, place)
    remote = f"{hidden}/widgets.git"
    with _no_disk(monkeypatch, under=remote):
        answers = (
            gitrepo.mount_fault(remote, str(src)),
            gitrepo.mounted_root(remote),
            local_paths.path_entry_skip(_path_entry(remote)),
        )
    assert answers == (("hidden", str(hidden)), "", gitrepo.PATH_NOT_MOUNTED)
    operator = repo_config(
        org="acme", namespace="code-widgets", repo="acme/widgets", git_remote=remote,
        git_branch="main", source="config",
    )  # fmt: skip
    for spelling in (remote, f"file://{remote}"):
        assert gitrepo.remote_access(spelling) == {"readonly": [Path(remote)]}
    assert local_paths.path_entry_skip(operator) == ""
    assert sandbox.hidden_by(Path(remote), Path(remote)) == ""
    beside = f"{hidden}-old/widgets.git"
    assert gitrepo.mounted_root(beside) == str(src)
    assert gitrepo.remote_access(beside) == {"readonly": [src]}


_FAULTS = ("a-link-to-itself", "under-a-directory-not-searched")


def _pathlib_that_raises_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pathlib` as a later interpreter has it: `exists` answers False for a path the
    process may not look at, and `resolve` raises nothing for a link that leads back to
    itself."""
    monkeypatch.setattr(Path, "exists", lambda self, **_kw: os.path.exists(self))
    monkeypatch.setattr(
        Path, "resolve", lambda self, strict=False: Path(os.path.realpath(self, strict=strict))
    )


@pytest.mark.parametrize("pathlib", ["of-this-interpreter", "that-raises-nothing"])
@pytest.mark.parametrize("fault", _FAULTS)
def test_a_listed_directory_the_server_cannot_look_at_is_one_no_job_mounts(
    host: Any, monkeypatch: pytest.MonkeyPatch, fault: str, pathlib: str
) -> None:
    """Fails when a listed directory the server cannot resolve or look at (a link that
    leads back to itself, a directory under one that is no longer searchable) ends an
    add as an error of the server, or stops more than its own entries: the rule of an
    entry added by path is asked for every entry of a pass. An add under it is refused
    with the directory named, an entry added by path under it is skipped, an operator's
    entry under it is mounted at its path, and an entry under another listed directory
    is read. The answer is the same whichever way the interpreter's `pathlib` treats
    such a directory: one raises for it, a later one answers that it is not there."""
    if fault == "under-a-directory-not-searched" and os.geteuid() == 0:
        pytest.skip("root searches every directory")
    home, src = host
    single_user.serve(monkeypatch)
    monkeypatch.setattr(sandbox, "_available", True)
    if pathlib == "that-raises-nothing":
        _pathlib_that_raises_nothing(monkeypatch)
    above = home.parent / "work"
    above.mkdir()
    listed = above / "code"
    if fault == "a-link-to-itself":
        listed.symlink_to(listed)
    else:
        _checkout(listed / "repo")
    _list(monkeypatch, listed, src)
    assert settings.code_local_root_dirs() == (str(listed), str(src))
    remote = f"{listed}/repo"
    if fault == "under-a-directory-not-searched":
        above.chmod(0)
    try:
        answers = (
            gitrepo.mount_fault(remote, str(listed)),
            gitrepo.mounted_root(remote),
            local_paths.path_entry_skip(_path_entry(remote)),
            gitrepo.remote_access(remote),
            local_paths.path_entry_skip(_path_entry(src / "widgets")),
        )
        refusal = _refusal(remote)
        with pytest.raises(gitrepo.PathNotMounted):
            gitrepo.remote_access(remote, by_path=True)
    finally:
        above.chmod(0o755)
    assert answers == (
        ("unreadable", str(listed)), "", gitrepo.PATH_NOT_MOUNTED, {"readonly": [Path(remote)]}, "",
    )  # fmt: skip
    assert refusal == (
        f"{listed}, which LOOM_CODE_LOCAL_ROOTS lists, cannot be resolved or looked at by "
        "the server, so no repository job mounts it"
    )


def test_a_loop_met_while_loom_s_directories_are_resolved_is_a_directory_the_server_cannot_look_at(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the error some interpreters' `pathlib` raises for a link that leads
    back to itself, met while the server's home or Loom's own directories are
    resolved, ends an add or a pass as an error of the server: the listed directory is
    answered as one no job mounts."""
    _home, src = host
    repo = _checkout(src / "repo")

    def _loop(_path: Path) -> bool:
        raise RuntimeError("Symlink loop from '/data/repos'")

    monkeypatch.setattr(sandbox, "in_data", _loop)
    assert gitrepo.mount_fault(str(repo), str(src)) == ("unreadable", str(src))
    assert gitrepo.mounted_root(str(repo)) == ""
    assert _refusal(repo).startswith(f"{src}, which LOOM_CODE_LOCAL_ROOTS lists, cannot be")


def test_where_the_platform_cannot_walk_no_job_mounts_a_listed_directory(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a platform that cannot open a name inside a directory without
    following a link (`gitrepo._WALKS`) mounts a listed directory or walks under one.
    With every stat, open and resolve of the listed directory and below it patched to
    fail: the directory is answered as one the server cannot look at, the add is
    refused with that sentence, an entry added by path is skipped and its job does not
    start, an operator's entry is mounted at its path, and the walk raises."""
    _home, src = host
    single_user.serve(monkeypatch)
    monkeypatch.setattr(sandbox, "_available", True)
    remote = str(_checkout(src / "repo"))
    assert gitrepo.mounted_root(remote) == str(src)
    monkeypatch.setattr(gitrepo, "_WALKS", False)
    with _no_disk(monkeypatch, under=src):
        answers = (
            gitrepo.mount_fault(remote, str(src)),
            gitrepo.mounted_root(remote),
            local_paths.path_entry_skip(_path_entry(remote)),
            gitrepo.remote_access(remote),
        )
        refusal = _refusal(remote)
        with pytest.raises(gitrepo.PathNotMounted):
            gitrepo.remote_access(remote, by_path=True)
        with pytest.raises(OSError) as walked:
            gitrepo.descend(str(src), ["repo"])
    assert answers == (
        ("unreadable", str(src)), "", gitrepo.PATH_NOT_MOUNTED, {"readonly": [Path(remote)]},
    )  # fmt: skip
    assert walked.value.errno == errno.ENOTSUP
    assert refusal == (
        f"{src}, which LOOM_CODE_LOCAL_ROOTS lists, cannot be resolved or looked at by "
        "the server, so no repository job mounts it"
    )


# The names in its arguments are taken from `os` before the module is loaded: a flag
# by its name, `dir_fd` and `stat_dir_fd` for `os.open` and `os.stat` in
# `os.supports_dir_fd`, `stat_no_follow` for `os.stat` in `os.supports_follow_symlinks`.
_LOADED_WHERE_NO_WALK_RUNS = """
import errno, os, sys, tempfile
for name in sys.argv[1:]:
    if name == "dir_fd":
        os.supports_dir_fd.discard(os.open)
    elif name == "stat_dir_fd":
        os.supports_dir_fd.discard(os.stat)
    elif name == "stat_no_follow":
        os.supports_follow_symlinks.discard(os.stat)
    elif hasattr(os, name):
        delattr(os, name)
from server.code.app.index import gitrepo, local_paths
from server.settings import settings
assert gitrepo._WALKS is False
with tempfile.TemporaryDirectory() as listed:
    listed = os.path.realpath(listed)
    os.mkdir(listed + "/repo")
    settings.code_local_roots = listed
    assert gitrepo.mount_fault(listed + "/repo", listed) == ("unreadable", listed)
    for parts in ([], ["repo"]):
        try:
            gitrepo.descend(listed, parts)
        except OSError as e:
            assert e.errno == errno.ENOTSUP, e
        else:
            raise AssertionError("the walk ran")
    assert gitrepo._linked(listed, [listed + "/repo"]) == ""
    try:
        local_paths.admit(listed + "/repo")
    except ValueError as e:
        assert "cannot be resolved or looked at by the server" in str(e), e
    else:
        raise AssertionError("the path was admitted")
"""


@pytest.mark.parametrize(
    "lacks",
    [
        ("O_DIRECTORY", "O_NOFOLLOW", "O_PATH", "dir_fd", "stat_dir_fd"),
        ("O_DIRECTORY",),
        ("O_NOFOLLOW",),
        ("dir_fd",),
        ("stat_dir_fd",),
        ("stat_no_follow",),
    ],
    ids=[
        "as-windows", "no-directory-flag", "no-follow-flag", "no-open-inside-a-directory",
        "no-stat-inside-a-directory", "no-stat-of-a-link",
    ],
)  # fmt: skip
def test_the_git_module_loads_where_the_platform_cannot_walk(lacks: tuple[str, ...]) -> None:
    """Fails when `gitrepo`, which the server loads at its start, reads at load a name
    that `os` lacks on a platform with no open of a name inside a directory that
    follows no link: the server does not start there. A child process loads the module
    with the names Windows lacks taken away (`O_DIRECTORY`, `O_NOFOLLOW`, `O_PATH`,
    `os.open` and `os.stat` in `os.supports_dir_fd`), and with each one the walk needs
    taken away alone (those, and `os.stat` in `os.supports_follow_symlinks`), and gets
    the answer of a platform that cannot walk: for the listed
    directory, for a walk to a directory under it, which reads `os.O_NOFOLLOW` where
    it runs, and for an add of that directory, refused with the sentence for a
    directory the server cannot look at."""
    child = subprocess.run(
        [sys.executable, "-c", _LOADED_WHERE_NO_WALK_RUNS, *lacks],
        cwd=Path(__file__).parents[2],
        env={**os.environ, "LOOM_ENV_FILE": ""},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert child.returncode == 0, child.stderr[-2000:]


# --- after sign-in is turned on ---------------------------------------------------------


@pytest.fixture
def signed_in(local_server: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """An entry added by path while the server was one user's, on which sign-in has
    since been turned on. Its mirror is not on this host."""
    cfg = _path_entry(local_server / "widgets", git_dir=str(tmp_path / "mirrors" / "widgets.git"))
    single_user.serve(monkeypatch, **single_user.NOT_LOCAL["sign-in on"])
    return cfg


def test_after_sign_in_the_ingest_pass_skips_the_entry_and_notes_why(signed_in: Any) -> None:
    """Fails when the ingest pass keeps an entry added by path after sign-in is turned
    on, or skips it without the reason on the pass note."""
    other = repo_config(
        org="acme", namespace="code-api", repo="acme/api", source="registry",
        git_remote="https://git.example/acme/api.git",
    )  # fmt: skip
    result = CodeIngestResult()
    assert ingest_pass._without_unsandboxed([signed_in, other], result) == [other]
    assert result.note == f"code-widgets: {local_paths.SINGLE_USER_SKIP}"


@pytest.mark.asyncio
async def test_after_sign_in_the_mirror_round_does_not_fetch_the_entry(
    signed_in: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a host's mirror round fetches an entry added by path after sign-in is
    turned on, or names it to be cloned for a read."""
    git_dir = signed_in.git_dir
    await asyncio.to_thread(os.makedirs, git_dir)

    async def _fetch(*args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"the mirror round fetched: {args}")

    for name in ("fetch_many", "fetch_pull_heads", "fetch", "local_branch_shas"):
        monkeypatch.setattr(gitrepo, name, _fetch)
    monkeypatch.setattr(settings, "code_mirror_fetch_interval_s", 0.0)
    await mirrors._fetch_round(git_dir, [signed_in])
    assert mirrors._absent_reason(signed_in) == local_paths.SINGLE_USER_SKIP
    assert not mirrors.clones_here(signed_in) and not bootstrap.fetches_into(signed_in)


@pytest.mark.asyncio
async def test_after_sign_in_a_read_does_not_clone_the_entry(
    signed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a history read on a host without the mirror clones an entry added by
    path after sign-in is turned on: `mirror_ready` answers False and starts no job."""

    async def _job(*args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"a mirror job was started: {args}")

    monkeypatch.setattr(settings, "git_history", "local")
    monkeypatch.setattr(settings, "code_history_clone_on_read", True)
    monkeypatch.setattr(bootstrap, "mirror_job", _job)
    assert bootstrap.history_enabled()
    assert await bootstrap.mirror_ready(signed_in) is False


# --- a job asks again when it starts ----------------------------------------------------


class _Started(Exception):
    """A repository job started."""


@pytest.fixture
def swapped(local_server: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """An entry added by path whose rule was asked and held, on a disk that changed
    since: the `var` of its listed directory is now a link, so no job mounts that
    directory. The rule keeps the answer it gave and a job asks the disk when it
    starts. (the entry, the read-only mounts of each job that started)."""
    cfg = _path_entry(local_server / "widgets", git_dir=str(tmp_path / "mirrors" / "widgets.git"))
    held = local_paths.mounted_root(cfg.git_remote)
    assert held == str(local_server)
    monkeypatch.setattr(local_paths, "mounted_root", lambda _path: held)
    (local_server / "team").mkdir()
    (local_server / "var").symlink_to(local_server / "team")
    assert local_paths.path_entry_skip(cfg) == "" and bootstrap.network_refusal(cfg) == ""
    assert gitrepo.mounted_root(cfg.git_remote) == ""
    started: list[Any] = []

    async def _job(_argv: Any, **job: Any) -> Any:
        started.append(job.get("readonly"))
        raise _Started

    monkeypatch.setattr(sandbox, "run_job", _job)
    return cfg, started


# What each read of a remote in `gitrepo` is asked for in the case below.
_ASKED: dict[str, tuple[Any, ...]] = {
    "fetch": ("main",),
    "fetch_many": (["main", "dev"],),
    "remote_branches": (),
    "fetch_branches": (["dev"],),
    "fetch_shas": (["a" * 40],),
    "remote_pull_heads": (),
    "fetch_pull_heads": ([7],),
}
# What gives a job the mount of its remote: a caller that starts a job of its own asks.
_MOUNTS = ("remote_access", "job_access")


def _by_path_defaulted() -> list[str]:
    """Every function of `gitrepo` whose `by_path` has a default, read from the module:
    a call of one that passes none decides as for an entry not added by path."""
    found = []
    for name, function in vars(gitrepo).items():
        if inspect.isfunction(function) and function.__module__ == gitrepo.__name__:
            by_path = inspect.signature(function).parameters.get("by_path")
            if by_path is not None and by_path.default is not by_path.empty:
                found.append(name)
    return sorted(found)


# The git helpers: `_git` and `_git_bytes`, which it reads through.
_GIT = ("_git", "_git_bytes")
# The reads of a remote: those functions but the git helpers and the two that give a
# mount, which the census reads by rules of their own.
_REMOTE_READS = [name for name in _by_path_defaulted() if name not in (*_GIT, *_MOUNTS)]


def test_the_reads_of_a_remote_are_the_functions_that_take_by_path_with_a_default() -> None:
    """Fails when the reads the census and the case below go through are not every
    function of `gitrepo` that takes `by_path` with a default: a read added with one
    would have callers nobody checks. Fails too when a read has no arguments for that
    case, or when the list does not hold the reads this change gave the keyword."""
    assert {*_GIT, *_MOUNTS} <= set(_by_path_defaulted())
    assert set(_REMOTE_READS) >= {
        "fetch", "fetch_many", "remote_branches", "fetch_branches", "fetch_shas",
        "remote_pull_heads", "fetch_pull_heads",
    }  # fmt: skip
    assert set(_REMOTE_READS) == set(_ASKED)


@pytest.mark.parametrize("read", _REMOTE_READS)
def test_a_read_of_an_entry_added_by_path_does_not_start_with_the_path_as_its_mount(
    swapped: Any, read: str
) -> None:
    """Fails when a read of the remote of an entry added by path starts a job that
    mounts the path itself, where no job mounts a listed directory over it by the time
    the job starts: a link put at the path since the rule was asked would then be read
    wherever it leads. The read is refused with the rule's own sentence and no job
    starts. An operator's entry over the same path is read with the path mounted, as
    with no directory listed."""
    cfg, started = swapped
    call, asked = getattr(gitrepo, read), _ASKED[read]
    assert gitrepo.is_path_entry(cfg)
    with pytest.raises(gitrepo.PathNotMounted) as refused:
        asyncio.run(call(cfg.git_dir, cfg.git_remote, *asked, by_path=True))
    assert str(refused.value) == gitrepo.PATH_NOT_MOUNTED
    assert started == []
    operator = repo_config(
        org="acme", namespace="code-widgets", repo="acme/widgets", git_remote=cfg.git_remote,
        git_branch="main", source="config",
    )  # fmt: skip
    assert not gitrepo.is_path_entry(operator)
    with pytest.raises(_Started):
        asyncio.run(call(cfg.git_dir, cfg.git_remote, *asked, by_path=False))
    assert started == [[Path(cfg.git_remote)]]


def test_no_job_of_an_entry_added_by_path_gets_a_mount_without_the_sandbox(
    local_server: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `remote_access` gives a job of an entry added by path a mount where
    the sandbox is not available: no mount confines a job there, and the function that
    gives a job its mount would rest on a rule its caller asked earlier. An operator's
    entry over the same path gets its mount, as with no directory listed."""
    remote = str(local_server / "widgets")
    mount = {"readonly": [local_server]}
    assert gitrepo.remote_access(remote, by_path=True) == mount
    assert asyncio.run(gitrepo.job_access(remote, by_path=True)) == mount
    monkeypatch.setattr(sandbox, "_available", False)
    for asked in (gitrepo.remote_access, lambda *a, **k: asyncio.run(gitrepo.job_access(*a, **k))):
        with pytest.raises(gitrepo.PathNotMounted):
            asked(remote, by_path=True)
        assert asked(remote) == mount


def test_no_clone_or_fetch_of_an_entry_added_by_path_starts_with_the_path_as_its_mount(
    swapped: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the host's clone or fetch of an entry added by path, a fetch of the
    ingest pass or the mirror round starts a job once no job mounts a listed directory
    over the entry's path, though the rule held when it was asked: each ends with the
    rule's sentence where it reports one, and none starts a job."""
    cfg, started = swapped
    said, mirror = gitrepo.PATH_NOT_MOUNTED, cfg.git_dir
    branch = _path_entry(cfg.git_remote, git_dir=mirror, git_branch="dev")
    globs = _path_entry(cfg.git_remote, git_dir=mirror, git_extra_branches="release/*")

    async def _refs(_repo: Any, _cfgs: Any) -> Any:
        return {"main": "a" * 40}, {7: "b" * 40}

    async def _none(_git_dir: str) -> dict[Any, str]:
        return {}

    async def _fetches() -> CodeIngestResult:
        assert await bootstrap.fetch_mirror(cfg) == said
        result = CodeIngestResult()
        assert await pass_fetch.prefetch_mirrors([cfg, branch], result) == 0
        assert await pass_fetch.fetch_entry(cfg, mirror, None, result) is False
        assert await pass_fetch.fetch_extra_branches(globs, mirror, result) == 0
        assert await pass_fetch.fetch_pr_heads(cfg, mirror, _Ledger(), result) == 0
        with pytest.raises(gitrepo.PathNotMounted):
            await pass_fetch.pin_merges(cfg, mirror, ["a" * 40])
        await mirrors._fetch_round(mirror, [cfg])
        return result

    monkeypatch.setattr(settings, "code_git_fetch_pr_heads", True)
    monkeypatch.setattr(settings, "code_mirror_fetch_interval_s", 0.0)
    monkeypatch.setattr(mirrors, "_published_refs", _refs)
    monkeypatch.setattr(gitrepo, "local_branch_shas", _none)
    monkeypatch.setattr(gitrepo, "local_pull_heads", _none)
    assert asyncio.run(bootstrap.clone_mirror(cfg)) == said
    assert not os.path.exists(mirror)
    os.makedirs(mirror)
    result = asyncio.run(_fetches())
    assert result.errors == [
        f"mirror fetch {mirror}: {said}",
        f"fetch: {said}",
        f"extra branches fetch: {said}",
        f"pr heads fetch: {said}",
    ]
    assert started == []
    # the round stopped at its first fetch: it left no mark of one
    assert not os.path.exists(os.path.join(mirror, pass_fetch.FETCHED_MARK))


_UNREAD_ENTRIES = {
    "added by path": {"source": "registry"},
    "an operator's": {"repo": "acme/widgets", "source": "config"},
    "over the network": {
        "repo": "acme/widgets", "source": "registry",
        "git_remote": "https://git.example/acme/widgets.git",
    },
}  # fmt: skip


class _Ledger:
    """A ledger with one open pull request and one merge commit."""

    async def open_pr_numbers(self, _org: str, _namespace: str, *, limit: int) -> list[int]:
        return [7]

    async def get_state(self, _org: str, _namespace: str, _key: str) -> str:
        return ""

    async def set_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def merge_shas_page(self, *_args: Any, **_kwargs: Any) -> list[tuple[int, str]]:
        return [(7, "a" * 40)]


async def _failed_reads(cfg: Any) -> tuple[CodeIngestResult, CodeIngestResult]:
    """What the pass records of `cfg` where every repository job fails: (of its clone,
    of the fetch of its mirror's group, its own fetch, its branch listing, its merge
    commits and its pull request heads). The group's first entry is an operator's over
    the same remote and mirror: an entry added by path in a group names its record."""
    cloned, fetched = CodeIngestResult(), CodeIngestResult()
    assert await ingest_pass._run_repo(cfg, cloned) is None
    await asyncio.to_thread(os.makedirs, cfg.git_dir)
    other = repo_config(
        org=cfg.org, namespace="code-widgets-dev", repo="acme/widgets", git_remote=cfg.git_remote,
        git_branch="dev", source="config", git_dir=cfg.git_dir,
    )  # fmt: skip
    assert await pass_fetch.prefetch_mirrors([other, cfg], fetched) == 0
    assert await pass_fetch.fetch_entry(cfg, cfg.git_dir, _Ledger(), fetched) is False
    assert await pass_fetch.fetch_extra_branches(cfg, cfg.git_dir, fetched) == 0
    assert await pass_fetch.fetch_missing_merges(cfg, cfg.git_dir, _Ledger(), fetched) == 0
    assert await pass_fetch.fetch_pr_heads(cfg, cfg.git_dir, _Ledger(), fetched) == 0
    return cloned, fetched


@pytest.mark.parametrize("kind", _UNREAD_ENTRIES)
def test_a_failed_read_of_an_entry_added_by_path_is_recorded_without_its_path_or_git_s_words(
    local_server: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    """Fails when a clone, a fetch or a branch read that fails for an entry added by
    path leaves the stored path, the listed directory or a line git printed in what
    the pass records (its errors and the fetch tier's health record, which
    `code.index_status` shows to whoever reads the namespace) or in the answer of a
    branch read: the record keeps the step, the entry's name and git's exit, and the
    server log git's words. Fails too when the record of an operator's entry over the
    same path, or of an entry over a network remote, is not the remote and git's
    words whole, as with no directory listed."""
    path = str(local_server / "widgets")
    fields: dict[str, Any] = {"git_remote": path, "repo": path_repo_name(path)}
    cfg = repo_config(
        org="acme", namespace="code-widgets", git_branch="main", git_extra_branches="release/*",
        git_dir=str(tmp_path / "mirrors" / "widgets.git"), **(fields | _UNREAD_ENTRIES[kind]),
    )  # fmt: skip
    remote = cfg.git_remote
    said = (
        f"fatal: '{remote}' does not appear to be a git repository\n"
        f"fatal: bad config line 1 in file {remote}/.git/config\n"
    )

    async def _job(_argv: Any, **_options: Any) -> Any:
        return sandbox.JobResult(128, b"", said.encode())

    async def _clone(_cfg: Any, _repo: Any) -> tuple[bool, str]:
        return False, await bootstrap.clone_mirror(cfg)

    async def _lacks(_git_dir: str, shas: list[str]) -> list[str]:
        return list(shas)

    async def _unread_branch() -> str:
        with pytest.raises(ValueError) as unread:
            await repo_registry.remote_has_branch(
                cfg.repo, "main", "", git_remote=remote, by_path=True
            )
        return str(unread.value)

    async def _fetch_error() -> str:
        with pytest.raises(gitrepo.GitError) as failed:
            await gitrepo.fetch(cfg.git_dir, remote, "main")
        return str(failed.value)

    monkeypatch.setattr(sandbox, "run_job", _job)
    monkeypatch.setattr(bootstrap, "clone_in_background", _clone)
    monkeypatch.setattr(gitrepo, "missing_commits", _lacks)
    monkeypatch.setattr(settings, "code_git_fetch_pr_heads", True)
    monkeypatch.setattr(settings, "code_git_fetch_ledger_merges", True)
    with caplog.at_level("WARNING"):
        cloned, fetched = asyncio.run(_failed_reads(cfg))
    key = ("acme", "code-widgets", "fetch")
    steps = ["mirror fetch " + cfg.git_dir, "fetch", "extra branches fetch"]
    steps += ["ledger merges fetch", "pr heads fetch"]
    assert cloned.errors == [
        "acme/code-widgets: clone failed (retrying): git clone failed (exit 128)"
    ]
    assert [error.split(": ", 1)[0] for error in fetched.errors] == steps
    if kind != "added by path":
        whole = asyncio.run(_fetch_error())
        assert said in whole
        assert cloned.tier_outcomes == {key: f"clone {remote}: git clone failed (exit 128)"}
        assert fetched.tier_outcomes == {key: f"fetch {remote}: {whole}"}
        assert fetched.errors[1] == f"fetch: {whole}"
        assert all(said in error for error in fetched.errors)
        return
    exit_only = "git exited 128 (the server log has its words)"
    assert cloned.tier_outcomes == {key: f"clone {cfg.repo}: git clone failed (exit 128)"}
    assert fetched.tier_outcomes == {key: f"fetch {cfg.repo}: {exit_only}"}
    assert [error.split(": ", 1)[1] for error in fetched.errors] == [exit_only] * 5
    recorded = [*cloned.errors, *cloned.tier_outcomes.values(), cloned.note]
    recorded += [*fetched.errors, *fetched.tier_outcomes.values(), asyncio.run(_unread_branch())]
    for text in recorded:
        assert path not in text and str(local_server) not in text, text
        assert not any(line in text for line in said.splitlines()), text
    logged = [record.getMessage() for record in caplog.records]
    assert sum(said in line and cfg.repo in line for line in logged) == 5


class _State:
    """A store that keeps the state rows written to it: (key, value, detail)."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    async def get_state(self, _org: str, _namespace: str, _key: str) -> str:
        return ""

    async def set_state(
        self, _org: str, _namespace: str, key: str, value: str, detail: str = ""
    ) -> None:
        self.rows.append((key, value, detail))


@pytest.mark.parametrize("kind", _UNREAD_ENTRIES)
def test_the_state_of_an_entry_added_by_path_names_it_where_a_remote_is_shown(
    local_server: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    """Fails when the clone of an entry added by path, or `loom code init` on it,
    writes its stored path to the state `code.index_status` and `code.repos` show to
    whoever reads the namespace: the detail of the `cloning` stage and the
    `repo_remote` row hold its name. An operator's entry over the same path and an
    entry over a network remote keep the remote there, as with no directory listed."""
    from server.cli import code_maintenance
    from server.code.store import index as code_index

    path = str(local_server / "widgets")
    fields: dict[str, Any] = {"git_remote": path, "repo": path_repo_name(path)}
    cfg = repo_config(
        org="acme", namespace="code-widgets", git_branch="main",
        git_dir=str(tmp_path / "mirrors" / "widgets.git"), **(fields | _UNREAD_ENTRIES[kind]),
    )  # fmt: skip
    shown = cfg.repo if kind == "added by path" else cfg.git_remote
    assert gitrepo.shown_remote(cfg) == shown and (shown == path) == (kind == "an operator's")

    async def _cloned(_cfg: Any) -> str:
        return ""

    async def _nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    cloning, seeded = _State(), _State()
    monkeypatch.setattr(bootstrap, "clone_and_pin", _cloned)
    assert asyncio.run(bootstrap.staged_clone(cfg, cloning)) == ""
    assert cloning.rows == [
        (bootstrap.STAGE_KEY, "cloning", f'{{"remote": "{shown}"}}'),
        ("repo_remote", shown, ""),
        ("repo_branch", "main", ""),
    ]
    _command(monkeypatch, cfg)
    os.makedirs(cfg.git_dir)
    monkeypatch.setattr(code_index, "CodeRepo", lambda: seeded)
    monkeypatch.setattr(code_maintenance, "_identity", lambda _args: ("acme", "code-widgets"))
    monkeypatch.setattr(code_maintenance, "_register_after_init", _nothing)
    monkeypatch.setattr(code_maintenance, "next_line", lambda _args: "")
    assert asyncio.run(code_maintenance._init(argparse.Namespace())) == 0
    assert seeded.rows == [("repo_remote", shown, ""), ("repo_branch", "main", "")]


_GITREPO = "server.code.app.index.gitrepo"


def _remote_reads(source: str) -> tuple[dict[str, bool], list[str]]:
    """Of the module text `source`: ({line and name of each call that reads a remote
    through `gitrepo`: whether it passes `by_path`}, the imports this census cannot
    follow to such a call). A call is one of the module's fetches or listings, or a git
    helper of it (`_GIT`) with a `remote`, spelled through the module under its own name
    (`gitrepo.<name>(...)`, or a dotted path that ends in it, such as
    `index.gitrepo.<name>(...)`), or `job_access(...)` for a job of the caller's own,
    which asks `remote_access(...)`. An import is not followed where it gives the module
    another name, or binds one of those reads by name: a call through it would not be
    seen. Nor is what a job of the module's own mounts (`sandbox.run_job(readonly=...)`)
    read here: the ones in `server/` mount a tool's directory, one of Loom's checkouts
    or its mirror, none the remote of an entry."""
    found: dict[str, bool] = {}
    unfollowed: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            module = getattr(func, "value", None)
            through = "gitrepo" in (getattr(module, "id", ""), getattr(module, "attr", ""))
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            passed = {keyword.arg for keyword in node.keywords}
            if (
                (through and name in _REMOTE_READS)
                or name in _MOUNTS
                or (name in _GIT and "remote" in passed)
            ):
                found[f"{node.lineno} {name}"] = "by_path" in passed
        elif isinstance(node, ast.Import):
            unfollowed += [
                f"{node.lineno} import {a.name} as {a.asname}"
                for a in node.names
                if a.name == _GITREPO and a.asname
            ]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for a in node.names:
                renamed = a.name == "gitrepo" and _GITREPO.startswith(module) and a.asname
                by_name = module.endswith("gitrepo") and (
                    a.name in (*_REMOTE_READS, *_GIT) or (a.name in _MOUNTS and a.asname)
                )
                if (renamed and a.asname != "gitrepo") or by_name:
                    unfollowed.append(f"{node.lineno} from {module} import {a.name}")
    return found, unfollowed


def test_every_read_of_a_remote_in_the_server_says_whether_its_entry_was_added_by_path() -> None:
    """Fails when a call in `server/` reads a remote through `gitrepo` (one of its
    fetches or listings, its `_git` with a remote, or `job_access` for a job of its own)
    without saying whether the entry was added by path: `by_path` is off unless passed,
    so such a call would mount the path of an entry added by path where no listed
    directory is mounted over it. Fails too when a module imports `gitrepo` under
    another name or one of those reads by name, since a call through such an import is
    one this census does not read."""
    found: dict[str, bool] = {}
    unfollowed: list[str] = []
    for file in sorted((paths.REPO_ROOT / "server").rglob("*.py")):
        calls, imports = _remote_reads(file.read_text())
        where = file.relative_to(paths.REPO_ROOT)
        found |= {f"{where}:{call}": said for call, said in calls.items()}
        unfollowed += [f"{where}:{line}" for line in imports]
    assert [where for where, said in found.items() if not said] == []
    assert unfollowed == []
    assert found  # a census that finds no call reads nothing


@pytest.mark.parametrize(
    ("source", "reads", "unfollowed"),
    [
        ("gitrepo.fetch(d, r, b)", {"1 fetch": False}, []),
        ("gitrepo.fetch(d, r, b, by_path=gitrepo.is_path_entry(cfg))", {"1 fetch": True}, []),
        ("index.gitrepo.fetch_shas(d, r, s)", {"1 fetch_shas": False}, []),
        (f"import {_GITREPO}\n{_GITREPO}.remote_branches(d, r)", {"2 remote_branches": False}, []),
        ("other.fetch(d, r, b)", {}, []),
        ("remote_access(r, i)", {"1 remote_access": False}, []),
        ("await job_access(r, i)", {"1 job_access": False}, []),
        ("await job_access(r, i, by_path=local)", {"1 job_access": True}, []),
        ("gitrepo.head_sha(d)", {}, []),
        ("gitrepo._git(d, 'ls-remote', remote=r)", {"1 _git": False}, []),
        ("await _git(d, 'fetch', remote=r, by_path=p)", {"1 _git": True}, []),
        ("gitrepo._git(d, 'gc')", {}, []),
        ("gitrepo._git_bytes(d, 'ls-remote', remote=r)", {"1 _git_bytes": False}, []),
        ("await _git_bytes(d, 'fetch', remote=r, by_path=p)", {"1 _git_bytes": True}, []),
        ("gitrepo._git_bytes(d, 'cat-file', '--batch')", {}, []),
        (f"import {_GITREPO} as git", {}, [f"1 import {_GITREPO} as git"]),
        (
            "from server.code.app.index import gitrepo as git",
            {},
            ["1 from server.code.app.index import gitrepo"],
        ),
        ("from server.code.app.index import gitrepo", {}, []),
        (f"from {_GITREPO} import fetch_shas", {}, [f"1 from {_GITREPO} import fetch_shas"]),
        (f"from {_GITREPO} import fetch as get", {}, [f"1 from {_GITREPO} import fetch"]),
        (f"from {_GITREPO} import _git", {}, [f"1 from {_GITREPO} import _git"]),
        (f"from {_GITREPO} import _git_bytes", {}, [f"1 from {_GITREPO} import _git_bytes"]),
        ("from .gitrepo import remote_branches", {}, ["1 from gitrepo import remote_branches"]),
        (
            f"from {_GITREPO} import job_access as access",
            {},
            [f"1 from {_GITREPO} import job_access"],
        ),
        (f"from {_GITREPO} import job_access, head_sha", {}, []),
    ],
)
def test_the_census_of_remote_reads_sees_a_call_and_refuses_an_import_it_cannot_follow(
    source: str, reads: dict[str, bool], unfollowed: list[str]
) -> None:
    """Fails when the census of remote reads misses a call that passes no `by_path`,
    under the module's name or a dotted path to it, or lets through an import that
    would hide one: the module under another name, or a read bound by name."""
    assert _remote_reads(source) == (reads, unfollowed)


# --- the `loom code` commands -----------------------------------------------------------


def _command(monkeypatch: pytest.MonkeyPatch, cfg: Any) -> list[str]:
    """`loom code` commands addressed to `cfg`, with every clone and fetch failing the
    test and the store out of reach. Returns the steps a command reached past its
    entry."""
    from server.cli import code_backfill, code_maintenance
    from server.core import ch as ch_mod

    reached: list[str] = []

    async def _remote(*args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(f"the remote was read: {args}")

    async def _connect(*_args: Any, **_kwargs: Any) -> None:
        reached.append("connect")

    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _args: cfg)
    monkeypatch.setattr(bootstrap, "clone_mirror", _remote)
    monkeypatch.setattr(gitrepo, "fetch", _remote)
    monkeypatch.setattr(code_maintenance, "connect_declared", _connect)
    monkeypatch.setattr(code_maintenance, "connect_code_plane", _connect)
    monkeypatch.setattr(code_backfill, "connect_code_plane", _connect)
    monkeypatch.setattr(ch_mod, "get_client", lambda: None)
    return reached


def test_init_reconcile_and_backfill_exit_with_the_reason(
    signed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom code init` clones, or `loom code reconcile` or `loom code
    backfill` fetches, an entry added by path whose rule does not hold: each exits with
    the entry and the reason, having read nothing of the remote."""
    from server.cli import code_backfill, code_maintenance

    _command(monkeypatch, signed_in)
    said = f"acme/code-widgets: {local_paths.SINGLE_USER_SKIP}"
    with pytest.raises(SystemExit) as init:
        asyncio.run(code_maintenance._init(argparse.Namespace()))
    assert str(init.value) == said
    with pytest.raises(SystemExit) as reconcile:
        asyncio.run(code_maintenance._reconcile(argparse.Namespace(heal=False, no_fetch=False)))
    assert str(reconcile.value) == said
    with pytest.raises(SystemExit) as backfill:
        asyncio.run(
            code_backfill._backfill_head(signed_in.git_dir, signed_in, argparse.Namespace())
        )
    assert str(backfill.value) == said


def _heal(monkeypatch: pytest.MonkeyPatch, cfg: Any) -> list[str]:
    """`_command` for `loom code reconcile --heal`, with an embedder that heals and the
    entry's refresh lease kept by another holder, so a heal that reaches the lease ends
    there with 1. Returns the steps the heal reached past its entry."""
    from types import SimpleNamespace

    from server.cli import code_maintenance
    from server.embedding import embedder

    reached = _command(monkeypatch, cfg)

    async def _lease(*_args: Any, **_kwargs: Any) -> bool:
        reached.append("lease")
        return False

    monkeypatch.setattr(code_maintenance, "_held_refresh_lease", _lease)
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="unit"))
    return reached


def test_reconcile_heal_exits_with_the_reason_before_it_connects_or_takes_the_lease(
    signed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom code reconcile --heal` of an entry added by path whose rule does
    not hold connects, which records the entry's org, or waits for the entry's refresh
    lease before it exits with the reason: the entry is known before either."""
    from server.cli import code_maintenance

    reached = _heal(monkeypatch, signed_in)
    with pytest.raises(SystemExit) as heal:
        asyncio.run(code_maintenance._reconcile(argparse.Namespace(heal=True, no_fetch=False)))
    assert str(heal.value) == f"acme/code-widgets: {local_paths.SINGLE_USER_SKIP}"
    assert reached == []


def test_reconcile_heal_that_fetches_nothing_does_not_ask_and_reaches_the_lease(
    signed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom code reconcile --heal --no-fetch` exits for an entry added by
    path whose rule does not hold: it reads no remote, so it does not ask the rule, and
    it connects and reaches the entry's refresh lease."""
    from server.cli import code_maintenance
    from server.code.store import index as code_index

    reached = _heal(monkeypatch, signed_in)
    monkeypatch.setattr(code_index, "CodeRepo", lambda: None)
    args = argparse.Namespace(heal=True, no_fetch=True)
    assert asyncio.run(code_maintenance._reconcile(args)) == 1
    assert reached == ["connect", "lease"]


def test_a_command_starts_no_job_with_the_path_of_an_entry_added_by_path_as_its_mount(
    swapped: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom code init` clones, or `loom code reconcile` or `loom code
    backfill` fetches, an entry added by path once no job mounts a listed directory
    over its path, though the rule held when the command asked it: `init` exits 1 with
    the rule's sentence, the other two end with it, and none starts a job."""
    from server.cli import code_backfill, code_maintenance
    from server.core import ch as ch_mod

    cfg, started = swapped

    async def _connect(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda _args: cfg)
    monkeypatch.setattr(code_maintenance, "connect_declared", _connect)
    monkeypatch.setattr(ch_mod, "get_client", lambda: None)
    assert asyncio.run(code_maintenance._init(argparse.Namespace())) == 1
    assert capsys.readouterr().err == f"{gitrepo.PATH_NOT_MOUNTED}\n"
    os.makedirs(cfg.git_dir)
    with pytest.raises(gitrepo.PathNotMounted):
        asyncio.run(code_maintenance._reconcile(argparse.Namespace(heal=False, no_fetch=False)))
    with pytest.raises(gitrepo.PathNotMounted):
        asyncio.run(code_backfill._backfill_head(cfg.git_dir, cfg, argparse.Namespace()))
    assert started == []


def test_a_command_that_reads_the_mirror_alone_does_not_ask(
    signed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a command that reads only the mirror Loom already holds exits for an
    entry added by path: `loom code repack`, `reconcile --no-fetch` and a backfill
    pinned to a commit reach their first step past the entry."""
    from server.cli import code_backfill, code_maintenance
    from server.code.store import index as code_index

    reached = _command(monkeypatch, signed_in)

    class _PastTheEntry(Exception):
        pass

    def _store(*_args: Any, **_kwargs: Any) -> Any:
        raise _PastTheEntry

    async def _resolved(git_dir: str, commit: str) -> str:
        return f"{git_dir}@{commit}"

    async def _head(*_args: Any, **_kwargs: Any) -> str:
        raise _PastTheEntry

    monkeypatch.setattr(code_index, "CodeRepo", _store)
    monkeypatch.setattr(code_maintenance, "_identity", lambda _args: ("acme", "code-widgets"))
    monkeypatch.setattr(gitrepo, "resolve_commit", _resolved)
    with pytest.raises(_PastTheEntry):
        asyncio.run(code_maintenance._repack(argparse.Namespace()))
    # `reconcile --no-fetch` reads the mirror's head where it would have fetched.
    monkeypatch.setattr(code_index, "CodeRepo", lambda: None)
    monkeypatch.setattr(gitrepo, "head_sha", _head)
    with pytest.raises(_PastTheEntry):
        asyncio.run(code_maintenance._reconcile(argparse.Namespace(heal=False, no_fetch=True)))
    assert reached == ["connect", "connect"]
    pinned = argparse.Namespace(commit="abc123")
    head = asyncio.run(code_backfill._backfill_head(signed_in.git_dir, signed_in, pinned))
    assert head == f"{signed_in.git_dir}@abc123"


def test_the_commands_run_an_entry_whose_rule_holds(
    local_server: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a `loom code` command exits for an entry added by path on a
    single-user server only this machine reaches, with the sandbox and its directory
    listed: `init` reaches the clone."""
    from server.cli import code_maintenance

    cfg = _path_entry(local_server / "widgets", git_dir=str(tmp_path / "mirrors" / "widgets.git"))
    _command(monkeypatch, cfg)
    cloned: list[Any] = []

    async def _clone(entry: Any) -> str:
        cloned.append(entry)
        return "clone failed: stopped here"

    monkeypatch.setattr(bootstrap, "clone_mirror", _clone)
    assert asyncio.run(code_maintenance._init(argparse.Namespace())) == 1
    assert cloned == [cfg]


def test_scip_full_notes_which_rule_skipped_an_entry(
    signed_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom code scip-full` notes the skip of an entry added by path as one
    for a missing sandbox: this host has the sandbox, and the note's `skipped` says
    which rule stopped the run. An entry skipped for the missing sandbox keeps its
    note."""
    from server.cli import code_scip
    from server.code.store import index as code_index

    class _Store:
        async def get_state(self, _org: str, _namespace: str, _key: str) -> str:
            return "a" * 40

    noted: list[dict[str, Any]] = []
    paths = (Path("/checkout"), Path("/bare"), Path("/scip-clang"), [])
    monkeypatch.setattr(code_index, "CodeRepo", _Store)
    monkeypatch.setattr(code_scip, "_scip_full_paths", lambda _args, _cfg: paths)
    monkeypatch.setattr(code_scip, "_note", lambda **counters: noted.append(counters))
    args = argparse.Namespace(apply_delta="")
    assert asyncio.run(code_scip._scip_full_locked(args, "acme", "code-widgets", signed_in)) == 0
    assert noted == [{"skipped": "path_entry", "reason": local_paths.SINGLE_USER_SKIP}]
    network = repo_config(
        org="acme", namespace="code-api", repo="acme/api", source="registry",
        git_remote="https://git.example/acme/api.git",
    )  # fmt: skip
    monkeypatch.setattr(sandbox, "_available", False)
    assert asyncio.run(code_scip._scip_full_locked(args, "acme", "code-api", network)) == 0
    assert noted[1:] == [{"skipped": "unsandboxed", "reason": compiler_tier.UNSANDBOXED_SKIP}]
