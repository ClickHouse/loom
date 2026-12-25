"""An ontology entry's vocabulary fields on a repository indexed in this process: a
register resolves its code refs against the index and stores the whole row, a reader who
cannot read the repository is served the refs as a count, and a write by that reader
keeps them; a ref the index does not hold, and one in a repository the writer cannot
read, are refused with the server's words."""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._indexed_repo import Repo, index_commit  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("vocab")
CUSTOMER_PY = """class Customer:
    def save(self, force: bool = False):
        return force


class Account:
    def save(self):
        return None
"""


@dataclasses.dataclass
class _Indexed:
    trunk: str  # the repository's trunk code namespace
    name: str  # owner/name
    rid: str  # its id


@pytest.fixture
async def indexed(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Indexed]:
    """acme/billing-<tag> registered at its trunk with `models/customer.py` indexed."""
    from server.auth import machines
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core import instances
    from server.core.ch import get_client
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    name, remote = f"acme/billing-{tag}", f"https://github.com/acme/billing-{tag}.git"
    repo = Repo(tmp_path / "billing")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-billing-{tag}",
        repo=name,
        git_dir=str(repo.root / ".git"),
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    async def fleet_at_cached(_migration: int) -> bool:
        return True

    # The snapshot set above is the registry the handlers read.
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    # The fleet gates, cached or not, are the unit tests'; this process is no replica of
    # a fleet.
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    head = repo.commit({"models/customer.py": CUSTOMER_PY})
    await index_commit(ORG, cfg.namespace, repo, head, ["models/customer.py"])
    yield _Indexed(cfg.namespace, name, repo_tag(remote).removeprefix("repo:"))
    set_registry_repos([], frozenset())


@contextlib.contextmanager
def _admin(*namespaces: str) -> Iterator[None]:
    """In-process calls in this block act as a person's admin token on `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=ORG,
            namespaces=namespaces,
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _register(ns: str, **fields: Any) -> Any:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology

    fields.setdefault("kind", "entity_type")
    return await handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(org=ORG, namespace=ns, **fields)
    )


async def _listed(ns: str) -> list[Any]:
    from server.identity.api.models_namespace_catalog import NamespaceListOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_list_ontology

    out = await handle_namespace_list_ontology(
        NamespaceListOntologyInput(org=ORG, namespace=ns, kind="entity_type", names=["Customers"])
    )
    return out.entries


def _row(ch_client: Any, ns: str) -> dict[str, Any]:
    result = ch_client.query(
        "SELECT * FROM loom.namespace_ontology FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND kind = 'entity_type' AND name = 'customer'",
        parameters={"org": ORG, "ns": ns},
    )
    [row] = [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]
    return row


async def test_a_register_resolves_its_refs_and_stores_the_whole_row(
    indexed: _Indexed, ch_client: Any
) -> None:
    ns = f"vocab-{uuid.uuid4().hex[:8]}"
    refs = [
        f"{indexed.name}:models/customer.py#Customer.save",
        f"{indexed.name}:models/customer.py",
    ]
    with _admin(ns, indexed.trunk):
        out = await _register(
            ns,
            name="customer",
            description="A paying account.",
            usage_notes="Excludes test accounts (is_test).",
            code_refs=refs,
            aliases=["client"],
        )
        [listed] = await _listed(ns)
    declared = [
        f"{indexed.rid}:models/customer.py#Customer.save",
        f"{indexed.rid}:models/customer.py",
    ]
    row = _row(ch_client, ns)
    assert {k: v for k, v in row.items() if k not in ("created_at", "updated_at", "version")} == {
        "org": ORG,
        "namespace": ns,
        "kind": "entity_type",
        "name": "customer",
        "status": "accepted",
        "description": "A paying account.",
        "cardinality": "",
        "created_by": "it@example.com",
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": ["client"],
        "usage_notes": "Excludes test accounts (is_test).",
        "code_refs": declared,
        "transitive": 0,
        "ever_accepted": 1,
    }
    assert row["created_at"] == row["updated_at"]
    for entry in (out.entry, listed):
        assert (entry.code_refs, entry.code_refs_declared, entry.code_refs_hidden) == (
            refs,
            declared,
            0,
        )
        assert entry.aliases == ["client"] and not entry.rejected


async def test_a_reader_without_the_repository_sees_a_count_and_keeps_the_refs(
    indexed: _Indexed, ch_client: Any
) -> None:
    ns = f"vocab-{uuid.uuid4().hex[:8]}"
    ref = f"{indexed.name}:models/customer.py#Customer"
    with _admin(ns, indexed.trunk):
        await _register(ns, name="customer", code_refs=[ref])
    with _admin(ns):
        [listed] = await _listed(ns)
        assert (listed.code_refs, listed.code_refs_declared, listed.code_refs_hidden) == (
            [],
            [],
            1,
        )
        assert indexed.name not in listed.model_dump_json()
        # Notes alone, then a clear of the refs this writer reads: the hidden ref stays.
        await _register(ns, name="customer", usage_notes="Net of tax.")
        await _register(ns, name="customer", code_refs=[])
    row = _row(ch_client, ns)
    assert (row["usage_notes"], row["code_refs"]) == (
        "Net of tax.",
        [f"{indexed.rid}:models/customer.py#Customer"],
    )


async def test_a_ref_the_index_or_the_writer_cannot_reach_is_refused(
    indexed: _Indexed, ch_client: Any
) -> None:
    from server.core.errors import ValidationError

    ns = f"vocab-{uuid.uuid4().hex[:8]}"
    with _admin(ns, indexed.trunk), pytest.raises(ValidationError) as refused:
        await _register(ns, name="customer", code_refs=[f"{indexed.name}:models/customer.py#save"])
    assert refused.value.extra["reason"] == "ref_symbol_ambiguous"
    # The index's qualified names, which a ref may name exactly.
    assert refused.value.extra["names"] == [
        "models.customer::Customer::save",
        "models.customer::Account::save",
    ]
    with _admin(ns, indexed.trunk), pytest.raises(ValidationError) as refused:
        await _register(
            ns, name="customer", code_refs=[f"{indexed.name}:models/customer.py#Custmer"]
        )
    assert refused.value.extra["reason"] == "ref_symbol_missing"
    assert refused.value.extra["names"][0] == "Customer"
    with _admin(ns), pytest.raises(ValidationError) as hidden:
        await _register(ns, name="customer", code_refs=[f"{indexed.name}:models/customer.py"])
    with _admin(ns), pytest.raises(ValidationError) as unknown:
        await _register(ns, name="customer", code_refs=["acme/nothing:models/customer.py"])
    assert hidden.value.extra["reason"] == unknown.value.extra["reason"] == "ref_repository_unknown"
    assert hidden.value.message.replace(indexed.name, "R") == unknown.value.message.replace(
        "acme/nothing", "R"
    )
    result = ch_client.query(
        "SELECT count() FROM loom.namespace_ontology WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns},
    )
    assert result.result_rows == [(0,)]
