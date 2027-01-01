"""Every first-party client names its build in `X-Loom-SDK: <client>/<version>`, which the
server reads to serve it the defaults of the release it was built for
(`server/core/client_build.py`).

Each directory a client ships from either sends the header from a source
`tests/unit/client_builds.py` names, as a client of `client_build.PER_ITEM_RELEASE`, or
reaches the server through such a client, or names no build and is served as an earlier
release's client, which a reason here says. A new directory classified nowhere, a source
that stops sending the header, a client the map does not name and a version in a header
that differs from its package's each fail. Each client's own tests check the header as it
is sent."""

from __future__ import annotations

import re

import pytest

from server.core.client_build import PER_ITEM_RELEASE
from tests.unit.client_builds import NAMED, ROOT, package_version

# The plugins and the hook package read the version they send from their manifest; the
# other clients with a package write it into the header's source.
MANIFEST_READERS = ("loom-claude-code-plugin", "loom-code-hook", "loom-codex-plugin")
# The other directories clients ship from, and how their requests reach the server.
OTHERS: dict[str, str] = {
    "integrations/ax": "through the Python SDK",
    "integrations/cline": "through the Claude Code plugin's hooks",
    "integrations/cursor": "through the `loom` CLI's transcript ingest",
    "integrations/dify": "through the Python SDK",
    "integrations/generic": "through the `loom` CLI's transcript ingest",
    "integrations/grep-shim": (
        "no build: its one read, `code.enclosing`, is served as an earlier client's, which "
        "leaves out every labelled lesson, the caller's own included"
    ),
    "integrations/instructions-ci": "through the Claude Code plugin's `loom-instructions`",
    "integrations/langflow": "through the Python SDK",
    "integrations/pipecat-clickhouse-loom": "through the Python SDK",
    "integrations/okf-ci": "through the `loom` CLI's offline lint, which sends nothing",
    "integrations/ontology-ci": "through the Python SDK's `loom ontology` commands",
}


def _text(client: str) -> str:
    named = NAMED[client]
    return "\n".join((ROOT / named.root / f).read_text() for f in named.sends)


def test_every_named_client_is_in_the_release_map_and_back() -> None:
    assert sorted(NAMED) == sorted(PER_ITEM_RELEASE)


@pytest.mark.parametrize("client", sorted(NAMED))
def test_each_client_sends_the_header_with_its_name(client: str) -> None:
    text = _text(client)
    assert re.search(r"x-loom-sdk", text, re.I), "sends no X-Loom-SDK"
    assert re.search(rf"[\"'`]{re.escape(client)}\b", text), f"names no {client}"


def test_every_client_directory_is_classified() -> None:
    roots = {
        str(p.relative_to(ROOT))
        for parent in ("integrations", "sdk")
        for p in (ROOT / parent).iterdir()
        if p.is_dir() and p.name != "testdata"
    }
    named = {n.root for n in NAMED.values()}
    assert not named & set(OTHERS)
    assert sorted(roots | {"frontend", "server/cli"}) == sorted(named | set(OTHERS))
    assert all(why for why in OTHERS.values())


@pytest.mark.parametrize(
    "client", sorted(c for c, n in NAMED.items() if n.package and c not in MANIFEST_READERS)
)
def test_the_version_in_a_header_is_its_packages(client: str) -> None:
    sent = re.search(rf"[\"'`]{re.escape(client)}/([0-9][^\"'`]*)[\"'`]", _text(client))
    assert sent, client
    assert sent[1] == package_version(client)


def test_the_plugins_send_the_version_of_their_own_manifest() -> None:
    """The plugins and the hook package read their manifest when they send, and the hook
    package's is cut from the Claude Code plugin's."""
    assert all(NAMED[c].package for c in MANIFEST_READERS)
    assert len({package_version(c) for c in MANIFEST_READERS}) == 1
