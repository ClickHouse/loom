"""One github source configured through `loom knowledge source add` and through the
`knowledge.source.add` body an HTTP client sends is listed alike, apart from its name;
`loom knowledge source update --item` and `--remove-item` add and remove a repository.
Each CLI call is answered by the op's handler in process, over the registry of the source
ops' tests and the GitHub API of `tests.unit.github_issues_fake`. Every repository is
made up here."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.cli import knowledge_source as cli
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import sources as app
from tests.unit.github_issues_fake import APP_ID, INSTALLATION, FakeGitHub, credential
from tests.unit.test_cli_knowledge_source import _parsed
from tests.unit.test_knowledge_source_github import API, SECRET, WEB, _stored
from tests.unit.test_knowledge_source_github import fake as fake  # the fixture
from tests.unit.test_knowledge_source_github import hub as hub  # the fixture
from tests.unit.test_knowledge_source_github import key as key  # the fixture
from tests.unit.test_knowledge_source_github import world as world  # the fixture
from tests.unit.test_knowledge_source_slack import _World
from tests.unit.test_knowledge_sources import NS, ORG

_OPS: dict[str, tuple[Any, Any]] = {
    "knowledge.source.add": (KnowledgeSourceAddInput, app.handle_knowledge_source_add),
    "knowledge.source.update": (KnowledgeSourceUpdateInput, app.handle_knowledge_source_update),
}
_AT = ["--org", ORG, "--namespace", NS]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each CLI call answered by its op's handler; the ops called, in order."""
    called: list[str] = []

    def _call(args: argparse.Namespace, op: str, body: dict[str, Any], **_how: Any) -> int:
        model, handle = _OPS[op]
        asyncio.run(handle(model(org=args.org, namespace=args.namespace, **body)))
        called.append(op)
        return 0

    monkeypatch.setattr(cli, "_call", _call)
    return called


def _entries(world: _World) -> dict[str, dict[str, Any]]:
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    return {s.name: s.model_dump() for s in listed.sources}


def test_the_cli_and_an_http_body_configure_one_github_source_alike(
    world: _World,
    hub: FakeGitHub,
    key: tuple[str, Any],
    served: list[str],
    tmp_path: Path,
) -> None:
    pem = tmp_path / "app.pem"
    pem.write_text(key[0], "utf-8")
    argv = ["add", *_AT, "--name", "cli", "--kind", "github"]
    argv += ["--item", f"repository:{API}", "--item", f"repository:{SECRET}"]
    argv += ["--app-id", APP_ID, "--installation-id", str(INSTALLATION)]
    argv += ["--app-key-file", str(pem), "--private-repositories-attested"]
    assert cli._cmd_add(_parsed(argv)) == 0
    body = {
        "org": ORG,
        "namespace": NS,
        "name": "http",
        "kind": "github",
        "items": [
            {"type": "repository", "owner": "acme", "name": "api"},
            {"type": "repository", "owner": "acme", "name": "secret"},
        ],
        "credential": credential(key[0]),
        "kind_options": {"private_repositories_attested": True},
    }
    asyncio.run(app.handle_knowledge_source_add(KnowledgeSourceAddInput(**body)))
    entries = _entries(world)
    by_cli, by_http = entries["cli"], entries["http"]
    differ = {k for k in by_cli.keys() | by_http.keys() if by_cli.get(k) != by_http.get(k)}
    assert differ == {"name", "source_id"}, differ
    assert by_cli["source_id"] and by_http["source_id"]
    assert [i["id"] for i in by_cli["items"]] == [API, SECRET]
    assert by_cli["kind_options"]["private_repositories_attested"] is True


def test_the_cli_adds_and_removes_a_repository_by_its_name(
    world: _World,
    hub: FakeGitHub,
    key: tuple[str, Any],
    served: list[str],
) -> None:
    body = {
        "org": ORG,
        "namespace": NS,
        "name": "issues",
        "kind": "github",
        "items": [{"type": "repository", "owner": "acme", "name": "api"}],
        "credential": credential(key[0]),
    }
    asyncio.run(app.handle_knowledge_source_add(KnowledgeSourceAddInput(**body)))
    update = ["update", *_AT, "--name", "issues"]
    assert cli._cmd_update(_parsed([*update, "--item", f"repository:{WEB}"])) == 0
    assert [i["id"] for i in _stored(world).items] == [API, WEB]
    assert cli._cmd_update(_parsed([*update, "--remove-item", f"repository:{WEB}"])) == 0
    assert [i["id"] for i in _stored(world).items] == [API]
    assert served == ["knowledge.source.update"] * 2
