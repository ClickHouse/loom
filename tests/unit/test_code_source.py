"""Which repository a code call reads when it names none (`source.resolve_code_source`)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from server.auth.fail_closed import answered_unverified
from server.auth.jwt import AuthInfo
from server.code.app import source
from server.code.app.repo_scope import namespace_repo_tag
from server.code.app.source import CodeSource
from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.code.domain.scope import set_code_scope
from server.core import request_work, ttl_cache
from server.identity.app import registration
from server.memory.domain.request_repo import set_request_client, set_request_repo
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.code_fixtures import configure_repositories, repo_config
from tests.unit.principals import ORG, principal
from tests.unit.single_user import serve

APP, MAIN, SECRET = "code-app", "code-main", "code-secret"
UNKNOWN_TAG = "repo:0123456789"


def _entry(namespace: str, repo: str, **fields: object) -> repos.RepoConfig:
    remote = f"https://github.com/{repo}.git"
    return repo_config(org=ORG, namespace=namespace, repo=repo, git_remote=remote, **fields)


ENTRIES = (
    _entry(APP, "acme/app", git_branch="main"),
    _entry("code-app-next", "acme/app", git_branch="next"),
    _entry(MAIN, "acme/main"),
    _entry(SECRET, "acme/secret", classification="restricted"),
)


@pytest.fixture(autouse=True)
def _repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    RecordingCH(strict=False).install(monkeypatch)  # no grant and no directory row
    configure_repositories(monkeypatch, *ENTRIES)
    monkeypatch.setattr(settings, "code_namespace", "")


def _resolve(
    *,
    named: str = "",
    scope: str = "",
    tag: str = "",
    client: str = "",
    auth: AuthInfo | None = None,
) -> CodeSource:
    """The source for a connection that sends `scope`, `tag` and `client`, called by `auth`
    (an org member who reads no repository, by default)."""

    async def run() -> CodeSource:
        set_code_scope(scope and (scope if "/" in scope else f"{ORG}/{scope}"))
        set_request_repo(tag)
        set_request_client(client)
        caller = auth or principal("viewer", namespaces=("personal",))
        return await source.resolve_code_source(ORG, named, caller)

    return asyncio.run(run())


def _tag(namespace: str) -> str:
    return namespace_repo_tag(ORG, namespace)


# ---- the order


def test_a_namespace_the_call_names_is_its_own_source() -> None:
    """Beside any checkout: the caller asked for that one."""
    assert _resolve(named=MAIN, scope=APP, tag=UNKNOWN_TAG) == CodeSource(MAIN, "named")


def test_the_code_scope_comes_before_the_checkouts_tag() -> None:
    assert _resolve(scope="code-app-next", tag=_tag(APP)) == CodeSource(
        "code-app-next", "scope", "acme/app"
    )


def test_the_checkouts_tag_names_its_repositorys_trunk() -> None:
    assert _resolve(tag=_tag(APP)) == CodeSource(APP, "scope", "acme/app")


def test_the_deployments_default_answers_a_connection_that_names_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert _resolve(auth=_reads(MAIN)) == CodeSource(MAIN, "deployment_default", "acme/main")


def test_nothing_names_a_repository() -> None:
    """A missing tag never reads as an unindexed checkout."""
    assert _resolve() == CodeSource("", "none")


def test_a_default_the_deployment_refuses_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    monkeypatch.setattr(repos, "page_namespaces", lambda: frozenset({(ORG, MAIN)}))
    assert _resolve(tag=UNKNOWN_TAG) == CodeSource("", "none", unindexed=True)


# ---- the one repository the caller reads

ONLY_APP = CodeSource(APP, "only_readable", "acme/app")
NOTHING = CodeSource("", "none")
OTHER = "code-other"


def _reads(*namespaces: str, **fields: str) -> AuthInfo:
    """A caller whose token, one of its own for each list, names `namespaces`."""
    fields = {"token_id": " ".join(namespaces), **fields}
    return principal("viewer", namespaces=("personal", *namespaces), **fields)


def test_the_one_repository_its_caller_reads_answers_a_client_that_names_none() -> None:
    assert _resolve(auth=_reads(APP)) == ONLY_APP
    assert _resolve(auth=_reads(APP, MAIN)) == CodeSource("", "none")


def test_the_branches_of_one_repository_are_one_named_by_the_trunk() -> None:
    assert _resolve(auth=_reads("code-app-next", APP)) == ONLY_APP
    branch = CodeSource("code-app-next", "only_readable", "acme/app", branch="next")
    assert _resolve(auth=_reads("code-app-next")) == branch


@pytest.mark.parametrize(
    ("trunk", "main"),
    [
        ({"git_branch": "develop", "trunk": True}, {}),
        ({"git_branch": "develop", "trunk": True, "repo": "Acme/App"}, {}),
        ({"git_branch": "master"}, {"source": "registry"}),
    ],
    ids=[
        "one marked",
        "one marked that spells the name another way",
        "the operator's beside one added from the page",
    ],
)
def test_main_is_named_where_another_entry_is_the_repositorys_trunk(
    monkeypatch: pytest.MonkeyPatch, trunk: dict[str, object], main: dict[str, object]
) -> None:
    """Else an agent in a checkout of that trunk takes `main`'s lines for its own."""
    ns = "code-app-trunk"
    entries = (
        _entry(APP, "acme/app", git_branch="main", **main),
        _entry(ns, **{"repo": "acme/app", **trunk}),
    )
    configure_repositories(monkeypatch, *entries)
    named = CodeSource(APP, "only_readable", "acme/app", branch="main")
    assert _resolve(auth=_reads(APP)) == _resolve(auth=_reads(APP, ns)) == named
    assert _resolve(auth=_reads(ns)) == CodeSource(ns, "only_readable", "acme/app")


def test_a_branch_fetched_from_a_mirror_or_named_another_way_is_no_second_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mirror = "https://mirror.example.com/acme/app.git"
    mirrored = repo_config(
        org=ORG, namespace="code-app-1", repo="acme/app", git_remote=mirror, git_branch="next"
    )
    respelled = _entry("code-app-2", "Acme/App", git_branch="stable")
    configure_repositories(monkeypatch, ENTRIES[0], mirrored, respelled)
    assert _tag("code-app-1") != _tag(APP) == _tag("code-app-2")
    assert _resolve(auth=_reads(APP, "code-app-1", "code-app-2")) == ONLY_APP


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_a_plugins_connection_never_gets_that_default(client: str) -> None:
    """It names its checkout, or could not find it."""
    assert _resolve(client=client, auth=_reads(APP)) == CodeSource("", "none")


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ({"tag": UNKNOWN_TAG}, CodeSource("", "none", unindexed=True)),
        ({"tag": MAIN}, CodeSource(MAIN, "scope", "acme/main")),
        ({"scope": "code-gone"}, CodeSource("", "none", unindexed=True)),
        ({"scope": "elsewhere/code-app"}, CodeSource("", "none")),
    ],
)
def test_a_known_checkout_never_gets_that_default(
    sent: dict[str, str], expected: CodeSource
) -> None:
    headers = {k: _tag(v) or v if k == "tag" else v for k, v in sent.items()}
    assert _resolve(**headers, auth=_reads(APP)) == expected


def test_the_deployments_default_comes_first_and_nothing_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    monkeypatch.setattr(source, "known_readable_namespaces", None)
    default = CodeSource(MAIN, "deployment_default", "acme/main")
    assert _resolve(auth=_reads(APP, MAIN)) == default
    assert _resolve(client="codex", auth=_reads(APP)) == default  # the gate refuses it


@pytest.mark.parametrize(
    ("reads", "expected"),
    [((APP,), ONLY_APP), ((APP, OTHER), NOTHING), ((), NOTHING)],
    ids=["one", "several", "none"],
)
def test_a_default_the_caller_does_not_read_is_passed_over(
    monkeypatch: pytest.MonkeyPatch, reads: tuple[str, ...], expected: CodeSource
) -> None:
    configure_repositories(monkeypatch, *ENTRIES, _entry(OTHER, "acme/other"))
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert _resolve(auth=_reads(*reads)) == expected


def test_a_lookup_that_does_not_know_leaves_the_default_to_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    monkeypatch.setattr(source, "known_readable_namespaces", AsyncMock(return_value=None))
    assert _resolve(auth=_reads(APP)) == CodeSource(MAIN, "deployment_default", "acme/main")


def test_a_default_whose_own_check_failed_stands_where_the_list_has_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Else the gate, which reads the grant again, answers from it with basis `none`."""
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    monkeypatch.setattr(source, "reads_for_wording", AsyncMock(return_value=False))
    default = CodeSource(MAIN, "deployment_default", "acme/main")
    assert _resolve(auth=_reads(APP, MAIN)) == default


def test_a_call_with_no_token_acts_in_the_one_org_that_holds_every_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert source.single_user_org() == ""  # callers sign in
    serve(monkeypatch)
    assert source.single_user_org() == ORG
    elsewhere = repo_config(org="elsewhere", namespace="code-z", repo="z/z")
    configure_repositories(monkeypatch, *ENTRIES, elsewhere)
    assert source.single_user_org() == ""
    configure_repositories(monkeypatch)
    assert source.single_user_org() == ""


def test_what_a_caller_reads_is_kept_a_minute_for_its_token_and_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(ttl_cache, "time", clock)
    read = AsyncMock(return_value=[APP])
    monkeypatch.setattr(source, "known_readable_namespaces", read)
    caller = _reads(token_id="t1")
    assert _resolve(auth=caller) == ONLY_APP
    read.return_value = [APP, MAIN]  # a second repository is granted
    clock.advance(source.READABLE_TTL_S - 1)
    assert _resolve(auth=caller) == ONLY_APP and read.await_count == 1
    for other in (_reads(token_id="t2"), _reads(token_id="t1", subject="another")):
        assert _resolve(auth=other).basis == "none"
    clock.advance(1)
    assert _resolve(auth=caller).basis == "none"


@pytest.mark.parametrize("fails", ["the read", "a grant read under it", "the budget"])
def test_a_lookup_that_does_not_know_gives_no_default_and_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """Else a repository left out by a failed read would make another the only one. The
    refusal is the server's, but for a spent budget, which is the caller's own limit."""

    async def refused() -> tuple[CodeSource, bool]:
        request_work.begin()
        return await source.resolve_code_source(ORG, "", _reads(APP)), answered_unverified()

    with monkeypatch.context() as down:
        if fails == "the budget":
            down.setattr(source, "code_names_rate_limit", lambda *_: False)
        else:
            failed = {"side_effect": OSError()} if fails == "the read" else {"return_value": None}
            down.setattr(source, "known_readable_namespaces", AsyncMock(**failed))
        assert asyncio.run(refused()) == (CodeSource("", "none"), fails != "the budget")
    assert _resolve(auth=_reads(APP)) == ONLY_APP


def test_a_caller_that_reads_none_sees_a_grant_at_its_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal sent it to `code.repos` to join one."""
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(source, "known_readable_namespaces", read)
    caller = _reads(token_id="t1")
    assert _resolve(auth=caller) == CodeSource("", "none")
    read.return_value = [APP]
    assert _resolve(auth=caller) == ONLY_APP


@pytest.mark.parametrize("found", [None, []], ids=["not known", "none"])
def test_what_is_not_kept_is_still_looked_up_once_a_request(
    monkeypatch: pytest.MonkeyPatch, found: list[str] | None
) -> None:
    read = AsyncMock(return_value=found)
    monkeypatch.setattr(source, "known_readable_namespaces", read)

    async def request() -> None:
        with request_work.bind(request_work.RequestWork()):
            assert (await source.resolve_code_source(ORG, "", _reads(APP))).basis == "none"
            readable = await source.readable_code(_reads(APP), ORG)
            assert (readable and readable.namespaces) == found

    asyncio.run(request())
    assert read.await_count == 1


# ---- a checkout of another repository than the one that answers


def test_a_scope_beside_a_checkout_of_another_configured_repository_says_so() -> None:
    assert _resolve(scope=MAIN, tag=_tag(APP)) == CodeSource(MAIN, "scope", "acme/main", other=True)


@pytest.mark.parametrize(
    "tag", [UNKNOWN_TAG, repo_tag("git@github-work:acme/main.git"), _tag(SECRET)]
)
def test_a_tag_of_no_repository_the_caller_knows_says_nothing_beside_a_scope(tag: str) -> None:
    """The checkout may be the scope's own repository, its remote written with an SSH alias."""
    assert tag != _tag(MAIN)
    assert _resolve(scope=MAIN, tag=tag) == CodeSource(MAIN, "scope", "acme/main")


def test_a_branch_fetched_from_a_mirror_is_the_same_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = "https://mirror.example.com/acme/app.git"
    mirrored = repo_config(
        org=ORG, namespace="code-app-next", repo="acme/app", git_remote=remote, git_branch="next"
    )
    configure_repositories(monkeypatch, ENTRIES[0], mirrored)
    assert _tag("code-app-next") != _tag(APP)
    assert _resolve(scope="code-app-next", tag=_tag(APP)) == CodeSource(
        "code-app-next", "scope", "acme/app"
    )


def test_the_default_beside_an_unindexed_checkout_is_another_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert _resolve(tag=UNKNOWN_TAG) == CodeSource(
        MAIN, "deployment_default", "acme/main", other=True, unindexed=True
    )


def test_a_scope_of_another_org_does_not_make_the_checkout_unindexed() -> None:
    assert _resolve(scope="elsewhere/code-app", tag=UNKNOWN_TAG) == CodeSource("", "none")


# ---- a repository the caller is not told of


@pytest.mark.parametrize("default", ["", MAIN])
def test_a_hidden_repository_is_one_that_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, default: str
) -> None:
    monkeypatch.setattr(settings, "code_namespace", default)
    tag = _tag(SECRET)
    sent = [{"scope": SECRET}, {"tag": tag}, {"scope": SECRET, "tag": tag}]
    hidden = [_resolve(**headers) for headers in sent]
    configure_repositories(monkeypatch, *ENTRIES[:-1])
    assert hidden == [_resolve(**headers) for headers in sent]
    assert all(s.unindexed and s.namespace == default for s in hidden)


def test_a_restricted_repository_the_token_reads_is_told_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has no directory row, so the listings keep it from everyone; the gate decides."""
    reads = AsyncMock(return_value=True)
    monkeypatch.setattr(source, "reads_for_wording", reads)
    assert _resolve(scope=SECRET) == CodeSource(SECRET, "scope", "acme/secret")
    reads.assert_awaited_once()


@pytest.mark.parametrize("reads", [False, True])
def test_a_failed_read_hides_a_repository_as_the_servers_unless_the_gate_admits(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    monkeypatch.setattr(registration, "namespace_row", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(source, "reads_for_wording", AsyncMock(return_value=reads))

    async def run() -> tuple[CodeSource, bool]:
        request_work.begin()
        set_code_scope(f"{ORG}/{SECRET}")
        caller = principal("viewer", namespaces=("personal",))
        return await source.resolve_code_source(ORG, "", caller), answered_unverified()

    shown = CodeSource(SECRET, "scope", "acme/secret")
    hidden = CodeSource("", "none", unindexed=True)
    assert asyncio.run(run()) == ((shown, False) if reads else (hidden, True))


def test_a_standard_repository_is_resolved_with_no_read(monkeypatch: pytest.MonkeyPatch) -> None:
    row, reads = AsyncMock(), AsyncMock()
    monkeypatch.setattr(registration, "namespace_row", row)
    monkeypatch.setattr(source, "reads_for_wording", reads)
    _resolve(named=SECRET)
    _resolve(scope=APP, tag=_tag(APP))
    _resolve(tag=_tag(APP))
    row.assert_not_awaited()
    reads.assert_not_awaited()
