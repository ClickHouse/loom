"""Two repository names configured over one remote (`acme/app` and `acme/app-lite`): they
share the remote's id, and a name or a code namespace answers its own repository."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.code.app import draft_doc, repo_scope
from server.code.app.repo_scope import AnchorTarget, Repository
from server.code.domain.index.repo_documents import Options
from server.identity.app import code_refs
from server.knowledge.app import code_readers
from server.memory.api.models_pr_block import DecisionPrBlockInput
from server.memory.app import pr_block
from server.tasks.app import repo_ref
from tests.unit import code_registry_fake

ORG = "acme"
REMOTE = "https://github.com/acme/app.git"
APP = code_registry_fake.entry("code-app", "acme/app", REMOTE)
LITE = code_registry_fake.entry("code-app-lite", "acme/app-lite", REMOTE)
LITE_BRANCH = code_registry_fake.entry("code-app-lite-1", "acme/app-lite", REMOTE, branch="1.0")
RID = code_registry_fake.repo_id(APP)
FULL = Repository(RID, "acme/app", "code-app")
SECOND = Repository(RID, "acme/app-lite", "code-app-lite")


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The registry holds both names, `acme/app` first; the caller reads the namespaces
    of the set."""
    code_registry_fake.configure(monkeypatch, APP, LITE, LITE_BRANCH)
    held: set[str] = set()

    async def may(org: str, namespace: str, *_a: object, **_k: object) -> bool:
        return namespace in held

    monkeypatch.setattr(repo_scope, "row_in_scope", may)
    monkeypatch.setattr(repo_scope, "row_reach", may)
    monkeypatch.setattr(code_readers, "row_reach", may)
    return held


@pytest.mark.parametrize("second_first", [False, True])
def test_a_name_or_a_namespace_answers_its_own_repository(
    monkeypatch: pytest.MonkeyPatch, second_first: bool
) -> None:
    """Fails when a name, or a code namespace, answers the repository of another name
    over its remote, or when an id answers another than the first configured."""
    entries = [LITE, LITE_BRANCH, APP] if second_first else [APP, LITE, LITE_BRANCH]
    code_registry_fake.configure(monkeypatch, *entries)
    for ref in ("acme/app", "code-app"):
        assert repo_scope.resolve_repository(ORG, ref) == FULL
    for ref in ("acme/app-lite", "code-app-lite", "code-app-lite-1"):
        assert repo_scope.resolve_repository(ORG, ref) == SECOND
    for ref in (RID, f"repo:{RID}", REMOTE, "github.com/acme/app"):
        assert repo_scope.resolve_repository(ORG, ref) == (SECOND if second_first else FULL)


@pytest.mark.parametrize(
    ("repo", "namespace", "want"),
    [
        ("acme/app-lite", "", (SECOND, "code-app-lite")),
        ("", "code-app-lite", (SECOND, "code-app-lite")),
        ("", "code-app-lite-1", (SECOND, "code-app-lite-1")),
        ("acme/app-lite", "code-app-lite-1", (SECOND, "code-app-lite-1")),
        # an id states no name: the namespace the call names does
        (f"repo:{RID}", "code-app-lite-1", (SECOND, "code-app-lite-1")),
        (REMOTE, "code-app-lite", (SECOND, "code-app-lite")),
        # no name to go by: the first configured, which this caller cannot read
        (REMOTE, "", None),
        # a namespace of another name is no branch of the repository named
        ("acme/app", "code-app-lite", None),
        ("acme/app", "", None),
    ],
)
async def test_a_reader_of_the_second_name_is_served_it_alone(
    reads: set[str], repo: str, namespace: str, want: tuple[Repository, str] | None
) -> None:
    """Fails when a caller who reads only the second name is refused it, or gets an answer
    under the first name."""
    reads |= {"code-app-lite", "code-app-lite-1"}
    found = await repo_scope.readable_repository(ORG, repo=repo, namespace=namespace)
    assert (found and (found.repository, found.namespace)) == want


async def test_a_reader_of_the_first_name_is_not_served_it_for_the_second(reads: set[str]) -> None:
    """Fails when a request for a name its caller cannot read is answered from the other
    one."""
    reads.add("code-app")
    assert await repo_scope.readable_repository(ORG, repo="acme/app-lite", namespace="") is None
    assert (await repo_ref.resolve(ORG, "acme/app-lite")).repo_id == ""


async def test_a_run_reference_keeps_the_name_it_was_given(reads: set[str]) -> None:
    """Fails when a run that names the second repository is recorded under the first's
    name."""
    reads.add("code-app-lite")
    found = await repo_ref.resolve(ORG, "acme/app-lite")
    assert (found.repo_id, found.name) == (RID, "acme/app-lite")


async def test_a_pull_requests_block_reads_the_repository_named(
    reads: set[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the decision block of the second name reads the first's namespace and
    switches."""
    reads |= {"code-app", "code-app-lite"}
    read: list[str] = []

    async def switch(_org: str, namespace: str) -> object:
        read.append(namespace)
        return SimpleNamespace(offers=True)

    monkeypatch.setattr(pr_block.pr_decisions_state, "read_state", switch)
    inp = DecisionPrBlockInput(org=ORG, namespace="team", repo="acme/app-lite", pr_number=1)
    found = await pr_block._repository(ORG, inp, [])
    assert found.readable is not None and found.readable.repository == SECOND
    assert read == ["code-app-lite"]


@pytest.mark.parametrize(
    "repo", ["https://git.example/acme/app.git", "git@git.example:acme/app.git", "0123456789"]
)
async def test_a_block_of_a_remote_not_indexed_reads_no_configured_switch(
    reads: set[str], monkeypatch: pytest.MonkeyPatch, repo: str
) -> None:
    """Fails when a reference that states the id of a remote no entry has is answered by
    its owner and name: a configured repository of that name on another host then turns
    the offers off, or lends the block its namespace."""
    reads |= {"code-app", "code-app-lite"}

    async def switch(_org: str, _namespace: str) -> object:
        return SimpleNamespace(offers=False)

    monkeypatch.setattr(pr_block.pr_decisions_state, "read_state", switch)
    inp = DecisionPrBlockInput(org=ORG, namespace="team", repo=repo, pr_number=1)
    found = await pr_block._repository(ORG, inp, [])
    assert found.ref.repo_id not in ("", RID)
    assert found.readable is None and not found.offers_off


async def test_what_is_stored_by_id_is_read_where_the_id_keeps_it(reads: set[str]) -> None:
    """Fails when documents or stored code refs, which name a repository by its id, are
    looked up in the second name's namespace, where none of that id's are kept, or are
    served to a caller who reads only one of the two."""
    for one in ("code-app", "code-app-lite"):
        reads.clear()
        reads.add(one)
        assert await code_readers.readable_repo(ORG, "acme/app-lite") is None
        assert await code_refs.readable_kept_repository(ORG, "acme/app-lite") is None
    reads |= {"code-app", "code-app-lite"}
    assert await code_readers.readable_repo(ORG, "acme/app-lite") == FULL
    assert await code_refs.readable_kept_repository(ORG, "acme/app-lite") == FULL
    reads.remove("code-app-lite")
    assert await code_readers.readable_repo(ORG, "acme/app") == FULL
    assert await code_refs.readable_kept_repository(ORG, "acme/app") == FULL


async def test_a_draft_of_the_second_name_takes_no_link_template_of_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draft for the second name links by the first's documents option,
    which its reader may not read."""
    option = Options(link_template="https://docs.example.com/{path}")

    async def targets(_org: str, _ids: list[str]) -> dict[str, AnchorTarget]:
        return {RID: AnchorTarget(FULL, "", "", option)}

    monkeypatch.setattr(repo_scope, "anchor_targets", targets)
    assert await draft_doc._link_template(ORG, FULL) == option.link_template
    assert await draft_doc._link_template(ORG, SECOND) == ""
