"""A run's repository reference: the id and owner/name it names without the registry, and
what the registry adds for an owner/name or a code namespace, only for a repository the
caller may read."""

from __future__ import annotations

import pytest

from server.code.app import repo_scope
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RegistryUnread
from server.observability import degradations
from server.tasks.app import repo_ref as repo_ref_app
from server.tasks.domain.repo_ref import RepoRef, parse, run_repo_name

ACME_ID = repo_tag("github.com/acme/api").removeprefix("repo:")


@pytest.mark.parametrize(
    "ref",
    [
        "github.com/acme/api",
        "https://github.com/Acme/API.git",
        "git@github.com:acme/api.git",
        "ssh://git@github.com:22/acme/api",
    ],
)
def test_a_remote_or_host_owner_name_names_its_id_and_owner_name(ref: str) -> None:
    assert parse(ref) == RepoRef(ACME_ID, "acme/api")


@pytest.mark.parametrize(
    "ref",
    [
        "https://ci@corp.example:made-up@git.example/acme/api.git",
        "https://ci:made/up@git.example/acme/api.git",
        "\ufeffhttps://ci:made-up@git.example/acme/api.git",
    ],
    ids=["at-in-user", "raw-slash", "u+feff"],
)
def test_a_url_with_user_info_names_the_id_and_owner_name_of_the_url_without_it(ref: str) -> None:
    """Fails when a part of a URL's user info is read as its host, owner or name."""
    assert parse(ref) == RepoRef("f838eeb29e", "acme/api")
    assert parse(ref) == parse("https://git.example/acme/api.git")


@pytest.mark.parametrize(
    ("ref", "repo_id"),
    [
        ("https:///ci:made-up@git.example/acme/api", "8661f00ec7"),
        ("https:/made-up@git.example/acme/api", "1ffd455c2a"),
        ("ci:made/up@git.example/acme/api", "5d2a6d171d"),
        ("ci:tok/en/more@git.example/acme/api", "77cb220951"),
        ("https://proxy.example/https://ci:made-up@git.example/acme/api.git", "a4587eb6b9"),
        (
            "https://git.example/acme/api.git https://ci:made-up@git.example/acme/api.git",
            "47b846fe51",
        ),
        ("https://git.example/acme/api@v2", "bfd493ed63"),
        ("acme/api@v2", ""),
        ("first.last@corp.example@git.example:api", ""),
    ],
    ids=[
        "empty-authority",
        "one-slash",
        "raw-slash-no-scheme",
        "at-past-the-name",
        "second-url",
        "two-urls",
        "at-in-the-name",
        "owner-name-with-at",
        "at-in-the-first-of-two-parts",
    ],
)
def test_a_reference_with_an_at_sign_in_or_after_its_name_names_its_id_and_no_name(
    ref: str, repo_id: str
) -> None:
    """Fails when a name is derived from a reference whose name, or a reduced part after
    it, holds an `@`: the text before an `@` the reader leaves can be a part of a user
    info, so the run is named by its id."""
    assert parse(ref) == RepoRef(repo_id, "")


@pytest.mark.parametrize(
    "ref",
    ["made-up@git.example/acme/api", "first.last@corp.example@git.example:acme/api.git"],
    ids=["login-no-scheme", "at-in-login"],
)
def test_an_at_sign_before_the_name_keeps_the_name(ref: str) -> None:
    """Fails when an `@` that stands before the name costs the reference its name: the
    one the reduction drops with its login (`login-no-scheme`), or the one in the host
    part, which is not judged with the name (`at-in-login`)."""
    assert parse(ref).name == "acme/api"


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("ci/made-up@git.example", ""),
        ("made-up@git.example/acme", ""),
        ("acme/api", "acme/api"),
        ("", ""),
        (None, ""),
    ],
)
def test_a_stored_name_with_an_at_sign_is_answered_empty(stored: str | None, shown: str) -> None:
    """Fails when a stored name that holds an `@` is answered or copied into a link."""
    assert run_repo_name(stored) == shown


def test_a_repo_tag_or_bare_id_names_the_id_and_no_name() -> None:
    assert parse(f"repo:{ACME_ID}") == RepoRef(ACME_ID, "")
    assert parse(ACME_ID) == RepoRef(ACME_ID, "")


def test_an_owner_name_alone_names_no_id() -> None:
    assert parse("acme/api") == RepoRef("", "acme/api")
    assert parse("") == RepoRef("", "")


def test_a_long_reference_is_bounded() -> None:
    ref = "github.com/acme/" + "x" * 400
    assert len(parse(ref).name) <= 200


def test_the_name_loses_its_control_characters() -> None:
    assert parse("github.com/acme/ap\x1b[31mi").name == "acme/ap[31mi"


def _registry(
    monkeypatch: pytest.MonkeyPatch,
    known: dict[str, repo_scope.Repository],
    readable: frozenset[str] = frozenset({"code-acme"}),
) -> list[str]:
    """The registry knows `known`; the caller reads the trunk namespaces in `readable`.
    Returns the namespaces the gate was asked about."""
    gated: list[str] = []

    def resolve_repository(org: str, ref: str) -> repo_scope.Repository | None:
        return next((r for r in known.values() if ref in (r.name, r.code_namespace)), None)

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        gated.append(code_namespace)
        return code_namespace if code_namespace in readable else ""

    monkeypatch.setattr(repo_ref_app, "resolve_repository", resolve_repository)
    monkeypatch.setattr(repo_ref_app, "repositories_by_id", lambda org: known)
    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    return gated


@pytest.mark.asyncio
async def test_the_registry_resolves_an_owner_name_and_names_a_known_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = repo_scope.Repository(ACME_ID, "Acme/API", "code-acme")
    _registry(monkeypatch, {ACME_ID: repo})
    assert await repo_ref_app.resolve("o", "Acme/API") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", "code-acme") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", f"repo:{ACME_ID}") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", "other/repo") == RepoRef("", "other/repo")


@pytest.mark.asyncio
async def test_the_registry_name_of_a_readable_repository_is_kept_with_its_at_sign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `resolve` drops or cuts the registry's name of a repository the caller
    reads because it holds an `@`: the name is the registry's own, cut from no reference,
    whichever form names the repository."""
    team_id = repo_tag("git.example/team/name@v2").removeprefix("repo:")
    repo = repo_scope.Repository(team_id, "team/name@v2", "code-team")
    _registry(monkeypatch, {team_id: repo}, readable=frozenset({"code-team"}))
    for ref in (f"repo:{team_id}", "ssh://git.example/team/name@v2", "team/name@v2", "code-team"):
        assert parse(ref).name == "", ref
        assert await repo_ref_app.resolve("o", ref) == RepoRef(team_id, "team/name@v2"), ref


@pytest.mark.asyncio
async def test_a_repository_the_caller_cannot_read_answers_as_an_unknown_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restricted repository's owner/name, code namespace or id confirms nothing: no id
    for a name or a namespace, and no registry name for an id."""
    secret_id = repo_tag("github.com/acme/secret").removeprefix("repo:")
    secret = repo_scope.Repository(secret_id, "acme/secret", "code-acme-secret")
    gated = _registry(monkeypatch, {secret_id: secret})
    for ref in ("acme/secret", "code-acme-secret", f"repo:{secret_id}", secret_id):
        assert await repo_ref_app.resolve("o", ref) == parse(ref), ref
    assert await repo_ref_app.resolve("o", "unknown/repo") == parse("unknown/repo")
    assert gated == ["code-acme-secret"] * 4, "the gate is asked only about a known repository"


@pytest.mark.asyncio
async def test_an_unread_registry_keeps_what_the_reference_says_and_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unread(*a: object) -> None:
        raise RegistryUnread("not read yet")

    monkeypatch.setattr(repo_ref_app, "resolve_repository", unread)
    monkeypatch.setattr(repo_ref_app, "repositories_by_id", unread)
    with degradations.scoped():
        assert await repo_ref_app.resolve("o", "acme/api") == RepoRef("", "acme/api")
        assert await repo_ref_app.resolve("o", "github.com/acme/api") == RepoRef(
            ACME_ID, "acme/api"
        )
        notes = degradations.current()
    assert any("run_state: registry_unread" in n for n in notes), notes
