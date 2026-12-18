"""The key `code.repos` matches a candidate and a configured entry by (`repo_slug`): the
last two parts of the registry's reduction of a remote (`remote_parts`). A port and the
login before a host are no part of it, and for a reference with a repository identity it
is the name the Python client gives a checkout (`owner_name`). The values swept are the
shared table of reference forms (tests/fixtures/repo_reference_rows.json) and the forms
below."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from loom import _checkout

from server.code.api.models_repos import CodeReposInput
from server.code.app import repo_scope
from server.code.app import repos as repos_mod
from server.code.app.repos import repo_slug
from server.code.domain.index.remote import identity_parts, remote_parts
from tests.unit import code_registry_fake

_TABLE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "repo_reference_rows.json").read_text(
        encoding="utf-8"
    )
)
SHARED = [value for row in _TABLE["rows"] for value in row] + [
    ref for ref, _ in _TABLE["identities"]
]

# A repository whose URL has a port or a login and a path of one part.
ONE_PART = [
    "https://git.example:8443/api.git",
    "ssh://git@git.example:2222/api.git",
    "git@git.example:api.git",
]
FORMS = [
    *ONE_PART,
    "https://git.example/api.git",
    "https://git.example:8443/acme/api.git",
    "git@git.example:acme/api.git",
    "https://git.example/group/sub/api.git",
    "ssh://git@git.example/api.git",
    "acme/api",
    "Acme/Api",
    " acme/api ",
    "acme/api.git",
    "acme/api/",
    "acme/api.git/",
    "acme/api.GIT",
    "acme/api.git.git",
    "acme//api",
    "git.example/acme/api",
    "git.example:8443/acme/api",
    "git.example:8443/api",
    "git.example:api",
    "git.example/api",
    "https://git.example:8443/api/",
    "https://git.example/",
    "https://git.example",
    "my org/my repo",
    "acme / api",
    "acme/my api",
    "api",
    "",
    "/srv/git/acme/api.git",
    "file:///srv/git/acme/api.git",
    "acme/api@v2",
    "ci:made-up@git.example/api",
    "ci@git.example/acme/api",
]
SWEPT = list(dict.fromkeys([*SHARED, *FORMS]))

PORT = "a port is no owner"
LOGIN = "the login before a host is no part of a key"
SUFFIX = "`.git` is dropped in any letter case"
INVISIBLE = "a character that renders as nothing is dropped"
HOST_ALONE = "a host alone has no key"
# Each value whose key is not the plain split of it (`_split`): the key, and why.
DIFFERING: dict[str, tuple[str, str]] = {
    "https://git.example:8443/api.git": ("git.example/api", PORT),
    "ssh://git@git.example:2222/api.git": ("git.example/api", PORT),
    "ssh://git.example:2222/api.git": ("git.example/api", PORT),
    "git.example:8443/api": ("git.example/api", PORT),
    "https://git.example:8443/api/": ("git.example/api", PORT),
    "git@git.example:api.git": ("git.example/api", LOGIN),
    "ssh://git@git.example/api.git": ("git.example/api", LOGIN),
    "https://made-up@git.example/api.git": ("git.example/api", LOGIN),
    "ci:made-up@git.example/api": ("git.example/api", LOGIN),
    "acme/api.GIT": ("acme/api", SUFFIX),
    "https://git.example/acme/api.g\u0131t": ("acme/api", SUFFIX),
    "https://git.example/\u200bacme/api.git\u2060": ("acme/api", INVISIBLE),
    "\ufeffacme/api": ("acme/api", INVISIBLE),
    "https://git.example/": ("", HOST_ALONE),
    "https://git.example": ("", HOST_ALONE),
    "https://v2.git": ("", HOST_ALONE),
    "ssh://v2.git": ("", HOST_ALONE),
    "https://h": ("", HOST_ALONE),
    # Read without its user info (`without_user_info`), each is a URL with a host alone.
    "https://git.example:made-up/acme/api@v2.git": ("", HOST_ALONE),
    "ssh://git@git.example:acme/api@v2.git": ("", HOST_ALONE),
    "https://a:b@c:d@e:f/g@h": ("", HOST_ALONE),
    # What stands before the `@` is read as a login, and a host is all that is left.
    "helper::address@thing": ("", HOST_ALONE),
}


def _split(value: str) -> str:
    """The last two of the parts a value splits into at each `:` and `/`, lower-cased,
    with the white space around it, a trailing `/` and a `.git` at its end dropped: the
    key of every swept value that `DIFFERING` does not list."""
    v = value.strip().rstrip("/")
    if v.endswith(".git"):
        v = v[:-4]
    parts = [x for x in re.split(r"[:/]", v) if x]
    return f"{parts[-2]}/{parts[-1]}".lower() if len(parts) >= 2 else ""


def test_the_key_is_the_last_two_parts_of_the_registrys_reduction() -> None:
    """Fails when the key of a value is not the last two parts of `remote_parts` of it,
    or is anything but '' for a value of fewer than two parts."""
    for value in SWEPT:
        parts = remote_parts(value)
        assert repo_slug(value) == ("/".join(parts[-2:]) if len(parts) >= 2 else ""), ascii(value)
    assert repo_slug(None) == ""  # type: ignore[arg-type]


@pytest.mark.parametrize("configured", ONE_PART)
def test_an_entry_configured_by_a_url_with_a_path_of_one_part_is_found_by_host_and_name(
    configured: str,
) -> None:
    """Fails when an entry configured by a URL with a port or a login and a path of one
    part is not matched by the candidate the Python client names its checkout by: the
    host and the name."""
    candidate = _checkout.owner_name(configured)
    assert candidate == "git.example/api"
    slugs = repos_mod._candidate_slugs(CodeReposInput(org="acme", repos=[candidate]))
    assert slugs == ["git.example/api"]
    entry = SimpleNamespace(repo=configured)
    assert repos_mod._rows_for([entry], slugs[0]) == [entry], repo_slug(configured)


@pytest.mark.parametrize("configured", ONE_PART)
def test_the_trunk_of_such_an_entry_is_found_by_host_and_name(
    monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    """Fails when the trunk code namespace of a repository configured by a URL with a
    port or a login and a path of one part is not found by its host and name, the
    match `repo_trunk` shares with `code.repos`, or when a port and the name find it:
    an entry has one key."""
    code_registry_fake.configure(
        monkeypatch, code_registry_fake.entry("code-api", configured, configured)
    )
    assert repo_scope.repo_trunk("acme", "git.example/api")[0] == "code-api"
    for port in ("8443", "2222"):
        assert repo_scope.repo_trunk("acme", f"{port}/api") == ("", "")


def test_the_key_is_the_plain_split_of_every_value_but_the_ones_listed() -> None:
    """Fails when the key of a swept value that is not listed is not the plain split of
    it (a bare owner/name and a value whose parts hold an `@`, a `?` or a `#` included),
    when a listed value has another key than its row, when a listed value's key is the
    plain split after all, or when the listed values are of another class than the
    five: a port, a login before a host, another spelling of `.git`, a character that
    renders as nothing, and a host alone."""
    assert set(DIFFERING) <= set(SWEPT)
    for value in SWEPT:
        key = repo_slug(value)
        if value not in DIFFERING:
            assert key == _split(value), ascii(value)
            continue
        assert key == DIFFERING[value][0], ascii(value)
        assert key != _split(value), ascii(value)
    reasons = {reason for _, reason in DIFFERING.values()}
    assert reasons == {PORT, LOGIN, SUFFIX, INVISIBLE, HOST_ALONE}


def test_the_key_of_a_reference_with_an_identity_is_the_name_the_client_gives_it() -> None:
    """Fails when the key of a value with a repository identity (`identity_parts`) is
    not the last two parts of it, the owner/name the Python client names a checkout by,
    or when such a key holds an `@`."""
    named = [value for value in SWEPT if identity_parts(value)]
    assert len(named) > 60
    for value in named:
        parts = identity_parts(value)
        key = repo_slug(value)
        assert key == ("/".join(parts[-2:]) if len(parts) >= 2 else ""), ascii(value)
        assert key == _checkout.owner_name(value), ascii(value)
        assert "@" not in key, ascii(value)


def test_a_value_with_no_identity_is_keyed_by_the_name_the_registry_holds() -> None:
    """Fails when an entry whose path holds an `@`, which has no repository identity,
    or a bare owner/name loses the key the registry lists it by."""
    assert identity_parts("https://git.example/acme/api@v2") == []
    assert repo_slug("https://git.example/acme/api@v2") == "acme/api@v2"
    assert repo_slug("acme/api") == "acme/api"


def test_a_request_that_names_a_host_alone_names_no_candidate() -> None:
    """Fails when a URL with a host alone is a candidate: it has no key, as a bare name
    has none, so the request is answered as one that names a bare name."""
    for bare in ("https://git.example", "https://git.example/", "api"):
        assert repos_mod._candidate_slugs(CodeReposInput(org="acme", repo=bare)) == [], bare
