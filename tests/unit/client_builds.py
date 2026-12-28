"""Where each first-party client of `client_build.PER_ITEM_RELEASE` ships from, the files
that send its `X-Loom-SDK` build header, and the version its package names, for
`test_client_build_headers.py` and `test_client_build.py`."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from scripts.release.prepare import TOP_JSON

ROOT = Path(__file__).resolve().parents[2]
_PLUGIN = ("lib/loom-client.mjs", "lib/server-version.mjs")


@dataclass(frozen=True)
class Named:
    """Where a client that names its build ships from and sends the header."""

    # The directory it ships from.
    root: str
    # The files there that send the header and name the client in it.
    sends: tuple[str, ...]
    # For a client whose released builds sent no header, which takes as its entry the
    # version at which it first sent one: the file under `root` that names its package's
    # version, and the pattern that reads it.
    package: tuple[str, str] | None = None


NAMED: dict[str, Named] = {
    "loom-claude-code-plugin": Named(
        "integrations/claude-code-plugin", _PLUGIN, (".claude-plugin/plugin.json", TOP_JSON)
    ),
    "loom-cli": Named("server/cli", ("_client.py",)),
    "loom-code-hook": Named("integrations/code-hook", _PLUGIN, ("code-hook.json", TOP_JSON)),
    "loom-codex-plugin": Named(
        "integrations/codex-plugin", _PLUGIN, (".codex-plugin/plugin.json", TOP_JSON)
    ),
    "loom-dashboard": Named("frontend", ("src/api.ts",)),
    "loom-dotnet": Named(
        "sdk/dotnet",
        ("src/ClickHouse.Loom/LoomClient.cs",),
        ("src/ClickHouse.Loom/ClickHouse.Loom.csproj", r"<Version>(?P<v>[^<]+)<"),
    ),
    "loom-go": Named("sdk/go", ("client.go",)),
    "loom-hermes": Named(
        "integrations/hermes-memory", ("client.py",), ("plugin.yaml", r'^version: "(?P<v>[^"]+)"$')
    ),
    "loom-java": Named(
        "sdk/java",
        ("src/main/java/com/clickhouse/loom/LoomClient.java",),
        ("pom.xml", r"^  <version>(?P<v>[^<-]+)(?:-SNAPSHOT)?</version>$"),
    ),
    "loom-n8n": Named("integrations/n8n", ("nodes/client.ts",), ("package.json", TOP_JSON)),
    "loom-py": Named("sdk/python", ("loom/transport.py",)),
    "loom-ruby": Named("sdk/ruby", ("lib/clickhouse/loom/client.rb",)),
    "loom-rust": Named("sdk/rust", ("src/client.rs",)),
    "loom-ts": Named("sdk/typescript", ("src/transport.ts", "src/version.ts")),
}
# The clients that carry the server's version and that no release tag gives a version of
# their own: each shares `loom-py`'s entry.
SERVER_VERSIONED = ("loom-cli", "loom-dashboard")


def package_version(client: str) -> str:
    """The version `client`'s package names (`Named.package`)."""
    named = NAMED[client]
    assert named.package is not None, client
    path, pattern = named.package
    match = re.search(pattern, (ROOT / named.root / path).read_text(), re.M)
    assert match is not None, (named.root, path)
    return match["v"]
