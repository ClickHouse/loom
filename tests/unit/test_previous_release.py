"""scripts/release/previous_release.py: the read-only ops earlier clients post on their own,
read from a release tag's tree and from the plugin's builds below its entry, over
repositories the tests make."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest
from loom.ops import OpSpec

from scripts.release import previous_release
from tests.unit import git_repo

_OPS = """\
OPS: dict[str, OpSpec] = {
    "memory.get": OpSpec("memory.get", "I", "B", "O", True, "viewer", "stable", 1, False, True),
    "memory.set": OpSpec("memory.set", "I", "B", "O", True, "writer", "stable", 1, True, False),
    "memory.list": OpSpec("memory.list", "I", "B", "O", True, "viewer", "stable", 1, False, True,
                          30),
    "knowledge.search": OpSpec("knowledge.search", "I", "B", "O", True, "viewer", "stable",
                               1, False, read_only=True),
}
"""
_AGENT = """\
export class Agent {
  call(name: string, body: object) {
    return this.client.call(name, body);
  }

  /** `memory.ask`, in prose. */
  recall(query: string) {
    return this.call("memory.search", { query });
  }
}
"""


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty repository the module reads in place of this one."""
    git_repo.git(tmp_path, "init", "-q")
    monkeypatch.setattr(previous_release, "ROOT", tmp_path)
    return tmp_path


def _commit(repo: Path, files: dict[str, str], message: str = "c") -> str:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git_repo.git(repo, "add", "-A")
    git_repo.git(repo, "commit", "-qm", message)
    return git_repo.git(repo, "rev-parse", "HEAD").strip()


def _plugin(version: str, hook: str = "") -> dict[str, str]:
    """The plugin's manifest at `version`, and a hook that posts `hook`."""
    files = {previous_release.PLUGIN_MANIFEST: json.dumps({"version": version}, indent=2)}
    if hook:
        files["integrations/claude-code-plugin/hooks/start.mjs"] = f'post("{hook}");\n'
    return files


def test_a_source_names_an_op_by_a_quoted_name_a_path_or_a_chain_never_in_backticks() -> None:
    text = (
        'await post("memory.get");\n'
        "fetch(`${base}/v1/knowledge.search`);\n"
        "await client.memory.list(scope);\n"
        "// reads `memory.proposals` first\n"
    )
    assert previous_release._named(text) == {"memory.get", "knowledge.search", "memory.list"}


def test_a_tags_reads_come_from_the_sources_that_read_on_their_own(repo: Path) -> None:
    """A test beside a hook and a file outside `READERS` post nothing an earlier client
    sends; a call through the agent's method, or through a Python agent's client a class
    attribute names, posts the op behind it."""
    _commit(
        repo,
        {
            "integrations/cursor/capture.sh": 'curl "$URL/v1/memory.get"\n',
            "integrations/cursor/test.sh": 'curl "$URL/v1/memory.list"\n',
            "server/reader.py": 'OP = "memory.delete"\n',
            "sdk/python/loom/integrations/retriever.py": (
                "class Retriever:\n"
                '    client_name = "knowledge"\n\n'
                "    def search(self, query):\n"
                "        client = getattr(self.agent, self.client_name)\n"
                "        return client.search(query)\n"
            ),
            previous_release.AGENT: _AGENT,
            "sdk/typescript/src/integrations/store.ts": "await this.agent.recall(query);\n",
        },
    )
    git_repo.git(repo, "tag", "v1.0.0")
    reads = previous_release.tag_reads("v1.0.0")
    assert {"memory.get", "knowledge.search", "memory.search"} <= reads
    assert not reads & {"memory.list", "memory.delete", "memory.ask"}


def test_an_agent_method_resolves_to_the_ops_its_body_posts(repo: Path) -> None:
    _commit(repo, {previous_release.AGENT: _AGENT})
    assert previous_release.agent_methods("HEAD") == {"recall": {"memory.search"}}
    # A tree with no agent resolves no method.
    _commit(repo, {"README.md": "x"})
    git_repo.git(repo, "rm", "-q", previous_release.AGENT)
    git_repo.git(repo, "commit", "-qm", "no agent")
    assert previous_release.agent_methods("HEAD") == {}


def test_the_read_only_ops_are_those_the_sdk_marks(repo: Path) -> None:
    """By its field's position, whatever follows it, or by keyword."""
    _commit(repo, {"sdk/python/loom/ops.py": _OPS})
    assert previous_release.read_only_ops("HEAD") == {
        "knowledge.search",
        "memory.get",
        "memory.list",
    }


def test_the_read_only_position_is_its_fields() -> None:
    names = [f.name for f in dataclasses.fields(OpSpec)]
    assert names.index("read_only") == previous_release.READ_ONLY_ARG


def test_the_last_earlier_build_is_the_parent_of_the_commit_that_reached_the_entry(
    repo: Path,
) -> None:
    _commit(repo, _plugin("1.2.798"))
    before = _commit(repo, _plugin("1.2.799"))
    reached = _commit(repo, _plugin("1.2.800"))
    _commit(repo, _plugin("1.2.801"))
    ref = previous_release.last_earlier_build("1.2.800")
    assert ref == f"{reached}^"
    assert git_repo.git(repo, "rev-parse", ref).strip() == before
    # No build reached the entry yet: every build is an earlier one.
    assert previous_release.last_earlier_build("9.0.0") == "HEAD"


def test_the_plugin_reads_keep_a_read_a_later_build_dropped(repo: Path) -> None:
    """Up to `ref`, and never from a test beside the library."""
    _commit(repo, _plugin("1.2.798", "memory.get"))
    ref = _commit(
        repo,
        {
            **_plugin("1.2.799", "memory.search"),
            "integrations/claude-code-plugin/lib/start.test.mjs": 'post("memory.list");\n',
        },
    )
    _commit(repo, _plugin("1.2.800", "memory.keys"))
    reads = previous_release.plugin_reads(ref)
    assert {"memory.get", "memory.search"} <= reads
    assert not reads & {"memory.list", "memory.keys"}


def test_the_plugins_entry_is_read_as_the_release_check_reads_it(repo: Path) -> None:
    (repo / "server/core").mkdir(parents=True)
    (repo / "server/core/client_build.py").write_text(
        f'PER_ITEM_RELEASE = {{\n    "{previous_release.PLUGIN}": "1.2.800",\n}}\n'
    )
    assert previous_release.plugin_entry() == "1.2.800"
